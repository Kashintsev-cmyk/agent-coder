"""Deterministic adaptive watchdog regression tests."""

import json

import pytest

from agent_coder.agent.progress import ProgressState
from agent_coder.tools.registry import ReadFragment


def test_productive_read_coverage() -> None:
    state = ProgressState.restore({})

    for i in range(100):
        assert state.observe_read(ReadFragment(f"file{i}.py", 0, 100, "content"))

    assert not state.observe_read(ReadFragment("file0.py", 0, 100, "content"))


def test_overlapping_ranges() -> None:
    state = ProgressState.restore({})

    assert state.observe_read(ReadFragment("a.py", 0, 100, "a"))
    assert state.observe_read(ReadFragment("a.py", 50, 150, "b"))
    assert not state.observe_read(ReadFragment("a.py", 20, 120, "c"))
    assert state.read_coverage["a.py"] == [(0, 150)]


def test_invalid_empty_fragment_is_not_progress() -> None:
    state = ProgressState.restore({})
    assert not state.observe_read(ReadFragment("empty.py", 0, 0, "invalid"))


def test_changed_fragment_is_progress() -> None:
    state = ProgressState.restore({})

    assert state.observe_read(ReadFragment("a.py", 0, 10, "old"))
    assert state.observe_read(ReadFragment("a.py", 0, 10, "new"))
    assert not state.observe_read(ReadFragment("a.py", 0, 10, "new"))


@pytest.mark.parametrize("pattern", ["A", "AB", "ABC"])
def test_detects_cycles(pattern: str) -> None:
    state = ProgressState.restore({})
    sequence = pattern * 3

    for signature in sequence[:-1]:
        assert state.observe_signature(signature) == 0

    assert state.observe_signature(sequence[-1]) == len(pattern)


def test_unique_signatures_do_not_trigger_cycle() -> None:
    state = ProgressState.restore({})

    for i in range(100):
        assert state.observe_signature(f"unique-{i}") == 0

    assert len(state.recent_signatures) <= 9
    assert all(len(value) == 64 for value in state.recent_signatures)


def test_changed_result_breaks_cycle() -> None:
    state = ProgressState.restore({})

    for signature in ("A", "A", "B", "A", "A", "C"):
        assert state.observe_signature(signature) == 0


def test_progress_survives_json_roundtrip() -> None:
    state = ProgressState.restore({})
    assert state.observe_read(ReadFragment("a.py", 0, 100, "a"))

    for signature in "ABABA":
        assert state.observe_signature(signature) == 0

    watchdog = {}
    state.persist(watchdog)

    restored = ProgressState.restore(json.loads(json.dumps(watchdog)))

    assert not restored.observe_read(ReadFragment("a.py", 0, 100, "a"))
    assert restored.observe_read(ReadFragment("a.py", 100, 200, "b"))
    assert restored.observe_signature("B") == 2


def test_digest_cache_is_bounded_without_losing_coverage() -> None:
    from agent_coder.agent.progress import _MAX_READ_DIGESTS

    state = ProgressState.restore({})

    for i in range(_MAX_READ_DIGESTS + 10):
        assert state.observe_read(ReadFragment("large.py", i, i + 1, str(i)))

    assert len(state.read_digests) == _MAX_READ_DIGESTS
    assert state.read_coverage["large.py"] == [(0, _MAX_READ_DIGESTS + 10)]

    # Eviction of a digest must not make old lines new again.
    assert not state.observe_read(ReadFragment("large.py", 0, 1, "0"))


def test_legacy_watchdog_can_be_restored() -> None:
    state = ProgressState.restore(
        {
            "iterations_since_progress": 2,
            "consecutive_errors": 1,
            "prev_call_sig": "legacy raw signature",
            "identical_streak": 1,
            "seen_paths": ["read_file:old.py"],
        }
    )

    assert state.iterations_since_progress == 2
    assert state.consecutive_errors == 1
    assert state.recent_signatures == []

    assert state.observe_read(ReadFragment("old.py", 0, 10, "content"))

    assert state.observe_signature("new") == 0


def test_alternating_file_content_does_not_hide_cycle() -> None:
    state = ProgressState.restore({})

    for i, content in enumerate("ABABAB"):
        assert state.observe_read(ReadFragment("a.py", 0, 10, content))

        cycle = state.observe_signature(content)

        if i < 5:
            assert cycle == 0
        else:
            assert cycle == 2


def test_result_fingerprint_is_stable() -> None:
    from agent_coder.agent.progress import result_fingerprint
    from agent_coder.tools.registry import ToolExecutionResult, ToolStatus

    first = ToolExecutionResult("output", ToolStatus.SUCCESS_NO_CHANGE)
    second = ToolExecutionResult("output", ToolStatus.SUCCESS_NO_CHANGE)

    assert result_fingerprint(first) == result_fingerprint(second)


def test_result_fingerprint_distinguishes_status_and_content() -> None:
    from agent_coder.agent.progress import result_fingerprint
    from agent_coder.tools.registry import ToolExecutionResult, ToolStatus

    first = ToolExecutionResult("output", ToolStatus.SUCCESS_NO_CHANGE)
    second = ToolExecutionResult("output", ToolStatus.ERROR)
    third = ToolExecutionResult("new output", ToolStatus.SUCCESS_NO_CHANGE)

    assert (
        len(
            {
                result_fingerprint(first),
                result_fingerprint(second),
                result_fingerprint(third),
            }
        )
        == 3
    )


def test_discovery_progress_survives_continuation() -> None:
    state = ProgressState.restore({})

    assert state.observe_discovery("search", "first match")
    assert state.observe_discovery("search", "second match")
    assert not state.observe_discovery("search", "first match")

    watchdog = {}
    state.persist(watchdog)

    restored = ProgressState.restore(json.loads(json.dumps(watchdog)))

    assert not restored.observe_discovery("search", "second match")
    assert restored.observe_discovery("search", "third match")


def test_discovery_has_no_artificial_cap() -> None:
    state = ProgressState.restore({})

    for i in range(5000):
        assert state.observe_discovery("search", str(i))

    assert len(state.discovery_digests) == 5000
    assert not state.observe_discovery("search", "4999")


def test_empty_file_counts_as_progress_only_once() -> None:
    from agent_coder.tools.registry import ReadFragment

    state = ProgressState.restore({})
    fragment = ReadFragment("/project/empty.py", 0, 0, "empty")

    assert state.observe_read(fragment)
    assert not state.observe_read(fragment)


def test_read_coverage_has_no_artificial_cap() -> None:
    state = ProgressState.restore({})

    for i in range(8200):
        assert state.observe_read(ReadFragment(f"/project/{i}.py", 0, 1, "digest"))

    assert len(state.read_coverage) == 8200

    assert not state.observe_read(ReadFragment("/project/8199.py", 0, 1, "digest"))
