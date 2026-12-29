"""Summaries through the real command, socket, thread input and private thread."""
import asyncio
from functools import partial
import json
import os
import sys

import pytest

import message_summaries as summaries
from retention import RetentionJob, Schema, ensure_archive
from server import ServerHooks
from store import Store
import test_send_semantics
from test_advisor_rule_forward import closed_as_revoked, input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, SENDER, _run
from test_assistant_thread_origins import history
from test_message_summaries import reference_in
from test_send_semantics import HOST, SHA
import test_thread_answer as answers
import test_thread_merge_work as merges
import test_thread_work_notice as work
from test_thread_direct import OPERATOR, direct, install_fake_launcher, install_transcript, native_event, prepare, start_args
from test_thread_leads import close
from test_thread_post_wire import grant
from test_thread_public_filing import turn
from test_thread_replies import notices, setting
from test_thread_record import rpc
from test_thread_start import clients
from thread_reply_duty import return_due

pytestmark = [pytest.mark.usefixtures("virtual_submission_clock"), pytest.mark.retired_evolution_path]
LONG = " ".join(["driver"] * 250)
CUE = "[summary-request-v1 "
SAVED = {"text": "Move the visit\nTell the driver", "revision": 1}


async def start(h):
    h.composite.thread_ledger, filing = await prepare(h)
    await setting(h, "message.summary.enabled", "on")
    h.server.hooks = ServerHooks(annotate_history=partial(summaries.annotate_history, h.store))
    return filing


def caller(h, stream):
    return {"token_verified": True, "stream_id": stream, "session_generation": h.gen[stream]}


async def save(h, reference, auth, text=SAVED["text"]):
    return await h.ledger.request(summaries.SAVE, {"reference": reference, "text": text}, auth)


async def command(h, stream, *args, stdin=None, code=0):
    tokens = h.__dict__.setdefault("tokens", {})
    if stream not in tokens:
        tokens[stream] = await grant(h, (stream, h.gen[stream]))
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"], "HOME": os.environ["HOME"],
           "AGENT_ORCH_STREAM_ID": stream, "AGENT_ORCH_STREAM_TOKEN": tokens[stream],
           "AGENT_ORCH_TOKEN": "", "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{h.server.port}", "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", "summary", *args, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate((stdin or "").encode()), 20)
    assert proc.returncode == code, (out, err)
    return out.decode()


def frames(h):
    """Record every pushed frame, still sending it."""
    sent, broadcast = [], h.server.broadcast

    async def record(frame):
        sent.append(frame)
        await broadcast(frame)
    h.server.broadcast = record
    return sent


def test_command_reaches_the_open_chat_and_its_history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h)

        async def deliver(_route):
            return {"delivery": "landed"}
        h.composite.dispatch = deliver
        h.composite.broadcast = h.server.broadcast
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            _, scoped = h.server.operator_credential_registry.issue("pentacle-mobile", scope={"stream": SEAT_B})
            async with operator(h, devices[0][1]) as client, operator(h, scoped) as other:
                assert (await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="ask", message=LONG)).get("receipt_id")
                await h.composite._run_worker()
                assert (await input_row(h, "ask"))["delivery_state"] == "landed"
                reference = f"ask@{COMPOSITE_CHAT}"
                out = await command(h, SEAT_A, reference, stdin="- Move the visit\n\n- Tell the driver\n")
                assert out == f"Saved by {SEAT_A} (revision 1)\n{SAVED['text']}\n"
                assert "Kept the summary already saved" in await command(h, SEAT_A, reference, SAVED["text"])
                assert out.partition("\n")[2] in await command(h, SEAT_A, reference, "--show")
                refused = json.loads(await command(h, SEAT_B, reference, "Mine", code=1))
                assert refused["error_code"] == "message_summary_unknown"
                shown = {e["message_id"]: e for e in await history(client)}["ask"]
                assert shown["summary"] == SAVED and shown["text"] == LONG
                received = [json.loads(frame) for frame in client.received]
                assert [f for f in received if f["type"] == "message.summary"] == [
                    {"type": "message.summary", "stream_id": COMPOSITE_CHAT, "message_id": "ask", "summary": SAVED}]
                assert not any(f["type"] == "assistant.thread_origins.changed" for f in received)
                await other.rpc("thread_ledger.thread.list")
                assert not any(json.loads(f)["type"] == "message.summary" for f in other.received)
    _run(tmp_path, journey, front_desk=True)


def test_a_thread_message_shows_its_summary_in_both_places(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        filing = await start(h)
        install_transcript(h, monkeypatch)
        args = dict(await turn(h, SEAT_B, "visit"), input=LONG)
        await h.ledger.request("thread.append.v1", args, OPERATOR)
        await filing.tick()
        (_, wire), = [row for row in h.tmux.inputs if row[0] == SEAT_B.split(":")[1]]
        assert CUE in wire and reference_in(wire) == f"visit@thread:{args['thread_id']}"
        sent = frames(h)
        # The chat that received it is not a second name for it.
        with pytest.raises(ValueError, match="message_summary_unknown"):
            await save(h, f"visit@{SEAT_B}", caller(h, SEAT_B))
        assert (await save(h, reference_in(wire), caller(h, SEAT_B)))["summary"] == SAVED
        assert sent == [{"type": "message.summary", "stream_id": stream, "message_id": "visit", "summary": SAVED}
                        for stream in ("thread:" + args["thread_id"], SEAT_B)]
        page = await h.store.fetch_session_event_tail(SEAT_B, limit=10)
        shown, = [e for e in await summaries.annotate_history(h.store, SEAT_B, page) if e["kind"] == "USER"]
        assert shown["summary"] == SAVED and shown["text"] == LONG
        entries = (await h.ledger.request("timeline", {"thread": args["thread_id"], "full": True}, OPERATOR))["entries"]
        entry, = [e for e in entries if e.get("request_id") == "visit"]
        assert entry["summary"] == SAVED and CUE not in json.dumps(entries)
        assert not (await h.ledger.request("thread.show", {"thread_id": args["thread_id"]}, OPERATOR)).get("summary")
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("stream,operator_socket,visible", [
    ("thread:thr-" + "0" * 32, True, True), ("thread:thr-" + "0" * 32, False, False),
    (SEAT_B, True, True),
])
def test_only_the_operator_gets_a_thread_frame(tmp_path, monkeypatch, stream, operator_socket, visible):
    async def journey(h):
        await start(h)
        async with clients(h, tmp_path) as ((credential, envelope), _), operator(h, envelope):
            socket = next(ws for ws, trust in h.server._connection_trust.items() if trust.credential_id == credential)
            frame = {"type": "message.summary", "stream_id": stream, "message_id": "visit", "summary": SAVED}
            projected = h.server._frame_for_client(socket if operator_socket else object(), frame["type"], frame)
            assert projected == (frame if visible else None)
    _run(tmp_path, journey, front_desk=True)


def test_a_private_thread_keeps_its_summary_private(tmp_path, monkeypatch):
    async def journey(h):
        await start(h)
        install_fake_launcher(h, monkeypatch, [])
        install_transcript(h, monkeypatch)
        view = await direct(h, "start", start_args(input=LONG))
        lead = view["lead"]
        auth = {"token_verified": True, "stream_id": lead["stream_id"], "session_generation": lead["generation"]}
        source = view["turns"][0]["input"]
        assert CUE in h.tmux.inputs[-1][1]
        sent = frames(h)
        reference = reference_in(h.tmux.inputs[-1][1])
        assert reference == f"{source['request_id']}@{lead['stream_id']}"
        await save(h, reference, auth, "Private point")
        assert sent == []
        view = await direct(h, "show", {"thread_id": view["thread_id"]})
        assert view["turns"][0]["input"]["summary"] == {"text": "Private point", "revision": 1}
        timeline = await h.ledger.request("timeline", {"thread": view["thread_id"], "full": True}, OPERATOR)
        assert "Private point" not in json.dumps(timeline)
        with pytest.raises(ValueError, match="message_summary_unknown"):
            await save(h, reference, caller(h, SEAT_B))
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["unsaved", "saved", "queued", "short", "no_final"])
def test_an_ordinary_chat_is_reminded_after_the_turn_that_read_it(tmp_path, monkeypatch, case):
    async def journey(h):
        await start(h)
        install_transcript(h, monkeypatch)
        result = await h.comms.send({"stream_id": SEAT_B, "text": "Yes" if case == "short" else LONG, "request_id": "ask",
                                     "_auth_context": {**OPERATOR, "credential_id": "fixture"}})
        assert result["submission_confirmed"]
        if case == "queued":
            def queue(conn):
                with conn:
                    conn.execute("UPDATE v2_send_receipts SET meta_json=json_remove(meta_json,'$._input_proof.proof_event_id')")
            await h.store.submit(queue)
        if case == "saved":
            await save(h, f"ask@{SEAT_B}", caller(h, SEAT_B))
        if case != "no_final":
            await native_event(h, SEAT_B, "Done", "assistant", "final")
        for _ in range(2):
            await h.ledger.proven_turn_ended(SEAT_B, h.gen[SEAT_B], None, None)
        rows = await notices(h, summaries.REMINDER)
        assert [row["recipient_stream_id"] for row in rows] == ([SEAT_B] if case == "unsaved" else [])
        assert all(reference_in(row["body"]) == reference_in(h.tmux.inputs[0][1]) == f"ask@{SEAT_B}" for row in rows)
    _run(tmp_path, journey, front_desk=True)


async def ordinary(h, stream, key, words=LONG, **extra):
    result = await h.comms.send({"stream_id": stream, "text": words, "request_id": key, **extra,
                                 "_auth_context": {**OPERATOR, "credential_id": "fixture"}})
    assert result["submission_confirmed"]


async def summaries_in(h, stream):
    page = await h.store.fetch_session_event_tail(stream, limit=10)
    return [e.get("summary") for e in await summaries.annotate_history(h.store, stream, page) if e["kind"] == "USER"]


async def deliver(h, monkeypatch, filing, kind, seat):
    """Send one long operator message with the ID "visit". Returns the text its agent got, its stream and
    the chats that show it."""
    words = f"{kind} words " * 40
    if kind in ("chat", "attachment"):
        extra = {"attachments": [{"key": SHA, "mime": "image/png"}]} if kind == "attachment" else {}
        await ordinary(h, seat, "visit", words, **extra)
        return h.tmux.inputs[-1][1], seat, [seat]
    if kind == "resend":
        for key in ("first", "visit"):
            await ordinary(h, seat, key, words, optimistic_id="bubble")
        assert h.inputs_at(seat) == 1
        return h.tmux.inputs[-1][1], seat, [seat]
    if kind == "private":
        install_fake_launcher(h, monkeypatch, [])
        lead = (await direct(h, "start", start_args(input=words)))["lead"]
        h.gen[lead["stream_id"]] = lead["generation"]
        return h.tmux.inputs[-1][1], lead["stream_id"], []
    if kind == "read":
        identity = await answers.opened(h)
        await answers.enable(h)
        sequence = await answers.bind(h, identity, seat)
        saved = await answers.save(h, identity, key="visit", text=words)
        view = await rpc(h, answers.READ, caller(h, seat), request_id="read", **answers.reference(saved, sequence))
        return view["summary_request"], f"thread:{identity}", []
    if kind == "front_desk":
        async def landed(_route):
            return {"delivery": "landed"}
        h.composite.dispatch = landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        await h.composite.accept_input({"message": words, "msg_id": "visit", "request_id": "desk-request"},
                                       operator_principal="operator:fixture")
        await h.composite._run_worker()
        row = await input_row(h, "visit")
        assert row["delivery_state"] == "landed"
        return json.loads(row["route_json"])["direct_envelope"]["wire_body"], COMPOSITE_CHAT, [COMPOSITE_CHAT]
    args = dict(await turn(h, seat, "visit"), input=words)
    h.moved = args["thread_id"]
    await h.ledger.request("thread.append.v1" if kind == "thread" else "thread.append", args, OPERATOR)
    await filing.tick()
    return h.tmux.inputs[-1][1], f"thread:{h.moved}" if kind == "thread" else seat, [seat]


@pytest.mark.parametrize("kind", ["chat", "attachment", "resend", "private", "front_desk", "thread", "append", "read"])
def test_the_reference_an_agent_is_given_saves_its_message(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        filing = await start(h)
        install_transcript(h, monkeypatch)
        text, source, _ = await deliver(h, monkeypatch, filing, kind, SEAT_A if kind == "front_desk" else SEAT_B)
        reference = reference_in(text)
        assert reference.partition("@")[2] == source
        seat = {"front_desk": SEAT_A, "private": source}.get(kind, SEAT_B)
        saved = await save(h, reference, caller(h, seat), "Point")
        assert (saved["reference"], saved["changed"]) == (reference, True)
    _run(tmp_path, journey, front_desk=True)


# Every pair of messages that can exist under one ID, also when one ID only repeats an ordinary message.
# With `lead`, the seat of the first message then takes over the thread of the second.
@pytest.mark.parametrize("first,first_seat,second,second_seat,lead", [
    ("chat", SEAT_B, "chat", SENDER, False),
    ("chat", SEAT_A, "front_desk", SEAT_A, False),
    ("chat", SEAT_B, "append", SENDER, False),
    ("chat", SEAT_B, "thread", SENDER, False),
    ("chat", SEAT_B, "thread", SENDER, True),
    ("append", SEAT_B, "front_desk", SEAT_A, False),
    ("thread", SEAT_B, "front_desk", SEAT_A, False),
    ("resend", SEAT_B, "chat", SENDER, False),
    ("resend", SEAT_A, "front_desk", SEAT_A, False),
    ("resend", SEAT_B, "append", SENDER, False),
    ("resend", SEAT_B, "thread", SENDER, False),
    ("resend", SEAT_B, "thread", SENDER, True),
    ("resend", SEAT_B, "resend", SENDER, False),
])
def test_two_messages_under_one_id_keep_their_own_summaries(tmp_path, monkeypatch, first, first_seat, second, second_seat, lead):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        filing = await start(h)
        install_transcript(h, monkeypatch)
        sources = [await deliver(h, monkeypatch, filing, first, first_seat),
                   await deliver(h, monkeypatch, filing, second, second_seat)]
        if lead:
            await h.ledger.request("thread.lead.set", {"thread_id": h.moved, "stream": first_seat}, OPERATOR)
        sent = frames(h)
        # The second message goes first, while the other one has no summary to protect it.
        async with clients(h, tmp_path):
            for (text, _, _), seat, point in ((sources[1], first_seat if lead else second_seat, "Second"),
                                              (sources[0], first_seat, "First")):
                assert "revision 1" in await command(h, seat, reference_in(text), point)
        assert [frame for frame in sent if frame["type"] == summaries.FRAME] == [
            {"type": summaries.FRAME, "stream_id": stream, "message_id": reference_in(text).partition("@")[0],
             "summary": {"text": point, "revision": 1}}
            for (text, source, chats), point in ((sources[1], "Second"), (sources[0], "First"))
            for stream in dict.fromkeys((source, *chats))]
        for (_, _, chats), point in zip(sources, ("First", "Second")):
            for chat in chats:
                assert await summaries_in(h, chat) == [{"text": point, "revision": 1}]
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("first,repeat", [("on", "on"), ("on", "off"), ("off", "on")])
def test_only_the_delivered_send_of_a_repeated_message_can_be_summarized(tmp_path, monkeypatch, first, repeat):
    async def journey(h):
        await start(h)
        install_transcript(h, monkeypatch)
        for key, enabled in (("first", first), ("repeat", repeat)):
            await setting(h, "message.summary.enabled", enabled)
            await ordinary(h, SEAT_B, key, optimistic_id="bubble")
        await setting(h, "message.summary.enabled", "on")
        assert h.inputs_at(SEAT_B) == 1
        refused = ["repeat"] if first == "on" else ["repeat", "first"]
        for key in refused:
            for action, extra in ((summaries.SAVE, {"text": "Point"}), (summaries.SHOW, {})):
                with pytest.raises(ValueError, match="message_summary_unknown"):
                    await h.ledger.request(action, {"reference": f"{key}@{SEAT_B}", **extra}, caller(h, SEAT_B))
        if first == "on":
            assert (await save(h, f"first@{SEAT_B}", caller(h, SEAT_B)))["changed"]
        assert await summaries_in(h, SEAT_B) == [SAVED if first == "on" else None]
    _run(tmp_path, journey, front_desk=True)


def test_a_summary_outlives_its_archived_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "archived.db")))

    async def journey(h):
        await start(h)
        install_transcript(h, monkeypatch)
        await ordinary(h, SEAT_B, "ask")
        await save(h, f"ask@{SEAT_B}", caller(h, SEAT_B))
        await close(h, caller(h, SEAT_B))
        await h.ledger.write(lambda conn: ensure_archive(conn.history_archive_path, Schema(conn)))
        assert (await RetentionJob(h.store).run_pass()).sessions_moved >= 1
        saved = await h.store.read_feature(lambda conn: summaries._live(conn, f"ask@{SEAT_B}")["text"])
        assert saved == SAVED["text"]
    _run(tmp_path, journey, front_desk=True)


def test_a_split_message_belongs_to_its_assigned_lead(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(work, "BODY", LONG)

    async def journey(h):
        await merges.setup(h, lead=None)
        await setting(h, "message.summary.enabled", "on")
        target = await merges.opened(h, "Destination")
        await rpc(h, "thread.lead.set", thread_id=target, stream=SEAT_B)
        await merges.combine(h, target, "join")
        plan = await merges.split(h, target, "split", caller(h, SEAT_A))
        plan["work_tags"][0]["thread_id"] = target
        await rpc(h, "thread.merge.undo", caller(h, SEAT_A), **plan)
        await merges.bind(h, SENDER)
        with pytest.raises(ValueError, match="message_summary_unknown"):
            await save(h, f"first@thread:{h.thread}", caller(h, SENDER))
        assert (await save(h, f"first@thread:{h.thread}", caller(h, SEAT_B)))["changed"]
    _run(tmp_path, journey, front_desk=True)


def test_a_lead_reads_the_message_when_the_summary_lookup_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h)
        install_transcript(h, monkeypatch)
        identity = await answers.opened(h)
        await answers.enable(h)
        sequence = await answers.bind(h, identity)
        saved = await answers.save(h, identity, key="visit", text=LONG)
        lead, reference = caller(h, SEAT_B), answers.reference(saved, sequence)
        assert "summary_request" in await rpc(h, answers.READ, lead, request_id="before", **reference)
        await h.store.submit(lambda conn: conn.execute("DROP TABLE v2_message_summaries"))
        view = await rpc(h, answers.READ, lead, request_id="after", **reference)
        assert view["input"] == LONG and "summary_request" not in view
        await rpc(h, answers.ANSWER, lead, request_id="answer", **answers.answer(saved, sequence))
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["unsaved", "saved", "short", "off"])
def test_a_message_read_by_reference_asks_and_reminds_its_lead(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h)
        await setting(h, "message.summary.enabled", "off" if case == "off" else "on")
        install_transcript(h, monkeypatch)
        identity = await answers.opened(h)
        await answers.enable(h)
        sequence = await answers.bind(h, identity)
        saved = await answers.save(h, identity, key="visit", text="Yes" if case == "short" else LONG)
        await return_due(h.composite)
        await work.drain(h)
        assert CUE not in str(await work.notices(h))
        lead, reference = caller(h, SEAT_B), answers.reference(saved, sequence)
        view = await rpc(h, answers.READ, lead, request_id="read", **reference)
        assert ("summary_request" in view) is (case in ("unsaved", "saved"))
        if "summary_request" in view:
            assert reference_in(view["summary_request"]) == f"visit@thread:{identity}"
        assert CUE not in json.dumps(view["entries"])
        sent = frames(h)
        if case == "saved":
            await save(h, reference_in(view["summary_request"]), lead)
            assert [f["stream_id"] for f in sent if f["type"] == summaries.FRAME] == ["thread:" + identity]
            assert "summary_request" not in await rpc(h, answers.READ, lead, request_id="again", **reference)
        await rpc(h, answers.ANSWER, lead, request_id="answer", **answers.answer(saved, sequence))
        await native_event(h, SEAT_B, "Done", "assistant", "final")
        for _ in range(2):
            await h.ledger.proven_turn_ended(SEAT_B, h.gen[SEAT_B], None, None)
        rows = await notices(h, summaries.REMINDER)
        assert [row["recipient_stream_id"] for row in rows] == ([SEAT_B] if case == "unsaved" else [])
        assert all(reference_in(row["body"]) == reference_in(view["summary_request"]) for row in rows)
    _run(tmp_path, journey, front_desk=True)


def test_a_thread_message_without_a_lead_asks_and_reminds_nobody(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h)
        install_transcript(h, monkeypatch)
        identity = await answers.opened(h)
        await answers.enable(h)
        await answers.save(h, identity, key="visit", text=LONG)
        await return_due(h.composite)
        await work.drain(h)
        notice, = await work.notices(h)
        assert notice["recipient_stream_id"] == SEAT_A and notice["delivered_at"] and CUE not in notice["body"]
        await native_event(h, SEAT_A, "Done", "assistant", "final")
        await h.ledger.proven_turn_ended(SEAT_A, h.gen[SEAT_A], None, None)
        assert not await notices(h, summaries.REMINDER)
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("saved_late", [False, True])
def test_a_summary_saved_just_before_the_paste_stops_the_reminder(tmp_path, monkeypatch, saved_late):
    async def journey(h):
        await start(h)
        install_transcript(h, monkeypatch)
        await ordinary(h, SEAT_B, "ask")
        await native_event(h, SEAT_B, "Done", "assistant", "final")
        await h.ledger.proven_turn_ended(SEAT_B, h.gen[SEAT_B], None, None)
        queue, deliver = work.queue(h), h.comms.deliver_outbound_notice
        summaries.register(queue, h.ledger, h.sessions)

        async def between(*args, **kwargs):
            if saved_late:
                await save(h, f"ask@{SEAT_B}", caller(h, SEAT_B))
            return await deliver(*args, **kwargs)
        monkeypatch.setattr(h.comms, "deliver_outbound_notice", between)
        await queue.drain_once(kinds={summaries.REMINDER}, force=True)
        notice, = await notices(h, summaries.REMINDER)
        assert len(h.tmux.inputs) == (1 if saved_late else 2)
        assert (bool(notice["delivered_at"]), notice["terminal_reason"]) == (
            (False, summaries.STALE) if saved_late else (True, None))
    _run(tmp_path, journey, front_desk=True)


def test_a_summary_never_shortens_the_message_in_a_page(tmp_path, monkeypatch):
    async def journey(h):
        await start(h)
        install_transcript(h, monkeypatch)
        words = "x" * 200_000
        await ordinary(h, SEAT_B, "long", words)
        await save(h, f"long@{SEAT_B}", caller(h, SEAT_B), "\U0001f600" * 190_000)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as client:
            page = await client.rpc("request_stream_events", stream_id=SEAT_B, limit=10)
            shown, = [e for e in page["events"] if e["kind"] == "USER"]
            assert shown["text"] == words and "summary" not in shown
            await save(h, f"long@{SEAT_B}", caller(h, SEAT_B), "One point")
            page = await client.rpc("request_stream_events", stream_id=SEAT_B, limit=10)
            shown, = [e for e in page["events"] if e["kind"] == "USER"]
            assert shown["text"] == words and shown["summary"] == {"text": "One point", "revision": 2}
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["current", "before_fanout", "queued"])
def test_connected_thread_summary_reader_must_still_be_registered(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h)
        async with clients(h, tmp_path) as ((credential, envelope), _), operator(h, envelope) as client:
            server = h.server
            ws = next(s for s, trust in server._connection_trust.items() if trust.credential_id == credential)
            queued = []
            enqueue = server._enqueue

            def record(socket, kind, encoded):
                if socket is ws and kind == summaries.FRAME:
                    queued.append(json.loads(encoded))
                return enqueue(socket, kind, encoded)

            monkeypatch.setattr(server, "_enqueue", record)
            frame = {"type": summaries.FRAME, "stream_id": "thread:thr-" + "0" * 32,
                     "message_id": "visit", "summary": SAVED}
            async with server._client_send_locks[ws]:
                if case == "before_fanout":
                    server.operator_credential_registry.revoke(credential)
                await server.broadcast(frame)
                if case == "queued":
                    server.operator_credential_registry.revoke(credential)
            assert queued == ([] if case == "before_fanout" else [frame])
            # Ordinary chat frames follow the chat subscription, also on this connection. A revoked one gets neither.
            ordinary = {**frame, "stream_id": COMPOSITE_CHAT}
            await server.broadcast(ordinary)
            if case != "current":
                assert await closed_as_revoked(client) == []
                return
            received = []
            async with asyncio.timeout(3):
                while True:
                    item = await client.recv()
                    if item["type"] == summaries.FRAME:
                        received.append(item)
                        if item == ordinary:
                            break
            assert received == [frame, ordinary]
    _run(tmp_path, journey, front_desk=True)
