from unittest.mock import Mock

import pytest

from agent_coder.shell_runner import clean_env, run_shell
from agent_coder.workspace_env import (
    project_uv_env,
)
from agent_coder.workspace_lock import hold


def test_uv_cache_is_local(tmp_path):
    env = project_uv_env(tmp_path)
    assert env == {
        "UV_CACHE_DIR": str(tmp_path / ".cache" / "uv"),
        "UV_LINK_MODE": "copy",
    }
    assert not (tmp_path / ".cache").exists()


@pytest.mark.parametrize("name", [".cache", ".cache/uv"])
def test_uv_cache_symlinks_rejected(tmp_path, name):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="Unsafe"):
        project_uv_env(tmp_path)


async def test_agent_shell_local_cache(tmp_path):
    async with hold(tmp_path):
        result = await run_shell(
            'printf "%s" "$UV_CACHE_DIR"', cwd=tmp_path, env=clean_env()
        )
    if result.stderr.startswith("bwrap: ") and "namespace" in result.stderr:
        pytest.skip("host does not allow bubblewrap namespaces")
    assert result.returncode == 0
    assert result.stdout == str(tmp_path / ".cache" / "uv")


def test_bootstrap_uv_cache_defaults(tmp_path, monkeypatch):
    from agent_coder import scaffold

    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    run = Mock()
    monkeypatch.setattr(scaffold.subprocess, "run", run)
    scaffold._run(tmp_path, ["uv", "lock"], 5)
    assert run.call_args.kwargs["env"]["UV_CACHE_DIR"] == str(
        tmp_path / ".cache" / "uv"
    )
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "operator-cache"))
    scaffold._run(tmp_path, ["uv", "lock"], 5)
    assert run.call_args.kwargs["env"]["UV_CACHE_DIR"] == str(
        tmp_path / "operator-cache"
    )
