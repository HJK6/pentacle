from __future__ import annotations


import json
import subprocess

import pytest


_ACTIVE_START = 'Mon Jan 1 12:00:00 2024'


@pytest.mark.asyncio
@pytest.mark.parametrize('tls_start_fails', [False, True])
async def test_paused_listener_rejects_then_reconnects_after_markers(tmp_path, caplog, tls_start_fails):
    import asyncio
    import logging
    from unittest.mock import AsyncMock, Mock
    from websockets.asyncio.client import connect
    from server import Server
    from main import assemble_server
    from notification_answer_fixture import fixture
    async with fixture(tmp_path, host='fixture') as (_, _, comms, _, sessions, store):
        server = assemble_server(store=store, sessions=sessions, comms=comms, local_host='fixture',
                        binds=['127.0.0.1'], port=0, dot_tls_port=0,
                        dot_tls_binds=[], dot_tls_cert='', dot_tls_key='')
        try:
            with caplog.at_level(logging.INFO, logger='chat_streamd_v2.server'):
                port = await server.bind(start_serving=False)
                with pytest.raises(OSError):
                    async with connect(f'ws://127.0.0.1:{port}', open_timeout=.5):
                        pass
                assert not any('conn_diag ' in row.message for row in caplog.records)
                if tls_start_fails:
                    tls = Mock(start_serving=AsyncMock(side_effect=OSError('fixture TLS listen failure')),
                               wait_closed=AsyncMock())
                    server._tls_ws_server = tls
                await server.start_serving()
                async with connect(f'ws://127.0.0.1:{port}') as peer:
                    assert json.loads(await asyncio.wait_for(peer.recv(), 2))['type'] == 'welcome'
                assert any('conn_diag ' in row.message for row in caplog.records)
                if tls_start_fails:
                    tls.close.assert_called_once()
                    assert server._tls_ws_server is None
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_plain_start_failure_is_fatal():
    from unittest.mock import AsyncMock
    from server import Server
    server = Server.__new__(Server)
    server._ws_server = type('Listener', (), {'start_serving': AsyncMock(side_effect=OSError('listen failed'))})()
    server._tls_ws_server = None
    with pytest.raises(OSError, match='listen failed'):
        await server.start_serving()


@pytest.mark.parametrize('probe_fails', [False, True])
def test_real_boot_producer_preserves_existing_port_readers(monkeypatch, capsys, probe_fails):
    import re
    import main as daemon
    def process_start(*args, **kwargs):
        if probe_fails:
            raise subprocess.CalledProcessError(1, args[0])
        return _ACTIVE_START
    monkeypatch.setattr(daemon.subprocess, 'check_output', process_start)
    daemon._emit_boot_marker('127.0.0.1', 1234)
    captured = capsys.readouterr()
    assert captured.out == captured.err
    # These are the existing wire/soak readers, unchanged.
    assert int(captured.out.rsplit(':', 1)[1].strip()) == 1234
    assert re.search(r'chat_streamd_v2 listening on 127\.0\.0\.1:(\d+)', captured.out)[1] == '1234'
