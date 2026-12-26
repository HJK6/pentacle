"""Test-session belt for the live daemon's default port. Test infrastructure only.

Loaded as a pytest plugin next to ``tmux_belt``. A server that was never opened, the command line and the
satellite all name the same default port, where a live daemon may listen. Every connection to that port, on any
host, is refused before it starts, in the test process and in every Python child it starts, also one whose
environment is built from scratch.

Residual: a child that is not Python, runs with ``-I`` or ``-E``, has its own ``sitecustomize`` earlier on its
``PYTHONPATH``, or is started by another child with an environment from scratch is not seen.
"""
from __future__ import annotations

import os
import subprocess

from _shared.live_port_belt import sitecustomize  # noqa: F401 - arms this process

_FOLDER = os.path.dirname(os.path.abspath(__file__))
_popen_init = subprocess.Popen.__init__


def _carry(env):
    """This child environment with the belt last on its path."""
    path = env.get("PYTHONPATH")
    if path and _FOLDER in path.split(os.pathsep):
        return env
    return {**env, "PYTHONPATH": f"{path}{os.pathsep}{_FOLDER}" if path else _FOLDER}


def _init(self, *args, env=None, **kwargs):
    _popen_init(self, *args, env=_carry(os.environ if env is None else env), **kwargs)


def pytest_configure(config) -> None:
    subprocess.Popen.__init__ = _init
