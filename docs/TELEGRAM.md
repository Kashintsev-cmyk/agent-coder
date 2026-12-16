# Telegram-бот agent-coder

Полная справка. Общий обзор — в `README.md` (`## Telegram-бот`).

## Запуск

    agent-coder-bot

systemd: `agent-coder-bot.service` (пользователь `botuser`).

## Доступ

Один пользователь. Router (`telegram/handlers/shared.py`) фильтрует
по `TELEGRAM_USER_ID`; остальные не получают ответа.

## Команды

| `/mode` | Устаревшая команда, сохранена для совместимости; режим не переключает |

- `/readproject` — список read-only источников; `/readproject add <alias> <абсолютный путь>` — подключить; `/readproject remove <alias>` — отключить. Читать через `@alias/путь`.

### Основное

| Команда | Действие |
|---|---|
| `/start` | Приветствие, меню проектов |
| `/help` | Справка (рендерится из `commands_registry.py`) |
| `/cancel` | Остановить текущую задачу |
| `/yolo [on\|off]` | Без подтверждений (per-session; ⚡ деструктивные команды заблокированы всегда) |

### Проекты

| Команда | Действие |
|---|---|
| `/projects` | Список проектов (`TELEGRAM_PROJECTS_DIRS`) |
| `/new <name>` | Создать проект **по стандарту** (scaffold: pyproject, AGENTS.md, CI, tests, git init) — после подтверждения |
| `/new /abs/path` | Открыть существующий проект по явному пути |
| `/clone <url>` | Клонировать git-репо |
| `/ghnew <name>` | Создать локально + репо на GitHub + push (нужен `GITHUB_TOKEN`) |

### Сессии

| Команда | Действие |
|---|---|
| `/sessions` | Все сессии (кнопки) |
| `/current` | Текущая сессия |
| `/history` | Последние сообщения |
| `/delete [id]` | Удалить сессию |
| `/model` | Выбрать модель (кнопки) |
| `/reasoning` | Уровень reasoning (модели с support) |
| `/cost` | Стоимость и число запросов сессии |
| `/stats` | Агрегаты сессии: токены, стоимость, вызовы и ошибки инструментов |
| `/balance` | Баланс RouterAI |

### Диагностика сервера

| Команда | Действие |
|---|---|
| `/server` | Read-only команды сервера, сгруппированы |

### Миграция

| Команда | Действие |
|---|---|
| `/migrate` | Список проектов (кнопки) |
| `/migrate <name>` | Dry-run отчёт: `score`, `state path`, `md changed/unchanged`, `notes lines` |

Двухшаговый UX:

1. `/migrate <name>` → dry-run отчёт → кнопки `[✅ Применить] [❌ Отмена]`.
2. Применить → `state.json` + перегенерировать `<name>.md`;
   кнопки `[📊 diff] [↩️ откат] [ok]`.

Файлы:
- `<name>.md` — генерируемый view (`agent_coder-migrate`), детерминированный.
- `<name>.notes.md` — ручные Deferred/Done, **не трогается** ботом.
- `state.json` — `~/.agent-coder/projects/<name>/`, вне git.

Откат трогает только `<name>.md` (`git checkout -- <name>.md` в `_migrations`),
`.notes.md` — никогда.

## Реестр команд

Источник истины — `agent_coder/telegram/commands_registry.py`.
`/help` рендерится через `render_help_text()`; `docs/COMMANDS.md`
генерируется скриптом `scripts/gen_commands_doc.py`.
Тест-страж `tests/test_commands_registry.py` следит, чтобы код и реестр
не разъезжались. Добавление команды: `CommandSpec` в реестр + хендлер
в соответствующем модуле.

## Единый рабочий режим

Агент определяет характер работы по запросу пользователя.
Анализ, аудит и планирование сами по себе не разрешают правки проекта.
Явная задача реализации или исправления допускает изменения и проверки
в пределах действующих правил безопасности.

Переключение PLAN/ACT удалено. Старые команды и callback режима
оставлены как совместимые обработчики без переключения состояния.

## Approval

Approval требуют небезопасные команды `run_command`, `git_commit` и `run_checks`. `write_file` и `edit_file` сами по себе approval не требуют. Подтверждение показывается inline: `[✅ Разрешить] [❌ Отклонить]`. Таймаут — `APPROVAL_TIMEOUT` (по умолчанию 900 с). `/yolo` отключает.

## Меню сессии (кнопки)

- **🧠 Модель** — список с бейджами, карточка с ценой/контекстом, «✅ Выбрать».
- **💭 Reasoning** — уровень thinking.
- **🌐 Web search** — toggle (у моделей с поддержкой).
- **⚡ Tier** — `default → flex → priority`.
- **📏 Verbosity** — многословность.
- **Plan / Act**, **Стоимость**, **Новая**, **История**, **Удалить**. `Act` — совместимый alias; кнопки Audit нет.

## Приём задач

- Текст — обычная задача.
- `.txt` / `.md` (до 1 МБ) — длинный промт файлом.
- **Фото** — `image_url` (base64); модель должна поддерживать vision.
- **Вопрос** (кончается на `?`, < 200 символов) — быстрый ответ без
  агентного цикла.

## Переменные окружения

| Переменная | Default | Описание |
|---|---|---|
| `TELEGRAM_TOKEN` | — (**обязательна**) | Токен бота |
| `TELEGRAM_USER_ID` | `0` | Единственный разрешённый пользователь |
| `TELEGRAM_PROJECTS_DIRS` | `~/projects,~/bots` | Папки для `/projects` |
| `APPROVAL_TIMEOUT` | `900` | Таймаут approval, с |
| `GITHUB_TOKEN` | — | Classic PAT, scope `repo` (для `/ghnew`/`/clone`) |

## Где хранятся данные

| Что | Путь |
|---|---|
| Активная сессия chat_id → session_id | `sessions/telegram_state.json` |
| Сессии | `sessions/<id>.json` (`SESSION_RETENTION_DAYS`, default 30 без активности) |
| Медиа | `sessions/media/` (`MEDIA_RETENTION_DAYS`, default 30) |
| Состояние миграции | `~/.agent-coder/projects/<project>/state.json` (вне git) |

## Связанные файлы

- `agent_coder/telegram/bot.py` — запуск, `BOT_COMMANDS`, error handler.
- `agent_coder/telegram/handlers/` — по темам: `commands.py`, `task.py`,
  `approval.py`, `github.py`, `migrate.py`, `ops.py`, `session_menu.py`,
  `runner.py`, `shared.py` (router + глобальное состояние), `project_utils.py`.
- `agent_coder/telegram/keyboards.py` — все inline-клавиатуры.
- `agent_coder/telegram/renderer.py` — рендер tool-call/usage/assistant.

## Известные ограничения

- `F22` (docs/FINDINGS.md) — если `MODEL_MAIN` в `.env` неизвестна
  каталогу, при импорте `config` печатается warning; не влияет на работу.
- Approval-сообщение одно на tool call; при параллельных задачах
  в одном чате приоритет у последней.


## Профили новых проектов

`/new team-bot kind=telegram purpose=commercial stage=testing database=sqlite deploy=systemd python=3.12`
создаёт структуру после подтверждения. Синтаксис параметров одинаков для
`/new` и `/ghnew`. Без параметров используется личное приложение в разработке.
Для локальной установки следуй README проекта. Подтверждение публикации на GitHub
разрешает создать uv.lock, первый коммит и отправить его в выбранный репозиторий.
При изменении сгенерированных файлов перед публикацией проверь изменения вручную.
