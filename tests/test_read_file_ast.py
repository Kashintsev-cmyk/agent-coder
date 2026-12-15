import pytest

from agent_coder.agent.progress import ProgressState
from agent_coder.config import config
from agent_coder.tools.read_file import _execute_result
from agent_coder.tools.read_files import _execute_result as batch
from agent_coder.tools.registry import ToolContext, ToolStatus

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / "a.py").write_text(
        "class A:\n    @staticmethod\n    def run():\n        return 42\nclass B:\n    def run(self): pass\n"
    )
    return ToolContext(workspace=str(tmp_path), read_paths={})


async def test_exact(ctx):
    outcome = await _execute_result({"path": "a.py", "symbol": "A.run"}, ctx)
    assert "a.py (строки 2-4 из 6):" in outcome.output
    assert "@staticmethod" in outcome.output and "class B" not in outcome.output
    old = await _execute_result({"path": "a.py", "offset": 1, "limit": 3}, ctx)
    assert old.read_fragments == outcome.read_fragments
    progress = ProgressState(0, 0, None, 0, set())
    (fragment,) = outcome.read_fragments
    assert progress.observe_read(fragment) and (not progress.observe_read(fragment))


@pytest.mark.parametrize(
    "args,text",
    [
        ({"outline": True}, "A.run [2-4]"),
        ({"symbol": "run"}, "B.run"),
        ({"symbol": "xxx"}, "A.run"),
        ({"symbol": "x", "outline": True}, "несовместим"),
        ({"symbol": " "}, "непустая"),
    ],
)
async def test_metadata(ctx, args, text):
    result = await _execute_result({"path": "a.py", **args}, ctx)
    assert text in result.output and (not result.read_fragments)


async def test_batch(ctx):
    result = await batch(
        {
            "paths": [
                {"path": "a.py", "symbol": "A.run"},
                {"path": "a.py", "outline": True},
            ]
        },
        ctx,
    )
    assert len(result.read_fragments) == 1 and "B.run" in result.output


async def test_fallback(ctx, tmp_path):
    for name in ("bad.py", "bad.txt"):
        (tmp_path / name).write_text("def (\nsecond\n")
        result = await _execute_result({"path": name, "symbol": "f", "offset": 1}, ctx)
        assert "second" in result.output and "def (" not in result.output
    result = await _execute_result({"path": "bad.py", "symbol": "f"}, ctx)
    assert "syntax_error" in result.output and "def (" in result.output


async def test_bounds(ctx, tmp_path):
    (tmp_path / "link.py").symlink_to(tmp_path.parent / "outside.py")
    for path in ("missing.py", "link.py", "../outside.py"):
        result = await _execute_result({"path": path, "outline": True}, ctx)
        assert result.status == ToolStatus.ERROR


async def test_large(ctx, tmp_path):
    (tmp_path / "big.py").write_text(
        "# filler\n" * 10000 + "def f():\n" + "    pass\n" * 2000
    )
    args = {"path": "big.py", "symbol": "f"}
    first = await _execute_result(args, ctx)
    end = first.read_fragments[0].end
    assert 10000 < end < 12001 and f"offset={end}" in first.output
    assert len(first.output) < config.TOOL_RESULT_MAX_CHARS
    second = await _execute_result(dict(args, offset=end), ctx)
    assert second.read_fragments[0].start == end
    result = await batch({"paths": [args, args]}, ctx)
    assert len(result.read_fragments) == 1 and "№2" in result.output


async def test_alias_and_local_references(tmp_path):
    (tmp_path / "a.py").write_text(
        "def helper(): return 42\ndef work(): return helper()\n"
    )
    ctx = ToolContext(workspace=str(tmp_path), project_aliases={"lib": str(tmp_path)})
    result = await _execute_result({"path": "@lib/a.py", "symbol": "work"}, ctx)
    assert "helper (стр. 1)" in result.output and "return 42" not in result.output
    assert result.read_fragments[0].path.startswith("@lib:")


async def test_large_broken_file(ctx, tmp_path):
    (tmp_path / "bad.py").write_text("def (\n" + "# filler\n" * 10000)
    result = await _execute_result({"path": "bad.py", "symbol": "work"}, ctx)
    assert result.status == ToolStatus.ERROR and "offset=0" in result.output
