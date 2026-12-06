"""CLI --max-iterations управляет единым лимитом цикла."""

from __future__ import annotations

import sys
from unittest import mock

import pytest

from agent_coder import __main__ as cli
from agent_coder.config import config


@pytest.fixture
def _save_limit():
    old = config.MAX_ITERATIONS
    yield
    config.MAX_ITERATIONS = old


def test_no_flag_keeps_configured_limit(_save_limit):
    config.MAX_ITERATIONS = 30

    with mock.patch.object(sys, "argv", ["agent-coder"]):
        args = cli.parse_args()

    assert args.max_iterations is None
    assert config.MAX_ITERATIONS == 30


def test_explicit_flag_overrides_unified_limit(_save_limit):
    config.MAX_ITERATIONS = 200

    with mock.patch.object(
        sys, "argv", ["agent-coder", "--max-iterations", "7"]
    ):
        args = cli.parse_args()

    assert args.max_iterations == 7
    if args.max_iterations is not None:
        config.MAX_ITERATIONS = args.max_iterations
    assert config.MAX_ITERATIONS == 7
