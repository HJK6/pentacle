"""Which messages an agent's answer settles after its thread went to another agent, or to none."""
from types import SimpleNamespace

import pytest

from sessions import VerbError
import thread_native
import thread_tags as tags
from test_assistant_composite_addressing import SEAT_B, SENDER, _run
from test_shared_answering import file_store, plus_chat
from test_thread_plus_manual import die
from test_thread_record import opened
from test_thread_registry import command

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def journey(tmp_path, monkeypatch, body):
    file_store(tmp_path, monkeypatch)

    async def run(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            await body(c)
    _run(tmp_path, run, front_desk=True)


async def ask(c, *keys, tick=True):
    for key in keys:
        assert (await c.send(key))["submission_confirmed"]
        if tick:
            await c.filing.tick()


async def leave(c, how):
    if how == "died":
        await die(c.h, c.pane, c.chat)
    if how == "cleared":
        await command(c.h, "lead.clear", c.tid)
    else:
        await command(c.h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)


async def credit(c, **args):
    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return thread_native.credit(conn, c.tid, **args)
    return await c.ledger.write(write)


def names(c, *keys):
    return {("direct_message", c.sid, key) for key in keys}


@pytest.mark.parametrize("how", ["moved", "cleared", "died"])
@pytest.mark.parametrize("count", [1, 3, 4, 6])
def test_an_answer_counts_for_the_agent_that_got_the_messages(tmp_path, monkeypatch, count, how):
    keys = ["m" + str(i) for i in range(count)]

    async def body(c):
        await ask(c, *keys)
        event = await c.final()
        await leave(c, how)
        for _ in range(2):
            await c.filing.tick()
            await c.restart()
        assert await c.states() == dict.fromkeys(keys, "filed")
        assert await c.links() == dict.fromkeys(keys, event) and not await c.blocked()
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["between", "no-proof", "progress", "after-moved", "after-cleared", "same-second",
                                  "other-thread", "came-back", "next-run"])
def test_a_doubtful_answer_leaves_every_message_open(tmp_path, monkeypatch, case):
    async def body(c):
        await ask(c, "a")
        if case == "between":
            await c.ingest("An input nobody claims", "unclaimed")
        if case == "came-back":
            await leave(c, "moved")
            await command(c.h, "lead.set", c.tid, stream=c.sid, caller=c.desk)
        await ask(c, "b")
        if case == "no-proof":
            def forget(conn):
                with conn:
                    assert conn.execute("""UPDATE v2_send_receipts SET meta_json=json_remove(meta_json,'$._input_proof')
                        WHERE request_id='b'""").rowcount
            await c.h.store.submit(forget)
        if case == "progress":
            await c.h.store.append_session_event(c.sid, dict(
                stream_id=c.sid, provider="claude", kind="ASSIST_TEXT", text="On it.", timestamp=tags.timestamp(),
                raw=dict(transport="claude-jsonl", stop_reason="tool_use")), identity="progress", limit=100)
        if case == "same-second":
            await c.final()

            def coarse(conn):
                with conn:
                    assert conn.execute("""UPDATE session_event_tail SET event_ts=substr(event_ts,1,19)||'Z'
                        WHERE json_extract(event_json,'$.text')='Answer final'""").rowcount
                    conn.execute("""UPDATE v2_thread_events SET created_at=(SELECT substr(event_ts,1,19)||'.900000Z'
                        FROM session_event_tail WHERE json_extract(event_json,'$.text')='Answer final')
                        WHERE sequence=(SELECT max(sequence) FROM v2_thread_events)""")
            await leave(c, "moved")
            await c.h.store.submit(coarse)
        else:
            await leave(c, "cleared" if case == "after-cleared" else "moved")
        if case == "other-thread":
            other = await opened(c.h, "Other work")
            await command(c.h, "lead.set", other, stream=c.sid, caller=c.desk)
            await c.h.server._on_tell(dict(to_stream_id=c.sid, from_stream_id=SENDER, _auth_context=c.h.peer(),
                                           text="Work for the other thread", tell_id="other"))
        if case == "next-run":
            def rerun(conn):
                with conn:
                    conn.execute("""UPDATE v2_send_receipts SET meta_json=json_set(meta_json,
                        '$._input_proof.proof_generation','another-run') WHERE request_id='b'""")
            await c.h.store.submit(rerun)
        if case not in ("progress", "same-second"):
            await c.final()
        for _ in range(2):
            await c.filing.tick()
        credited, unanswered = await credit(c)
        assert not credited and unanswered == names(c, "a", "b")
        assert await c.states() == dict.fromkeys("ab", "waiting") and not await c.links() and await c.blocked()
    journey(tmp_path, monkeypatch, body)


def test_credit_settles_what_the_filing_has_not_reached(tmp_path, monkeypatch):
    async def body(c):
        await ask(c, "a", "b")
        event = await c.final()
        await ask(c, "c", tick=False)
        await leave(c, "moved")
        # A message that is not filed yet is open as well. A part of a turn is no proof for that part.
        for some in ([], names(c, "a"), names(c, "c")):
            assert await credit(c, members=some) == (set(), names(c, "a", "b", "c"))
        for credited in (names(c, "a", "b"), set()):
            assert await credit(c) == (credited, names(c, "c"))
        assert await c.links() == dict.fromkeys("ab", event)
        await c.filing.tick()
        assert await c.states() == dict(a="filed", b="filed", c="waiting")
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("writer", ["same", "successor"])
def test_a_closing_lead_names_the_messages_of_its_last_answer(tmp_path, monkeypatch, writer):
    import thread_lead_publish
    import thread_registry

    async def body(c):
        await ask(c, "a", "b")
        if writer == "successor":
            await leave(c, "died")
        lead = dict(stream_id=SEAT_B, generation=c.h.gen[SEAT_B]) if writer == "successor" else {
            key: c.chat[key] for key in ("stream_id", "generation")}

        def store(conn, **fields):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                stream = c.ledger.composite_stream
                thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, c.tid)).fetchone()
                return thread_lead_publish.record(conn, stream=stream, thread=thread, writer=lead,
                                                  message="All done.", **fields)["event_id"]
        note = await c.ledger.write(lambda conn: store(conn, key="note", status=True))
        with pytest.raises(ValueError, match="thread_reply_final_invalid"):
            await credit(c, final=note, members=names(c, "a"))
        final = await c.ledger.write(lambda conn: store(conn, key="last"))
        assert await credit(c, final=final) == (set(), names(c, "a", "b"))
        for _ in range(2):  # A repeat names the same messages again and writes nothing.
            assert await credit(c, final=final, members=names(c, "a", "gone")) == (names(c, "a"), names(c, "b"))
        assert await c.links() == {"a": final}
        if writer == "same":
            await ask(c, "later")
            assert await credit(c, final=final, members=names(c, "a", "later")) == (names(c, "a"), names(c, "b", "later"))
        await c.restart()
        await c.filing.tick()
        assert (await c.states())["a"] == "filed" and await c.blocked()
    journey(tmp_path, monkeypatch, body)


async def finished(c):
    """The agent has died, and the operator deletes the thread. What it left open passes to the desk."""
    from test_thread_archive import archive, show

    await die(c.h, c.pane, c.chat)
    assert (await archive(c.client, await show(c.client, c.tid)))["state"] == "finished"


async def reply(c, key, caller=None, message="Here is the answer.", **fields):
    from test_thread_record import rpc

    return await rpc(SimpleNamespace(ledger=c.ledger), "thread.answer.v2", caller or c.desk, thread_id=c.tid, request_id="desk-" + key,
                     **{"original_request_id": key, "stream": c.sid, "state": "final", "message": message, **fields})


@pytest.mark.parametrize("then", ["finished", "reopened"])
def test_the_desk_answers_a_direct_message_that_passed_to_it(tmp_path, monkeypatch, then):
    from test_thread_answer import seat
    from test_thread_evolution import decide
    from test_thread_record import rpc

    async def body(c):
        await ask(c, "a", "b")
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await reply(c, "a")
        await finished(c)
        if then == "reopened":
            await decide(c.h, "reopen", c.tid, "again")
            await command(c.h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)
        for caller in (seat(c.h, SEAT_B), seat(c.h, SENDER)):
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await reply(c, "a", caller)
        # Only what the finish passed on, and only under its own chat.
        for wrong in (dict(original_request_id="gone"), dict(stream=SEAT_B)):
            with pytest.raises(VerbError, match="thread_lead_unverified"):
                await reply(c, "a", **wrong)
        for wrong in (dict(state="acknowledged"), dict(message=" "), dict(stream=None), dict(dispatch_id="x")):
            with pytest.raises(VerbError):
                await reply(c, "a", **wrong)
        assert await c.states() == dict.fromkeys("ab", "waiting")
        given = await reply(c, "a")
        assert given["state"] == "answered" and not given["duplicate"]
        # Exactly the named message is answered.
        assert await c.states() == dict(a="filed", b="waiting") and await c.links() == {"a": given["event_id"]}
        await c.restart()
        again = await reply(c, "a")
        assert again["duplicate"] and again["event_id"] == given["event_id"]
        with pytest.raises(VerbError, match="thread_reply_conflict"):
            await reply(c, "a", message="Something else")
        shown = await rpc(c.h, "timeline", thread=c.tid, full=True)
        assert [e["text"] for e in shown["entries"] if e["entry_kind"] == "publication"] == ["Here is the answer."]
        assert (await command(c.h, "show", c.tid))["state"] == ("open" if then == "reopened" else "finished")
        assert not c.h.inputs_at(SEAT_B)
    journey(tmp_path, monkeypatch, body)


def test_the_desk_cannot_answer_what_is_settled_or_has_no_proof(tmp_path, monkeypatch):
    async def body(c):
        await ask(c, "a", "b")
        await finished(c)

        def spoil(conn):
            with conn:
                conn.execute("UPDATE v2_thread_filing_state SET reply_state='filed' WHERE source='reply' AND subject_id='a'")
                conn.execute("""UPDATE v2_send_receipts SET meta_json=json_remove(meta_json,'$._input_proof')
                    WHERE request_id='b'""")
        await c.h.store.submit(spoil)
        for key, error in (("a", "thread_request_settled"), ("b", "thread_ledger_source_unavailable")):
            with pytest.raises(VerbError, match=error):
                await reply(c, key)
        assert not await c.links() and not await c.h.store.read_feature(lambda conn: conn.execute(
            "SELECT 1 FROM v2_assistant_composite_publications WHERE stream_id=?", ("thread:" + c.tid,)).fetchall())
    journey(tmp_path, monkeypatch, body)


async def listed(c, caller=None):
    """The messages of agents' chats that this caller may answer in the record of the thread, as `pending-replies` shows them."""
    result = await c.ledger.request("thread.pending-replies", dict(thread_id=c.tid), caller or c.desk)
    return {item["original_request_id"]: item for item in result.get("direct_messages", [])}


@pytest.mark.parametrize("gone", ["died", "cleared"])
def test_a_message_in_a_lost_agents_chat_is_listed_and_answered_before_any_finish(tmp_path, monkeypatch, gone):
    from test_thread_answer import seat

    async def body(c):
        await ask(c, "a", "b", "c")
        lead = seat(c.h, SEAT_B)
        for caller in (c.desk, lead):
            with pytest.raises(ValueError, match="thread_lead_unverified"):
                await listed(c, caller)
        if gone == "died":
            await die(c.h, c.pane, c.chat)
        else:
            await command(c.h, "lead.clear", c.tid)
        found = await listed(c)
        assert found.keys() == {"a", "b", "c"} and found["a"]["stream"] == c.sid and found["a"]["opening_words"] == "Question a"
        assert found["a"]["command"] == (
            f"agent-orch thread-ledger thread answer {c.tid} a --stream {c.sid} --message TEXT")
        given = await reply(c, "a")
        assert given["state"] == "answered" and await c.links() == {"a": given["event_id"]}
        assert (await listed(c)).keys() == {"b", "c"}
        # The new agent has them from now on, each with its own command, and the desk steps back.
        await command(c.h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await reply(c, "b")
        assert (await listed(c, lead)).keys() == {"b", "c"}
        assert (await reply(c, "b", lead))["state"] == "answered"
        with pytest.raises(VerbError, match="thread_reply_conflict"):
            await reply(c, "b", lead, message="Something else")
        assert await c.states() == dict(a="filed", b="filed", c="waiting")
        # What is still open passes to the desk with the finish, and only once.
        from test_thread_archive import archive, show

        assert (await archive(c.client, await show(c.client, c.tid)))["state"] == "finished"
        assert (await listed(c)).keys() == {"c"}
        await reply(c, "c")
        assert await c.states() == dict.fromkeys("abc", "filed") and not await c.blocked()
    journey(tmp_path, monkeypatch, body)


def test_only_messages_that_can_be_answered_come_with_a_command(tmp_path, monkeypatch):
    async def body(c):
        own = dict(token_verified=True, stream_id=c.sid, session_generation=c.chat["generation"])
        await ask(c, "done")
        await c.final()
        await ask(c, "live", "lost")
        # A living agent answers in its own chat.
        assert not await listed(c, own)
        with pytest.raises(VerbError, match="thread_reply_invalid"):
            await reply(c, "live", own)

        def forget(conn):
            with conn:
                assert conn.execute("""UPDATE v2_send_receipts SET meta_json=json_remove(meta_json,'$._input_proof')
                    WHERE request_id='lost'""").rowcount
        await c.h.store.submit(forget)
        await die(c.h, c.pane, c.chat)
        found = await listed(c)
        assert found.keys() == {"live", "lost"} and "command" in found["live"] and "command" not in found["lost"]
        for key, error in (("done", "thread_request_settled"), ("lost", "thread_ledger_source_unavailable"),
                           ("gone", "thread_request_settled")):
            with pytest.raises(VerbError, match=error):
                await reply(c, key)
        assert (await c.states()) == dict(done="filed", live="waiting", lost="waiting")
    journey(tmp_path, monkeypatch, body)


def test_an_answer_that_is_already_there_settles_before_the_desk_answers(tmp_path, monkeypatch):
    async def body(c):
        await ask(c, "a")
        event = await c.final()
        await die(c.h, c.pane, c.chat)
        # Nothing has been filed since the agent answered and died.
        with pytest.raises(VerbError, match="thread_request_settled"):
            await reply(c, "a")
        assert not await listed(c) and await c.links() == {"a": event}
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("named", [True, False])
def test_no_turn_answers_a_message_the_desk_already_has(tmp_path, monkeypatch, named):
    """A closing agent names what its last words answer. The end of that turn says nothing about the rest."""
    import thread_duties
    import thread_lead_publish
    import thread_registry

    async def body(c):
        await ask(c, "other", "close")
        final = []

        def hand_over(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                stream = c.ledger.composite_stream
                if named:
                    thread = conn.execute(thread_registry.CURRENT + " AND t.thread_id=?", (stream, c.tid)).fetchone()
                    final.append(thread_lead_publish.record(
                        conn, stream=stream, thread=thread, message="Closing. The report is still open.", key="last",
                        writer={key: c.chat[key] for key in ("stream_id", "generation")})["event_id"])
                    thread_native.credit(conn, c.tid, final=final[0], members=names(c, "close"))
                thread_duties.take(conn, stream, c.tid, thread_duties.Left(
                    thread_duties.work_id("direct_message", "other", c.sid), "Answer the message", "thread_pending_reply"),
                    c.h.composite.owed.binding(conn))
        await c.ledger.write(hand_over)
        await c.final()
        for _ in range(2):
            await c.filing.tick()
            await c.restart()
        assert await credit(c) == (set(), names(c, "other") if named else names(c, "other", "close"))
        assert await c.links() == (dict(close=final[0]) if named else {})
        # The agent's next turn answers what came after it as always.
        await ask(c, "later")
        event = await c.final("next")
        await c.filing.tick()
        assert (await c.links()).get("later") == event and (await c.states())["other"] == "waiting"
    journey(tmp_path, monkeypatch, body)
