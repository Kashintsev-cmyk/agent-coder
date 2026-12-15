"""Linux subprocess entry point. Invoked with -I -S and one inherited flock.

The group leader mirrors the command's status, even if it leaves children.
A subreaper in a different group owns the inherited lock until the last
descendant exits, including after SIGKILL of the caller or command group.
"""

import ctypes
import os
import signal
import subprocess
import sys
from contextlib import suppress


def supervise(group: int, report: int) -> None:
    os.setpgid(0, 0)
    # PR_SET_CHILD_SUBREAPER: adopt orphaned grandchildren in this helper only.
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError("Cannot supervise workspace children")
    # close_fds keeps the lock and status pipe out of untrusted commands.
    proc = subprocess.Popen(sys.argv[1:], process_group=group, close_fds=True)
    os.closerange(0, 3)
    status = proc.wait()
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        # No descendants. Let the leader reap us before reporting completion.
        with suppress(BrokenPipeError):
            os.write(report, f"{status} done".encode())
        return
    with suppress(BrokenPipeError):
        os.write(report, f"{status} pending".encode())
    os.close(report)
    try:
        while True:
            os.wait()
    except ChildProcessError:
        return


def main() -> int:
    group = os.getpid()
    read, write = os.pipe()
    guard = os.fork()
    if not guard:
        os.close(read)
        supervise(group, write)
        return 0
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.close(write)
    os.closerange(0, 3)
    result = os.read(read, 64).split()
    if not result or result[1] == b"done":
        os.waitpid(guard, 0)
    if not result:
        return 127
    status = int(result[0])
    if status < 0:
        if -status != signal.SIGKILL:
            signal.signal(-status, signal.SIG_DFL)
        os.kill(os.getpid(), -status)
    return status


if __name__ == "__main__":
    sys.exit(main())
