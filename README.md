# agent-coder

[![CI](https://github.com/Kashintsev-cmyk/agent-coder/actions/workflows/ci.yml/badge.svg)](https://github.com/Kashintsev-cmyk/agent-coder/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

Автономный coding-агент для сервера. CLI и Telegram-бот на базе RouterAI:
читает, правит и запускает код прямо на машине — без SSH-туннелей, без
remote-helper'ов, с точным учётом стоимости каждой генерации.

## Возможности

**Агент**
- Единый режим `plan`; `act` — совместимый alias
- 16 инструментов: чтение/запись/правки файлов, поиск (`ripgrep`),
  shell с whitelist, git
- Подтверждения на опасные операции; безопасные read-only команды — без вопросов
- Точная стоимость от RouterAI (`usage.cost`), без оценок по токенам

**Модели**
- Каталог из `/api/v1/models` RouterAI, кэшируется на диск (TTL 24 ч)
- Список моделей задаётся в `.env` (`CURATED_MODEL_IDS`) — без правок кода
- Адаптивное меню: кнопки (reasoning / web search / tier / verbosity) только
  для возможностей, которые модель реально поддерживает
- Карточка модели с описанием, контекстом и ценами

**LLM-фичи**
- Встроенный web search RouterAI (`plugins=[{id:web}]`)
- Service tier: `default` / `flex` (−50% цены) / `priority` (быстрее)
- Verbosity, reasoning — с per-session настройкой; sampling (`temperature`/`top_p`/`top_k`) — per-model, см. «Sampling-параметры (per-model)» в разделе «Модели»
- Сжатие истории: старые сообщения резюмируются дешёвой моделью
- Приём изображений (vision-модели): фото передаётся как `image_url`

**Проекты и GitHub**
- `/new <name>` — создать проект с нуля (`git init` + `README.md` +
  `.gitignore` без автоматического коммита)
- `/clone <url>` — клонировать любой GitHub-репозиторий в `~/bots/<repo>`
- `/ghnew <name>` — создать репо на GitHub (публичный/приватный) +
  локально + push
- После `/new` — опционально предложить создание GitHub-репо
- SSH-ключ (для clone/push) + `GITHUB_TOKEN` (для создания через API)

**Безопасность**
- Whitelist read-only команд; в pipe также safe `sed -n`/`awk`/`rg`/
  `diff` (только печать: без `-i`, `system()`, getline, redirect);
  `env`/`printenv` и любые записи — нет
- Маскирование секретов (`ROUTERAI_API_KEY`, `TELEGRAM_TOKEN`, `sk-*`,
  `Bearer *`) в логах и выводе команд
- Path traversal защищён в `search`, `read_file`, `write_file`,
  `list_files`, `/new`, `/clone`
- systemd hardening: `NoNewPrivileges`, `ProtectSystem=strict`,
  `SupplementaryGroups=docker` **не используется** — docker read-only
  (`/server → 🐳`) идёт через `sudo -n /usr/bin/docker
  ps|images|stats|inspect|logs` с узким sudoers
  (`deploy/agent-coder-docker.sudoers`; инструкция —
  `docs/ENVIRONMENT.md`, секция «Docker read-only для /server (M6)»);
  `ReadWritePaths` для нужных директорий

**Инфраструктура**
- Сессии на диске + sidecar-индекс метаданных (быстрый `/sessions`)
- Медиа-retention: файлы старше 30 дней удаляются фоновой задачей
- Retry с jitter и уважением `Retry-After`
- CI: pytest + coverage, Ruff (lint/format), mypy, Bandit, pip-audit и build; тесты на Python 3.12/3.13

## Быстрый старт

### Требования

| Что | Зачем | Обязательно |
|---|---|---|
| Python **≥ 3.12** | `requires-python` в `pyproject.toml` | да |
| `ROUTERAI_API_KEY` | доступ к моделям через [routerai.ru](https://routerai.ru) | да |
| `ripgrep` (`rg`) | инструмент `search` | для поиска |
| `git` + SSH-ключ на GitHub | инструменты `git_*`, `/clone`, `/ghnew` | для GitHub |
| `GITHUB_TOKEN` | создание репо на GitHub через API | для `/ghnew` |

### Установка

    git clone git@github.com:Kashintsev-cmyk/agent-coder.git
    cd agent-coder
    python3 -m venv .venv
    source .venv/bin/activate
    pip install -e .
    cp .env.example .env
    # отредактируй .env — вставь ROUTERAI_API_KEY

Устанавливаются пять команд:
- `agent-coder` — CLI
- `agent-coder-bot` — Telegram-бот (нужен `TELEGRAM_TOKEN`)
- `agent-coder-migrate` — утилита миграции
- `agent-coder-scaffold` — создание проекта по шаблону
- `agent-coder-web` — личный веб-интерфейс (PWA) отдельным процессом; в production веб встроен в `agent-coder-bot` (`AGENT_CODER_WEB_EMBEDDED=1`)

### Первый запуск (веб, личный PWA)

1. В `.env` задай `TELEGRAM_TOKEN`, `WEB_TELEGRAM_BOT_USERNAME` (username бота
   без `@`), `WEB_ALLOWED_USER_IDS` (разрешённые Telegram user ID через запятую)
   и длинный случайный `WEB_SESSION_SECRET`.
2. В production задай `AGENT_CODER_WEB_EMBEDDED=1` для `agent-coder-bot`:
   веб поднимется в том же процессе. Для локальной отладки можно
   запустить отдельно `agent-coder-web`.
3. Открой `http://127.0.0.1:8770` на той же машине. Для доступа через сеть
   оставь сервис за HTTPS reverse proxy и не выставляй порт напрямую в интернет.

`WEB_HOST` и `WEB_PORT` можно переопределить в `.env`. Login Widget должен быть
настроен в Telegram для соответствующего домена. API и задачи доступны только
авторизованному пользователю; изменения требуют CSRF-токен.

### Возможности веб-интерфейса

Интерфейс оформлен в графитовой теме и адаптирован для мобильных экранов.
После входа через Telegram можно:

- выбрать проект, создавать и переключать рабочие сессии;
- переименовывать и удалять сессии, скачивать переписку в Markdown;
  удалить последнюю сессию нельзя;
- выбирать модель вручную или оставить автоматический выбор; доступные
  уровни reasoning зависят от модели;
- разрешить или запретить агенту инструмент `web_search` для задачи;
- искать текст в открытой переписке через кнопку поиска или `Ctrl+F`;
- отправлять задачи, следить за ответом и событиями инструментов, подтверждать
  операции, требующие approval;
- просматривать статистику токенов и стоимости задачи.

Экспорт содержит только сообщения пользователя и агента, без содержимого
вызовов инструментов. PWA кэширует оболочку интерфейса; API и выполнение задач
требуют подключения к серверу. Загрузка вложений и отображение баланса RouterAI
в веб-интерфейсе пока не реализованы.

### Первый запуск (Telegram)

    # в .env: TELEGRAM_TOKEN, TELEGRAM_USER_ID
    agent-coder-bot

Открой бота → `/start` → `/projects` → выбери проект → отправь задачу.


## Использование

### CLI

    # Одна задача — выполнить и выйти
    agent-coder --cwd /path/to/project "создай README.md"

    # REPL (без аргумента-задачи)
    agent-coder --cwd /path/to/project

    # --plan — устаревший compatibility-флаг; PLAN допускает явные правки
    agent-coder --plan "предложи рефакторинг"

    # Без подтверждений (осторожно)
    agent-coder --yolo "прогони тесты и почини падения"

    # Возобновить сессию по ID или открыть последнюю сессию workspace
    agent-coder --resume 7db6a452
    agent-coder --continue --cwd /path/to/project
    # Чтобы продолжить незавершённую задачу в REPL, используй /continue

    # Новый диалог с сохранённым контекстом вместо полной истории
    agent-coder --fork 7db6a452 "Продолжи с оставшихся шагов"

    # Выбрать модель и включить debug-логи
    agent-coder --model anthropic/claude-sonnet-5.5 -v "отрефактори парсер"

В Web и Telegram выбери **«Продолжить в новой сессии»** в меню исходной
сессии. В Telegram также работает `/fork [ID]`: без ID берётся текущая
сессия. Полная история не переносится; обе сессии видят один каталог,
включая незакоммиченные правки. Для перехода между интерфейсами нужно
общее хранилище сессий. Web и Telegram показывают только свои сессии в
разрешённых проектах; локальные CLI-сессии без владельца там недоступны.

### CLI-флаги

| Флаг | По умолчанию | Описание |
|---|---|---|
| `task` (позиционный) | — | Задача; без неё запускается REPL |
| `--cwd DIR` | `DEFAULT_WORKSPACE` (`~/projects`) | Workspace |
| `--model ID` | `MODEL_MAIN` | Модель RouterAI |
| `--plan` | выкл. | Устаревший флаг совместимости; PLAN не является read-only |
| `--yolo` | выкл. | Без подтверждений |
| `--resume ID` | — | Возобновить сессию |
| `--fork ID` | — | Новая сессия в том же workspace с сохранённым контекстом задачи |
| `--continue` | выкл. | Открыть последнюю сессию workspace; незавершённую задачу продолжай через `/continue` в REPL |
| `--max-iterations N` | из `.env` | Лимит итераций (переопределяет `MAX_ITERATIONS`) |
| `--verbose`, `-v` | выкл. | DEBUG-логи |
| `--version` | — | Версия |

### Slash-команды (REPL)

| Команда | Действие |
|---|---|
| `/plan`, `/act` | Устаревшие алиасы; PLAN — единственный режим |
| `/tier [default\|flex\|priority]` | Показать/сменить service tier |
| `/continue` | Продолжить незавершённую задачу |
| `/yolo [on\|off]` | Переключить режим без подтверждений |
| `/cost` | Стоимость и число запросов |
| `/stats` | Токены, стоимость и статистика инструментов |
| `/session` | Информация о текущей сессии |
| `/sessions` | Список сессий (до 20, свежие сверху) |
| `/switch <id>` | Переключиться на сессию |
| `/title <текст>` | Заголовок сессии |
| `/clear` | Очистить историю (стоимость сохраняется) |
| `/history` | Последние 20 сообщений |
| `/model`, `/reasoning` | Модель и уровень reasoning |
| `/help`, `/exit`, `/quit`, `/q` | Справка / выход |
| `/switch <id>` | Переключиться на сессию |
| `/title <текст>` | Заголовок сессии |
| `/history` | Последние 20 сообщений |
| `/clear` | Очистить историю (стоимость сохраняется) |
| `/model` | Выбрать модель |
| `/reasoning` | Уровень reasoning |
| `/help`, `/exit`, `/quit`, `/q` | Справка / выход |

## Режим

В коде действует единый режим `plan`. `act` сохранён как совместимый alias. Отдельных режимов `AUDIT`, `PATCH` и `VERIFY` нет. Ограничения определяются политикой инструментов и конфигурацией проекта.

При смене совместимого alias история сессии сохраняется.

### Правила workspace (AGENTS.md)

Если в workspace есть `AGENTS.md`, он добавляется отдельной секцией к system prompt. Он содержит проектный контекст и ограничения, дополняет, но не заменяет встроенные стандарты agent-coder.

- Лимит размера — 8192 байта; хвост обрезается с маркером
  `[AGENTS.md truncated]`. Переопределяется через
  `AGENT_CODER_AGENTS_MD_MAX_BYTES`.
- Содержимое кэшируется по `mtime` и размеру.
- Ошибки чтения не добавляют локальную инструкцию; встроенный стандарт и
  общий workflow продолжают добавляться.

### Встроенные стандарты agent-coder

Стандарт Python-проектов (`agent_coder/rules/project_standard.md`)
применяется независимо от расположения проекта и наличия `AGENTS.md`.
`/home/botuser/bots/` — каталог по умолчанию для новых проектов; он не
ограничивает подключение к другим workspace. Scaffold запускается командой
`agent-coder-scaffold --project <name>`.

Порядок prompt: системный prompt, проектный `AGENTS.md`, стандарт Python
(когда применим), затем общий workflow из `command_style.md`.

Проверка соответствия — read-only tool `check_project_standard`.
Она проверяет Python-стандарт и возвращает JSON
`{score, majors, minors, issues}`. Новые проекты используют src-layout и uv.
Шаблоны поставляются в `agent_coder/templates/`. Рабочий проект самодостаточен.

```bash
export AGENT_CODER_BOTS_DIR="$HOME/projects"
agent-coder-scaffold --project daily-report --kind cli --database sqlite --bootstrap
cd "$AGENT_CODER_BOTS_DIR/daily-report"
.venv/bin/daily-report --help
```

Без `--bootstrap` создание работает офлайн. Для последующей установки используй
`agent-coder-scaffold --project daily-report --bootstrap-only` только в доверенном
проекте. До установки checker сообщает `uv_lock_missing`. После клонирования
выполни `uv sync --locked --group dev`. Параметры перечислены в
`agent-coder-scaffold --help` и [руководстве по v2](docs/PROJECT_STANDARD_ROLLOUT.md).

## Инструменты

| Инструмент | Назначение | Подтверждение |
|---|---|---|
| `read_file` | Чтение файла с нумерацией строк (`offset`/`limit`, до 2000 строк) | нет |
| `read_files` | Пакетное чтение до 10 файлов за один вызов (каждый путь — как `read_file`, общий кап 120 КБ) | нет |
| `list_files` | Рекурсивный список (glob-шаблон, до 500 записей) | нет |
| `search` | Поиск через `ripgrep` (до 200 совпадений, таймаут 60 с) | нет |
| `web_search` | Поиск в интернете через встроенный web search RouterAI: ответ + источники (`url_citation`) | нет |
| `write_file` | Создать / перезаписать файл | нет |
| `edit_file` | Точечная замена `old_string` → `new_string` | нет |
| `run_command` | Shell в workspace. Разрешённые read-only команды выполняются без вопросов; небезопасные требуют approval. `git diff`/`blame` заблокированы (для diff есть `git_diff`). Таймаут 300 с | по команде |
| `run_checks` | Ruff, pytest, mypy и Bandit; для запуска нужна `.venv` проекта | да |
| `check_project_standard` | Проверка проекта на соответствие стандарту (scaffold: pyproject, AGENTS.md, CI, tests) | нет |
| `search_history` | Поиск по архиву текущей сессии; `offset` позволяет прочитать следующий фрагмент найденного сообщения | нет |
| `update_work_state` | Структурированная память сессии: запросы, находки, сделанное, TODO и открытые вопросы | нет |
| `git_status` | `git status --porcelain --branch` | нет |
| `git_snapshot` | Статус, сводка незастейдженного diff и короткий лог | нет |
| `git_diff` | Diff изменений | нет |
| `git_log` | Последние N коммитов (1–50) | нет |
| `git_show` | Коммит или файл на ревизии (stat + патч) | нет |
| `git_add` | Добавить явный список путей в индекс | да |
| `git_unstage` | Убрать явный список путей из индекса | да |
| `git_commit` | Коммит того, что в индексе | да |
| `git_push` | Публикация текущей ветки в настроенный upstream; без force-push | да |

При выполнении `run_command` агент получает результат целиком до 64 000 символов
(переменные `TOOL_MAX_CHARS_RUN_COMMAND` / `TOOL_MAX_CHARS` меняют предел).
Сам shell отдельно ограничивает stdout и stderr по 30 000 байт; обрезанные
на этом этапе данные в архив не попадают. Более длинный результат инструмента
сокращается, а его доступная часть сохраняется в архиве текущей сессии;
`search_history` с уникальным запросом и `offset` позволяет читать её частями,
не выполняя команду повторно. При сжатии истории вывод сокращается отдельно.

`read_file`, `write_file`, `edit_file`, `list_files`, `search` — только внутри
workspace (path traversal защищён).

## Модели

Список моделей для UI задаётся через `.env` → `CURATED_MODEL_IDS`.
Метаданные (цены, контекст, capabilities) тянутся из `/api/v1/models`
RouterAI и кэшируются на диск.

Дефолтный набор:

| Модель | ID | Роль | Контекст | ₽ in / out (за 1M) |
|---|---|---|---|---|
| **DeepSeek V4.1 Flash** *(default)* | `deepseek/deepseek-v4.1-flash-1017` | default, recommended для plan | 1 048 576 | 5.288997 / 29.383318 |
| Claude Haiku 5.5 | `anthropic/claude-haiku-5.5` | доступна через каталог моделей | 1 000 000 | 10.684843 / 53.424215 |
| GPT-6 Luna | `openai/gpt-6-luna` | summary; может выбираться при подборе модели по контексту | 1 050 000 | 10.684843 / 53.424215 |
| GPT-6.1 Terra | `openai/gpt-6.1-terra` | plan fallback | 1 050 000 | 106.848430 / 534.242150 |
| Claude Sonnet 5.5 | `anthropic/claude-sonnet-5.5` | premium, manual `/model` | 1 000 000 | 213.696860 / 1068.484300 |
| GPT-6.1 Sol | `openai/gpt-6.1-sol` | premium, manual `/model` | 1 050 000 | 213.696860 / 1068.484300 |
| Claude Opus 5.5 | `anthropic/claude-opus-5.5` | premium, manual `/model` | 1 000 000 | 427.393720 / 2136.968600 |

Порядок и ID по умолчанию синхронизированы с `chat_bot` runtime list. Цены и capability-флаги fallback — offline snapshot из соседнего проекта; живые цены и метаданные при наличии обновляются из API RouterAI. `tests/test_fallback_prices.py` гарантирует ненулевые цены и context для всего активного списка.

Модели из `MODEL_IDS` доступны в UI (`/model`). Ранее опубликованные модели сохранены в `_FALLBACK_CATALOG` для совместимости старых сессий и ручного `/model`, но не входят в активный selector.

### Sampling-параметры (per-model)

`temperature`, `top_p`, `top_k` для моделей из `MODEL_IDS` задаются в
`agent_coder/llm/profiles.py` (`MODEL_PROFILES`), а **не** через `TEMPERATURE`
в `.env`. Три контракта:

1. **Модель в реестре, профиль не пустой** — sampling-параметры берутся из
   профиля; явный `temperature`, переданный вызывающим кодом, **игнорируется**.
   Примеры: Qwen 0.6 / 0.95 / 20, GLM 1.0 / 0.95, Nemo 0.35.
2. **Модель в реестре, профиль `{}`** — sampling **не отправляется вообще**.
   Для закрытых reasoning-моделей (Claude 4.7+, GPT-5/6), которые отклоняют
   любое не-дефолтное значение (400).
3. **Модель вне реестра** — legacy: явный `temperature` уходит как есть,
   без профиля (`_FALLBACK_CATALOG`, ручной `/model`).

`reasoning_effort` — пользовательский выбор (`session.reasoning_effort`,
меню сессии, `/reasoning`). Для GPT/Claude/DeepSeek профили sampling пустые
(`{}`), baseline в профилях нет: уровень приходит только из выбора
пользователя или дефолта `default_reasoning_for` (`none`, для Claude 5.5 и
`gpt-6.1-sol` — `low`, т.к. они не принимают `none`). Уровни для моделей
вне реестра — legacy-поведение.

Контракт покрыт `tests/test_model_profiles.py`, `tests/test_llm_client.py`,
`docs/REASONING.md` (страж `tests/test_reasoning_doc.py`).

### Роутер моделей

Если `MODEL_ROUTER_ENABLED=1` и модель не выбрана вручную, при запуске задачи роутер сначала проверяет рекомендованную модель режима. Если она не подходит по размеру контекста, выбирается первая подходящая модель из `MODEL_IDS`. Проверка учитывает `CONTEXT_FILL_RATIO` и известный лимит входных токенов модели. Ручной выбор модели роутер не заменяет.

В конфигурации сохранены legacy-ключи `plan` и `act`; рабочие сессии используют единый режим `plan`, поэтому override для `act` не является рекомендацией текущего режима.

Ротации моделей нет: при исчерпании ретраев (429/timeout/сеть) задача останавливается, сессия сохраняется. Причина — умножение расхода (каждая итерация × N моделей). Продолжить задачу можно вручную после восстановления провайдера; модель меняется только явным `/model`. См. `docs/DECISIONS.md`.

## Переменные окружения

Все — в `.env` (см. `.env.example`). Обязательна только `ROUTERAI_API_KEY`.

**RouterAI / LLM**

| Переменная | По умолчанию | Описание |
|---|---|---|
| `ROUTERAI_API_KEY` | — (**обязательна**) | API-ключ |
| `ROUTERAI_BASE_URL` | `https://routerai.ru/api/v1` | Базовый URL |
| `ROUTERAI_TIMEOUT` | `300.0` | Таймаут LLM, с |
| `MAX_RETRIES` | `3` | Число попыток при ошибках |
| `RETRY_BACKOFF` | `2.0` | База экспоненциального backoff |
| `TEMPERATURE` | `0.2` | Для моделей **вне** `MODEL_PROFILES` (ручной `/model` из `_FALLBACK_CATALOG`). Для `MODEL_IDS` — per-model, см. `agent_coder/llm/profiles.py` |
| `SERVICE_TIER` | `flex` | `flex` / `default` / `priority`; flex дешевле, но может быть недоступен. Автоматического перехода на более дорогой `default` нет. CLI: `/tier default`, `/continue`; Telegram: `/current` → ⚡, затем кнопка продолжения |
| `MAX_OUTPUT_TOKENS` | `32768` | Лимит токенов ответа на запрос (страховка от «улетевшей» генерации; провайдер разрешает до 128K–1M). `0` — не отправлять |
| `WEB_SEARCH_ENGINE` | `exa` | Движок RouterAI для on-demand инструмента `web_search`: `exa` / `native`; `native` примерно в 16 раз дороже на контрольном запросе |
| `WEB_SEARCH_MAX_RESULTS` | `5` | Сколько результатов запрашивать |
| `WEB_SEARCH_MODEL` | пусто | Модель для `web_search` (обычно дешёвая). Пусто — берётся активная модель сессии |

**Модели**

| Переменная | По умолчанию | Описание |
|---|---|---|
| `MODEL_MAIN` | `deepseek/deepseek-v4.1-flash-1017` | Модель для новых сессий |
| `DEFAULT_MODEL_ID` | `deepseek/deepseek-v4.1-flash-1017` | Должна входить в `MODEL_IDS` |
| `CURATED_MODEL_IDS` | пусто (= 8 моделей из `config.py`, в порядке chat_bot) | Список для UI; пусто — использовать дефолт `MODEL_IDS` |
| `MODEL_ROUTER_ENABLED` | `1` | Подставлять recommended-модель по режиму, если не выбрана вручную |
| `CONTEXT_FILL_RATIO` | `0.8` | Доля `context_limit` под входные токены (0.1–1.0) |

**Каталог моделей**

| Переменная | По умолчанию | Описание |
|---|---|---|
| `MODELS_CACHE_TTL` | `24` | TTL дискового кэша, ч |
| `MODELS_CACHE_DIR` | `~/.cache/agent-coder` | Куда писать кэш |
| `MODELS_API_TIMEOUT` | `5.0` | Таймаут запроса к `/models` |

**Сжатие истории и медиа**

| Переменная | По умолчанию | Описание |
|---|---|---|
| `MAX_HISTORY_TOKENS` | `90000` | Резервный порог при неизвестных метаданных модели |
| `MODEL_HISTORY_TOKEN_LIMITS` | пусто | Дополнительные ограничения `model_id=tokens,...`. Могут уменьшить, но не увеличить безопасный порог модели |
| `SUMMARY_MODEL` | `openai/gpt-6-luna` | Legacy-параметр. Автоматическая компрессия использует маршруты из `models/common.json` |
| `SESSION_RETENTION_DAYS` | `30` | Удаление сессий без активности (вместе с файлами), дней |
| `MEDIA_RETENTION_DAYS` | `30` | Retention медиа-вложений, дней |

**Агент и окружение**

| Переменная | По умолчанию | Описание |
|---|---|---|
| `DEFAULT_WORKSPACE` | `~/projects` | Workspace по умолчанию |
| `AGENT_CODER_AGENTS_MD_MAX_BYTES` | `8192` | Лимит размера `AGENTS.md`, байт |
| `MAX_ITERATIONS` | `200` | Единый лимит итераций |
| `MAX_ITERATIONS_PLAN` | — | Устаревший ключ: читается, только если `MAX_ITERATIONS` не задан |
| `MAX_ITERATIONS_ACT` | — | Устаревший ключ: читается последним fallback'ом после `MAX_ITERATIONS_PLAN` |
| `MAX_COST_PER_TASK` | `200.0` | Максимальные расходы на одну задачу, ₽ |
| `MAX_COST_PER_SESSION` | `300.0` | Максимальные расходы на сессию, ₽ |
| `MAX_TOKENS_PER_TASK` | `3000000` | Лимит токенов (prompt+completion) на задачу; `0` — выключен |
| `MAX_TASK_SECONDS` | `3600` | Лимит времени задачи, с (включая продолжения); `0` — выключен |
| `TOOL_RESULT_MAX_CHARS` | `12000` | Потолок символов одного tool-результата в истории (голова 70% + хвост 30%) |
| `SNAPSHOT_DEEP_HASH` | `0` | `1` — полный sha256 всех файлов в снимке workspace (отладка обнаружения мутаций) |
| `LOG_LEVEL` | `INFO` | Зарезервировано |

**Telegram**

| Переменная | По умолчанию | Описание |
|---|---|---|
| `TELEGRAM_TOKEN` | — | Токен бота |
| `TELEGRAM_USER_ID` | `0` | Единственный разрешённый пользователь |
| `TELEGRAM_PROJECTS_DIRS` | `~/projects,~/bots` | Папки для `/projects` |
| `APPROVAL_TIMEOUT` | `900` | Таймаут approval, с |

**GitHub**

| Переменная | По умолчанию | Описание |
|---|---|---|
| `GITHUB_TOKEN` | — | Classic PAT со scope `repo` (для `/ghnew`) |
| `MAX_AUTO_CONTINUE` | `0` | Авто-«продолжи», если задача не завершена; `0` отключает автопродолжение |
| `MAX_CONSECUTIVE_ERRORS` | `5` | Watchdog: стоп после N подряд tool-результатов с «Ошибка» |
| `MAX_ITERATIONS_NO_PROGRESS` | `10` | Стоп после N итераций без фактического прогресса |
| `MAX_IDENTICAL_CALLS` | `3` | Стоп при N повторениях цикла вызовов и результатов длиной 1–3 итерации |
| `CACHE_GUARD_ENABLED` | `1` | Защита кеша провайдера: стоп сессии, если кеш пропал (`0` — выключить) |
| `CACHE_GUARD_MIN_INPUT` | `20000` | Защита кеша: проверяются только запросы с input ≥ N токенов |
| `CACHE_GUARD_RATIO` | `0.5` | Защита кеша: «плохой» запрос, если cache_read < RATIO × input предыдущего |
| `CACHE_GUARD_STREAK` | `2` | Защита кеша: стоп после N плохих запросов подряд |
| `SESSIONS_DIR` | `<base>/sessions` | Каталог сессий (state, история, медиа) |
| `WORK_STATE_DEDUP` | `1` | Дедуп findings по «файл:строка» в work-state (0 — выкл) |
| `VERIFICATION_EXCLUDE_PATHS` | пусто | Пути через запятую, не требующие проверки изменений, даже если это код (escape hatch для генераторов) |
| `AGENT_CODER_WEB_EMBEDDED` | `0` | 1 — Web UI внутри процесса бота (agent-coder-bot), 0 — отдельная служба agent-coder-web |

## Telegram-бот

    agent-coder-bot

**Полная справка:** [`docs/TELEGRAM.md`](docs/TELEGRAM.md) — команды,
режимы, approval, меню, env, где данные.

**Команды:** `/start`, `/help`, `/projects`, `/new <name>`, `/sessions`,
`/current`, `/history`, `/delete`, `/model`, `/reasoning`, `/mode`,
`/cost`, `/balance`, `/server`, `/cancel`, `/yolo [on|off]`,
`/clone user/repo`, `/ghnew <name>`, `/migrate`.

**Просмотр кода (без LLM):** `/read`, `/grep`, `/diff`, `/status`, `/log` —
см. [`docs/COMMANDS.md`](docs/COMMANDS.md) (лимиты, защита путей).

> Полный список и лимиты — [`docs/COMMANDS.md`](docs/COMMANDS.md),
> генерируется из `agent_coder/telegram/commands_registry.py`.

> `/new <name>` создаёт проект **по стандарту** (scaffold: pyproject,
> AGENTS.md, CI, tests, git init). `/migrate <name>` — dry-run отчёт
> миграции, затем «Применить» / «diff» / «откат».

> **⚡ YOLO** (`/yolo`) — per-session режим без подтверждений опасных
> операций. Переключается командой или кнопкой ⚡ в меню сессии.
> Деструктивные команды (`rm -rf /`, `mkfs`, …) заблокированы всегда.

**Меню сессии** (кнопки):
- **🧠 Модель** — список моделей с бейджами; клик → карточка с описанием,
  контекстом, ценами и кнопкой «✅ Выбрать».
- **💭 Reasoning** — уровень reasoning (`none`..`max`). Единый механизм через `reasoning.effort`; дефолт — `none` (`low` для Claude 5.5 и `gpt-6.1-sol`, где `none` даёт 400). Подробности — [`docs/REASONING.md`](docs/REASONING.md).
- **🌐 Web search** — toggle встроенного поиска (только у моделей с ним).
- **⚡ Tier** — циклическое `default → flex → priority`.
- **📏 Verbosity** — уровень многословности.
- Кнопок смены режима в меню сессии нет. Команда `/mode plan|act` доступна отдельно; `act` — совместимый alias.

**Меню `/projects`:**
- Список проектов (по одному в строке)
- **➕ Новый** — подсказка по `/new`
- **🐙 Клонировать** — подсказка по `/clone`
- **🌐 GitHub-репо** — подсказка по `/ghnew`
- **📚 Все сессии**

**Приём задач:**
- Текст сообщения — обычная задача.
- `.txt` / `.md` и т.п. — длинный промт файлом (до 1 МБ).
- **Фото** — прикладывается как `image_url` (base64). Модель должна
  поддерживать vision, иначе бот предупредит.
- **Вопрос** (заканчивается на `?`, < 200 символов) — быстрый ответ


**Меню `/server`** выполняет read-only команды напрямую, минуя LLM.

## Где хранятся данные

Всё в `BASE_DIR` репозитория; `sessions/` — в `.gitignore`.

| Что | Путь |
|---|---|
| Сессии (история, стоимость, настройки) | `sessions/<id>.json` |
| Индекс метаданных | `sessions/index.json` |
| Медиа-вложения | `sessions/media/<id>/` |
| Старые audit-отчёты (не удаляются автоматически) | `sessions/audits/` |
| Экспорт истории | `sessions/history/` |
| Активная сессия Telegram | `sessions/telegram_state.json` |
| `.env` | корень репозитория |

**Проекты по умолчанию:**

- `/new <name>` → `~/bots/<name>`
- `/clone` → `~/bots/<repo>`
- `/ghnew <name>` → `~/bots/<name>` + репо на GitHub

ID сессии — 8 hex-символов.

## Архитектура

Основные части пакета `agent_coder/`:

- `agent/` — цикл, режимы, сессии, кэш, архив истории, verification, work state и очистка.
- `llm/` — клиент, типы и профили моделей.
- `tools/` — 16 инструментов.
- `standard/` — стандарт проекта и проверки.
- `templates/` — шаблоны scaffold.
- `telegram/` — бот, обработчики, клавиатуры и рендерер.
- `scaffold.py`, `scaffold_cli.py` — создание проекта.
- `migrate.py` — миграция.

## Разработка

    # установка с dev-зависимостями
    pip install -e ".[dev]"

    # тесты
    pytest -q

    # линтер
    ruff check .

    # типы
    mypy

CI (GitHub Actions) запускает Ruff lint/format, mypy, Bandit, pip-audit, тесты и сборку пакета на Python 3.12 / 3.13. Количество тестов меняется; актуальную коллекцию можно проверить командой `pytest --collect-only -q`.

## Известные ограничения

- Агент работает только через RouterAI; других провайдеров нет.
- `--max-iterations N` переопределяет `MAX_ITERATIONS_*` **только если
  указан явно**. Без флага используются значения из `.env`.
- `LOG_LEVEL` читается из окружения; `MODEL_FAST` в `config.py` отсутствует
  (зарезервированные имена в документации).
- Стоимость хранится как `float`. Для UI этого достаточно; для биллинга
  точность не гарантируется (переход на `Decimal` — при появлении задачи).
- PDF-отчётов нет — только Markdown.
- Сессии без активности удаляются по retention `SESSION_RETENTION_DAYS` (30 дней по умолчанию), фоновая задача проверяет раз в сутки. Удаляются также связанные отчёты, медиа и архив истории.
- Медиа удаляются по retention: файлы старше `MEDIA_RETENTION_DAYS` (30)
  подчищает фоновая задача раз в сутки. При `/delete` — сразу.
- `mypy` в CI исключает `agent_coder/telegram/handlers/**`:
  ~150 ошибок `union-attr` от aiogram 3.x
  (`Message | InaccessibleMessage | None`). Все одного класса —
  mypy не видит защитных `if not session`, которые есть в коде.
  Чинить через хелпер `_msg(query)` — 2–3 часа рефакторинга без
  функциональной пользы; отложено.
- systemd hardening даёт боту право писать в `~/bots` и `~/projects`
  (для `/new`, `/clone`, `/ghnew`). В пределах одного пользователя
  это приемлемо.

## Развитие

Актуальные направления и статусы: [`docs/ROADMAP.md`](docs/ROADMAP.md).
Бэклог направлений (безопасность, UX, рефакторинг): [`docs/NEXT_STEPS.md`](docs/NEXT_STEPS.md).
Подтверждённые баги и технический долг: [`docs/FINDINGS.md`](docs/FINDINGS.md).
PDF-отчёты пока не планируются; формат отчётов — Markdown.

## Лицензия

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

MIT — можно свободно использовать, модифицировать и распространять.
См. [`LICENSE`](LICENSE).

### Автономная разработка

| Инструмент | Назначение |
|---|---|
| `agent_coder_check` | Изолированные проверки через bwrap |
| `agent_coder_checkpoint` | Локальный коммит в разрешённой независимой копии |
