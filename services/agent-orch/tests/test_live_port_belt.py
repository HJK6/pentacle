"""A command that a test starts without an address does not reach the live daemon."""
import os
import socket
import subprocess
import sys

import pytest

# Both the belt and the command's default address get the port of the test's own listener.
COMMAND = """
import sys
import sitecustomize
from agent_orch import config
sitecustomize.LIVE_PORT = int(sys.argv[1])
config.DEFAULT_WS_URL = "ws://127.0.0.1:" + sys.argv[1]
from agent_orch.cli import main
raise SystemExit(main(["list"]))
"""


@pytest.mark.parametrize("scratch", [False, True])
def test_a_command_without_an_address_fails_without_a_connection(tmp_path, monkeypatch, scratch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AGENT_ORCH_WS_URL", raising=False)
    path = os.pathsep.join(entry for entry in sys.path if entry and "live_port_belt" not in entry)
    monkeypatch.setenv("PYTHONPATH", path)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": path} if scratch else None
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0.5)
        result = subprocess.run([sys.executable, "-c", COMMAND, str(listener.getsockname()[1])],
                                env=env, capture_output=True, text=True, timeout=20)
        assert result.returncode != 0 and "live_port_belt: refused a connection" in result.stdout + result.stderr, result
        with pytest.raises(TimeoutError):
            listener.accept()
