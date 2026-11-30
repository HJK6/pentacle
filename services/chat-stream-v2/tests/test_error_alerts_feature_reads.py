"""The error-alert pass reads on the feature reader and writes only what changed.

A recording store logs every writer submit, with the rows it changed, and
every feature-reader job with the alert locks held when it was awaited. A
quiet pass submits only the binding read, the rebind's pending read and the
voice prune, which change nothing; the binding read and the rebind's reads
agree with the binding lock they are taken under, so they stay on the
writer. Every other notice and voice read is on the reader, and no reader
job is awaited under a lock. Each fresh read is still its own job after the
writes before it, a reader error fails the pass like any failed read, and
the voice watermark is written only when it rises.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from functools import wraps

import pytest

import error_alerts
from error_alerts import ErrorAlerts, metadata
from helpers.error_alert_clock import advance_error_alert_clock
from test_error_alerts import report, subject, upload  # noqa: F401  (shared fixture)
from test_error_alerts_core import rebind_to
from test_error_alerts_pass_reads import SCENARIOS, emit, notices_of, outcome, probe_family  # noqa: F401

# Writer submits a quiet pass still makes; none writes. The first two are
# reads under the binding lock that must agree with it.
QUIET_SUBMITS = ["AssistantBindingStoreMixin.get_assistant_binding",
                 "ErrorAlerts.notice_rows_binding_lock",
                 "VoiceOperationsStoreMixin.voice_prune"]


@dataclass
class Call:
    path: str  # "writer" or "reader"
    name: str  # the callback's owner, without its locals
    changes: int = 0
    locks: tuple = ()  # the alert locks held when a reader job was awaited


def owner(fn):
    return getattr(fn, "__qualname__", repr(fn)).split(".<locals>")[0]


def held_locks(s):
    """The alert locks held now: binding, facts and each seat's lifecycle
    lock, which together are also the delivery lock."""
    locks = {"binding": s.server.assistant_composite._binding_lock, "facts": s.service._facts_lock}
    locks |= {"lifecycle " + sid: lock for sid, lock in s.server.sessions._lifecycle_locks.items()}
    return tuple(sorted(name for name, lock in locks.items() if lock.locked()))


def record(monkeypatch, s):
    """Log writer submits (with rows changed) and feature-reader jobs."""
    store = s.store
    calls = []
    submit, read_feature = store.submit, store.read_feature

    async def recorded_submit(fn, **kwargs):
        @wraps(fn)
        def counted(conn):
            before = conn.total_changes
            result = fn(conn)
            calls.append(Call("writer", owner(fn), conn.total_changes - before))
            return result
        return await submit(counted, **kwargs)

    async def recorded_read(fn, **kwargs):
        locks = held_locks(s)
        result = await read_feature(fn, **kwargs)
        calls.append(Call("reader", owner(fn), locks=locks))
        return result

    monkeypatch.setattr(store, "submit", recorded_submit)
    monkeypatch.setattr(store, "read_feature", recorded_read)
    return calls


def writer(calls):
    return [c for c in calls if c.path == "writer"]


def reader(calls):
    return [c.name for c in calls if c.path == "reader"]


def under_locks(calls):
    return [(c.name, c.locks) for c in calls if c.path == "reader" and c.locks]


async def settle(s):
    """A voice alert and two probe alerts, delivered: later passes are quiet."""
    await upload(s)
    for i in range(2):
        await emit(s, f"e{i}", code="probe_failed" if i else "probe_other")
    await s.service.reconcile()
    for _ in range(2):
        advance_error_alert_clock(s.queue)
        await s.queue.drain_once()


async def operation(s):
    return await s.store.voice_get(s.principal, s.intent["operation_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("passes", [1, 3])
async def test_quiet_passes_make_no_writer_submit_for_their_reads(subject, probe_family, monkeypatch, passes):
    s = subject
    await settle(s)
    op = await operation(s)
    assert op["projected_revision"] == op["revision"] > 0
    calls = record(monkeypatch, s)
    for _ in range(passes):
        await s.service.reconcile()
    assert [c.name for c in writer(calls)] == QUIET_SUBMITS * passes, writer(calls)
    assert all(c.changes == 0 for c in calls), writer(calls)
    # Per pass: the voice scan and the prune read, neither under a lock.
    assert reader(calls) == ["VoiceOperationsStoreMixin.voice_list", "ErrorAlerts.notice_rows"] * passes
    assert under_locks(calls) == []


@pytest.mark.asyncio
async def test_a_notice_written_after_the_snapshot_is_seen_by_the_fact_re_read(subject, probe_family, monkeypatch):
    """The fact's transport is still pending, so it re-reads its own rows
    after the pass snapshot. Another task writes a notice for it in between;
    the re-read, a fresh reader job, sees it and the fact links it."""
    s = subject
    b = await emit(s, "b", code="probe_other")
    await s.service.reconcile()
    (old,) = await notices_of(s, b)
    assert not old["delivered_at"]
    inserted, seen = [], []
    original = ErrorAlerts.notice_rows

    async def another_task():
        fact = await s.notify._db.call("error_get", b)
        binding = await s.server.assistant_composite.binding()
        notice = await s.service._enqueue(fact, fact["error_context"], binding, time.time(),
                                          predecessor=old["notice_id"])
        inserted.append(notice["notice_id"])

    async def hooked(self, **kwargs):
        if not kwargs.get("snapshot") and b in kwargs.get("notification_ids", ()) and not inserted:
            await asyncio.create_task(another_task())
            rows = await original(self, **kwargs)
            seen.extend(r["notice_id"] for r in rows)
            return rows
        return await original(self, **kwargs)

    monkeypatch.setattr(ErrorAlerts, "notice_rows", hooked)
    calls = record(monkeypatch, s)
    await s.service.reconcile()
    assert inserted and inserted[0] in seen
    (fact,) = await s.notify._db.call("error_rows")
    assert inserted[0] in fact["error_context"]["notice_ids"]
    # The re-read ran on the reader, after the insert's writer transaction.
    names = [(c.path, c.name) for c in calls]
    enqueue = names.index(("writer", "ErrorAlerts._enqueue"))
    assert ("reader", "ErrorAlerts.notice_rows") in names[enqueue + 1:], names
    assert "ErrorAlerts.notice_rows" not in [c.name for c in writer(calls)]


READS = {
    "voice": lambda fn, kwargs: owner(fn) == "VoiceOperationsStoreMixin.voice_list",
    "fact": lambda fn, kwargs: bool(kwargs.get("notification_ids")),
    "prune": lambda fn, kwargs: kwargs.get("notice_ids") is not None and not kwargs.get("pending")
    and not kwargs.get("notification_ids") and not kwargs.get("predecessor_ids"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", sorted(READS))
async def test_a_reader_failure_fails_the_pass_until_a_due_retry(subject, probe_family, monkeypatch, caplog, failing):
    """A reader error is never "no facts": the pass fails where it read, no
    marker after that read moves, nothing is pruned, and the next due drain
    runs the pass again and sends the one alert."""
    s = subject
    nid = await emit(s, "a", code="probe_other")
    before = await s.notify._db.call("error_rows")
    current = {}
    original_rows, original_read = ErrorAlerts.notice_rows, s.store.read_feature
    failures, prunes = [], []

    async def tagged(self, **kwargs):
        current["kwargs"] = kwargs
        try:
            return await original_rows(self, **kwargs)
        finally:
            current.pop("kwargs", None)

    async def failing_read(fn, **kwargs):
        if not failures and READS[failing](fn, current.get("kwargs", {})):
            failures.append(owner(fn))
            raise RuntimeError("feature reader failed")
        return await original_read(fn, **kwargs)

    notify_call = s.notify._db.call

    async def watched(name, *args, **kwargs):
        if name == "prune_resolved":
            prunes.append(name)
        return await notify_call(name, *args, **kwargs)

    voice_prune = s.store.voice_prune

    async def watched_voice_prune(*args, **kwargs):
        prunes.append("voice_prune")
        return await voice_prune(*args, **kwargs)

    monkeypatch.setattr(ErrorAlerts, "notice_rows", tagged)
    monkeypatch.setattr(s.store, "read_feature", failing_read)
    monkeypatch.setattr(s.notify._db, "call", watched)
    monkeypatch.setattr(s.store, "voice_prune", watched_voice_prune)
    with caplog.at_level(logging.WARNING):
        await s.queue.drain_once()
    assert failures, "the injected read never ran on the feature reader"
    assert "action=reconcile_failed" in caplog.text
    assert prunes == []
    if failing in ("voice", "fact"):
        assert await s.notify._db.call("error_rows") == before
        assert await notices_of(s, nid) == []
    caplog.clear()
    await s.queue.drain_once()  # not due: the 30 s gate holds the retry
    assert prunes == []
    advance_error_alert_clock(s.queue)
    await s.queue.drain_once()  # due: the pass runs again and completes
    assert "action=reconcile_failed" not in caplog.text
    assert prunes == ["prune_resolved", "voice_prune"]
    (fact,) = await s.notify._db.call("error_rows")
    assert fact["error_context"]["enqueued_notice_revision"] == 1
    assert len(await notices_of(s, nid)) == 1


@pytest.mark.asyncio
async def test_the_voice_watermark_writes_only_when_the_revision_rises(subject, monkeypatch):
    s = subject
    await upload(s)
    op = await operation(s)
    calls = record(monkeypatch, s)
    for revision in (op["revision"], op["revision"], op["revision"] - 1, op["revision"] + 1):
        await s.store.voice_projected(s.principal, s.intent["operation_id"], revision)
    assert [c.changes for c in writer(calls)] == [1, 0, 0, 1]
    assert (await operation(s))["projected_revision"] == op["revision"] + 1


@pytest.mark.asyncio
async def test_a_pass_projects_a_voice_revision_once_when_it_rises(subject, probe_family, monkeypatch):
    s = subject
    await settle(s)
    calls = record(monkeypatch, s)
    await s.service.reconcile()
    assert "VoiceOperationsStoreMixin.voice_projected" not in [c.name for c in writer(calls)]
    await report(s)  # the client's failure report raises the revision
    raised = (await operation(s))["revision"]
    assert raised > (await operation(s))["projected_revision"]
    later = time.time() + 120  # past the report's 60 s grace: the failure alerts
    calls.clear()
    await s.service.reconcile(now=later)
    projected = [c for c in writer(calls) if c.name == "VoiceOperationsStoreMixin.voice_projected"]
    assert [c.changes for c in projected] == [1]
    assert (await operation(s))["projected_revision"] == raised
    calls.clear()
    await s.service.reconcile(now=later)
    assert "VoiceOperationsStoreMixin.voice_projected" not in [c.name for c in writer(calls)]


@pytest.mark.asyncio
async def test_a_changed_fact_makes_one_writer_transaction_with_the_same_rows(subject, probe_family, monkeypatch):
    s = subject
    await settle(s)
    nids = [f["notification_id"] for f in await s.notify._db.call("error_rows")]
    new = await emit(s, "new", code="probe_other")
    calls = record(monkeypatch, s)
    await s.service.reconcile()
    assert [c.name for c in writer(calls) if c.changes] == ["ErrorAlerts._enqueue"], writer(calls)
    assert "ErrorAlerts.notice_rows" not in [c.name for c in writer(calls)]
    # The rows the writer-read pass gave on this fixture: the new fact's
    # fingerprint repeats the delivered probe_other alert, so it is held.
    assert await outcome(s, [*nids, new]) == ([
        (0, "error_alert", "initial", False, True, None),
        (1, "error_alert", "initial", False, True, None),
        (2, "error_alert", "initial", False, True, None),
        (3, "front_desk_held", "initial", False, False, None),
    ], [
        (0, "active", None, 1, 1, "initial", 1),
        (1, "active", None, 1, 1, "initial", 1),
        (2, "unknown", None, 1, 1, "initial", 1),
        (3, "active", None, 1, 1, "initial", 1),
    ])


async def attempted(s, row):
    """The old transport's tell was recorded but not proved: input may have
    happened, so a rebind sends awareness and reads the alert's history."""
    await s.store.put_tell_delivery(row["tell_id"], {
        "payload_digest": "attempted", "reply": {"delivery_status": "submitted"},
        "delivery": {"to_stream_id": row["recipient_stream_id"],
                     "notification_answer_generation": metadata(row)["root_generation"]}})


async def scenario_rebind_aware(s, monkeypatch):
    b = await emit(s, "b", code="probe_other")
    await s.service.reconcile()
    (old,) = await notices_of(s, b)
    await attempted(s, old)
    await rebind_to(s, "v2-next")
    return [b], [True]


async def scenario_rebind_digest_aware(s, monkeypatch):
    monkeypatch.setitem(error_alerts.POLICY, "effective_delivery_mode", "digest")
    nids = [await emit(s, f"e{i}") for i in range(2)]
    await s.service.reconcile()
    await s.queue.front_desk_digest.tick(now=time.time() + 10 * 3600)
    (digest,) = [r for r in await s.service.notice_rows() if metadata(r).get("typed_digest")]
    await attempted(s, digest)
    await rebind_to(s, "v2-next")
    return nids, [True]


async def scenario_quiet(s, monkeypatch):
    await settle(s)
    return [], [True]


LOCK_SCENARIOS = {**SCENARIOS, "quiet": scenario_quiet, "rebind_aware": scenario_rebind_aware,
                  "rebind_digest_aware": scenario_rebind_digest_aware}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(LOCK_SCENARIOS))
async def test_no_feature_read_is_awaited_under_an_alert_lock(subject, probe_family, monkeypatch, name):
    """Across the pass fixtures, through the pass and the deliveries after it,
    no reader job is awaited while the binding, facts or a lifecycle lock is
    held: a reader stall then cannot hold a lock that send or close takes."""
    s = subject
    calls, selectors = record(monkeypatch, s), []
    original = ErrorAlerts.notice_rows

    async def selected(self, **kwargs):
        selectors.extend(key for key in ("pending", "predecessor_ids", "notification_ids")
                         if kwargs.get(key) and kwargs.get("notice_ids") == ())
        return await original(self, **kwargs)

    monkeypatch.setattr(ErrorAlerts, "notice_rows", selected)
    _, fired = await LOCK_SCENARIOS[name](s, monkeypatch)
    await s.service.reconcile()
    assert fired == [True]
    for _ in range(2):
        advance_error_alert_clock(s.queue)
        await s.queue.drain_once()
    assert reader(calls)
    assert under_locks(calls) == []
    # Each rebind read ran: pending rows, then a digest's or a fact's history.
    history = {"rebind_aware": "notification_ids", "rebind_digest_aware": "predecessor_ids"}
    assert "pending" in selectors
    if name in history:
        assert history[name] in selectors, selectors
