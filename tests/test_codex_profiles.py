import json

import pytest

from agent_coder.codex.profiles import CodexError, homes, pin


def test_pins(tmp_path):
    a = tmp_path / "a"
    a.mkdir(mode=0o700)
    a.chmod(0o775)
    with pytest.raises(ValueError):
        homes(json.dumps({"default": str(a)}))
    a.chmod(0o700)
    with pytest.raises(ValueError):
        homes(json.dumps({"default": str(a), "x": str(a)}))
    assert homes(json.dumps({"default": str(a)}))["default"] == a
    binding = tmp_path / "pin"
    for _ in range(2):
        pin(binding, a, {"account": {"email": "hello@test"}})
    assert "hello" not in binding.read_text()
    with pytest.raises(CodexError):
        pin(binding, a, {"account": {"email": "other"}})
    with pytest.raises(CodexError):
        pin(binding, tmp_path, {"account": {"email": "hello@test"}})


@pytest.mark.asyncio
async def test_profile_selection(tmp_path):
    import sys
    from pathlib import Path

    from agent_coder.codex.manager import CodexSessionManager, Conflict
    from agent_coder.codex.models import OwnerRef

    owner = OwnerRef("a", "b", "c")
    async with CodexSessionManager(
        tmp_path / "db",
        Path(sys.executable),
        [tmp_path],
        profiles={"default": tmp_path / "a", "two": tmp_path / "b"},
    ) as mgr:
        s = await mgr.create_session(owner, tmp_path)
        mgr.select_profile("two")
        assert not await mgr.list_sessions(owner)
        with pytest.raises(Conflict):
            await mgr.get_session(owner, s.id)
        assert (await mgr.create_session(owner, tmp_path)).profile_id == "two"
        async with mgr._gate:
            with pytest.raises(Conflict):
                mgr.select_profile("default")
