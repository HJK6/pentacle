"""Schedule and consent polls read on the feature reader and keep their writer work.

Each pass keeps its cadence. Idle passes take no writer turn; due work runs the same
writer transactions, with the same rows, as when the due reads ran on the writer;
and every reader answer matches the same read run on the writer.
"""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import time

import pytest

import store_call_diag
import window_schedule
from test_consent_host_offers import setup
from test_consent_push import PROJECT, fields
from test_lifecycle_authority import scenario
from test_recurring_schedule import OCCURRENCE, OCCURRENCE_ISO, create_rule, force_next
from test_store_reader import record_calls
from test_window_schedule_contract import harness, run, schedule_insert

SCHEDULE_DUE = {"WindowSchedule.run_forever.locals.due", "WindowSchedule.materialise_due_recurring.locals.due"}
CONSENT_DUE = {"Store.consent_expire.locals.due", "Store.consent_push_due.locals.due"}
RECOVER_SCAN = "WindowSchedule.recover.locals.scan"
PASSES = 5


class StopPasses(BaseException):
    """Ends `run_forever` at its poll sleep; no pass catches a BaseException."""


class Cadence:
    """`window_schedule.asyncio` that counts poll sleeps and stops after `passes`."""

    def __init__(self, interval, passes):
        self.interval, self.left, self.delays = interval, passes, []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay, *args):
        if delay != self.interval:
            return await asyncio.sleep(delay, *args)
        self.delays.append(delay)
        self.left -= 1
        if self.left == 0:
            raise StopPasses
        await asyncio.sleep(0)


def run_passes(monkeypatch, surface, passes):
    cadence = Cadence(surface.poll_interval_s, passes)
    monkeypatch.setattr(window_schedule, "asyncio", cadence)
    with pytest.raises(StopPasses):
        run(surface.run_forever())
    assert cadence.delays == [0.5] * passes


def reads_on_writer(monkeypatch, store):
    """The earlier shape: every feature read runs as a writer submit."""
    monkeypatch.setattr(store, "read_feature", lambda fn, **_: store.submit(fn))


def answers_on_both(monkeypatch, store):
    """Each feature read is run again on the writer at once; returns (name, reader, writer)."""
    answers = []
    read = store.read_feature

    async def both(fn, **kwargs):
        answer = await read(fn, **kwargs)
        answers.append((store_call_diag.call_name(fn), answer, await store.submit(fn)))
        return answer

    monkeypatch.setattr(store, "read_feature", both)
    return answers


def flush(conn):
    return None


async def writer_calls(store, seen):
    """Writer calls so far: the writer records a call just after answering it, so a
    flush through the same queue lands every earlier record first."""
    await store.submit(flush)
    return [name for name in seen[store.call_diag] if name != store_call_diag.call_name(flush)]


def schedule_rows(store):
    def read(conn):
        return {
            "schedules": sorted(tuple(row) for row in conn.execute(
                "SELECT state,generation FROM v2_schedules")),
            "dispatches": sorted(tuple(row) for row in conn.execute(
                "SELECT generation,phase FROM v2_schedule_dispatches")),
            "recurring": sorted(tuple(row) for row in conn.execute(
                "SELECT state,next_fire_at_utc,generation,missed_count,last_fired_at_utc FROM v2_recurring_schedules")),
            "receipts": sorted(tuple(row) for row in conn.execute(
                "SELECT surface,verb,phase,actor_kind FROM v2_operation_receipts")),
        }
    return run(store.submit(read))


def schedule_world(tmp_path, kind):
    tmp_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    store, _sessions, _comms, spawn, surface = harness(tmp_path)
    future = schedule_insert(surface)["schedule"]["schedule_id"]
    rule = create_rule(surface)["recurring_id"]
    if kind == "schedule":
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        run(store.submit(lambda conn: (conn.execute(
            "UPDATE v2_schedules SET fires_at_utc=? WHERE schedule_id=?", (past, future)), conn.commit())))
    elif kind == "recurring":
        force_next(store, rule, OCCURRENCE_ISO)
    return store, spawn, surface


def schedule_pass(monkeypatch, surface, kind):
    if kind == "recurring":
        assert run(surface.materialise_due_recurring(now=OCCURRENCE + timedelta(seconds=5))) == 1
    else:
        run_passes(monkeypatch, surface, 1 if kind == "schedule" else PASSES)


def test_idle_schedule_passes_take_no_writer_turn_after_recover(tmp_path, monkeypatch):
    store, _spawn, surface = schedule_world(tmp_path, "idle")
    try:
        seen = record_calls(monkeypatch)
        run_passes(monkeypatch, surface, PASSES)
        assert run(writer_calls(store, seen)) == [RECOVER_SCAN]
        # recover() ends with one boot pass over the recurring rules.
        assert Counter(seen[store.feature_read_diag]) == Counter({
            "WindowSchedule.run_forever.locals.due": PASSES,
            "WindowSchedule.materialise_due_recurring.locals.due": PASSES + 1})
    finally:
        store.stop()


@pytest.mark.parametrize("kind", ["schedule", "recurring"])
def test_due_schedule_work_runs_the_same_writer_transactions_and_rows(tmp_path, monkeypatch, kind):
    worlds = {}
    for label in ("reader", "writer"):
        store, spawn, surface = schedule_world(tmp_path / label, kind)
        try:
            with monkeypatch.context() as patch:
                seen = record_calls(patch)
                if label == "writer":
                    reads_on_writer(patch, store)
                schedule_pass(patch, surface, kind)
                worlds[label] = (run(writer_calls(store, seen)), list(seen[store.feature_read_diag]),
                                 schedule_rows(store), len(spawn.calls))
        finally:
            store.stop()
    writer, reader, rows, spawns = worlds["reader"]
    earlier_writer, _, earlier_rows, earlier_spawns = worlds["writer"]
    assert writer == [name for name in earlier_writer if name not in SCHEDULE_DUE]
    assert len(writer) < len(earlier_writer)
    assert (rows, spawns) == (earlier_rows, earlier_spawns)
    assert set(reader) <= SCHEDULE_DUE and reader
    assert spawns == (1 if kind == "schedule" else 0)
    if kind == "schedule":
        assert ("fired", 1) in rows["schedules"] and rows["dispatches"] == [(1, "spawn_delivered")]
    else:
        assert ("schedule", "schedule.recurring.materialise", "row_committed", "service") in rows["receipts"]
        assert rows["recurring"][0][2] == 2


@pytest.mark.parametrize("kind", ["idle", "schedule", "recurring"])
def test_schedule_reader_answers_match_the_writer(tmp_path, monkeypatch, kind):
    store, _spawn, surface = schedule_world(tmp_path, kind)
    try:
        answers = answers_on_both(monkeypatch, store)
        schedule_pass(monkeypatch, surface, kind)
        assert answers and {name for name, *_ in answers} <= SCHEDULE_DUE
        assert [(name, reader) for name, reader, _ in answers] == [(name, writer) for name, _, writer in answers]
        assert any(reader for _, reader, _ in answers) == (kind != "idle")
    finally:
        store.stop()


async def consent_world(env, tmp_path, kind):
    """Consent rows for one timer state. Idle: nothing is due, though rows exist."""
    a, b = await setup(env, tmp_path)
    if kind in {"idle", "challenge"}:
        await a.enroll(); await env.open('assistant', role='lead')
        intent = (await a.call('consent.request', action='lifecycle.designate', target_stream_id='node-a:assistant',
            target_generation=await env.gen('assistant'), expected_revision=0, reason='timers'))['intent']
        challenge = (await a.call('consent.open', intent_id=intent['request_id'], key_id=a.key_id))['challenge']
        deadline = time.time() + (3600 if kind == "idle" else -5)

        def leave_challenge(conn):
            conn.execute("UPDATE v2_consent_intents SET state='accepted' WHERE request_id=?", (intent['request_id'],))
            conn.execute("UPDATE v2_consent_challenges SET expires_at=? WHERE challenge_id=?", (deadline, challenge['challenge_id']))
            conn.commit()
        await env.store.submit(leave_challenge)
    if kind in {"idle", "push"}:
        await b.call('consent.push_register', **fields('ExpoPushToken[one]'))
        offer = await b.offer()
        if kind == "idle":
            await b.call('consent_key.decline', offer_id=offer['offer_id'])
            await env.store.submit(lambda conn: (conn.execute(
                'UPDATE v2_consent_push_jobs SET next_at=?', (time.time() + 3600,)), conn.commit()))
    return a


async def consent_tick(env, registry):
    """The store work of one consent loop tick."""
    expired = await env.store.consent_expire(registry, env.sessions.assistant.role)
    jobs = await env.store.consent_push_due(registry, env.sessions.assistant.role)
    return expired, jobs


async def consent_rows(store):
    def read(conn):
        return {table: sorted(tuple(row) for row in conn.execute(f"SELECT state FROM {table}"))
                for table in ("v2_consent_offers", "v2_consent_intents", "v2_consent_challenges", "v2_consent_push_jobs")}
    return await store.submit(read)


def test_idle_consent_ticks_take_no_writer_turn(tmp_path, monkeypatch):
    monkeypatch.setenv('EXPO_PROJECT_ID', PROJECT)

    async def check(env):
        a = await consent_world(env, tmp_path, "idle")
        assert set(await consent_rows(env.store)) and any((await consent_rows(env.store)).values())
        seen = record_calls(monkeypatch)
        for _ in range(PASSES):
            assert await consent_tick(env, a.registry) == ([], [])
        assert await writer_calls(env.store, seen) == []
        assert Counter(seen[env.store.feature_read_diag]) == Counter(list(CONSENT_DUE) * PASSES)
    scenario(check, path=str(tmp_path / 'consent.sqlite3'))


@pytest.mark.parametrize("kind", ["challenge", "push"])
def test_due_consent_work_runs_the_same_writer_transactions_and_rows(tmp_path, monkeypatch, kind):
    monkeypatch.setenv('EXPO_PROJECT_ID', PROJECT)
    worlds = {}

    def world(label):
        async def check(env):
            a = await consent_world(env, tmp_path / label, kind)
            with monkeypatch.context() as patch:
                seen = record_calls(patch)
                if label == "writer":
                    reads_on_writer(patch, env.store)
                expired, jobs = await consent_tick(env, a.registry)
            worlds[label] = (await writer_calls(env.store, seen), list(seen[env.store.feature_read_diag]),
                             await consent_rows(env.store), len(expired), [job['kind'] for job in jobs])
        (tmp_path / label).mkdir(mode=0o700)
        scenario(check, path=str(tmp_path / label / 'consent.sqlite3'))

    world("reader"); world("writer")
    writer, reader, rows, expired, jobs = worlds["reader"]
    earlier_writer, _, earlier_rows, earlier_expired, earlier_jobs = worlds["writer"]
    assert writer == [name for name in earlier_writer if name not in CONSENT_DUE]
    assert (rows, expired, jobs) == (earlier_rows, earlier_expired, earlier_jobs)
    assert sorted(reader) == sorted(CONSENT_DUE)
    if kind == "challenge":
        assert ("expired",) in rows["v2_consent_challenges"]
        assert writer[0] == "Store.consent_expire.locals._op"
    else:
        assert jobs == ["enrollment"]
        assert "Store.consent_push_due.locals._op" in writer


@pytest.mark.parametrize("kind", ["idle", "challenge", "push"])
def test_consent_reader_answers_match_the_writer(tmp_path, monkeypatch, kind):
    monkeypatch.setenv('EXPO_PROJECT_ID', PROJECT)

    async def check(env):
        a = await consent_world(env, tmp_path, kind)
        answers = answers_on_both(monkeypatch, env.store)
        await consent_tick(env, a.registry)
        assert sorted(name for name, *_ in answers) == sorted(CONSENT_DUE)
        assert [(name, reader) for name, reader, _ in answers] == [(name, writer) for name, _, writer in answers]
        assert any(reader for _, reader, _ in answers) == (kind != "idle")
    scenario(check, path=str(tmp_path / 'consent.sqlite3'))


def test_a_reader_error_runs_the_writer_probe_and_transaction(tmp_path, monkeypatch):
    async def check(env):
        await consent_world(env, tmp_path, "challenge")
        seen = record_calls(monkeypatch)

        async def broken(fn, **_):
            raise RuntimeError("reader unavailable")
        monkeypatch.setattr(env.store, "read_feature", broken)
        registry = env.server.operator_credential_registry
        expired, jobs = await consent_tick(env, registry)
        assert (expired, jobs) == ([], [])
        assert await writer_calls(env.store, seen) == ["Store.consent_expire.locals._op", "Store.consent_push_due.locals._op"]
        assert ("expired",) in (await consent_rows(env.store))["v2_consent_challenges"]
    scenario(check, path=str(tmp_path / 'consent.sqlite3'))
