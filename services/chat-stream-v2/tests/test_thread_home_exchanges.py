"""A thread's page shows the Home messages linked to that thread alone, with the desk's answers."""
from datetime import datetime, timedelta, timezone
import json
import re

import pytest

import test_send_semantics
from store import Store
import store_routing
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B
from test_assistant_home_protection import seat
from test_assistant_thread_origins import association_unrelated_state
from test_thread_home_route import (
    classify, correct_mark, desk_answer, hand_over, journey_of, lead_post, mark, query, reply, returned, say,
)
from test_thread_overlap import restart
from test_thread_record import opened, rpc
import thread_review
import thread_status
import thread_status_reminders
from thread_filing import ThreadLedgerFiling
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock", "legacy_home_decisions")
INDEX = "idx_assistant_thread_links_thread"
ANSWER = (SEAT_A, "From the desk.")


def asked(key):
    return "operator", f"Question {key}"


async def ask(h, client, key, *threads, **fields):
    """A Home message with these threads as its saved link. The desk answers it."""
    row, own = await say(h, client, key, text=f"Question {key}", **fields)
    await classify(h, row, own, mark(*threads, answer="desk", answer_reason="operations"))
    return row


async def acknowledge(h, row):
    async with seat(h, SEAT_A) as desk:
        done = await desk("assistant.publish", request_id=f"publish:{row['dispatch_id']}:ack",
                          composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                          reply_to_message_id=row["input_identity"], publish_kind="status",
                          response_state="acknowledged", message="Looking.")
    assert done.get("event_id"), done


async def entries(h, thread=None, **args):
    """Each row that is not an event of the thread itself, oldest first, the same on a second read."""
    args = dict(args, thread=thread or h.thread, full=True)
    view = await rpc(h, "timeline", **args)
    assert await rpc(h, "timeline", **args) == view
    return [row for row in reversed(view["entries"]) if row["subject_kind"] != "thread_event"]


async def page(h, thread=None, **args):
    return [(row["author"], row["text"]) for row in await entries(h, thread, **args)]


async def pages(h, limit=1):
    """The whole page again, read in small steps."""
    rows, after = [], {}
    while True:
        view = await rpc(h, "timeline", thread=h.thread, full=True, limit=limit, **after)
        if not view["entries"]:
            return [row for row in reversed(rows) if row["subject_kind"] != "thread_event"]
        rows += view["entries"]
        after = {"after_key": view["next_key"]}


async def merge(h, source, survivor):
    first, second = [await rpc(h, "thread.show", thread_id=thread) for thread in (source, survivor)]
    await rpc(h, "thread.merge", thread_id=source, survivor_id=survivor, request_id="join", reason="Same topic",
              expected_revision=first["revision"], expected_survivor_revision=second["revision"])


@pytest.mark.parametrize("mode", ["off", "observe", "on"])
def test_the_desk_answers_alone(tmp_path, monkeypatch, mode):
    async def body(h, client):
        row = await ask(h, client, "one", h.thread)
        assert await page(h) == [asked("one")]
        await acknowledge(h, row)
        await desk_answer(h, row)
        assert await page(h) == [asked("one"), (SEAT_A, "Looking."), ANSWER]
        view = await rpc(h, "timeline", h.desk, thread=h.thread)
        assert [entry["author"] for entry in reversed(view["entries"]) if entry["subject_kind"] != "thread_event"] == [
            "operator", SEAT_A, SEAT_A]
    journey_of(tmp_path, monkeypatch, body, mode)


@pytest.mark.parametrize("mode", ["observe", "on"])
def test_a_direct_reply_without_a_usable_lead(tmp_path, monkeypatch, mode):
    async def body(h, client):
        parent = await lead_post(h)
        await rpc(h, "thread.lead.clear", thread_id=h.thread)
        row, own = await say(h, client, "one", text="Question one", reply_to_message_id=parent)
        assert await page(h) == [(SEAT_B, "Navy is ready."), asked("one")]
        await classify(h, row, own, {})
        await desk_answer(h, row)
        assert await page(h) == [(SEAT_B, "Navy is ready."), asked("one"), ANSWER]
    journey_of(tmp_path, monkeypatch, body, mode)


@pytest.mark.parametrize("ending", ["lead_unreachable", "no_lead"])
def test_a_message_stays_when_its_lead_is_gone(tmp_path, monkeypatch, ending):
    async def body(h, client):
        from test_thread_leads import close
        row = await hand_over(h, client)
        if ending == "no_lead":
            await close(h, h.lead)
            await return_due(h.composite)
        else:
            await rpc(h, "thread.take-back", h.desk, message_id="one", reason=ending)
        assert await returned(h) == ending
        assert await page(h) == [("operator", "Which blue?")]
        await classify(h, row, json.loads(row["route_json"])["home_thread_id"], {}, request="returned")
        await desk_answer(h, row)
        assert await page(h) == [("operator", "Which blue?"), ANSWER]
    journey_of(tmp_path, monkeypatch, body)


def test_a_wrong_mark_follows_its_correction(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        row = await hand_over(h, client)
        await rpc(h, "thread.take-back", h.desk, message_id="one", reason="wrong_mark")
        assert await page(h) == await page(h, other) == []
        assert (await correct_mark(h, {"about_thread_ids": [other]})).get("revision") == 2
        assert (await page(h), await page(h, other)) == ([], [("operator", "Which blue?")])
        await classify(h, row, json.loads(row["route_json"])["home_thread_id"], {}, request="returned")
        await desk_answer(h, row)
        assert (await page(h), await page(h, other)) == ([], [("operator", "Which blue?"), ANSWER])
        assert (await correct_mark(h, {"about_thread_ids": []}, revision=2)).get("revision") == 3
        assert await page(h) == await page(h, other) == []
    journey_of(tmp_path, monkeypatch, body)


def test_a_correction_after_the_leads_final_moves_nothing(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        await hand_over(h, client)
        await reply(h, "final")
        together = [("operator", "Which blue?"), (SEAT_B, "Navy.")]
        assert await page(h) == together
        assert (await correct_mark(h, {"about_thread_ids": [other]})).get("revision") == 2
        assert (await page(h), await page(h, other)) == (together, [])
    journey_of(tmp_path, monkeypatch, body)


def test_a_new_idea_keeps_its_first_answer(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "idea", text="Question idea")
        idea = await opened(h, "New idea")
        await classify(h, row, own, mark(idea))
        await desk_answer(h, row)
        first = [asked("idea"), ANSWER]
        assert await page(h, idea) == first
        await rpc(h, "thread.lead.clear", thread_id=h.thread)
        await rpc(h, "thread.lead.set", thread_id=idea, stream=SEAT_B)
        row, own = await say(h, client, "more", text="Question more")
        assert (await classify(h, row, own, mark(idea)))["delegated"]
        await reply(h, "final", "more")
        assert await page(h, idea) == [*first, asked("more"), (SEAT_B, "Navy.")]
        assert await page(h) == []
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("anchor", ["one", "two"])
@pytest.mark.parametrize("second", ["same", "other", "none", "label"])
def test_a_grouped_answer_needs_every_message_it_answers(tmp_path, monkeypatch, second, anchor):
    async def body(h, client):
        other = await opened(h, "Paper")
        rows = {key: await say(h, client, key, text=f"Question {key}") for key in ("one", "two")}
        row, own = rows["one"]
        about = {"same": [h.thread], "none": []}.get(second, [other])
        await classify(h, row, own, mark(h.thread), two={"tags": ["thread:" + own], **mark(*about)})
        # The answer is stored once, for its first message. The other one only points to it.
        await desk_answer(h, rows[anchor][0], reply_to_message_ids=["one", "two"],
                          **({"about_thread_id": h.thread} if second == "label" else {}))
        assert await page(h) == {"same": [asked("one"), asked("two"), ANSWER],
                                 "label": [asked("one"), ANSWER]}.get(second, [asked("one")])
        assert await page(h, other) == ([asked("two")] if second in ("other", "label") else [])
    journey_of(tmp_path, monkeypatch, body, "off")


def test_an_answers_own_label_decides(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        row = await ask(h, client, "one", h.thread)
        await desk_answer(h, row, about_thread_id=h.thread)
        answer = "publication:publish:" + row["dispatch_id"]
        assert await page(h) == [asked("one"), ANSWER]
        await correct_mark(h, {"about_thread_ids": [other]}, key=answer)
        assert (await page(h), await page(h, other)) == ([asked("one")], [ANSWER])
        await correct_mark(h, {"about_thread_ids": []}, key=answer, revision=2)
        assert (await page(h), await page(h, other)) == ([asked("one")], [])
    journey_of(tmp_path, monkeypatch, body, "off")


def test_a_message_about_several_threads_or_none_shows_in_none(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        for key, threads in (("several", (h.thread, other)), ("none", ())):
            await desk_answer(h, await ask(h, client, key, *threads))
        row, own = await say(h, client, "unlabelled")
        await classify(h, row, own, {})
        await desk_answer(h, row)
        assert await page(h) == await page(h, other) == []
    journey_of(tmp_path, monkeypatch, body, "off")


def test_pictures_and_voice_length_stay_after_a_merge_and_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "exchanges.db")))

    async def body(h, client):
        other = await opened(h, "Paper")
        photos = [dict(key=test_send_semantics.SHA, mime="image/png")]
        await desk_answer(h, await ask(h, client, "photo", other, attachments=photos))
        await desk_answer(h, await ask(h, client, "voice", h.thread, meta={"voice": {"duration_s": 15}}))
        assert await page(h) == [asked("voice"), ANSWER]
        await merge(h, other, h.thread)

        async def check():
            rows = await entries(h)
            assert [(row["author"], row["text"]) for row in rows] == [asked("photo"), ANSWER, asked("voice"), ANSWER]
            assert [photo["key"] for photo in rows[0]["attachments"]] == [test_send_semantics.SHA]
            assert rows[2]["voice"] == {"duration_s": 15}
            assert await pages(h) == await pages(h, 3) == rows
        await check()
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await check()
    journey_of(tmp_path, monkeypatch, body, "off")


def test_work_reads_keep_their_rows(tmp_path, monkeypatch):
    async def body(h, client):
        filing, now = ThreadLedgerFiling(h.ledger), datetime.now(timezone.utc) + timedelta(hours=4)
        await hand_over(h, client, "held")
        done = await reply(h, "final", "held")
        await filing.tick()
        source = dict(subject_kind="publication", subject_stream=COMPOSITE_CHAT, subject_id=done["publication_key"])
        await rpc(h, "thread.update", h.lead, thread_id=h.thread, key="seen", changes=[
            {"kind": "objective", "text": "Goal", "source": source}, {"kind": "progress", "outcome": "Seen"}])
        frontier = await h.store.submit(thread_status._frontier)
        claimed = datetime.now(timezone.utc).timestamp()

        def work(conn):
            rows = thread_status._rows(conn, h.thread, SEAT_B)
            return ([row["subject_id"] for row in rows if row["subject_kind"] in ("operator_message", "publication")],
                    thread_status_reminders._new_input(conn, h.thread, SEAT_B, frontier, claimed),
                    thread_review._left(conn, h.ledger, h.thread, SEAT_B, None, None, now)[0])

        async def reads():
            await filing.tick()
            view = await rpc(h, "timeline", h.lead, thread=h.thread, full=True)
            return [await h.store.submit(work),
                    [(row["author"], row["text"]) for row in view["entries"]
                     if row["subject_kind"] in ("operator_message", "publication")],
                    (await rpc(h, "thread.status", h.lead, thread_id=h.thread))["freshness"]]
        before = await reads()
        assert before[0][1] is False and before[1] == [(SEAT_B, "Navy."), ("operator", "Which blue?")]
        assert before[2]["operator_messages_since_save"] == 0
        await desk_answer(h, await ask(h, client, "desk", h.thread))
        row = await hand_over(h, client, "back")
        await reply(h, "returned", "back")
        await classify(h, row, json.loads(row["route_json"])["home_thread_id"], {}, request="returned")
        await desk_answer(h, row)
        assert await reads() == before
        await ask(h, client, "open", h.thread)
        assert await reads() == before
        assert (await rpc(h, "thread.finish", thread_id=h.thread))["state"] == "finished"
    journey_of(tmp_path, monkeypatch, body)


def test_a_read_sends_and_stores_nothing(tmp_path, monkeypatch):
    async def body(h, client):
        await desk_answer(h, await ask(h, client, "one", h.thread))
        await hand_over(h, client, "held")
        frames, stored = [], []

        async def record(frame, **_):
            frames.append(frame)

        def state(conn):
            return association_unrelated_state(conn), {name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name}")]
                for name in ("v2_outbound_notices", "v2_tell_deliveries", "v2_thread_entries", "v2_thread_lead_returns",
                             "v2_home_route_marks", "v2_home_route_copies", "v2_home_route_cases",
                             "v2_assistant_thread_links")}
        for owner in (h.composite, h.server):
            monkeypatch.setattr(owner, "broadcast", record)
        for _ in range(2):
            stored.append(await h.store.submit(state))
            for caller in ({}, {"auth": h.desk}, {"auth": h.lead}):
                assert (await rpc(h, "timeline", thread=h.thread, full=True, **caller))["entries"]
        assert stored[0] == stored[1] and frames == []
    journey_of(tmp_path, monkeypatch, body)


def test_links_are_found_by_their_thread(tmp_path, monkeypatch):
    async def body(h, client):
        await desk_answer(h, await ask(h, client, "one", h.thread))

        def reopen(conn):
            """The first start on a database with links from before, and a later one."""
            with conn:
                conn.execute("DROP INDEX IF EXISTS " + INDEX)
                for _ in range(2):
                    store_routing.initialize_about_links(conn)
        await h.store.submit(reopen)
        assert await query(h, "SELECT 1 FROM sqlite_schema WHERE type='index' AND name=?", INDEX)
        # An older service writes these five values and nothing else.
        assert [column["name"] for column in await query(h, "PRAGMA table_info(v2_assistant_thread_links)")] == [
            "stream_id", "message_id", "event_id", "thread_ids_json", "revision"]
        statements, read = [], h.store.read_feature

        async def traced(fn, **kwargs):
            def observe(conn):
                conn.set_trace_callback(statements.append)
                try:
                    return fn(conn)
                finally:
                    conn.set_trace_callback(None)
            return await read(observe, **kwargs)
        monkeypatch.setattr(h.store, "read_feature", traced)
        assert await page(h) == [asked("one"), ANSWER]

        async def plan(marker):
            found = next(sql for sql in statements if marker in sql)
            return [row["detail"] for row in await query(h, "EXPLAIN QUERY PLAN " + found)]
        links = await plan("v2_assistant_thread_links l")
        assert any(INDEX in step for step in links), links
        # Every stored table, by its one-letter alias, is read by an index on any SQLite.
        assert not [step for step in links if re.match(r"SCAN ([a-z]|v2_\w+)( |$)", step)], links
        rows = await plan("CROSS JOIN v2_thread_entries e")
        assert any(step.startswith("SEARCH e ") for step in rows), rows
    journey_of(tmp_path, monkeypatch, body, "off")
