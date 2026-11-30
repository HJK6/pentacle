"""Exercise the periodic prune against disposable chat and Notify stores."""

import asyncio
import json
import sqlite3

import pytest

from store import FeatureReadTimeout
from store_voice_operations import iso
from test_error_alerts import subject  # noqa: F401
from test_error_alerts_feature_reads import held_locks, owner, record, writer

NOW = 1_800_000_000
DAY = 86_400
PRUNE = "VoiceOperationsStoreMixin.voice_prune"
ACTIVE = {"upload_committed": iso(NOW - 40 * DAY), "state": "running"}


async def seed(s, days, projected=0, data=None):
    oid = s.intent["operation_id"]
    await s.store.voice_register(s.principal, s.intent)

    def update(conn):
        with conn:
            conn.execute(
                "UPDATE voice_operations SET updated_at=?, projected_revision=?, data=? "
                "WHERE principal=? AND operation_id=?",
                (iso(NOW - days * DAY), projected, json.dumps(data or {}), s.principal, oid),
            )

    await s.store.submit(update)


async def retain(s):
    oid = s.intent["operation_id"]
    await s.notify._db.call(
        "error_upsert",
        error_key=s.principal + ":" + oid,
        context={"family": "voice_operation.v1", "principal": s.principal,
                 "operation_id": oid, "operation_revision": 1, "condition": "active"},
        title="Retain voice evidence",
        now=iso(NOW),
    )


async def operation(s):
    return await s.store.voice_get(s.principal, s.intent["operation_id"])


def record_prune(monkeypatch, s, *, failure=None, after_probe=None):
    calls = record(monkeypatch, s)
    probes = []
    read_feature = s.store.read_feature

    async def checked(fn, **kwargs):
        if owner(fn) != PRUNE:
            return await read_feature(fn, **kwargs)
        assert held_locks(s) == ()
        if failure is not None:
            probes.append(failure)
            raise failure
        result = await read_feature(fn, **kwargs)
        probes.append(result)
        if after_probe is not None:
            await after_probe()
        return result

    monkeypatch.setattr(s.store, "read_feature", checked)
    return calls, probes


@pytest.mark.asyncio
async def test_quiet_passes_probe_after_notify_without_any_writer_submit(subject, monkeypatch):
    s = subject
    events = []
    notify_call, error_rows = s.notify._db.call, s.service._error_rows

    async def watched_call(name, *args, **kwargs):
        result = await notify_call(name, *args, **kwargs)
        if name == "prune_resolved":
            events.append("notify pruned")
        return result

    async def watched_rows():
        result = await error_rows()
        events.append("facts read")
        return result

    async def after_probe():
        events.append("voice probed")

    monkeypatch.setattr(s.notify._db, "call", watched_call)
    monkeypatch.setattr(s.service, "_error_rows", watched_rows)
    calls, probes = record_prune(monkeypatch, s, after_probe=after_probe)
    for _ in range(3):
        await s.service._prune(NOW)
    assert writer(calls) == []
    assert probes == [False, False, False]
    assert events == ["facts read", "notify pruned", "facts read", "voice probed"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("days", "projected", "data", "retained", "deletes"), [
    pytest.param(7, 0, {}, False, False, id="seven-day-boundary"),
    pytest.param(8, 0, {}, False, True, id="uncommitted-upload"),
    pytest.param(40, 0, ACTIVE, False, False, id="active"),
    pytest.param(40, 0, {**ACTIVE, "send_proved": True}, False, True, id="proved"),
    pytest.param(40, 0, {**ACTIVE, "client_event": {"outcome": "recovered"}}, False, True, id="recovered"),
    pytest.param(40, 0, {**ACTIVE, "client_event": {"outcome": "cancelled"}}, False, True, id="client-cancelled"),
    pytest.param(40, 0, {**ACTIVE, "state": "failed"}, False, True, id="failed"),
    pytest.param(40, 0, {**ACTIVE, "state": "cancelled"}, False, True, id="server-cancelled"),
    pytest.param(30, 1, {}, False, False, id="thirty-day-boundary"),
    pytest.param(31, 1, {}, False, True, id="old-projected"),
    pytest.param(40, 1, {}, True, False, id="notify-retained"),
])
async def test_probe_agrees_with_unconditional_writer(
    subject, monkeypatch, days, projected, data, retained, deletes,
):
    s = subject
    await seed(s, days, projected, data)
    key = (s.principal, s.intent["operation_id"])
    # The pre-probe writer is the oracle. Recreate its input if it deleted it.
    assert await s.store.voice_prune({key} if retained else set(), NOW) == int(deletes)
    if deletes:
        await seed(s, days, projected, data)
    if retained:
        await retain(s)
    calls, probes = record_prune(monkeypatch, s)
    await s.service._prune(NOW)
    assert probes == [deletes]
    assert [(call.name, call.changes) for call in writer(calls)] == ([(PRUNE, 1)] if deletes else [])
    assert (await operation(s) is None) is deletes


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["notify-retained", "terminal-cleared", "age-reset"])
async def test_writer_rechecks_eligibility_after_the_probe(subject, monkeypatch, change):
    s = subject
    await seed(s, 40)

    async def after_probe():
        if change == "notify-retained":
            await retain(s)
        elif change == "terminal-cleared":
            await seed(s, 40, data=ACTIVE)
        else:
            await seed(s, 0)

    calls, probes = record_prune(monkeypatch, s, after_probe=after_probe)
    await s.service._prune(NOW)
    assert await operation(s) is not None
    assert probes == [True]
    assert [call.changes for call in writer(calls) if call.name == PRUNE] == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    pytest.param(sqlite3.OperationalError("reader failed"), id="reader-error"),
    pytest.param(FeatureReadTimeout("feature read passed its deadline"), id="reader-timeout"),
])
async def test_reader_failure_runs_the_writer_once(subject, monkeypatch, failure):
    s = subject
    await seed(s, 40)
    calls, probes = record_prune(monkeypatch, s, failure=failure)
    await s.service._prune(NOW)
    assert probes == [failure]
    assert [(call.name, call.changes) for call in writer(calls)] == [(PRUNE, 1)]
    assert await operation(s) is None


@pytest.mark.asyncio
async def test_probe_cancellation_propagates_without_a_write(subject, monkeypatch):
    s = subject
    await seed(s, 40)
    calls, probes = record_prune(monkeypatch, s, failure=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await s.service._prune(NOW)
    assert len(probes) == 1
    assert writer(calls) == []
    assert await operation(s) is not None
