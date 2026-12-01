"""Drive the presence and wire status routes from a bounded projected history."""
import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from main import assemble_server, assemble_sessions
from presence import RemotePresence
from store import STREAM_TOKEN_HASH_VERSION, SessionEventPage, Store
from test_issue552_status_journey import CHILD, GENERATION, FixtureHosts, LocalPeer
from test_silent_turn import event


class IdlePane:
    def __init__(self):
        self.captures = 0

    async def capture_checked(self, name, **kwargs):
        self.captures += 1
        return True, "OpenAI Codex\n› \n  codex"


def projected_history(case):
    if case == "single":
        return [event(1, "SYSTEM", native_turn_state="task_started", turn_id="b"), event(2, "USER")]
    rows = [event(1, "SYSTEM", native_turn_state="task_started", turn_id="a"), event(2, "USER")]
    if case == "x_only":
        rows.extend([event(3, "SYSTEM", native_turn_state="task_started", turn_id="x"), event(4, "USER")])
    rows.extend(event(i, "ASSIST_TEXT") for i in range(5, 516))
    if case == "x_only":
        rows.append(event(516, "SYSTEM", native_turn_state="task_complete", turn_id="x"))
    return rows + [event(518, "SYSTEM", native_turn_state="task_started", turn_id="b"), event(519, "USER")]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_completion", "x_only", "single", "unreadable"])
async def test_history_status_route(case, monkeypatch, record_property):
    pane = IdlePane()
    hosts = FixtureHosts(pane)
    rows = [] if case == "unreadable" else projected_history(case)
    store = Store(":memory:")
    store.start()
    try:
        host, name = CHILD.split(":")
        await store.open_session(host, name, provider="codex", session_generation=GENERATION,
                                 bootstrap_state="ready", pane_status="pane_alive")
        token = "status-route-fixture"
        await store.grant_stream_token(host, name, hashlib.sha256(token.encode()).hexdigest(),
                                       STREAM_TOKEN_HASH_VERSION)
        sessions = assemble_sessions(store, tmux=pane, local_host=host)
        await sessions.refresh()
        sessions.apply_live(CHILD, genuine_activity_at=time.time(), online=True)
        server = assemble_server(store=store, sessions=sessions, hosts=hosts, local_host=host)
        reads = []

        if case == "unreadable":
            seq = await store.append_session_event(CHILD, event(1, "ASSIST_TEXT"), identity="fixture", limit=513)

            def damage_one_row(conn):
                conn.execute("UPDATE session_event_tail SET event_json='null' WHERE event_id=?", (seq,))
                conn.commit()

            await store.submit(damage_one_row)
            assert not await store.fetch_session_event_tail(CHILD, limit=513)

        stored_page = store.fetch_session_event_page

        async def page(sid, *, limit, before_daemon_seq, history=False, **kwargs):
            if not history:
                return await stored_page(sid, limit=limit, before_daemon_seq=before_daemon_seq, **kwargs)
            assert sid == CHILD and before_daemon_seq is None and history
            reads.append(limit)
            if case == "unreadable":
                return await stored_page(sid, limit=limit, before_daemon_seq=None, history=True, **kwargs)
            return SessionEventPage(rows[-limit:], session_generation=GENERATION)

        monkeypatch.setattr(store, "fetch_session_event_page", page)
        reader = SimpleNamespace(caught_up_reader=lambda row, **kwargs: ("native-a", GENERATION))
        presence = RemotePresence(sessions, hosts, ingest=reader, monotonic=lambda: second)
        peer = LocalPeer()

        async def read(verb, **fields):
            message = dict(type=verb, from_stream_id=CHILD, stream_token=token, **fields)
            [reply] = await server._dispatch(json.dumps(message), websocket=peer)
            return reply

        observed = {}
        for second in (0, 120, 240, 360, 480, 599, 600):
            await presence.refresh_active_working()
            if second < 599:
                continue
            inventory = await read("list_sessions")
            [child] = [r for r in inventory["active"] if r["stream_id"] == CHILD]
            inspected = await read("inspect_stream", stream_id=CHILD, event_tail=0)
            assert "session" in inspected, inspected
            states = [child["turn_status"], inspected["session"]["turn_status"]]
            record_property(f"status_{second}", json.dumps({
                "inventory": {k: child.get(k) for k in ("stream_id", "working", "turn_status", "session_generation")},
                "inspect": states[1],
            }))
            observed[second] = states
        expected = {599: ["unknown"] * 2, 600: ["unknown"] * 2}
        if case == "single":
            expected = {599: ["observing"] * 2, 600: ["stalled"] * 2}
        assert observed == expected
        assert reads == [513] * 7 and pane.captures == 7
    finally:
        store.stop()
