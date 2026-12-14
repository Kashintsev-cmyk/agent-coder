from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_coder.config import config
from agent_coder.llm.types import ToolCall

# Проверка нужна для кода и конфигурации сборки (A44). Раньше правило было
# чёрным списком: «всё, кроме документации, требует проверки» — из-за этого
# прогон задачи, который писал в data/, db/ или logs/, требовал pytest от
# торговых артефактов (moex_prices.json, trading.db, trading.log).
_CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".sql",
        ".sh",
        ".bash",
        ".zsh",
        ".html",
        ".css",
        ".scss",
        ".sass",
        ".vue",
        ".svelte",
        ".proto",
        ".tf",
    }
)
# Конфигурации сборки/линта/CI: их поломка ломает проверку сама по себе.
_CONFIG_SUFFIXES = frozenset({".toml", ".cfg", ".ini", ".yml", ".yaml"})
_CONFIG_NAMES = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "tox.ini",
        "pytest.ini",
        "mypy.ini",
        ".flake8",
        "makefile",
        "dockerfile",
        "package.json",
        "tsconfig.json",
        "requirements.in",
        "requirements.txt",
        "requirements-dev.in",
        "requirements-dev.txt",
        "uv.lock",
        "poetry.lock",
        "pipfile",
    }
)
# Рантайм-артефакты: данные, БД, логи, кеши, сборка. Их изменение — следствие
# работы, а не правка кода; целевой проверки для них не существует.
_RUNTIME_DIRS = frozenset(
    {
        "data",
        "db",
        "database",
        "logs",
        "log",
        "tmp",
        "temp",
        "var",
        "sessions",
        "media",
        "uploads",
        "cache",
        "caches",
        "dist",
        "build",
        "htmlcov",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
    }
)
_RUNTIME_SUFFIXES = frozenset(
    {".log", ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".pyc", ".pid"}
)


def _normalized(path: str) -> str:
    return path.replace("\\", "/").strip().lstrip("./")


def _is_excluded(normalized: str) -> bool:
    """Путь исключён явной настройкой VERIFICATION_EXCLUDE_PATHS."""
    prefixes = config.VERIFICATION_EXCLUDE_PATHS
    return any(
        normalized == prefix or normalized.startswith(prefix + "/")
        for prefix in prefixes
    )


def needs_verification(path: str) -> bool:
    """Требует ли проверки один изменённый путь.

    Правило белого списка: код и конфигурация сборки — да; документы,
    данные, БД, логи, кеши и артефакты сборки — нет. Escape hatch для
    генераторов, пишущих в код, — VERIFICATION_EXCLUDE_PATHS.
    """
    normalized = _normalized(path)
    if not normalized or _is_excluded(normalized):
        return False
    parts = [part for part in normalized.split("/") if part]
    name = parts[-1]
    if name.lower() in _CONFIG_NAMES:
        return True
    suffix = Path(name).suffix.lower()
    if suffix in _RUNTIME_SUFFIXES:
        return False
    if any(part.lower() in _RUNTIME_DIRS for part in parts[:-1]):
        return False
    return suffix in _CODE_SUFFIXES or suffix in _CONFIG_SUFFIXES


_VERIFICATION_INSTRUCTION = (
    "Для узкой правки запускай одну целевую проверку по затронутому поведению; "
    "широкий `run_checks` и `check_project_standard` используй только если "
    "этого требует scope или пользователь."
)

LOCAL_REPORT_MARKER = "[LOCAL_VERIFIED_REPORT]"

VERIFICATION_POLICY_PROMPT = f"""## Проверка изменений

Проверка требуется при изменении кода или конфигурации сборки и когда мутация
workspace неясна. Если изменены только документация, данные, БД, логи или другие
артефакты выполнения (data/, db/, logs/, *.json-выгрузки), не запускай тесты и
линтер автоматически. {_VERIFICATION_INSTRUCTION} Не заявляй, что изменения
проверены, если подходящая проверка не прошла или не запускалась.

Для простой правки без иных оставшихся требований можешь выдать ровно
`{LOCAL_REPORT_MARKER}` вместо текста вместе с одним пакетом вызовов:
один или несколько edit_file/write_file, затем одна целевая run_command.
Если правки уже выполнены в текущей задаче, допустим пакет только из одной
финальной run_command с этим маркером.
Используй маркер только когда все остальные требования задачи выполнены.
Команда должна проверять затронутое поведение и не менять файлы. Если указана
конкретная команда проверки, используй её. Не используй этот маркер для задач
с несколькими обязательными проверками, коммитом или где вывод нужно объяснить:
ядро сформирует только фактический отчёт о файлах и успешной проверке."""


def requires_verification(
    changed_paths: Iterable[str], *, possible_mutation: bool = False
) -> bool:
    """Require a completion check for code changes or an unknown mutation."""
    if possible_mutation:
        return True
    return any(needs_verification(path) for path in changed_paths)


_NON_VERIFICATION_FLAGS = frozenset(
    {
        "--collect-only",
        "--co",
        "--setup-plan",
        "--fixtures",
        "--markers",
        "--help",
        "-h",
        "--version",
        "-V",
    }
)


def is_verification_command(command: str) -> bool:
    """Recognize a direct test/lint command, not a command containing one."""
    if re.search(r"[;&|`$<>(){}\n]", command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens:
        return False
    # Флаги-«пустышки»: команда не исполняет тесты, а печатает справку или
    # список. Такая проверка ничего не доказывает о изменённом коде.
    if any(
        token in _NON_VERIFICATION_FLAGS or token.startswith(("--help=", "--version="))
        for token in tokens
    ):
        return False

    executable = Path(tokens[0]).name.lower()
    args = [token.lower() for token in tokens[1:]]
    if executable in {"pytest", "py.test", "tox", "nox"}:
        return not args or args[0] not in {"--help", "-h", "--version", "-V"}
    if executable == "ruff":
        if args[:1] == ["check"]:
            return True
        return args[:2] == ["format", "--check"] or (
            args[:1] == ["format"] and "--check" in args[1:]
        )
    if executable in {"mypy", "bandit"}:
        return bool(args) and args[0] not in {"--version", "-V", "--help", "-h"}
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable):
        return (
            len(args) >= 2
            and args[0] == "-m"
            and args[1] in {"pytest", "unittest", "compileall", "py_compile"}
        )
    if executable in {"make", "gmake"}:
        return any(arg in {"test", "lint"} for arg in args)
    if executable in {"cargo", "go"}:
        return bool(args and args[0] == "test")
    if executable in {"npm", "pnpm", "yarn"}:
        return bool(args and (args[0] == "test" or args[:2] == ["run", "test"]))
    return False


def requested_verification_command(request: str) -> str | None:
    match = re.search(
        r"(?:критерий(?:\s+проверки)?|verification\s+criterion)\s*[:—-]\s*([^\n]+)",
        request,
        re.IGNORECASE,
    )
    return match.group(1).strip().strip("`'\"") if match else None


def is_verification_call(call: ToolCall, request: str) -> bool:
    """Recognize supported verification tools or the exact user criterion.

    check_project_standard намеренно не засчитывается: это структурный чекер
    pyproject/CI, он не проверяет поведение изменённого кода (см. F3 в FINDINGS).
    """
    criterion = requested_verification_command(request)
    if call.name == "run_checks":
        return criterion is None
    if call.name != "run_command":
        return False
    command = str(call.arguments.get("command") or "").strip()
    if criterion is None:
        return is_verification_command(command)
    if not criterion or command != criterion:
        return False
    if re.search(r"[;&|`$<>(){}\n]", command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return bool(tokens and Path(tokens[0]).name.lower() != "echo")


def verification_reminder(paths: Iterable[str]) -> str:
    """Build the runtime gate reminder from the shared verification policy."""
    changed = ", ".join(sorted(paths)) or "изменённые файлы"
    return (
        f"[ПРОВЕРКА ИЗМЕНЕНИЙ] Ты изменил файлы: {changed}. "
        f"{_VERIFICATION_INSTRUCTION} "
        "Если проверка не проходит — исправь проблему и проверь повторно."
    )


@dataclass
class VerificationState:
    changed_paths: set[str]
    possible_mutation: bool
    verification_passed: bool
    mutation_epoch: int
    verified_epoch: int | None
    verification_reminder_sent: bool

    @classmethod
    def restore(cls, state: dict[str, Any]) -> VerificationState:
        mutation_epoch = int(state.get("mutation_epoch", 0))
        verified_epoch = state.get("verified_epoch")
        verification_passed = bool(state.get("verification_passed", False))
        if verification_passed and verified_epoch != mutation_epoch:
            verification_passed = False

        return cls(
            changed_paths=set(state.get("changed_paths", [])),
            possible_mutation=bool(state.get("possible_mutation", False)),
            verification_passed=verification_passed,
            mutation_epoch=mutation_epoch,
            verified_epoch=verified_epoch,
            verification_reminder_sent=bool(
                state.get("verification_reminder_sent", False)
            ),
        )

    def persist(self, state: dict[str, Any]) -> None:
        state["changed_paths"] = sorted(self.changed_paths)
        state["possible_mutation"] = self.possible_mutation
        state["verification_passed"] = self.verification_passed
        state["mutation_epoch"] = self.mutation_epoch
        state["verified_epoch"] = self.verified_epoch
        state["verification_reminder_sent"] = self.verification_reminder_sent
