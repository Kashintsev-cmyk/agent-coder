# Стандарт Python-проектов agent-coder v2

Стандарт применим к Python-проектам в любом workspace. Учитывай локальные
ограничения AGENTS.md. Единственный источник шаблонов — agent_coder/templates/.
Генератор scaffold_project общий для CLI, Telegram, GitHub и Web.

## Создание и окружение

- Запускай без root. `agent-coder-scaffold --project my-bot --kind telegram`
  создаёт файлы и git init без сети и коммита. Цель — прямой дочерний каталог
  AGENT_CODER_BOTS_DIR (по умолчанию /home/botuser/bots). Запрещены симлинки
  в пути и запись поверх проекта.
- Профиль выбирается независимо по типу (app, telegram, web, cli, library),
  назначению (personal, commercial), стадии (development, testing, production),
  БД (none, sqlite, postgresql) и развёртыванию (none, systemd, docker).
  У библиотеки нет запускаемой службы. Коммерческое назначение и production
  сами по себе не разрешают публикацию, платные ресурсы или развёртывание.
- Python 3.12 по умолчанию. Выбор другой версии обоснуй в README и согласуй
  .python-version, requires-python, Ruff, mypy и матрицу CI.
- Для установки укажи `--bootstrap` при создании. В доверенном проекте v2
  повтори через `agent-coder-scaffold --project my-bot --bootstrap-only`.
  При первом запуске uv lock разрешает зависимости. Затем
  `uv sync --locked --group dev` создаёт индивидуальную .venv и устанавливает
  проект. Проверь uv pip check и pytest. При ошибке сохрани файлы, устрани
  причину и повтори установку. Устаревший lock обновляй осознанно через uv lock.
  Сохраняй настоящий uv.lock в Git. До bootstrap генерация структуры завершена,
  окружение и lock ещё не готовы.
- Для существующих проектов сохраняй их способ установки. Поддерживаются
  requirements.in, requirements-dev.in и requirements-dev.txt
  (`uv pip compile --universal requirements-dev.in -o requirements-dev.txt`),
  а также [project.optional-dependencies].dev. Не требуй uv.lock только
  из-за возраста проекта. Миграция зависимостей требует отдельного решения.

## Структура и проверки

- Код в src/<package>/ с __init__.py, импорт в tests/test_smoke.py,
  документация в README.md, AGENTS.md и docs/. Добавляй deploy/, scripts/,
  data/ и .env.example по необходимости. Не копируй секреты. Только образец
  переменных попадает в Git. Реальный .env создавай с правами 600.
  Исключи из Git токены, .venv, логи, базы и резервные копии.
- pyproject.toml содержит [project] с dependencies и строкой лицензии SPDX,
  [dependency-groups].dev, [tool.agent-coder] со standard = 2,
  [build-system] и [tool.setuptools.packages.find] с where = ["src"].
  Пакет образуется из имени проекта в snake_case. Лицензию согласуй с владельцем.
- Проверяй согласно README и .github/workflows/ci.yml после активации .venv.
  Ruff с длиной строки 88 и E,F,W,I,UP,B,C4,SIM. Команды `ruff check .`,
  `ruff format --check .`, `mypy` по src/<package>,
  `pytest -q --cov --cov-report=term-missing` с pytest-asyncio и pytest-cov,
  `bandit -q -r src`, `pip-audit --skip-editable`, `python -m build`.
  Источник покрытия — импортируемый пакет. Порог вводи по мере развития тестов.
  CI устанавливает проект через uv sync --locked и кэширует uv по uv.lock.
- run_checks использует только инструменты .venv/bin целевого проекта.
  check_project_standard проверяет структуру, настройки, признаки lock и CI.
  Проверку актуальности lock выполняет uv sync --locked. Для фактического
  результата сканирования, тестов и сборки используй отчёты соответствующих команд.

## Эксплуатация

Для локальных данных выбирай SQLite через sqlite3, для серверной БД PostgreSQL.
Redis добавляй только при функциональной необходимости. Веди журналы через
logging и journald. Основной способ запуска служб — systemd. Проверь учётную
запись, пути, права на данные и EnvironmentFile. Используй botctl только для
разрешённых служб. Docker требует обоснования. Генерация не устанавливает
службы и не меняет настройки хоста. Production требует отдельного подтверждения.

## Документация: два уровня

1. **Документация агента** — все `*.md` в каталоге `docs/` **пакета** `agent-coder` (не путать с `docs/` целевого проекта).
   Описывает сам агент. В целевые проекты НЕ копируется и там НЕ создаётся.
   Список документов определяется содержимым каталога, а не перечислением
   в правилах: добавил файл — он в списке.
2. **Документация проекта** — `<workspace>/AGENTS.md`, `README.md`, `docs/*.md`
   целевого проекта. Описывает целевой проект. Создаётся через `scaffold`
   при `new_project`, обновляется агентом, когда меняется поведение/API/стандарт.

При работе в чужом проекте агент НЕ создаёт документы уровня «агент»
(справочники по reasoning, инструментам, командам и т.п.) — они принадлежат agent-coder.
Если проекту нужны свои доки — только `AGENTS.md`/`README`/`docs/<тема>.md`
по стандарту этого проекта.
