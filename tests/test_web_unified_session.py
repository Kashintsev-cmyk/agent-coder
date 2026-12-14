"""Создание Web-сессии без устаревшего режима."""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from agent_coder import web as web_mod


@pytest.mark.parametrize(
    "recommended",
    ["vendor/recommended", None],
)
async def test_create_session_without_mode(monkeypatch, tmp_path, recommended):
    project = {
        "path": str(tmp_path),
        "name": "test-project",
    }

    monkeypatch.setattr(
        web_mod,
        "_body",
        AsyncMock(return_value={"project": str(tmp_path)}),
    )
    monkeypatch.setattr(
        web_mod,
        "_project_for_path",
        lambda path: project,
    )

    resolve = Mock(return_value=recommended)
    monkeypatch.setattr(web_mod.router, "resolve", resolve)

    response = await web_mod.create_session({web_mod.USER_ID: 1})

    assert response.status == 201
    resolve.assert_called_once_with()

    data = json.loads(response.text)

    assert data["model"] == (recommended or web_mod.config.DEFAULT_MODEL_ID)
    assert "mode" not in data
