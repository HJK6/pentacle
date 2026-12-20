"""Bound a local tmux child while retaining an inherited transport lock."""

import os
import signal
import subprocess
import sys


def main():
    fds = tuple(int(value) for value in sys.argv[1].split(","))
    timeout = float(sys.argv[2])
    command = sys.argv[3:]
    if min(fds) < 0 or timeout <= 0 or not command:
        return 2
    for fd in fds:
        os.fstat(fd)
    child = subprocess.Popen(command, pass_fds=fds, start_new_session=True)
    try:
        return child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        return 124


if __name__ == "__main__":
    raise SystemExit(main())
