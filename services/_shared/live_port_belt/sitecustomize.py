"""Refuse a connection to the live daemon's default port. Test infrastructure only.

The test session imports this file, and every Python child finds it on its ``PYTHONPATH`` and runs it at start.
"""
import sys

LIVE_PORT = 7791


class LivePortError(RuntimeError):
    """A test reached for the live daemon's default port."""


def _audit(event: str, args: tuple) -> None:
    # The event comes before the system call, so nothing leaves the process.
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][1] == LIVE_PORT:
        raise LivePortError(f"live_port_belt: refused a connection to {args[1][0]}:{LIVE_PORT}, the live daemon's default "
                            "port; open the test's own server first and give the command its address")


sys.addaudithook(_audit)
