"""Unit coverage for the explicit, manual event.push target-pin window step."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sqlite3
from types import SimpleNamespace

import pytest

from tools import event_push_pin
from pin_fixtures import follow, pin_wall_clock, prior_runtime, runtime
from store import (
    EVENT_PUSH_TARGET_SHA_KEY,
    EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY,
    Store,
)


PREVIOUS = "a" * 40
TARGET = "b" * 40


async def _all_ready(store, participants, *args, **kwargs):
    return {row["host"]: {"ready": True, "required": True} for row in participants}


def test_stage_records_previous_before_target_and_reads_back() -> None:
    async def go() -> None:
        store = Store(":memory:")
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            writes: list[tuple[str, str]] = []
            put = store.put

            async def traced_put(key: str, value: str) -> None:
                writes.append((key, value))
                await put(key, value)

            store.put = traced_put  # type: ignore[method-assign]
            assert await store.stage_event_push_target_sha(TARGET) == PREVIOUS
            assert writes == [
                (EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, PREVIOUS),
                (EVENT_PUSH_TARGET_SHA_KEY, TARGET),
            ]
            assert await store.get(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY) == PREVIOUS
            assert await store.get(EVENT_PUSH_TARGET_SHA_KEY) == TARGET
        finally:
            store.stop()

    asyncio.run(go())


def test_stage_rejects_invalid_sha_but_ignores_retired_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> None:
        store = Store(":memory:")
        store.start()
        try:
            with pytest.raises(ValueError, match="exact 40-character"):
                await store.stage_event_push_target_sha("not-a-sha")
            monkeypatch.setenv("PENTACLE_EVENT_PUSH_TARGET_SHA", TARGET)
            assert await store.stage_event_push_target_sha(TARGET) is None
            assert await store.get(EVENT_PUSH_TARGET_SHA_KEY) == TARGET
        finally:
            store.stop()

    asyncio.run(go())


def test_rollback_restores_the_durable_captured_previous_pin() -> None:
    async def go() -> None:
        store = Store(":memory:")
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.stage_event_push_target_sha(TARGET)
            assert await store.rollback_event_push_target_sha() == PREVIOUS
            assert await store.get(EVENT_PUSH_TARGET_SHA_KEY) == PREVIOUS
        finally:
            store.stop()

    asyncio.run(go())


def test_rollback_refuses_without_a_captured_previous_pin() -> None:
    async def go() -> None:
        store = Store(":memory:")
        store.start()
        try:
            with pytest.raises(RuntimeError, match="no captured previous"):
                await store.rollback_event_push_target_sha()
        finally:
            store.stop()

    asyncio.run(go())


@pytest.mark.parametrize("rows, accepted", [
    ([{"host": "workstation", "class": "untested", "reason": "quota_exhausted", "reset_at": "2030-01-01T12:00:00Z"}], True),
    ([], True),
    ([{"host": "workstation", "class": "critical", "reason": "spawn_failed"}], False),
    ([{"host": "workstation", "class": "untested", "reason": "host_offline"}], False),
    ([{"host": "workstation", "class": "untested", "reason": "quota_exhausted"},
      {"host": "workstation", "class": "critical", "reason": "spawn_failed"}], False),
])
def test_stage_consumes_actual_smoke_exit_and_json_contract(tmp_path, monkeypatch, capsys, rows, accepted):
    """Use actual smoke.main output; only its provider-spawning matrix is isolated."""
    import contextlib
    import io
    import subprocess
    from tools import spawn_fleet_smoke

    machine_file = tmp_path / "machines.json"
    machine_file.write_text(json.dumps({"machines": [{"name": "workstation", "ssh_target": None}]}))
    monkeypatch.setenv("PENTACLE_MACHINES_FILE", str(machine_file))
    monkeypatch.delenv("PENTACLE_MACHINES_JSON", raising=False)
    monkeypatch.delenv("PENTACLE_SMOKE_HOSTS", raising=False)
    monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", ("workstation",))
    # This slice measures peer/smoke outcomes; the CLI suite exercises real evidence.
    monkeypatch.setattr(event_push_pin, "_load_gate_evidence", lambda path, sha: {"sha": sha})
    rows = [{"provider": "codex", "prompt_mode": "promptless", **row} for row in rows]
    def complete_matrix(*args, evidence, **kwargs):
        reported = {(row["host"], row["provider"], row["prompt_mode"]) for row in rows}
        evidence.extend({"host": host, "provider": provider, "prompt_mode": mode, "outcome": "passed"}
                        for host, provider, mode in args[3] if (host, provider, mode) not in reported)
        return rows
    monkeypatch.setattr(spawn_fleet_smoke, "run_matrix", complete_matrix)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = spawn_fleet_smoke.main(['ws://fixture', 'workstation'])
    smoke = subprocess.CompletedProcess([], code, output.getvalue(), "")
    monkeypatch.setattr(event_push_pin.subprocess, "run", lambda *a, **k: smoke)
    follow(monkeypatch, Store, ("workstation",))

    async def go():
        db = str(tmp_path / "sessions.db")
        store = Store(db)
        store.start()
        try:
            await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(PREVIOUS)))
        finally:
            store.stop()
        if not accepted:
            with pytest.raises(RuntimeError):
                await event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / "gate.json")
            return
        result = await event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / "gate.json")
        assert result["action"] == "stage" and result["readback"] == TARGET
        assert result["quota_exhausted"] == rows

    asyncio.run(go())
    if accepted and rows:
        assert "quota exhausted" in capsys.readouterr().err


def test_stage_fails_closed_with_last_runtime_state_when_a_satellite_never_follows(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", ("workstation",))
    # This slice measures peer/smoke outcomes; the CLI suite exercises real evidence.
    monkeypatch.setattr(event_push_pin, "_load_gate_evidence", lambda path, sha: {"sha": sha})
    async def go() -> None:
        db = str(tmp_path / "sessions.db")
        store = Store(db)
        store.start()
        try:
            for host in event_push_pin.SATELLITE_HOSTS:
                await store.put(
                    f"event_push.runtime.{host}",
                    json.dumps(prior_runtime(PREVIOUS)),
                )
        finally:
            store.stop()

        monkeypatch.setattr(event_push_pin, "SATELLITE_READBACK_DEADLINE_SECONDS", 0.01)
        with pytest.raises(RuntimeError) as raised:
            await event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / "gate.json")
        message = str(raised.value)
        assert TARGET in message
        assert PREVIOUS in message
        assert '"process_state": "connected"' in message

    asyncio.run(go())


@pytest.mark.parametrize("returncode, output", [
    (0, ""), (2, "not-json"), (0, "[]"),
    (2, '{"ok":false,"status":"UNTESTED","failures":[],"untested":[]}'),
    (0, '{"ok":true,"status":"PASS","failures":[{"reason":"spawn_failed"}],"untested":[]}'),
    (2, '{"ok":false,"status":"UNTESTED","failures":[],"untested":[null]}'),
    (1, '{"ok":true,"status":"PASS","failures":[],"untested":[]}'),
])
def test_smoke_malformed_or_contradictory_results_fail_closed(returncode, output):
    import subprocess
    with pytest.raises(RuntimeError, match="post-deploy spawn smoke failed"):
        event_push_pin._smoke_quota_note(subprocess.CompletedProcess([], returncode, output, ""))


def test_restage_preserves_original_rollback_pin():
    async def run():
        store = Store(':memory:')
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            assert await store.stage_event_push_target_sha(TARGET) == PREVIOUS
            assert await store.stage_event_push_target_sha(TARGET) == PREVIOUS
            assert await store.rollback_event_push_target_sha() == PREVIOUS
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('missing', ['incarnation', 'admitted', 'useful_events', 'recovery_pending', 'recovery_gaps'])
def test_boot_telemetry_cannot_substitute_for_useful_drained_delivery(tmp_path, monkeypatch, missing):
    async def run():
        store = Store(':memory:')
        store.start()
        try:
            row = runtime(TARGET)
            row[missing] = {'incarnation': 'prior-boot', 'admitted': False, 'useful_events': 0,
                            'recovery_pending': 1, 'recovery_gaps': [{'reason': 'missing-source'}]}[missing]
            await store.put('event_push.runtime.workstation', json.dumps(row))
            participants = [{'host': 'workstation', 'required': True, 'online': True, 'previous_incarnation': 'prior-boot'}]
            with pytest.raises(RuntimeError, match='activation deadline'):
                await event_push_pin._observe(store, participants, TARGET, 0,
                    asyncio.get_running_loop().time() + 0.001, useful=True)
        finally:
            store.stop()
    asyncio.run(run())


def test_optional_offline_stays_partial_and_canary_is_only_affected_codex(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(event_push_pin, 'SATELLITE_HOSTS', ('workstation', 'optional'))
    monkeypatch.setattr(event_push_pin, 'OPTIONAL_SATELLITE_HOSTS', ('optional',))
    monkeypatch.setattr(event_push_pin, '_load_gate_evidence', lambda path, sha: {'sha': sha})
    commands = []
    def smoke(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps({
            'ok': True, 'status': 'PASS', 'failures': [], 'untested': []}), '')
    monkeypatch.setattr(event_push_pin.subprocess, 'run', smoke)
    follow(monkeypatch, Store, ('workstation',))
    async def run():
        db = str(tmp_path / 'sessions.db')
        store = Store(db)
        store.start()
        try:
            await store.put('event_push.target_sha', PREVIOUS)
            await store.put('event_push.runtime.workstation', json.dumps(prior_runtime(PREVIOUS)))
        finally:
            store.stop()
        result = await event_push_pin._run(db, stage=TARGET, rollback=False,
            gate_evidence=tmp_path / 'gate.json', url='ws://owned-fixture')
        assert result['status'] == 'PARTIAL' and result['pending'] == ['optional']
        assert len(commands) == 1 and commands[0][2:4] == ['ws://owned-fixture', 'workstation']
        assert commands[0][4] == '--test-profile-snapshot'
        assert result['test_profile'] == event_push_pin.resolve_test_profile()
    asyncio.run(run())


@pytest.mark.parametrize('row', ['absent', 'stale', 'malformed'])
def test_required_satellite_not_pushing_now_refuses_before_stage(tmp_path, monkeypatch, row):
    """The live runtime row replaces the hand-built receipt: a required peer must be pushing now."""
    monkeypatch.setattr(event_push_pin, 'SATELLITE_HOSTS', ('workstation',))
    monkeypatch.setattr(event_push_pin, '_load_gate_evidence', lambda path, sha: {'sha': sha})
    async def run():
        db = str(tmp_path / 'sessions.db')
        seeded = Store(db)
        seeded.start()
        await seeded.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
        await seeded.put(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, 'c' * 40)
        if row != 'absent':
            await seeded.put('event_push.runtime.workstation',
                             '{' if row == 'malformed' else json.dumps({**prior_runtime(PREVIOUS), 'observed_at_epoch': 1}))
        seeded.stop()
        async def forbidden_writer(*args, **kwargs):
            pytest.fail('pin writer reached without a live required satellite')
        monkeypatch.setattr(Store, 'stage_event_push_target_sha', forbidden_writer)
        with pytest.raises(ValueError, match='required satellite workstation'):
            await event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / 'gate.json')
        store = Store(db)
        store.start()
        try:
            assert await store.get(EVENT_PUSH_TARGET_SHA_KEY) == PREVIOUS
            assert await store.get(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY) == 'c' * 40
        finally:
            store.stop()
    asyncio.run(run())


def test_online_required_satellite_with_recovery_gaps_refuses_before_stage(tmp_path, monkeypatch):
    """It refuses to self-update while gapped, and a moved pin would refuse its pushes.
    An optional host never vetoes; its gaps are carried (test_event_push_obligation_carry)."""
    monkeypatch.setattr(event_push_pin, 'SATELLITE_HOSTS', ('workstation',))
    monkeypatch.setattr(event_push_pin, 'OPTIONAL_SATELLITE_HOSTS', ())
    monkeypatch.setattr(event_push_pin, '_load_gate_evidence', lambda path, sha: {'sha': sha})
    async def run():
        db = str(tmp_path / 'sessions.db')
        seeded = Store(db)
        seeded.start()
        await seeded.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
        await seeded.put('event_push.runtime.workstation', json.dumps(
            {**prior_runtime(PREVIOUS), 'recovery_gaps': [{'stream_id': 'h:s', 'reason': 'source_file_replaced'}]}))
        seeded.stop()
        async def forbidden_writer(*args, **kwargs):
            pytest.fail('pin writer reached with a gapped satellite')
        monkeypatch.setattr(Store, 'stage_event_push_target_sha', forbidden_writer)
        with pytest.raises(ValueError, match='workstation reports recovery gaps'):
            await event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / 'gate.json')
    asyncio.run(run())


def _repeat_pin(tmp_path, monkeypatch, rows, *, restarts=()):
    """Stage TARGET while it is already pinned; only `restarts` hosts boot again."""
    monkeypatch.setattr(event_push_pin, 'SATELLITE_HOSTS', tuple(rows))
    monkeypatch.setattr(event_push_pin, 'OPTIONAL_SATELLITE_HOSTS', tuple(h for h in rows if h == 'optional'))
    monkeypatch.setattr(event_push_pin, '_load_gate_evidence', lambda path, sha: {'sha': sha})
    monkeypatch.setattr(event_push_pin, 'SATELLITE_READBACK_DEADLINE_SECONDS', 0.01)
    canaried = []
    def smoke(command, **kwargs):
        canaried.append(command[3])
        return subprocess.CompletedProcess(command, 0, json.dumps({
            'ok': True, 'status': 'PASS', 'failures': [], 'untested': []}), '')
    monkeypatch.setattr(event_push_pin.subprocess, 'run', smoke)
    follow(monkeypatch, Store, restarts)

    async def run():
        db = str(tmp_path / 'sessions.db')
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)
            for host, row in rows.items():
                await store.put(f'event_push.runtime.{host}', json.dumps(row))
        finally:
            store.stop()
        return await event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / 'gate.json')

    return asyncio.run(run()), canaried


def test_repeating_a_pin_a_required_peer_already_runs_demands_no_restart(tmp_path, monkeypatch):
    result, canaried = _repeat_pin(tmp_path, monkeypatch, {'workstation': runtime(TARGET)})
    assert result['status'] == 'PASS' and result['pending'] == []
    assert canaried == ['workstation']


def test_repeating_a_pin_an_optional_peer_already_runs_demands_no_restart(tmp_path, monkeypatch):
    on_target = {**runtime(TARGET), 'target_sha': TARGET, 'observation_generation': 'fixture'}
    result, _ = _repeat_pin(tmp_path, monkeypatch, {'workstation': prior_runtime(TARGET), 'optional': on_target},
                            restarts=('workstation',))
    assert result['reasons'] == {'optional': 'delivered'} and result['status'] == 'PASS'


def test_repeating_a_pin_still_requires_a_useful_event(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match='activation deadline'):
        _repeat_pin(tmp_path, monkeypatch, {'workstation': {**runtime(TARGET), 'useful_events': 0}})


@pytest.mark.parametrize("rollback", [False, True])
def test_pin_waits_for_a_database_the_new_daemon_still_holds(tmp_path, monkeypatch, capsys, rollback):
    """The opening is repeated until the lock is free; then the pin moves once."""
    db = str(tmp_path / "sessions.db")
    monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", () if rollback else ("workstation",))
    monkeypatch.setattr(event_push_pin, "_load_gate_evidence", lambda path, sha: {"sha": sha})
    monkeypatch.setattr(event_push_pin, "_observe", _all_ready)
    monkeypatch.setattr(event_push_pin.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="{}", stderr="", returncode=0))
    monkeypatch.setattr(event_push_pin, "_smoke_quota_note", lambda smoke: [])

    async def seed():
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, "" if rollback else "c" * 40)
            await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(PREVIOUS)))
        finally:
            store.stop()
    asyncio.run(seed())

    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{"timeout": 0.05, **k}))
    holder = connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    waits = []

    async def released(_seconds):
        waits.append(await asyncio.to_thread(lambda: holder.in_transaction))
        if len(waits) == 2:
            holder.execute("COMMIT")
    monkeypatch.setattr(event_push_pin.asyncio, "sleep", released)
    try:
        result = asyncio.run(event_push_pin._run(
            db, stage=None if rollback else TARGET, rollback=rollback, gate_evidence=tmp_path / "gate.json"))
    finally:
        holder.close()
    assert waits == [True, True] and capsys.readouterr().err.count("store busy") == 2
    if rollback:
        assert result == {"action": "rollback", "target_sha": None, "readback": ""}
    else:
        assert (result["status"], result["readback"], result["previous"]) == ("PASS", TARGET, PREVIOUS)


def test_pin_gives_up_on_a_database_that_stays_locked_and_changes_nothing(tmp_path, monkeypatch):
    db = str(tmp_path / "sessions.db")
    monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", ("workstation",))
    monkeypatch.setattr(event_push_pin, "STORE_BUSY_DEADLINE_SECONDS", 0)
    store = Store(db)
    store.start()
    store.stop()
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{"timeout": 0.05, **k}))
    holder = connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            asyncio.run(event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / "gate.json"))
    finally:
        holder.close()
    assert connect(db).execute("SELECT count(*) FROM kv WHERE k GLOB 'event_push.target_sha*'").fetchone() == (0,)


def test_only_a_busy_database_is_opened_again():
    starts = []

    def broken():
        starts.append(1)
        raise sqlite3.OperationalError("no such table: kv")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        asyncio.run(event_push_pin._open(SimpleNamespace(start=broken)))
    assert starts == [1]


def test_peers_are_checked_after_the_wait(tmp_path, monkeypatch):
    """A peer that reports gaps while the database is busy keeps the pin where it is."""
    db = str(tmp_path / "sessions.db")
    monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", ("workstation",))
    monkeypatch.setattr(event_push_pin, "_load_gate_evidence", lambda path, sha: {"sha": sha})
    start, starts = Store.start, []

    def busy_once(store, *args):
        starts.append(1)
        if len(starts) == 1:
            raise TimeoutError("store worker still initializing after 10s")
        start(store, *args)

    async def seed(gaps):
        store = Store(db)
        start(store)
        try:
            await store.put("event_push.runtime.workstation",
                            json.dumps({**prior_runtime(PREVIOUS), "recovery_gaps": gaps}))
            return await store.get(EVENT_PUSH_TARGET_SHA_KEY)
        finally:
            store.stop()
    asyncio.run(seed([]))
    monkeypatch.setattr(Store, "start", busy_once)

    async def gapped(_seconds):
        await seed(["gap"])
    monkeypatch.setattr(event_push_pin.asyncio, "sleep", gapped)
    with pytest.raises(ValueError, match="recovery gaps"):
        asyncio.run(event_push_pin._run(db, stage=TARGET, rollback=False, gate_evidence=tmp_path / "gate.json"))
    monkeypatch.undo()
    assert asyncio.run(seed([])) is None and len(starts) == 2
