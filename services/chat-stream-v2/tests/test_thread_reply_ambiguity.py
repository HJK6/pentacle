"""An ambiguous desk record neither gives nor takes the operator's thread. Only its saved opening counts."""
import json

import pytest

import thread_public_append
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_plus_manual import Pane, assert_closed, assert_open, seat
from test_thread_registry import command
from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare


@pytest.mark.usefixtures("virtual_submission_clock")
def test_oldest_desk_boundary_requires_one_transition(tmp_path, monkeypatch):
    async def journey(h):
        ledger, _ = await prepare(h)
        h.composite.thread_ledger = ledger
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            tid = (await client.rpc(SPAWN, request_id="plus", **choice()))["thread_id"]
            await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))

            def twice(conn):
                # Two successful transitions claim the same desk revision, both before the lead was set.
                old = dict(stream_id=SEAT_A, generation="old", revision=0)
                new = dict(stream_id=SEAT_A, generation=h.gen[SEAT_A], revision=1)
                with conn:
                    for request, stamp in (("first", "2026-12-26T01:00:00Z"), ("second", "2026-12-26T02:00:00Z")):
                        conn.execute("""INSERT INTO v2_assistant_rebind_audit
                            (request_id,payload_digest,actor_stream_id,actor_generation,old_binding_json,
                             new_binding_json,outcome,created_at,binding_name) VALUES (?,?,?,?,?,?,'ok',?,?)""",
                            (request, "fixture", SEAT_A, h.gen[SEAT_A], json.dumps(old), json.dumps(new), stamp,
                             h.composite.config.name))
            await h.store.submit(twice)
            await assert_open(client, tid)

            await h.store.submit(lambda conn: forget_opening(conn, tid))
            await assert_closed(client, tid)
            with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
                await h.store.submit(lambda conn: thread_public_append.ordinary_sources(conn, ledger, tid))
            assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


def forget_opening(conn, identity):
    """The same thread, lead and desk, without the record that the operator opened it."""
    with conn:
        assert conn.execute("DELETE FROM v2_thread_chats WHERE thread_id=?", (identity,)).rowcount == 1
