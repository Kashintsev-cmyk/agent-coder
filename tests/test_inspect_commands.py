"""Тесты команд целевого просмотра: безопасность путей и лимиты."""

from pathlib import Path

from agent_coder.telegram.handlers.inspect import _clip, _safe_path


def test_safe_path_inside(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x", encoding="utf-8")
    got = _safe_path(str(tmp_path), "a.py")
    assert got is not None and got.name == "a.py"


def test_safe_path_blocks_parent(tmp_path: Path) -> None:
    assert _safe_path(str(tmp_path), "../etc/passwd") is None


def test_safe_path_blocks_absolute(tmp_path: Path) -> None:
    assert _safe_path(str(tmp_path), "/etc/passwd") is None


def test_clip_truncates() -> None:
    lines = [f"L{i}" for i in range(10)]
    out = _clip(lines, 3, "hint")
    assert "L0" in out and "L2" in out and "L9" not in out
    assert "обрезано" in out and "hint" in out


def test_clip_no_truncate_when_short() -> None:
    out = _clip(["a", "b"], 10, "hint")
    assert out == "a\nb"
