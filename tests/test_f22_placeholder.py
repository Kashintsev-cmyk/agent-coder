"""F22: placeholder без шума при инициализации; grok-4.20 в fallback."""

from __future__ import annotations

import logging

import pytest

from agent_coder.model_catalog import ModelCatalog
from agent_coder.models import _make_placeholder


def test_make_placeholder_warns_by_default(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="agent_coder.models"):
        _make_placeholder("no/such-id-xyz")
    assert any("placeholder" in r.message.lower() for r in caplog.records)


def test_make_placeholder_quiet_when_warn_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="agent_coder.models"):
        _make_placeholder("no/such-id-xyz", warn=False)
    assert not any("placeholder" in r.message.lower() for r in caplog.records)


def test_load_from_fallback_quiet(caplog: pytest.LogCaptureFixture) -> None:
    """Инициализация catalog не должна шуметь placeholder-warning'ами."""
    cat = ModelCatalog()
    with caplog.at_level(logging.WARNING, logger="agent_coder.models"):
        cat.load_from_fallback()
    assert not any("placeholder" in r.message.lower() for r in caplog.records)
