"""read_files: пакетное чтение через read_file._execute (scope, кап, digest)."""

from __future__ import annotations

import pytest

from agent_coder.tools import read_files as rf
from agent_coder.tools.registry import ToolContext


def _ctx(tmp_path, read_paths=None) -> ToolContext:
    return ToolContext(
        workspace=str(tmp_path),
        read_paths=read_paths,
    )


def test_read_files_schema_serializes_for_openai_function_call() -> None:
    import json

    from agent_coder.tools.read_files import read_files_tool

    schema = read_files_tool.to_openai_schema()
    assert json.loads(json.dumps(schema)) == schema
    assert schema["type"] == "function"
    assert schema["function"]["parameters"]["properties"]["paths"]["items"][
        "anyOf"
    ] == [
        {"type": "string"},
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "symbol": {"type": "string"},
                "outline": {"type": "boolean"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 0},
            },
            "required": ["path"],
        },
    ]


@pytest.mark.asyncio
async def test_list_files_timeout_is_reported(tmp_path, monkeypatch) -> None:
    import asyncio

    import agent_coder.tools.list_files as module

    async def slow_to_thread(*args, **kwargs):
        await asyncio.sleep(1)

    async def wait_for(awaitable, timeout):
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr(module.asyncio, "to_thread", slow_to_thread)
    monkeypatch.setattr(module.asyncio, "wait_for", wait_for)
    result = await module._execute_result({}, _ctx(tmp_path))
    assert result.status.name == "ERROR"
    assert "таймаут" in result.output


@pytest.mark.asyncio
async def test_list_files_excludes_versioned_venv_and_egg_info(tmp_path) -> None:
    from agent_coder.tools.list_files import _execute

    for rel in (".venv312/secret.py", "build.egg-info/PKG-INFO", "src.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    output = await _execute({}, _ctx(tmp_path))
    assert "src.py" in output
    assert ".venv312" not in output
    assert "egg-info" not in output


@pytest.mark.asyncio
async def test_batch_reads_all_and_writes_digests(tmp_path) -> None:
    (tmp_path / "a.py").write_text("def f():\n    pass\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("class B:\n    pass\n", encoding="utf-8")
    rp: dict[str, str] = {}
    out = await rf._execute({"paths": ["a.py", "b.py"]}, _ctx(tmp_path, rp))
    assert "a.py (строки" in out and "b.py (строки" in out
    assert set(rp) == {"a.py", "b.py"}


@pytest.mark.asyncio
async def test_too_many_paths_rejected(tmp_path) -> None:
    paths = [f"f{i}.py" for i in range(rf.MAX_BATCH_FILES + 1)]
    out = await rf._execute({"paths": paths}, _ctx(tmp_path))
    assert "Слишком много путей" in out


@pytest.mark.asyncio
async def test_paths_must_be_list(tmp_path) -> None:
    out = await rf._execute({"paths": "a.py"}, _ctx(tmp_path))
    assert out.startswith("Ошибка")


@pytest.mark.asyncio
async def test_structured_result_reports_missing_child_as_error(tmp_path) -> None:
    result = await rf._execute_result({"paths": ["missing.py"]}, _ctx(tmp_path))
    assert result.status.name == "ERROR"
    assert "Файл не найден" in result.output


@pytest.mark.asyncio
async def test_total_cap_skips_rest(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(rf, "MAX_TOTAL_BYTES", 200)
    (tmp_path / "a.py").write_text("x = 1\n" * 10, encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
    out = await rf._execute({"paths": ["a.py", "b.py"]}, _ctx(tmp_path))
    assert "лимит" in out and "b.py" in out


@pytest.mark.asyncio
async def test_already_read_full_read_returns_current_content(tmp_path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    rp = {"a.py": "old-digest"}
    out = await rf._execute({"paths": ["a.py"]}, _ctx(tmp_path, rp))
    assert "x = 1" in out
    assert "уже прочитан" not in out


@pytest.mark.asyncio
async def test_batch_ranges_and_scope(tmp_path) -> None:
    (tmp_path / "a.py").write_text("first\nsecond\nthird\n", encoding="utf-8")
    out = await rf._execute(
        {"paths": [{"path": "a.py", "offset": 1, "limit": 1}]}, _ctx(tmp_path)
    )
    assert "second" in out
    assert "first" not in out and "third" not in out
    out = await rf._execute(
        {"paths": [{"path": "../secret", "offset": 0, "limit": 1}]}, _ctx(tmp_path)
    )
    assert "Ошибка" in out


@pytest.mark.asyncio
async def test_batch_range_past_eof_is_reported_as_error(tmp_path) -> None:
    (tmp_path / "a.py").write_text("x\ny\n", encoding="utf-8")
    result = await rf._execute_result(
        {"paths": [{"path": "a.py", "offset": 50, "limit": 10}]}, _ctx(tmp_path)
    )
    assert result.status.name == "ERROR"
    assert "offset=50 за пределами файла (2 строк)" in result.output
    assert "offset не больше 2" in result.output


@pytest.mark.asyncio
async def test_mixed_ranges_errors_and_digests(tmp_path) -> None:
    (tmp_path / "a.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("other\n", encoding="utf-8")
    paths: dict[str, str] = {}
    result = await rf._execute_result(
        {
            "paths": [
                "b.py",
                {"path": "a.py", "offset": 1, "limit": 1},
                {"path": "a.py", "offset": 2, "limit": 1},
                "missing.py",
            ]
        },
        _ctx(tmp_path, paths),
    )
    assert result.status.name == "ERROR"
    assert all(s in result.output for s in ("other", "two", "three", "Файл не найден"))
    assert set(paths) == {"a.py", "b.py"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "item", [42, {}, {"path": "a", "offset": -1}, {"path": "a", "limit": "invalid"}]
)
async def test_invalid_batch_items(tmp_path, item) -> None:
    (tmp_path / "a").write_text("content", encoding="utf-8")
    result = await rf._execute_result({"paths": [item]}, _ctx(tmp_path))
    assert result.status.name == "ERROR"


@pytest.mark.asyncio
async def test_cap_excludes_digest_for_unreturned_file(tmp_path, monkeypatch) -> None:
    (tmp_path / "a").write_text("content\n", encoding="utf-8")
    monkeypatch.setattr(rf, "MAX_TOTAL_BYTES", 1)
    paths: dict[str, str] = {}
    result = await rf._execute_result({"paths": ["a"]}, _ctx(tmp_path, paths))
    assert "не включены в ответ" in result.output
    assert not paths


@pytest.mark.asyncio
async def test_single_and_batch_fragment_identity(tmp_path) -> None:
    from agent_coder.tools.read_file import _execute_result

    (tmp_path / "long.py").write_text(
        "x" * 5000 + "\nsecond line\n",
        encoding="utf-8",
    )

    single = await _execute_result({"path": "long.py"}, _ctx(tmp_path))
    batch = await rf._execute_result({"paths": ["long.py"]}, _ctx(tmp_path))

    assert single.read_fragments
    assert single.read_fragments == batch.read_fragments


@pytest.mark.asyncio
async def test_empty_file_has_structured_metadata(tmp_path) -> None:
    from agent_coder.tools.read_file import _execute_result

    (tmp_path / "empty.py").write_text("", encoding="utf-8")

    result = await _execute_result({"path": "empty.py"}, _ctx(tmp_path))

    assert len(result.read_fragments) == 1
    fragment = result.read_fragments[0]
    assert fragment.start == fragment.end == 0
    assert fragment.digest == "empty"


@pytest.mark.asyncio
async def test_partial_batch_preserves_successful_fragments(tmp_path) -> None:
    (tmp_path / "existing.py").write_text("value = 1\n", encoding="utf-8")

    result = await rf._execute_result(
        {"paths": ["existing.py", "missing.py"]},
        _ctx(tmp_path),
    )

    assert result.status.name == "ERROR"
    assert len(result.read_fragments) == 1
    assert result.read_fragments[0].path.endswith("existing.py")


@pytest.mark.asyncio
async def test_omitted_batch_file_has_no_fragment(tmp_path, monkeypatch) -> None:
    (tmp_path / "existing.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(rf, "MAX_TOTAL_BYTES", 1)

    result = await rf._execute_result({"paths": ["existing.py"]}, _ctx(tmp_path))

    assert not result.read_fragments
