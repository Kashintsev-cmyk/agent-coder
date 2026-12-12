"""scripts/cleanup_stale_sessions.py: правило «старше 30 дней» ИЛИ «модель вне списка»."""

from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest

from agent_coder.agent import session_index as _si
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.agent.session_index import INDEX_FILENAME, SessionIndex
from agent_coder.config import config

_SCRIPT = (
    Path(__file__).resolve().parent.parent / "scripts" / "cleanup_stale_sessions.py"
)
_DAY = 86400
_ALLOWED = "allowed/model-a"
_FOREIGN = "foreign/model-x"


def _load_script():
    spec = importlib.util.spec_from_file_location("cleanup_stale_sessions", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sessions_dir = tmp_path / "stale-sessions"
    sessions_dir.mkdir()
    monkeypatch.setattr(config, "SESSIONS_DIR", sessions_dir)
    monkeypatch.setattr(config, "CURATED_MODEL_IDS", [_ALLOWED], raising=False)
    monkeypatch.setattr(_si, "index", SessionIndex(path=sessions_dir / INDEX_FILENAME))
    return sessions_dir


def _make(model: str, *, age_days: float, title: str) -> Session:
    s = Session.new(
        workspace="/home/botuser/bots/proj", model=model, mode=Mode.ACT, title=title
    )
    s.messages = [{"role": "user", "content": "задача"}]
    s.save()
    ts = time.time() - age_days * _DAY
    s.created_at = ts
    s.save()
    return s


def test_old_session_is_candidate(env: Path) -> None:
    mod = _load_script()
    old = _make(_ALLOWED, age_days=31, title="old")
    cutoff = time.time() - 30 * _DAY
    assert mod._reasons(Session.load(old.id), cutoff, {_ALLOWED}) == ["старше срока"]


def test_foreign_model_is_candidate_regardless_of_age(env: Path) -> None:
    mod = _load_script()
    fresh = _make(_FOREIGN, age_days=1, title="fresh-foreign")
    cutoff = time.time() - 30 * _DAY
    reasons = mod._reasons(Session.load(fresh.id), cutoff, {_ALLOWED})
    assert reasons == [f"модель {_FOREIGN} вне списка"]


def test_fresh_allowed_session_is_kept(env: Path) -> None:
    mod = _load_script()
    keep = _make(_ALLOWED, age_days=1, title="keep")
    cutoff = time.time() - 30 * _DAY
    assert mod._reasons(Session.load(keep.id), cutoff, {_ALLOWED}) == []


def test_dry_run_deletes_nothing(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    victim = _make(_FOREIGN, age_days=1, title="victim")
    monkeypatch.setattr("sys.argv", ["cleanup_stale_sessions.py", "--dry-run"])
    assert mod.main() == 0
    assert (env / f"{victim.id}.json").exists()
    assert "[dry-run]" in capsys.readouterr().out


def test_real_run_removes_candidate_and_keeps_backup(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script()
    victim = _make(_FOREIGN, age_days=1, title="victim")
    keep = _make(_ALLOWED, age_days=1, title="keep")
    backup = env / "backup"
    monkeypatch.setattr(
        "sys.argv", ["cleanup_stale_sessions.py", "--backup-dir", str(backup)]
    )
    assert mod.main() == 0
    assert not (env / f"{victim.id}.json").exists()
    assert (backup / f"{victim.id}.json").exists()
    assert (env / f"{keep.id}.json").exists()
