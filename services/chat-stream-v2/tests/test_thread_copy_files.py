"""Real Home routes and notice claims, with a synthetic remote document transport."""
import asyncio
import json

import pytest

import store_attachments
from outbound_notices import OutboundNoticeQueue
from test_assistant_composite_addressing import SEAT_A, SEAT_B
from test_operator_documents import PDF, PDF_SHA, _doc, _row
from test_send_semantics import FakeBlobStore, FakeHosts, FakeTmux, REMOTE
from test_thread_leads import close
from test_thread_home_route import Fenced, cases, classify, journey_of, mark, query, rpc, say, tick, wakes

pytestmark = pytest.mark.usefixtures("virtual_submission_clock", "legacy_home_decisions")


async def document(h, client, monkeypatch):
    monkeypatch.setenv(store_attachments.SETTING, "1")
    credentials = h.server.operator_credential_registry.load().credentials
    desktop, = [key for key, row in credentials.items() if row["client_kind"] == "pentacle"]
    await _row(h.store, upload_id="up-pdf", credential=desktop)
    h.comms.blob_store = FakeBlobStore({PDF_SHA: PDF})
    route, own = await say(h, client, "one", attachments=[_doc()])
    await classify(h, route, own, mark(h.thread))
    notice, = await query(h, "SELECT * FROM v2_outbound_notices WHERE kind='thread_delivery'")
    assert json.loads(notice["metadata"])["attachments"][0]["filename"] == "Fixture plan.pdf"
    tmux, transport = FakeTmux(), Fenced(h.store)
    queue = OutboundNoticeQueue(h.store, transport)
    queue.thread_ledger = h.ledger

    async def stage(target, files):
        assert target == SEAT_B
        return await h.comms.attachment_materializer.materialize(
            files, h.comms.blob_store, host=REMOTE, tmux=tmux, hosts=FakeHosts(tmux))

    transport.stage_attachments = stage
    return queue, tmux, notice["notice_id"]


def test_refused_document_never_reaches_the_host(tmp_path, monkeypatch):
    async def body(h, client):
        queue, tmux, notice = await document(h, client, monkeypatch)
        await close(h, h.lead)
        await queue.deliver_now(notice)
        assert not tmux.staged and not queue.comms.pasted
    journey_of(tmp_path, monkeypatch, body)


def test_copy_shows_the_staged_short_name_to_the_lead(tmp_path, monkeypatch):
    async def body(h, client):
        await document(h, client, monkeypatch)
        view = await rpc(h, "timeline", h.lead, thread=h.thread, full=True)
        sent, = [item for item in view["entries"] if item["subject_id"] == "one"]
        assert sent["attachments"][0]["filename"] == "Fixture_plan.pdf"
        view = await rpc(h, "timeline", thread=h.thread, full=True)
        sent, = [item for item in view["entries"] if item["subject_id"] == "one"]
        assert sent["attachments"][0]["filename"] == "Fixture plan.pdf"
    journey_of(tmp_path, monkeypatch, body)


def test_stalled_copy_does_not_hold_the_notice_loop(tmp_path, monkeypatch):
    async def body(h, client):
        queue, tmux, notice = await document(h, client, monkeypatch)
        entered, release = asyncio.Event(), asyncio.Event()
        stage = queue.comms.stage_attachments

        async def slow(target, files):
            entered.set()
            await release.wait()
            return await stage(target, files)

        queue.comms.stage_attachments = slow
        first = asyncio.create_task(queue.drain_once())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            # A second file to this host waits without spending its claim.
            row, own = await say(h, client, "two", attachments=[_doc()])
            await classify(h, row, own, mark(h.thread, answer="desk", answer_reason="operations"))
            other, = await query(h, "SELECT notice_id FROM v2_home_route_copies WHERE message_id='two'")
            await queue.enqueue(kind="test", tell_id="other", dedupe_key="other",
                                recipient_stream_id=SEAT_A, body="Another notice")
            done, _ = await asyncio.wait({first}, timeout=0.5)
            assert first in done
            await tick(h, 301)
            assert "not_landed" in (await cases(h))["one"]
            assert len(await wakes(h)) == 1
            await queue.drain_once(limit=1)
            assert any("Another notice" in text for _, text in queue.comms.pasted)
            waiting = await status(h, other["notice_id"])
            assert waiting["lease_owner"] is None and waiting["attempts"] == 0
            assert not tmux.staged
        finally:
            release.set()
            await first
            await asyncio.gather(*queue._file_tasks.values())
        assert len(tmux.staged) == 1
        await queue.drain_once()
        await asyncio.gather(*queue._file_tasks.values())
        assert sum("Fixture_plan.pdf" in text for _, text in queue.comms.pasted) == 1
        assert len(tmux.staged) == 2
    journey_of(tmp_path, monkeypatch, body)


async def status(h, notice):
    row, = await query(h, "SELECT * FROM v2_outbound_notices WHERE notice_id=?", notice)
    return row


@pytest.mark.parametrize("outcome", ["retry", "closed", "lost"])
def test_document_uses_its_claim_until_the_text_is_frozen(tmp_path, monkeypatch, outcome):
    async def body(h, client):
        queue, tmux, notice = await document(h, client, monkeypatch)
        stage = queue.comms.stage_attachments

        async def change(target, files):
            paths = await stage(target, files)
            if outcome == "closed":
                await close(h, h.lead)
            if outcome == "lost":
                def replace(conn):
                    with conn:
                        conn.execute("UPDATE v2_outbound_notices SET lease_owner='another' WHERE notice_id=?",
                                     (notice,))
                await h.store.submit(replace)
            return paths

        queue.comms.stage_attachments = change
        await queue.drain_once()
        await asyncio.gather(*queue._file_tasks.values())
        assert not queue.comms.pasted and len(tmux.staged) == 1
        row = await status(h, notice)
        if outcome == "lost":
            assert row["lease_owner"] == "another" and "attachments" in json.loads(row["metadata"])
            return
        assert row["lease_owner"] is None and row["attempts"] == 0
        assert "attachments" not in json.loads(row["metadata"])
        if outcome == "closed":
            await queue.drain_once()
            assert not queue.comms.pasted and (await status(h, notice))["terminal_at"]
            return
        queue.comms.fail = True
        assert not await queue.deliver_now(notice)
        queue.comms.fail = False
        assert await queue.deliver_now(notice)
        assert not await queue.deliver_now(notice)
        assert queue.comms.tried == [row["body"]] * 2
        assert queue.comms.pasted == [(SEAT_B, row["body"])]
        assert len(tmux.staged) == 1 and row["body"].endswith("/Fixture_plan.pdf")
    journey_of(tmp_path, monkeypatch, body)


def test_cancel_during_transfer_returns_the_claim_for_restart(tmp_path, monkeypatch):
    async def body(h, client):
        queue, tmux, notice = await document(h, client, monkeypatch)
        started = asyncio.Event()
        stage = queue.comms.stage_attachments

        async def stall(target, files):
            started.set()
            await asyncio.Event().wait()

        queue.comms.stage_attachments = stall
        monkeypatch.setattr("outbound_notices.NOTICE_FIRST_DELAY_S", 0)
        worker = asyncio.create_task(queue.run_forever())
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert not await queue.deliver_now(notice)
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        assert not queue._file_tasks and not queue.comms.pasted
        assert (await status(h, notice))["lease_owner"] is None
        restarted = OutboundNoticeQueue(h.store, queue.comms)
        restarted.thread_ledger = h.ledger
        restarted.comms.stage_attachments = stage
        await restarted.drain_once()
        await asyncio.gather(*restarted._file_tasks.values())
        await restarted.drain_once()
        assert len(tmux.staged) == len(restarted.comms.pasted) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_saved_discussion_keeps_the_original_document_digest(tmp_path, monkeypatch):
    import hashlib
    import home_discussion
    from test_assistant_composite_addressing import COMPOSITE_CHAT

    async def body(h, client):
        await document(h, client, monkeypatch)
        row, = await query(h, "SELECT actor_stream_id,body,attachments_json FROM v2_assistant_composite_routes "
                              "WHERE stream_id=? AND input_identity='one'", COMPOSITE_CHAT)
        original = [row["actor_stream_id"], row["body"], {"attachments": json.loads(row["attachments_json"])}]
        prior = hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest()
        # A discussion saved before the upgrade can select just the words.
        pin, _, _ = await h.store.submit(lambda c: home_discussion.source(
            c, COMPOSITE_CHAT, "one", {"whole": True, "attachment_ids": []}))
        assert pin["digest"] == prior
    journey_of(tmp_path, monkeypatch, body)
