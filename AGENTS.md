# AGENTS.md — правила проекта agent-coder

Общий workflow agent-coder описан в
`agent_coder/rules/command_style.md`, стандарт Python-проектов —
в `agent_coder/rules/project_standard.md`. Этот `AGENTS.md` добавляет
архитектуру и контекст самого agent-coder; он не заменяет и не ослабляет
общие стандарты. Общие правила добавляются в prompt после проектных.

## Единое ядро: CLI и Telegram — тонкие адаптеры

Основная логика агента живёт в `agent_coder/agent/`, `agent_coder/llm/`,
`agent_coder/tools/` и конфигурации `agent_coder/config.py`. CLI
(`__main__.py`) и Telegram (`telegram/`) — адаптеры: парсинг ввода,
рендер вывода, транспорт. Не дублируй в адаптерах логику ядра.

**Почему:** A10 (сессия 2026-10-19) — `_apply_recommended_model` жил только
в Telegram; CLI шёл через `loop.run → router.resolve → group_for_mode` и
брал kimi вместо deepseek. Один и тот же режим — разное поведение. Если бы
выбор модели был в ядре — расхождения бы не было.

### Что считается бизнес-логикой (только в ядре)

- выбор модели (роутер, recommended, model_manual);
- режим PLAN и совместимые aliases; отдельных AUDIT/PATCH/VERIFY режимов нет;
- бюджет (MAX_COST_*), watchdog, лимиты итераций;
- сжатие истории (compress), work_state, read_paths;
- tool-политика (extract, registry, approvals);
- валидация конфига (`config.validate()`).

### Что допустимо в адаптерах

- парсинг аргументов/сообщений → вызов ядра;
- рендер результата (терминал/HTML/Telegram);
- транспортные события (`LoopEvents`);
- UI-специфичное (кнопки, меню, стриминг).

### Чек-лист новой фичи

1. Логика — в ядре, с тестом в `tests/`.
2. Адаптеры только вызывают ядро; если нужен разный текст — параметр,
   не дубль логики.
3. Проверить оба пути: CLI (`agent-coder ...`) и Telegram (`/mode ...`).
   Расхождение поведения = баг.
4. `config.validate()` вызывается в обеих точках входа.
5. Сверяй описание режима с текущим кодом. Удалённые контракты `audit_standard.md`, `patch_standard.md` и `verify_standard.md` не указывай как действующие.

### Известные расхождения (чинить при касании)

- ~~**`--model` в CLI не ставит `model_manual=True`**~~ — исправлено:
  `__main__.py:658,669` передают `model_manual=args.model is not None`;
  регресс-тест `tests/test_recommended_model.py` (проходит).

Сверено с кодом 2026-10-19: `config.validate()` вызывается в обеих
точках (`__main__.py:300`, `bot.py:111`) — расхождения нет.

## Документация

- `docs/ROADMAP.md` — актуальные направления и приоритеты проекта.
- `docs/FINDINGS.md` — баги (A), стандарт/CI (F), backlog-упрощения (B).
Новая находка — отдельная строка с ID, severity, fix, status.

## Операции с хостовым окружением

Инвентарь и инструкции по systemd, botctl и окружению хоста находятся в
`docs/ENVIRONMENT.md`. Обращайся к ним только для задач, связанных с хостом.
Не меняй host-level конфигурацию без явного запроса пользователя.
