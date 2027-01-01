"""Every agent the front desk starts names its thread, or no thread with a reason."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from types import SimpleNamespace
import uuid

import pytest

from claude_jsonl_norm import normalize_claude_jsonl_record
from ingest import append_ingested_event
from inventory import InventoryEmitter
from main import assemble_server
from sessions import VerbError
from submission_events import EventProof, EventWatermark
from test_spawn_wip_cap import HOST
from test_thread_brief import OPERATOR
from test_thread_registry import ENABLED, UNKNOWN
from test_window_schedule_contract import FakeComms, FakeSpawn, future_time
from test_work_lane_assignment import agent, env, front_desk, lane, seat  # noqa: F401 - env is a fixture
from v2_runtime import iso_now
from window_schedule import WindowSchedule

SWITCH = "thread.start.require.mode"
ADVISOR = HOST + ":advisor"
BOTH_FORMS = ("--thread", "--no-thread")


async def rows(store, query, *args):
    return await store.submit(lambda conn: [dict(row) for row in conn.execute(query, args)])


async def change(store, query, *args):
    def op(conn):
        with conn:
            conn.execute(query, args)
    await store.submit(op)


class Desk:
    """The configured front desk on a real daemon assembly; only tmux is fake."""

    @classmethod
    async def open(cls, env, mode=None):
        self = cls()
        self.store = env.store
        self.ctl, self.sessions, self.tmux, self.caller, self.home, self.target, composite = await front_desk(env)
        await lane(env.store, "wl-home", self.home)
        self.server = assemble_server(store=env.store, sessions=self.sessions, spawnctl=self.ctl, local_host=HOST)
        self.server.assistant_composite = composite
        self.ledger = self.server.thread_ledger
        await self.ledger.initialize()
        assert self.ledger.init_error is None
        await self.set("thread.tags.kinds", ENABLED)
        if mode is not None:
            await self.set(SWITCH, mode)
        self.comms = FakeComms()
        self.schedules = WindowSchedule(env.store, self.sessions, self.comms, self.ctl, local_host=HOST)
        self.schedules.mark_store_ready()
        self.admitted = FakeSpawn()
        env.monkeypatch.setattr(self.ctl, "admit_schedule", self.admitted.admit_schedule)
        return self

    async def set(self, name, value):
        return await self.ledger.request("setting.set", {"name": name, "value": value}, OPERATOR)

    async def thread(self, state="open"):
        identity = (await self.ledger.request("thread.open", {"title": "Ideas"}, OPERATOR))["thread_id"]
        if state != "open":
            action = {"parked": "thread.park", "finished": "thread.finish"}[state]
            assert (await self.ledger.request(action, {"thread_id": identity}, OPERATOR))["state"] == state
        return identity

    def start(self, **extra):
        return agent(self.caller, **{"spec": self.target, "role": "lead", **extra})

    async def spawn(self, **extra):
        return await self.ctl.spawn(self.start(**extra), HOST)

    async def audit(self, **args):
        return await self.ledger.request("audit", args, OPERATOR)

    async def counted(self):
        return [(row["stream_id"], row["reason"]) for row in (await self.audit())["starts_without_thread"]["starts"]]

    async def kept(self, name="child"):
        found = await rows(self.store, "SELECT thread_id,no_thread_reason FROM v2_start_threads WHERE session_name=?", name)
        return found[0] if found else None

    async def nothing_started(self):
        assert self.tmux.created == 0
        assert await self.store.reservations(include_expired=True) == []
        for table in ("v2_assistant_lane_rulings", "v2_schedules", "v2_recurring_schedules", "v2_spawn_outcomes"):
            assert await rows(self.store, f"SELECT * FROM {table}") == [], table

    def call(self, verb, **values):
        return {"type": verb, "request_id": str(uuid.uuid4()), "from_stream_id": self.caller[0],
                "_auth_context": self.start()["_auth_context"], **values}

    def once(self, **extra):
        return self.call("schedule.insert", **{
            "objective": "Scheduled start", "fires_at_utc": future_time(), "target_host": HOST, "role": "planner",
            "provider": "codex", "model": "gpt-6.2-sol", "effort": "high", "spec_id": self.home, **extra})

    def rule(self, **extra):
        return self.call("schedule.recurring.create", **{
            "name": "Nightly", "every": "daily", "at_time": "02:00", "tz": "UTC", "target_host": HOST,
            "provider": "codex", "model": "gpt-6.2-sol", "effort": "high", "role": "planner", "parent": "none",
            "spec_id": self.home, "objective": "Nightly", "initial_prompt": "Run it.", **extra})

    async def fire_rule(self, recurring_id):
        """One occurrence of the rule, at its own next fire time, through the real start."""
        rule, = await rows(self.store, "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", recurring_id)
        due = datetime.fromisoformat(rule["next_fire_at_utc"].replace("Z", "+00:00"))
        assert await self.schedules.materialise_due_recurring(now=due + timedelta(seconds=1)) == 1
        rule, = await rows(self.store, "SELECT * FROM v2_recurring_schedules WHERE recurring_id=?", recurring_id)
        assert rule["last_result_reason"] is None if "last_result_reason" in rule else True
        schedule_id = rule["last_schedule_id"]
        # The fake pane cannot prove a prompt, so the occurrence runs without its text.
        await change(self.store, "UPDATE v2_schedules SET prompt_b64=NULL,prompt_sha256=NULL WHERE schedule_id=?", schedule_id)
        fired = await self.schedules._fire_schedule(schedule_id)
        assert fired["schedule"]["state"] == "fired"
        stream = fired["spawn"]["stream_id"]
        # The next occurrence is not held back by this seat.
        await change(self.store, "UPDATE sessions SET status='closed' WHERE session_name=?", stream.split(":", 1)[1])
        return stream


async def code(awaitable):
    with pytest.raises(VerbError) as error:
        await awaitable
    return error.value


def asks_for_both(error):
    assert error.code == "spawn_thread_required"
    assert all(form in str(error) for form in BOTH_FORMS)


class Peer:
    """One reachable peer, which shares the fixture's fake tmux."""
    def __init__(self, tmux):
        self.tmux, self.peers = tmux, {"peer": None}

    def known(self, host): return host == "peer"

    def is_online(self, host): return host == "peer"

    async def ensure_reachable(self, _host, _operation): return None

    def tmux_for(self, _host): return self.tmux


# ---- who is asked ----

@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["here", "peer", "held"])
async def test_desk_start_without_a_choice_is_refused_before_anything_starts(env, where):
    desk = await Desk.open(env)
    if where == "peer":
        desk.ctl.hosts = Peer(desk.tmux)
    if where == "held":
        await seat(env.store, "advisor", role="advisor")
        held = {**desk.start(key="held"), "request_id": "held", "type": "spawn"}
        asks_for_both(await code(desk.server._on_spawn(held)))
        await desk.nothing_started()
        # The same start with a choice is the one a ruling holds.
        assert (await desk.server._on_spawn({**held, "no_thread_reason": "Routine check"}))["type"] == "spawn.pending_ruling"
        return
    asks_for_both(await code(desk.spawn(**({"host": "peer"} if where == "peer" else {}))))
    await desk.nothing_started()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["planner", "promptless"])
async def test_the_work_item_exemptions_do_not_apply(env, kind):
    desk = await Desk.open(env)
    # Isolate the start choice from the separate Home work-origin requirement.
    await change(env.store, "INSERT OR REPLACE INTO kv(k,v) VALUES ('thread.home.route.mode','off')")
    msg = desk.start(spec=None, role="planner" if kind == "planner" else "worker")
    if kind == "promptless":
        msg.pop("command")
    asks_for_both(await code(desk.ctl.spawn(msg, HOST)))
    await desk.nothing_started()
    assert (await desk.ctl.spawn({**msg, "thread_id": await desk.thread()}, HOST))["type"] == "spawn.ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["open", "parked", "finished"])
async def test_an_ordinary_thread_in_any_state_is_stored_with_the_start(env, state):
    desk = await Desk.open(env)
    identity = await desk.thread(state)
    assert (await desk.spawn(thread_id=identity))["type"] == "spawn.ok"
    assert await desk.kept() == {"thread_id": identity, "no_thread_reason": None}
    assert await desk.counted() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "on"])
async def test_an_invalid_choice_is_refused_in_both_modes(env, mode):
    desk = await Desk.open(env, mode)
    home, direct, ordinary = [await desk.thread() for _ in range(3)]
    await change(env.store, "INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,1)",
                 desk.ledger.composite_stream, home)
    await change(env.store, "INSERT INTO v2_thread_direct_starts(thread_id,request_id,operator,intent_digest,launch_json)"
                 " VALUES (?,'direct','operator:fixture','digest','{}')", direct)
    for choice in ({"thread_id": home}, {"thread_id": direct}, {"thread_id": UNKNOWN}, {"thread_id": ""},
                   {"thread_id": "thread:" + ordinary}, {"thread_id": [ordinary]},
                   {"thread_id": ordinary, "no_thread_reason": "Routine check"},
                   {"thread_id": "", "no_thread_reason": "Routine check"},
                   {"no_thread_reason": ""}, {"no_thread_reason": " \n"}, {"no_thread_reason": 7},
                   {"no_thread_reason": "x" * 1025}):
        assert (await code(desk.spawn(**choice))).code == "spawn_thread_invalid", choice
        for form in (desk.once, desk.rule):
            call = desk.schedules.schedule_insert if form == desk.once else desk.schedules.recurring_create
            assert (await code(call(form(**choice)))).code == "spawn_thread_invalid", choice
    await desk.nothing_started()
    assert (await desk.spawn(no_thread_reason="x" * 1024))["type"] == "spawn.ok"
    assert await desk.kept() == {"thread_id": None, "no_thread_reason": "x" * 1024}


@pytest.mark.asyncio
async def test_off_asks_nothing_and_stores_a_given_choice(env):
    desk = await Desk.open(env, "off")
    assert (await desk.ledger.request("setting.get", {"name": SWITCH}, OPERATOR))["value"] == "off"
    assert (await desk.spawn(name="plain"))["type"] == "spawn.ok"
    assert await desk.kept("plain") is None
    identity = await desk.thread()
    await desk.spawn(name="named", thread_id=identity)
    assert await desk.kept("named") == {"thread_id": identity, "no_thread_reason": None}
    inserted = await desk.schedules.schedule_insert(desk.once())
    await desk.schedules.schedule_reschedule(desk.call(
        "schedule.reschedule", schedule_id=inserted["schedule"]["schedule_id"], fires_at_utc=future_time(20)))
    assert "thread_id" not in inserted["schedule"] and "no_thread_reason" not in inserted["schedule"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["off", "invalid"])
async def test_saved_or_damaged_start_pause_survives_initialization(env, stored):
    await env.store.put(SWITCH, stored)
    desk = await Desk.open(env)
    assert not desk.ledger.start_required
    assert (await desk.spawn())["type"] == "spawn.ok"
    assert (await rows(env.store, "SELECT v FROM kv WHERE k=?", SWITCH))[0]["v"] == stored


def test_the_switch_is_on_by_default_and_takes_two_values():
    import thread_tags as tags
    assert tags.DEFAULTS[SWITCH] == "on"
    assert [tags.setting_value(SWITCH, value) for value in ("off", "on")] == ["off", "on"]
    with pytest.raises(ValueError, match="thread_setting_invalid"):
        tags.setting_value(SWITCH, "observe")


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["seat", "old_desk_generation", "operator", "handoff", "host_transfer", "recovery"])
async def test_no_other_start_is_asked(env, who):
    desk = await Desk.open(env)
    msg = desk.start()
    if who == "seat":
        msg = agent(await seat(env.store, "lead", desk.target, assigned=desk.target), spec=desk.target)
    elif who == "old_desk_generation":
        msg["_auth_context"]["session_generation"] = "earlier"
        # This controller entry assumes the caller was authenticated upstream.
        env.monkeypatch.setattr(env.store, "transfer_authority_state", _no_state)
        env.monkeypatch.setattr(env.store, "require_current_actor", _no_state)
    elif who == "operator":
        msg["_auth_context"] = dict(OPERATOR)
    elif who == "handoff":
        msg = desk.start(parent=False, handoff=True, handoff_from_stream_id=desk.caller[0])
    else:
        msg = desk.start(handoff=True, handoff_from_stream_id=desk.caller[0], parent=False) if who == "recovery" else msg
        msg["_auth_context"].update(service_authenticated=True, service_actor={
            "host_transfer": "daemon:host-transfer", "recovery": "daemon:scheduler"}[who])
    assert (await desk.ctl.spawn(msg, HOST))["type"] == "spawn.ok"
    assert await desk.kept() is None


async def _no_state(*_args):
    return None


@pytest.mark.asyncio
async def test_a_resumed_seat_is_not_asked(env):
    from test_spawn_resume import RESUME_ID
    desk = await Desk.open(env)
    asked = desk.ctl.start_threads.refusal
    resumed = desk.start(resume_session_id=RESUME_ID)
    assert await asked(resumed) is None
    resumed.pop("resume_session_id")
    asks_for_both(await asked(resumed))


# ---- scheduled starts ----

@pytest.mark.asyncio
async def test_adding_a_schedule_without_a_choice_is_refused(env):
    desk = await Desk.open(env)
    asks_for_both(await code(desk.schedules.schedule_insert(desk.once())))
    asks_for_both(await code(desk.schedules.recurring_create(desk.rule())))
    await desk.nothing_started()
    assert desk.admitted.admissions == []


@pytest.mark.asyncio
async def test_another_seat_and_a_scheduled_handoff_are_not_asked(env):
    desk = await Desk.open(env)
    other = await seat(env.store, "lead", desk.home, assigned=desk.home)
    for form, call in ((desk.once, desk.schedules.schedule_insert), (desk.rule, desk.schedules.recurring_create)):
        msg = form(from_stream_id=other[0])
        msg["_auth_context"] = agent(other)["_auth_context"]
        reply = await call(msg)
        added = reply.get("schedule") or reply["recurring"]
        assert added["created_by_stream_id"] == other[0]
    handover = (await desk.schedules.schedule_insert(
        desk.once(handoff=True, handoff_from_stream_id=desk.caller[0])))["schedule"]
    await desk.schedules.schedule_reschedule(desk.call(
        "schedule.reschedule", schedule_id=handover["schedule_id"], fires_at_utc=future_time(20)))


@pytest.mark.asyncio
async def test_a_one_time_start_fires_with_its_stored_choice(env):
    desk = await Desk.open(env)
    identity = await desk.thread()
    choices = {"named": {"thread_id": identity}, "none": {"no_thread_reason": "Routine check"}}
    for name, choice in choices.items():
        inserted = await desk.schedules.schedule_insert(desk.once(**choice))
        assert choice.items() <= inserted["schedule"].items()
        assert await desk.counted() == []
        fired = await desk.schedules.schedule_run(desk.call(
            "schedule.run", schedule_id=inserted["schedule"]["schedule_id"]))
        stream = fired["spawn"]["stream_id"]
        assert await desk.kept(stream.split(":", 1)[1]) == {"thread_id": None, "no_thread_reason": None, **choice}
        assert await desk.counted() == ([(stream, "Routine check")] if name == "none" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "on"])
async def test_a_recurring_start_carries_and_counts_its_choice_at_every_fire(env, mode):
    desk = await Desk.open(env, mode)
    created = await desk.schedules.recurring_create(desk.rule(no_thread_reason="Nightly read"))
    assert created["recurring"]["no_thread_reason"] == "Nightly read"
    rid = created["recurring"]["recurring_id"]
    fired = [await desk.fire_rule(rid)]
    assert await desk.counted() == [(fired[0], "Nightly read")]
    # Whether the desk is asked, and who the desk is, was settled when the rule was added.
    desk.server.assistant_composite.config = _with_generation(desk.server.assistant_composite.config, "next")
    fired.append(await desk.fire_rule(rid))
    assert sorted(await desk.counted()) == sorted((stream, "Nightly read") for stream in fired)


def _with_generation(config, generation):
    from dataclasses import replace
    return replace(config, direct_primary_generation=generation)


@pytest.mark.asyncio
async def test_an_edit_keeps_or_replaces_the_stored_choice(env):
    desk = await Desk.open(env)
    identity = await desk.thread()
    once = (await desk.schedules.schedule_insert(desk.once(no_thread_reason="Routine check")))["schedule"]
    rule = (await desk.schedules.recurring_create(desk.rule(no_thread_reason="Routine check")))["recurring"]

    async def edit_once(**extra):
        return (await desk.schedules.schedule_reschedule(desk.call(
            "schedule.reschedule", schedule_id=once["schedule_id"], fires_at_utc=future_time(20), **extra)))["schedule"]

    async def edit_rule(**extra):
        return (await desk.schedules.recurring_update(desk.call(
            "schedule.recurring.update", recurring_id=rule["recurring_id"], **extra)))["recurring"]

    for edited in (await edit_once(), await edit_rule(name="Renamed"), await edit_rule(objective="Other words")):
        assert edited["no_thread_reason"] == "Routine check" and "thread_id" not in edited
    for edit in (edit_once, edit_rule):
        assert (await code(edit(thread_id=UNKNOWN))).code == "spawn_thread_invalid"
        edited = await edit(thread_id=identity)
        assert edited["thread_id"] == identity and "no_thread_reason" not in edited
    fired = await desk.schedules.schedule_run(desk.call("schedule.run", schedule_id=once["schedule_id"]))
    assert (await desk.kept(fired["spawn"]["stream_id"].split(":", 1)[1]))["thread_id"] == identity
    assert (await desk.kept((await desk.fire_rule(rule["recurring_id"])).split(":", 1)[1]))["thread_id"] == identity


@pytest.mark.asyncio
async def test_existing_schedules_without_a_choice_still_fire_after_upgrade(env):
    desk = await Desk.open(env, "off")
    once = (await desk.schedules.schedule_insert(desk.once()))["schedule"]
    rule = (await desk.schedules.recurring_create(desk.rule()))["recurring"]
    await change(env.store, "DELETE FROM kv WHERE k=?", SWITCH)
    await desk.ledger.initialize()
    assert desk.ledger.start_required
    await desk.fire_rule(rule["recurring_id"])
    fired = await desk.schedules.schedule_run(desk.call(
        "schedule.run", schedule_id=once["schedule_id"]))
    assert fired["spawn"]["stream_id"]
    assert await rows(env.store, "SELECT * FROM v2_start_threads") == []


@pytest.mark.asyncio
async def test_an_edit_of_a_schedule_without_a_choice_must_give_one(env):
    desk = await Desk.open(env, "off")
    once = (await desk.schedules.schedule_insert(desk.once()))["schedule"]
    rule = (await desk.schedules.recurring_create(desk.rule()))["recurring"]
    await desk.set(SWITCH, "on")
    move = {"schedule_id": once["schedule_id"], "fires_at_utc": future_time(20)}
    rename = {"recurring_id": rule["recurring_id"], "name": "Renamed"}
    asks_for_both(await code(desk.schedules.schedule_reschedule(desk.call("schedule.reschedule", **move))))
    asks_for_both(await code(desk.schedules.recurring_update(desk.call("schedule.recurring.update", **rename))))
    # A stop, a restart and a fire are not edits.
    for verb in ("pause", "resume"):
        await getattr(desk.schedules, "recurring_" + verb)(desk.call(
            "schedule.recurring." + verb, recurring_id=rule["recurring_id"]))
    await desk.fire_rule(rule["recurring_id"])
    assert await rows(env.store, "SELECT * FROM v2_start_threads") == []
    # An operator's edit is not the desk's. A choice it gives still belongs to the desk's start.
    operator = desk.call("schedule.recurring.update", from_stream_id="operator", **rename)
    operator["_auth_context"] = dict(OPERATOR)
    await desk.schedules.recurring_update(operator)
    await desk.schedules.recurring_update({**operator, "request_id": str(uuid.uuid4()), "no_thread_reason": "Operator's"})
    stream = await desk.fire_rule(rule["recurring_id"])
    assert await desk.counted() == [(stream, "Operator's")]
    choice = {"no_thread_reason": "Routine check"}
    moved = await desk.schedules.schedule_reschedule(desk.call("schedule.reschedule", **move, **choice))
    assert moved["schedule"]["no_thread_reason"] == "Routine check"


@pytest.mark.asyncio
async def test_a_repeated_schedule_request_with_another_choice_conflicts(env):
    desk = await Desk.open(env)
    for call, msg in ((desk.schedules.schedule_insert, desk.once(no_thread_reason="One")),
                      (desk.schedules.recurring_create, desk.rule(no_thread_reason="One"))):
        assert await call(dict(msg)) == await call(dict(msg))
        assert (await code(call({**msg, "no_thread_reason": "Two"}))).code == "request_phase_conflict"


# ---- counted at launch ----

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "on"])
async def test_a_launched_start_without_a_thread_is_counted_once(env, mode):
    desk = await Desk.open(env, mode)
    before = datetime.now(timezone.utc)
    first = await desk.spawn(key="once", no_thread_reason="Routine\ncheck")
    again = await desk.spawn(key="once", no_thread_reason="Routine\ncheck")
    assert again["stream_id"] == first["stream_id"] and desk.tmux.created == 1
    audit = await desk.audit()
    counted = audit["starts_without_thread"]
    entry, = counted["starts"]
    assert counted["total"] == 1
    assert (entry["stream_id"], entry["reason"]) == (first["stream_id"], "Routine\ncheck")
    assert before <= datetime.fromisoformat(entry["launched_at"].replace("Z", "+00:00")) <= datetime.now(timezone.utc)
    assert "front desk starts without a thread 1" in audit["text"]
    assert f"  {entry['launched_at']} {first['stream_id']} — Routine check" in audit["text"].splitlines()
    later = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    assert (await desk.audit(since=later))["starts_without_thread"] == {"total": 0, "starts": []}
    assert (await desk.audit(since=before.isoformat()))["starts_without_thread"] == counted


@pytest.mark.asyncio
async def test_starts_that_are_not_counted(env):
    desk = await Desk.open(env, "off")
    await desk.spawn(name="neither")
    await desk.spawn(name="named", thread_id=await desk.thread())
    other = await seat(env.store, "lead", desk.target, assigned=desk.target)
    await desk.ctl.spawn(agent(other, spec=desk.target, name="helper", no_thread_reason="Helper"), HOST)
    assert await desk.kept("helper") == {"thread_id": None, "no_thread_reason": "Helper"}
    await code(desk.spawn(name="refused", no_thread_reason=" "))
    # Refused by a later check, and a pane that never came up.
    assert (await code(desk.spawn(name="unlinked", spec=None, no_thread_reason="Unlinked"))).code == "work_assignment_required"

    async def broken(*_args, **_kwargs):
        raise VerbError("tmux_failed", "no pane")
    env.monkeypatch.setattr(desk.tmux, "new_session", broken)
    await code(desk.spawn(name="failed", key="failed", no_thread_reason="Failed"))
    assert await desk.kept("failed") is None
    assert await desk.counted() == []


@pytest.mark.asyncio
async def test_a_retry_after_a_failed_launch_counts_the_seat_that_came_up(env):
    desk = await Desk.open(env)
    working = desk.tmux.new_session

    async def broken(*_args, **_kwargs):
        raise VerbError("tmux_failed", "no pane")
    env.monkeypatch.setattr(desk.tmux, "new_session", broken)
    await code(desk.spawn(key="retry", no_thread_reason="Routine check"))
    env.monkeypatch.setattr(desk.tmux, "new_session", working)
    reply = await desk.spawn(key="retry", no_thread_reason="Routine check")
    assert await desk.counted() == [(reply["stream_id"], "Routine check")]


@pytest.mark.asyncio
async def test_a_repeated_request_with_another_choice_conflicts(env):
    desk = await Desk.open(env)
    await desk.spawn(key="once", no_thread_reason="Routine check")
    for choice in ({"no_thread_reason": "Other"}, {"thread_id": await desk.thread()}, {}):
        assert (await code(desk.spawn(key="once", **choice))).code == "idempotency_key_conflict"
    assert len(await desk.counted()) == 1 and desk.tmux.created == 1


@pytest.mark.asyncio
async def test_a_repeat_after_the_switch_goes_on_gets_its_first_answer(env):
    """The start was admitted while nothing was asked. Its repeat is not a new start."""
    desk = await Desk.open(env, "off")
    await change(env.store, "INSERT OR REPLACE INTO kv(k,v) VALUES ('assistant.authority.stream_id','disabled')")
    msg = {**desk.start(key="once"), "request_id": "once", "type": "spawn"}
    first = await desk.server._on_spawn(dict(msg))
    await desk.set(SWITCH, "on")
    again = await desk.server._on_spawn(dict(msg))
    assert first["type"] == "spawn.ok" and again["stream_id"] == first["stream_id"] and desk.tmux.created == 1


@pytest.mark.asyncio
async def test_a_held_start_counts_when_its_release_launches(env):
    desk = await Desk.open(env)
    advisor = await seat(env.store, "advisor", role="advisor")
    msg = {**desk.start(key="held", no_thread_reason="Routine check"), "request_id": "held", "type": "spawn"}
    pending = await desk.server._on_spawn(dict(msg))
    assert pending["type"] == "spawn.pending_ruling" and await desk.counted() == []
    assert (await code(desk.server._on_spawn({**msg, "no_thread_reason": "Other"}))).code == "assistant_ruling_intent_changed"
    ruled = await desk.server._on_assistant_ruling({
        "request_id": "approve", "ruling_request_id": pending["ruling_request_id"], "ruling": "approve",
        "_auth_context": {"token_verified": True, "stream_id": advisor[0], "session_generation": advisor[1]}})
    assert ruled["state"] == "done", ruled
    assert await desk.counted() == [(HOST + ":child", "Routine check")]


@pytest.mark.asyncio
async def test_a_start_held_before_the_switch_is_released_without_a_question(env):
    desk = await Desk.open(env, "off")
    advisor = await seat(env.store, "advisor", role="advisor")
    msg = {**desk.start(key="held"), "request_id": "held", "type": "spawn"}
    pending = await desk.server._on_spawn(dict(msg))
    await desk.set(SWITCH, "on")
    assert (await desk.server._on_spawn(dict(msg)))["ruling_request_id"] == pending["ruling_request_id"]
    ruled = await desk.server._on_assistant_ruling({
        "request_id": "approve", "ruling_request_id": pending["ruling_request_id"], "ruling": "approve",
        "_auth_context": {"token_verified": True, "stream_id": advisor[0], "session_generation": advisor[1]}})
    assert ruled["state"] == "done", ruled


@pytest.mark.asyncio
async def test_the_count_outlives_a_later_start_under_the_same_name(env):
    """A resumed seat overwrites its spawn outcome. The count is its own record."""
    desk = await Desk.open(env)
    await desk.spawn(no_thread_reason="Routine check")
    await env.store.set_spawn_outcome(HOST, "child", "delivered", request_id="resume", reason="not_requested")
    assert await desk.counted() == [(HOST + ":child", "Routine check")]


@pytest.mark.asyncio
async def test_a_failed_count_never_fails_the_launch(env, caplog):
    desk = await Desk.open(env)
    await change(env.store, "DROP TABLE v2_start_threads")
    assert (await desk.spawn(no_thread_reason="Routine check"))["type"] == "spawn.ok"
    outcome, = await rows(env.store, "SELECT state FROM v2_spawn_outcomes")
    assert outcome["state"] == "delivered"
    assert "start_threads" in caplog.text


@pytest.mark.asyncio
async def test_a_start_that_settles_after_a_restart_is_counted(env):
    """The choice waits in the durable intent, so the next daemon's adoption counts it."""
    desk = await Desk.open(env)
    settle = env.store.set_spawn_outcome

    async def stopped(host, name, state, **fields):
        if state == "delivered":
            raise asyncio.CancelledError
        return await settle(host, name, state, **fields)
    env.monkeypatch.setattr(env.store, "set_spawn_outcome", stopped)
    with pytest.raises(asyncio.CancelledError):
        await desk.ctl.spawn({**desk.start(key="late", no_thread_reason="Routine check"), "command": "", "prompt": ""}, HOST)
    assert await desk.counted() == []
    env.monkeypatch.setattr(env.store, "set_spawn_outcome", settle)
    reservation, = await env.store.reservations(include_expired=True)
    desk.ctl.instance_id = "next-daemon"

    async def nonce(*_args):
        return True, reservation["nonce"]
    env.monkeypatch.setattr(desk.ctl, "_tmux_nonce", nonce)
    await change(env.store, "UPDATE v2_stream_reservations SET expires_at=0")
    await desk.ctl.reconcile_spawn_intents()
    outcome, = await rows(env.store, "SELECT state FROM v2_spawn_outcomes")
    assert outcome["state"] == "delivered"
    assert await desk.counted() == [(HOST + ":child", "Routine check")]


class Proof:
    """The event store: it shows the spawn's own prompt after its boundary."""
    async def watermark(self, stream_id):
        return EventWatermark(stream_id, 0, "reachable")

    async def wait(self, stream_id, **_kwargs):
        return EventProof("proven", stream_id, 0, event_id=1, event_ts="2026-12-24T00:00:00Z")

    lookup = wait


@pytest.mark.asyncio
async def test_a_prompted_start_keeps_its_choice_through_the_refresh_before_the_paste(env):
    """The start rewrites its intent before the paste. A daemon that stops after it still counts the seat."""
    desk = await Desk.open(env)
    desk.ctl.hosts, desk.ctl.submission_proof = Peer(desk.tmux), Proof()
    settle = env.store.set_spawn_outcome

    async def stopped(host, name, state, **fields):
        if state == "delivered":
            raise asyncio.CancelledError
        return await settle(host, name, state, **fields)
    env.monkeypatch.setattr(env.store, "set_spawn_outcome", stopped)
    with pytest.raises(asyncio.CancelledError):
        await desk.spawn(host="peer", key="late", prompt="Look.", no_thread_reason="Routine check")
    env.monkeypatch.setattr(env.store, "set_spawn_outcome", settle)
    reservation, = await env.store.reservations(include_expired=True)
    intent = json.loads(reservation["payload"])
    assert intent["brief"] and intent["delivery_receipt"]["proof_watermark_state"] == "reachable"
    assert await desk.counted() == []
    desk.ctl.instance_id = "next-daemon"

    async def nonce(*_args):
        return True, reservation["nonce"]
    env.monkeypatch.setattr(desk.ctl, "_tmux_nonce", nonce)
    await change(env.store, "UPDATE v2_stream_reservations SET expires_at=0")
    for _ in range(2):
        await desk.ctl.reconcile_spawn_intents()
        outcome, = await rows(env.store, "SELECT state,delivery_evidence FROM v2_spawn_outcomes")
        assert outcome["state"] == "delivered"
        assert await desk.counted() == [("peer:child", "Routine check")]


class Transcript(Proof):
    """The agent's saved transcript shows the pasted start, and only that proves the start."""
    def __init__(self, desk):
        self.desk, self.seq, paste = desk, None, desk.tmux.paste

        async def pasted(name, text, *args, **kwargs):
            self.text = text
            return await paste(name, text, *args, **kwargs)

        async def staged(_path, _data):
            return None
        desk.tmux.paste, desk.tmux.stage_text = pasted, staged

    async def says(self, role, text, **message):
        event, = normalize_claude_jsonl_record({
            "type": role, "sessionId": "native", "uuid": text[-8:], "timestamp": iso_now(),
            "message": {"role": role, "content": [{"type": "text", "text": text}], **message}},
            host="peer", session_name="child")
        return await append_ingested_event(self.desk.store, self.desk.server.broadcast, event, recent_limit=100,
                                           sessions=self.desk.sessions)

    async def wait(self, stream_id, **_kwargs):
        if self.seq is None:
            self.seq = await self.says("user", self.text)
            self.summary = self.desk.sessions.get(stream_id)["last_text"]
        return EventProof("proven", stream_id, 0, event_id=self.seq, event_ts="2026-12-24T00:00:00Z")

    lookup = wait


@pytest.mark.asyncio
@pytest.mark.parametrize("settled", ["at once", "after a restart"])
@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("prompt", ["Look. " * 1000, "Look."])
async def test_the_private_start_of_a_thread_leaves_the_summary(env, prompt, private, settled):
    """The start is saved before it counts as delivered, so only afterwards it is known to be private."""
    desk = await Desk.open(env)
    frames, stream, settle = [], "peer:child", env.store.set_spawn_outcome

    async def broadcast(frame):
        frames.append(frame)
    env.monkeypatch.setattr(desk.server, "broadcast", broadcast)
    desk.sessions.set_inventory_emitter(InventoryEmitter(desk.sessions, broadcast))
    desk.ctl.hosts, desk.ctl.submission_proof = Peer(desk.tmux), Transcript(desk)
    proof = desk.ctl.submission_proof
    start = dict(host="peer", key="start", provider="claude", model="claude-opus-5-5", command="", prompt=prompt,
                 **({"thread_id": await desk.thread()} if private else {"no_thread_reason": "Routine check"}))
    if settled == "at once":
        assert (await desk.spawn(**start))["type"] == "spawn.ok"
    else:
        async def stopped(host, name, state, **fields):
            if state == "delivered":
                raise asyncio.CancelledError
            return await settle(host, name, state, **fields)
        env.monkeypatch.setattr(env.store, "set_spawn_outcome", stopped)
        with pytest.raises(asyncio.CancelledError):
            await desk.spawn(**start)
        env.monkeypatch.setattr(env.store, "set_spawn_outcome", settle)
        reservation, = await env.store.reservations(include_expired=True)
        desk.ctl.instance_id = "next-daemon"

        async def nonce(*_args):
            return True, reservation["nonce"]
        env.monkeypatch.setattr(desk.ctl, "_tmux_nonce", nonce)
        await change(env.store, "UPDATE v2_stream_reservations SET expires_at=0")
        await desk.ctl.reconcile_spawn_intents()
    assert await desk.kept()
    # A long start is staged as a file and the chat holds a pointer to it. A short one is there word for word.
    assert ("pentacle-prompt-stage" in proof.summary) is (len(prompt) > 256) is ("Look." not in proof.summary)

    row = desk.sessions.get(stream)
    assert ("last_text" in row, "last_kind" in row) == (not private, not private)
    # An open page already holds the text. The same event comes again with the mark.
    sent = [(frame["event"]["daemon_seq"], frame["event"]["raw"].get("private_thread_start", False))
            for frame in frames if frame["type"] == "chat.event"]
    assert sent == [(proof.seq, False)] + [(proof.seq, True)] * private
    if private:
        # The new summary follows at once. Until then the page would repeat the text from the old one.
        assert frames[-1]["type"] == "session.inventory"
        assert "last_text" not in next(row for row in frames[-1]["sessions"] if row["stream_id"] == stream)
    # The next daemon reads the summary from the saved chat.
    rebuilt, = [row for row in await env.store.list_open_sessions_with_event_summary() if row["stream_id"] == stream]
    assert ("last_text" in rebuilt) is not private

    await proof.says("assistant", "The map is ready.", stop_reason="end_turn")
    assert desk.sessions.get(stream)["last_text"] == "The map is ready."


@pytest.mark.asyncio
@pytest.mark.parametrize("late", ["shadow", "filing"])
async def test_a_ledger_that_fails_after_reading_the_switch_asks_nothing(env, late):
    desk = await Desk.open(env)
    # The next daemon on the same store.
    ledger = assemble_server(store=env.store, sessions=desk.sessions, spawnctl=desk.ctl, local_host=HOST).thread_ledger
    ledger.server.assistant_composite = desk.server.assistant_composite
    read = []

    async def broken(*_args, **_kwargs):
        read.append(ledger.start_required)
        raise RuntimeError("late failure")
    env.monkeypatch.setattr(*((ledger.shadow, "start") if late == "shadow" else (ledger, "reconcile_deferred_tag_filing")), broken)
    await ledger.initialize()
    assert read == [True] and ledger.available is False and ledger.init_error == "RuntimeError: late failure"
    assert desk.ctl.start_threads.ledger is ledger
    assert (await desk.spawn())["type"] == "spawn.ok"


@pytest.mark.asyncio
async def test_off_and_no_choice_cost_no_statement(env):
    """The feature sees the switch and nothing else, and the statements are those of a daemon without it."""
    desk = await Desk.open(env, "off")
    counted = []
    # Any read through this ledger fails the start.
    env.monkeypatch.setattr(desk.ctl.start_threads, "ledger", SimpleNamespace(start_required=False))
    wired = desk.ctl.start_threads, lambda *args: counted.append(args)

    async def statements(name, hooks):
        desk.ctl.start_threads, env.store.on_spawn_delivered = hooks
        seen = []
        for call in (env.store.submit, env.store.read_feature):
            await call(lambda conn: conn.set_trace_callback(seen.append))
        await desk.spawn(name=name)
        await desk.schedules.schedule_insert(desk.once())
        created = await desk.schedules.recurring_create(desk.rule())
        await desk.fire_rule(created["recurring"]["recurring_id"])
        for call in (env.store.submit, env.store.read_feature):
            await call(lambda conn: conn.set_trace_callback(None))
        return {re.sub(r"'(?:[^']|'')*'|\b[\d.]+\b", "?", text) for text in seen}

    await statements("first", (None, None))
    assert await statements("wired", wired) == await statements("without", (None, None))
    assert counted == []


@pytest.mark.asyncio
async def test_an_unreadable_ledger_stops_only_a_start_that_names_a_thread(env):
    desk = await Desk.open(env)
    identity = await desk.thread()

    async def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    env.monkeypatch.setattr(desk.ctl.start_threads, "ledger", SimpleNamespace(
        start_required=True, composite=desk.ledger.composite, composite_stream=desk.ledger.composite_stream,
        store=SimpleNamespace(read_feature=broken)))
    error = await code(desk.spawn(thread_id=identity))
    assert error.code == "thread_ledger_unavailable" and error.extra["retryable"] is True
    await desk.nothing_started()
    assert (await desk.spawn(no_thread_reason="Routine check"))["type"] == "spawn.ok"


def test_a_guarded_start_binds_its_choice():
    import question_guard as guard
    plain = {"objective": "Go"}
    digests = {guard.action_digest(guard.logical_action({**plain, **choice}))
               for choice in ({}, {"thread_id": UNKNOWN}, {"no_thread_reason": "One"}, {"no_thread_reason": "Two"},
                              {"thread_id": UNKNOWN, "home_message_id": "first"},
                              {"thread_id": UNKNOWN, "home_message_id": "second"})}
    assert len(digests) == 6
    assert json.dumps(guard.logical_action(plain)) == json.dumps(plain)


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["rule", "once"])
@pytest.mark.parametrize("status", ["backlog", "blocked", "completed"])
async def test_an_accepted_schedule_keeps_running_when_its_item_leaves_work(env, form, status):
    """Its item and reason were checked when it was added. Only a pause, a cancel or an edit ends it."""
    from _shared.specs_service import SpecResolutionSnapshot

    desk = await Desk.open(env)
    await change(env.store, "INSERT OR REPLACE INTO kv(k,v) VALUES ('thread.home.route.mode','on')")
    reason = dict(no_thread_reason="Daily review")
    if form == "rule":
        identity = (await desk.schedules.recurring_create(desk.rule(**reason)))["recurring"]["recurring_id"]
        await desk.fire_rule(identity)
    else:
        identity = (await desk.schedules.schedule_insert(desk.once(**reason)))["schedule"]["schedule_id"]
    env.monkeypatch.setattr(SpecResolutionSnapshot, "read_spec_status", lambda self, spec_id: status)
    if form == "rule":
        stream = await desk.fire_rule(identity)
    else:
        stream = (await desk.schedules.schedule_run(desk.call("schedule.run", schedule_id=identity)))["spawn"]["stream_id"]
    assert (await desk.kept(stream.split(":", 1)[1]))["no_thread_reason"] == "Daily review"
    # A new start of the desk still needs an item that is being worked on.
    with pytest.raises(VerbError) as refused:
        await desk.spawn(key="by-hand", session_name="by-hand", **reason)
    assert refused.value.code in ("work_item_not_started", "home_work_requires_thread")
