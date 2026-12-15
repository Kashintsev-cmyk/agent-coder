"""Инструмент: поиск по проекту через ripgrep."""

from __future__ import annotations

import asyncio
import shutil
from typing import Any

from agent_coder import workspace_lock
from agent_coder.tools._read_target import resolve_read_target
from agent_coder.tools.list_files import SKIP_DIRS, SKIP_PREFIXES, SKIP_SUFFIXES
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)

MAX_MATCHES = 200
# Строка совпадения в LLM: длинная строка (минифицированный JS,
# сгенерированный код) иначе раздувает ответ в разы.
MAX_MATCH_LINE_CHARS = 300
# Контекст вокруг совпадения: модель иначе делает отдельный read_file,
# чтобы увидеть окружающий код, — это лишний раунд на каждую находку.
MAX_CONTEXT = 8
# Границы вывода: с контекстом строк становится в (2*context+1) раз больше.
MAX_OUTPUT_LINES = 400
MAX_OUTPUT_CHARS = 20000


def _int_arg(args: dict[str, Any], name: str, default: int, lo: int, hi: int) -> int:
    """Целочисленный аргумент с зажимом в [lo, hi]; мусор → default."""
    raw = args.get(name, default)
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def _trim_lines(
    lines: list[str], budget: int, max_chars: int = MAX_OUTPUT_CHARS
) -> list[str]:
    """Обрезать вывод по строкам и символам, добавив подсказку как сузить."""
    out: list[str] = []
    total = 0
    for line in lines:
        if len(out) >= budget or total + len(line) > max_chars:
            break
        out.append(line)
        total += len(line) + 1
    if len(out) < len(lines):
        out.append(
            f"... (обрезано: {len(out)} из {len(lines)} строк; "
            "сузьте query/glob/path или поднимите max_results)"
        )
    return out


def _clip_match_line(line: str, limit: int = MAX_MATCH_LINE_CHARS) -> str:
    if len(line) <= limit:
        return line
    return f"{line[:limit]}…[+{len(line) - limit} симв.]"


TIMEOUT_SEC = 60


def _error(output: str) -> ToolExecutionResult:
    return ToolExecutionResult(output, ToolStatus.ERROR)


def _ok(output: str, facts: tuple[str, ...] = ()) -> ToolExecutionResult:
    return ToolExecutionResult(
        output,
        ToolStatus.SUCCESS_NO_CHANGE,
        discovery_facts=facts,
    )


async def _execute_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    query = args.get("query", "").strip()
    if not query:
        return _error("Ошибка: пустой query")

    rg = shutil.which("rg")
    if not rg:
        return _error("Ошибка: ripgrep (rg) не найден на сервере")

    raw_path = (args.get("path") or ".").strip() or "."

    route, error = resolve_read_target(ctx, raw_path)
    if route is None:
        return _error(f"Ошибка: {error}")
    base = route.root
    target = route.path

    context = _int_arg(args, "context", 0, 0, MAX_CONTEXT)
    limit = _int_arg(args, "max_results", MAX_MATCHES, 1, MAX_MATCHES)
    count_only = bool(args.get("count_only", False)) and not args.get(
        "files_only", False
    )

    cmd = [
        rg,
        "--line-number",
        "--no-heading",
        "--color=never",
    ]
    if context:
        cmd.extend(["-C", str(context)])
    # Ограничение rg --max-count применяется отдельно к каждому файлу; общий
    # лимит совпадений применяем ниже после получения вывода.
    # B9.5: не искать в кешах/venv — 3e2513be: rg отдавал .mypy_cache/
    # .venv310/ (модель жгла токены на мусор).
    for skip in sorted(SKIP_DIRS | set(SKIP_PREFIXES)):
        cmd.extend(["--glob", f"!{skip}/**"])
    for skip in sorted(SKIP_SUFFIXES):
        cmd.extend(["--glob", f"!*{skip}/**"])
    if args.get("files_only", False):
        cmd.append("--files-with-matches")
    elif count_only:
        cmd.append("--count-matches")
    else:
        # JSON позволяет отличить совпадения от контекстных строк и применить
        # max_results глобально, а не отдельно для каждого файла.
        cmd.append("--json")
    if args.get("fixed_strings", True):
        cmd.append("--fixed-strings")
    glob = args.get("glob")
    if glob:
        cmd.extend(["--glob", glob])
    # `--` перед позиционными — защита от query/path, начинающихся с `-`
    cmd.extend(["--", query, str(target)])

    proc = await workspace_lock.spawn(
        *cmd,
        cwd=base,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT_SEC)
    except asyncio.CancelledError:
        workspace_lock.kill(proc)
        await proc.wait()
        raise
    except TimeoutError:
        try:
            workspace_lock.kill(proc)
            await proc.wait()
        except Exception:  # nosec B110
            pass
        return _error(f"search: таймаут {TIMEOUT_SEC}с (ripgrep не завершился)")
    stdout = out.decode("utf-8", errors="replace").strip()
    if route.external and stdout:
        stdout = stdout.replace(str(route.root), route.label)
    if not stdout:
        if proc.returncode == 1:
            return _ok(f"Ничего не найдено по запросу: {query!r}")
        return _error(
            f"rg завершился с кодом {proc.returncode}: {err.decode(errors='replace')}"
        )

    if count_only or args.get("files_only", False):
        lines = stdout.splitlines()
    else:
        import json

        lines = []
        match_count = 0
        truncated = False
        for raw_line in stdout.splitlines():
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            data = event.get("data", {})
            if event.get("type") == "match":
                if match_count >= limit:
                    truncated = True
                    break
                match_count += 1
                item = data.get("lines", {}).get("text", "").rstrip("\n")
                path = data.get("path", {}).get("text", "")
                line_number = data.get("line_number", 0)
                lines.append(f"{path}:{line_number}:{_clip_match_line(item)}")
            elif event.get("type") == "context":
                item = data.get("lines", {}).get("text", "").rstrip("\n")
                path = data.get("path", {}).get("text", "")
                line_number = data.get("line_number", 0)
                lines.append(f"{path}-{line_number}-{_clip_match_line(item)}")

        original_lines = set(lines)
        lines = _trim_lines(lines, MAX_OUTPUT_LINES if context else limit)
        facts = tuple(line for line in lines if line in original_lines)
        if truncated:
            lines.append("... (достигнут общий лимит max_results)")
        return _ok("\n".join(lines), facts)

    budget = MAX_OUTPUT_LINES if context else limit
    original_lines = set(lines)
    visible = _trim_lines(lines, budget)
    facts = tuple(line for line in visible if line in original_lines)
    return _ok("\n".join(visible), facts)


async def _execute(args: dict[str, Any], ctx: ToolContext) -> str:
    """Совместимая обёртка: текст результата без структуры."""
    return (await _execute_result(args, ctx)).output


search_tool = Tool(
    name="search",
    description=(
        "Поиск текста по проекту (ripgrep). Возвращает строки в формате "
        "'файл:строка:содержимое'. По умолчанию — поиск подстроки, не regex. "
        "context>0 отдаёт окружающие строки (строки контекста — через '-'), "
        "поэтому отдельное чтение файла часто не нужно."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Что искать"},
            "path": {"type": "string", "description": "Где искать (по умолчанию '.')"},
            "glob": {
                "type": "string",
                "description": "Glob-фильтр файлов, напр. '*.py'",
            },
            "files_only": {
                "type": "boolean",
                "description": "Вернуть только пути файлов с совпадениями",
            },
            "fixed_strings": {
                "type": "boolean",
                "description": "Считать query буквальной строкой (по умолчанию true)",
            },
            "context": {
                "type": "integer",
                "description": "Строк контекста вокруг совпадения, 0..8 (0 — только совпадения)",
            },
            "max_results": {
                "type": "integer",
                "description": "Общий лимит совпадений, 1..200 (по умолчанию 200)",
            },
            "count_only": {
                "type": "boolean",
                "description": "Вернуть число совпадений по файлам вместо строк",
            },
        },
        "required": ["query"],
    },
    executor=_execute_result,
    read_only=True,
)
