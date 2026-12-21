"""Stable subset from codex-cli 0.177.4 generate-json-schema."""

from pathlib import Path

from .transport import CodexError, Message


def policy(cwd: Path) -> Message:
    return {
        "cwd": str(cwd),
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
    }


def sandbox_policy(write: bool, network: bool = False) -> Message:
    if write:
        return {
            "type": "workspaceWrite",
            "networkAccess": network,
            "excludeSlashTmp": True,
            "excludeTmpdirEnvVar": True,
            "writableRoots": [],
        }
    return {"type": "readOnly", "networkAccess": False}


MANAGED_RULES = (
    "agent-coder rules. Run tests only with the agent_coder_check tool: it runs "
    "pytest, ruff or preflight in an isolated sandbox where loopback sockets work "
    "and external network is off; do not run pytest or ruff in your shell. "
    "Create commits only with agent_coder_checkpoint; never run git add or git "
    "commit yourself. Never request sandbox escalation or commands outside the "
    "sandbox. Never push or merge."
)
UNMANAGED_RULES = (
    "agent-coder rules. This workspace has no agent_coder_check or "
    "agent_coder_checkpoint tools. Your sandbox cannot write .git, open sockets "
    "or use the network, and escalation requests are always declined, so never "
    "request them. Make the edits and run only checks that work offline without "
    "sockets. If the task needs socket-based tests or a commit, finish the edits "
    "and tell the user to run /isolate and /autonomy, or /test and /commit. "
    "Never push or merge."
)


RESUMED_MANAGED_RULES = (
    "agent-coder rules. This is a resumed thread. The resume protocol does "
    "not accept dynamic tool declarations. Do not assume agent_coder_check "
    "or agent_coder_checkpoint is available. Never run pytest or ruff in "
    "shell, never request sandbox escalation, never run git add or git commit. "
    "Finish edits and tell the user to run /test and /commit. Never push or merge."
)


def developer_rules(managed: bool, *, dynamic_tools: bool = True) -> str:
    """Return instructions matching tools actually declared for this turn."""
    if not managed:
        return UNMANAGED_RULES
    return MANAGED_RULES if dynamic_tools else RESUMED_MANAGED_RULES


def check_thread(
    result: Message, cwd: Path, write: bool = False, network: bool = False
) -> str:
    sandbox = result.get("sandbox") or {}
    if (
        any(result.get(k) != v for k, v in policy(cwd).items())
        or result.get("modelProvider") != "openai"
        or sandbox.get("type") != sandbox_policy(write, network)["type"]
        or (
            write
            and (
                sandbox != sandbox_policy(True, network)
                or result.get("runtimeWorkspaceRoots", [str(cwd)]) != [str(cwd)]
            )
        )
        or sandbox.get("networkAccess", False) is not (write and network)
    ):
        raise CodexError("Unexpected provider, workspace or permissions")
    return identifier(result, "thread")


def identifier(data: Message, key: str) -> str:
    obj = data.get(key)
    value = obj.get("id") if isinstance(obj, dict) else None
    if not isinstance(value, str) or not value:
        raise CodexError(f"Missing {key} id")
    return value


def refuse(request: Message) -> Message:
    method = request["method"]
    if method in (
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
    ):
        return {"id": request["id"], "result": {"decision": "decline"}}
    if method == "item/permissions/requestApproval":
        return {"id": request["id"], "result": {"permissions": {}}}
    return {
        "id": request["id"],
        "error": {"code": -32601, "message": "Unsupported request"},
    }
