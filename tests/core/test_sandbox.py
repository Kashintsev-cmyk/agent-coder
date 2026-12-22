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


def test_own_env_files_hidden_and_examples_readable(layout):
    _, project, _, _ = layout
    done = run(layout, "cat .env .env.local .env.example; rm -f .env; mv .env.local x")
    assert "OWN=" not in done.stdout
    assert "TEMPLATE" in done.stdout
    assert (project / ".env").read_text() == "OWN=1"
    assert (project / ".env.local").read_text() == "OWN=2"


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
