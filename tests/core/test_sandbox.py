import os
import subprocess
from pathlib import Path

import pytest

from agent_coder.core import sandbox


@pytest.fixture
def layout(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    project, neighbour = home / "bots" / "proj", home / "bots" / "other"
    state = home / ".agent-coder" / "claude"
    for path in (project / ".git", neighbour, state, home / ".ssh"):
        path.mkdir(parents=True)
    (home / ".ssh" / "id").write_text("PRIVATE")
    (home / ".agent-coder" / "backup").write_text("PRIVATE")
    (home / ".netrc").write_text("PRIVATE")
    (neighbour / ".env").write_text("PRIVATE")
    (neighbour / "code.py").write_text("readable")
    (project / ".env").write_text("OWN=1")
    (project / ".env.local").write_text("OWN=2")
    (project / ".env.example").write_text("TEMPLATE")
    monkeypatch.setattr(Path, "home", lambda: home)
    return home, project, neighbour, state


def run(layout, script):
    home, project, _, state = layout
    argv = sandbox.sandbox_argv(project, state, ["/bin/sh", "-c", script])
    # The fixture itself lives in /tmp, which the sandbox replaces.
    at = argv.index("--tmpfs")
    assert argv[at + 1] == "/tmp"
    argv[at : at + 2] = ["--ro-bind", str(home), str(home)]
    done = subprocess.run(
        argv, env=sandbox.agent_env({}), capture_output=True, text=True, timeout=20
    )
    if "namespace" in done.stderr or "uid map" in done.stderr:
        pytest.skip("bwrap namespaces unavailable")
    return done


def test_writes_only_to_project_and_state(layout):
    home, project, neighbour, state = layout
    run(
        layout,
        f"echo x > {project}/new; echo x > {state}/new; echo x > {neighbour}/new;"
        f"echo x > {project}/.git/new; echo x > {project}/.env; echo x > {home}/new",
    )
    assert (project / "new").exists() and (state / "new").exists()
    assert not (neighbour / "new").exists() and not (home / "new").exists()
    assert not (project / ".git" / "new").exists()
    assert (project / ".env").read_text() == "OWN=1"


def test_secrets_hidden_and_neighbour_code_readable(layout):
    home, _, neighbour, _ = layout
    done = run(
        layout,
        f"cat {home}/.ssh/id {home}/.netrc {home}/.agent-coder/backup"
        f" {neighbour}/.env {neighbour}/code.py",
    )
    assert "PRIVATE" not in done.stdout
    assert "readable" in done.stdout


def test_neighbour_env_files_hidden_at_any_depth(layout):
    home, _, neighbour, _ = layout
    nested = neighbour / "backend" / "deep er"
    nested.mkdir(parents=True)
    hidden = (".env", ".env.prod", ".env.example.local", ".envrc")
    visible = (".env.example", ".env.prod.example", "env.py")
    for name in hidden:
        (nested / name).write_text("SECRET\n")
    for name in visible:
        (nested / name).write_text(f"SHOWN {name}\n")
    (home / "outside").write_text("SECRET\n")
    (nested / ".env.link").symlink_to(home / "outside")
    done = run(layout, f"cd '{nested}'; cat .env* env.py")
    assert "SECRET" not in done.stdout
    for name in visible:
        assert f"SHOWN {name}" in done.stdout


def test_own_env_files_hidden_and_examples_readable(layout):
    _, project, _, _ = layout
    done = run(layout, "cat .env .env.local .env.example; rm -f .env; mv .env.local x")
    assert "OWN=" not in done.stdout
    assert "TEMPLATE" in done.stdout
    assert (project / ".env").read_text() == "OWN=1"
    assert (project / ".env.local").read_text() == "OWN=2"


def test_nested_env_files_hidden_at_any_depth(layout):
    home, project, _, _ = layout
    nested = project / "backend" / "deep er"
    nested.mkdir(parents=True)
    hidden = (".env", ".env.prod", ".env.sample", ".env.example.local", ".envrc")
    visible = (".env.example", ".env.prod.example", "env.py")
    for name in hidden:
        (nested / name).write_text("SECRET\n")
    for name in visible:
        (nested / name).write_text(f"SHOWN {name}\n")
    (home / "outside").write_text("SECRET\n")
    (nested / ".env.link").symlink_to(home / "outside")
    done = run(layout, "cd 'backend/deep er'; cat .env* env.py; echo x > .env")
    assert "SECRET" not in done.stdout
    for name in visible:
        assert f"SHOWN {name}" in done.stdout
    assert (nested / ".env").read_text() == "SECRET\n"


def test_unreadable_directory_is_hidden_whole(layout):
    _, project, _, _ = layout
    locked = project / "locked"
    locked.mkdir()
    (locked / ".env").write_text("SECRET")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("permissions are not enforced for this user")
        done = run(layout, "chmod 700 locked; cat locked/.env")
        assert "SECRET" not in done.stdout
    finally:
        locked.chmod(0o700)


def test_sudo_refused(layout):
    done = run(layout, "sudo -n id -u; echo rc=$?")
    assert "rc=0" not in done.stdout
    assert "rc=" in done.stdout
    assert "0" not in done.stdout.splitlines()


def test_bot_process_invisible_and_no_privileges(layout, monkeypatch):
    monkeypatch.setenv("TELEGRAM_TOKEN", "PRIVATE")
    done = run(
        layout,
        "cat /proc/[0-9]*/environ; grep NoNewPrivs /proc/self/status; ls /run",
    )
    assert "PRIVATE" not in done.stdout
    assert "NoNewPrivs:\t1" in done.stdout
    assert "docker.sock" not in done.stdout


def test_refuses_without_bwrap_or_with_wide_workspace(layout, monkeypatch):
    home, project, _, state = layout
    with pytest.raises(ValueError):
        sandbox.sandbox_argv(home, state, ["true"])
    monkeypatch.setattr(sandbox, "BWRAP", home / "missing")
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox.sandbox_argv(project, state, ["true"])
