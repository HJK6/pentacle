"""Catalog board links posted to a thread through the real CLI and an isolated thread daemon."""
import asyncio
import hashlib
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from main import assemble_blobs
from test_assistant_recovery_command import OLD
from test_send_dashboard_link import BOARDS
from test_thread_post_wire import connected, daemon, grant, mode, snapshot
from test_thread_registry import timeline

PNG = b"\x89PNG\r\n\x1a\nfixture-card"


async def cli(h, seat, token, *command):
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": seat[0], "AGENT_ORCH_STREAM_TOKEN": token,
           "AGENT_ORCH_WS_URL": h.url, "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", *command,
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 30)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode, out, err


async def send(h, seat, token, identity, key, *args, error=None):
    rc, out, err = await cli(h, seat, token, "send-dashboard-link", *args, "--thread", identity, "--request-id", key)
    assert rc == (1 if error else 0), (out, err)
    result = json.loads(out)
    assert result.get("error_code") == error, result
    return result


@pytest.mark.asyncio
async def test_catalog_links_post_to_a_thread_and_read_back(tmp_path):
    async with daemon(tmp_path) as h:
        blobs = assemble_blobs(str(tmp_path / "blobs"), attachment_store=h.store)
        await blobs.start()
        h.server.blobs = blobs
        h.server.handlers.update(blobs.wire_handlers())
        h.server.comms = SimpleNamespace(blob_store=blobs)
        h.server.broadcast = AsyncMock()

        async def boards():
            return BOARDS
        h.server.dashboard_catalog = boards
        await mode(h, "post")
        picture = tmp_path / "card.png"
        picture.write_bytes(PNG)
        before = await h.store.submit(snapshot)

        bare = await send(h, h.source, h.token, h.thread, "bare", "fixture-hosted")
        titled = await send(h, h.source, h.token, h.thread, "titled", "fixture-adapter", "a", "--title", "Item")
        pictured = await send(h, h.source, h.token, h.thread, "pictured", "fixture-adapter", "a", "b",
                              "--title", "View", "--subtitle", "Item", "--image", str(picture))
        retry = await send(h, h.source, h.token, h.thread, "bare", "fixture-hosted")
        assert retry["duplicate"] and retry["event_id"] == bare["event_id"]
        await send(h, h.source, h.token, h.thread, "bare", "fixture-hosted", "--caption", "Changed",
                   error="thread_post_conflict")

        rows = {entry["subject_id"]: entry for entry in await timeline(h, h.thread, full=True)}
        assert rows[bare["publication_key"]]["dashboard_link"] == {"dashboard": "fixture-hosted"}
        assert "attachments" not in rows[bare["publication_key"]]
        assert rows[titled["publication_key"]]["dashboard_link"] == {
            "dashboard": "fixture-adapter", "target": {"path": ["a"]}, "title": "Item"}
        pictured_row = rows[pictured["publication_key"]]
        assert pictured_row["dashboard_link"] == {"dashboard": "fixture-adapter", "target": {"path": ["a", "b"]},
                                                  "title": "View", "subtitle": "Item"}
        attachment, = pictured_row["attachments"]
        assert attachment["key"] == hashlib.sha256(PNG).hexdigest() and attachment["mime"] == "image/png"
        assert await blobs.read_verified(attachment["key"]) == PNG
        stored = await h.store.submit(snapshot)
        assert len(stored["v2_assistant_composite_publications"]) == len(before["v2_assistant_composite_publications"]) + 3

        wire = {"thread_id": h.thread, "key": "raw", "message": "Fixture", "dashboard_link": {"dashboard": "fixture-adapter"}}
        async with connected(h) as request:
            for patch in [{"dashboard_link": {"dashboard": "fixture-missing"}},
                          {"dashboard_link": {"dashboard": "fixture-hidden"}},
                          {"dashboard_link": {"dashboard": "fixture-report"}},
                          {"dashboard_link": {"dashboard": "fixture-household"}},
                          {"dashboard_link": {"dashboard": "fixture-hosted", "target": {"path": ["a"]}}},
                          {"dashboard_link": {"dashboard": "fixture-adapter", "target": {"path": ["a", "b", "c", "d"]}}},
                          {"dashboard_link": {"dashboard": "fixture-adapter", "revision_id": "a" * 64}},
                          {"message": ""},
                          {"attachment_ids": ["fixture-upload-a", "fixture-upload-b"]},
                          {"message": " ", "attachment_ids": ["fixture-upload-a"]}]:
                # Text and the upload count answer before the thread's own upload rules.
                assert (await request(wire | patch))["error_code"] == "dashboard_link_invalid", patch
            assert (await request(wire | {"attachment_ids": []}))["error_code"] == "thread_post_invalid"
        assert await h.store.submit(snapshot) == stored

        desk_row = await h.store.fetch_session(*OLD.split(":"))
        desk = (OLD, desk_row["session_generation"])
        desk_post = await send(h, desk, await grant(h, desk), h.thread, "desk", "fixture-assets")
        assert not desk_post["duplicate"]

        h.server.dashboard_catalog = None
        await send(h, h.source, h.token, h.thread, "uncatalogued", "fixture-adapter", error="dashboard_link_invalid")
