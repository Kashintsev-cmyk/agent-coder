# Команды Telegram-бота

Источник истины — `agent_coder/telegram/commands_registry.py`.
Файл сгенерирован: `python scripts/gen_commands_doc.py`.
Не редактировать вручную — изменения затрутся.

## 🗂 Сессии и проекты

| Команда | Что делает | Лимит | Модуль |
|---|---|---|---|
| `/start` | приветствие и список проектов | — | `commands.py` |
| `/help` | эта справка | — | `commands.py` |
| `/projects` | список проектов | — | `commands.py` |
| `/new <name>` | создать/открыть проект | — | `commands.py` |
| `/fork [ID]` | продолжить в новой сессии | — | `commands.py` |
| `/sessions` | все сессии | — | `commands.py` |
| `/current` | текущая сессия | — | `commands.py` |
| `/delete` | удалить сессию | — | `commands.py` |
| `/history` | история сессии | — | `commands.py` |
| `/bootstrap` | подготовить окружение проекта через uv | — | `commands.py` |

## ⚙️ Настройки сессии

| Команда | Что делает | Лимит | Модуль |
|---|---|---|---|
| `/model` | выбрать модель | — | `commands.py` |
| `/reasoning` | уровень рассуждений | — | `commands.py` |
| `/mode` | показать/сменить режим | — | `commands.py` |
| `/yolo [on|off]` | без подтверждений (осторожно) | — | `commands.py` |
| `/autonomy [off]` | показать или отозвать разрешение | — | `commands.py` |

## 💰 Информация

| Команда | Что делает | Лимит | Модуль |
|---|---|---|---|
| `/cost` | стоимость сессии | — | `commands.py` |
| `/stats` | статистика инструментов и токенов | — | `commands.py` |
| `/balance` | баланс RouterAI | — | `commands.py` |
| `/server` | диагностика сервера | — | `ops.py` |

## 🐙 GitHub

| Команда | Что делает | Лимит | Модуль |
|---|---|---|---|
| `/clone user/repo` | клонировать репозиторий | — | `github.py` |
| `/ghnew <name>` | создать репозиторий на GitHub + push | — | `github.py` |
| `/integrate <копия> <имя-review>` | перенести коммиты в новую review-ветку | — | `commands.py` |
| `/isolate <имя> <ветка>` | независимая копия проекта из HEAD | — | `commands.py` |

## 🔀 Git

| Команда | Что делает | Лимит | Модуль |
|---|---|---|---|
| `/worktree <name> <branch>` | создать рабочее дерево и ветку | — | `commands.py` |
| `/stage <file1> [file2 ...]` | добавить выбранные файлы в индекс | — | `commands.py` |
| `/commit <message>` | создать локальный коммит | — | `commands.py` |
| `/push` | отправить текущую ветку на GitHub после подтверждения | — | `commands.py` |

## 🔍 Просмотр кода

| Команда | Что делает | Лимит | Модуль |
|---|---|---|---|
| `/test preflight|pytest|ruff` | проверка в изолированном окружении | — | `commands.py` |
| `/read <path> [start:end]` | файл или диапазон строк | 200 строк (max 400) | `inspect.py` |
| `/grep <pattern> [path]` | поиск по файлам | 50 совпадений (max 200) | `inspect.py` |
| `/diff [path]` | git diff | 200 строк | `inspect.py` |
| `/status` | git status | — | `inspect.py` |
| `/log [-n N]` | git log | N=10 (max 50) | `inspect.py` |

## 🛠 Администрирование

| Команда | Что делает | Лимит | Модуль |
|---|---|---|---|
| `/migrate` | миграция (dry-run/apply/revert) | — | `migrate.py` |
| `/cancel` | прервать задачу | — | `commands.py` |

## Отличия от инструментов агента

У агента есть `tools/read_file.py`, `tools/search.py`, `tools/git.py` — он
вызывает их сам, тратя токены LLM. Команды `/read`, `/grep`, `/diff`,
`/status`, `/log` — для **пользователя**: быстро глянуть срез без запуска
агента. Если нужен анализ (а не просмотр) — просите агента.

## Отложено

`/show`, `/tree`, `/find`, `/recent`, `/todo` — второй заход, если первые
пять приживутся.
