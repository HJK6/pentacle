"""Schedules and recurring rules made in a private chat, two people and an agent.

What an agent was told to do later is as private as the chat it was told in."""
import json
import uuid
from contextlib import asynccontextmanager

import pytest

from smoke.test_connection_logging_socket import _connection
from test_question_hints import PRIVATE, pushed, service
from test_window_schedule_contract import SPEC, FakeComms, FakeSessions, FakeSpawn, future_time, message
from test_work_lanes import run
from window_schedule import WindowSchedule

OPEN = "fixture:v2-agent"
ORDER = {PRIVATE: "Buy Ben a telescope.", OPEN: "Look at the roof."}
LAUNCH = dict(target_host="hosta", provider="codex", model="gpt-5.6-sol", effort="high", spec_ids=[SPEC])


@asynccontextmanager
async def schedules(env, root):
    async with service(env, root, ()) as p:
        sessions = FakeSessions()
        for stream in (PRIVATE, OPEN):
            sessions.rows[stream] = {**sessions.rows["hosta:requester"], "stream_id": stream}
        sessions.rows["hosta:lead"] = {**sessions.rows["hosta:requester"], "stream_id": "hosta:lead", "role": "nexus"}
        p.surface = WindowSchedule(p.server.store, sessions, FakeComms("delivered"), FakeSpawn(None, None),
                                   local_host="hosta", broadcast=p.server.broadcast)
        p.surface.mark_store_ready()
        await p.surface.initialize_reviews()
        p.server.window_schedule = p.surface
        p.server.handlers.update(p.surface.wire_handlers())
        yield p


async def made(p, stream):
    """One start at a time and one rule, both made by this chat's agent."""
    once = await p.surface.schedule_insert(message(
        "schedule.insert", stream, objective="Later", fires_at_utc=future_time(), initial_prompt=ORDER[stream], **LAUNCH))
    rule = await p.surface.recurring_create(message(
        "schedule.recurring.create", stream, name=ORDER[stream], every="daily", at_time="02:00", objective="Nightly",
        initial_prompt=ORDER[stream], parent="none", **LAUNCH))
    return once["schedule"]["schedule_id"], rule["recurring"]["recurring_id"]


@asynccontextmanager
async def signed_in(p, name):
    async with _connection(p.server) as socket:
        frames = await socket.hello(subscribe={"snapshot": True, "all": True}, **p.hellos[name])
        yield socket, next(f for f in frames if f["type"] == "snapshot")


def ids(rows):
    return {row.get("recurring_id") if "recurrence" in row else row["schedule_id"] for row in rows}


async def told(socket):
    await pushed(socket)
    frames = [json.loads(f) if isinstance(f, (str, bytes)) else f for f in socket.received]
    frames = [f for f in frames if f.get("type") == "schedule.lifecycle"]
    assert not [f for f in frames if "_reader" in f]
    return {(f.get("schedule") or {}).get("schedule_id") or f["recurring"]["recurring_id"] for f in frames}


@pytest.mark.parametrize("order", [("Ana", "Ben"), ("Ben", "Ana")])
def test_only_her_own_sign_in_hears_of_them(tmp_path, order):
    async def body(env):
        async with schedules(env, tmp_path) as p:
            async with signed_in(p, order[0]) as one, signed_in(p, order[1]) as two, signed_in(p, "agent") as third:
                sockets = {order[0]: one[0], order[1]: two[0], "agent": third[0]}
                hers, everybody = set(await made(p, PRIVATE)), set(await made(p, OPEN))
                got = {name: await told(socket) for name, socket in sockets.items()}
                assert got == {"Ana": hers | everybody, "Ben": everybody, "agent": set()}
            # A later sign-in starts with a list.
            for name, expected in (("Ana", hers | everybody), ("Ben", everybody)):
                async with signed_in(p, name) as (_, snapshot):
                    assert ids(snapshot["schedules"]) | ids(snapshot["recurring"]) == expected, name
                    assert (ORDER[PRIVATE] in json.dumps(snapshot)) == (name == "Ana")
    run(body)


def test_nobody_else_lists_reads_or_changes_them(tmp_path):
    async def body(env):
        async with schedules(env, tmp_path) as p:
            (once, rule), (open_once, open_rule) = await made(p, PRIVATE), await made(p, OPEN)
            other = str(uuid.uuid4())
            async with signed_in(p, "Ana") as (ana, _), signed_in(p, "Ben") as (ben, _):
                assert ids((await ben.rpc("schedule.list"))["schedules"]) == {open_once}
                assert ids((await ben.rpc("schedule.recurring.list"))["recurring"]) == {open_rule}
                for verb, fields in (("get", {}), ("cancel", {}), ("run", {}), ("reschedule", {"fires_at_utc": future_time(20)})):
                    reply, unknown = [await ben.rpc("schedule." + verb, request_id=str(uuid.uuid4()), schedule_id=key,
                                                    expected_generation=1, **fields) for key in (once, other)]
                    assert reply.get("error_code") == unknown.get("error_code") == "not_found", (verb, reply, unknown)
                for verb, fields in (("get", {}), ("pause", {}), ("resume", {}), ("run", {}), ("delete", {}),
                                     ("update", {"name": "Ben was here"}), ("review", {"action": "history"})):
                    reply = await ben.rpc("schedule.recurring." + verb, request_id=str(uuid.uuid4()), recurring_id=rule,
                                          expected_generation=1, **fields)
                    assert reply.get("error_code") == "not_found", (verb, reply)
                # Another agent and a lead of other work are no readers either. Its own agent is.
                for actor, mine in (("hosta:lead", False), (OPEN, False), (PRIVATE, True)):
                    for call, key in ((p.surface.schedule_get, {"schedule_id": once}), (p.surface.recurring_get, {"recurring_id": rule})):
                        try:
                            reply = await call(message("schedule.get", actor, **key))
                        except Exception as exc:
                            assert not mine and exc.code == "not_found", (actor, exc)
                        else:
                            assert mine, actor
                # It is still hers, as it was.
                assert ids((await ana.rpc("schedule.list"))["schedules"]) == {once, open_once}
                assert ids((await ana.rpc("schedule.recurring.list"))["recurring"]) == {rule, open_rule}
                assert (await ana.rpc("schedule.recurring.get", recurring_id=rule))["recurring"]["name"] == ORDER[PRIVATE]
                done = await ana.rpc("schedule.cancel", request_id=str(uuid.uuid4()), schedule_id=once, expected_generation=1)
                assert done["type"] == "schedule.cancel.ok", done
                assert (await ana.rpc("schedule.recurring.delete", recurring_id=rule))["type"] == "schedule.recurring.delete.ok"
    run(body)


def test_a_failed_run_does_not_name_it_to_the_front_desk(tmp_path):
    """The notice goes to the front desk as soon as the chat's own agent is closed."""
    async def body(env):
        async with schedules(env, tmp_path) as p:
            rules = {stream: (await made(p, stream))[1] for stream in (PRIVATE, OPEN)}

            def fail(conn):
                with conn:
                    for stream, rule in rules.items():
                        row = dict(conn.execute("SELECT * FROM v2_schedules WHERE owner_stream_id=?", (stream,)).fetchone())
                        conn.execute("UPDATE v2_recurring_schedules SET last_schedule_id=? WHERE recurring_id=?", (row["schedule_id"], rule))
                        p.surface._alert_failed_occurrence_tx(conn, {**row, "state": "failed", "last_error_code": "x",
                                                                     "owner_service_actor": "recurring", "created_by_stream_id": stream})
                    return dict(conn.execute("SELECT recipient_stream_id,body FROM v2_outbound_notices").fetchall())
            told = await env.store.submit(fail)
            assert ORDER[OPEN] in told[OPEN]
            assert ORDER[PRIVATE] not in told[PRIVATE] and rules[PRIVATE] in told[PRIVATE]
    run(body)
