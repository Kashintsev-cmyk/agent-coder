"""Linux Codex supervisor: reap the entire command tree before releasing flock.

Only used for managed App Server processes. The launcher watches its original
parent; its separate subreaper owns the inherited lease even if the launcher
is killed before cleanup completes. Commands do not inherit that descriptor.
"""

import ctypes
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

POLL = 0.05
TERM_GRACE = 0.5


def _direct_children() -> list[int]:
    # The helper is single-threaded. A direct child's PID cannot be reused
    # until we reap it, and there is no concurrent reaper.
    pid = os.getpid()
    try:
        with open(f"/proc/self/task/{pid}/children", encoding="ascii") as stream:
            return [int(value) for value in stream.read().split()]
    except OSError:
        # Some kernels omit CONFIG_CHECKPOINT_RESTORE and the children file.
        # Fall back to the PPID field of /proc/<pid>/stat.
        children = []
        for name in os.listdir("/proc"):
            if not name.isdecimal():
                continue
            with (
                suppress(OSError, ValueError, IndexError),
                open(
                    f"/proc/{name}/stat", encoding="ascii", errors="replace"
                ) as stream,
            ):
                fields = stream.read().rpartition(")")[2].split()
                if int(fields[1]) == pid:
                    children.append(int(name))
        return children


def _signal_children(sig: int) -> None:
    # Never signal by executable name or a guessed process group. Only direct
    # children of this private subreaper are eligible for cleanup.
    with suppress(OSError):
        for pid in _direct_children():
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)


def _closed(fd: int) -> bool:
    try:
        return not os.read(fd, 1)
    except BlockingIOError:
        return False


def _supervise(group: int, control: int, report: int, argv: list[str]) -> None:
    os.setpgid(0, 0)
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError("Cannot supervise Codex descendants")

    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    os.set_blocking(control, False)
    if _closed(control) or stopping:
        return

    proc = subprocess.Popen(argv, process_group=group, close_fds=True)
    # The launcher and supervisor must not keep the app-server pipes open.
    os.closerange(0, 3)
    status = 127
    deadline = None
    try:
        while True:
            # Keep collecting adopted children, including children in new sessions.
            # If any remain after the app-server exits, start cleanup automatically.
            try:
                while True:
                    pid, wait_status = os.waitpid(-1, os.WNOHANG)
                    if not pid:
                        break
                    if pid == proc.pid:
                        status = os.waitstatus_to_exitcode(wait_status)
                        proc.returncode = status
                        stopping = True
            except ChildProcessError:
                break

            if _closed(control):
                stopping = True

            if stopping:
                now = time.monotonic()
                if deadline is None:
                    deadline = now + TERM_GRACE
                # Killing parents causes surviving grandchildren to become ours;
                # repeat until waitpid confirms there are no descendants left.
                _signal_children(signal.SIGTERM if now < deadline else signal.SIGKILL)
            time.sleep(POLL)
    finally:
        # Unexpected supervisor errors must not release the lease while a
        # descendant remains. The normal fast path has nothing left here.
        while True:
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                break
            _signal_children(signal.SIGKILL)
            time.sleep(POLL)

    with suppress(BrokenPipeError):
        os.write(report, str(status).encode())


def main() -> int:
    expected_parent = int(sys.argv[1])
    argv = sys.argv[2:]
    if not argv:
        return 127

    control_read, control_write = os.pipe()
    report_read, report_write = os.pipe()

    def stop(_signum, _frame):
        nonlocal control_write
        fd = control_write
        control_write = -1
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # Parent death closes our control pipe, even on abrupt bot/web termination.
    # Check the expected PID after prctl to cover death before setup.
    if ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
        return 127
    if os.getppid() != expected_parent or control_write < 0:
        return 125

    group = os.getpid()
    guard = os.fork()
    if not guard:
        os.close(report_read)
        if control_write >= 0:
            os.close(control_write)
            control_write = -1
        _supervise(group, control_read, report_write, argv)
        return 0

    os.close(control_read)
    os.close(report_write)
    os.closerange(0, 3)
    result = os.read(report_read, 64)
    os.waitpid(guard, 0)
    if not result:
        return 127
    status = int(result)
    if status < 0:
        if -status != signal.SIGKILL:
            signal.signal(-status, signal.SIG_DFL)
        os.kill(os.getpid(), -status)
    return status


if __name__ == "__main__":
    sys.exit(main())
