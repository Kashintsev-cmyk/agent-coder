# Стандарт Python-проектов agent-coder

Стандарт применим к Python-проектам в любом workspace. Новые проекты
создавай через `agent-coder scaffold --project <name>`: scaffold
формирует полный стандартный профиль из шаблонов `agent_coder/templates/`.
Каталог `/home/botuser/bots/` — только расположение по умолчанию для
новых проектов; он не ограничивает применение стандарта.

`AGENTS.md` добавляет архитектуру, команды, доменные требования и
более строгие ограничения проекта. Он не заменяет этот стандарт.

## Обязательные файлы (наличие = MAJOR при аудите)

- pyproject.toml — [project], [tool.pytest.ini_options], [tool.ruff],
  [tool.ruff.lint], [tool.mypy], [tool.coverage.run]
- requirements.in — прод-зависимости
- Dev-зависимости: `[project.optional-dependencies].dev` либо
  `requirements-dev.in` из `agent_coder/templates/`.
- `requirements-dev.txt` — lock-файл для профиля requirements:
  `uv pip compile --universal requirements-dev.in`.
- .gitignore — из agent_coder/templates/.gitignore-base (scaffold копирует автоматически)
- tests/ — pytest
- README.md — запуск, структура, известные ограничения
- AGENTS.md — правила проекта (см. agent_coder/templates/AGENTS.md)
- .github/workflows/ci.yml — если есть git remote;
  из agent_coder/templates/ci-template.yml (scaffold копирует автоматически)

## Обязательные секции pyproject.toml

- `[project]`:
  - `requires-python = ">=3.12"`
  - `license = "<SPDX>"` — строка, не `{ text = "..." }`
    (PEP 639; setuptools>=77 с license-files отвергает старую форму)
    - Open-source: валидный SPDX-id, например `MIT`, `Apache-2.0`.
    - Closed-source / proprietary: `license = "LicenseRef-Proprietary"`.
      `LicenseRef-*` — валидный SPDX-expression (SPDX 2.3),
      `packaging.licenses` его принимает. `license = "Proprietary"` —
      **не** SPDX, сборка падает.
  - `dependencies` (или зависимости в `requirements.in` — выбрать одно и следовать)
- `[build-system]`: `requires = ["setuptools>=68"]`, `build-backend = "setuptools.build_meta"`
- `[tool.setuptools.packages.find]` (или `py-modules`) — иначе `pip install -e .`
  падает на package discovery
- `[tool.ruff]`: `line-length = 88`, `target-version = "py312"`
- `[tool.ruff.lint]`: `select ⊇ {E, F, W, I, UP, B, C4, SIM}`
- `[tool.mypy]`: `files = [<package>]` (не `"app"`), `check_untyped_defs`,
  `warn_unused_ignores`, `ignore_missing_imports = true`
  (мягкий профиль; `strict = true` — когда пакет покрыт типами)
- `[tool.coverage.run]`: `source = [<package>]` (не `"app"`)
- `[tool.pytest.ini_options]`: `testpaths = ["tests"]`

## Профили качества и CI

### Окружение `run_checks`

`run_checks` запускает инструменты только из `.venv/bin` в корне проверяемого
проекта и показывает выбранное окружение в отчёте. Если `.venv` отсутствует,
проверки не запускаются: нельзя незаметно использовать инструменты из `PATH`
или окружения самого agent-coder. Сначала создай окружение проекта и установи
в него необходимые dev-зависимости.


### Базовый профиль (обязателен)

CI новых Python-проектов должен выполнять:

1. `ruff check .` и `ruff format --check .` — линт и проверка формата;
2. `mypy` — типы согласно `[tool.mypy].files`;
3. `pytest -q --cov --cov-report=term-missing` — тесты и отчёт покрытия.

Покрытие включается сразу, но процентный порог не задаётся scaffold: один
smoke-тест не является репрезентативной базой для quality gate. Порог вводится
в проекте отдельно, когда набор тестов действительно покрывает критичные
сценарии. CI использует одинаковые команды для всех проектов scaffold.

### Расширенный профиль (рекомендуется для приложений и публикуемых пакетов)

- `bandit -q -r .` — статические проверки безопасности Python-кода;
- `pip-audit -r requirements-dev.txt` — известные уязвимости зависимостей;
- `python -m build` — проверка сборки дистрибутива.

Инструменты расширенного профиля включены в scaffold и его CI и обязательны для
сгенерированных проектов. В существующем проекте исключение допустимо только с
обоснованием в документации проекта и согласованным изменением CI. Эти проверки
не заменяют review, управление секретами, обновления зависимостей и проверки
GitHub Actions.

### Границы детерминированного checker

`check_project_standard` проверяет структуру и декларативные настройки, включая
требуемый набор Ruff, но не подтверждает, что CI реально запустил каждую
команду или что сканеры завершились успешно. Для фактического статуса используйте
результаты CI. Новые требования к профилям добавляйте вместе с тестами checker и
scaffold.

## Конвенции

- Python 3.12+
- ruff line-length=88, target-version="py312",
  select=["E","F","W","I","UP","B","C4","SIM"]
- Пакет = snake_case от имени проекта
- coverage source = имя пакета проекта (не "app")
- База dev: ruff, uv, pytest, pytest-asyncio, pytest-cov, mypy; расширенный
  набор scaffold: bandit, pip-audit, build
- CI: ruff check . && ruff format --check . && mypy &&
  pytest -q --cov --cov-report=term-missing, затем bandit, pip-audit, build
  (mypy берёт `files` из pyproject.toml)
- Перезапуск systemd-бота: `sudo systemctl restart <проект>-bot.service`;
  на хосте с `botctl` — `sudo botctl restart <проект>-bot`
  (+ `logs`/`logs-follow`). Имя юнита — дефисы, суффикс `-bot`.

## Как применять

Создание с нуля:
1. `agent-coder scaffold --project <name>` — скелет + шаблоны + git init.
2. Проверить/дозаполнить README.md (описание проекта).
3. Сгенерировать lock: `uv pip compile --universal requirements-dev.in`.

Аудит / приведение к стандарту:
1. Вызвать check_project_standard(workspace).
2. Для аудита включить результат в отчёт; для планирования описать правки;
   при явной просьбе применить правки и проверить изменения по scope.
3. Не переписывать существующие файлы без необходимости:
   сначала read, потом edit_file.

## Что НЕ требует этого стандарта

Стандарт не зависит от имени каталога или наличия `AGENTS.md`.
Для workspace без Python-кода checker вызывается только тогда, когда
задача явно относится к созданию или настройке Python-проекта.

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
