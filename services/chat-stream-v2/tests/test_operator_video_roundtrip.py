"""A synthetic direct chat from a real MP4 through the private receiver."""
import asyncio
from dataclasses import replace
import json
import os
import sys

from websockets.asyncio.server import serve
from test_thread_post_wire import grant
from pathlib import Path
import shutil

import pytest

from chat_video_fixture import SETTINGS, call, make_film, store_film
from main import assemble_blobs, assemble_chat_videos
from test_operator_video_access import reader, denied
from test_operator_videos import MOBILE, SEAT_B, configure, _run


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs media tools")
def test_direct_mp4_recipient_open(tmp_path, virtual_submission_clock):

    async def fetch(h, locator):
        token = await grant(h, (SEAT_B, h.gen[SEAT_B]))
        async with serve(h.server._handle_client, "127.0.0.1", 0) as gateway:
            port = gateway.sockets[0].getsockname()[1]
            services = Path(__file__).resolve().parents[2]
            env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), AGENT_ORCH_STREAM_ID=SEAT_B,
                       PYTHONPATH=os.pathsep.join(map(str, (services, services / "agent-orch"))),
                       AGENT_ORCH_STREAM_TOKEN=token, AGENT_ORCH_WS_URL=f"ws://127.0.0.1:{port}",
                       AGENT_ORCH_HOST_ID=SEAT_B.split(":")[0])
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "agent_orch.cli", "fetch-attachments", locator, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), 45)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            assert proc.returncode == 0, (out, err)
            result, = json.loads(out)["files"]
            assert "receipt" not in result
            return result

    source = make_film(tmp_path / "clip.mp4", seconds=0.3)
    async def journey(h):
        blobs = assemble_blobs(str(tmp_path / "blobs"), attachment_store=h.store)
        await blobs.start()
        videos = assemble_chat_videos(h.server, blobs, tmp_path / "videos", settings=SETTINGS)
        configure(videos)
        await videos.start()
        try:
            settings = videos.settings
            videos.settings = replace(settings, receivers=frozenset())
            assert not (await call(videos, "limits", auth=MOBILE))["upload"]
            videos.settings = settings
            video = await store_film(videos, source.read_bytes(), auth=MOBILE)
            msg = dict(stream_id=SEAT_B, text="clip", attachments=[video],
                       expected_session_generation=h.gen[SEAT_B], request_id="clip-request",
                       optimistic_id="clip-logical", _auth_context=dict(MOBILE, video_socket="connection"))
            assert (await h.server._on_send(msg))["submission_confirmed"]
            assert (await h.server._on_send(msg))["coalesced"]
            assert h.inputs_at(SEAT_B) == 1
            wire = h.tmux.inputs[-1][1]
            locator = wire.split("agent-orch fetch-attachments ")[1].split(".")[0]
            async with reader(h, videos) as pull:
                async def ask(action, **args):
                    return await pull(SEAT_B, action, **args)
                probes = []
                async def release(host):
                    probes.append(host)
                    return "a" * 40 if len(probes) == 1 else None
                original = videos.operator.release
                videos.operator.release = release
                result = await fetch(h, locator)
                assert probes == [SEAT_B.partition(":")[0]]
                await denied(ask("open", locator=locator))
                assert len(probes) == 2
                videos.operator.release = original
                row = await videos.row(video["upload_id"])
                prepared = tmp_path / "videos" / row["place_key"]
                opened = Path(result["path"])
                assert opened.read_bytes() == prepared.read_bytes()
                assert opened.stat().st_mode & 0o777 == 0o600
                assert result["key"] == video["key"] and result["duration_ms"] > 0
                pending, = (await ask("open", locator=locator))["files"]
                def reassign(conn):
                    with conn:
                        conn.execute("UPDATE v2_session_generations SET generation='replacement' "
                                     "WHERE host=? AND session_name=?", SEAT_B.split(":", 1))
                await h.store.submit(reassign)
                await denied(ask("read", receipt=pending["receipt"], offset=0, length=1))
                await denied(ask("complete", receipt=pending["receipt"]))
                await denied(ask("open", locator=locator))
                h.gen[SEAT_B] = "replacement"
                await denied(ask("open", locator=locator))
        finally:
            await videos.stop()
    _run(tmp_path, journey)
