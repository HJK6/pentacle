"""No test connects to the port that a live daemon uses by default."""
import asyncio
import inspect
import socket
from urllib.parse import urlsplit

import pytest
import websockets

from _shared.live_port_belt import sitecustomize as belt
from agent_orch.config import DEFAULT_WS_URL
from satellite import DEFAULT_COORDINATOR_WS
from server import Server


@pytest.fixture
def live(monkeypatch):
    """A listener of this test in the place of the live daemon, so a broken belt reaches only this."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0.5)
        monkeypatch.setattr(belt, "LIVE_PORT", listener.getsockname()[1])
        yield listener


async def client(port):
    async with websockets.connect(f"ws://127.0.0.1:{port}", open_timeout=1):
        pass


async def stream(port):
    await asyncio.open_connection("127.0.0.1", port)


async def plain(port):
    socket.create_connection(("127.0.0.1", port), timeout=1)


def test_the_belt_is_loaded_and_covers_every_default_address(pytestconfig):
    assert pytestconfig.pluginmanager.hasplugin("_shared.live_port_belt")
    assert inspect.signature(Server).parameters["port"].default == belt.LIVE_PORT
    assert urlsplit(DEFAULT_WS_URL).port == urlsplit(DEFAULT_COORDINATOR_WS).port == belt.LIVE_PORT


@pytest.mark.parametrize("connect", [client, stream, plain])
def test_a_connection_to_the_live_port_is_refused_before_it_starts(live, connect):
    with pytest.raises(belt.LivePortError, match="open the test's own server first"):
        asyncio.run(connect(live.getsockname()[1]))
    with pytest.raises(TimeoutError):
        live.accept()


def test_another_port_is_reached(live, monkeypatch):
    monkeypatch.setattr(belt, "LIVE_PORT", 0)
    asyncio.run(plain(live.getsockname()[1]))
    live.accept()[0].close()
