"""Bound a local tmux child while retaining an inherited transport lock."""

import os
import signal
import subprocess
import sys


def main():
    fd = int(sys.argv[1])
    timeout = float(sys.argv[2])
    command = sys.argv[3:]
    if fd < 0 or timeout <= 0 or not command:
        return 2
    os.fstat(fd)
    child = subprocess.Popen(command, pass_fds=(fd,), start_new_session=True)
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
