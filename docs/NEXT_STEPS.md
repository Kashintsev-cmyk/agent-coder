> **Архивный backlog.** Этот документ сохранён для контекста прежних
> аудитов и решений. Он не является активным планом: пункты могут быть
> выполнены, отменены или устареть. Перед любой работой сверяй их с
> [`ROADMAP.md`](ROADMAP.md) и текущим кодом.

# Бэклог направлений (не сделано в сессии 2026-12-09)

Направления, которые выявлены при ревизии агента, но осознанно не трогались.
Каждое — с приоритетом, объёмом и ссылками на существующий код.

## Приоритеты

- **P0** — безопасность/деньги, делать первым.
- **P1** — UX, заметно пользователю.
- **P2** — архитектура, технический долг.
- **P3** — долгосрочное, большие изменения.

---

## P0. Безопасность `run_command` (880 строк, аудит не завершён)

Самый рискованный модуль: shell-команды, whitelist, hard-block, scope-gate.

**Выполнено частично:** shell запускается с `clean_env()`, чтобы не передавать секреты процесса. Это не sandbox и не ограничивает доступ к файловой системе; чтение соседних проектов сохраняется. Проверки: `pytest -q tests/test_run_command_result.py tests/test_shell_runner_env.py` — 13 passed; Ruff по изменённым Python-файлам прошёл.

Что ещё проверить:
- обходы через `pipe`, `$()`, `;`, `&&`, `||`, `\n`;
- `scope_gate`: нельзя ли выйти за `session.workspace`;
- покрытие тестами всех правил (`tests/test_run_command_*.py`, 15 файлов);
- destructive-операции: `rm -rf`, `mkfs`, `dd`, `:(){ :|:& };:`.

Результат: `docs/SECURITY.md` + тест-страж на обходы.

Код: `agent_coder/tools/run_command.py`.

## P1. UX: прогресс и статусы

Сейчас агент может молчать минутами (200 итераций). Пользователь не видит,
что происходит.

Идея: периодическое сообщение «итерация N, прочитано K файлов, правок M»
или прогресс-бар. Резко улучшает восприятие длинных задач.

Результат: патч в `agent_coder/telegram/handlers/task.py` + тест.

## P1. Метрики и стоимость по шагам

Есть `usage` и `cost` за задачу, но нет разбивки «сколько стоил каждый шаг».
Для длинных задач это важно.

Идея: после каждого шага (`done` в `work_state`) писать в лог стоимость шага
и суммарную. В Telegram — `/cost` с разбивкой.

Результат: патч в `agent_coder/agent/loop.py` + `docs/COST.md`.

## P1. Обработка ошибок LLM и деградация

Что происходит, если:
- 429 (rate limit) — retry с backoff?
- 402 (кончились деньги) — `LLMError(retryable=False)`, что видит пользователь?
- 500/502 — ротация моделей (`router`), проверен ли fallback?

Результат: `docs/ERRORS.md` + тесты на retry/fallback.

Код: `agent_coder/llm/client.py` (`_with_retry`), `agent_coder/llm/router.py`.

## P2. Рефакторинг разросшихся модулей

- `commands.py` — 900 строк. Выделить: `commands_session.py`,
  `commands_model.py`, `commands_history.py`.
- `loop.py` — 1200+. Выделить: `loop_iter.py` (итерация),
  `loop_compress.py` (сжатие), `loop_tools.py` (вызов инструментов).

Опасно: много кода, можно что-то сломать. Делать с полным прогоном тестов
после каждого шага.

## P2. E2E-тест на реальную задачу

Юнит-тесты есть, но нет теста «дай агенту реальную задачу в тестовом репо —
он должен её решить». Дорого (токены), но можно сделать по запросу.

Результат: `scripts/e2e_smoke.py` + `docs/E2E.md`.

## P2. Vision-пайплайн

Фото принимаются, но как они обрабатываются? Сжимаются? Ограничиваются
по размеру? Есть ли тест, что фото не ломает контекст?

Результат: аудит + `docs/VISION.md`.

Код: `agent_coder/telegram/handlers/task.py` (`handle_task_photo`).



## P1. Веб-версия: перенос принципов из chat_bot и индустрии

Текущий `agent_coder/web/` — упрощённая копия `chat_bot/web/`:
- `app.js` 248 строк (в chat_bot — 956);
- `style.css` 3.4K (в chat_bot — ~30K, с PWA-фиксами);
- нет: прогресс-индикаторов, стриминга, истории событий, approval-кнопок,
  поиска по чату, экспорта, тёмной/светлой темы.

**Перенести из `chat_bot` (эталон):**
- PWA-каркас: `100dvh`, `safe-area-inset`, `position: sticky` для композера.
- UI: кнопка копирования сообщения, плавающая стрелка «вниз», поиск по чату,
  счётчики токенов/стоимости.
- Стриминг ответа (если есть) — сейчас ответ приходит целиком.
- Approval-кнопки для опасных операций.

**Взять из индустрии (не в chat_bot):**
- Оптимистичный UI: сообщение пользователя появляется сразу.
- Индикатор «печатает» / прогресс итераций (см. P1 UX-прогресс).
- Оффлайн-режим через Service Worker.
- WebSocket вместо polling для событий задач.
- Доступность: `aria-live`, `prefers-reduced-motion`, клавиатура.

**Порядок работ:**
1. ✅ PWA-каркас — сделано (2026-12-09): `100dvh`, `safe-area-inset`,
   full-height flex-раскладка. Страница не скроллится, `.messages` —
   единственный скролл-контейнер; композер прибит к низу через flex,
   **не** `position: sticky` (sticky ломается на коротком контенте и
   конфликтует с `overflow:hidden` предков; тот же подход в
   `chat_bot/web/style.css` — prod).
   Замер до/после (YaBrowser): `composer.top` 58 752 → 671 при
   `innerHeight` 736; `pageScrolls: false`.
   **P1.1b ✅** (2026-12-09): drawer `.sidebar` — collapsed на десктопе
   (`localStorage`), выезжает по ☰ на мобиле + overlay + Escape.
   **P1.1c (TODO, если проявится)**: `interactive-widget=resizes-content`
   в `<meta name="viewport">`, если Android-клавиатура перекрывает
   композер (chat_bot это не использует — не проверено).
2. Копирование сообщения + плавающая стрелка «вниз».
3. ✅ Стриминг / прогресс итераций (2026-12-09): typing-индикатор
   «работает · N инструментов · Xс» + склейка assistant-чанков в один пузырь.
   **P1.3b (TODO)**: отмена задачи — нужен `/api/tasks/{id}/cancel` в
   `agent_coder/web.py` (сейчас `WebTask.task` = `asyncio.Task`, есть что
   `cancel()`-ить), кнопка «Стоп» в `.chat-header`.
4. ✅ Поиск по чату + счётчики токенов/стоимости (2026-12-09):
   `applyChatSearch` (Ctrl/Cmd+F, `<mark>`-подсветка, «3/17», Enter/Shift+Enter,
   Escape), per-task `.task-stats` по событию `usage` (вход/выход/стоимость).
5. WebSocket вместо polling `/api/tasks/{id}/events`.
6. Оффлайн-режим через Service Worker.

Источники для сверки: `chat_bot/web/`, индустриальные практики
(Codex CLI web, OpenHands web, Cline webview).

Код: `agent_coder/web/` (app.js, style.css, index.html, sw.js),
`agent_coder/web.py`.

## P2. Единая точка входа (SSOT) для CLI / bot / web

Сейчас три разрозненные entry point:
- `agent-coder` → `__main__.py` (CLI/REPL)
- `agent-coder-bot` → `telegram/bot.py:main` (Telegram)
- `agent-coder.web` → `web.py:main` (aiohttp, отдельный процесс)

`chat_bot` решает это иначе: один процесс `python -m chat_bot`, внутри
`asyncio.gather` поднимает и Telegram, и web (`bot.py:1789–1798`).

Цель: `agent-coder-serve` — единая точка, которая:
- читает `.env`;
- поднимает Telegram-бота (polling);
- поднимает aiohttp web (порт `WEB_PORT`);
- корректно гасит оба по SIGTERM;
- логирует, что и на каком порту слушает.

Флаги для отладки: `--no-bot`, `--no-web`, `--cli`.

Существующие entry points **оставить** (для отладки). Production —
`agent-coder-serve` (один процесс), как в `chat_bot`.

Код: `agent_coder/serve.py` (новый), `pyproject.toml` (`[project.scripts]`),
`deploy/agent-coder-bot.service` → `ExecStart=.../agent-coder-serve`.

Статус (2026-12-18): сделано без отдельного `agent-coder-serve`. Веб встроен
в `agent-coder-bot` и включается `AGENT_CODER_WEB_EMBEDDED=1` (drop-in
`agent-coder-bot.service.d/embedded-web.conf`). `agent-coder-web.service`
отключён и оставлен только для отката; отдельные entry points остаются
для отладки.

## P3. Мультиагентность

Сейчас один агент на чат. Можно добавить «субагента» для исследования
(читает файлы и возвращает summary), а основной агент только правит.
Это снижает контекст основного агента.

Большой патч, но интересный.

---

## Что уже закрыто (для контекста)

- Reasoning: единый `reasoning_effort` для DeepSeek/GPT/Claude,
  дефолт `none`/`low`, `docs/REASONING.md`.
- Команды: реестр `commands_registry.py`, `/help` и `docs/COMMANDS.md`
  из него, `docs/TOOLS.md` для инструментов.
- Кэш: стабильный prefix, компакция на границе хода, `CacheGuard`,
  `docs/CACHE.md`.
- Суммаризация: tier-aware, фиксированные маршруты Haiku/Luna/Sol,
  `docs/MODEL_PARAMS.md`.
- Цикл: калибровка токенов, `new_files_read` как прогресс,
  автопродолжение (`MAX_AUTO_CONTINUE=3`), `docs/LOOP.md`.
- Промпт: 8 блоков + формат ответа (правило 9) + шаги (правило 8).
- Per-message reasoning: кнопки уровней перед запуском
  (`handlers/pre_run.py`).

## Как пользоваться

При старте новой сессии — открыть этот файл, выбрать направление,
создать `docs/<тема>.md` и патчи по образцу предыдущих сессий
(код → документация → тест-страж).
