# Архитектура agent-coder

**Срез исходников:** 2026-12-21
**Проверенная база:** `66b56ba` (Merge PR #1); последующие исправления CI не меняют архитектурный контракт.
**Назначение:** описание фактической архитектуры, не целевой схемы и не списка задач.

Если код изменился, обновляй этот документ вместе с соответствующим решением в
[`DECISIONS.md`](DECISIONS.md) и активными пунктами в [`ROADMAP.md`](ROADMAP.md).

## Продуктовая модель

У проекта два пользовательских интерфейса:

- **PWA / Web** — основной интерфейс для работы с проектами, сессиями, задачами,
  подтверждениями и результатами.
- **Telegram** — альтернативный интерфейс, уведомления и управление через бота.

Есть два пути выполнения задач:

1. **Agent path** — общий `AgentLoop` и `AgentRuntime`. Модельный backend
   выбирается явно: RouterAI по умолчанию, либо Ollama / GigaChat при наличии
   конфигурации. Общие правила работы агента находятся в `agent_coder/agent/`,
   `agent_coder/llm/` и `agent_coder/tools/`.
2. **Codex** — отдельный исполнитель на базе `CodexSessionManager` и Codex App
   Server. Это не второй AgentLoop и не провайдер RouterAI.

Интерактивного coding CLI в продукте больше нет. Оставшиеся команды установки и
обслуживания (`agent-coder-bot`, `agent-coder-web`, `agent-coder-migrate`,
`agent-coder-scaffold`) — точки запуска сервисов и утилит, а не третий UI.

## Фактические границы компонентов

### AgentLoop

- `agent_coder/agent/loop.py` — цикл выполнения, вызовы инструментов, бюджеты,
  проверка результата, история и завершение задачи.
- `agent_coder/agent/runtime.py` — жизненный цикл `LLMClient` и одного
  переиспользуемого `AgentLoop`.
- `agent_coder/agent/session.py` — состояние и история сессии.
- `agent_coder/llm/` — клиент, маршрутизация моделей и backend-адаптеры.
- `agent_coder/tools/` — инструменты и их политики.

`AgentRuntime` используется Telegram и Web. Адаптер передаёт `LoopEvents` и
отвечает за представление событий; бизнес-правила выполнения остаются в ядре.

### Codex

- `agent_coder/codex/manager.py` — процессы Codex, сессии, admission, отмена,
  workspace-политика и восстановление состояния Codex.
- `agent_coder/telegram/codex_runtime.py` — владелец экземпляра
  `CodexSessionManager`, Telegram owner mapping, admission и управление
  живыми процессами и фоновыми уведомлениями. Долговременное состояние
  задач принадлежит `TaskJournal`; runtime snapshots являются проекциями.
- `agent_coder/telegram/codex_bridge.py` — локальный Web RPC-адаптер к тому же
  Codex Manager. Bridge не создаёт отдельный Codex Manager; его Job и approval
  handles являются временными runtime-объектами.
- `agent_coder/codex/history.py` — диалоговая SQLite-история завершённых
  публичных Codex turns, не источник статусов выполнения.
- `agent_coder/tasks/journal.py` — единственный долговременный источник
  состояния задач обоих исполнителей: идентичности, статусов, результатов
  и последовательности публичных событий.

**Текущее ограничение размещения:** Codex Manager и Unix-socket bridge запускаются
из `telegram.bot` через `codex_runtime.startup()`. Поэтому отдельный процесс
`agent-coder-web` может обслуживать Web/AgentLoop, но Codex-функции Web требуют
работающего процесса, который поднял Codex Runtime и bridge. Это реальная
зависимость от процесса Telegram-бота, а не зависимость от Telegram UI.

### Интерфейсы

- `agent_coder/web.py` — HTTP API, auth/CSRF, Web task orchestration для AgentLoop
  и RPC-клиент для Codex.
- `agent_coder/web/` — PWA shell и клиентский UI.
- `agent_coder/telegram/` — Telegram handlers, menus, callbacks и рендеринг.

Интерфейсы уже используют общее ядро, но ещё не являются полностью тонкими:
часть task lifecycle, transport events, approvals и runtime ownership находится
в адаптерных модулях. Это предмет отдельного этапа, а не основание для слепого
переноса кода в новый универсальный менеджер.

## Состояние задач и событий: текущая реальность

SQLite `TaskJournal` — источник истины для состояния model tasks обоих
исполнителей (AgentLoop и Codex), независимо от Telegram/PWA. UI не ведут
собственные очереди публичных событий.

| Компонент | Ответственность |
|---|---|
| `TaskJournal` | ID, owner/session/request, lifecycle, public output, последовательность событий |
| `AgentTask` в `agent/runtime.py` | Один запуск, запись общих LoopEvents и transient lease сессии |
| `WebTask`, `Bridge.Job` | Временные runtime handles модельных задач. Git-операции bridge имеют отдельный временный lifecycle. |
| Codex `History`, Agent `Session` | Диалоговая история, настройки, usage и контекст для модели; не канонический статус выполнения |

Старый `TaskRegistry` удалён. Автоматические волны AgentLoop выполняются в
одной записи; ручное продолжение создаёт новый запуск, сохраняя
`Session.task_state` как контекст продолжения, а не как live status.

AgentLoop удерживает файловую блокировку по owner/session, общую между
Telegram и Web. При чтении или новом запуске записи без живой блокировки
помечаются `interrupted`; recovery не перезапускает модель, не восстанавливает
опасные подтверждения и не вмешивается в чужую живую сессию. Codex делает
аналогичное восстановление под эксклюзивным manager lock при startup.
Параллельные разные сессии не блокируются Agent lease (существующие
workspace locks и ограничения интерфейсов по-прежнему действуют).
Отмена Agent-задачи и approvals выполняются в интерфейсе-источнике.
Прежние диалоговые истории сохраняются; публичные события доступны через
journal cursor, без потери уже записанных событий при рестарте.

### Публичные сообщения модели

Публичный вывод уже отделён от сырых событий инструментов:

- AgentLoop отправляет `on_assistant_text` и `on_reasoning` через `LoopEvents`.
- Codex извлекает публичные assistant messages и reasoning summaries через
  `codex/messages.py` и `codex/reasoning.py`.
- Telegram и Web/PWA получают промежуточные сообщения и финальный результат
  через свои transport callbacks.
- Сырые tool arguments, shell-команды и внутренние payloads не должны становиться
  обычными сообщениями чата.

Не переписывать этот механизм в рамках унификации task state. Сначала проверить
порядок, reconnect/recovery, завершение и ошибки доставки на существующих путях.

## Инварианты архитектуры

1. На каждый факт должен быть один владелец. UI-кеши и transport snapshots —
   производные проекции, а не конкурирующие источники истины.
2. AgentLoop и Codex остаются разными исполнителями. Не вводить общий
   суперкласс/оркестратор только ради одинакового интерфейса.
3. Общие правила сессий, безопасности, workspace, подтверждений и отмены не
   дублировать в Telegram и Web.
4. Публичный пользовательский вывод отделён от технических событий инструментов.
5. Новое хранилище, registry или manager вводить только при доказанной
   потребности и с чётким владельцем данных.
6. При изменении task lifecycle покрывать admission, повторный запуск,
   cancellation, approval, reconnect и shutdown.
7. Не удалять защитные механизмы workspace/process lifecycle ради сокращения
   числа строк.

Оба исполнителя используют выбранный рабочий каталог. В самостоятельном
Git-репозитории проверки и локальные коммиты доступны под арендой задачи.
Для Codex запись по умолчанию разрешена в настроенных корнях проектов,
а сеть доступна в сессиях с правом записи. [Автономные операции](AUTONOMOUS_WORKFLOW.md),
[политика сети](CODEX_NETWORK.md).

## Карта исходников

| Область | Основные файлы |
|---|---|
| AgentLoop | `agent/loop.py`, `agent/runtime.py`, `agent/session.py` |
| LLM | `llm/client.py`, `llm/router.py`, `llm/providers.py` |
| Инструменты | `tools/registry.py`, `tools/` |
| Codex и журнал | `codex/manager.py`, `tasks/journal.py`, `codex/history.py` |
| Telegram | `telegram/handlers/`, `telegram/codex_runtime.py`, `telegram/codex_bridge.py` |
| Web/PWA | `web.py`, `web/` |
| Общая безопасность | `workspace_lock.py`, `web_auth.py`, `log_safety.py` |
| Решения | `DECISIONS.md` |
| Активные задачи | `ROADMAP.md` |
