"""Linux-only disposable subtree owner, separate from every other worker.

PR_SET_CHILD_SUBREAPER adopts orphaned/double-forked/setsid MCP children.
Only the owner's *direct children* are signalled, through pidfds opened while
parentage and /proc starttime are checked. Detached groups cannot escape by
leaving the host's process group. This is lifecycle ownership, not a sandbox.
The control pipe's EOF also handles death of the test runner, not just exceptions.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time


def identity(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return int(fields[1]), int(fields[19])  # ppid, starttime (fields 4,22)
    except (FileNotFoundError, ProcessLookupError):
        return None


def direct_children():
    return [int(pid) for pid in Path(f'/proc/self/task/{os.getpid()}/children').read_text().split()]


def signal_owned(sig):
    for pid in direct_children():
        before = identity(pid)
        if before is None or before[0] != os.getpid():
            continue
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            if identity(pid) == before:
                with contextlib.suppress(ProcessLookupError):
                    signal.pidfd_send_signal(fd, sig)
        finally:
            os.close(fd)


def main():
    ready, control = int(sys.argv[1]), int(sys.argv[2])
    command = sys.argv[3:]
    stopping = False

    def stop(*args):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'PR_SET_CHILD_SUBREAPER failed')
    # Fail before launching anything if the kernel lacks pidfd signalling.
    fd = os.pidfd_open(os.getpid())
    signal.pidfd_send_signal(fd, 0)
    os.close(fd)
    with os.fdopen(ready, 'wb', buffering=0) as report:
        def emit(record):
            # The runner may have died. Losing diagnostics must not interrupt
            # ownership cleanup when the control pipe simultaneously reaches EOF.
            with contextlib.suppress(BrokenPipeError):
                report.write((json.dumps(record) + '\n').encode())

        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, close_fds=True)
        emit({'pid': child.pid})

        def reap():
            while True:
                try:
                    pid, status = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    return
                if not pid:
                    return
                if pid == child.pid:
                    child.returncode = os.waitstatus_to_exitcode(status)
                    emit({'returncode': child.returncode})

        while not stopping:
            reap()
            if select.select([control], [], [], .02)[0] and not os.read(control, 1):
                stopping = True
        # Killing only direct owned children is sufficient: when an ancestor
        # exits, every orphan is adopted here and becomes eligible next round.
        start = time.monotonic()
        while time.monotonic() - start < 4:
            reap()
            if not direct_children():
                emit({'clean': True})
                return 0
            signal_owned(signal.SIGTERM if time.monotonic() - start < .4 else signal.SIGKILL)
            time.sleep(.02)
        reap()
        remaining = direct_children()
        emit({'clean': not remaining, 'remaining_owned': remaining})
        return 1 if remaining else 0


if __name__ == '__main__':
    raise SystemExit(main())
