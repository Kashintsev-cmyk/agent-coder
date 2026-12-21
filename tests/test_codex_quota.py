import pytest

from agent_coder.codex.limits import (
    QuotaAction,
    QuotaCache,
    decide,
    parse_windows,
)


def payload(remaining, weekly=100, reset=2000):
    return {
        "rateLimits": {
            "limitId": "codex",
            "primary": {
                "usedPercent": 100 - remaining,
                "windowDurationMins": 300,
                "resetsAt": reset,
            },
            "secondary": {
                "usedPercent": 100 - weekly,
                "windowDurationMins": 10080,
                "resetsAt": reset,
            },
        }
    }


@pytest.mark.parametrize(
    ("remaining", "action"),
    [
        (100, QuotaAction.ALLOW),
        (21, QuotaAction.ALLOW),
        (20, QuotaAction.WARN),
        (11, QuotaAction.WARN),
        (10, QuotaAction.CONFIRM),
        (1, QuotaAction.CONFIRM),
        (0, QuotaAction.BLOCK),
    ],
)
def test_policy_boundaries(remaining, action):
    snapshot = QuotaCache().observe("default", payload(remaining))
    decision = decide(snapshot, wall_time=1000)
    assert decision.action == action
    assert decision.remaining == remaining


def test_weekly_limit_takes_priority():
    snapshot = QuotaCache().observe("default", payload(90, weekly=5))
    decision = decide(snapshot, wall_time=1000)
    assert decision.action == QuotaAction.CONFIRM
    assert decision.remaining == 5


def test_exhausted_weekly_limit_blocks():
    snapshot = QuotaCache().observe("default", payload(90, weekly=0))
    assert decide(snapshot, wall_time=1000).action == QuotaAction.BLOCK


def test_unknown_quota_warns():
    decision = decide(None)
    assert decision.action == QuotaAction.WARN
    assert decision.remaining is None
    assert decision.reason == "quota_unknown"


def test_empty_snapshot_warns():
    snapshot = QuotaCache().observe("default", {})
    assert decide(snapshot).action == QuotaAction.WARN


def test_expired_reset_does_not_invent_recovery():
    snapshot = QuotaCache().observe("default", payload(0, reset=1000))
    decision = decide(snapshot, wall_time=1000)
    assert decision.action == QuotaAction.WARN
    assert decision.remaining is None


def test_unknown_reset_preserves_observed_limit():
    snapshot = QuotaCache().observe("default", payload(0, reset=None))
    assert decide(snapshot, wall_time=1000).action == QuotaAction.BLOCK


def test_cache_ttl():
    cache = QuotaCache()
    snapshot = cache.observe("default", payload(80), now=100)
    assert cache.get("default", now=100) == snapshot
    assert cache.get("default", now=159.999) == snapshot
    assert cache.get("default", now=160) is None
    assert cache.get("default", now=99) is None


def test_profile_isolation():
    cache = QuotaCache()
    first = cache.observe("first", payload(80), now=100)
    second = cache.observe("second", payload(5), now=100)
    assert cache.get("first", now=101) == first
    assert cache.get("second", now=101) == second
    assert cache.get("unknown", now=101) is None


def test_cache_replaces_snapshot():
    cache = QuotaCache()
    cache.observe("default", payload(80), now=100)
    latest = cache.observe("default", payload(5), now=110)
    assert cache.get("default", now=111) == latest


def test_cache_invalidation():
    cache = QuotaCache()
    cache.observe("first", payload(80), now=100)
    cache.observe("second", payload(80), now=100)
    cache.invalidate("first")
    assert cache.get("first", now=101) is None
    assert cache.get("second", now=101) is not None
    cache.clear()
    assert cache.get("second", now=101) is None


@pytest.mark.parametrize("used", [True, False, -1, "90", 90.5, None])
def test_invalid_usage_ignored(used):
    data = {"rateLimits": {"primary": {"usedPercent": used}}}
    assert parse_windows(data) == ()


def test_usage_above_100_clamped():
    data = {"rateLimits": {"primary": {"usedPercent": 120}}}
    assert parse_windows(data)[0].remaining == 0


def test_window_metadata_preserved():
    primary, secondary = parse_windows(payload(80, weekly=50))
    assert primary.duration_minutes == 300
    assert secondary.duration_minutes == 10080
    assert primary.resets_at == 2000
    assert primary.limit_id == "codex"


def test_invalid_metadata_ignored():
    data = {
        "rateLimits": {
            "primary": {
                "usedPercent": 50,
                "windowDurationMins": -1,
                "resetsAt": True,
            }
        }
    }
    window = parse_windows(data)[0]
    assert window.duration_minutes is None
    assert window.resets_at is None


def test_duplicate_limits_use_lower_remaining():
    data = payload(80)
    data["rateLimitsByLimitId"] = {"codex": {"primary": {"usedPercent": 95}}}
    snapshot = QuotaCache().observe("default", data)
    assert decide(snapshot, wall_time=1000).remaining == 5


def test_unrelated_model_limit_does_not_block():
    data = payload(80)
    data["rateLimitsByLimitId"] = {"other-model": {"primary": {"usedPercent": 100}}}
    snapshot = QuotaCache().observe("default", data)
    assert decide(snapshot, wall_time=1000).action == QuotaAction.ALLOW


def test_explicit_model_limit_blocks():
    data = payload(80)
    data["rateLimitsByLimitId"] = {"selected-model": {"primary": {"usedPercent": 100}}}
    snapshot = QuotaCache().observe("default", data)
    decision = decide(
        snapshot,
        model_limit_ids=frozenset({"selected-model"}),
        wall_time=1000,
    )
    assert decision.action == QuotaAction.BLOCK


def test_invalid_limit_identifier_ignored():
    data = {
        "rateLimits": {
            "limitId": "invalid limit",
            "primary": {"usedPercent": 100},
        }
    }
    assert parse_windows(data) == ()


def partial_payload(remaining):
    return {"rateLimits": {"primary": {"usedPercent": 100 - remaining}}}


def test_partial_update_preserves_weekly_block():
    cache = QuotaCache()
    cache.observe("default", payload(80, weekly=0), now=100)
    snapshot = cache.observe("default", partial_payload(90), now=110, partial=True)
    assert decide(snapshot, wall_time=1000).action == QuotaAction.BLOCK


def test_partial_update_does_not_refresh_weekly_ttl():
    cache = QuotaCache()
    cache.observe("default", payload(80, weekly=0), now=100)
    cache.observe("default", partial_payload(90), now=150, partial=True)
    snapshot = cache.get("default", now=160)
    assert snapshot is not None
    assert len(snapshot.windows) == 1
    decision = decide(snapshot, wall_time=1000)
    assert decision.action == QuotaAction.WARN
    assert decision.reason == "quota_partial"


def test_missing_window_warns():
    snapshot = QuotaCache().observe("default", partial_payload(90))
    decision = decide(snapshot)
    assert decision.action == QuotaAction.WARN
    assert decision.reason == "quota_partial"


def test_partial_known_zero_blocks():
    snapshot = QuotaCache().observe("default", partial_payload(0))
    assert decide(snapshot).action == QuotaAction.BLOCK


def test_partial_critical_requires_confirmation():
    snapshot = QuotaCache().observe("default", partial_payload(5))
    assert decide(snapshot).action == QuotaAction.CONFIRM


def test_empty_partial_does_not_erase_quota():
    cache = QuotaCache()
    cache.observe("default", payload(80, weekly=0), now=100)
    snapshot = cache.observe("default", {}, now=110, partial=True)
    assert decide(snapshot, wall_time=1000).action == QuotaAction.BLOCK


def test_full_observation_replaces_previous_windows():
    cache = QuotaCache()
    cache.observe("default", payload(80, weekly=0), now=100)
    snapshot = cache.observe("default", partial_payload(90), now=110)
    assert len(snapshot.windows) == 1
    assert decide(snapshot).reason == "quota_partial"


def test_older_partial_update_ignored():
    cache = QuotaCache()
    cache.observe("default", partial_payload(0), now=110)
    snapshot = cache.observe("default", partial_payload(90), now=105, partial=True)
    assert decide(snapshot).action == QuotaAction.BLOCK
