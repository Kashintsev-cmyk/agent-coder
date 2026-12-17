# Инструменты агента (tools/): справочник

Источник истины для схем, лимитов и режимов доступа. При изменении
инструмента — обновить эту таблицу (тест `tests/test_tools_doc.py`).
Отдельно: [обзор Git и shell с чек-листом ручного сравнения](GIT_AND_SHELL_REVIEW.md).

## Файловые

| Инструмент | Что делает | Лимиты | Approval |
|---|---|---|---|
| `read_file` | Читает один файл с номерами строк. Для .py — `symbol` (включая Class.method, offset от начала файла с 0) или `outline=true` без диапазона. При ошибке разбора доступно обычное чтение | `READ_MAX_BYTES=80_000`, `READ_MAX_LINES=2_000`, `READ_MAX_LINE_CHARS=2_000` (env-overridable) | — |
| `read_files` | Батч до 10 файлов или диапазонов `{path, offset, limit} или {path, symbol} / {path, outline}` за вызов | `MAX_BATCH_FILES=10`, `MAX_TOTAL_BYTES=120_000`, `MAX_BATCH_LINE_CHARS=2_000` (defense-in-depth) | — |
| `list_files` | Листинг каталога | `MAX_ENTRIES` (см. модуль), skip `.venv*`/`*.egg-info` | — |
| `write_file` | Записать файл | путь внутри workspace | — |
| `edit_file` | Точечная замена old→new | путь внутри workspace, `old_string` непустой | — |

## Поиск

| Инструмент | Что делает | Лимиты | Approval |
|---|---|---|---|
| `search` | ripgrep по workspace; `files_only` возвращает пути | `MAX_MATCHES=200`, `MAX_MATCH_LINE_CHARS=300`, timeout 60с, skip кешей | — |
| `search_history` | Поиск по архиву сжатой истории | `MAX_MATCHES=30`, snippet 540 симв. | — |

## search: fixed_strings

По умолчанию `fixed_strings: true` — поиск литеральный.
Строки с `(`, `)`, `[`, `]`, `{`, `}`, `.`, `*`, `+`, `?` ищутся как есть,
без экранирования. Пример: `AgentLoop(` найдётся как есть.

Если нужен regex — передать `fixed_strings: false` и экранировать
спецсимволы. Без этого `(` воспринимается как начало группы и ripgrep
падает с ошибкой «unclosed group».

## Git

| Инструмент | Что делает | Лимиты | Approval |
|---|---|---|---|
| `git_status` | `git status --porcelain --branch` | `MAX_OUTPUT=20_000` симв. | — |
| `git_snapshot` | Статус, незастейдженный `diff --stat` и короткий лог | `log_count`: 1–20 (по умолчанию 3); diff stat и лог — до 4 000 симв. каждый | — |
| `git_diff` | `git diff` (+ `--staged`, `path`) | `MAX_DIFF_LINES=200` строк, обрезка по границе `@@` | — |
| `git_log` | `git log --oneline` | `MAX_OUTPUT=20_000` симв. | — |
| `git_show` | `git show --stat --patch <rev> [-- path]` | `MAX_DIFF_LINES`, обрезка по `@@` | — |
| `git_add` | `git add -- <paths>` (явный список путей) | пути не с `-`; approval | да (или YOLO) |
| `git_unstage` | `git restore --staged -- <paths>` | пути не с `-`; approval | да (или YOLO) |
| `git_commit` | Коммит изменений | сообщение обязательно; approval | да (или YOLO) |

## Выполнение и проверки

| Инструмент | Что делает | Лимиты | Approval |
|---|---|---|---|
| `run_command` | Shell-команда с safety-фильтром | whitelist/patterns, hard-block, scope-gate, timeout | да (кроме safe-call) |
| `run_checks` | Прогон проверок проекта | по конфигу проекта | да |
| `check_project_standard` | Проверка стандарта проекта | — | — |

## Прочее

| Инструмент | Что делает | Лимиты | Approval |
|---|---|---|---|
| `web_search` | Поиск в интернете через RouterAI | `WEB_SEARCH_MODEL`, `WEB_SEARCH_ENGINE`, `WEB_SEARCH_MAX_RESULTS` | — |
| `update_work_state` | Патч `work_state` (findings/todo) | точечные операции `+`/`-`/`=` | — |

## Как это связано с командами пользователя

Команды `/read /grep /diff /status /log` (см. `docs/COMMANDS.md`) — **дешёвый локальный просмотр** для пользователя, без LLM.
Инструменты выше — **анализ агентом**, тратят токены. Если нужен разбор, а не просмотр — просить агента.

## Соглашения

- Все инструменты возвращают `ToolExecutionResult(output, status)`; `status` не виден модели.
- Лимиты — **жёсткие**: лучше «… обрезано», чем простыня в контекст.
- Пути — только внутри `session.workspace` (см. `_scope.py`).
- При изменении набора/лимитов — обновить эту таблицу и прогнать `tests/test_tools_doc.py`.


## `git_push`

Публикует текущую ветку в настроенный upstream.
Проверяет рабочее дерево и upstream, запрещает force-push.
Требует явного намерения пользователя и предусмотренного approval.
При возможной мутации workspace требуется последующая верификация.

### Автономная разработка

| Инструмент | Назначение |
|---|---|
| `agent_coder_check` | Изолированные проверки через bwrap |
| `agent_coder_checkpoint` | Локальный коммит в разрешённой независимой копии |
