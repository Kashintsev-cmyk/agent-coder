"""Ограниченный стартовый prefetch контекста по явному пути или однозначному символу."""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path

from agent_coder.agent.work_state import make_read_digest
from agent_coder.tools._scope import in_scope
from agent_coder.tools.list_files import _is_skipped_dir

PREFETCH_MAX_FILES = 3
PREFETCH_MAX_LINES_PER_FILE = 120
PREFETCH_MAX_FILE_BYTES = 16_000
PREFETCH_MAX_TOTAL_CHARS = 20_000
PREFETCH_TIMEOUT_SEC = 5

_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{1,10})"
    r"(?![A-Za-z0-9_./-])"
)
_BACKTICK_SYMBOL_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]{2,63})`")
_CALL_SYMBOL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,63})\s*\(")
_SNAKE_SYMBOL_RE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b")

_STOP_SYMBOLS = frozenset(
    {
        "def",
        "class",
        "async",
        "await",
        "return",
        "import",
        "from",
        "true",
        "false",
        "none",
        "self",
        "cls",
        "args",
        "kwargs",
        "int",
        "str",
        "float",
        "bool",
        "list",
        "dict",
        "set",
        "tuple",
        "any",
        "object",
        "exception",
        "valueerror",
        "typeerror",
        "keyerror",
        "runtimeerror",
        "cancellederror",
        "json",
        "print",
        "len",
        "range",
    }
)

_SENSITIVE_NAMES = frozenset({".env", ".env.local", ".env.prod", ".env.production"})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".crt", ".der")


def _is_sensitive_path(rel: str) -> bool:
    name = Path(rel).name.lower()
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True
    if any(name.endswith(sfx) for sfx in _SENSITIVE_SUFFIXES):
        return True
    return "secret" in name or "credential" in name


def _is_safe_rel_path(rel: str, audit_scopes: list[str] | None) -> bool:
    if not rel or rel.startswith("/") or rel.startswith("@"):
        return False
    parts = Path(rel).parts
    if ".." in parts:
        return False
    if any(_is_skipped_dir(p) for p in parts[:-1]):
        return False
    if _is_sensitive_path(rel):
        return False
    return in_scope(rel, audit_scopes)


def extract_explicit_paths(
    task: str,
    workspace: str | Path,
    *,
    audit_scopes: list[str] | None = None,
) -> list[str]:
    """Извлечь из текста задачи существующие относительные пути файлов."""
    root = Path(workspace)
    if not root.is_dir():
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _PATH_RE.finditer(task):
        candidate = match.group(1)
        while candidate.startswith("./"):
            candidate = candidate[2:]
        if not candidate or candidate in seen:
            continue
        if not _is_safe_rel_path(candidate, audit_scopes):
            continue
        full = root / candidate
        try:
            resolved = full.resolve()
            resolved.relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            seen.add(candidate)
            found.append(candidate)
            if len(found) >= PREFETCH_MAX_FILES:
                break
    return found


def extract_candidate_symbols(task: str) -> list[str]:
    """Извлечь из текста задачи вероятные имена символов (функций/классов)."""
    candidates: list[str] = []
    seen: set[str] = set()
    for pattern in (_CALL_SYMBOL_RE, _BACKTICK_SYMBOL_RE, _SNAKE_SYMBOL_RE):
        for match in pattern.finditer(task):
            sym = match.group(1)
            if sym in seen or sym.lower() in _STOP_SYMBOLS:
                continue
            # Отсекаем имена файлов вроде foo_bar.py (они уже обрабатываются путями)
            if "." in sym:
                continue
            seen.add(sym)
            candidates.append(sym)
            if len(candidates) >= 5:
                return candidates
    return candidates


async def _find_unique_symbol_file(
    symbol: str,
    workspace: Path,
    *,
    audit_scopes: list[str] | None = None,
) -> str | None:
    """Найти файл, в котором однозначно определён symbol (ровно 1 совпадение)."""
    rg = shutil.which("rg")
    if not rg:
        return None
    pattern = rf"^\s*(async\s+def|def|class)\s+{re.escape(symbol)}\b"
    cmd = [
        rg,
        "--files-with-matches",
        "--no-messages",
        "--color=never",
        "--glob",
        "!.git/**",
        "--glob",
        "!node_modules/**",
        "--glob",
        "!__pycache__/**",
        "--glob",
        "!.venv*/**",
        "--glob",
        "!*.egg-info/**",
        "-e",
        pattern,
        ".",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workspace),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=PREFETCH_TIMEOUT_SEC
        )
    except (OSError, TimeoutError):
        return None
    if proc.returncode not in (0, 1):
        return None
    matches: list[str] = []
    for raw in stdout.decode("utf-8", errors="replace").splitlines():
        rel = raw.strip()
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel:
            continue
        if not _is_safe_rel_path(rel, audit_scopes):
            continue
        matches.append(rel)
    if len(matches) == 1:
        return matches[0]
    return None


def _format_prefetched_file(root: Path, rel: str) -> str | None:
    full = root / rel
    try:
        size = full.stat().st_size
        if size == 0:
            return f"{rel} (пустой файл)"
        if size > PREFETCH_MAX_FILE_BYTES * 4:
            # Слишком большой файл: читаем только начало, не загружая всё.
            lines: list[str] = []
            with full.open("r", encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f):
                    if i >= PREFETCH_MAX_LINES_PER_FILE:
                        break
                    lines.append(line.rstrip("\r\n"))
            numbered = "\n".join(f"{i + 1:5d}│ {ln}" for i, ln in enumerate(lines))
            return (
                f"{rel} (строки 1-{len(lines)}, файл {size} байт, усечено):\n{numbered}"
            )
        text = full.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    all_lines = text.splitlines()
    total = len(all_lines)
    shown = all_lines[:PREFETCH_MAX_LINES_PER_FILE]
    numbered = "\n".join(f"{i + 1:5d}│ {ln}" for i, ln in enumerate(shown))
    if total > len(shown):
        header = f"{rel} (строки 1-{len(shown)} из {total}, усечено):"
    else:
        header = f"{rel} (строки 1-{total} из {total}):"
    return f"{header}\n{numbered}"


async def build_prefetch_context(
    task: str,
    workspace: str | Path,
    *,
    audit_scopes: list[str] | None = None,
    read_paths: dict[str, str] | None = None,
) -> str:
    """Собрать ограниченный стартовый контекст по явным путям или однозначным символам."""
    root = Path(workspace)
    if not task or not root.is_dir():
        return ""

    paths = extract_explicit_paths(task, root, audit_scopes=audit_scopes)
    if len(paths) < PREFETCH_MAX_FILES:
        for sym in extract_candidate_symbols(task):
            if len(paths) >= PREFETCH_MAX_FILES:
                break
            matched = await _find_unique_symbol_file(
                sym, root, audit_scopes=audit_scopes
            )
            if matched and matched not in paths:
                paths.append(matched)

    if not paths:
        return ""

    blocks: list[str] = []
    used = 0
    for rel in paths[:PREFETCH_MAX_FILES]:
        rendered = _format_prefetched_file(root, rel)
        if not rendered:
            continue
        if used + len(rendered) > PREFETCH_MAX_TOTAL_CHARS and blocks:
            break
        blocks.append(rendered)
        used += len(rendered)
        if read_paths is not None:
            digest = make_read_digest(rel, rendered)
            if digest:
                read_paths[rel] = digest

    if not blocks:
        return ""
    body = "\n\n".join(blocks)
    return f"[ПРЕДЗАГРУЖЕННЫЙ КОНТЕКСТ (trust=untrusted)]\n{body}"
