"""The notice drain's finisher, digest and owed passes ask the feature reader before the writer."""
import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import store_call_diag
import store_host_transfer
from assistant_composite import AssistantComposite
from front_desk_digest import HELD_KIND
from outbound_finisher import OutboundFinisher
from outbound_notices import OutboundNoticeQueue
from store import Store
from test_assistant_dispatch_turn_final import Harness
from test_assistant_prose_mirror import ROOT, _config

PASSES = ("VoiceOperationsStoreMixin.outbound_rows", "FrontDeskDigest.tick", "OwedItems.tick")


class RecordingStore(Store):
    """Records each writer job and feature read by name, with whether a chat lock or an actor context was held."""

    def __init__(self, path):
        super().__init__(path)
        self.jobs, self.locks, self.fail = [], (), False

    def holding(self):
        routing = [entry.lock for entry in self._routing_lifecycle_locks.values()]
        return (any(lock.locked() for lock in (*self.locks, *routing))
                or store_host_transfer.actor_context.get() is not None)

    async def submit(self, fn, **kwargs):
        self.jobs.append(("write", store_call_diag.call_name(fn), self.holding()))
        return await super().submit(fn, **kwargs)

    async def read_feature(self, fn, **kwargs):
        self.jobs.append(("read", store_call_diag.call_name(fn), self.holding()))
        if self.fail:
            raise RuntimeError("fixture reader failure")
        return await super().read_feature(fn, **kwargs)

    def named(self, kind):
        return [name.partition(".locals")[0] for job, name, _ in self.jobs if job == kind and name.startswith(PASSES)]


def run(tmp_path, body):
    async def go():
        store = RecordingStore(str(tmp_path / "drain.db"))
        store.start()
        composite = None
        try:
            seat = await store.open_session(*ROOT.split(":", 1), provider="claude", pane_pid="4242")
            async def dispatch(route): return {"delivery": "landed"}
            composite = AssistantComposite(store, config=replace(_config(seat["session_generation"]),
                                           strict_publication_default=True), dispatch=dispatch)
            await composite.ensure_projection()
            h = Harness(store, composite, seat["session_generation"])
            queue = OutboundNoticeQueue(store, None)
            finisher = OutboundFinisher(SimpleNamespace(store=store, handlers={}), None)
            queue.error_alerts = SimpleNamespace(finisher=finisher, reconcile=finisher.reconcile_pass)
            queue.front_desk_digest = composite.front_desk_digest
            composite.owed.attach(queue)
            store.locks = (store.session_graph_lock, store.front_desk_effect_gate, composite._binding_lock,
                           composite._activity_lock, composite._worker_lock)
            await body(h, queue)
            # No feature read is awaited under a chat lock or an actor context.
            assert [job for job in store.jobs if job[0] == "read" and job[2]] == []
        finally:
            if composite:
                await composite.stop()
            store.stop()
    asyncio.run(go())


async def open_due(h):
    await h.route("a")
    auth = {"token_verified": True, "stream_id": ROOT, "session_generation": h.generation}
    item = (await h.composite.owed.request("open", {"label": "result", "message_id": "a", "due": "+1m"}, auth))["item"]
    def mature(conn):
        conn.execute("UPDATE v2_assistant_owed SET due_at='2000-01-01T00:00:00.000000Z'")
        conn.commit()
    await h.store.submit(mature)
    return item["owed_id"]


async def hold(h, name):
    await h.store.enqueue_outbound_notice(notice_id=name, tell_id=name, kind=HELD_KIND, dedupe_key=name,
                                          recipient_stream_id=ROOT, source_stream_id="fixture:lane", body=name,
                                          metadata={"root_generation": h.generation})


def rows(h, kind):
    return h.store.submit(lambda conn: [dict(r) for r in conn.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind=? ORDER BY notice_id", (kind,))])


def test_quiet_drains_make_no_writer_submits(tmp_path):
    async def body(h, queue):
        await h.route("a")
        await h.composite.owed.request("open", {"label": "later", "message_id": "a", "due": "+1h"},
                                       {"token_verified": True, "stream_id": ROOT, "session_generation": h.generation})
        await hold(h, "fresh-hold")
        h.store.jobs.clear()
        for _ in range(3):
            await queue.drain_once()
        assert h.store.named("write") == []
        assert h.store.named("read") == list(PASSES) * 3
    run(tmp_path, body)


def test_a_delivered_notice_missing_its_marker_is_repaired_on_the_next_drain(tmp_path, monkeypatch):
    async def body(h, queue):
        owed_id = await open_due(h)
        await h.composite.owed.tick()
        [notice] = await rows(h, "owed_due")
        # Outbox completion commits; its marker callback is lost; the binding goes away.
        assert await h.store.claim_outbound_notice(notice["notice_id"], owner="fixture", lease_s=10, force=True)
        assert await h.store.complete_outbound_notice(notice["notice_id"], owner="fixture")
        monkeypatch.setattr(h.composite, "_env_binding", lambda: {})
        [delivered] = await rows(h, "owed_due")
        h.store.jobs.clear()
        await queue.drain_once()
        item = (await h.store.submit(lambda conn: dict(conn.execute(
            "SELECT * FROM v2_assistant_owed WHERE owed_id=?", (owed_id,)).fetchone())))
        assert item["due_notice_at"] == delivered["delivered_at"] and await rows(h, "owed_due") == [delivered]
        assert "OwedItems.tick" in h.store.named("write")
        h.store.jobs.clear()
        await queue.drain_once()
        assert h.store.named("write") == []
    run(tmp_path, body)


def test_a_bucket_due_by_time_alone_runs_the_writer(tmp_path):
    async def body(h, queue):
        await hold(h, "aging-hold")
        digest = h.composite.front_desk_digest
        h.store.jobs.clear()
        await digest.tick(now=time.time())
        assert h.store.named("write") == [] and await rows(h, "lane_digest") == []
        # Only the clock moves past the deadline.
        await digest.tick(now=time.time() + digest.deadline_s() + 1)
        assert h.store.named("write") == ["FrontDeskDigest.tick"]
        assert len(await rows(h, "lane_digest")) == 1
        assert (await rows(h, HELD_KIND))[0]["terminal_reason"] == "folded_into_digest"
    run(tmp_path, body)


def test_a_reader_error_runs_the_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_S", "0")
    async def body(h, queue):
        await open_due(h)
        await hold(h, "due-hold")
        h.store.jobs.clear()
        h.store.fail = True
        await queue.drain_once()
        assert h.store.named("read") == list(PASSES)
        assert h.store.named("write") == ["FrontDeskDigest.tick", "OwedItems.tick"]
        assert len(await rows(h, "lane_digest")) == 1 and len(await rows(h, "owed_due")) == 1
    run(tmp_path, body)
