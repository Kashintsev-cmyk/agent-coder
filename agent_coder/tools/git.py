"""Инструменты для git: status, diff, log, commit."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agent_coder import workspace_lock
from agent_coder.codex.changes import _metadata
from agent_coder.codex.git_operations import run_git, secret_path
from agent_coder.isolated_tests import check_allowed
from agent_coder.log_safety import mask_secrets
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)
from agent_coder.workspace_env import sensitive_data_path


def _error(output: str) -> ToolExecutionResult:
    return ToolExecutionResult(output, ToolStatus.ERROR)


def _success(output: str) -> ToolExecutionResult:
    return ToolExecutionResult(output, ToolStatus.SUCCESS_NO_CHANGE)


MAX_OUTPUT = 20_000
# Для diff: обрезка по строкам с сохранением целых хунков (@@).
MAX_DIFF_LINES = 200
GIT_TIMEOUT = 30


def _safe_paths(raw: bytes) -> None:
    names = [item for item in raw.decode("utf-8").split("\0") if item]
    if any(secret_path(name) or sensitive_data_path(name) for name in names):
        raise ValueError("Diff содержит потенциально секретные пути")


async def _isolated_read(
    ctx: ToolContext, args: tuple[str, ...]
) -> tuple[int, str, str]:
    """Legacy read tools on autonomous clones use the same clean Git metadata."""
    from agent_coder.tools.autonomous import admitted

    try:
        path, lease = admitted(ctx)
        if not args or args[0] not in {"status", "diff", "log", "show"}:
            raise ValueError("Используй checkpoint или подтверждённую команду Telegram")
        with TemporaryDirectory() as tmp:
            clean = Path(tmp)
            if not await asyncio.to_thread(_metadata, path, clean):
                raise ValueError("Git metadata not verified")
            command = args[0]
            tail = list(args[1:])
            if command == "diff":
                if "--" in tail:
                    sep = tail.index("--")
                    flags, paths = tail[:sep], tail[sep + 1 :]
                else:
                    flags, paths = tail, []
                if any(flag not in {"--staged", "--stat"} for flag in flags):
                    raise ValueError("Недопустимый diff")
                if any(
                    Path(name).is_absolute()
                    or ".." in Path(name).parts
                    or secret_path(name)
                    or sensitive_data_path(name)
                    for name in paths
                ):
                    raise ValueError("Недопустимый путь diff")
                selected = [flag for flag in flags if flag == "--staged"]
                safe = ["--no-ext-diff", "--no-textconv", "--no-renames"]
                names = await run_git(
                    path,
                    lease,
                    clean,
                    "diff",
                    *selected,
                    *safe,
                    "--name-only",
                    "-z",
                    "--",
                    *paths,
                )
                _safe_paths(names)
                tail = [*flags, *safe, "--", *paths]
            elif command == "show":
                # All callers provide fixed --no-color --stat --patch flags.
                if tail[:3] != ["--no-color", "--stat", "--patch"] or len(tail) < 4:
                    raise ValueError("Недопустимый show")
                rev = tail[3]
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*(?:~[0-9]+)?", rev):
                    raise ValueError("Недопустимая ревизия")
                commit = (
                    (
                        await run_git(
                            path,
                            lease,
                            clean,
                            "rev-parse",
                            "--verify",
                            "--end-of-options",
                            rev + "^{commit}",
                        )
                    )
                    .decode()
                    .strip()
                )
                if not re.fullmatch(r"[0-9a-f]{40}", commit):
                    raise ValueError("Некорректный commit")
                remaining = tail[4:]
                if remaining and (len(remaining) != 2 or remaining[0] != "--"):
                    raise ValueError("Недопустимый путь")
                paths = remaining[1:]
                if any(
                    Path(name).is_absolute()
                    or ".." in Path(name).parts
                    or secret_path(name)
                    or sensitive_data_path(name)
                    for name in paths
                ):
                    raise ValueError("Недопустимый путь show")
                safe = ["--no-ext-diff", "--no-textconv", "--no-renames"]
                names = await run_git(
                    path,
                    lease,
                    clean,
                    "show",
                    "-m",
                    "--format=",
                    "--name-only",
                    "-z",
                    *safe,
                    commit,
                    "--",
                    *paths,
                )
                _safe_paths(names)
                tail = [*tail[:3], *safe, commit, "--", *paths]
            output = await run_git(path, lease, clean, command, *tail)
        return 0, mask_secrets(output.decode("utf-8", errors="replace")), ""
    except (OSError, RuntimeError, ValueError):
        return (
            -1,
            "",
            "Изолированная Git-операция недоступна или содержит чувствительные пути",
        )


async def _run_git(ctx: ToolContext, *args: str, timeout: int = GIT_TIMEOUT):
    if check_allowed(Path(ctx.workspace).resolve(), True):
        return await _isolated_read(ctx, args)
    proc = await workspace_lock.spawn(
        "git",
        *args,
        cwd=ctx.workspace,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.CancelledError:
        workspace_lock.kill(proc)
        await proc.wait()
        raise
    except TimeoutError:
        workspace_lock.kill(proc)
        await proc.wait()
        return -1, "", f"git {args[0]}: таймаут {timeout}с"
    return (
        proc.returncode,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _truncate(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (обрезано, всего {len(text)} символов)"


def _truncate_diff(text: str, limit: int = MAX_DIFF_LINES) -> str:
    """Обрезать diff по строкам, не разрывая хунк (@@).

    Символьная обрезка может порезать хунк посередине — LLM получит
    невалидный контекст. Режем по границе последнего @@ в пределах лимита.
    """
    lines = text.splitlines()
    if len(lines) <= limit:
        return text
    cut = limit
    for i in range(limit - 1, 0, -1):
        if lines[i].startswith("@@"):
            cut = i
            break
    omitted = len(lines) - cut
    return (
        "\n".join(lines[:cut])
        + f"\n… обрезано ({omitted} строк). Уточни path или запроси конкретный файл."
    )


# ---------- git_status ----------


async def _status_result(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    code, out, err = await _run_git(ctx, "status", "--porcelain=v1", "--branch")
    if code != 0:
        if "not a git repository" in err.lower():
            return _error("Не git-репозиторий")
        return _error(f"git status упал (код {code}): {err.strip()}")
    if not out.strip():
        return _success("Рабочее дерево чисто")
    return _success(_truncate(out.rstrip()))


async def _status(args: dict[str, Any], ctx: ToolContext) -> str:
    """Compatibility wrapper for callers expecting plain output text."""
    return (await _status_result(args, ctx)).output


git_status_tool = Tool(
    name="git_status",
    description="Показать состояние рабочего дерева (аналог `git status --porcelain --branch`).",
    parameters={"type": "object", "properties": {}},
    executor=_status_result,
    read_only=True,
)


# ---------- git_diff ----------


async def _diff_result(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    cmd = ["diff"]
    if args.get("staged"):
        cmd.append("--staged")
    if args.get("path"):
        cmd.append("--")
        cmd.append(str(args["path"]))
    code, out, err = await _run_git(ctx, *cmd)
    if code != 0:
        return _error(f"git diff упал (код {code}): {err.strip()}")
    if not out.strip():
        return _success("Нет изменений" + (" (staged)" if args.get("staged") else ""))
    return _success(_truncate_diff(out))


async def _diff(args: dict[str, Any], ctx: ToolContext) -> str:
    """Compatibility wrapper for callers expecting plain output text."""
    return (await _diff_result(args, ctx)).output


git_diff_tool = Tool(
    name="git_diff",
    description=(
        "Показать diff текущих изменений. По умолчанию — не-staged. "
        "Флаг staged=true — для изменений в индексе. Можно ограничить файлом через path."
    ),
    parameters={
        "type": "object",
        "properties": {
            "staged": {"type": "boolean", "description": "Показать staged-изменения"},
            "path": {"type": "string", "description": "Ограничить одним файлом"},
        },
    },
    executor=_diff_result,
    read_only=True,
)


# ---------- git_snapshot ----------


async def _snapshot_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    """status + diff --stat + короткий log одним вызовом.

    Эти три запроса модель делает почти всегда последовательно, а каждый
    лишний раунд — отдельный запрос к LLM. Снимок отдаёт их вместе.
    """
    parts: list[str] = []

    code, out, err = await _run_git(ctx, "status", "--porcelain=v1", "--branch")
    if code != 0:
        if "not a git repository" in err.lower():
            return _error("Не git-репозиторий")
        return _error(f"git status упал (код {code}): {err.strip()}")
    parts.append("## status\n" + (out.rstrip() or "Рабочее дерево чисто"))

    code, out, err = await _run_git(ctx, "diff", "--stat")
    if code == 0 and out.strip():
        parts.append("## diff --stat\n" + _truncate(out.rstrip(), 4000))

    raw_count = args.get("log_count")
    try:
        n = int(raw_count) if raw_count is not None else 3
    except (TypeError, ValueError):
        n = 3
    n = max(1, min(n, 20))
    code, out, err = await _run_git(
        ctx, "log", f"-{n}", "--pretty=format:%h %ad %an: %s", "--date=short"
    )
    if code == 0 and out.strip():
        parts.append(f"## log -{n}\n" + _truncate(out.rstrip(), 4000))

    return _success("\n\n".join(parts))


git_snapshot_tool = Tool(
    name="git_snapshot",
    description=(
        "Снимок git-состояния одним вызовом: status --porcelain --branch, "
        "diff --stat и несколько последних коммитов. Заменяет три отдельных вызова."
    ),
    parameters={
        "type": "object",
        "properties": {
            "log_count": {
                "type": "integer",
                "description": "Сколько последних коммитов показать (1-20, по умолчанию 3)",
            },
        },
    },
    executor=_snapshot_result,
    read_only=True,
)


# ---------- git_log ----------


async def _log_result(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    n = int(args.get("count") or 10)
    n = max(1, min(n, 50))
    code, out, err = await _run_git(
        ctx, "log", f"-{n}", "--pretty=format:%h %ad %an: %s", "--date=short"
    )
    if code != 0:
        if (
            "does not have any commits" in err.lower()
            or "not a git repository" in err.lower()
        ):
            return _error("Нет коммитов или это не git-репозиторий")
        return _error(f"git log упал (код {code}): {err.strip()}")
    return _success(_truncate(out))


async def _log(args: dict[str, Any], ctx: ToolContext) -> str:
    """Compatibility wrapper for callers expecting plain output text."""
    return (await _log_result(args, ctx)).output


git_log_tool = Tool(
    name="git_log",
    description="Показать последние N коммитов (по умолчанию 10, максимум 50).",
    parameters={
        "type": "object",
        "properties": {
            "count": {"type": "integer", "description": "Сколько коммитов (1-50)"},
        },
    },
    executor=_log_result,
    read_only=True,
)


# ---------- git_commit ----------


async def _commit_result(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    if check_allowed(Path(ctx.workspace).resolve(), True):
        return _error("Используй agent_coder_checkpoint; индекс должен быть пуст.")
    message = (args.get("message") or "").strip()
    if not message:
        return _error("Ошибка: пустое сообщение коммита")

    if message.startswith("-"):
        return _error("Ошибка: сообщение не должно начинаться с дефиса")

    # 1. Проверяем, что есть что коммитить (staged)
    code, out, err = await _run_git(ctx, "diff", "--staged", "--name-only")
    if code != 0:
        return _error(f"Не git-репозиторий: {err.strip()}")
    staged = out.strip().splitlines()
    if not staged:
        return _error(
            "Нечего коммитить: индекс пуст. Сначала добавь файлы "
            "(например, через run_command: `git add <файлы>`)."
        )

    # 2. Коммит
    code, out, err = await _run_git(
        ctx,
        "commit",
        "-m",
        message,
        timeout=60,
    )
    if code != 0:
        return _error(f"git commit упал (код {code}): {err.strip()}")

    # 3. Возвращаем свежий хеш
    code2, hash_out, _ = await _run_git(ctx, "rev-parse", "--short", "HEAD")
    short_hash = hash_out.strip() if code2 == 0 else "?"

    files_summary = ", ".join(staged[:5])
    if len(staged) > 5:
        files_summary += f" и ещё {len(staged) - 5}"

    output = f"Коммит {short_hash}: {message}\nФайлов: {len(staged)} ({files_summary})"
    return ToolExecutionResult(
        output,
        ToolStatus.SUCCESS_CHANGED,
        changed_paths=tuple(staged),
    )


async def _commit(args: dict[str, Any], ctx: ToolContext) -> str:
    """Compatibility wrapper for callers expecting plain output text."""
    return (await _commit_result(args, ctx)).output


git_commit_tool = Tool(
    name="git_commit",
    description=(
        "Закоммитить всё, что уже в staging-индексе (не делает git add за тебя). "
        "Если индекс пуст — вернёт ошибку, сначала добавь файлы через git_add. "
        "Сообщение коммита — в стиле репозитория (короткое, императивное, на английском)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": "Сообщение коммита (одна строка)",
            },
        },
        "required": ["message"],
    },
    executor=_commit_result,
    requires_approval=True,
    read_only=False,
)


# ---------- git_add / git_unstage / git_show ----------


def _validate_paths(raw: Any) -> list[str] | str:
    """Вернуть список путей или текст ошибки."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        return "Ошибка: укажи непустой список paths"
    paths: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return "Ошибка: путь должен быть непустой строкой"
        if item.startswith("-"):
            return f"Ошибка: путь не должен начинаться с дефиса: {item}"
        paths.append(item)
    return paths


async def _staged_names(ctx: ToolContext, paths: list[str]) -> list[str]:
    code, out, _ = await _run_git(ctx, "diff", "--staged", "--name-only", "--", *paths)
    return out.strip().splitlines() if code == 0 else []


async def _add_result(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    if check_allowed(Path(ctx.workspace).resolve(), True):
        return _error("Используй agent_coder_checkpoint с явным списком файлов.")
    checked = _validate_paths(args.get("paths"))
    if isinstance(checked, str):
        return _error(checked)
    code, _, err = await _run_git(ctx, "add", "--", *checked)
    if code != 0:
        return _error(f"git add упал (код {code}): {err.strip()}")
    staged = await _staged_names(ctx, checked)
    if not staged:
        return _success("Индекс не изменился: подходящих изменений нет")
    return ToolExecutionResult(
        f"В индекс добавлено: {len(staged)} ({', '.join(staged[:5])})",
        ToolStatus.SUCCESS_CHANGED,
        changed_paths=tuple(staged),
    )


git_add_tool = Tool(
    name="git_add",
    description=(
        "Добавить файлы в индекс (git add -- <paths>). Принимает явный список путей. "
        "Частичная индексация внутри файла не поддерживается: для неё "
        "используй git_unstage/правку файла или run_command с git apply --cached."
    ),
    parameters={
        "type": "object",
        "properties": {
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Пути файлов относительно workspace",
            },
        },
        "required": ["paths"],
    },
    executor=_add_result,
    requires_approval=True,
    read_only=False,
)


async def _unstage_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    if check_allowed(Path(ctx.workspace).resolve(), True):
        return _error(
            "Для исправления индекса используй SSH или подтверждённый ручной workflow."
        )
    checked = _validate_paths(args.get("paths"))
    if isinstance(checked, str):
        return _error(checked)
    before = await _staged_names(ctx, checked)
    if not before:
        return _success("Нечего убирать из индекса для указанных путей")
    code, _, err = await _run_git(ctx, "restore", "--staged", "--", *checked)
    if code != 0:
        return _error(f"git restore --staged упал (код {code}): {err.strip()}")
    return ToolExecutionResult(
        f"Из индекса убрано: {len(before)} ({', '.join(before[:5])})",
        ToolStatus.SUCCESS_CHANGED,
        changed_paths=tuple(before),
    )


git_unstage_tool = Tool(
    name="git_unstage",
    description=(
        "Убрать файлы из индекса (git restore --staged -- <paths>). "
        "Рабочая копия файлов не меняется."
    ),
    parameters={
        "type": "object",
        "properties": {
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Пути файлов относительно workspace",
            },
        },
        "required": ["paths"],
    },
    executor=_unstage_result,
    requires_approval=True,
    read_only=False,
)


async def _show_result(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    rev = str(args.get("rev") or "HEAD").strip() or "HEAD"
    if rev.startswith("-"):
        return _error("Ошибка: ревизия не должна начинаться с дефиса")
    cmd = ["show", "--no-color", "--stat", "--patch", rev]
    if args.get("path"):
        cmd += ["--", str(args["path"])]
    code, out, err = await _run_git(ctx, *cmd)
    if code != 0:
        return _error(f"git show упал (код {code}): {err.strip()}")
    if not out.strip():
        return _success("Пустой вывод git show")
    return _success(_truncate_diff(out.rstrip()))


git_show_tool = Tool(
    name="git_show",
    description=(
        "Показать коммит или файл на ревизии: метаданные, stat и патч. "
        "По умолчанию HEAD; path ограничивает вывод одним файлом."
    ),
    parameters={
        "type": "object",
        "properties": {
            "rev": {
                "type": "string",
                "description": "Ревизия (коммит, ветка, HEAD~1). По умолчанию HEAD",
            },
            "path": {"type": "string", "description": "Ограничить одним файлом"},
        },
    },
    executor=_show_result,
    read_only=True,
)


# ---------- git_push ----------


async def _push_result(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    if check_allowed(Path(ctx.workspace).resolve(), True):
        return _error(
            "Для публикации используй /push в Telegram или Git → Push в Web "
            "и подтверди действие."
        )
    code, out, err = await _run_git(ctx, "status", "--porcelain=v1")
    if code != 0:
        return _error(f"git status упал (код {code}): {err.strip()}")
    if out.strip():
        return _error(
            "Рабочее дерево не чистое. "
            "Публикация требует отдельного решения пользователя."
        )

    code, out, err = await _run_git(ctx, "symbolic-ref", "--quiet", "--short", "HEAD")
    branch = out.strip()
    if code != 0 or not branch:
        return _error("Не удалось определить текущую ветку")

    code, out, err = await _run_git(
        ctx,
        "for-each-ref",
        "--format=%(upstream:remotename)%09%(upstream:remoteref)",
        f"refs/heads/{branch}",
    )
    parts = out.strip().split("\t")
    if code != 0 or len(parts) != 2:
        return _error("Для текущей ветки не настроен upstream")

    remote, remote_ref = parts
    if (
        not remote
        or remote == "."
        or remote.startswith("-")
        or not remote_ref.startswith("refs/heads/")
    ):
        return _error("Некорректный upstream для публикации")

    code, out, err = await _run_git(
        ctx,
        "push",
        "--porcelain",
        "--no-force",
        "--no-follow-tags",
        "--recurse-submodules=no",
        "--",
        remote,
        f"refs/heads/{branch}:{remote_ref}",
        timeout=120,
    )
    details = _truncate("\n".join(part.strip() for part in (out, err) if part.strip()))
    if code != 0:
        return ToolExecutionResult(
            f"git push упал (код {code}): {details}",
            ToolStatus.ERROR,
            exit_code=code,
        )
    return ToolExecutionResult(
        f"Git push выполнен: {branch} → {remote}/{remote_ref[11:]}.\n{details}",
        ToolStatus.SUCCESS_EFFECT_UNKNOWN,
        exit_code=0,
    )


git_push_tool = Tool(
    name="git_push",
    description=(
        "Опубликовать текущую ветку в настроенный upstream. "
        "Самостоятельно проверяет состояние рабочего дерева и ветку. "
        "Только по явной просьбе пользователя о push, "
        "с соблюдением политики публикации. "
        "Не создаёт коммиты, не использует force-push."
    ),
    parameters={
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    executor=_push_result,
    requires_approval=True,
    read_only=False,
)
