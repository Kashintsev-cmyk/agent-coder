"""Ограниченный стартовый prefetch контекста по явному пути или однозначному символу."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from contextlib import suppress
from pathlib import Path

from agent_coder.agent.work_state import make_read_digest
from agent_coder.tools._python_ast import (
    AstParseResult,
    SymbolDef,
    build_class_context_header,
    parse_python_symbols,
    resolve_symbol,
)
from agent_coder.tools.list_files import _is_skipped_dir

PREFETCH_MAX_FILES = 3
PREFETCH_MAX_LINES_PER_FILE = 120
PREFETCH_SYMBOL_CONTEXT_BEFORE = 15
PREFETCH_MAX_FILE_BYTES = 16_000
PREFETCH_MAX_LINE_CHARS = 1_000
PREFETCH_MAX_SCAN_BYTES = 2 * 1024 * 1024
PREFETCH_MAX_TOTAL_CHARS = 20_000
PREFETCH_TIMEOUT_SEC = 5
PREFETCH_MAX_SEARCH_OUTPUT_BYTES = 256 * 1024

_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{1,10})"
    r"(?![A-Za-z0-9_./-])"
)
_QUALIFIED_RE = re.compile(r"(?<![\w./])([A-Z]\w*(?:\.\w+)+)(?![\w./])")
_FILE_SUFFIXES = frozenset(
    [
        "py",
        "pyi",
        "md",
        "rst",
        "txt",
        "json",
        "jsonl",
        "yaml",
        "yml",
        "toml",
        "ini",
        "cfg",
        "csv",
        "xml",
        "html",
        "css",
        "js",
        "ts",
        "sql",
        "sh",
        "log",
    ]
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


def _is_safe_rel_path(rel: str) -> bool:
    if not rel or rel.startswith("/") or rel.startswith("@"):
        return False
    parts = Path(rel).parts
    if ".." in parts:
        return False
    if any(_is_skipped_dir(p) for p in parts[:-1]):
        return False
    return not _is_sensitive_path(rel)


def _resolve_safe_file(root: Path, rel: str) -> Path | None:
    """Проверить исходный и разрешённый путь перед чтением."""
    if not _is_safe_rel_path(rel):
        return None

    try:
        base = root.resolve()
        resolved = (base / rel).resolve(strict=True)
        canonical = resolved.relative_to(base).as_posix()

        if not _is_safe_rel_path(canonical):
            return None
        if not resolved.is_file():
            return None

        return resolved
    except (OSError, ValueError, RuntimeError):
        return None


def extract_explicit_paths(
    task: str,
    workspace: str | Path,
) -> list[str]:
    """Извлечь из текста задачи существующие относительные пути файлов."""
    root = Path(workspace)
    if not root.is_dir():
        return []
    found: list[str] = []
    seen: set[Path] = set()
    for match in _PATH_RE.finditer(task):
        candidate = match.group(1)
        while candidate.startswith("./"):
            candidate = candidate[2:]
        resolved = _resolve_safe_file(root, candidate)
        if resolved is None or resolved in seen:
            continue
        seen.add(resolved)
        found.append(candidate)
        if len(found) >= PREFETCH_MAX_FILES:
            break
    return found


def extract_candidate_symbols(task: str, *, paths: set[str] | None = None) -> list[str]:
    """Извлечь из текста задачи вероятные имена символов (функций/классов)."""

    def mask_file(match: re.Match[str]) -> str:
        name = match.group(1)
        if paths and name in paths:
            return " "
        if task.startswith("(", match.end()):
            return name
        if "/" in name or name.rsplit(".", 1)[-1].lower() in _FILE_SUFFIXES:
            return " "
        return name

    task = _PATH_RE.sub(mask_file, task)
    candidates: list[str] = []
    seen: set[str] = set()
    for match in _QUALIFIED_RE.finditer(task):
        name = match.group(1)
        if name not in seen:
            candidates.append(name)
            seen.update(name.split("."))
            seen.add(name)
            if len(candidates) >= 5:
                return candidates
    for pattern in (_CALL_SYMBOL_RE, _BACKTICK_SYMBOL_RE, _SNAKE_SYMBOL_RE):
        for match in pattern.finditer(task):
            sym = match.group(1)
            if sym in seen or sym.lower() in _STOP_SYMBOLS:
                continue
            seen.add(sym)
            candidates.append(sym)
            if len(candidates) >= 5:
                return candidates
    return candidates


async def _find_unique_symbol_location(
    symbol: str,
    workspace: Path,
    *,
    timeout: float | None = None,
) -> tuple[str, int] | None:
    """Найти единственное безопасное определение: путь и номер строки."""
    timeout = PREFETCH_TIMEOUT_SEC if timeout is None else timeout
    if timeout <= 0:
        return None

    rg = shutil.which("rg")
    if not rg:
        return None
    pattern = rf"^\s*(async\s+def|def|class)\s+{re.escape(symbol)}\b"
    cmd = [
        rg,
        "--no-config",
        "--json",
        "--max-count=2",
        "--max-columns=1000",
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
    proc: asyncio.subprocess.Process | None = None

    try:
        async with asyncio.timeout(timeout):
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )

            if proc.stdout is None:
                return None

            output = bytearray()

            while True:
                remaining = PREFETCH_MAX_SEARCH_OUTPUT_BYTES - len(output)
                chunk = await proc.stdout.read(min(8192, remaining + 1))

                if not chunk:
                    break

                if len(chunk) > remaining:
                    return None

                output.extend(chunk)

            await proc.wait()

    except (OSError, TimeoutError):
        return None

    finally:
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()

            # Освобождаем pipe без накопления остатка вывода.
            if proc.stdout is not None:
                while await proc.stdout.read(8192):
                    pass
            await proc.wait()

    stdout = bytes(output)

    if proc.returncode not in (0, 1):
        return None
    matches: list[tuple[str, int]] = []

    for raw in stdout.splitlines():
        try:
            event = json.loads(raw)
            if event.get("type") != "match":
                continue

            data = event["data"]
            rel = data["path"].get("text")
            line = data["line_number"]

            if not isinstance(rel, str):
                return None
            if type(line) is not int or line < 1:
                return None

            while rel.startswith("./"):
                rel = rel[2:]

            if _resolve_safe_file(workspace, rel) is None:
                continue

            matches.append((rel, line))

            # Два определения — неоднозначность,
            # даже если они находятся в одном файле.
            if len(matches) > 1:
                return None

        except (ValueError, KeyError, TypeError, AttributeError):
            return None

    if len(matches) == 1:
        return matches[0]
    return None


def _parse_target(path: Path) -> AstParseResult | None:
    try:
        if path.stat().st_size > PREFETCH_MAX_SCAN_BYTES:
            return None
        with path.open("rb") as stream:
            data = stream.read(PREFETCH_MAX_SCAN_BYTES)
        if len(data) != path.stat().st_size:
            return None
        return parse_python_symbols(data)
    except OSError:
        return None


def _format_symbol(
    rel: str, parsed: AstParseResult, symbol: SymbolDef, max_chars: int
) -> str | None:
    first = max(
        symbol.start_line, symbol.definition_line - PREFETCH_MAX_LINES_PER_FILE + 1
    )
    last = min(symbol.end_line, first + PREFETCH_MAX_LINES_PER_FILE - 1)

    def numbered(i: int, line: str) -> str:
        if len(line) > PREFETCH_MAX_LINE_CHARS:
            line = line[:PREFETCH_MAX_LINE_CHARS] + " … [строка усечена]"
        return f"{i:5d}│ {line}"

    def fits(text: str) -> bool:
        return len(text) <= max_chars and len(text.encode()) <= PREFETCH_MAX_FILE_BYTES

    body = [numbered(i, parsed.lines[i - 1]) for i in range(first, last + 1)]
    while body:
        suffix = (
            ", усечено" if last < symbol.end_line or first > symbol.start_line else ""
        )
        header = f"{rel} (строки {first}-{last} из {len(parsed.lines)}{suffix}):"
        rendered = "\n".join([header, *body])
        if fits(rendered):
            context = build_class_context_header(parsed, symbol)
            if context and len(context) + len(body) + 1 <= PREFETCH_MAX_LINES_PER_FILE:
                extra = [numbered(i, line) for i, line in context]
                expanded = "\n".join([header, *extra, "    …", *body])
                if fits(expanded):
                    return expanded
            return rendered
        if last > symbol.definition_line:
            body.pop()
            last -= 1
        elif first < symbol.definition_line:
            body.pop(0)
            first += 1
        else:
            break
    return None


def _format_prefetched_file(
    root: Path,
    rel: str,
    *,
    target_line: int | None = None,
    max_chars: int = PREFETCH_MAX_TOTAL_CHARS,
) -> str | None:
    full = _resolve_safe_file(root, rel)
    if full is None or max_chars <= 0:
        return None
    if target_line is not None and target_line < 1:
        return None

    start_line = max(1, (target_line or 1) - PREFETCH_SYMBOL_CONTEXT_BEFORE)
    lines: list[tuple[int, str]] = []
    scanned = 0
    line_number = 0
    eof = False
    clipped = False

    try:
        size = full.stat().st_size
        if size == 0:
            if target_line is not None:
                return None
            empty = f"{rel} (пустой файл)"
            if (
                len(empty) <= max_chars
                and len(empty.encode("utf-8")) <= PREFETCH_MAX_FILE_BYTES
            ):
                return empty
            return None

        with full.open("rb") as f:
            while scanned < PREFETCH_MAX_SCAN_BYTES:
                remaining = PREFETCH_MAX_SCAN_BYTES - scanned
                raw = f.readline(remaining + 1)
                if not raw:
                    eof = True
                    break

                scanned += len(raw)
                if scanned > PREFETCH_MAX_SCAN_BYTES:
                    break

                line_number += 1

                if line_number < start_line:
                    continue

                if len(lines) >= PREFETCH_MAX_LINES_PER_FILE:
                    # Для небольших файлов сохраняем точное число строк.
                    if size <= PREFETCH_MAX_FILE_BYTES * 4:
                        continue
                    break

                decoded = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if len(decoded) > PREFETCH_MAX_LINE_CHARS:
                    decoded = decoded[:PREFETCH_MAX_LINE_CHARS] + " … [строка усечена]"
                    clipped = True

                lines.append((line_number, decoded))

    except OSError:
        return None

    if not lines:
        return None

    if target_line is not None and not (lines[0][0] <= target_line <= lines[-1][0]):
        return None

    def render() -> str:
        first = lines[0][0]
        last = lines[-1][0]
        truncated = clipped or first > 1 or not eof or last < line_number
        suffix = ", усечено" if truncated else ""

        if eof:
            header = f"{rel} (строки {first}-{last} из {line_number}{suffix}):"
        else:
            header = f"{rel} (строки {first}-{last}, файл {size} байт, усечено):"

        numbered = "\n".join(f"{i:5d}│ {ln}" for i, ln in lines)
        return f"{header}\n{numbered}"

    while lines:
        rendered = render()

        if (
            len(rendered) <= max_chars
            and len(rendered.encode("utf-8")) <= PREFETCH_MAX_FILE_BYTES
        ):
            return rendered

        clipped = True

        if target_line is not None and lines[0][0] < target_line:
            lines.pop(0)
        elif target_line is None or lines[-1][0] > target_line:
            lines.pop()
        else:
            return None

    return None


async def build_prefetch_context(
    task: str,
    workspace: str | Path,
    *,
    read_paths: dict[str, str] | None = None,
) -> str:
    """Собрать ограниченный стартовый контекст по явным путям или однозначным символам."""
    root = Path(workspace)
    if not task or not root.is_dir():
        return ""

    paths = extract_explicit_paths(task, root)
    explicit_paths = set(paths)

    seen_files = {
        resolved: rel
        for rel in paths
        if (resolved := _resolve_safe_file(root, rel)) is not None
    }
    target_lines: dict[str, int] = {}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PREFETCH_TIMEOUT_SEC

    indexes: dict[Path, AstParseResult | None] = {}

    async def index_for(path: Path) -> AstParseResult | None:
        if path.suffix != ".py":
            return None
        if path not in indexes and loop.time() < deadline:
            try:
                async with asyncio.timeout_at(deadline):
                    indexes[path] = await asyncio.to_thread(_parse_target, path)
            except TimeoutError:
                return None
        return indexes.get(path)

    for sym in extract_candidate_symbols(task, paths=explicit_paths):
        if len(paths) >= PREFETCH_MAX_FILES and all(
            rel in target_lines for rel in paths
        ):
            break

        found = False
        for rel in paths:
            if rel not in explicit_paths or rel in target_lines:
                continue
            path = _resolve_safe_file(root, rel)
            parsed = await index_for(path) if path else None
            if parsed and not parsed.error:
                lookup = resolve_symbol(parsed, sym)
                if lookup.status == "found":
                    target_lines[rel] = lookup.candidates[0].definition_line
                    found = True
        if found:
            continue
        remaining_time = deadline - loop.time()
        if remaining_time <= 0:
            break

        location = await _find_unique_symbol_location(
            sym.rsplit(".", 1)[-1], root, timeout=remaining_time
        )
        if location is None:
            continue

        matched, line = location
        resolved = _resolve_safe_file(root, matched)
        if resolved is None:
            continue

        if "." in sym:
            if resolved.suffix != ".py":
                continue
            parsed = await index_for(resolved)
            if (
                parsed
                and not parsed.error
                and not any(
                    s.qualname == sym and s.definition_line == line
                    for s in parsed.symbols
                )
            ):
                continue
        existing = seen_files.get(resolved)
        if existing is not None:
            target_lines.setdefault(existing, line)
            continue

        if len(paths) >= PREFETCH_MAX_FILES:
            continue

        seen_files[resolved] = matched
        paths.append(matched)
        target_lines[matched] = line

    if not paths:
        return ""

    prefix = "[ПРЕДЗАГРУЖЕННЫЙ КОНТЕКСТ (trust=untrusted)]\n"
    blocks: list[str] = []
    used = len(prefix)

    for rel in paths[:PREFETCH_MAX_FILES]:
        separator = 2 if blocks else 0
        remaining = PREFETCH_MAX_TOTAL_CHARS - used - separator

        if remaining <= 0:
            break

        target = target_lines.get(rel)
        resolved = _resolve_safe_file(root, rel)
        parsed = await index_for(resolved) if resolved and target else None
        symbol = (
            next((s for s in parsed.symbols if s.definition_line == target), None)
            if parsed
            else None
        )
        if parsed and symbol and _resolve_safe_file(root, rel) == resolved:
            rendered = _format_symbol(rel, parsed, symbol, remaining)
        else:
            rendered = _format_prefetched_file(
                root, rel, target_line=target, max_chars=remaining
            )
        if not rendered and rel in explicit_paths and rel in target_lines:
            rendered = _format_prefetched_file(root, rel, max_chars=remaining)

        if not rendered:
            continue

        blocks.append(rendered)
        used += separator + len(rendered)
        if read_paths is not None:
            digest = make_read_digest(rel, rendered)
            if digest:
                read_paths[rel] = digest

    if not blocks:
        return ""
    body = "\n\n".join(blocks)
    return prefix + body
