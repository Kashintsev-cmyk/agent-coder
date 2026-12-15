import sys
from pathlib import Path

import pytest

from agent_coder.codex.manager import CodexSessionManager, Conflict
from agent_coder.codex.models import OwnerRef
from agent_coder.codex.protocol import CodexError, check_thread, policy, sandbox_policy


def test_policy(tmp_path):
    result = {
        **policy(tmp_path),
        "modelProvider": "openai",
        "thread": {"id": "a"},
        "sandbox": sandbox_policy(True),
    }
    assert check_thread(result, tmp_path, True) == "a"
    with pytest.raises(CodexError):
        check_thread(result, tmp_path)
    for k, v in [
        ("networkAccess", True),
        ("excludeSlashTmp", False),
        ("excludeTmpdirEnvVar", False),
        ("writableRoots", ["/"]),
    ]:
        result["sandbox"] = {**sandbox_policy(True), k: v}
        with pytest.raises(CodexError):
            check_thread(result, tmp_path, True)


@pytest.mark.asyncio
async def test_explicit_and_volatile(tmp_path):
    owner = OwnerRef("a", "b", "c")
    other = tmp_path / "other"
    other.mkdir()

    def manager():
        return CodexSessionManager(
            tmp_path / "db", Path(sys.executable), [tmp_path, other], writable={other}
        )

    async with manager() as mgr:
        a = await mgr.create_session(owner, tmp_path)
        with pytest.raises(Conflict):
            await mgr.set_write(owner, a.id, True)
        b = await mgr.create_session(owner, other)
        assert not mgr.writing(b.id)
        await mgr.set_write(owner, b.id, True)
        assert mgr.writing(b.id)
    async with manager() as mgr:
        assert not mgr.writing(b.id)
