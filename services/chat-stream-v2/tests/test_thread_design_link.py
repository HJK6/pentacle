"""A published Design preview through the real CLI and an isolated thread daemon."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from main import assemble_blobs
from test_assistant_recovery_command import CHAT, OLD
import test_thread_lead_moves as moves
from test_thread_post_wire import connected, daemon, grant, mode, snapshot
from test_thread_registry import command, timeline

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def design_library(tmp_path):
    # Recorded with the repository's Design revision fixture and real preparer.
    # The daemon-only gate needs to verify and publish the recorded bytes, so it
    # does not need to bundle or prepare the already-recorded screen again.
    fixture = json.loads((Path(__file__).parent / "fixtures/thread_design_revision.json").read_text())
    revision = tmp_path / "revision"
    library = tmp_path / "library"
    for name, contents in fixture["files"].items():
        dest = revision / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(contents, validate=True))
    subprocess.run(["node", "-e", '''
      const library = require('./lib/design_library.cjs');
      library.verifyRevision(process.argv[1], process.argv[3]);
      library.publishRevision({ dir: process.argv[1], library: process.argv[2] });
    ''', str(revision), str(library), fixture["revision_id"]], cwd=ROOT, check=True, timeout=30)
    return library


async def cli(h, library, seat, token, *command):
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": seat[0], "AGENT_ORCH_STREAM_TOKEN": token,
           "AGENT_ORCH_WS_URL": h.url, "AGENT_ORCH_HOST_ID": "node-a",
           "PENTACLE_DESIGN_LIBRARY_ROOT": str(library)}
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", *command,
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 30)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode, out, err


async def send(h, library, seat, token, identity, key, *, design="orders", error=None, caption="Review the phone screen"):
    rc, out, err = await cli(h, library, seat, token, "send-design-link", "example", design, "phone",
                             "--thread", identity, "--caption", caption, "--request-id", key)
    if error == "unpublished":
        assert rc == 2 and b"Design board was not found" in err, (out, err)
        return
    assert rc == (1 if error else 0), (out, err)
    result = json.loads(out)
    assert result.get("error_code") == error, result
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_design_post_exact_thread_cli_and_reconnect(tmp_path, design_library, registered):
    async with daemon(tmp_path) as h:
        blobs = assemble_blobs(str(tmp_path / "blobs"), attachment_store=h.store)
        await blobs.start()
        h.server.blobs = blobs
        h.server.handlers.update(blobs.wire_handlers())
        h.server.comms = SimpleNamespace(blob_store=blobs)
        h.server.broadcast = AsyncMock()
        await mode(h, "post")
        if registered:
            from thread_chat import register_existing
            def register(conn):
                with conn:
                    register_existing(conn, {"thread_id": h.thread, "stream_id": CHAT},
                                      {"stream_id": h.source[0], "generation": h.source[1]})
            await h.store.submit(register)
        before = await h.store.submit(snapshot)
        first = await send(h, design_library, h.source, h.token, h.thread, "first")
        assert not first["duplicate"]
        second = await send(h, design_library, h.source, h.token, h.thread, "first")
        assert second["duplicate"] and second["event_id"] == first["event_id"]
        await send(h, design_library, h.source, h.token, h.thread, "first", caption="Changed caption",
                   error="thread_post_conflict")
        rows = await timeline(h, h.thread, full=True)
        row, = [entry for entry in rows if entry["subject_id"] == first["publication_key"]]
        # A standalone post has no reply identity. Every present timeline field
        # is typed; a null optional value must not invalidate the entire page.
        assert "request_id" not in row
        assert all(value is not None for entry in rows for value in entry.values())
        compact = await timeline(h, h.thread)
        assert all(value is not None for entry in compact for value in entry.values())
        assert "request_id" not in next(entry for entry in compact if entry["subject_id"] == first["publication_key"])
        link = row["dashboard_link"]
        assert link["target"] == {"project_id": "example", "design_id": "orders", "view_id": "phone"}
        attachment, = row["attachments"]
        assert attachment["mime"] == "image/png"
        png = await blobs.read_verified(attachment["key"])
        assert png.startswith(b"\x89PNG\r\n\x1a\n") and png.endswith(b"phone")
        assert attachment["key"] == hashlib.sha256(png).hexdigest() and attachment["bytes"] == len(png)
        assert not any(entry.get("dashboard_link") for entry in await timeline(h, h.thread))
        rc, out, err = await cli(h, design_library, h.source, h.token, "thread-ledger", "timeline",
                                 "--thread", h.thread, "--full", "--json")
        assert rc == 0, (out, err)
        assert [entry["dashboard_link"] for entry in json.loads(out)["entries"] if entry.get("dashboard_link")] == [link]
        stored = await h.store.submit(snapshot)
        assert len(stored["v2_assistant_composite_publications"]) == len(before["v2_assistant_composite_publications"]) + 1
        assert len(stored["session_event_tail"]) == len(before["session_event_tail"]) + 1
        upload_id = await h.store.submit(lambda conn: conn.execute(
            "SELECT upload_id FROM v2_attachment_refs WHERE owner_id=?", (first["publication_key"],)).fetchone()[0])
        wire = {"thread_id": h.thread, "key": "raw", "message": "Fixture", "dashboard_link": link,
                "attachment_ids": [upload_id]}
        async with connected(h) as request:
            for patch, error in [({"attachment_ids": []}, "thread_post_invalid"),
                                 ({"attachment_ids": ["missing-upload"]}, "assistant_publish_attachment_unverified"),
                                 ({"dashboard_link": {**link, "target": {**link["target"], "view_id": "bad/path"}}}, "dashboard_link_invalid"),
                                 ({"status": True}, "thread_post_invalid")]:
                assert (await request(wire | patch))["error_code"] == error
        assert await h.store.submit(snapshot) == stored
        if registered:
            native = await h.store.fetch_session_event_tail(h.source[0], limit=20)
            event, = [event for event in native if event.get("message_id") == "publication:" + first["publication_key"]]
            assert event["raw"]["dashboard_link"] == link
            assert event["attachments"][0]["key"] == attachment["key"]
            live = [call.args[0]["event"] for call in h.server.broadcast.await_args_list
                    if call.args[0].get("type") == "chat.event"]
            assert len(live) == 1 and live[0]["daemon_seq"] == first["event_id"] and live[0]["raw"]["dashboard_link"] == link
            assert await h.server._scoped_blob_readable("fixture-credential", attachment["key"], h.source[0])
        else:
            assert not await h.store.fetch_session_event_tail(CHAT, limit=20)
            assert not await h.server._scoped_blob_readable("fixture-credential", attachment["key"], h.source[0])
        assert not await h.server._scoped_blob_readable("fixture-credential", attachment["key"], OLD)
        other = (await command(h, "open", title="Other"))["thread_id"]
        assert not [entry for entry in await timeline(h, other, full=True) if entry.get("dashboard_link")]
        await send(h, design_library, h.source, h.token, other, "wrong", error="thread_lead_unverified")
        await send(h, design_library, h.source, h.token, h.thread, "missing", design="unknown", error="unpublished")
        desk_row = await h.store.fetch_session(*OLD.split(":"))
        desk = (OLD, desk_row["session_generation"])
        desk_token = await grant(h, desk)
        desk_post = await send(h, design_library, desk, desk_token, h.thread, "desk", caption="")
        assert not desk_post["duplicate"]
        desk_upload = await h.store.submit(lambda conn: conn.execute(
            "SELECT upload_id FROM v2_attachment_refs WHERE owner_id=?", (desk_post["publication_key"],)).fetchone()[0])
        async with connected(h) as request:
            assert (await request(wire | {"attachment_ids": [desk_upload]}))["error_code"] == "assistant_publish_attachment_unverified"
        replacement = await moves.seat(h, "replacement")
        await command(h, "lead.set", h.thread, stream=replacement[0])
        desk_retry = await send(h, design_library, desk, desk_token, h.thread, "desk", caption="")
        assert desk_retry["duplicate"] and desk_retry["event_id"] == desk_post["event_id"]
        await send(h, design_library, h.source, h.token, h.thread, "revoked", error="thread_lead_unverified")
        await send(h, design_library, h.source, h.token, h.thread, "first", error="thread_lead_unverified")
        rc, out, err = await cli(h, design_library, h.source, h.token, "thread-ledger", "timeline",
                                 "--thread", h.thread, "--full", "--json")
        assert rc == 1 and json.loads(out)["error_code"] == "thread_ledger_unauthorized", (out, err)
        await command(h, "finish", h.thread)
        await send(h, design_library, desk, desk_token, h.thread, "closed", error="thread_not_open")
        closed = await timeline(h, h.thread, full=True)
        assert [entry["dashboard_link"] for entry in closed if entry.get("dashboard_link")] == [link, link]
        assert len((await h.store.submit(snapshot))["v2_assistant_composite_publications"]) == len(stored["v2_assistant_composite_publications"]) + 1
