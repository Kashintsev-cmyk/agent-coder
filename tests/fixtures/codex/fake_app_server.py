#!/usr/bin/env python3
"""Subprocess fixture for the read-only protocol."""

import json
import os
import signal
import sys
from pathlib import Path


def send(**msg):
    print(json.dumps(msg), flush=True)


def receive():
    return json.loads(input())


writing = Path.cwd().name in {"allow", "pending"}
assert sys.argv[1:3] == ["app-server", "--stdio"]
if not writing:
    assert len(sys.argv) == 3
assert (
    not {"OPENAI_API_KEY", "CODEX_API_KEY", "TELEGRAM_TOKEN", "ROUTERAI_API_KEY"}
    & os.environ.keys()
)
mode = Path.cwd().name
thread = "second" if mode == "wait2" else "t"
turn = "u2" if mode == "wait2" else "u"
if mode == "hang":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "child" and os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for fd in (0, 1, 2):
        os.close(fd)
    Path("child.pid").write_text(str(os.getpid()))
    signal.pause()
    os._exit(1)
sys.stderr.write("noise" * 50000)
sys.stderr.flush()
init = receive()
assert init["method"] == "initialize"
if mode == "bad":
    print("{", flush=True)
    sys.exit()
if mode == "rpc":
    send(id=init["id"], error={"code": -32602, "message": "sensitive"})
    sys.exit()
send(id=init["id"], result={"userAgent": "fake"})
assert receive()["method"] == "initialized"
account = receive()
assert account["method"] == "account/read" and not account["params"]["refreshToken"]
send(
    id=account["id"],
    result={"account": {"type": "apiKey" if mode == "key" else "chatgpt"}},
)
for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg["method"], msg["params"]
    if method in ("thread/start", "thread/resume"):
        assert params["sandbox"] == ("workspace-write" if writing else "read-only")
        assert params["approvalPolicy"] == "on-request"
        assert params["approvalsReviewer"] == "user"
        if mode == "resume":
            assert method == "thread/resume" and params["threadId"] == "t"
        send(
            id=msg["id"],
            result={
                **params,
                "thread": {"id": thread},
                "modelProvider": "openai",
                "sandbox": {
                    "type": "workspaceWrite",
                    "excludeSlashTmp": True,
                    "excludeTmpdirEnvVar": True,
                    "writableRoots": [],
                    "networkAccess": False,
                }
                if writing
                else {"type": "workspaceWrite" if mode == "unsafe" else "readOnly"},
            },
        )
        continue
    elif method == "turn/start":
        assert mode != "unsafe"
        if writing:
            assert params["sandboxPolicy"]["excludeSlashTmp"]
            send(id=msg["id"], result={"turn": {"id": turn, "status": "inProgress"}})
            send(
                id="native",
                method="item/commandExecution/requestApproval",
                params={
                    "threadId": thread,
                    "turnId": turn,
                    "itemId": "x",
                    "cwd": str(Path.cwd()),
                    "command": "/bin/pwd",
                },
            )
            reply = receive()
            assert reply == {
                "id": "native",
                "result": {"decision": "accept" if mode == "allow" else "decline"},
            }
            if mode == "pending":
                continue
            send(
                method="turn/completed",
                params={
                    "threadId": thread,
                    "turn": {"id": turn, "status": "completed"},
                },
            )
            continue
        assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
        assert params["input"] == [{"type": "text", "text": "hello"}]
        send(id=msg["id"], result={"turn": {"id": turn, "status": "inProgress"}})
        if mode == "eof":
            sys.exit()
        for kind in ("commandExecution", "fileChange", "permissions"):
            send(id="a", method=f"item/{kind}/requestApproval", params={})
            assert receive() == {
                "id": "a",
                "result": {"permissions": {}}
                if kind == "permissions"
                else {"decision": "decline"},
            }
        send(
            method="item/agentMessage/delta",
            params={"threadId": thread, "turnId": turn, "itemId": "i", "delta": "hi"},
        )
        if mode in ("wait", "wait2"):
            continue
        status = "failed" if mode == "failed" else "completed"
    else:
        assert method == "turn/interrupt" and params == {
            "threadId": thread,
            "turnId": turn,
        }
        send(id=msg["id"], result={})
        status = "interrupted"
    send(
        method="turn/completed",
        params={"threadId": thread, "turn": {"id": turn, "status": status}},
    )

if mode == "hang":
    signal.pause()
