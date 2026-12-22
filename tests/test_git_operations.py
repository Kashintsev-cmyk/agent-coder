import subprocess

import pytest

from agent_coder.git.operations import operation, stage_paths
from agent_coder.workspace_lock import acquire


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "config.key",
        "../outside",
        "/etc/passwd",
        ".git/config",
        "credentials.json",
    ],
)
def test_stage_rejects_unsafe_paths(tmp_path, name):
    with pytest.raises(ValueError):
        stage_paths(tmp_path, [name])


def test_stage_digest_detects_changes(tmp_path):
    from agent_coder.git.operations import stage_digest

    path = tmp_path / "app.py"
    path.write_text("before")
    before = stage_digest(tmp_path, ["app.py"])

    path.write_text("after")
    assert stage_digest(tmp_path, ["app.py"]) != before

    path.unlink()
    assert stage_digest(tmp_path, ["app.py"]) != before


def test_stage_digest_rejects_symlink(tmp_path):
    from agent_coder.git.operations import stage_digest

    target = tmp_path / "target.py"
    target.write_text("content")
    (tmp_path / "link.py").symlink_to(target)

    with pytest.raises(ValueError):
        stage_digest(tmp_path, ["link.py"])


@pytest.mark.asyncio
async def test_initial_managed_commit(tmp_path):
    subprocess.run(
        ["git", "init", "-q", str(tmp_path)],
        check=True,
    )
    (tmp_path / "app.py").write_text("hello\n")

    lease = await acquire(tmp_path)
    try:
        token, _ = await operation(tmp_path, lease, "stage", ["app.py"])
        await operation(tmp_path, lease, "stage", ["app.py"], expected=token)
        token, _ = await operation(tmp_path, lease, "commit", ["first"])
        await operation(tmp_path, lease, "commit", ["first"], expected=token)
    finally:
        lease.release()

    assert (
        subprocess.check_output(
            ["git", "log", "-1", "--format=%s"], cwd=tmp_path
        ).strip()
        == b"first"
    )
