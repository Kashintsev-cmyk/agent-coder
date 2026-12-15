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


@pytest.mark.asyncio
async def test_prefetch_rejects_unsafe_symlinks(tmp_path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()

    outside = tmp_path / "outside.py"
    outside.write_text("OUTSIDE_PRIVATE_MARKER")

    secret = root / ".env"
    secret.write_text("ENV_PRIVATE_MARKER")

    credentials = root / "credentials.json"
    credentials.write_text("CREDENTIAL_PRIVATE_MARKER")

    cache = root / ".venv"
    cache.mkdir()
    cached = cache / "module.py"
    cached.write_text("CACHE_PRIVATE_MARKER")

    (root / "outside_alias.py").symlink_to(outside)
    (root / "env_alias.py").symlink_to(secret)
    (root / "config_alias.py").symlink_to(credentials)
    (root / "cache_alias.py").symlink_to(cached)
    (root / "broken.py").symlink_to(root / "missing.py")
    (root / "cycle.py").symlink_to("cycle.py")

    task = (
        "outside_alias.py env_alias.py config_alias.py "
        "cache_alias.py broken.py cycle.py"
    )

    assert extract_explicit_paths(task, root) == []

    read_paths: dict[str, str] = {}
    ctx = await build_prefetch_context(task, root, read_paths=read_paths)

    assert ctx == ""
    assert read_paths == {}


@pytest.mark.asyncio
async def test_prefetch_deduplicates_safe_aliases(tmp_path) -> None:
    original = tmp_path / "module.py"
    original.write_text("def unique_marker():\n    return 1\n")

    (tmp_path / "alias.py").symlink_to(original)

    task = "alias.py module.py unique_marker()"

    assert extract_explicit_paths(task, tmp_path) == ["alias.py"]

    read_paths: dict[str, str] = {}
    ctx = await build_prefetch_context(task, tmp_path, read_paths=read_paths)

    assert ctx.count("def unique_marker():") == 1
    assert list(read_paths) == ["alias.py"]


@pytest.mark.parametrize(
    "target",
    [".env", "credentials.json", "private.key"],
)
def test_prefetch_formatter_rechecks_resolved_path(tmp_path, target) -> None:
    from agent_coder.agent.prefetch import _format_prefetched_file

    private = tmp_path / target
    private.write_text("PRIVATE_MARKER")

    alias = tmp_path / "safe_name.py"
    alias.symlink_to(private)

    assert _format_prefetched_file(tmp_path, "safe_name.py") is None


def test_prefetch_formatter_rejects_retargeted_alias(tmp_path) -> None:
    from agent_coder.agent.prefetch import _format_prefetched_file

    safe = tmp_path / "module.py"
    safe.write_text("SAFE_MARKER")

    private = tmp_path / ".env"
    private.write_text("PRIVATE_MARKER")

    alias = tmp_path / "alias.py"
    alias.symlink_to(safe)

    assert extract_explicit_paths("alias.py", tmp_path) == ["alias.py"]

    alias.unlink()
    alias.symlink_to(private)

    assert _format_prefetched_file(tmp_path, "alias.py") is None


@pytest.mark.asyncio
async def test_symbol_location_reports_exact_line(tmp_path) -> None:
    from agent_coder.agent.prefetch import _find_unique_symbol_location

    (tmp_path / "module.py").write_text(
        "# filler\n" * 300 + "def target_function():\n" + "    return 42\n"
    )

    location = await _find_unique_symbol_location("target_function", tmp_path)

    assert location == ("module.py", 301)


@pytest.mark.asyncio
async def test_symbol_ambiguous_inside_single_file(tmp_path) -> None:
    from agent_coder.agent.prefetch import _find_unique_symbol_location

    (tmp_path / "module.py").write_text(
        "class First:\n"
        "    def shared_method(self):\n"
        "        return 1\n"
        "class Second:\n"
        "    def shared_method(self):\n"
        "        return 2\n"
    )

    assert await _find_unique_symbol_location("shared_method", tmp_path) is None

    assert await build_prefetch_context("Fix shared_method()", tmp_path) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "definition",
    [
        "def target_symbol():",
        "async def target_symbol():",
        "class target_symbol:",
        "    def target_symbol(self):",
    ],
)
async def test_symbol_location_definition_types(tmp_path, definition) -> None:
    from agent_coder.agent.prefetch import _find_unique_symbol_location

    (tmp_path / "module.py").write_text("# header\n" + definition + "\n")

    assert await _find_unique_symbol_location("target_symbol", tmp_path) == (
        "module.py",
        2,
    )


@pytest.mark.asyncio
async def test_symbol_location_ignores_longer_names(tmp_path) -> None:
    from agent_coder.agent.prefetch import _find_unique_symbol_location

    (tmp_path / "module.py").write_text(
        "def target_symbol_extra():\n    pass\ndef target_symbol():\n    pass\n"
    )

    assert await _find_unique_symbol_location("target_symbol", tmp_path) == (
        "module.py",
        3,
    )


@pytest.mark.asyncio
async def test_symbol_location_path_with_colon(tmp_path) -> None:
    from agent_coder.agent.prefetch import _find_unique_symbol_location

    (tmp_path / "module:part.py").write_text("def target_symbol():\n    pass\n")

    assert await _find_unique_symbol_location("target_symbol", tmp_path) == (
        "module:part.py",
        1,
    )


@pytest.mark.asyncio
async def test_symbol_location_skips_sensitive_file(tmp_path) -> None:
    from agent_coder.agent.prefetch import _find_unique_symbol_location

    (tmp_path / "credentials.py").write_text("def private_symbol():\n    pass\n")

    assert await _find_unique_symbol_location("private_symbol", tmp_path) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("large_file", [False, True])
async def test_prefetch_reads_symbol_window(tmp_path, large_file) -> None:

    lines = ["FIRST_LINE_MARKER"]
    lines.extend(
        f"# filler {i}" + ("x" * 300 if large_file else "") for i in range(299)
    )
    lines.extend(
        [
            "def target_function():",
            "    return TARGET_BODY_MARKER",
        ]
    )
    lines.extend("# trailing" for _ in range(150))

    (tmp_path / "module.py").write_text("\n".join(lines) + "\n")

    read_paths: dict[str, str] = {}
    ctx = await build_prefetch_context(
        "Fix target_function()", tmp_path, read_paths=read_paths
    )

    start = 301

    assert f"строки {start}-" in ctx
    if not large_file:
        assert f"строки {start}-{start + 1}" in ctx
    assert "301│ def target_function():" in ctx
    assert "302│     return TARGET_BODY_MARKER" in ctx
    assert "FIRST_LINE_MARKER" not in ctx
    assert "module.py" in read_paths
    assert f"строки {start}-" in read_paths["module.py"]


@pytest.mark.asyncio
async def test_explicit_path_uses_symbol_window(tmp_path) -> None:
    (tmp_path / "module.py").write_text(
        "# FIRST_LINE_MARKER\n"
        + "# filler\n" * 299
        + "def target_function():\n"
        + "    return 42\n"
    )

    ctx = await build_prefetch_context("Fix target_function() in module.py", tmp_path)

    assert "301│ def target_function():" in ctx
    assert "FIRST_LINE_MARKER" not in ctx
    assert ctx.count("module.py (строки") == 1


@pytest.mark.asyncio
async def test_prefetch_symbol_near_file_start(tmp_path) -> None:
    (tmp_path / "module.py").write_text(
        "# header\ndef target_function():\n    return 42\n"
    )

    ctx = await build_prefetch_context("Fix target_function()", tmp_path)

    assert "строки 2-3 из 3" in ctx
    assert "2│ def target_function():" in ctx


@pytest.mark.asyncio
async def test_prefetch_symbol_near_file_end(tmp_path) -> None:
    (tmp_path / "module.py").write_text(
        "# filler\n" * 300 + "def target_function():\n" + "    return 42\n"
    )

    ctx = await build_prefetch_context("Fix target_function()", tmp_path)

    assert "строки 301-302 из 302" in ctx
    assert "302│     return 42" in ctx


@pytest.mark.asyncio
async def test_prefetch_multiple_symbols_same_file(tmp_path) -> None:
    (tmp_path / "module.py").write_text(
        "# filler\n" * 300
        + "def first_function():\n"
        + "    return 1\n"
        + "# filler\n" * 300
        + "def second_function():\n"
        + "    return 2\n"
    )

    ctx = await build_prefetch_context(
        "Fix first_function() and second_function()", tmp_path
    )

    assert "301│ def first_function():" in ctx
    assert "def second_function():" not in ctx
    assert ctx.count("module.py (строки") == 1


def test_prefetch_rejects_stale_symbol_line(tmp_path) -> None:
    from agent_coder.agent.prefetch import _format_prefetched_file

    (tmp_path / "module.py").write_text("x = 1\n")

    assert _format_prefetched_file(tmp_path, "module.py", target_line=300) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("alphabet", ["x", "я", "🙂"])
async def test_prefetch_strict_total_budget(tmp_path, alphabet) -> None:
    from agent_coder.agent.prefetch import (
        PREFETCH_MAX_FILE_BYTES,
        PREFETCH_MAX_TOTAL_CHARS,
    )

    for i in range(3):
        (tmp_path / f"module{i}.py").write_text(
            (alphabet * 900 + "\n") * 120,
            encoding="utf-8",
        )

    read_paths: dict[str, str] = {}
    ctx = await build_prefetch_context(
        "module0.py module1.py module2.py",
        tmp_path,
        read_paths=read_paths,
    )

    assert ctx
    assert len(ctx) <= PREFETCH_MAX_TOTAL_CHARS

    blocks = ctx.split("\n", 1)[1].split("\n\n")
    assert all(
        len(block.encode("utf-8")) <= PREFETCH_MAX_FILE_BYTES for block in blocks
    )

    for rel in read_paths:
        assert f"{rel} (строки" in ctx


def test_prefetch_truncates_long_line(tmp_path) -> None:
    from agent_coder.agent.prefetch import (
        PREFETCH_MAX_LINE_CHARS,
        _format_prefetched_file,
    )

    (tmp_path / "module.py").write_text("x" * 100_000 + "\nSECOND_LINE_MARKER\n")

    result = _format_prefetched_file(tmp_path, "module.py")

    assert result is not None
    assert "[строка усечена]" in result
    assert "SECOND_LINE_MARKER" in result
    assert "x" * (PREFETCH_MAX_LINE_CHARS + 1) not in result


def test_prefetch_preserves_target_under_byte_budget(tmp_path) -> None:
    from agent_coder.agent.prefetch import (
        PREFETCH_MAX_FILE_BYTES,
        _format_prefetched_file,
    )

    (tmp_path / "module.py").write_text(
        ("# " + "я" * 1000 + "\n") * 30
        + "def target_function():\n"
        + "    return 42\n"
        + ("# " + "я" * 1000 + "\n") * 120
    )

    result = _format_prefetched_file(tmp_path, "module.py", target_line=31)

    assert result is not None
    assert "31│ def target_function():" in result
    assert len(result.encode("utf-8")) <= PREFETCH_MAX_FILE_BYTES


def test_prefetch_rejects_insufficient_target_budget(tmp_path) -> None:
    from agent_coder.agent.prefetch import _format_prefetched_file

    (tmp_path / "module.py").write_text("def target_function():\n    return 42\n")

    assert (
        _format_prefetched_file(tmp_path, "module.py", target_line=1, max_chars=10)
        is None
    )


def test_prefetch_scan_budget(tmp_path, monkeypatch) -> None:
    from agent_coder.agent import prefetch

    monkeypatch.setattr(prefetch, "PREFETCH_MAX_SCAN_BYTES", 1024)

    (tmp_path / "module.py").write_text("# filler\n" * 300 + "def target_function():\n")

    assert (
        prefetch._format_prefetched_file(tmp_path, "module.py", target_line=301) is None
    )


@pytest.mark.asyncio
async def test_prefetch_budget_includes_prefix(tmp_path, monkeypatch) -> None:
    from agent_coder.agent import prefetch

    monkeypatch.setattr(prefetch, "PREFETCH_MAX_TOTAL_CHARS", 10)

    (tmp_path / "module.py").write_text("x = 1\n")

    read_paths: dict[str, str] = {}
    ctx = await prefetch.build_prefetch_context(
        "module.py", tmp_path, read_paths=read_paths
    )

    assert ctx == ""
    assert read_paths == {}


def test_prefetch_empty_file_budget(tmp_path) -> None:
    from agent_coder.agent.prefetch import _format_prefetched_file

    (tmp_path / "empty.py").touch()

    assert _format_prefetched_file(tmp_path, "empty.py", max_chars=1) is None

    assert _format_prefetched_file(tmp_path, "empty.py", target_line=1) is None

    assert _format_prefetched_file(tmp_path, "empty.py") == "empty.py (пустой файл)"


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_prefetch_search_timeout_reaps_process(
    tmp_path, monkeypatch, overflow
) -> None:
    import asyncio
    import sys

    from agent_coder.agent import prefetch

    original_spawn = asyncio.create_subprocess_exec
    processes = []

    if overflow:
        script = (
            "import sys, time; "
            "sys.stdout.buffer.write(b'x' * 131072); "
            "sys.stdout.flush(); time.sleep(30)"
        )
    else:
        script = "import time; time.sleep(30)"

    async def fake_spawn(*args, **kwargs):
        proc = await original_spawn(sys.executable, "-c", script, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(prefetch.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(prefetch.shutil, "which", lambda _: sys.executable)
    monkeypatch.setattr(prefetch, "PREFETCH_MAX_SEARCH_OUTPUT_BYTES", 1024)

    result = await asyncio.wait_for(
        prefetch._find_unique_symbol_location(
            "target_function",
            tmp_path,
            timeout=2 if overflow else 0.2,
        ),
        timeout=5,
    )

    assert result is None
    assert len(processes) == 1
    assert processes[0].returncode is not None


@pytest.mark.asyncio
async def test_prefetch_cancel_reaps_process(tmp_path, monkeypatch) -> None:
    import asyncio
    import sys

    from agent_coder.agent import prefetch

    original_spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    processes = []

    async def fake_spawn(*args, **kwargs):
        proc = await original_spawn(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            **kwargs,
        )
        processes.append(proc)
        started.set()
        return proc

    monkeypatch.setattr(prefetch.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(prefetch.shutil, "which", lambda _: sys.executable)

    task = asyncio.create_task(
        prefetch._find_unique_symbol_location("target_function", tmp_path, timeout=10)
    )

    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    assert len(processes) == 1
    assert processes[0].returncode is not None


@pytest.mark.asyncio
async def test_prefetch_uses_shared_search_deadline(tmp_path, monkeypatch) -> None:
    import asyncio

    from agent_coder.agent import prefetch

    (tmp_path / "module.py").write_text("EXPLICIT_FILE_MARKER\n")

    monkeypatch.setattr(prefetch, "PREFETCH_TIMEOUT_SEC", 0.2)

    calls: list[float] = []

    async def fake_find(symbol, workspace, *, timeout=None):
        assert timeout is not None
        calls.append(timeout)
        await asyncio.sleep(timeout)
        return None

    monkeypatch.setattr(prefetch, "_find_unique_symbol_location", fake_find)

    ctx = await prefetch.build_prefetch_context(
        "module.py first_function() second_function() third_function()",
        tmp_path,
    )

    assert "EXPLICIT_FILE_MARKER" in ctx
    assert len(calls) == 1
    assert 0 < calls[0] <= 0.2


@pytest.mark.asyncio
async def test_prefetch_stops_when_all_windows_selected(tmp_path, monkeypatch) -> None:
    from agent_coder.agent import prefetch

    symbols = [
        "first_function",
        "second_function",
        "third_function",
        "fourth_function",
    ]

    for sym in symbols:
        (tmp_path / f"{sym}.py").write_text(f"def {sym}():\n    pass\n")

    calls: list[str] = []

    async def fake_find(symbol, workspace, *, timeout=None):
        calls.append(symbol)
        return f"{symbol}.py", 1

    monkeypatch.setattr(prefetch, "_find_unique_symbol_location", fake_find)

    ctx = await prefetch.build_prefetch_context(
        " ".join(f"{sym}()" for sym in symbols),
        tmp_path,
    )

    assert calls == symbols[:3]
    assert "def third_function():" in ctx
    assert "fourth_function" not in ctx


@pytest.mark.asyncio
async def test_prefetch_expired_search_does_not_spawn(tmp_path, monkeypatch) -> None:
    from agent_coder.agent import prefetch

    async def forbidden_spawn(*args, **kwargs):
        pytest.fail("Expired search must not spawn a process")

    monkeypatch.setattr(prefetch.asyncio, "create_subprocess_exec", forbidden_spawn)

    assert (
        await prefetch._find_unique_symbol_location(
            "target_function", tmp_path, timeout=0
        )
        is None
    )


def test_prefetch_prefers_function_body(tmp_path) -> None:
    from agent_coder.agent.prefetch import _format_prefetched_file

    (tmp_path / "module.py").write_text(
        ("# " + "x" * 900 + "\n") * 15
        + "def target_function():\n"
        + "    return IMPORTANT_BODY_MARKER\n"
    )

    result = _format_prefetched_file(
        tmp_path,
        "module.py",
        target_line=16,
        max_chars=500,
    )

    assert result is not None
    assert "16│ def target_function():" in result
    assert "17│     return IMPORTANT_BODY_MARKER" in result
    assert len(result) <= 500


@pytest.mark.asyncio
async def test_prefetch_explicit_path_fallback(tmp_path, monkeypatch) -> None:
    from agent_coder.agent import prefetch

    (tmp_path / "module.py").write_text(
        "# EXPLICIT_FILE_MARKER\n"
        + "# filler\n" * 300
        + "def target_function():\n"
        + "    return 42\n"
    )

    monkeypatch.setattr(prefetch, "PREFETCH_MAX_SCAN_BYTES", 1024)

    read_paths: dict[str, str] = {}

    ctx = await prefetch.build_prefetch_context(
        "Fix target_function() in module.py",
        tmp_path,
        read_paths=read_paths,
    )

    assert "EXPLICIT_FILE_MARKER" in ctx
    assert "def target_function():" not in ctx
    assert "module.py" in read_paths


@pytest.mark.asyncio
async def test_prefetch_symbol_only_does_not_fallback(tmp_path, monkeypatch) -> None:
    from agent_coder.agent import prefetch

    (tmp_path / "module.py").write_text(
        "# filler\n" * 300 + "def target_function():\n" + "    return 42\n"
    )

    monkeypatch.setattr(prefetch, "PREFETCH_MAX_SCAN_BYTES", 1024)

    read_paths: dict[str, str] = {}

    ctx = await prefetch.build_prefetch_context(
        "Fix target_function()",
        tmp_path,
        read_paths=read_paths,
    )

    assert ctx == ""
    assert read_paths == {}


@pytest.mark.asyncio
async def test_ast_method_with_duplicate_name(tmp_path, monkeypatch):
    from agent_coder.agent import prefetch

    (tmp_path / "a.py").write_text(
        "class A(Base):\n    'description'\n    @staticmethod\n    def run(): return 42\nclass B:\n    def run(): pass\n"
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("explicit symbol should not invoke rg")

    monkeypatch.setattr(prefetch, "_find_unique_symbol_location", forbidden)
    result = await build_prefetch_context("Fix A.run() in a.py", tmp_path)
    assert "class A(Base)" in result and "@staticmethod" in result
    assert "строки 3-4" in result and "class B" not in result


@pytest.mark.asyncio
async def test_ast_budget(tmp_path):
    (tmp_path / "a.py").write_text(
        "@decorator\ndef target_function():\n"
        + "    print('я'*100) # "
        + "я" * 300
        + "\n"
        + ("    pass # " + "я" * 300 + "\n") * 200
    )
    result = await build_prefetch_context("target_function() in a.py", tmp_path)
    assert "1│ @decorator" in result and "усечено" in result
    assert len(result.split("\n", 1)[1].encode()) <= 16000


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["a.py", "a.txt"])
async def test_ast_fallback_window(tmp_path, filename):
    (tmp_path / filename).write_text("# previous\ndef target_function(:\n# following\n")
    result = await build_prefetch_context(f"target_function() in {filename}", tmp_path)
    assert "previous" in result and "following" in result


def test_filename_candidates():
    assert extract_candidate_symbols("Data.custom A.run", paths={"Data.custom"}) == [
        "A.run"
    ]
    files = "README.md NOTES.md LICENSE.txt CHANGELOG.md HISTORY.md"
    assert extract_candidate_symbols(f"{files} target_function()") == [
        "target_function"
    ]
    assert extract_candidate_symbols(
        "src/foo_bar.py CONFIG.YAML A.run() Outer.Inner.method Parser.json()"
    ) == ["A.run", "Outer.Inner.method", "Parser.json"]
