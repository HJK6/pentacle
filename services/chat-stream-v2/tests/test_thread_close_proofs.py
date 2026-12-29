"""Operator sources stay enforceable through late proof, retention and Home routing."""

from datetime import datetime, timedelta, timezone
import json

import pytest

import thread_review
import thread_tags as tags
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_shared_answering import file_store, late_rows, plus_chat, settle_lost
from test_thread_direct import prepare
from test_thread_home_route import classify, desk_answer, hand_over, journey_of, mark, new_lead, reply, say
from test_thread_lead_moves import auth
from test_thread_overlap import restart
from test_thread_points import index, lookup, numbers, spec
from test_thread_record import enable, opened
from test_thread_registry import OPERATOR, command
from test_thread_review import now_at, reviewed, rolling_on, switch
from test_thread_status import update
from test_thread_status_enforcement import notice_rows, provider_event
import thread_status_reminders as reminders
from thread_filing import ThreadLedgerFiling
from thread_items import items
from thread_status import SOURCE_FIELDS

pytestmark = pytest.mark.usefixtures("virtual_submission_clock", "legacy_home_decisions")


async def enforce(h):
    await index(h)
    await switch(h, tags.STATUS_ENFORCEMENT, "on")
    await switch(h, tags.CLOSE_CHECK, "on")


def subject(kind, stream, key):
    return dict(subject_kind=kind, subject_stream=stream, subject_id=key)


async def pending(h, identity=None):
    seen = await command(h, "status", identity or h.thread, caller=h.desk)
    return [{field: row["source"][field] for field in SOURCE_FIELDS} for row in seen["pending"]]


async def finish(h, key):
    revision = (await command(h, "show", h.thread))["revision"]
    return await command(h, "finish", h.thread, request_id=key, expected_revision=revision,
                         reason="Ready", evidence="Filed")


async def save(h, source):
    saved = await update(h, "decision", [
        {"kind": "objective", "source": source, "text": "Choose a color"},
        {"kind": "decision", "source": source, "choice": "Blue"}])
    point, = numbers(saved)
    return point


async def file_and_place(h, point):
    await update(h, "file", [{"kind": "filing", "point": point, "home": spec()}])
    assert (await reviewed(h, h.desk, now_at()))["placed"]


async def settle_point(h, source):
    assert source in await pending(h)
    point = await save(h, source)
    assert source not in await pending(h)
    assert [item["point"] for item in await lookup(h, source=source)] == [point]
    await file_and_place(h, point)
    assert (await finish(h, "done"))["state"] == "finished"
    assert "file" not in await items(h)


@pytest.mark.parametrize("rolling", [False, True])
def test_late_native_proof_counts_and_can_be_cited(tmp_path, monkeypatch, rolling):
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            h.thread, h.desk, h.source = c.tid, c.desk, (c.sid, c.chat["generation"])
            await enforce(h)
            if rolling:
                await rolling_on(h, h.desk, tmp_path)
            await settle_lost(c)
            assert not await pending(h)
            await c.ingest("Question lost", "late-user")
            assert await late_rows(c) == ["late_proof:native_user_proof"]
            await c.filing.tick()
            await c.final()
            await c.filing.tick()
            assert not await c.blocked()
            source = subject("direct_message", c.sid, "lost")
            assert await pending(h) == [source]
            await settle_point(h, source)

    _run(tmp_path, journey, front_desk=True)


async def trim(h, key, *, legacy=False):
    def write(conn):
        with conn:
            assert conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (key,)).rowcount == 1
            if legacy:
                # Restore the pre-upgrade evidence boundary. Keep the original filed pointer,
                # any status facts, coverage and placement, but no new retention witness.
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_thread_tell_proofs'").fetchone():
                    conn.execute("DELETE FROM v2_thread_tell_proofs")

    await h.store.submit(write)
    if legacy:
        await restart(h, h.ledger)
    for _ in range(2):
        await h.ledger.request("rebuild", {}, OPERATOR)


@pytest.mark.parametrize("case", [
    "pending", "saved", "legacy-saved", "legacy-classified", "legacy-placed", "legacy-before", "legacy-unknown",
    "rolling-saved", "rolling-legacy-unknown", "legacy-marked",
])
def test_filed_tell_outlives_its_delivery(tmp_path, monkeypatch, case):
    file_store(tmp_path, monkeypatch)
    rolling = case.startswith("rolling-")
    case = case.removeprefix("rolling-")

    async def journey(h):
        if case == "legacy-before":
            await h.store.put(tags.STATUS_ENFORCEMENT, "off")
        _, filing = await prepare(h)
        await enable(h)
        h.thread = await opened(h)
        h.source = (SEAT_B, h.gen[SEAT_B])
        h.desk = auth((SEAT_A, h.gen[SEAT_A]))
        await command(h, "lead.set", h.thread, stream=SEAT_B)
        if case != "legacy-before":
            await enforce(h)
        sent = await h.server._on_tell({
            "to_stream_id": SEAT_B, "text": "Choose a color", "tell_id": "color", "_auth_context": OPERATOR})
        assert sent["submission_confirmed"]
        await filing.tick()
        source = subject("direct_message", SEAT_B, "tell:color")
        await h.ledger.request("tag.add", {"subject": "direct_message:tell:color", "stream": SEAT_B,
                                           "tag": "thread:" + h.thread}, OPERATOR)
        if case == "legacy-before":
            # An old thread must still finish when counting starts with no close override.
            await index(h)
            await switch(h, tags.STATUS_ENFORCEMENT, "on")
            assert await h.store.get(tags.CLOSE_CHECK) is None
            assert not await pending(h)
        else:
            assert await pending(h) == [source]
        if case in {"legacy-classified", "legacy-marked"}:
            label = "query" if case == "legacy-classified" else "decision"
            await update(h, "mark", [{"kind": "mark", "classification": label, "source": source}])
        if case in {"saved", "legacy-saved", "legacy-placed"}:
            point = await save(h, source)
            if case == "legacy-placed":
                await file_and_place(h, point)
        await trim(h, "color", legacy=case.startswith("legacy-"))
        if rolling:
            await rolling_on(h, h.desk, tmp_path)
        if case == "legacy-unknown":
            # The old pointer has a rowid and a delivery time but no reservation time.
            due = await command(h, "due", caller=h.desk)
            assert h.thread in {item["thread_id"] for item in due["unknown"]}
            with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
                await command(h, "finish", h.thread, caller=h.desk)
            assert (await finish(h, "ambiguous"))["state"] == "finished"
            assert "closing evidence" in (await items(h))["review"]["label"]
            return
        if case in {"pending", "legacy-marked"}:
            assert await pending(h) == [source]
            if case == "legacy-marked":
                item, = (await command(h, "status", h.thread, caller=h.desk))["pending"]
                assert item["missing_action"] == "save_decision"
            await settle_point(h, source)
            return
        assert not await pending(h)
        if case in {"saved", "legacy-saved", "legacy-placed"}:
            assert [item["point"] for item in await lookup(h, source=source)] == [point]
            if case != "legacy-placed":
                await file_and_place(h, point)
        assert (await finish(h, "done"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


async def baseline(h, other):
    """Save a status fact in each thread before claiming the first omission."""
    peer = await new_lead(h, other)
    for identity, caller in ((h.thread, h.lead), (other, peer)):
        post = await command(h, "post", identity, caller=caller, key="baseline", message="Choose a color")
        stream = await h.store.submit(lambda c: c.execute(
            "SELECT stream_id FROM v2_assistant_composite_publications WHERE publication_key=?",
            (post["publication_key"],)).fetchone()[0])
        source = subject("publication", stream, post["publication_key"])
        await command(h, "update", identity, caller=caller, key="objective",
                      changes=[{"kind": "objective", "text": "Choose a color", "source": source}])
    return peer


async def handover_freshness(h, client, filing, other, source):
    """A new delegation invalidates the previous reminder only for its owner."""
    async def counts():
        async def count(identity):
            result = await command(h, "status", identity, caller=h.desk)
            return result["freshness"]["operator_messages_since_save"]
        return await count(h.thread), await count(other)

    async def final(caller, key):
        stream = caller["stream_id"]
        provider = "claude" if stream == SEAT_B else "codex"
        await provider_event(h, "USER", key + "-input", provider=provider, stream=stream)
        return await provider_event(h, "ASSIST_TEXT", key, provider=provider, stream=stream)

    async def current(identity, caller, event):
        return await h.store.submit(lambda conn: reminders._native_final_current(
            conn, identity, caller["stream_id"], caller["session_generation"], tags.bound_event(conn, event)))

    peer = await baseline(h, other)
    before = await final(h.lead, "previous")
    unrelated = await final(peer, "other")
    await reply(h, "final")
    await filing.tick()
    assert await pending(h) == [source]
    notice, = await notice_rows(h)

    async def sendable():
        return await h.store.submit(lambda conn: reminders.notice_current(conn, h.ledger, notice, *h.source))

    assert await counts() == (0, 0)
    assert await sendable()
    assert await current(h.thread, h.lead, before)
    assert await current(other, peer, unrelated)
    await hand_over(h, client, "next")
    await filing.tick()
    assert await counts() == (1, 0)
    assert not await sendable()
    assert not await current(h.thread, h.lead, before)
    assert await current(other, peer, unrelated)
    assert await current(h.thread, h.lead, await final(h.lead, "fresh"))
    await reply(h, "final", "next")
    await update(h, "next", [{"kind": "mark", "classification": "query",
                              "source": subject("operator_message", COMPOSITE_CHAT, "next")}])


@pytest.mark.parametrize("case", ["answered", "rolling-answered", "returned", "copy", "quiet"])
def test_home_delivery_is_scoped_to_the_delegated_thread(tmp_path, monkeypatch, case):
    async def body(h, client):
        h.source = (SEAT_B, h.gen[SEAT_B])
        await enforce(h)
        if case == "rolling-answered":
            await rolling_on(h, h.desk, tmp_path)
        other = await opened(h, "Another subject")
        filing = ThreadLedgerFiling(h.ledger)
        if case == "copy":
            row, own = await say(h, client, "one")
            await classify(h, row, own, mark(h.thread, answer="desk", answer_reason="operations"))
            await desk_answer(h, row)
            await filing.tick()
            assert not await pending(h)
            return
        row = await hand_over(h, client)
        await filing.tick()
        assert not await pending(h, other)
        source = subject("operator_message", COMPOSITE_CHAT, "one")
        if case == "returned":
            held = await pending(h)
            await reply(h, "returned")
            await classify(h, row, json.loads(row["route_json"])["home_thread_id"], {}, request="returned")
            await desk_answer(h, row)
            await filing.tick()
            assert not await pending(h)
            assert (await finish(h, "returned"))["state"] == "finished"
            assert held == [source]
            return
        if case in {"answered", "rolling-answered"}:
            assert await pending(h) == [source]
            await handover_freshness(h, client, filing, other, source)
            await settle_point(h, source)
            return
        await reply(h, "final")
        await filing.tick()

        # One handover, then a later message elsewhere. Only legacy due uses a quiet clock.
        elsewhere, own = await say(h, client, "two")
        await classify(h, elsewhere, own, mark(other, answer="desk", answer_reason="operations"))
        await desk_answer(h, elsewhere)
        await filing.tick()

        def read(conn):
            stamp, = conn.execute("""SELECT happened_at FROM v2_thread_entries
                WHERE subject_kind='operator_message' AND subject_stream=? AND subject_id='one'""",
                                  (COMPOSITE_CHAT,)).fetchone()
            now = datetime.now(timezone.utc) + timedelta(hours=4)
            due = thread_review.due(conn, h.ledger, {}, "desk", SEAT_A, now=now)
            return stamp, [item["operator_last_at"] for item in due["threads"] if item["thread_id"] == h.thread]

        stamp, times = await h.store.read_feature(read, slow=True)
        assert times == [stamp]

    journey_of(tmp_path, monkeypatch, body)
