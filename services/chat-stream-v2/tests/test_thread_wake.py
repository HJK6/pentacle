"""Temporary returns through the registered thread record and lifecycle handlers."""

import asyncio
import json
import sqlite3

import pytest

import test_send_semantics
import thread_lifecycle as lifecycle
import thread_record
import thread_tags as tags
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_B, SENDER, _run
from test_thread_direct import prepare
from test_thread_overlap import restart
from test_thread_record import APPEND, PENDING, STATUS, enable, opened, rpc, show

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
FUTURE = "2099-01-01T00:00:00Z"


async def decide(h, identity, action, key, **fields):
    current = await show(h, identity)
    return await rpc(h, "thread." + action, thread_id=identity, request_id=key,
                     expected_revision=current["revision"], reason="Waiting on review", **fields)


async def append(h, identity, key):
    return await rpc(h, APPEND, thread_id=identity, request_id=key, input="Question " + key)


def test_message_wakes_deferred_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        deferred = await decide(h, identity, "defer", "wait", due_at=FUTURE)
        saved = await append(h, identity, "first")
        assert saved["state"] == "saved"
        active = await show(h, identity)
        assert active["state"] == "open"
        assert await append(h, identity, "first") == saved
        assert (await show(h, identity))["revision"] == active["revision"]
        with pytest.raises(VerbError, match="thread_revision_conflict"):
            await rpc(h, "thread.reopen", thread_id=identity, request_id="obsolete", reason="Too late",
                      expected_revision=deferred["revision"])
        assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


async def race(h, monkeypatch, first, second):
    """Hold the second operation at Store writer admission until the first commits."""
    entered, release = asyncio.Event(), asyncio.Event()
    submit = h.store.submit

    async def barrier(fn, **kwargs):
        if asyncio.current_task() is held:
            entered.set()
            await release.wait()
        return await submit(fn, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(h.store, "submit", barrier)
        held = asyncio.create_task(second)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            result = await first
        finally:
            release.set()
            await held
    return result, held.result()


async def events(h, identity):
    return await h.store.read_feature(lambda c: [
        (op, json.loads(data)) for op, data in c.execute("""SELECT operation,decision_json
            FROM v2_thread_events JOIN v2_thread_lifecycle_events USING(sequence)
            WHERE thread_id=? ORDER BY sequence""", (identity,))])


async def settle(h, identity, key, reason=None, *, actor=SEAT_B, generation=None, drop=False, abort=False, replay=False):
    # Model the answer/drop writer's terminal update and settlement in one transaction.
    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            route = thread_record.lookup(conn, key)
            assert route["stream_id"] == "thread:" + identity
            field = "error_code='dropped'" if drop else "answered_by_event_id=123"
            if not replay:
                conn.execute(f"UPDATE {tags.ROUTE_TABLE} SET {field} WHERE dispatch_id=?", (route["dispatch_id"],))
            thread_record.settle_wake(conn, identity, route["event_id"], actor, generation or h.gen[actor],
                                      stay_active_reason=reason)
            if abort:
                raise RuntimeError("abort settlement")

    await h.ledger.write(write)


async def tick(h, now=None):
    def write(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return lifecycle.due(conn, h.ledger.composite_stream, now)
    return await h.ledger.write(write)


def test_only_the_last_wake_request_restores_across_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "ledger.db")))

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        await append(h, identity, "older")
        parked = await decide(h, identity, "defer", "wait", due_at=FUTURE, return_event={"external": "review"})
        await race(h, monkeypatch, append(h, identity, "first"), append(h, identity, "second"))
        await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
        await settle(h, identity, "second", "Too early")
        await restart(h, h.ledger)
        await race(h, monkeypatch, append(h, identity, "third"), settle(h, identity, "first"))
        assert (await show(h, identity))["state"] == "open"
        with pytest.raises(RuntimeError, match="abort settlement"):
            await settle(h, identity, "third", abort=True)
        assert (await show(h, identity))["state"] == "open"
        await enable(h, "off")
        await settle(h, identity, "third", "  ", drop=True)
        await restart(h, h.ledger)
        restored = await show(h, identity)
        assert restored["state"] == "parked" and restored["lead"] is None
        for key in ("due_at", "reason", "return_event"):
            assert restored["return"][key] == parked["return"][key]
        pending = await rpc(h, PENDING, thread_id=identity, request_id="open-work")
        assert [item["request_id"] for item in pending["pending"]] == ["older"]
        await settle(h, identity, "third", drop=True)
        assert (await append(h, identity, "first"))["state"] == "answered"
        assert (await show(h, identity))["revision"] == restored["revision"]
        history = await events(h, identity)
        assert [op for op, _ in history] == ["parked", "reopened", "parked"]
        assert [d.get("missing_reason") for _, d in history] == [None, None, True]
        await enable(h)
        await append(h, identity, "again")
        await settle(h, identity, "older")
        assert (await show(h, identity))["state"] == "open"
        await settle(h, identity, "again")
        assert (await show(h, identity))["state"] == "parked"
        assert sum(d.get("missing_reason", False) for _, d in await events(h, identity)) == 2
        assert len(await tick(h, FUTURE)) == 1
        assert not await tick(h, FUTURE)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("scenario", ["valid", "reassigned", "generation", "blank", "missing"])
def test_only_current_lead_can_keep_active(tmp_path, monkeypatch, scenario):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        await decide(h, identity, "defer", "wait", due_at=FUTURE)
        await append(h, identity, "wake")
        await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
        reason = {"blank": " \n", "missing": None}.get(scenario, "  More work  ")
        settlement = settle(h, identity, "wake", reason, generation="old" if scenario == "generation" else None)
        if scenario == "reassigned":
            await race(h, monkeypatch, rpc(h, "thread.lead.set", thread_id=identity, stream=SENDER), settlement)
        else:
            await settlement
        final = await show(h, identity)
        history = await events(h, identity)
        assert len(history) == 3
        if scenario == "valid":
            assert final["state"] == "open" and final["lead"]["stream_id"] == SEAT_B
            assert history[-1][1]["reason"] == "More work"
            assert not await tick(h, FUTURE)
        else:
            assert final["state"] == "parked" and final["return"]["missing_reason"] is True
            assert final["return"]["reason"] == "Waiting on review"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("first", ["message", "scheduler", "manual"])
def test_deadline_has_one_activation(tmp_path, monkeypatch, first):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        await decide(h, identity, "defer", "wait", due_at=FUTURE)
        stamp = tags.timestamp
        deadline = tags.instant(FUTURE)
        monkeypatch.setattr(tags, "timestamp", lambda value=None: stamp(value or deadline))
        message = append(h, identity, "wake")
        if first == "manual":
            await race(h, monkeypatch, decide(h, identity, "reopen", "now"), message)
        elif first == "message":
            await race(h, monkeypatch, message, tick(h))
        else:
            await race(h, monkeypatch, tick(h), message)
        await settle(h, identity, "wake")
        assert not await tick(h)
        assert (await show(h, identity))["state"] == "open"
        history = await events(h, identity)
        assert [op for op, _ in history] == ["parked", "reopened"]
        assert history[-1][1]["action"] == ("thread.reopen" if first == "manual" else "due_return")

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("override", ["defer", "reopen", "finish", "scheduled", "elapsed", "trigger"])
def test_override_prevents_stale_restoration(tmp_path, monkeypatch, override):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity, other = await opened(h), await opened(h, "Dependency")
        await enable(h)
        trigger = {"thread_id": other, "state": "finished"}
        await decide(h, identity, "defer", "wait", due_at=FUTURE, return_event=trigger)
        saved = await append(h, identity, "wake")
        if override == "finish":
            # Close only after the real final. A late callback cannot restore through it.
            from test_thread_answer import ANSWER, answer, bind, seat
            sequence = await bind(h, identity)
            await rpc(h, ANSWER, seat(h), request_id="final", stay_active_reason="Ready to close",
                      **answer(saved, sequence))
        resolution = settle(h, identity, "wake", replay=override == "finish")
        if override == "elapsed":
            stamp = tags.timestamp
            deadline = tags.instant(FUTURE)
            monkeypatch.setattr(tags, "timestamp", lambda value=None: stamp(value or deadline))
            await resolution
        else:
            if override == "scheduled":
                action = tick(h, FUTURE)
            elif override == "trigger":
                action = decide(h, other, "finish", "dependency", evidence="receipt")
            else:
                fields = {"defer": {"due_at": "2100-01-01"}, "finish": {"evidence": "receipt"}}
                action = decide(h, identity, override, "replacement", **fields.get(override, {}))
            await race(h, monkeypatch, action, resolution)
        final = await show(h, identity)
        history = await events(h, identity)
        assert [op for op, _ in history].count("reopened") == 1
        assert not any(d.get("missing_reason") for _, d in history)
        assert not await tick(h, FUTURE)
        if override == "defer":
            assert final["state"] == "parked" and final["return"]["due_at"].startswith("2100-01-01")
            assert len(await tick(h, "2100-01-01")) == 1
        elif override == "finish":
            assert final["state"] == "finished"
        else:
            assert final["state"] == "open"
            assert history[-1][1]["action"] == ("thread.reopen" if override == "reopen" else "due_return")
            if override == "trigger":
                assert history[-1][1]["trigger_sequence"]

    _run(tmp_path, journey, front_desk=True)


def test_rollback_legacy_replay_and_preexisting_settlement_do_not_wake(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        saved = await append(h, identity, "old")
        parked = await decide(h, identity, "defer", "wait", due_at=FUTURE)
        assert (await show(h, identity))["append_protocol"] == "composite_v1"
        assert (await show(h, identity, append_protocol="composite_v2"))["append_protocol"] == "composite_v2"
        with pytest.raises(VerbError, match="thread_transition_invalid"):
            await rpc(h, "thread.append.v1", thread_id=identity, request_id="legacy", input="No wake",
                      expected_lead={"stream_id": SEAT_B, "generation": h.gen[SEAT_B]})
        assert await append(h, identity, "old") == saved
        await settle(h, identity, "old")
        await enable(h, "off")
        with pytest.raises(VerbError, match="thread_append_v2_disabled"):
            await append(h, identity, "new")
        await enable(h)
        assert (await show(h, identity))["revision"] == parked["revision"]

        def abort(conn):
            conn.execute("""CREATE TRIGGER fail_filing BEFORE INSERT ON v2_thread_tags
                WHEN NEW.subject_kind='operator_message' BEGIN SELECT RAISE(ABORT,'rollback-wake'); END""")

        await h.ledger.write(abort)
        with pytest.raises(sqlite3.IntegrityError, match="rollback-wake"):
            await append(h, identity, "new")
        lookup = await rpc(h, STATUS, thread_id=identity, request_id="lookup", original_request_id="new")
        assert lookup["state"] == "unknown"
        after = await show(h, identity)
        assert after["revision"] == parked["revision"] and after["return"] == parked["return"]
        await h.ledger.write(lambda c: c.execute("DROP TRIGGER fail_filing"))
        assert (await append(h, identity, "new"))["state"] == "saved"
        assert [op for op, _ in await events(h, identity)] == ["parked", "reopened"]

    _run(tmp_path, journey, front_desk=True)


def test_message_after_settlement_starts_new_wake_and_keeps_event_trigger(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity, other = await opened(h), await opened(h, "Dependency")
        await enable(h)
        trigger = {"thread_id": other, "state": "finished"}
        await decide(h, identity, "defer", "wait", return_event=trigger)
        await append(h, identity, "first")
        await race(h, monkeypatch, settle(h, identity, "first"), append(h, identity, "second"))
        await settle(h, identity, "first")
        assert (await show(h, identity))["state"] == "open"
        await settle(h, identity, "second")
        deferred = (await show(h, identity))["return"]
        assert deferred["due_at"] is None and deferred["return_event"] == trigger
        assert [op for op, _ in await events(h, identity)] == [
            "parked", "reopened", "parked", "reopened", "parked",
        ]
        assert not await tick(h, FUTURE)
        await decide(h, other, "finish", "completed", evidence="receipt")
        await decide(h, other, "reopen", "resume")
        returned, = await tick(h)
        assert returned["thread_id"] == identity and returned["trigger_sequence"]
        assert not await tick(h)

    _run(tmp_path, journey, front_desk=True)
