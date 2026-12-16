"""Команды целевого просмотра кода: /read, /grep, /diff, /status, /log.

Принципы:
- Никаких вызовов LLM: только локальные файлы и git. Не тратят токены.
- Пути — только внутри session.workspace (защита от ../ и абсолютных).
- Жёсткие лимиты вывода: лучше «…обрезано», чем простыня в чат.
- В чат уходит целевой срез, а не файл целиком.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from .shared import _get_active_session, require_agent, router

READ_DEFAULT_LINES = 200
READ_MAX_LINES = 400
GREP_DEFAULT_HITS = 50
GREP_MAX_HITS = 200
DIFF_MAX_LINES = 200
LOG_DEFAULT_N = 10
LOG_MAX_N = 50


def _safe_path(workspace: str, raw: str) -> Path | None:
    """Путь внутри workspace или None, если выход за пределы/абсолютный."""
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return None
    root = Path(workspace).resolve()
    try:
        target = (root / p).resolve()
    except OSError:
        return None
    if target != root and root not in target.parents:
        return None
    return target


def _clip(lines: list[str], limit: int, hint: str) -> str:
    if len(lines) <= limit:
        return "\n".join(lines)
    shown = lines[:limit]
    return "\n".join(shown) + f"\n… обрезано ({len(lines) - limit} строк). {hint}"


async def _run_git(workspace: str, *args: str, limit: int = DIFF_MAX_LINES) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        workspace,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    text = (out or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        e = (err or b"").decode("utf-8", "replace").strip()
        return f"git {args[0]} → код {proc.returncode}: {e[:300]}"
    return _clip(text.splitlines(), limit, "уточни путь/аргументы.")


@router.message(Command("read"))
async def cmd_read(message: Message, command: CommandObject) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии. /projects — выбрать проект.")
        return
    raw = (command.args or "").strip()
    if not raw:
        await message.answer("Использование: /read <path> [start:end]")
        return
    parts = raw.split()
    path_arg = parts[0]
    rng = parts[1] if len(parts) > 1 else ""
    target = _safe_path(session.workspace, path_arg)
    if target is None or not target.is_file():
        await message.answer(
            f"Файл не найден или вне workspace: <code>{path_arg}</code>",
            parse_mode="HTML",
        )
        return
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        await message.answer(f"Не прочитать: <code>{e}</code>", parse_mode="HTML")
        return
    lines = text.splitlines()
    start, end = 1, len(lines)
    if rng:
        m = re.fullmatch(r"(\d+)(?::(\d+))?", rng)
        if not m:
            await message.answer("Диапазон: start или start:end (1-based).")
            return
        start = max(1, int(m.group(1)))
        end = (
            int(m.group(2))
            if m.group(2)
            else min(len(lines), start + READ_DEFAULT_LINES - 1)
        )
    end = min(end, start + READ_MAX_LINES - 1, len(lines))
    chunk = lines[start - 1 : end]
    numbered = [f"{i:>5}  {line}" for i, line in enumerate(chunk, start=start)]
    body = _clip(numbered, READ_MAX_LINES, "укажи start:end.")
    header = f"📄 <code>{path_arg}</code> [{start}:{end}] из {len(lines)}"
    await message.answer(f"{header}\n<pre>{body}</pre>", parse_mode="HTML")


@router.message(Command("grep"))
async def cmd_grep(message: Message, command: CommandObject) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии. /projects — выбрать проект.")
        return
    raw = (command.args or "").strip()
    if not raw:
        await message.answer("Использование: /grep <pattern> [path]")
        return
    parts = raw.split(maxsplit=1)
    pattern = parts[0]
    sub = parts[1] if len(parts) > 1 else "."
    root = _safe_path(session.workspace, sub)
    if root is None or not root.exists():
        await message.answer(
            f"Путь не найден или вне workspace: <code>{sub}</code>", parse_mode="HTML"
        )
        return
    try:
        rx = re.compile(pattern)
    except re.error as e:
        await message.answer(f"Плохой regex: <code>{e}</code>", parse_mode="HTML")
        return
    hits: list[str] = []
    files = [root] if root.is_file() else sorted(root.rglob("*"))
    for f in files:
        if not f.is_file() or f.stat().st_size > 2_000_000:
            continue
        try:
            for i, line in enumerate(
                f.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if rx.search(line):
                    rel = f.relative_to(Path(session.workspace))
                    hits.append(f"{rel}:{i}: {line[:200]}")
                    if len(hits) >= GREP_MAX_HITS:
                        break
        except OSError:
            continue
        if len(hits) >= GREP_MAX_HITS:
            break
    if not hits:
        await message.answer(
            f"Нет совпадений: <code>{pattern}</code> в <code>{sub}</code>",
            parse_mode="HTML",
        )
        return
    body = _clip(hits, GREP_DEFAULT_HITS, "уточни pattern или path.")
    await message.answer(
        f"🔎 <code>{pattern}</code> в <code>{sub}</code>\n<pre>{body}</pre>",
        parse_mode="HTML",
    )


@router.message(Command("diff"))
async def cmd_diff(message: Message, command: CommandObject) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии.")
        return
    sub = (command.args or "").strip()
    args = ["diff", "--stat"]
    if sub:
        target = _safe_path(session.workspace, sub)
        if target is None:
            await message.answer(
                f"Путь вне workspace: <code>{sub}</code>", parse_mode="HTML"
            )
            return
        args = ["diff", "--", sub]
    stat = await _run_git(session.workspace, *args, limit=DIFF_MAX_LINES)
    if sub:
        diff = await _run_git(
            session.workspace, "diff", "--", sub, limit=DIFF_MAX_LINES
        )
        body = _clip(diff.splitlines(), DIFF_MAX_LINES, "уточни path.")
    else:
        body = stat
    await message.answer(f"🧾 <b>git diff</b>\n<pre>{body}</pre>", parse_mode="HTML")


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии.")
        return
    out = await _run_git(session.workspace, "status", "--short", "--branch", limit=100)
    await message.answer(f"📦 <b>git status</b>\n<pre>{out}</pre>", parse_mode="HTML")


@router.message(Command("log"))
async def cmd_log(message: Message, command: CommandObject) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии.")
        return
    n = LOG_DEFAULT_N
    raw = (command.args or "").strip()
    if raw:
        try:
            n = max(1, min(LOG_MAX_N, int(raw.lstrip("-n").strip() or LOG_DEFAULT_N)))
        except ValueError:
            await message.answer("Использование: /log [-n N]")
            return
    out = await _run_git(
        session.workspace, "log", f"-{n}", "--oneline", "--decorate", limit=n
    )
    await message.answer(
        f"🗒 <b>git log (last {n})</b>\n<pre>{out}</pre>", parse_mode="HTML"
    )


# Явная ссылка, чтобы ruff не ругался на неиспользуемый F (используется в других модулях).
_ = F
