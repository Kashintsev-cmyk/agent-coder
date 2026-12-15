"""Инструмент: чтение файла."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import Any

from agent_coder.config import config
from agent_coder.tools._python_ast import (
    MAX_AST_PARSE_BYTES,
    AstParseResult,
    SymbolDef,
    parse_python_symbols,
    resolve_symbol,
)
from agent_coder.tools._read_target import resolve_read_target
from agent_coder.tools.registry import (
    ReadFragment,
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)


def _env_int(name: str, default: int, *, lo: int, hi: int) -> int:
    """Лимит из окружения, с клампом в [lo, hi].

    Индустриальный стандарт: лимиты чтения должны быть настраиваемыми
    (cline#13263 — «limits should be configurable»), но с жёстким потолком,
    чтобы конфиг не мог вкачать 10 МБ в контекст одной строкой.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(lo, min(hi, val))


# MAX_BYTES контролирует объём возвращаемого текста — и для «чтения целиком»,
# и для слайса (раньше проверялся только is_full_read → слайс из 2000 очень
# длинных строк мог отдать сотни КБ).
# 200k -> 80k: одно read_file не должно возвращать ~50k токенов (85%
# soft-лимита). 80k ~ 20k токенов — влезает с запасом. Файлы > 80k
# читаются слайсами (offset/limit) — контракт tool'а не меняется.
MAX_BYTES = _env_int("READ_MAX_BYTES", 80_000, lo=1_000, hi=1_000_000)
MAX_LINES = _env_int("READ_MAX_LINES", 2_000, lo=1, hi=10_000)
# Claude Code режет строки длиннее 2000 символов: иначе минифицированный
# JS/CSS или однострочный JSON съедает весь бюджет одним «рядком».
MAX_LINE_CHARS = _env_int("READ_MAX_LINE_CHARS", 2_000, lo=100, hi=100_000)


def _clip_line(line: str) -> str:
    """Обрезать слишком длинную строку, отметив сколько выкинуто."""
    if len(line) <= MAX_LINE_CHARS:
        return line
    dropped = len(line) - MAX_LINE_CHARS
    return f"{line[:MAX_LINE_CHARS]}…[+{dropped} симв.]"


def _render(
    rel: str,
    chunk: list[str],
    offset: int,
    total: int | None,
    *,
    symbol_end: int | None = None,
) -> tuple[str, int, str] | None:
    """Нумерация + байтовый кап + футер с подсказкой про offset.

    Возвращает None, если в чанк не влезло ни строки.
    """
    numbered: list[str] = []
    used = 0
    shown = 0
    for i, raw in enumerate(chunk):
        piece = f"{i + offset + 1:5d}│ {_clip_line(raw)}"
        size = len(piece.encode("utf-8", errors="replace")) + 1
        if used + size > MAX_BYTES:
            break
        numbered.append(piece)
        used += size
        shown += 1

    if not shown:
        return None

    first = offset + 1
    last = offset + shown
    head = (
        f"{rel} (строки {first}-{last} из {total}):"
        if total
        else f"{rel} (строки {first}-{last}):"
    )
    body = "\n".join(numbered)

    notes: list[str] = []
    if shown < len(chunk):
        notes.append(
            f"… лимит {MAX_BYTES} байт: показаны строки {first}-{last}, "
            f"далее offset={last}"
        )
    elif last < (symbol_end or total or 0):
        notes.append(f"… далее offset={last}")
    output = f"{head}\n{body}"
    if notes:
        output += "\n\n" + "\n".join(notes)
    hasher = hashlib.sha256()
    for raw in chunk[:shown]:
        encoded = raw.encode("utf-8", errors="replace")
        hasher.update(len(encoded).to_bytes(8, "big"))
        hasher.update(encoded)
    digest = hasher.hexdigest()
    return output, shown, digest


def _read_error(output: str) -> ToolExecutionResult:
    return ToolExecutionResult(output, ToolStatus.ERROR)


def _read_rejected(output: str) -> ToolExecutionResult:
    return ToolExecutionResult(output, ToolStatus.REJECTED)


def _read_success(
    output: str,
    fragment: ReadFragment | None = None,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        output,
        ToolStatus.SUCCESS_NO_CHANGE,
        read_fragments=(fragment,) if fragment is not None else (),
    )


def _parse_file(path: Path) -> AstParseResult:
    with path.open("rb") as stream:
        return parse_python_symbols(stream.read(MAX_AST_PARSE_BYTES + 1))


def _outline(title: str, entries: tuple[SymbolDef, ...], budget: int) -> str:
    lines = [title]
    remaining = budget - len(title)
    for index, item in enumerate(entries):
        sig = " ".join(item.signature.split())
        line = f"{item.qualname} [{item.start_line}-{item.end_line}] {_clip_line(sig)}"
        if index >= 80 or len(line) + 64 > remaining:
            lines.append(f"… ещё {len(entries) - index}. Уточни имя через search.")
            break
        lines.append(line)
        remaining -= len(line) + 1
    return "\n".join(lines)


def _symbol_result(
    parsed: AstParseResult,
    rel: str,
    canonical: str,
    query: str,
    offset: int | None,
    limit: int | None,
) -> ToolExecutionResult:
    budget = min(config.TOOL_RESULT_MAX_CHARS - 512, MAX_BYTES // 4)
    if not query:
        return _read_success(
            _outline(
                f"{rel} — определений {len(parsed.symbols)}", parsed.symbols, budget
            )
        )
    lookup = resolve_symbol(parsed, query)
    if lookup.status == "not_found":
        return _read_error(
            _outline(f"Символ не найден в {rel}.", lookup.outline, budget)
        )
    if lookup.status == "ambiguous":
        return _read_error(
            _outline(
                "Неоднозначное имя. Укажи полное имя или offset/limit:",
                lookup.candidates,
                budget,
            )
        )
    item = lookup.candidates[0]
    start = item.start_line - 1 if offset is None else offset
    if not item.start_line - 1 <= start < item.end_line:
        return _read_error(f"offset вне символа. Начни с offset={item.start_line - 1}")
    stop = min(item.end_line, start + (MAX_LINES if limit is None else limit))
    if stop == start:
        return _read_success(f"{rel}: пусто (limit=0)")
    chunk = []
    remaining = config.TOOL_RESULT_MAX_CHARS - 512 - len(rel)
    for i in range(start, stop):
        line = parsed.lines[i]
        remaining -= len(f"{i + 1:5d}│ {_clip_line(line)}\n")
        if remaining < 0:
            break
        chunk.append(line)
    rendered = _render(rel, chunk, start, len(parsed.lines), symbol_end=item.end_line)
    if not rendered:
        return _read_error(
            f"Символ не помещается. Используй offset={start} limit=1 без symbol."
        )
    output, shown, digest = rendered
    if item.related and start + shown == item.end_line:
        note = "\nВозможные связи в файле: " + ", ".join(
            f"{name} (стр. {line})" for name, line in item.related
        )
        if len(note) <= 400 and len((output + note).encode()) <= MAX_BYTES:
            output += note
    return _read_success(output, ReadFragment(canonical, start, start + shown, digest))


async def _execute_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    rel = args.get("path", "").strip()
    if not rel:
        return _read_error("Ошибка: не указан path")

    route, error = resolve_read_target(ctx, rel)
    if route is None:
        return _read_error(f"Ошибка: {error}")

    full = route.path
    canonical_path = f"{route.label}:{full}" if route.external else str(full)
    try:
        full.relative_to(route.root)
    except ValueError:
        return _read_error(f"Ошибка: путь вне рабочей директории: {rel}")

    if not full.exists():
        return _read_error(f"Файл не найден: {rel}")
    if not full.is_file():
        return _read_error(f"Не файл: {rel}")

    offset_raw = args.get("offset")
    limit_raw = args.get("limit")
    has_slice = offset_raw is not None or limit_raw is not None

    try:
        offset = int(offset_raw) if offset_raw is not None else 0
        limit = int(limit_raw) if limit_raw is not None else None
    except (TypeError, ValueError):
        return _read_error("Ошибка: offset и limit должны быть целыми числами")

    if offset < 0:
        return _read_error(f"Ошибка: offset не может быть отрицательным ({offset})")
    if limit is not None and limit < 0:
        return _read_error(f"Ошибка: limit не может быть отрицательным ({limit})")
    if limit is not None and limit > MAX_LINES:
        return _read_error(
            f"limit слишком большой ({limit}). Максимум {MAX_LINES} строк за раз."
        )

    # R13: is_full_read — «читать всё целиком», даже с offset=0 (обход).
    is_full_read = (offset == 0) and (limit is None)

    try:
        size = full.stat().st_size
    except OSError as exc:
        return _read_error(f"Ошибка чтения: {exc}")
    symbol = args.get("symbol", "")
    outline = args.get("outline", False)
    if not isinstance(outline, bool) or (
        "symbol" in args and (not isinstance(symbol, str) or not symbol.strip())
    ):
        return _read_error("Ошибка: symbol — непустая строка, outline — bool")
    if outline and ("symbol" in args or has_slice):
        return _read_error("Ошибка: outline несовместим с symbol и offset/limit")
    if symbol or outline:
        if full.suffix != ".py":
            if not has_slice:
                return _read_error(
                    "symbol и outline доступны для .py. Используй offset/limit."
                )
        else:
            try:
                parsed = await asyncio.to_thread(_parse_file, full)
            except OSError as exc:
                return _read_error(f"Ошибка чтения: {exc}")
            if not parsed.error:
                return _symbol_result(
                    parsed,
                    rel,
                    canonical_path,
                    symbol.strip(),
                    offset if offset_raw is not None else None,
                    limit,
                )
            if is_full_read and size > MAX_BYTES:
                return _read_error(
                    f"AST недоступен ({parsed.error}). Используй search или offset=0 limit={MAX_LINES}."
                )
            fallback = await _execute_result(
                {k: v for k, v in args.items() if k not in ("symbol", "outline")}, ctx
            )
            return ToolExecutionResult(
                f"{fallback.output}\n[AST недоступен: {parsed.error}, обычное чтение]",
                fallback.status,
                read_fragments=fallback.read_fragments,
            )

    # Если пользователь передал offset/limit — это ОК для больших файлов.
    # Блокируем только «читать всё целиком» для слишком больших файлов.
    # Формулировка — как в Claude Code: сообщаем размер и сразу готовую
    # команду следующего шага, чтобы не тратить итерацию на «а как читать?».
    if is_full_read and size > MAX_BYTES:
        return _read_error(
            f"Файл слишком большой ({size} байт, лимит {MAX_BYTES}). "
            f"Читай слайсами: offset=0 limit={MAX_LINES}, затем "
            f"offset={MAX_LINES} limit={MAX_LINES} и т.д. "
            "Или найди нужное через search."
            + (
                " Для .py доступны outline=true и symbol."
                if full.suffix == ".py"
                else ""
            )
        )

    # Срез читаем построчно, не загружая файл целиком в память.
    if has_slice:
        chunk: list[str] = []
        total = 0
        retained_bytes = 0
        render_limit_reached = False
        end = None if limit is None else offset + limit
        try:
            with full.open("r", encoding="utf-8", errors="replace") as f:
                for i, raw_line in enumerate(f):
                    total += 1
                    if end is not None and i >= end:
                        continue
                    if i >= offset and not render_limit_reached:
                        line = raw_line.rstrip("\r\n")
                        piece = f"{i + 1:5d}│ {_clip_line(line)}"
                        retained_bytes += (
                            len(piece.encode("utf-8", errors="replace")) + 1
                        )
                        # Keep the first overflowing line so _render preserves
                        # its existing byte-limit diagnostics.
                        chunk.append(line)
                        if retained_bytes > MAX_BYTES:
                            render_limit_reached = True
        except Exception as e:
            return _read_error(f"Ошибка чтения: {e}")

        if not chunk:
            if offset > total:
                return _read_error(
                    f"{rel}: offset={offset} за пределами файла "
                    f"({total} строк). Используй offset не больше {total}."
                )
            return _read_success(
                f"{rel}: пусто (offset={offset}, limit={limit})",
                ReadFragment(canonical_path, 0, 0, "empty") if total == 0 else None,
            )
        out = _render(rel, chunk, offset, total)
        if out is None:
            return _read_error(
                f"{rel}: первой строке не хватает места в {MAX_BYTES} байт "
                f"(строка длиннее лимита). Уменьши offset или читай search."
            )
        output, shown, digest = out
        return _read_success(
            output,
            ReadFragment(canonical_path, offset, offset + shown, digest),
        )

    try:
        text = full.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return _read_error(f"Ошибка чтения: {e}")

    lines = text.splitlines()
    out = _render(rel, lines, 0, len(lines))
    if out is None:
        return _read_success(
            f"{rel}: пусто",
            ReadFragment(canonical_path, 0, 0, "empty") if not lines else None,
        )
    output, shown, digest = out
    return _read_success(
        output,
        ReadFragment(canonical_path, 0, shown, digest),
    )


async def _execute(args: dict[str, Any], ctx: ToolContext) -> str:
    """Compatibility wrapper used by existing direct executor tests."""
    return (await _execute_result(args, ctx)).output


def _resolve(workspace: str, rel: str) -> Path | None:
    base = Path(workspace).resolve()
    target = (base / rel).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


read_file_tool = Tool(
    name="read_file",
    description=(
        "Прочитать файл из рабочей директории. Возвращает содержимое "
        "с нумерацией строк. Для больших файлов укажи offset и limit "
        f"(не более {MAX_LINES} строк за раз)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Путь относительно workspace"},
            "symbol": {
                "type": "string",
                "description": "Имя определения .py, например Class.method. offset абсолютный.",
            },
            "outline": {
                "type": "boolean",
                "description": "Карта .py без symbol и диапазона",
            },
            "offset": {"type": "integer", "description": "Начальная строка (0-based)"},
            "limit": {"type": "integer", "description": "Сколько строк прочитать"},
        },
        "required": ["path"],
    },
    executor=_execute_result,
    read_only=True,
)
