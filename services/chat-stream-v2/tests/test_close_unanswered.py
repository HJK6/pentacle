"""A chat with an unanswered operator message is not closed without force."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import json
import signal
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
import uuid

import pytest
from websockets.sync.client import connect

from _shared import operator_auth
from claude_jsonl_norm import normalize_claude_jsonl_records
from codex_rollout_norm import normalize_codex_rollout_records
from cursor_stream_norm import normalize_cursor_stream_records
from ingest import append_ingested_event
import retention
from sessions import VerbError
from tests.soak import restart_matrix as rm
from tests.test_close_defer_and_attribution import (HOST, IdleTmux, WorkingTmux, _build, _child_close, _operator,
                                                    _parent_env, _PeerHosts, _StateTmux)

SID, BOSS = f"{HOST}:chat", f"{HOST}:boss"
START = datetime.now(timezone.utc) + timedelta(seconds=2)


class Chat:
    """One seat with a parent, over the real store, ingest and close code; only the pane is fake."""

    def __init__(self, provider, tmux):
        self.provider, self.tmux, self.step = provider, tmux, 0

    async def open(self, path=":memory:"):
        self.store, self.sessions, self.server = await _build(self.tmux, "chat", path)
        await self.store.open_session(HOST, "boss", visibility="hidden")
        await self.store.update_session(HOST, "chat", provider=self.provider, parent_stream_id=BOSS)
        await self.sessions.refresh()

    def stamp(self):
        self.step += 1
        return (START + timedelta(seconds=self.step)).isoformat().replace("+00:00", "Z")

    async def receipt(self, request, text="Which one?", *, state="landed", actor="operator:phone", anchored=True):
        landed, row = state == "landed", await self.store.fetch_session(HOST, "chat")
        newest = await self.store.submit(lambda conn: conn.execute("SELECT max(event_id) FROM session_event_tail").fetchone()[0])
        proof = {"to_stream_id": SID, "proof_generation": row["session_generation"], "proof_watermark": newest or 0,
                 "proof_session_created_at": row["created_at"], "proof_watermark_state": "reachable", "wire_text": text}
        await self.store.append_send_receipt(
            to_stream_id=SID, request_id=request, receipt_id="receipt-" + request, state=state, wire_text=text,
            display_text=text, attachments=[], delivery=state, submission_confirmed=landed, optimistic_id=None,
            created_at=datetime.now(timezone.utc).isoformat(), from_stream_id=None, actor_stream_id=actor, actor_trusted=True,
            meta_json=json.dumps({"_input_proof": proof} if anchored else {}))

    async def read(self, request, text="Which one?", *, shape="message", transcript="t1"):
        stamp, uid = self.stamp(), str(uuid.uuid4())
        if self.provider == "codex":
            records = normalize_codex_rollout_records([{"timestamp": stamp, "type": "response_item", "payload": {
                "type": "message", "role": "user", "id": uid, "content": [{"type": "input_text", "text": text}]}}],
                host=HOST, session_name="chat", session_id=transcript)
        else:
            body = ({"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": text}}
                    if shape == "queued" else {"type": "user", "message": {"role": "user", "content": text}})
            records = normalize_claude_jsonl_records([{**body, "uuid": uid, "sessionId": transcript, "timestamp": stamp}],
                                                     host=HOST, session_name="chat")
        event, = records
        await self.ingest({**event, "request_id": request, "receipt_id": "receipt-" + request})

    async def says(self, *, final=True, transcript="t1", side=False):
        stamp, uid = self.stamp(), str(uuid.uuid4())
        if self.provider == "codex":
            records = normalize_codex_rollout_records([{"timestamp": stamp, "type": "response_item", "payload": {
                "type": "message", "role": "assistant", "id": uid, "phase": "final_answer" if final else "commentary",
                "content": [{"type": "output_text", "text": "This one."}]}}],
                host=HOST, session_name="chat", session_id=transcript)
        else:
            records = normalize_claude_jsonl_records([{
                "type": "assistant", "uuid": uid, "sessionId": transcript, "timestamp": stamp, "isSidechain": side,
                "message": {"id": uid, "role": "assistant", "stop_reason": "end_turn" if final else "tool_use",
                            "content": [{"type": "text", "text": "This one."}]}}], host=HOST, session_name="chat")
        for event in records:
            await self.ingest(event)

    async def cursor(self, *records, request=None, transcript="t1"):
        """Cursor records as its REPL writes them; a prompt belongs to `request`."""
        lines = []
        for record in records:
            self.step += 1
            lines.append((self.step, {**record, "pentacle_at": self.stamp()}))
        for event in normalize_cursor_stream_records(lines, host=HOST, session_name="chat", session_id=transcript):
            stamp = {"request_id": request, "receipt_id": f"receipt-{request}"} if event["kind"] == "USER" else {}
            await self.ingest({**event, **stamp})

    async def ingest(self, event):
        async def discard(_frame):
            pass
        await append_ingested_event(self.store, discard, event, recent_limit=100)

    async def close(self, by=BOSS, **fields):
        auth = _operator() if by == "operator" else {"token_verified": True, "stream_id": by}
        if by == SID:
            auth["session_generation"] = (await self.store.fetch_session(HOST, "chat"))["session_generation"]
        return await self.server._on_close({"stream_id": SID, "_auth_context": auth, "request_id": str(uuid.uuid4()), **fields})

    async def is_open(self):
        return (await self.store.fetch_session(HOST, "chat"))["status"] == "open"

    async def audits(self):
        return await self.store.submit(lambda c: [tuple(r) for r in c.execute(
            "SELECT disposition,actor_kind,reason FROM v2_close_audit WHERE stream_id=? ORDER BY rowid", (SID,))])


def exercise(body, *, provider="claude", tmux=None, path=":memory:"):
    async def go():
        chat = Chat(provider, tmux or IdleTmux())
        await chat.open(path)
        try:
            await body(chat)
        finally:
            chat.store.stop()
    asyncio.run(go())


async def refused(chat, **fields):
    with pytest.raises(VerbError) as raised:
        await chat.close(**fields)
    assert raised.value.code == "operator_waiting" and await chat.is_open() and chat.tmux.kills == 0
    return str(raised.value)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_parent_close_waits_for_the_final_answer(provider):
    async def body(chat):
        await chat.receipt("q", "Which   of the two\nplans should I read before the meeting with the bank tomorrow?")
        message = await refused(chat)
        assert "\n" not in message and '("Which of the two plans should I read before the meeting with…")' in message
        assert message.endswith("Let the agent answer it first. To close it anyway, repeat the close with --force.")
        await chat.read("q")
        await refused(chat)
        await chat.says(final=False)
        await refused(chat)
        disposition, actor, reason = (await chat.audits())[-1]
        assert (disposition, actor) == ("fenced", "parent") and reason.startswith("operator_waiting: q")
        assert "plans" not in reason
        await chat.says()
        assert (await chat.close())["type"] == "close.ok" and not await chat.is_open()
    exercise(body, provider=provider)


@pytest.mark.parametrize("case, waits", [
    ("only a peer wrote", False), ("not delivered", False), ("accepted, then not delivered", False),
    ("older one not delivered", True), ("slash command", False), ("slash command after a question", True),
    ("read from the queue, then answered", False), ("read from the queue, no answer", True),
    ("in the queue, not read", True), ("two messages, one answer", False), ("second message after the answer", True),
    ("answered in another transcript", True), ("answered by a side agent", True), ("answer before the message", True),
])
def test_which_messages_wait(case, waits):
    async def body(chat):
        if case == "only a peer wrote":
            await chat.receipt("q", actor=f"{HOST}:peer")
        elif case == "not delivered":
            await chat.receipt("q", state="not_landed")
        elif case == "accepted, then not delivered":
            await chat.receipt("q", state="accepted")
            await chat.receipt("q", state="not_landed")
        elif case == "older one not delivered":
            await chat.receipt("q")
            await chat.read("q")
            await chat.receipt("later", state="not_landed")
        elif case.startswith("slash command"):
            if case.endswith("question"):
                await chat.receipt("q")
                await chat.read("q")
            await chat.receipt("command", "/compact")
        elif "queue" in case:
            await chat.receipt("q")
            if not case.startswith("in the queue"):
                await chat.read("q", shape="queued")
            if case.endswith("then answered"):
                await chat.says()
        elif case == "two messages, one answer":
            for request in ("one", "two"):
                await chat.receipt(request)
                await chat.read(request)
            await chat.says()
        elif case == "second message after the answer":
            for request in ("one", "two"):
                await chat.receipt(request)
                await chat.read(request)
                if request == "one":
                    await chat.says()
        elif case == "answer before the message":
            await chat.says()
            await chat.receipt("q")
            await chat.read("q")
        else:
            await chat.receipt("q")
            await chat.read("q")
            await chat.says(transcript="t2") if "transcript" in case else await chat.says(side=True)
        if waits:
            await refused(chat)
        else:
            assert (await chat.close())["type"] == "close.ok"
    exercise(body)


def _said(kind, text="Which one?", **fields):
    return {"type": kind, "message": {"role": kind, "content": [{"type": "text", "text": text}]}, **fields}


PROMPT, ANSWER = _said("user"), _said("assistant", "This one.")
FLUSH = _said("assistant", "This one.", model_call_id="c", timestamp_ms=1)
DONE = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1505}


def _repl(event, **fields):
    return {"type": "pentacle_repl", "event": event, **fields}


def test_cursor_replay_cannot_answer_a_later_question(tmp_path):
    """Upgrade with question two open. The old service stored no success summaries."""
    from main import assemble_server, assemble_sessions
    from store import Store

    path = str(tmp_path / "chat.db")
    transcript = [(3, PROMPT), (4, FLUSH), (5, ANSWER), (6, DONE), (7, _said("user", "And then?"))]

    async def body(chat):
        async def ingest(lines):
            events = normalize_cursor_stream_records(lines, host=HOST, session_name="chat", session_id="t1")
            for event in events:
                await chat.ingest(event)

        # Seed exactly the rows persisted by the previous normalizer. The
        # repeated assistant text is a duplicate of the flush on line 4.
        await chat.receipt("first")
        await ingest(transcript[:3])
        await chat.receipt("second", "And then?")
        await ingest(transcript[4:])
        before = await chat.store.fetch_session_event_tail(SID, limit=10)
        assert [row["kind"] for row in before] == ["USER", "ASSIST_TEXT", "USER"]
        assert before[-1]["request_id"] == "second"
        await refused(chat)

        # Restart without reopening the seat or changing its generation.
        chat.store.stop()
        chat.store = Store(path)
        chat.store.start()
        chat.sessions = assemble_sessions(chat.store, tmux=chat.tmux, local_host=HOST)
        chat.server = assemble_server(store=chat.store, sessions=chat.sessions, local_host=HOST)
        await chat.sessions.refresh()
        await ingest(transcript)
        await refused(chat)
        assert await chat.store.fetch_session_event_tail(SID, limit=10) == before

        # The old pane's writer stamps nothing, so its answer and result prove no ended turn. Its exit does.
        await ingest([(8, _said("assistant", "Next.")), (9, DONE)])
        await refused(chat)
        await ingest([(10, _repl("exit"))])
        assert (await chat.close())["type"] == "close.ok"

    exercise(body, provider="cursor", path=path)


@pytest.mark.parametrize("ending", [
    [ANSWER, DONE], [FLUSH, ANSWER, DONE], [_repl("turn_failed", stderr_class="other")],
    [_repl("turn_failed", stderr_class="ActionRequiredError")], [_repl("interrupted")], [_repl("identity_mismatch")], [_repl("exit")],
], ids=["answer", "answer repeats the last flush", "failed", "refused", "stopped", "wrong chat", "exit"])
def test_cursor_turn_end_settles_the_message(ending):
    async def body(chat):
        await chat.receipt("q")
        await refused(chat)
        await chat.cursor(PROMPT, request="q")
        await refused(chat)
        await chat.cursor(*ending)
        assert (await chat.close())["type"] == "close.ok" and not await chat.is_open()
    exercise(body, provider="cursor")


@pytest.mark.parametrize("case", ["in the queue", "being answered", "text before a tool", "ended before the message",
                                  "ended in another transcript"])
def test_cursor_turn_that_has_not_ended_keeps_the_message_waiting(case):
    async def body(chat):
        await chat.receipt("one")
        await chat.cursor(PROMPT, request="one")
        if case == "ended in another transcript":
            await chat.cursor(ANSWER, DONE, transcript="t2")
        elif case == "text before a tool":
            await chat.cursor(FLUSH)
        else:
            if case == "in the queue":
                await chat.receipt("two")
            await chat.cursor(ANSWER, DONE)
            if case != "in the queue":
                await chat.receipt("two")
                await chat.cursor(PROMPT, request="two")
            if case == "being answered":
                await chat.cursor(_said("assistant", "This", timestamp_ms=1), FLUSH)
        await refused(chat)
    exercise(body, provider="cursor")


@pytest.mark.parametrize("case", ["same life", "earlier life", "another provider's row"])
def test_cursor_turn_refused_after_a_mismatch_keeps_nothing_open(case):
    """The REPL takes no message after a mismatch, so none can get an input record any more."""
    async def body(chat):
        await chat.receipt("q")
        await chat.cursor(PROMPT, _repl("identity_mismatch"), request="q")
        if case != "same life":
            change = ("session_created_at='2026-01-01T00:00:00Z'" if case == "earlier life"
                      else "event_json=json_set(event_json,'$.raw.transport','claude-jsonl')")
            await chat.store.submit(lambda conn: (conn.execute(f"UPDATE session_event_tail SET {change}"), conn.commit()))
        await chat.receipt("late", state="accepted")
        if case == "same life":
            assert (await chat.close())["type"] == "close.ok"
        else:
            await refused(chat)
    exercise(body, provider="cursor")


@pytest.mark.parametrize("subtype", ["turn-summary", "turn_failed", "interrupted", "identity_mismatch", "exit"])
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_cursor_turn_end_of_another_provider_settles_nothing(provider, subtype):
    async def body(chat):
        await chat.receipt("q")
        await chat.read("q")
        await chat.ingest({"host": HOST, "provider": provider, "session_name": "chat", "session_id": "t1", "stream_id": SID,
                           "timestamp": chat.stamp(), "kind": "SYSTEM", "text": "Worked for 1s", "raw": {
                               "transport": "claude-jsonl" if provider == "claude" else "codex-rollout", "subtype": subtype,
                               "source_session_identity": "t1"}})
        await refused(chat)
        await chat.says()
        assert (await chat.close())["type"] == "close.ok"
    exercise(body, provider=provider)


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("archived", ["nothing", "older events", "the message", "all of it"])
def test_a_store_with_an_archive_gives_the_same_answer(tmp_path, archived, answered):
    """The live store: a file paired with its archive, which holds an open chat's oldest events."""
    async def body(chat):
        await chat.says()
        await chat.receipt("q")
        await chat.read("q")
        if answered:
            await chat.says()
        for _ in range(4):
            await chat.says(final=False)
        keep = {"nothing": 100, "older events": 5 + answered, "the message": 4 + answered, "all of it": 2}[archived]
        done = await retention.RetentionJob(chat.store, retention.RetentionConfig(tail_keep=keep)).run_pass()
        assert bool(done.events_tail_moved) == (archived != "nothing")
        if answered:
            assert (await chat.close())["type"] == "close.ok"
        else:
            await refused(chat)
    exercise(body, path=str(tmp_path / "sessions.db"))


@pytest.mark.parametrize("answered", [True, False])
def test_an_old_event_that_retention_keeps_hot_hides_nothing(tmp_path, answered):
    """An event that collides with an archived one stays hot while newer events move."""
    async def body(chat):
        await chat.says()
        retained = await chat.store.submit(lambda conn: conn.execute("SELECT max(event_id) FROM session_event_tail").fetchone()[0])
        job = retention.RetentionJob(chat.store, retention.RetentionConfig(tail_keep=2))
        await job.run_pass()

        def collide(conn):
            with sqlite3.connect(conn.history_archive_path) as archive:
                row = dict(conn.execute("SELECT * FROM session_event_tail WHERE event_id=?", (retained,)).fetchone(), event_json="{}")
                archive.execute(f"INSERT INTO session_event_tail({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        await chat.store.submit(collide)
        await chat.receipt("q")
        await chat.read("q")
        if answered:
            await chat.says()
        for _ in range(4):
            await chat.says(final=False)
        await job.run_pass()
        hot = await chat.store.submit(lambda conn: [row[0] for row in conn.execute(
            "SELECT event_id FROM session_event_tail ORDER BY event_id")])
        assert hot[0] == retained and len(hot) == 3
        if answered:
            assert (await chat.close())["type"] == "close.ok"
        else:
            await refused(chat)
    exercise(body, path=str(tmp_path / "sessions.db"))


@pytest.mark.parametrize("anchored", [True, False], ids=["anchor", "no anchor"])
def test_a_clock_set_back_hides_no_archived_answer(tmp_path, anchored):
    async def body(chat):
        await chat.says()
        await chat.receipt("q", anchored=anchored)
        await chat.read("q")
        await refused(chat)
        await chat.says()
        for _ in range(4):
            await chat.says(final=False)
        await retention.RetentionJob(chat.store, retention.RetentionConfig(tail_keep=2)).run_pass()
        # Later events carry an earlier time than the message.
        await chat.store.submit(lambda conn: (
            conn.execute("UPDATE session_event_tail SET recorded_at=recorded_at-3600"), conn.commit()))
        assert (await chat.close())["type"] == "close.ok"
    exercise(body, path=str(tmp_path / "sessions.db"))


def test_the_check_parses_only_events_after_the_message():
    async def body(chat):
        await chat.says()
        await chat.store.submit(lambda conn: conn.execute("UPDATE session_event_tail SET event_json='not json'"))
        await chat.receipt("q")
        assert "Which one?" in await refused(chat)
        await chat.read("q")
        await chat.says()
        assert (await chat.close())["type"] == "close.ok"
    exercise(body)


def test_force_and_the_operators_own_close_are_not_asked():
    for fields in ({"force": True}, {"by": "operator"}):
        async def body(chat):
            await chat.receipt("q")
            assert (await chat.close(**fields))["type"] == "close.ok" and not await chat.is_open()
        exercise(body)


def test_a_seat_that_closes_itself_closes_after_the_answer():
    async def body(chat):
        await chat.receipt("q")
        await chat.read("q")
        reply = await chat.close(by=SID)
        assert reply["type"] == "close.deferred" and reply["intent_saved"] and "no final answer" in reply["reason"]
        await chat.server._retry_stream_self_close(SID)
        assert await chat.is_open()
        await chat.says()
        await chat.server._retry_stream_self_close(SID)
        assert not await chat.is_open()
    exercise(body)


def test_the_sweep_spares_the_seat_and_audits_a_message_once():
    async def body(chat):
        await chat.receipt("q")
        generation = (await chat.store.fetch_session(HOST, "chat"))["session_generation"]

        async def sweep():
            return await chat.sessions.close(HOST, "chat", "self_close_backlog_sweep", expected_generation=generation,
                                             requires_hidden=True, defer_if_working=True, requires_idle=True,
                                             operator_guard=True, attribution={"closed_by": "self_close_sweep"})
        for _ in range(3):
            assert (await sweep())["fence_cause"] == "operator_waiting"
        assert len(await chat.audits()) == 1
        await chat.read("q")
        await chat.says()
        assert (await sweep())["closed"]
    exercise(body)


def test_a_failed_check_refuses_and_a_working_seat_keeps_its_own_reason(monkeypatch):
    async def unreadable(chat):
        async def fails(_stream, _generation):
            raise TimeoutError("feature reader busy")
        chat.sessions.hooks.operator_waiting = fails
        assert "Could not check" in await refused(chat)
    exercise(unreadable)

    async def working(chat):
        await chat.receipt("q")
        with pytest.raises(VerbError) as raised:
            await chat.close()
        assert raised.value.code == "session_working"
    exercise(working, tmux=WorkingTmux())


@pytest.mark.parametrize("peer", [False, True], ids=["local", "peer"])
@pytest.mark.parametrize("pane", ["alive", "gone"])
def test_a_live_seat_is_kept_on_any_host_and_a_dead_one_is_closed(peer, pane):
    async def go():
        tmux, host = _StateTmux("ready\n", capture_ok=pane == "alive", state=pane), _PeerHosts.peer_host if peer else HOST
        store, _sessions, server, auth = await _parent_env(tmux, host=host, hosts=_PeerHosts(tmux) if peer else None)
        try:
            await store.append_send_receipt(
                to_stream_id=f"{host}:child", request_id="q", receipt_id="receipt-q", state="landed", wire_text="Which one?",
                display_text="Which one?", attachments=[], delivery="landed", submission_confirmed=True, optimistic_id=None,
                created_at=datetime.now(timezone.utc).isoformat(), from_stream_id=None, actor_stream_id="operator:phone", actor_trusted=True,
                meta_json="{}")
            if pane == "gone":
                assert (await server._on_close(_child_close(auth, host=host)))["type"] == "close.ok"
                return
            with pytest.raises(VerbError) as raised:
                await server._on_close(_child_close(auth, host=host))
            assert raised.value.code == "operator_waiting" and tmux.kills == 0
            assert (await store.fetch_session(host, "child"))["status"] == "open"
        finally:
            store.stop()
    asyncio.run(go())


# --- One real daemon, its own tmux, a stub Claude that never answers ------------------------------- #

HELD_MAIN = '''
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
import main, comms, store
CONTROL = Path(os.environ["RESTART_STUB_CONTROL"])
def held(function, point):
    async def run(self, *args, **kwargs):
        flag = CONTROL / "hold_send"
        if flag.exists() and flag.read_text() == point:
            (CONTROL / ("held_" + point)).touch()
            while flag.exists():
                await asyncio.sleep(.02)
        return await function(self, *args, **kwargs)
    return run
store.Store.claim_or_coalesce_send = held(store.Store.claim_or_coalesce_send, "before_receipt")
comms.Comms._submit_send_plan = held(comms.Comms._submit_send_plan, "after_receipt")
raise SystemExit(main.main())
'''


def _operator_send(cell, credential, text, request_id, name="chat"):
    with connect(cell.daemon.url, open_timeout=5, max_size=None) as ws:
        nonce = json.loads(ws.recv(timeout=5))["auth"]["operator"]["nonce"]
        proof = operator_auth.make_proof(credential["proof_key"], nonce, credential["credential_id"], credential["client_kind"])
        ws.send(json.dumps({"type": "hello", "client": credential["client_kind"], "auth_v2": {
            "scheme": operator_auth.AUTH_SCHEME, "credential_id": credential["credential_id"], "proof": proof},
            "subscribe": {"mode": "rpc", "snapshot": False}}))
        assert json.loads(ws.recv(timeout=5))["type"] == "ready"
        ws.send(json.dumps({"type": "send", "stream_id": f"{rm.LOCAL_HOST}:{name}", "text": text, "request_id": request_id}))
        while (reply := json.loads(ws.recv(timeout=60))).get("request_id") != request_id:
            pass
        return reply


def _cli(cell, caller, *args):
    done = subprocess.run([sys.executable, "-m", "agent_orch.cli", *args], env=rm.cli_env(cell, caller), cwd=cell.root,
                          capture_output=True, text=True, timeout=60)
    assert done.stdout.strip(), done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_daemon_keeps_an_unanswered_chat_across_restart_and_races(tmp_path):
    target = f"{rm.LOCAL_HOST}:chat"
    with rm.cell_env(tmp_path / "cell", tmp_path / "evidence") as cell:
        path = cell.daemon.home / operator_auth.OperatorCredentialRegistry().path.relative_to(Path.home())
        registry = operator_auth.OperatorCredentialRegistry(path)
        registry.initialize()
        credential = operator_auth.decode_envelope(registry.issue("pentacle")[1])
        entry = tmp_path / "held_main.py"
        entry.write_text(HELD_MAIN)
        cell.daemon.entrypoint = str(entry)
        cell.daemon.start()
        rm.seed_seats(cell, "boss")
        rm.seed_seats(cell, "chat", parent="boss")
        status = lambda: cell.session_rows("chat")[0]["status"]  # noqa: E731

        def held_send(point, request_id):
            (cell.control / "hold_send").write_text(point)
            box = {}
            sender = threading.Thread(target=lambda: box.update(_operator_send(cell, credential, "Late question", request_id)))
            sender.start()
            assert rm.wait_for((cell.control / f"held_{point}").exists, timeout=20)

            def release():
                (cell.control / "hold_send").unlink()
                sender.join(60)
                return box
            return release

        # Its receipt is on record: the close sees the message before the seat does.
        release = held_send("after_receipt", "q1")
        reply = _cli(cell, "boss", "close", target)
        assert (reply["type"], reply["error_code"], status()) == ("close.error", "operator_waiting", "open"), reply
        assert release()["type"] == "send.result"
        assert rm.wait_for(lambda: cell.inputs("chat"), timeout=20)
        with contextlib.closing(sqlite3.connect(cell.daemon.db)) as db:
            anchors = db.execute("SELECT json_extract(meta_json,'$._input_proof.proof_watermark_state') FROM v2_send_receipts "
                                 "WHERE request_id='q1' ORDER BY rowid").fetchall()
        assert anchors[-1] == ("reachable",), anchors

        cell.daemon.stop(signal.SIGKILL)
        cell.daemon.start()
        assert _cli(cell, "boss", "close", target)["error_code"] == "operator_waiting"
        payload = json.dumps({"summary": "Finished the assigned work completely.", "findings": [], "no_findings": True,
                              "next_action": "none"})
        reported = _cli(cell, "chat", "report", "--status", "done", "--result", payload, "--terminate")
        assert reported["type"] == "report.ok" and reported["closed"] is False, reported
        assert status() == "open" and cell.panes("chat") == ["chat"]

        # No receipt yet and the close is forced: the message finds the seat closed and says so.
        release = held_send("before_receipt", "q2")
        assert _cli(cell, "boss", "close", "--force", target)["type"] == "close.ok" and status() == "closed"
        late = release()
        assert (late["delivery"], late["reason"]) == ("not_landed", "stale_session_generation"), late
        assert len(cell.inputs("chat")) == 1
