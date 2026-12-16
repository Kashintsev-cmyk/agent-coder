# @project@

Тип @kind@ · назначение @purpose@ · стадия @stage@ · БД @database@ · запуск @deploy@.
Код в `src/@package@/`, тесты в `tests/`. См. [эксплуатацию](docs/operations.md).

## Окружение

Нужны uv и Python @python@. При первом создании выполни `uv lock`, сохрани
uv.lock в Git. После клонирования и для повторной установки используй

    uv sync --locked --group dev
    source .venv/bin/activate

## Запуск

@run@

## Проверки

    ruff check .
    ruff format --check .
    mypy
    pytest -q --cov --cov-report=term-missing
    bandit -q -r src
    pip-audit --skip-editable
    python -m build
