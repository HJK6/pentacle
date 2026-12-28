"""With the secret view switch off and no secret view card in the database, the paths the feature shares with
every card do exactly what main does: a handoff, a host transfer projection and the expiry sweep move the same
rows, leave the same states, send the same frames and raise the same errors.

Uses only baseline interfaces and synthetic names.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from notify import Notify
from test_question_contract_d3 import _FakeSessions, _actions

LEAD, GEN = "fixture:v2-lead", "g1"
SUCCESSOR, SUCCESSOR_GEN = "fixture:v2-successor", "g9"
PART = {"source": LEAD, "source_generation": GEN, "target": SUCCESSOR, "target_generation": SUCCESSOR_GEN}


@pytest.fixture(autouse=True)
def _switch_off(monkeypatch):
    monkeypatch.delenv("PENTACLE_SECRET_VIEW_CARDS", raising=False)


async def _notify(tmp_path):
    sessions = _FakeSessions({LEAD: {"visibility": "visible", "status": "open", "session_generation": GEN},
                              SUCCESSOR: {"visibility": "visible", "status": "open",
                                          "session_generation": SUCCESSOR_GEN}})
    notify = Notify(str(tmp_path / "notifications.db"), sessions=sessions)
    notify.tmp_path = tmp_path
    await notify.start()
    frames: list = []

    async def capture(frame):
        frames.append(json.loads(json.dumps(frame, default=str)))
    notify._broadcast = capture
    return notify, frames


async def _card(notify, qid, *, generation=GEN, **extra):
    options = [{"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}]
    envelope = {"schema_version": 1, "question_id": qid, "title": "Go on?", "body": "Ordinary",
                "dedup_key": f"dk-{qid}", "producer_stream_id": LEAD, "producer_session_generation": generation,
                "response_mode": "single_choice", "options": options, **extra}
    question = await notify._db.call("create_agent_question", envelope=envelope, actions=_actions(qid, options),
                                     severity="info")
    _raw(notify.tmp_path, "UPDATE agent_questions SET producer_session_generation=? WHERE question_id=?",
         (generation, qid))
    return question


def _raw(tmp_path, sql, params=()):
    with sqlite3.connect(tmp_path / "notifications.db") as db:
        db.execute(sql, params)


def _rows(tmp_path):
    """Every question and notification, without times: who asks, who is answered, and in which state."""
    with sqlite3.connect(tmp_path / "notifications.db") as db:
        db.row_factory = sqlite3.Row
        questions = db.execute("SELECT question_id, notification_id, state, producer_stream_id, "
                               "producer_session_generation, envelope FROM agent_questions "
                               "ORDER BY question_id").fetchall()
        out = {}
        for q in questions:
            n = db.execute("SELECT state, answer_to_stream_id FROM notifications WHERE notification_id=?",
                           (q["notification_id"],)).fetchone()
            try:
                envelope = json.loads(q["envelope"])
                origin = envelope.get("_handoff_origin") if isinstance(envelope, dict) else None
                carried = (envelope.get("producer_stream_id"), envelope.get("producer_session_generation")) \
                    if isinstance(envelope, dict) else None
            except ValueError:
                origin, carried = "unreadable", None
            out[q["question_id"]] = {"state": q["state"], "asker": (q["producer_stream_id"],
                                                                    q["producer_session_generation"]),
                                     "carried": carried, "origin": origin,
                                     "notification": (n["state"], n["answer_to_stream_id"]) if n else None}
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # Only this branch has the secret view tables; with no card they stay empty.
        extra = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("secret_view_audit", "secret_view_challenges") if t in tables}
    assert all(count == 0 for count in extra.values()), extra
    return out


def _nid_to_qid(tmp_path):
    with sqlite3.connect(tmp_path / "notifications.db") as db:
        return dict(db.execute("SELECT notification_id, question_id FROM agent_questions").fetchall())


def _frames(tmp_path, frames):
    names = _nid_to_qid(tmp_path)
    return [(names.get((f.get("notification") or {}).get("notification_id"), "?"),
             (f.get("notification") or {}).get("state")) for f in frames if f.get("type") == "notification"]


async def _seat(notify, tmp_path):
    """The seat's ordinary cards: two that move, a proxy that never moves, and one of another generation."""
    await _card(notify, "q-a")
    await _card(notify, "q-b")
    await _card(notify, "q-proxy", _assistant_composite_question_proxy=True)
    await _card(notify, "q-older", generation="g0")


MOVED = {"state": "open", "asker": (SUCCESSOR, SUCCESSOR_GEN), "carried": (SUCCESSOR, SUCCESSOR_GEN),
         "origin": {"producer_stream_id": LEAD, "producer_session_generation": GEN},
         "notification": ("open", SUCCESSOR)}
STAYED = {"state": "open", "asker": (LEAD, GEN), "carried": (LEAD, GEN), "origin": None,
          "notification": ("open", LEAD)}


@pytest.mark.asyncio
async def test_a_handoff_moves_the_same_cards_as_main(tmp_path):
    notify, frames = await _notify(tmp_path)
    try:
        await _seat(notify, tmp_path)
        moved = await notify.transfer_questions_for_handoff({"stream_id": LEAD, "session_generation": GEN},
                                                            {"stream_id": SUCCESSOR, "session_generation": SUCCESSOR_GEN})
        assert moved == 2
        rows = _rows(tmp_path)
        assert rows["q-a"] == rows["q-b"] == MOVED
        assert rows["q-proxy"] == STAYED
        assert rows["q-older"] == {**STAYED, "asker": (LEAD, "g0"), "carried": (LEAD, "g0")}
        assert sorted(_frames(tmp_path, frames)) == [("q-a", "open"), ("q-b", "open")]
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_a_handoff_that_main_refuses_is_refused_the_same_way(tmp_path):
    notify, frames = await _notify(tmp_path)
    try:
        await _seat(notify, tmp_path)
        plain = await _card(notify, "q-mismatch")
        _raw(tmp_path, "UPDATE notifications SET answer_to_stream_id=? WHERE notification_id=?",
             ("fixture:v2-someone-else", plain["notification_id"]))
        before = _rows(tmp_path)
        with pytest.raises(Exception, match="handoff question/card owner mismatch"):
            await notify.transfer_questions_for_handoff({"stream_id": LEAD, "session_generation": GEN},
                                                        {"stream_id": SUCCESSOR, "session_generation": SUCCESSOR_GEN})
        assert _rows(tmp_path) == before
        assert frames == []
        with pytest.raises(Exception, match="handoff requires distinct generation-bound seats"):
            await notify.transfer_questions_for_handoff({"stream_id": LEAD, "session_generation": GEN},
                                                        {"stream_id": LEAD, "session_generation": GEN})
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_a_row_main_never_reads_cannot_abort_a_handoff(tmp_path):
    # A thread question of the seat (main's handoff never reads those) whose envelope does not parse.
    notify, frames = await _notify(tmp_path)
    try:
        await _seat(notify, tmp_path)
        await _card(notify, "q-thread")
        _raw(tmp_path, "UPDATE agent_questions SET origin_thread_id='thread-1', envelope='{not json' "
                       "WHERE question_id='q-thread'")
        moved = await notify.transfer_questions_for_handoff({"stream_id": LEAD, "session_generation": GEN},
                                                            {"stream_id": SUCCESSOR, "session_generation": SUCCESSOR_GEN})
        assert moved == 2
        rows = _rows(tmp_path)
        assert rows["q-a"] == rows["q-b"] == MOVED
        assert rows["q-thread"]["state"] == "open" and rows["q-thread"]["origin"] == "unreadable"
        assert sorted(_frames(tmp_path, frames)) == [("q-a", "open"), ("q-b", "open")]
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_a_host_projection_moves_the_same_cards_as_main(tmp_path):
    notify, frames = await _notify(tmp_path)
    notify._sessions.store = SimpleNamespace()  # a session store is there; the parts are given
    try:
        await _seat(notify, tmp_path)
        # Another generation's open card whose envelope does not parse: main's projection never reads it.
        await _card(notify, "q-broken", generation="g0")
        _raw(tmp_path, "UPDATE agent_questions SET envelope='{not json' WHERE question_id='q-broken'")
        await notify.project_host_transfer([dict(PART)])
        rows = _rows(tmp_path)
        assert rows["q-a"] == rows["q-b"] == MOVED
        assert rows["q-proxy"] == STAYED
        assert rows["q-older"]["asker"] == (LEAD, "g0")
        assert rows["q-broken"]["state"] == "open"
        assert frames == []  # main's projection sends nothing
        again = _rows(tmp_path)
        await notify.project_host_transfer([dict(PART)])  # idempotent
        assert _rows(tmp_path) == again and frames == []
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_a_host_projection_that_main_refuses_is_refused_the_same_way(tmp_path):
    notify, frames = await _notify(tmp_path)
    notify._sessions.store = SimpleNamespace()
    try:
        await _seat(notify, tmp_path)
        plain = await _card(notify, "q-mismatch")
        _raw(tmp_path, "UPDATE notifications SET answer_to_stream_id=? WHERE notification_id=?",
             ("fixture:v2-someone-else", plain["notification_id"]))
        before = _rows(tmp_path)
        with pytest.raises(Exception, match="migration question owner mismatch"):
            await notify.project_host_transfer([dict(PART)])
        assert _rows(tmp_path) == before and frames == []
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_the_sweep_expires_the_same_cards_as_main(tmp_path):
    notify, frames = await _notify(tmp_path)
    try:
        await _seat(notify, tmp_path)
        due = await _card(notify, "q-due")
        _raw(tmp_path, "UPDATE notifications SET expires_at='2000-01-01T00:00:00Z' WHERE notification_id=?",
             (due["notification_id"],))
        # An open card whose envelope does not parse, not due: the sweep leaves it as main does.
        await _card(notify, "q-broken")
        _raw(tmp_path, "UPDATE agent_questions SET envelope='{not json' WHERE question_id='q-broken'")
        assert await notify.expire_once() == 1
        rows = _rows(tmp_path)
        assert rows["q-due"]["state"] == "expired" and rows["q-due"]["notification"] == ("expired", LEAD)
        assert rows["q-a"] == rows["q-b"] == rows["q-proxy"] == STAYED
        assert rows["q-broken"]["state"] == "open"
        assert _frames(tmp_path, frames) == [("q-due", "expired")]
        assert await notify.expire_once() == 0
        assert _frames(tmp_path, frames) == [("q-due", "expired")]
    finally:
        await notify.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer", ["handoff", "host_transfer"])
async def test_a_row_whose_envelope_is_not_an_object_cannot_abort_a_transfer(tmp_path, transfer):
    # A thread question of the seat with no generation, whose envelope parses but is not an object: neither
    # main's handoff (thread questions) nor main's projection (this generation only) reads it.
    notify, frames = await _notify(tmp_path)
    notify._sessions.store = SimpleNamespace()
    try:
        await _seat(notify, tmp_path)
        await _card(notify, "q-list")
        _raw(tmp_path, "UPDATE agent_questions SET origin_thread_id='thread-1', producer_session_generation=NULL, "
                       "envelope='[1]' WHERE question_id='q-list'")
        if transfer == "handoff":
            assert await notify.transfer_questions_for_handoff(
                {"stream_id": LEAD, "session_generation": GEN},
                {"stream_id": SUCCESSOR, "session_generation": SUCCESSOR_GEN}) == 2
        else:
            await notify.project_host_transfer([dict(PART)])
        rows = _rows(tmp_path)
        assert rows["q-a"] == rows["q-b"] == MOVED
        assert rows["q-list"]["state"] == "open" and rows["q-list"]["asker"] == (LEAD, None)
        assert sorted(_frames(tmp_path, frames)) == ([("q-a", "open"), ("q-b", "open")]
                                                     if transfer == "handoff" else [])
    finally:
        await notify.stop()


@pytest.mark.asyncio
async def test_asks_answers_and_resolves_read_no_key_and_reply_as_main(tmp_path):
    """Ordinary questions never read the phone approval key. Disabled requests are refused."""
    notify, _frames = await _notify(tmp_path)
    calls: list = []

    async def keys(*args, **kwargs):
        calls.append(("key", args, kwargs))

    notify.secret_view_keys = keys
    seat = {"stream_id": LEAD, "token_verified": True, "session_generation": GEN}
    phone = {"operator_authenticated": True, "credential_id": "cred-made-up", "connection_client": "pentacle-mobile",
             "transport_tls": False}
    options = [{"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}]

    def ask(qid, **extra):
        envelope = {"schema_version": 1, "question_id": qid, "title": "Go on?", "body": "Ordinary",
                    "dedup_key": f"dk-{qid}", "producer_stream_id": LEAD, "response_mode": "single_choice",
                    "options": options, **extra}
        return {"type": "prompt.ask", "request_id": f"r-{qid}", "from_stream_id": LEAD, "_auth_context": seat,
                "envelope": envelope, "actions": _actions(qid, options)}
    try:
        asked = await notify.prompt(ask("q-ask"))
        assert asked["type"] == "prompt.ask.ok", asked
        answered = await notify.prompt({"type": "prompt.answer", "request_id": "r-answer", "question_id": "q-ask",
                                        "_auth_context": phone, "selections": ["yes"]})
        assert answered["type"] == "prompt.answer.ok", answered
        assert answered["question"]["state"] == "answered" and answered["question"]["answer"]["selections"] == ["yes"]
        other = await notify.prompt(ask("q-resolve"))
        resolved = await notify.notification({"type": "notification.resolve", "request_id": "r-resolve",
                                              "notification_id": other["question"]["notification_id"],
                                              "_auth_context": phone, "selections": ["no"]})
        assert resolved["type"] == "notification.resolve.ok", resolved
        assert (await notify._db.call("get_agent_question", "q-resolve"))["answer"]["selections"] == ["no"]
        view = await notify.prompt(ask("q-view", card={"v": 1, "kind": "input", "subkind": "secret_view",
                                                       "secret_view": {"store": "ssm", "name": "/example/demo"}}))
        assert view["type"] == "prompt.error" and view["ok"] is False, view
        assert await notify._db.call("get_agent_question", "q-view") is None
        assert calls == []
    finally:
        await notify.stop()
