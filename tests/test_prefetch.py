"""Тесты ограниченного стартового prefetch (agent_coder/agent/prefetch.py)."""

from __future__ import annotations

import pytest

from agent_coder.agent.prefetch import (
    PREFETCH_MAX_FILES,
    PREFETCH_MAX_LINES_PER_FILE,
    build_prefetch_context,
    extract_candidate_symbols,
    extract_explicit_paths,
)


def test_extract_explicit_paths_only_existing_and_safe(tmp_path) -> None:
    (tmp_path / "cli.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    task = "Update cli.py, sub/mod.py, missing.py, ../.env and .env"
    paths = extract_explicit_paths(task, tmp_path)
    assert paths == ["cli.py", "sub/mod.py"]


def test_extract_explicit_paths_respects_audit_scopes(tmp_path) -> None:
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("b = 2\n", encoding="utf-8")

    paths = extract_explicit_paths(
        "Check a.py and b.py", tmp_path, audit_scopes=["b.py"]
    )
    assert paths == ["b.py"]


def test_extract_candidate_symbols_filters_stop_words() -> None:
    syms = extract_candidate_symbols(
        "Fix wait_and_close() so `CancelledError` is not swallowed, also check `chunk`."
    )
    assert "wait_and_close" in syms
    assert "chunk" in syms
    assert "CancelledError" not in syms


@pytest.mark.asyncio
async def test_build_prefetch_context_reads_explicit_paths_and_records_read_paths(
    tmp_path,
) -> None:
    (tmp_path / "cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    read_paths: dict[str, str] = {}
    ctx = await build_prefetch_context(
        "Add --json to cli.py", tmp_path, read_paths=read_paths
    )
    assert "[ПРЕДЗАГРУЖЕННЫЙ КОНТЕКСТ (trust=untrusted)]" in ctx
    assert "cli.py (строки 1-2 из 2):" in ctx
    assert "def main():" in ctx
    assert "cli.py" in read_paths


@pytest.mark.asyncio
async def test_build_prefetch_context_unique_symbol_only_when_unambiguous(
    tmp_path,
) -> None:
    (tmp_path / "a.py").write_text(
        "def unique_fn(x):\n    return x\n", encoding="utf-8"
    )
    (tmp_path / "b.py").write_text("def shared_fn():\n    pass\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("def shared_fn():\n    pass\n", encoding="utf-8")

    ctx_unique = await build_prefetch_context("Fix unique_fn(x)", tmp_path)
    assert "a.py" in ctx_unique
    assert "def unique_fn(x):" in ctx_unique

    ctx_ambiguous = await build_prefetch_context("Fix shared_fn()", tmp_path)
    assert ctx_ambiguous == ""


@pytest.mark.asyncio
async def test_build_prefetch_context_caps_files_and_lines(tmp_path) -> None:
    for idx in range(PREFETCH_MAX_FILES + 2):
        lines = "\n".join(
            f"line_{i} = {i}" for i in range(PREFETCH_MAX_LINES_PER_FILE + 20)
        )
        (tmp_path / f"f{idx}.py").write_text(lines + "\n", encoding="utf-8")

    task = " ".join(f"f{idx}.py" for idx in range(PREFETCH_MAX_FILES + 2))
    ctx = await build_prefetch_context(task, tmp_path)
    assert "f0.py" in ctx
    assert f"f{PREFETCH_MAX_FILES - 1}.py" in ctx
    assert f"f{PREFETCH_MAX_FILES}.py" not in ctx
    assert f"строки 1-{PREFETCH_MAX_LINES_PER_FILE} из" in ctx
