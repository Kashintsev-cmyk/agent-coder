import asyncio
from types import SimpleNamespace

import pytest

from agent_coder.codex.approvals import describe
from agent_coder.telegram import codex_approval as ui


@pytest.mark.asyncio
async def test_binding(monkeypatch):
    monkeypatch.setattr(ui.rt.config, "TELEGRAM_USER_ID", 1)
    s = SimpleNamespace(owner=ui.rt.owner(1), id="session", profile_id="a")
    monkeypatch.setattr(ui.rt, "_active", {(1, "session"): "task"})
    mgr = SimpleNamespace(profile="b")
    monkeypatch.setattr(ui.rt, "manager", lambda: mgr)
    f = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(ui, "pending", {"k": (s, "task", 3, f)})
    key = "cxapprove:k:yes"
    assert not ui.resolve(1, 3, key)
    mgr.profile = "a"
    assert not ui.resolve(2, 3, key)
    assert not ui.resolve(1, 4, key)
    assert ui.resolve(1, 3, key) and f.result()
    assert not ui.resolve(1, 3, key)


def test_scope(tmp_path):
    r = {"method": "item/fileChange/requestApproval", "params": {}}

    def check(path):
        return describe(r, tmp_path, [{"kind": {"type": "update"}, "path": path}])

    assert not check("../x")
    assert not check(".git/config")
    assert check("x")
    r["params"]["grantRoot"] = str(tmp_path)
    assert not check("x")
