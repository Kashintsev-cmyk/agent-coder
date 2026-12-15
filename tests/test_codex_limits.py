from agent_coder.codex.limits import windows
from agent_coder.telegram import codex_runtime as rt


def test_thresholds(monkeypatch, tmp_path):
    monkeypatch.setattr(rt.config, "TELEGRAM_USER_ID", 1)
    monkeypatch.setattr(rt.executor_state, "STATE_PATH", tmp_path / "state")

    def update(n):
        return rt.report_limits(
            1,
            {
                "rateLimits": {
                    "primary": {
                        "usedPercent": n,
                        "windowDurationMins": 300,
                        "resetsAt": 1800000000,
                    }
                }
            },
        )

    assert "UTC" in update(78)
    for n in (80, 90, 100):
        assert "Остаток" in update(n)
        assert "Остаток" not in update(n)
    assert "восстановлен" in update(0)
    assert "восстановлен" not in update(0)
    assert not windows({"rateLimits": {"secondary": {"usedPercent": None}}})
