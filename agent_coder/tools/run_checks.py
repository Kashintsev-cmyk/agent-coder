"""Широкий набор проверок проекта: Ruff, pytest, mypy и Bandit."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from agent_coder.isolated_tests import check_allowed, run_suite
from agent_coder.project_profile import is_v2, read_pyproject
from agent_coder.shell_runner import clean_env, run_shell
from agent_coder.tools.autonomous import admitted
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)

# Таймауты: ruff быстрый, pytest — как у run_command.
RUFF_TIMEOUT = 60
PYTEST_TIMEOUT = 300
MYPY_TIMEOUT = 180
BANDIT_TIMEOUT = 180
MAX_OUTPUT = 30_000

# Фиксированный набор (B9.2h): флаги --no-cache / -p no:cacheprovider —
# чтобы проверки не писали .ruff_cache/.pytest_cache вAudited репозиторий.
# M3 (8f0cd848): `--noconftest` — чужой conftest.py в audited workspace не
# импортируется (RCE-вектор закрыт). `env=clean_env()` — секреты бота не
# утекают в subprocess (whitelist PATH/HOME/LANG/PYTHONPATH/...).
#
# F-series: mypy и bandit идут в CI (.github/workflows/ci.yml), но в цепочке
# проверок агента их не было — сессии их не запускали и не видели результата.
# Теперь есть. Оба «мягкие» (soft=True): аудируемый проект может не иметь
# mypy/bandit или конфига — это не провал проверки, а «неприменимо», и
# помечается отдельно, чтобы не выглядело как зелёный результат.
_COMMON_CHECKS: list[tuple[str, int, bool]] = [
    ("ruff check --no-cache .", RUFF_TIMEOUT, False),
    ("pytest -p no:cacheprovider --noconftest -q", PYTEST_TIMEOUT, False),
]
_V2_CHECKS = [
    *_COMMON_CHECKS,
    ("mypy", MYPY_TIMEOUT, False),
    ("python3 -m bandit -q -r src", BANDIT_TIMEOUT, False),
]
_CHECKS = [
    *_COMMON_CHECKS,
    ("mypy .", MYPY_TIMEOUT, True),
    ("python3 -m bandit -r . -c bandit.yaml", BANDIT_TIMEOUT, True),
]

# Признаки того, что инструмент в проекте не настроен/не установлен —
# тогда строка помечается «пропущено», а не «успех».
_SKIP_MARKERS = (
    "no module named bandit",
    "mypy: not found",
    "no module named mypy",
    "command not found",
    "error: cannot find implementation or library stub",
    "[tool.bandit]",
    # bandit без bandit.yaml в проекте: exit=2 + "bandit.yaml : Could not read
    # config file" (живой probe 2026-11-21). Это отсутствие настройки, а не
    # найденная проблема — иначе чужой проект получил бы ложный «провал».
    "could not read config file",
)


_PROJECT_BINARIES = {
    "ruff": "ruff",
    "pytest": "pytest",
    "mypy": "mypy",
    "python3": "python",
}


def _project_command(cmd: str, venv_bin: Path) -> str:
    """Использовать исполняемый файл из .venv проверяемого проекта."""
    executable, separator, arguments = cmd.partition(" ")
    project_executable = venv_bin / _PROJECT_BINARIES[executable]
    command = shlex.quote(str(project_executable))
    return f"{command}{separator}{arguments}" if separator else command


def _is_not_configured(result: Any) -> bool:
    """Инструмент не установлен/не настроен в аудируемом проекте.

    Отличаем «нечего проверять» от «проверка провалена»: иначе отсутствие
    mypy в чужом проекте выглядело бы как найденная проблема.
    """
    blob = f"{result.stdout}\n{result.stderr}".lower()
    return any(marker in blob for marker in _SKIP_MARKERS)


async def _isolated_result(ctx: ToolContext) -> ToolExecutionResult:
    try:
        workspace, lease = admitted(ctx)
        ok, output = await run_suite(workspace, lease, "preflight")
        parts = ["Изолированные проверки проекта (bwrap)", output]
        if not ok:
            return ToolExecutionResult(
                "\n\n".join(parts), ToolStatus.ERROR, exit_code=1
            )
        data, _ = read_pyproject(workspace)
        v2 = is_v2(data or {})
        checks = [
            ("ruff", False),
            ("pytest", False),
            ("mypy-v2" if v2 else "mypy-legacy", not v2),
            ("bandit-v2" if v2 else "bandit-legacy", not v2),
        ]
        failed = False
        for check, soft in checks:
            ok, output = await run_suite(workspace, lease, check)
            if (
                not ok
                and soft
                and not output.startswith("Sandbox preflight")
                and any(marker in output.lower() for marker in _SKIP_MARKERS)
            ):
                parts.append(f"{check}: пропущено — инструмент не настроен")
                continue
            failed |= not ok
            parts.append(output)
        return ToolExecutionResult(
            "\n\n".join(parts),
            ToolStatus.ERROR if failed else ToolStatus.SUCCESS_NO_CHANGE,
            exit_code=1 if failed else 0,
        )
    except (OSError, RuntimeError, ValueError):
        return ToolExecutionResult(
            "Изолированные проверки недоступны; обычный shell не запускался.",
            ToolStatus.ERROR,
            exit_code=1,
        )


async def _execute_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    workspace = Path(ctx.workspace).resolve()
    if check_allowed(workspace, True):
        return await _isolated_result(ctx)
    project_venv = workspace / ".venv"
    if not project_venv.is_dir():
        return ToolExecutionResult(
            "Окружение проверок: .venv в корне проекта отсутствует "
            f"({project_venv}). Проверки не запускались; PATH не использовался.",
            ToolStatus.ERROR,
            exit_code=1,
        )

    project_venv = project_venv.resolve()
    venv_bin = project_venv / "bin"
    # Failed checks are errors, so the ACT completion gate cannot treat a
    # report containing failed tests/lint as successful verification.
    parts: list[str] = [f"Окружение проверок проекта: {project_venv}"]
    failed = False
    data, _ = read_pyproject(workspace)
    checks = _V2_CHECKS if is_v2(data or {}) else _CHECKS
    for cmd, timeout, soft in checks:
        project_cmd = _project_command(cmd, venv_bin)
        env = clean_env()
        env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}".rstrip(":")
        result = await run_shell(
            project_cmd,
            cwd=workspace,
            timeout=timeout,
            max_bytes=MAX_OUTPUT,
            mask=True,
            env=env,  # Секреты бота исключены; .venv проекта первая в PATH.
        )
        header = f"$ {project_cmd}"
        if result.timed_out:
            failed = True
            parts.append(f"{header}\nПрерван по таймауту ({timeout}с)")
            continue
        if result.error:
            failed = True
            parts.append(f"{header}\nОшибка запуска: {result.error}")
            continue
        body = result.stdout.strip() or "(нет вывода)"
        if result.stderr.strip():
            body += f"\n--- stderr ---\n{result.stderr.strip()}"
        if soft and result.returncode != 0 and _is_not_configured(result):
            parts.append(f"{header}\nпропущено: инструмент не настроен в проекте")
            continue
        if result.returncode != 0:
            failed = True
        parts.append(f"{header}\nexit code: {result.returncode}\n{body}")
    return ToolExecutionResult(
        "\n\n".join(parts),
        ToolStatus.ERROR if failed else ToolStatus.SUCCESS_NO_CHANGE,
        exit_code=1 if failed else 0,
    )


async def _execute(args: dict[str, Any], ctx: ToolContext) -> str:
    """Совместимая обёртка: текст результата без структуры."""
    return (await _execute_result(args, ctx)).output


run_checks_tool = Tool(
    name="run_checks",
    description=(
        "Широкий набор проверок проекта: ruff check, полный pytest, mypy и "
        "Bandit (если настроены). Ничего не меняет и не пишет кэш-файлы. Это "
        "не полный CI: здесь нет ruff format, dependency audit и сборки пакета. "
        "Для узкой правки предпочитай целевой тест или линтер; запускай этот "
        "набор, когда широкая проверка уместна."
    ),
    parameters={"type": "object", "properties": {}},
    executor=_execute_result,
    # pytest исполняет код проекта; проверки могут иметь побочные эффекты.
    # Перед запуском требуется явное подтверждение пользователя.
    requires_approval=True,
    read_only=True,
)
