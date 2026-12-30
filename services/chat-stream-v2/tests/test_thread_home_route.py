"""A Home message marked with one thread is answered by that thread's lead."""
import asyncio
from hashlib import sha256
import json
import sqlite3
import time
from contextlib import closing

import pytest

import thread_home_route as route
import thread_tags
from outbound_notices import OutboundNoticeQueue
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import ALIAS, COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_assistant_home_protection import seat
from test_assistant_thread_origins import direction, history
from test_thread_cutover import cutoff
from test_thread_direct import OPERATOR, prepare
from test_thread_record import enable, opened, rpc
from test_thread_standalone_post import legacy_post
from test_thread_start import clients
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock", "legacy_home_decisions")
STRICT = "assistant.strict_publication.enabled"


async def home(h, monkeypatch, mode="on"):
    """Protected Home, strict first replies, a live lead on an ordinary thread and the route's mode."""
    h.composite.thread_ledger, _ = await prepare(h)
    await enable(h)
    await cutoff(h)
    for name, value in ((thread_tags.PROTECTED_HOME, "on"), (thread_tags.ENFORCE, "on"),
                        (thread_tags.LEAD_MODE, "on"), (thread_tags.LEAD_PUBLISH_MODE, "reply")):
        await rpc(h, "setting.set", name=name, value=value)

    async def deliver(row):
        return {"delivery": "landed"}

    h.composite.dispatch = deliver
    monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
    h.ledger = h.composite.thread_ledger
    h.desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
    h.lead = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
    h.thread = await opened(h, "Colors")
    await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)
    h.mode = mode


async def switch(h, value):
    """The mode as its reviewed write leaves it. The ruling check has its own test."""
    def write(conn):
        with conn:
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (thread_tags.HOME_ROUTE, value))
    await h.store.submit(write)


async def say(h, client, key, text="Which blue?", **fields):
    """Send one Home message and let it land. Returns its route and the Home thread."""
    saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=key, message=text,
                             thread_home_v2=True, protected_home_v1=True, **fields)
    assert saved.get("receipt_id"), saved
    await h.composite._run_worker()
    row = await input_row(h, key)
    assert row["delivery_state"] == "landed", dict(row)
    return row, json.loads(row["route_json"])["home_thread_id"]


async def classify(h, row, own, mark, *, error=None, request="classify", **others):
    """The desk's pass over one message, with the given mark fields. A Home place needs no tags."""
    tagged = {} if await h.store.read_feature(route.native_mode) else {"tags": ["thread:" + own]}
    async with seat(h, SEAT_A) as desk:
        result = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                            request_id=f"{request}:{row['dispatch_id']}",
                            inputs={row["input_identity"]: {**tagged, **mark}, **others})
    if error:
        assert result.get("error_code") == error, result
    else:
        assert result.get("status") == "committed", result
    return result


def mark(*threads, answer="leads", **fields):
    return {"about_thread_ids": list(threads), "answer": answer, **fields}


async def hand_over(h, client, key="one"):
    row, own = await say(h, client, key)
    result = await classify(h, row, own, mark(h.thread))
    assert [item["message_id"] for item in result["delegated"]] == [key]
    return row


async def query(h, sql, *args):
    return await h.store.submit(lambda conn: [dict(row) for row in conn.execute(sql, args)])


async def saved(h, key):
    rows = await query(h, "SELECT * FROM v2_home_route_marks WHERE message_id=?", key)
    return rows[0] if rows else None


async def returned(h, key="one"):
    rows = await query(h, "SELECT reason FROM v2_thread_lead_returns WHERE message_id=?", key)
    return rows[0]["reason"] if rows else None


async def copies(h, key="one"):
    return await query(h, "SELECT * FROM v2_home_route_copies WHERE message_id=? ORDER BY sequence", key)


async def reply(h, state, key="one", caller=None, **fields):
    text = {"reason": "Not my subject"} if state == "returned" else {"message": "Navy."}
    return await rpc(h, "thread.reply", caller or h.lead, message_id=key, state=state, **(text | fields))


async def pending(h, row):
    async with seat(h, SEAT_A) as desk:
        return await desk("assistant.pending-replies", composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"])


async def desk_answer(h, row, error=None, **fields):
    async with seat(h, SEAT_A) as desk:
        result = await desk("assistant.publish", request_id="publish:" + row["dispatch_id"],
                            composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                            reply_to_message_id=row["input_identity"], publish_kind="prose",
                            response_state="final", message="From the desk.", owes="none", **fields)
    assert (result.get("error_code") == error if error else result.get("event_id")), result


def journey_of(tmp_path, monkeypatch, body, mode="on"):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await home(h, monkeypatch)
        await switch(h, mode)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as client:
            await body(h, client)
    _run(tmp_path, journey, front_desk=True)


def test_home_message_reaches_its_lead_who_answers_in_the_chat(tmp_path, monkeypatch):
    async def body(h, client):
        row = await hand_over(h, client)
        copy, = await query(h, "SELECT body,recipient_stream_id FROM v2_outbound_notices WHERE kind='thread_delivery'")
        assert copy["recipient_stream_id"] == SEAT_B and "Which blue?" in copy["body"]
        assert "--return" in copy["body"] and "takes over at" not in copy["body"]
        await desk_answer(h, row, error="thread_lead_holds_reply")
        done = await reply(h, "final")
        await desk_answer(h, row, error="thread_lead_holds_reply")
        labels = direction(await history(client, include_thread_origins=True))
        answer = labels["publication:" + done["publication_key"]]
        assert answer["direction"] == "from" and answer["thread_id"] == h.thread
        assert answer["parent"]["message_id"] == "one"
        assert labels["one"]["thread_id"] == h.thread and labels["one"]["duty"]["state"] == "answered"
        assert (await saved(h, "one"))["outcome"] == "lead"
    journey_of(tmp_path, monkeypatch, body)


# --- mode matrix and selection ----------------------------------------------

async def lead_post(h, key="note"):
    done = await legacy_post(h, h.thread, h.lead, key, "Navy is ready.")
    return "publication:" + done["publication_key"]


@pytest.mark.parametrize("mode", ["off", "observe", "on"])
@pytest.mark.parametrize("cell", ["plain", "desk", "reply", "reply_finished"])
def test_owner_per_mode(tmp_path, monkeypatch, mode, cell):
    async def body(h, client):
        parent = await lead_post(h)
        if cell == "reply_finished":
            await rpc(h, "thread.finish", thread_id=h.thread)
        fields = {"reply_to_message_id": parent} if cell.startswith("reply") else {}
        row, own = await say(h, client, "one", **fields)
        view = await pending(h, row)
        handed_over = (mode != "off" and cell == "reply") or (mode == "on" and cell == "plain")
        if cell.startswith("reply"):
            if mode != "off":
                assert (await saved(h, "one"))["set_by"] == "service"
            assert direction(await history(client, include_thread_origins=True))["one"]["thread_id"] == h.thread
        if cell == "reply" and handed_over:
            assert view["pending_inputs"] == [] and [d["message_id"] for d in view["delegated"]] == ["one"]
        else:
            assert view["pending_inputs"] == ["one"]
            fields = {} if cell == "reply_finished" or mode == "off" else (
                mark(h.thread, answer="desk", answer_reason="operations") if cell == "desk" else mark(h.thread))
            if mode != "off" and cell != "reply_finished":
                await classify(h, row, own, {}, error="assistant_mark_required")
                await classify(h, row, own, {"about_thread_ids": [h.thread]}, error="assistant_mark_required")
            result = await classify(h, row, own, fields)
            assert bool(result.get("delegated")) is handed_over
        row_mark = await saved(h, "one")
        if mode == "off":
            assert row_mark is None and not await copies(h)
        else:
            assert bool(row_mark["admitted_at"]) is handed_over
            assert row_mark["outcome"] == {"plain": "lead", "reply": "lead", "desk": "operations",
                                           "reply_finished": "thread_not_open"}[cell]
            assert [bool(c["duty"]) for c in await copies(h)] == ([] if cell == "reply_finished" else [handed_over])
        await desk_answer(h, row, error="thread_lead_holds_reply" if handed_over else None)
    journey_of(tmp_path, monkeypatch, body, mode)


@pytest.mark.parametrize("mode", ["observe", "on"])
@pytest.mark.parametrize("blocked", ["mode", "not_enforced", "no_lead"])
def test_direct_reply_keeps_its_mark_without_a_duty(tmp_path, monkeypatch, blocked, mode):
    async def body(h, client):
        parent = await lead_post(h)
        if blocked == "mode":
            await rpc(h, "setting.set", name=thread_tags.LEAD_PUBLISH_MODE, value="post")
        elif blocked == "no_lead":
            await rpc(h, "thread.lead.clear", thread_id=h.thread)
        else:
            await h.store.submit(lambda conn: (conn.execute(
                "INSERT OR REPLACE INTO kv(k,v) VALUES (?,'off')", (STRICT,)), conn.commit()))
        row, own = await say(h, client, "one", reply_to_message_id=parent)
        saved_mark = await saved(h, "one")
        assert (saved_mark["set_by"], saved_mark["outcome"], saved_mark["admitted_at"]) == ("service", blocked, None)
        view = await pending(h, row)
        assert view["pending_inputs"] == ["one"] and view["marks_required"] == [] and view["delegated"] == []
        assert view["marks"]["one"] == {"about_thread_ids": [h.thread], "answer": "leads", "set_by": "service"}
        await classify(h, row, own, {})
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body, mode)


async def desk_line(h, client, key, *threads):
    """The desk's own answer in Home, labelled with these threads through its input or itself."""
    row, own = await say(h, client, key)
    await classify(h, row, own, mark(*threads, answer="desk", answer_reason="operations"))
    async with seat(h, SEAT_A) as desk:
        done = await desk("assistant.publish", request_id="publish:" + row["dispatch_id"],
                          composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                          reply_to_message_id=key, publish_kind="prose", response_state="final",
                          message="From the desk.", owes="none",
                          **({"about_thread_id": threads[0]} if len(threads) == 1 else {}))
    assert done.get("event_id"), done
    return "publication:publish:" + row["dispatch_id"]


async def check_exchange(h, client, other, key, publication, author=None):
    expected = [(key, "operator")]
    if author:
        expected.append((publication, author))
    for reader in (OPERATOR, h.desk):
        for thread in [h.thread, other]:
            view = await rpc(h, "timeline", reader, thread=thread, full=True)
            rows = [(e["subject_id"], e["author"]) for e in reversed(view["entries"])
                    if e["subject_id"] in {key, publication}]
            assert rows == (expected if thread == h.thread else [])
    ids = [key, "publication:" + publication]
    events = await history(client, include_thread_origins=True)
    assert [e["message_id"] for e in events if e.get("message_id") in ids] == ids[:len(expected)]
    assert direction(events)[key]["thread_id"] == h.thread


@pytest.mark.parametrize("mode", ["observe", "on"])
def test_direct_reply_parents(tmp_path, monkeypatch, mode):
    async def body(h, client):
        other = await opened(h, "Paper")
        parents = {"lead": await lead_post(h), "desk": await desk_line(h, client, "a", h.thread)}
        for key, parent in parents.items():
            row, _ = await say(h, client, key, reply_to_message_id=parent)
            assert [d["message_id"] for d in (await pending(h, row))["delegated"]] == [key]
            await desk_answer(h, row, error="thread_lead_holds_reply")
            done = await reply(h, "final", key)
            await desk_answer(h, row, error="thread_lead_holds_reply")
            await check_exchange(h, client, other, key, done["publication_key"], SEAT_B)
        # A line without one proven thread, and the operator's own message, leave the choice to the desk.
        for key, parent in {"none": await desk_line(h, client, "b"), "several": await desk_line(h, client, "c", h.thread, other),
                            "own": "a"}.items():
            row, own = await say(h, client, key, reply_to_message_id=parent)
            assert await saved(h, key) is None and (await pending(h, row))["marks_required"] == [key]
            await classify(h, row, own, mark())
            await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body, mode)


@pytest.mark.parametrize("mode", ["observe", "on"])
@pytest.mark.parametrize("kind", ["reminder", "retro"])
def test_a_reply_to_a_reminder_or_retro_report_stays_with_the_desk(tmp_path, monkeypatch, kind, mode):
    async def body(h, client):
        import retro_proposals
        parent = await desk_line(h, client, "a", h.thread)
        now, key = thread_tags.timestamp(), parent.removeprefix("publication:")

        def write(conn):
            with conn:
                if kind == "retro":
                    retro_proposals.initialize(conn)
                    conn.execute("""INSERT INTO v2_retro_report(report_id,report_message_id,conversation_id,created_at)
                        VALUES ('retro',?,?,?)""", (retro_proposals.message_key(parent), COMPOSITE_CHAT, now))
                    return
                conn.execute("""INSERT INTO v2_assistant_owed_followup(owed_id,stream_id,kind,created_at,updated_at)
                    VALUES ('owed',?,'task',?,?)""", (COMPOSITE_CHAT, now, now))
                conn.execute("""INSERT INTO v2_assistant_owed_receipt
                    (notice_key,owed_id,revision,occurrence,recipient,kind,publication_key,delivered_at)
                    VALUES ('owed:1:1','owed',1,'1',?,'task',?,?)""", (SEAT_A, key, now))
        await h.store.submit(write)
        row, _ = await say(h, client, "one", reply_to_message_id=parent)
        assert row["route_target"] == SEAT_A and await saved(h, "one") is None and not await copies(h)
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body, mode)


@pytest.mark.parametrize("mode", ["off", "observe", "on"])
def test_a_voice_message_of_its_own_can_be_marked(tmp_path, monkeypatch, mode):
    async def body(h, client):
        from test_voice_context import CONTEXT
        row, own = await say(h, client, "one", text="Spoken words", meta={"voice": {"duration_s": 15, "context_v1": CONTEXT}})
        if mode == "off":
            assert "one" not in (await pending(h, row))["pending_inputs"]
            return await desk_answer(h, row)
        await classify(h, row, own, {}, error="assistant_mark_required")
        assert bool((await classify(h, row, own, mark(h.thread))).get("delegated")) is (mode == "on")
        copy, = await query(h, "SELECT body FROM v2_outbound_notices WHERE kind='thread_delivery'")
        assert "Spoken words" in copy["body"] and "<voice-context-v1>" in copy["body"]
        await desk_answer(h, row, error="thread_lead_holds_reply" if mode == "on" else None)
    journey_of(tmp_path, monkeypatch, body, mode)


def test_an_automatic_mark_is_the_decision(tmp_path, monkeypatch):
    """The desk's pass can correct the label of a direct reply, never who answers it."""
    async def body(h, client):
        other, parent = await opened(h, "Paper"), await lead_post(h)
        await new_lead(h, other)
        await rpc(h, "thread.lead.clear", thread_id=h.thread)
        row, own = await say(h, client, "one", reply_to_message_id=parent)
        assert (await saved(h, "one"))["outcome"] == "no_lead"
        assert "delegated" not in await classify(h, row, own, mark(other))
        stored = await saved(h, "one")
        assert (stored["outcome"], stored["admitted_at"], stored["set_by"]) == ("no_lead", None, "desk")
        assert not await copies(h)
        assert direction(await history(client, include_thread_origins=True))["one"]["thread_id"] == other
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body)


def test_a_correction_in_observe_keeps_the_first_decision(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        await new_lead(h, other)
        row, own = await say(h, client, "one")
        await classify(h, row, own, mark(h.thread, answer="desk", answer_reason="operations"))
        before = await copies(h)
        await correct_mark(h, mark(other))
        stored = await saved(h, "one")
        assert (stored["outcome"], stored["answer"]) == ("operations", "leads") and await copies(h) == before
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body, "observe")


def test_the_desk_corrects_a_direct_reply_in_observe(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        await new_lead(h, other)
        row, _ = await say(h, client, "one", reply_to_message_id=await lead_post(h))
        # The new mark is the desk's own, and observe hands none of those over.
        await correct_mark(h, mark(other))
        assert await returned(h) == "wrong_mark" and len(await copies(h)) == 1
        await classify(h, row, json.loads(row["route_json"])["home_thread_id"], {})
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body, "observe")


@pytest.mark.parametrize("acknowledged", [False, True])
def test_a_mode_keeps_the_duties_it_admits(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        await held(h, client, acknowledged)
        await say(h, client, "direct", reply_to_message_id=await lead_post(h))
        if acknowledged:
            await reply(h, "acknowledged", "direct")

        async def leave(value):
            def write(conn):
                with conn:
                    route.set_mode(conn, h.ledger, {"value": value, "ruling_message_id": "one"}, "operator", "operator:x")
            await h.store.submit(write)
            await switch(h, value)
            await return_due(h.composite)
        monkeypatch.setattr("thread_organization._operator_reference", lambda *_: True)
        await leave("observe")
        assert (await returned(h), await returned(h, "direct")) == ("route_off", None)
        await leave("off")
        assert await returned(h, "direct") == "route_off"
    journey_of(tmp_path, monkeypatch, body)


def test_direct_reply_brings_its_files_and_voice_context(tmp_path, monkeypatch):
    async def body(h, client):
        from test_voice_context import CONTEXT
        data, transport = b"\x89PNG picture", Fenced(h.store)
        key = sha256(data).hexdigest()

        class Blobs:
            ready = True

            async def read_verified(self, sha, *, max_bytes):
                assert sha == key
                if not self.ready:
                    raise OSError("not readable yet")
                return data
        h.comms.blob_store = Blobs()
        h.comms.attachment_materializer.root = tmp_path / "staged"
        staged = []

        async def stage(target, files):
            staged.append(target)
            return await h.comms.stage_attachments(target, files)
        transport.stage_attachments = stage
        queue, parent = OutboundNoticeQueue(h.store, transport), await lead_post(h)
        queue.thread_ledger = h.ledger
        files = [{"key": key, "mime": "image/png", "bytes": len(data)}]
        await say(h, client, "one", reply_to_message_id=parent, attachments=files)
        await say(h, client, "two", text="Spoken words", reply_to_message_id=parent,
                  meta={"voice": {"duration_s": 15, "context_v1": CONTEXT}})
        transport.fail, h.comms.blob_store.ready = True, False
        await queue.drain_once(force=True)
        assert not any("Files:" in row["body"] for row in await query(h, "SELECT body FROM v2_outbound_notices"))
        h.comms.blob_store.ready = True
        await queue.drain_once(force=True)
        failed, transport.fail = [text for text in transport.tried if "Files:" in text], False
        await queue.drain_once(force=True)
        first, second = sorted((text for _, text in transport.pasted), key=lambda text: "Spoken words" in text)
        path = tmp_path / "staged" / f"{key}.png"
        assert first.endswith(f"\nFiles: {path}") and path.read_bytes() == data
        assert "Spoken words" in second and "<voice-context-v1>" in second and "Files:" not in second
        # After the file was staged, a retry sends the frozen text and stages nothing again.
        assert staged == [SEAT_B, SEAT_B] and failed == [first]
        from store_routing import _outbound_notice_digest
        for row in await query(h, "SELECT * FROM v2_outbound_notices WHERE kind='thread_delivery'"):
            assert row["payload_digest"] == _outbound_notice_digest(
                row["kind"], row["dedupe_key"], row["recipient_stream_id"], row["tell_id"], row["body"], row["metadata"], "", "")
        await reply(h, "final", "one")
        page = {row["subject_id"]: row for row in (await rpc(h, "timeline", thread=h.thread, full=True))["entries"]}
        assert page["one"]["attachments"][0]["key"] == key and page["two"]["text"] == "Spoken words"
        assert page["two"]["voice"] == {"duration_s": 15}
    journey_of(tmp_path, monkeypatch, body, "observe")


def test_the_threads_page_shows_question_and_answer(tmp_path, monkeypatch):
    async def body(h, client):
        async def page():
            view = await rpc(h, "timeline", thread=h.thread, full=True)
            return {row["text"] for row in view["entries"] if row["subject_kind"] in {"operator_message", "publication"}}
        row, own = await say(h, client, "desk", text="For the desk")
        await classify(h, row, own, mark(h.thread, answer="desk", answer_reason="operations"))
        await desk_answer(h, row)
        await hand_over(h, client)
        assert await page() == {"For the desk", "From the desk.", "Which blue?"}
        await reply(h, "final")
        assert await page() == {"For the desk", "From the desk.", "Which blue?", "Navy."}
        await hand_over(h, client, "two")
        await rpc(h, "thread.take-back", h.desk, message_id="two", reason="wrong_mark")
        view = await rpc(h, "timeline", thread=h.thread, full=True)
        assert "two" not in {row["subject_id"] for row in view["entries"]}
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("acknowledged", [False, True])
def test_the_threads_page_keeps_a_message_its_lead_hands_back(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        async def page():
            view = await rpc(h, "timeline", thread=h.thread, full=True)
            return [(row["author"], row["text"]) for row in reversed(view["entries"]) if row["subject_kind"] != "thread_event"]
        row = await held(h, client, acknowledged)
        kept = [("operator", "Which blue?"), *([(SEAT_B, "Navy.")] if acknowledged else [])]
        assert await page() == kept
        await reply(h, "returned")
        assert await page() == kept
        if not acknowledged:
            await classify(h, row, json.loads(row["route_json"])["home_thread_id"], {}, request="returned")
        await desk_answer(h, row)
        assert await page() == [*kept, (SEAT_A, "From the desk.")]
    journey_of(tmp_path, monkeypatch, body)


def test_the_apps_see_when_a_direct_reply_reaches_a_lead(tmp_path, monkeypatch):
    async def body(h, client):
        def shown():
            return h.composite.project_session({})["capabilities"].get(route.DIRECT_REPLY)

        async def strict(value):
            await h.store.submit(lambda conn: (conn.execute(
                "INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (STRICT, value)), conn.commit()))
            await return_due(h.composite)
        await return_due(h.composite)
        assert shown() is True
        for mode in ("observe", "on"):
            await switch(h, mode)
            await return_due(h.composite)
            assert shown() is True
            for name, wrong, right in ((thread_tags.LEAD_MODE, "observe", "on"), (thread_tags.ENFORCE, "off", "on"),
                                       (thread_tags.LEAD_PUBLISH_MODE, "post", "reply")):
                await rpc(h, "setting.set", name=name, value=wrong)
                assert shown() is True
                await rpc(h, "setting.set", name=name, value=right)
                assert shown() is True
            await strict("off")
            assert shown() is True
            await strict("on")
            assert shown() is True
            # A used Home pauses instead of turning off.
            for name, wrong in ((thread_tags.PROTECTED_HOME, "paused"), (thread_tags.PROTECTED_HOME, "off")):
                for value in (wrong, "on"):
                    await h.store.submit(lambda conn: (conn.execute(
                        "INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (name, value)), conn.commit()))
                    await return_due(h.composite)
                    assert shown() is (True if value == "on" else None)
        await rpc(h, "setting.set", name=thread_tags.HOME_ROUTE, value="off")
        assert shown() is True
    journey_of(tmp_path, monkeypatch, body, "off")


@pytest.mark.parametrize("age", [10, 200])
def test_a_mark_has_no_landing_age_limit(tmp_path, monkeypatch, age):
    async def body(h, client):
        import thread_reply_duty
        row, own = await say(h, client, "one")
        real = time.time
        monkeypatch.setattr(thread_reply_duty.time, "time", lambda: real() + age)
        assert (await classify(h, row, own, mark(h.thread)))["delegated"]
    journey_of(tmp_path, monkeypatch, body)


def test_each_reason_for_the_desks_answer(tmp_path, monkeypatch):
    async def body(h, client):
        unled, closed = await opened(h, "Unled"), await opened(h, "Closed")
        await rpc(h, "thread.finish", thread_id=closed)
        cases = {"none": mark(), "several": mark(h.thread, unled), "no_lead": mark(unled), "thread_not_open": mark(closed),
                 **{reason: mark(h.thread, answer="desk", answer_reason=reason) for reason in route.DESK_REASONS}}
        for key, fields in cases.items():
            row, own = await say(h, client, key)
            assert "delegated" not in await classify(h, row, own, fields)
            stored = await saved(h, key)
            assert (stored["outcome"], stored["admitted_at"]) == (key, None)
            await desk_answer(h, row)
        # Each named live lead still learns of the message.
        assert [c["duty"] for c in await copies(h, "several")] == [0] and not await copies(h, "no_lead")
        row, own = await say(h, client, "invalid")
        for bad in (mark(answer="desk"), mark(answer="desk", answer_reason="busy"), mark(answer="lead"),
                    mark(answer="leads", answer_reason="operations")):
            await classify(h, row, own, bad, error="assistant_mark_answer_invalid")
        view = await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z")
        assert view["counts"] == {**dict.fromkeys(cases, 1), "unmarked": 1}
        first = view["messages"][0]
        assert first["answered_by"] == "desk" and first["first_reply_s"] is not None and first["mark"]["set_by"] == "desk"
    journey_of(tmp_path, monkeypatch, body)


def test_new_idea_then_its_follow_up(tmp_path, monkeypatch):
    async def body(h, client):
        idea = await opened(h, "New idea")
        row, own = await say(h, client, "idea")
        async with seat(h, SEAT_A) as desk:
            result = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT, dispatch_id=row["dispatch_id"],
                                request_id="idea", inputs={"idea": {"tags": ["thread:" + own, "idea"], **mark(idea)}})
        assert result.get("status") == "committed" and "delegated" not in result, result
        assert (await saved(h, "idea"))["outcome"] == "no_lead"
        await desk_answer(h, row)
        await rpc(h, "thread.lead.clear", thread_id=h.thread)
        await rpc(h, "thread.lead.set", thread_id=idea, stream=SEAT_B)
        row, own = await say(h, client, "more")
        assert (await classify(h, row, own, mark(idea)))["delegated"][0]["thread_id"] == idea
    journey_of(tmp_path, monkeypatch, body)


def test_switch_needs_the_operators_ruling(tmp_path, monkeypatch):
    async def body(h, client):
        from sessions import VerbError
        row, own = await say(h, client, "ruling")
        await classify(h, row, own, {})
        await desk_answer(h, row)
        for value in ("observe", "on"):
            for args, error in (({}, "ruling_required"), ({"ruling_message_id": "missing"}, "ruling_unverified")):
                with pytest.raises(VerbError, match="thread_home_route_" + error):
                    await rpc(h, "setting.set", h.desk, name=thread_tags.HOME_ROUTE, value=value, **args)
            await rpc(h, "setting.set", h.desk, name=thread_tags.HOME_ROUTE, value=value, ruling_message_id="ruling")
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "setting.set", h.lead, name=thread_tags.HOME_ROUTE, value="off")
        assert (await rpc(h, "home.routes", since="2020-01-01T00:00:00Z"))["ruling"]["ruling_message_id"] == "ruling"
        await hand_over(h, client)
        await rpc(h, "setting.set", h.desk, name=thread_tags.HOME_ROUTE, value="off")
        assert await returned(h) == "route_off"
    journey_of(tmp_path, monkeypatch, body, "off")


# --- the duty ---------------------------------------------------------------

both = pytest.mark.parametrize("acknowledged", [False, True])


async def held(h, client, acknowledged):
    row = await hand_over(h, client)
    if acknowledged:
        await reply(h, "acknowledged")
    return row


async def new_lead(h, thread):
    """A second live seat leading the thread."""
    from test_thread_leads import seat as open_seat
    created = await open_seat(h, "fixture:second")
    await rpc(h, "thread.lead.set", thread_id=thread, stream=created["stream_id"])
    return h.peer(stream_id=created["stream_id"], session_generation=created["session_generation"])


@both
def test_final_closes_and_the_desk_stays_silent(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        row = await held(h, client, acknowledged)
        await reply(h, "final")
        await desk_answer(h, row, error="thread_lead_holds_reply")
        assert await returned(h) is None
        await tick(h, 4000)
        assert await returned(h) is None and not await cases(h)
    journey_of(tmp_path, monkeypatch, body)


@both
def test_hand_back_and_take_back(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        from sessions import VerbError
        row = await held(h, client, acknowledged)
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await reply(h, "returned", caller=h.desk)
        with pytest.raises(VerbError, match="thread_reply_invalid"):
            await reply(h, "returned", reason=" ")
        await reply(h, "returned")
        assert await returned(h) == "handed_back"
        notice, = await query(h, "SELECT body FROM v2_outbound_notices WHERE kind='thread_lead_return'")
        assert "Not my subject" in notice["body"]
        with pytest.raises(VerbError, match="thread_reply_returned"):
            await reply(h, "final")
        if acknowledged:
            await desk_answer(h, row)
        else:
            view = await pending(h, row)
            assert view["pending_inputs"] == ["one"] and view["marks_required"] == []
            own = json.loads(row["route_json"])["home_thread_id"]
            async with seat(h, SEAT_A) as desk:
                again = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT, request_id="again",
                                   dispatch_id=row["dispatch_id"], inputs={"one": {"tags": ["thread:" + own]}})
            assert again.get("status") == "committed" and "delegated" not in again, again
            await desk_answer(h, row)
        with pytest.raises(VerbError, match="thread_duty_not_open"):
            await rpc(h, "thread.take-back", h.desk, message_id="one", reason="wrong_mark")
        reasons = dict(zip(("two", "three", "four"), sorted(route.TAKE_BACK_REASONS)))
        for key in reasons:
            await hand_over(h, client, key)
            if acknowledged:
                await reply(h, "acknowledged", key)
        for key, reason in reasons.items():
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await rpc(h, "thread.take-back", h.lead, message_id=key, reason=reason)
            with pytest.raises(VerbError, match="thread_take_back_invalid"):
                await rpc(h, "thread.take-back", h.desk, message_id=key, reason="slow")
            await rpc(h, "thread.take-back", h.desk, message_id=key, reason=reason)
            assert await returned(h, key) == reason
    journey_of(tmp_path, monkeypatch, body)


async def replace_desk(h, name="fixture:desk", *, close=True):
    """The desk moves to a new seat and its old one closes, as main.py reports every close."""
    from test_thread_leads import seat as open_seat
    former = h.desk
    created = await open_seat(h, name)
    await h.store.recover_assistant_binding(name=ALIAS, target_stream_id=name,
                                            target_generation=created["session_generation"])
    await h.composite.load_binding()
    h.desk = h.peer(stream_id=name, session_generation=created["session_generation"])
    if close:
        await close_desk(h, former)
    return former


async def close_desk(h, former):
    host, session = former["stream_id"].split(":")
    await h.store.update_session(host, session, status="closed", closed_at="2026-12-23T00:00:00Z", pane_status="pane_dead")
    await h.composite.target_closed(former["stream_id"], former["session_generation"])


@both
@pytest.mark.parametrize("ending", ["final", "returned", "take_back"])
@pytest.mark.parametrize("closes", ["before", "after"])
def test_the_duty_outlives_the_desks_seat(tmp_path, monkeypatch, acknowledged, ending, closes):
    async def body(h, client):
        await held(h, client, acknowledged)
        former = await replace_desk(h, close=closes == "before")
        shown = await rpc(h, "thread.show", thread_id=h.thread)
        assert [item["message_id"] for item in shown["held"]] == ["one"]
        if ending == "take_back":
            await rpc(h, "thread.take-back", h.desk, message_id="one", reason="lead_unreachable")
        else:
            await reply(h, ending)
        if closes == "after":
            await close_desk(h, former)
        row = await input_row(h, "one")
        assert row["delivery_state"] == "landed"
        if ending != "final":
            notice, = await query(h, "SELECT recipient_stream_id FROM v2_outbound_notices WHERE kind='thread_lead_return'")
            assert notice["recipient_stream_id"] == h.desk["stream_id"]
            if not acknowledged:
                own = json.loads(row["route_json"])["home_thread_id"]
                again = await h.composite.classify(
                    dict(dispatch_id=row["dispatch_id"], request_id="again", inputs={"one": {"tags": ["thread:" + own]}},
                         _auth_context=h.desk), actor_stream_id=h.desk["stream_id"])
                assert again["status"] == "committed", again
            await h.composite.publish(
                dict(request_id="publish:" + row["dispatch_id"], composite_stream_id=COMPOSITE_CHAT,
                     dispatch_id=row["dispatch_id"], reply_to_message_id="one", publish_kind="prose",
                     response_state="final", message="From the desk.", owes="none", _auth_context=h.desk),
                actor_stream_id=h.desk["stream_id"])
        await rpc(h, "thread.finish", thread_id=h.thread)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("mode", ["observe", "on"])
def test_a_former_desk_marks_what_it_still_owns(tmp_path, monkeypatch, mode):
    """A desk change leaves landed messages with their seat, which must mark them to answer."""
    async def body(h, client):
        from test_thread_leads import seat as open_seat
        row, own = await say(h, client, "one")
        created = await open_seat(h, "fixture:desk")
        await h.store.recover_assistant_binding(name=ALIAS, target_stream_id="fixture:desk",
                                                target_generation=created["session_generation"])
        await h.composite.load_binding()
        assert (await h.store.submit(h.composite.owed.binding))["stream_id"] == "fixture:desk"
        await classify(h, row, own, {}, error="assistant_mark_required")
        await classify(h, row, own, mark())
        assert (await saved(h, "one"))["outcome"] == "none"
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body, mode)


def test_a_return_never_goes_to_a_former_desk(tmp_path, monkeypatch):
    """The bound seat closed while the one before it is still open. The lead keeps the message until a desk is live."""
    async def body(h, client):
        from sessions import VerbError
        await hand_over(h, client)
        first = await replace_desk(h, close=False)
        await close_desk(h, h.desk)
        with pytest.raises(VerbError, match="thread_desk_unavailable"):
            await reply(h, "returned")
        await switch(h, "off")
        await return_due(h.composite)
        assert await returned(h) is None
        await replace_desk(h, "fixture:third", close=False)
        await return_due(h.composite)
        assert await returned(h) == "route_off"
        await close_desk(h, first)
        notice, = await query(h, "SELECT recipient_stream_id FROM v2_outbound_notices WHERE kind='thread_lead_return'")
        assert notice["recipient_stream_id"] == "fixture:third"
        assert (await input_row(h, "one"))["delivery_state"] == "landed"
    journey_of(tmp_path, monkeypatch, body)


def test_take_back_leaves_a_duty_no_mark_admitted(tmp_path, monkeypatch):
    async def body(h, client):
        from sessions import VerbError
        await hand_over(h, client)
        # As the ordinary lead delivery leaves it: a duty without a mark.
        await h.store.submit(lambda conn: (conn.execute("DELETE FROM v2_home_route_marks"), conn.commit()))
        await switch(h, "off")
        with pytest.raises(VerbError, match="thread_duty_not_open"):
            await rpc(h, "thread.take-back", h.desk, message_id="one", reason="wrong_mark")
        assert await returned(h) is None
    journey_of(tmp_path, monkeypatch, body)


def test_a_return_waits_for_a_live_desk(tmp_path, monkeypatch):
    async def body(h, client):
        from sessions import VerbError
        await hand_over(h, client)
        await replace_desk(h)
        host, session = h.desk["stream_id"].split(":")
        await h.store.update_session(host, session, status="closed", closed_at="2026-12-23T00:00:00Z", pane_status="pane_dead")
        with pytest.raises(VerbError, match="thread_desk_unavailable"):
            await reply(h, "returned")
        assert await returned(h) is None
        await switch(h, "off")
        await return_due(h.composite)
        assert await returned(h) is None
        await replace_desk(h, "fixture:third")
        await return_due(h.composite)
        assert await returned(h) == "route_off"
        notice, = await query(h, "SELECT recipient_stream_id FROM v2_outbound_notices WHERE kind='thread_lead_return'")
        assert notice["recipient_stream_id"] == "fixture:third"
    journey_of(tmp_path, monkeypatch, body)


async def correct_mark(h, fields, key="one", revision=1):
    async with seat(h, SEAT_A) as desk:
        return await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT, correct_about=True,
                          request_id=f"correct-{key}-{revision}", expected_revision=revision, inputs={key: fields})


@pytest.mark.parametrize("mode", ["on", "observe"])
@pytest.mark.parametrize("reason", ["operations", "lead_unreachable", "cross_lane_ruling"])
def test_changing_only_the_responder_keeps_the_exchange(tmp_path, monkeypatch, mode, reason):
    async def body(h, client):
        from sessions import VerbError
        other = await opened(h, "Paper")
        if mode == "observe":
            row, own = await say(h, client, "one", reply_to_message_id=await lead_post(h))
        else:
            row = await hand_over(h, client)
            own = json.loads(row["route_json"])["home_thread_id"]
        publication = "publish:" + row["dispatch_id"]

        assert (await copies(h))[0]["duty"] == 1
        await check_exchange(h, client, other, "one", publication)
        change = mark(h.thread, answer="desk", answer_reason=reason)
        for _ in range(2):
            result = await correct_mark(h, change)
            assert result.get("revision") == 2 and result["about_thread_ids"] == [h.thread]
        await check_exchange(h, client, other, "one", publication)
        assert await returned(h) == reason
        assert len(await copies(h)) == 1
        assert len(await query(h, "SELECT * FROM v2_thread_lead_deliveries WHERE message_id='one'")) == 1
        notice, = await query(h, "SELECT body FROM v2_outbound_notices WHERE kind='thread_lead_return'")
        assert reason in notice["body"]
        with pytest.raises(VerbError, match="thread_reply_returned"):
            await reply(h, "final")
        assert "delegated" not in await classify(h, row, own, {}, request="returned")
        await desk_answer(h, row)
        await check_exchange(h, client, other, "one", publication, SEAT_A)
        work = await rpc(h, "timeline", h.lead, thread=h.thread)
        assert not any(e["subject_id"] in {"one", publication} for e in work["entries"])
        item, = (await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z"))["messages"]
        assert item["answered_by"] == "desk" and item["returned"]["reason"] == reason
    journey_of(tmp_path, monkeypatch, body, mode)


def test_a_desk_reason_does_not_preserve_a_cleared_link(tmp_path, monkeypatch):
    async def body(h, client):
        await hand_over(h, client)
        await correct_mark(h, mark(answer="desk", answer_reason="operations"))
        assert await returned(h) == "wrong_mark"
        view = await rpc(h, "timeline", thread=h.thread)
        assert "one" not in {row["subject_id"] for row in view["entries"]}
    journey_of(tmp_path, monkeypatch, body)


@both
@pytest.mark.parametrize("passes", [False, True])
def test_corrected_mark(tmp_path, monkeypatch, acknowledged, passes):
    async def body(h, client):
        other = await opened(h, "Paper")
        second = await new_lead(h, other) if passes else None
        await held(h, client, acknowledged)
        result = await correct_mark(h, {"about_thread_ids": [other]})
        if acknowledged:
            assert result["error_code"] == "thread_duty_acknowledged"
            takeover = await correct_mark(h, mark(h.thread, answer="desk", answer_reason="operations"))
            assert takeover["error_code"] == "thread_duty_acknowledged"
            async with seat(h, SEAT_A) as desk:
                link = await desk("assistant.pending-replies", composite_stream_id=COMPOSITE_CHAT, about_id="one")
            assert link["revision"] == 1 and link["about_thread_ids"] == [h.thread]
            assert [c["thread_id"] for c in await copies(h)] == [h.thread] and await returned(h) is None
            return
        assert result.get("revision") == 2, result
        if not passes:
            assert await returned(h) == "wrong_mark"
            return
        first, moved = await copies(h)
        assert moved["thread_id"] == other and moved["duty"] == 1 and await returned(h) is None
        ended, = await query(h, "SELECT terminal_reason FROM v2_outbound_notices WHERE notice_id=?", first["notice_id"])
        assert ended["terminal_reason"] == "duty_moved"
        from sessions import VerbError
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await reply(h, "final")
        await reply(h, "final", caller=second)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("owned", ["several", "no_lead", "operations", "returned"])
def test_a_corrected_mark_hands_over_nothing_the_desk_owns(tmp_path, monkeypatch, owned):
    async def body(h, client):
        other = await opened(h, "Paper")
        row, own = await say(h, client, "one")
        await classify(h, row, own, {"several": mark(h.thread, other), "no_lead": mark(other), "returned": mark(h.thread),
                                     "operations": mark(other, answer="desk", answer_reason="operations")}[owned])
        if owned == "returned":
            await rpc(h, "thread.take-back", h.desk, message_id="one", reason="wrong_mark")
            await classify(h, row, own, {}, request="returned")
        before = await copies(h)
        second = await new_lead(h, other) if owned == "returned" else None
        target = other if second else h.thread
        assert (await correct_mark(h, mark(target))).get("revision") == 2
        assert direction(await history(client, include_thread_origins=True))["one"]["thread_id"] == target
        assert await copies(h) == before and not (await pending(h, row))["delegated"]
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body)


def test_a_landed_copy_is_withdrawn_by_notice(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        await new_lead(h, other)
        await hand_over(h, client)
        await land(h)
        await correct_mark(h, {"about_thread_ids": [other]})
        notice, = await query(h, "SELECT recipient_stream_id,body FROM v2_outbound_notices WHERE notice_id GLOB ?",
                              route.WITHDRAWN + "*")
        assert notice["recipient_stream_id"] == SEAT_B and "no longer answer" in notice["body"]
    journey_of(tmp_path, monkeypatch, body)


@both
def test_replaced_lead_keeps_the_state(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        await held(h, client, acknowledged)
        second = await new_lead(h, h.thread)
        first, moved = await copies(h)
        assert moved["lead_stream_id"] == "fixture:second" and moved["duty"] == 1
        text, = await query(h, "SELECT body FROM v2_outbound_notices WHERE notice_id=?", moved["notice_id"])
        assert ("already acknowledged" in text["body"]) is acknowledged
        shown = await rpc(h, "thread.show", thread_id=h.thread)
        assert [(item["message_id"], item["acknowledged"]) for item in shown["held"]] == [("one", acknowledged)]
        await reply(h, "final", caller=second)
    journey_of(tmp_path, monkeypatch, body)


@both
@pytest.mark.parametrize("action", ["thread.finish", "thread.park"])
def test_thread_stays_open_while_the_duty_is(tmp_path, monkeypatch, acknowledged, action):
    async def body(h, client):
        from sessions import VerbError
        await held(h, client, acknowledged)
        if action == "thread.finish":
            # The finish does not wait for the lead. The main chat has its message back at once.
            assert (await rpc(h, action, thread_id=h.thread))["state"] == "finished"
            assert await returned(h) == "thread_finished"
            return
        with pytest.raises(VerbError, match="thread_pending_reply"):
            await rpc(h, action, thread_id=h.thread)
        shown = await rpc(h, "thread.show", thread_id=h.thread)
        with pytest.raises(VerbError, match="thread_pending_reply"):
            await rpc(h, action, thread_id=h.thread, request_id="governed", expected_revision=shown["revision"],
                      reason="Done", evidence="Shipped", due_at="2030-01-01T00:00:00Z")
        await reply(h, "final")
        await rpc(h, action, thread_id=h.thread)
    journey_of(tmp_path, monkeypatch, body)


@both
@pytest.mark.parametrize("change,reason", [("strict", "strict_off"), ("publish", "mode_off"),
                                           ("closed", "thread_not_open"), ("lead", "no_lead"), ("route", "route_off")])
@pytest.mark.parametrize("case", [False, True])
def test_periodic_return(tmp_path, monkeypatch, acknowledged, change, reason, case):
    async def body(h, client):
        row = await held(h, client, acknowledged)
        if case:
            await tick(h, 301)
        assert bool(await cases(h)) is case
        assert await returned(h) is None
        if change == "publish":
            await rpc(h, "setting.set", name=thread_tags.LEAD_PUBLISH_MODE, value="post")
        elif change == "lead":
            await rpc(h, "thread.lead.clear", thread_id=h.thread)
        elif change == "route":
            await switch(h, "observe")
        elif change == "strict":
            await h.store.submit(lambda conn: (conn.execute(
                "INSERT OR REPLACE INTO kv(k,v) VALUES (?,'off')", (STRICT,)), conn.commit()))
        else:
            await h.store.submit(lambda conn: (conn.execute("""INSERT INTO v2_thread_events
                (thread_id,operation,actor,created_at) VALUES (?,'finished','fixture',?)""",
                (h.thread, thread_tags.timestamp())), conn.commit()))
        await tick(h, 302)
        assert await returned(h) == reason
        assert await h.store.submit(lambda conn: route.open_cases(conn, COMPOSITE_CHAT)) == []
        # The desk answers under the setting that returned the message.
        if not acknowledged:
            await classify(h, row, json.loads(row["route_json"])["home_thread_id"], {}, request="returned")
        await desk_answer(h, row)
    journey_of(tmp_path, monkeypatch, body)


@both
def test_leaving_on_returns_every_duty_and_keeps_answers(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        await hand_over(h, client, "done")
        await reply(h, "final", "done")
        await held(h, client, acknowledged)
        await rpc(h, "setting.set", name=thread_tags.HOME_ROUTE, value="off")
        assert await returned(h) == "route_off" and await returned(h, "done") is None
        assert len(await query(h, "SELECT 1 FROM v2_outbound_notices WHERE kind='thread_lead_return'")) == 1
        assert len(await query(h, "SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id='done'")) == 1
    journey_of(tmp_path, monkeypatch, body)


# --- cases ------------------------------------------------------------------

class Turns:
    """The presence tracker's one reading: when each seat's running turn began."""
    def __init__(self):
        self.started = {}

    def current_turn_started_ms(self, stream, generation):
        value = self.started.get(stream)
        return None if value is None else int(value * 1000)


async def tick(h, age):
    now = time.time() + age
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(route.time, "time", lambda: now)
        await return_due(h.composite)


async def cases(h):
    return {row["message_id"]: [item["cause"] for item in json.loads(row["causes_json"])]
            for row in await query(h, "SELECT * FROM v2_home_route_cases")}


async def wakes(h):
    return await query(h, "SELECT * FROM v2_outbound_notices WHERE notice_id GLOB ?", route.CASE + "*")


async def land(h, key="one", age=0):
    """The current copy's receipt, `age` seconds from now."""
    stamp = thread_tags.timestamp(thread_tags.datetime.fromtimestamp(time.time() + age, thread_tags.timezone.utc))
    def write(conn):
        with conn:
            conn.execute("""UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=(SELECT notice_id
                FROM v2_thread_lead_deliveries WHERE message_id=?)""", (stamp, key))
    await h.store.submit(write)


async def end_turn(h, started, caller=None):
    """A turn of the seat that began `started` seconds from now runs and ends."""
    seat_id = (caller or h.lead)["stream_id"]
    if not isinstance(getattr(h.composite, "turn_observer", None), Turns):
        h.composite.turn_observer = Turns()
    h.composite.turn_observer.started[seat_id] = time.time() + started
    await h.composite.bound_turn_observed(seat_id)
    h.composite.turn_observer.started.pop(seat_id)
    await h.composite.bound_turn_observed(seat_id)


@both
def test_not_landed_and_limit(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        await held(h, client, acknowledged)
        await tick(h, 290)
        assert not await cases(h)
        await tick(h, 301)
        assert await cases(h) == {"one": ["not_landed"]} and len(await wakes(h)) == 1
        await tick(h, 302)
        await land(h, age=310)
        h.composite.turn_observer = turns = Turns()
        turns.started[SEAT_B] = time.time() + 311
        await tick(h, 1801)
        # Working and an acknowledgement do not stop the limit. Nor does it wake the desk again.
        assert await cases(h) == {"one": ["not_landed", "limit"]} and len(await wakes(h)) == 1
        row = await input_row(h, "one")
        assert (await pending(h, row))["open_cases"][0]["causes"] == ["not_landed", "limit"]
        await reply(h, "final")
        assert (await pending(h, row))["open_cases"] == []
        ended, = await wakes(h)
        assert ended["terminal_reason"] == "duty_closed"
    journey_of(tmp_path, monkeypatch, body)


def test_idle_is_stopped_by_an_acknowledgement_or_the_holders_own_turn(tmp_path, monkeypatch):
    async def body(h, client):
        h.composite.turn_observer = turns = Turns()
        for key in ("early", "working", "acknowledged"):
            await hand_over(h, client, key)
            await land(h, key)
        await reply(h, "acknowledged", "acknowledged")
        turns.started[SEAT_B] = time.time() + 5
        await tick(h, 301)
        assert not await cases(h)
        turns.started[SEAT_B] = time.time() - 60  # Running before the copies landed.
        await tick(h, 301)
        assert await cases(h) == {"early": ["idle"], "working": ["idle"]}
    journey_of(tmp_path, monkeypatch, body)


@both
def test_stopped(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        await held(h, client, acknowledged)
        await end_turn(h, 1)  # The copy has not landed.
        await land(h)
        await end_turn(h, -30)
        assert not await cases(h)
        await end_turn(h, 5)
        assert await cases(h) == {"one": ["stopped"]}
        wake, = await wakes(h)
        assert wake["recipient_stream_id"] == SEAT_A and "take-back one" in wake["body"]
        # No notice reaches the operator's chat, and no late-reply line while the lead holds it.
        from assistant_lane_rulings import AssistantLaneRulings
        from types import SimpleNamespace
        before = len(await history(client))
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=None))
        await service._mark_unanswered(time.time() + 400)
        assert len(await history(client)) == before
        await rpc(h, "thread.take-back", h.desk, message_id="one", reason="lead_unreachable")
        if not acknowledged:
            await service._mark_unanswered(time.time() + 400)
            assert len(await history(client)) == before + 1
    journey_of(tmp_path, monkeypatch, body)


class Observer:
    """The presence tracker itself, fed with what a seat's pane shows."""
    def __init__(self, h):
        from working_state import WorkingStateTracker
        self.h, self.tracker = h, WorkingStateTracker()
        h.composite.turn_observer = self

    def current_turn_started_ms(self, stream, generation):
        return self.tracker.turn_started_ms(stream)

    async def show(self, at, spinner=None):
        raw = {"working": False} if spinner is None else {"working": True, "working_label": f"Working ({spinner}s)"}
        if self.tracker.observe({"stream_id": SEAT_B, "raw": raw}, int(at * 1000)):
            await self.h.composite.bound_turn_observed(SEAT_B)


async def transcript(h, text, kind="user", at=0, **record):
    """One record in the lead's own transcript, `at` seconds from now."""
    from claude_jsonl_norm import normalize_claude_jsonl_record
    host, name = SEAT_B.split(":", 1)
    stamp = thread_tags.timestamp(thread_tags.datetime.fromtimestamp(time.time() + at, thread_tags.timezone.utc))
    event, = normalize_claude_jsonl_record({
        "type": kind, "sessionId": "native", "uuid": text, "timestamp": stamp,
        "message": {"role": kind, "content": [{"type": "text", "text": text}], **record}}, host=host, session_name=name)
    return await h.store.append_session_event(SEAT_B, event, identity=text, limit=100)


async def prove_landing(h, event, key="one"):
    """The receipt of the current copy, bound to its input event as the send path binds it."""
    await land(h, key, age=2)
    def write(conn):
        with conn:
            conn.execute("""INSERT INTO v2_tell_deliveries SELECT tell_id,?,0 FROM v2_outbound_notices WHERE notice_id=(
                SELECT notice_id FROM v2_thread_lead_deliveries WHERE message_id=?)""",
                (json.dumps({"delivery": {"proof_event_id": event}}), key))
    await h.store.submit(write)


@pytest.mark.parametrize("joined", [False, True])
def test_a_turn_counts_by_its_own_input(tmp_path, monkeypatch, joined):
    """A turn that began a second before the copy landed took other input. The copy's own turn can look as early."""
    async def body(h, client):
        observer, now = Observer(h), time.time()
        await hand_over(h, client)
        if joined:
            await transcript(h, "Other work", at=-1)
        else:
            await transcript(h, "Done", "assistant", at=-1, stop_reason="end_turn")
        await prove_landing(h, await transcript(h, "The copy"))
        await observer.show(now, 1)
        assert (await saved(h, "one"))["state"] == ("waiting" if joined else "working")
        await observer.show(now + 5)
        assert await cases(h) == ({} if joined else {"one": ["stopped"]})
        await tick(h, 301)
        assert await cases(h) == ({"one": ["idle"]} if joined else {"one": ["stopped", "idle"]})
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("joined", [False, True])
def test_short_first_turn_ends_before_the_next_turn_is_idle(tmp_path, monkeypatch, joined):
    async def body(h, client):
        observer = Observer(h)
        await held(h, client, True)
        if joined:
            await transcript(h, "Other work", at=-1)
        else:
            await transcript(h, "Done", "assistant", at=-1, stop_reason="end_turn")
        await prove_landing(h, await transcript(h, "The copy"))
        now = time.time()
        await observer.show(now + 1.2, 1)
        await observer.show(now + 1.8, 0)  # Both starts are near the copy. No idle observation.
        assert await cases(h) == ({} if joined else {"one": ["stopped"]})
        assert len(await wakes(h)) == (0 if joined else 1)
        await observer.show(now + 30)
        assert await cases(h) == {"one": ["stopped"]} and len(await wakes(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("gap", [1.2, 1.8])
def test_short_preceding_turn_does_not_spend_the_wake(tmp_path, monkeypatch, gap):
    async def body(h, client):
        observer = Observer(h)
        await held(h, client, True)
        now = time.time()
        await transcript(h, "Other work", at=-gap)
        await transcript(h, "Done", "assistant", at=-0.4, stop_reason="end_turn")
        await prove_landing(h, await transcript(h, "The copy"))
        await observer.show(now - gap + 1, 1)
        await observer.show(now + 0.6, 0)
        assert not await cases(h) and not await wakes(h)
        await observer.show(now + 1.6, 1)  # The tracker needs an increasing clock before it can reset.
        await observer.show(now + 1.9, 0)
        assert await cases(h) == {"one": ["stopped"]} and len(await wakes(h)) == 1
        await observer.show(now + 30)
        assert len(await wakes(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


@both
def test_a_turn_that_runs_into_the_next_one_has_stopped(tmp_path, monkeypatch, acknowledged):
    async def body(h, client):
        observer, now = Observer(h), time.time()
        await held(h, client, acknowledged)
        await observer.show(now, 30)
        await land(h, age=5)
        await h.composite.publish_duties()
        await observer.show(now + 10, 2)  # The turn from before the copy ran into the copy's own.
        assert not await cases(h)
        await observer.show(now + 20, 12)
        assert not await cases(h)
        await observer.show(now + 25, 1)  # A queued turn began without an idle moment.
        assert await cases(h) == {"one": ["stopped"]} and len(await wakes(h)) == 1
        await observer.show(now + 30)
        assert await cases(h) == {"one": ["stopped"]} and len(await wakes(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("late", [False, True])
def test_the_turn_right_after_a_joined_one_counts(tmp_path, monkeypatch, late):
    """Only the turn that was running when the copy landed is left out, also when it was first seen after that."""
    async def body(h, client):
        observer, now = Observer(h), time.time()
        await held(h, client, True)
        if not late:
            await observer.show(now, 30)
        await transcript(h, "Other work", at=-30)
        await prove_landing(h, await transcript(h, "The copy"))
        if late:
            await observer.show(now + 1.3, 1)
            assert (await saved(h, "one"))["state"] == "acknowledged"
        begins = now + (1.8 if late else 1)
        await observer.show(begins, 0)
        assert (await saved(h, "one"))["state"] == "working" and not await cases(h)
        await observer.show(begins + 9)
        assert await cases(h) == {"one": ["stopped"]} and len(await wakes(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_a_late_end_belongs_to_its_own_turn(tmp_path, monkeypatch):
    """The end of a turn from before the copy is handled only after the copy landed and the next turn began."""
    async def body(h, client):
        observer, now = Observer(h), time.time()
        await held(h, client, True)
        await observer.show(now, 30)
        read, reached, release = h.store.read_feature, asyncio.Event(), asyncio.Event()

        async def slow(*args, **options):
            reached.set()
            await release.wait()
            return await read(*args, **options)
        with monkeypatch.context() as patch:
            patch.setattr(h.store, "read_feature", slow)
            old = asyncio.create_task(observer.show(now + 1))
            await reached.wait()
            await land(h, age=2)
            new = asyncio.create_task(observer.show(now + 5, 2))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(old, new)
        # The other listener's late report names no turn here.
        await h.ledger.proven_turn_ended(SEAT_B, h.gen[SEAT_B], now + 3, now + 9)
        assert not await cases(h) and (await saved(h, "one"))["state"] == "working"
        await observer.show(now + 9)
        assert await cases(h) == {"one": ["stopped"]} and len(await wakes(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_an_end_nobody_reported_is_found_by_the_periodic_check(tmp_path, monkeypatch):
    async def body(h, client):
        observer, now = Observer(h), time.time()
        await held(h, client, True)
        await land(h)
        await observer.show(now + 5, 3)
        row = h.sessions.get(SEAT_B)
        with monkeypatch.context() as patch:
            # An unread pane is no evidence of an end.
            patch.setattr(h.composite, "sessions", type("Rows", (), {"get": lambda self, _: {**row, "working": True}})())
            observer.tracker.drop_stream(SEAT_B)
            await route.holder_turn(h.ledger, SEAT_B)
            assert not await cases(h)
        await observer.show(now + 8, 6)
        observer.tracker.drop_stream(SEAT_B)
        await tick(h, 10)
        assert await cases(h) == {"one": ["stopped"]}
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("cause", ["stopped", "not_landed"])
def test_a_case_without_a_desk_wakes_the_next_one(tmp_path, monkeypatch, cause):
    async def body(h, client):
        await held(h, client, True)
        with monkeypatch.context() as patch:
            patch.setattr("thread_subscription._desk_recipient", lambda *_, **__: None)
            if cause == "stopped":
                await land(h)
                await end_turn(h, 5)
            else:
                await tick(h, 301)
                await land(h, age=302)  # The cause is gone before a desk is back.
            assert await cases(h) == {"one": [cause]} and not await wakes(h)
            await tick(h, 303)
            assert not await wakes(h)
        await tick(h, 304)
        wake, = await wakes(h)
        assert f"({cause})" in wake["body"] and await cases(h) == {"one": [cause]}
        await new_lead(h, h.thread)
        await tick(h, 305)
        assert await wakes(h) == [wake]
    journey_of(tmp_path, monkeypatch, body)


def test_a_nudge_leaves_the_case_open(tmp_path, monkeypatch):
    async def body(h, client):
        row = await held(h, client, False)
        await tick(h, 301)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        async with seat(h, SEAT_A) as desk:
            sent = await desk("tell", to_stream_id=SEAT_B, message="Please answer one.", tell_id="nudge")
        assert sent.get("delivery_status"), sent
        await tick(h, 302)
        assert (await pending(h, row))["open_cases"][0]["causes"] == ["not_landed"] and len(await wakes(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_moved_duty_counts_only_its_current_copy(tmp_path, monkeypatch):
    async def body(h, client):
        await held(h, client, True)
        await land(h)
        second = await new_lead(h, h.thread)
        await end_turn(h, 5)  # The replaced lead's turn.
        await end_turn(h, 5, second)  # Its copy has not landed.
        assert not await cases(h)
        await tick(h, 301)
        assert await cases(h) == {"one": ["not_landed"]}
        await land(h)
        await end_turn(h, -30, second)
        assert await cases(h) == {"one": ["not_landed"]}
        await end_turn(h, 5, second)
        assert await cases(h) == {"one": ["not_landed", "stopped"]} and len(await wakes(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_correction_restarts_landing_but_not_the_limit(tmp_path, monkeypatch):
    async def body(h, client):
        other = await opened(h, "Paper")
        await new_lead(h, other)
        await hand_over(h, client)
        def backdate(conn):
            with conn:
                old = thread_tags.timestamp(thread_tags.datetime.fromtimestamp(time.time() - 240, thread_tags.timezone.utc))
                conn.execute("UPDATE v2_home_route_marks SET admitted_at=?", (old,))
                conn.execute("UPDATE v2_home_route_copies SET sent_at=?", (old,))
        await h.store.submit(backdate)
        await correct_mark(h, {"about_thread_ids": [other]})
        await tick(h, 200)
        assert not await cases(h)
        await tick(h, 301)
        assert await cases(h) == {"one": ["not_landed"]}
        await tick(h, 1565)
        assert await cases(h) == {"one": ["not_landed", "limit"]}
    journey_of(tmp_path, monkeypatch, body)


# --- what clients get -------------------------------------------------------

def test_states_reach_the_operator_as_small_frames(tmp_path, monkeypatch):
    async def body(h, client):
        frames = []
        send = h.composite.broadcast

        async def record(frame):
            frames.append(frame)
            if send is not None:
                await send(frame)
        h.composite.broadcast = record
        h.composite.turn_observer = turns = Turns()
        duty = lambda: [f["duty"]["state"] for f in frames if f["type"] == "message.duty"]

        row, own = await say(h, client, "one")
        frames.clear()
        await classify(h, row, own, mark(h.thread))
        assert duty() == ["waiting"]
        # One origin signal per classification, as before this route.
        assert [f["type"] for f in frames].count("assistant.thread_origins.changed") == 1
        await land(h)
        turns.started[SEAT_B] = time.time() + 1
        await h.composite.bound_turn_observed(SEAT_B)
        await h.composite.bound_turn_observed(SEAT_B)
        assert duty() == ["waiting", "working"]
        await reply(h, "acknowledged")
        turns.started.clear()
        await h.composite.bound_turn_observed(SEAT_B)
        assert duty() == ["waiting", "working", "acknowledged"]
        await reply(h, "final")
        assert duty() == ["waiting", "working", "acknowledged", "answered"]
        last = [f for f in frames if f["type"] == "message.duty"][-1]
        assert last == {"type": "message.duty", "stream_id": COMPOSITE_CHAT, "message_id": "one",
                        "duty": {"thread_id": h.thread, "state": "answered", "revision": 4}}
        assert direction(await history(client, include_thread_origins=True))["one"]["duty"] == {
            "state": "answered", "revision": 4}
        finals = [f for f in frames if f["type"] == "chat.event" and f["event"]["raw"].get("response_state") == "final"]
        assert len(finals) == 1
        await hand_over(h, client, "two")
        frames.clear()
        await rpc(h, "thread.take-back", h.desk, message_id="two", reason="wrong_mark")
        assert duty() == [None]
        assert "duty" not in direction(await history(client, include_thread_origins=True))["two"]
    journey_of(tmp_path, monkeypatch, body)


def test_off_costs_nothing(tmp_path, monkeypatch):
    async def body(h, client):
        frames = []
        send = h.composite.broadcast

        async def record(frame):
            frames.append(frame["type"])
            if send is not None:
                await send(frame)
        h.composite.broadcast = record
        row, own = await say(h, client, "one")
        await classify(h, row, own, {})
        await desk_answer(h, row)
        await tick(h, 4000)
        assert "message.duty" not in frames
        assert not await saved(h, "one") and not await copies(h) and not await cases(h)
        assert "home_route_mode" not in await pending(h, row)
    journey_of(tmp_path, monkeypatch, body, "off")


def test_days_read_lists_each_copys_receipt(tmp_path, monkeypatch):
    async def body(h, client):
        await hand_over(h, client)
        await land(h)
        await end_turn(h, 5)
        view = await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z")
        item, = view["messages"]
        copy, = item["copies"]
        assert copy["host"] == SEAT_B.split(":")[0] and copy["holder"] == SEAT_B and copy["landed_at"] and copy["duty"]
        assert item["mark"]["handed_over"] and item["case"]["open"] and item["case"]["causes"][0]["cause"] == "stopped"
        await reply(h, "final")
        item, = (await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z"))["messages"]
        assert item["answered_by"] == "lead" and not item["case"]["open"]
        # Who answered stays as published, whatever the label says later.
        await correct_mark(h, {"about_thread_ids": []})
        item, = (await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z"))["messages"]
        assert item["answered_by"] == "lead" and item["mark"]["about_thread_ids"] == []
        await switch(h, "observe")
        row, own = await say(h, client, "two")
        await classify(h, row, own, mark(h.thread))
        assert "would go to the lead" in (await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z"))["text"]
    journey_of(tmp_path, monkeypatch, body)


def test_days_read_names_the_lead_of_a_grouped_final(tmp_path, monkeypatch):
    async def body(h, client):
        for key in ("one", "two"):
            await hand_over(h, client, key)
        group, = (await rpc(h, "thread.pending-replies", h.lead, thread_id=h.thread))["reply_sets"]
        assert group["members"] == ["one", "two"]
        await reply(h, "final", "one", reply_set=group["digest"])
        view = await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z")
        assert [item["answered_by"] for item in view["messages"]] == ["lead", "lead"]
    journey_of(tmp_path, monkeypatch, body)


# --- the outbox -------------------------------------------------------------

class Fenced:
    """Runs the queue's own input check on the writer, then records each paste."""
    def __init__(self, store):
        self.store, self.pasted, self.tried, self.fail = store, [], [], False

    async def deliver_outbound_notice(self, msg, **_):
        check = msg.get("_thread_work_check")
        if check:
            delivery = {"to_stream_id": msg["stream_id"],
                        "notification_answer_generation": msg["_notification_answer_generation"]}
            await self.store.submit(lambda conn: check(conn, msg["tell_id"], delivery))
        self.tried.append(msg["message"])
        if self.fail:
            raise RuntimeError("no transport")
        self.pasted.append((msg["stream_id"], msg["message"]))
        return {"delivery_status": "delivered"}


def test_copies_pass_the_input_check_until_their_duty_ends(tmp_path, monkeypatch):
    async def body(h, client):
        transport = Fenced(h.store)
        queue = OutboundNoticeQueue(h.store, transport)

        async def sent():
            transport.pasted.clear()
            await queue.drain_once(force=True)
            return [stream for stream, text in transport.pasted if "Which blue?" in text]

        await hand_over(h, client, "duty")
        row, own = await say(h, client, "told")
        await classify(h, row, own, mark(h.thread, answer="desk", answer_reason="operations"))
        assert await sent() == [SEAT_B, SEAT_B]
        assert all(copy["landed_at"] for item in (await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z"))["messages"]
                   for copy in item["copies"])
        await desk_answer(h, row)
        await hand_over(h, client, "taken")
        await rpc(h, "thread.take-back", h.desk, message_id="taken", reason="wrong_mark")
        assert await sent() == []
    journey_of(tmp_path, monkeypatch, body)


def test_a_handed_off_seat_brings_its_duty(tmp_path, monkeypatch):
    async def body(h, client):
        from test_thread_leads import seat as open_seat
        import thread_lead_delivery
        import thread_leads
        class Blobs:
            async def read_verified(self, sha, *, max_bytes):
                return b"picture"
        h.comms.blob_store = Blobs()
        key = sha256(b"picture").hexdigest()
        files = [{"key": key, "mime": "image/png", "bytes": 7}]
        await hand_over(h, client)
        row, own = await say(h, client, "told", attachments=files)
        await classify(h, row, own, mark(h.thread, answer="desk", answer_reason="operations"))
        created = await open_seat(h, "elsewhere:next")
        target = created["stream_id"], created["session_generation"]

        def move(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                thread_leads.follow_seat(conn, SEAT_B, h.gen[SEAT_B], *target)
                notice = conn.execute("""SELECT n.* FROM v2_outbound_notices n JOIN v2_home_route_copies c USING(notice_id)
                    WHERE c.message_id='told'""").fetchone()
                # Staged on the first host before an attempt that never reached the pane.
                conn.execute("""UPDATE v2_outbound_notices SET body=body||char(10)||'Files: /first/host.png',
                    metadata=json_remove(metadata,'$.attachments') WHERE notice_id=?""", (notice["notice_id"],))
                return thread_lead_delivery.may_move(conn, notice, json.loads(notice["metadata"]), h.gen[SEAT_B], *target)
        # Each seat has its own copy, so a receipt names the host that gave it.
        assert await h.store.submit(move) is False
        item = (await rpc(h, "home.routes", h.desk, since="2020-01-01T00:00:00Z"))["messages"][1]
        assert [(c["holder"], c["host"], c["ended"]) for c in item["copies"]] == [
            (SEAT_B, SEAT_B.split(":")[0], "lead_moved"), ("elsewhere:next", "elsewhere", None)]
        text, = await query(h, """SELECT * FROM v2_outbound_notices WHERE notice_id=(
            SELECT notice_id FROM v2_home_route_copies WHERE message_id='told' ORDER BY sequence DESC LIMIT 1)""")
        assert text["recipient_stream_id"] == "elsewhere:next" and "Files:" not in text["body"]
        # The queue stages the same files on the new host before it sends.
        staged, transport = [], Fenced(h.store)

        async def stage(to, sent):
            staged.append((to, [item["key"] for item in sent]))
            return ["/next/host.png"]
        transport.stage_attachments = stage
        queue = OutboundNoticeQueue(h.store, transport)
        queue.thread_ledger = h.ledger
        await queue.drain_once(force=True)
        assert staged == [("elsewhere:next", [key])]
        assert any(to == "elsewhere:next" and body.endswith("Files: /next/host.png") for to, body in transport.pasted)
        assert [(c["lead_stream_id"], c["lead_generation"]) for c in await copies(h)][-1] == target
        await reply(h, "final", caller=h.peer(stream_id=target[0], session_generation=target[1]))
    journey_of(tmp_path, monkeypatch, body)


def test_a_mark_is_accepted_and_stored_as_a_label_while_off(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "one")
        assert "delegated" not in await classify(h, row, own, mark(h.thread))
        assert await saved(h, "one") is None and not await copies(h)
        assert direction(await history(client, include_thread_origins=True))["one"]["thread_id"] == h.thread
    journey_of(tmp_path, monkeypatch, body, "off")


@pytest.mark.parametrize("points", [False, True])
def test_open_case_joins_a_digest_that_is_due_anyway(tmp_path, monkeypatch, points):
    """Beside the pointer to the threads that are due, once thread points are on."""
    async def body(h, client):
        from message_envelopes import match_message_envelope
        await rpc(h, "setting.set", name=thread_tags.STATUS_ENFORCEMENT, value="on" if points else "off")
        await hand_over(h, client)
        await tick(h, 301)
        digest = h.composite.front_desk_digest
        digest.thread_ledger, digest.mode = h.ledger, "on"
        await digest.ingress(target_stream_id=SEAT_A, body="Routine context", msg={"tell_id": "routine"}, verb="tell")
        await digest.tick()
        offer, = digest.offers.values()
        envelope = match_message_envelope(offer["body"])
        item, = envelope["open_message_cases"]
        assert (item["message_id"], item["causes"]) == ("one", ["not_landed"])
        assert ("due_threads" in envelope) == points
    journey_of(tmp_path, monkeypatch, body)


def test_label_corrected_before_the_first_pass_can_still_be_marked(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await say(h, client, "one")
        assert (await correct_mark(h, {"about_thread_ids": []}, revision=0)).get("revision") == 1
        assert (await classify(h, row, own, mark(h.thread)))["delegated"]
    journey_of(tmp_path, monkeypatch, body)


def test_waiting_messages_of_both_leads_are_read_by_their_own_receipts(tmp_path):
    from test_thread_publish_tags import run
    from test_thread_registry import configure, opened
    import thread_chat
    import thread_native

    chats = [("fixture:first", "one"), ("fixture:second", "two")]
    columns = """to_stream_id,request_id,receipt_id,state,content_kind,delivery,created_at,
        actor_trusted,actor_stream_id,meta_json) VALUES (?,?,?,?,?,'text',?,'2026-01-02',1,'operator:fixture',?)"""

    def read(conn):
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            found = [request for _, _, request, _ in thread_native.unfiled_sends(conn)]
        finally:
            conn.set_trace_callback(None)
        query = next(sql for sql in statements if "r.actor_trusted=1 AND" in sql)
        return found, [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query)]

    async def body(h):
        await configure(h)
        tid = await opened(h, "Colors")

        def seed(conn):
            key = thread_chat.DESK_CHAT + tid
            parent = conn.execute("SELECT stream_id FROM v2_threads WHERE thread_id=?", (tid,)).fetchone()[0]
            metas = []

            def receipts(*rows):
                return [(n, chats[lead][0], request, "receipt-" + request, state, state, metas[lead])
                        for n, lead, request, state in rows]

            with conn:
                for stream, generation in chats:
                    sequence = conn.execute("""INSERT INTO v2_thread_events(thread_id,operation,actor,created_at)
                        VALUES (?,'lead_set','operator:fixture','2026-01-01')""", (tid,)).lastrowid
                    conn.execute("INSERT INTO v2_thread_lead_events VALUES (?,?,?,NULL,NULL)",
                                 (sequence, stream, generation))
                    metas.append(json.dumps({"_send_lifecycle": ["birth", generation], "_registered_chat": dict(
                        stream_id=stream, generation=generation, thread_id=tid, registration=key, parent=parent,
                        assignment_sequence=sequence)}))
                # The first lead's Chat may claim receipts 2 to 6, the second lead's those after 6.
                conn.execute("INSERT INTO v2_thread_former_chats VALUES (?,?,?,?,1,6)", (tid, key, *chats[0]))
                conn.execute("INSERT INTO v2_thread_chats VALUES (?,?,?,?)", (tid, key, *chats[1]))
                conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,position)
                    VALUES ('desk_chat_started',?,?,6)""", (chats[1][0], tid))
                conn.executemany("INSERT INTO v2_send_receipts(rowid," + columns, receipts(
                    (3, 0, "both", "accepted"), (4, 0, "live", "accepted"), (5, 0, "live", "landed"),
                    (6, 1, "early", "accepted"), (7, 0, "late", "accepted"), (8, 1, "new", "accepted")))
            with closing(sqlite3.connect(conn.history_archive_path)) as archive, archive:
                archive.executemany("INSERT INTO v2_send_receipts(receipt_rowid," + columns, receipts(
                    (1, 0, "before", "accepted"), (2, 0, "archived", "accepted"), (3, 0, "both", "accepted")))

        await h.store.submit(seed)
        for name, reader, expected in (("writer", h.store.submit, ["archived", "both", "live", "new"]),
                                       ("history", h.store.read_history, ["archived", "both", "live", "new"]),
                                       ("live", h.store.read_feature, ["both", "live", "new"])):
            found, plan = await reader(read)
            assert sorted(found) == expected, name
            assert [step for step in plan if "(to_stream_id=?" in step], (name, plan)
            # Only the list of served Chats is read whole, never the receipts.
            assert {step for step in plan if "AUTOMATIC" in step or step.startswith("SCAN")} <= {
                "SCAN c", "SCAN v2_thread_former_chats"}, (name, plan)
    run(tmp_path, body)
