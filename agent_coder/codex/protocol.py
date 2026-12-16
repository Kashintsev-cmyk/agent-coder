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
