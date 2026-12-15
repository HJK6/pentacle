"""Optional satellites never veto a pin move; their known debt is carried in the store.

Synthetic stores only. The closed-lid trace is a sanitized record of real reads of an
optional host (tests/fixtures/optional_closed_lid_trace.jsonl); only its counts by gap
reason are public, so its gap entries are placeholders.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import time

import pytest

import store as store_module
from pin_fixtures import follow, prior_runtime, runtime
from store import EVENT_PUSH_TARGET_SHA_KEY, EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, Store
from tools import event_push_pin

PREVIOUS, TARGET, LATER = "a" * 40, "b" * 40, "c" * 40
TRACE = [json.loads(line) for line in
         (pathlib.Path(__file__).parent / "fixtures/optional_closed_lid_trace.jsonl").read_text().splitlines()]
GAPS = [{"stream_id": f"laptop:placeholder-{reason}-{n}", "reason": reason}
        for reason, count in sorted(TRACE[0]["gap_reasons_at_first_read"].items()) for n in range(count)]
NEW_GAP = {"stream_id": "laptop:placeholder-new", "reason": "source_file_replaced"}


def run(coro):
    return asyncio.run(coro)


async def kv(store, key):
    raw = await store.get(key)
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {"unreadable": raw}


def record_of(store):
    return kv(store, "event_push.obligation.laptop")


@pytest.fixture
def fleet(monkeypatch):
    """One required host that follows each pin, one optional laptop that does not."""
    monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", ("workstation", "laptop"))
    monkeypatch.setattr(event_push_pin, "OPTIONAL_SATELLITE_HOSTS", ("laptop",))
    monkeypatch.setattr(event_push_pin, "_load_gate_evidence", lambda path, sha: {"sha": sha})
    canaries = []

    def smoke(command, **kwargs):
        canaries.append(command[3])
        return subprocess.CompletedProcess(command, 0, json.dumps(
            {"ok": True, "status": "PASS", "failures": [], "untested": []}), "")
    monkeypatch.setattr(event_push_pin.subprocess, "run", smoke)
    follow(monkeypatch, Store, ("workstation",))
    return canaries


async def pin_tool(db, tmp_path, *, rollback=False):
    try:
        return await event_push_pin._run(db, stage=None if rollback else TARGET, rollback=rollback,
                                         gate_evidence=tmp_path / "gate.json")
    except ValueError as exc:  # the base vetoes before the write; record it as an outcome
        return {"refused": str(exc)}


def trace_row(sample, start):
    observed = start + (sample["observed_s"] if sample["observed_s"] is not None else sample["read_s"])
    return {"sha": PREVIOUS, "target_sha": PREVIOUS, "pid": 1, "incarnation": "closed-lid",
            "observation_generation": "g-closed-lid", "admitted": True, "observed_at": "trace",
            "observed_at_epoch": observed, "last_seen_at_epoch": observed, "useful_events": 0,
            "useful_observed_at_epoch": None, "recovery_pending": 0, "recovery_gaps": GAPS}


@pytest.mark.parametrize("action", ["stage", "rollback"])
@pytest.mark.parametrize("sample", TRACE[1:], ids=lambda s: f"{s['src']}-{s['read_s']}")
def test_closed_lid_trace_never_vetoes_and_carries_every_gap(tmp_path, monkeypatch, fleet, sample, action):
    start = time.time() - 4000
    now = start + sample["read_s"]
    monkeypatch.setattr(time, "time", lambda: now)

    async def go():
        db = str(tmp_path / "sessions.db")
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            if action == "rollback":
                await store.put(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, PREVIOUS)
                await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)
            await store.put("event_push.runtime.laptop", json.dumps(trace_row(sample, start)))
            await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(PREVIOUS)))
        finally:
            store.stop()
        result = await pin_tool(db, tmp_path, rollback=action == "rollback")
        store = Store(db)
        store.start()
        try:
            return result, await store.get(EVENT_PUSH_TARGET_SHA_KEY), await record_of(store)
        finally:
            store.stop()
    result, pin, record = run(go())
    moved_to = PREVIOUS if action == "rollback" else TARGET
    assert "refused" not in result, result
    assert pin == moved_to and result.get("readback") == moved_to
    assert result.get("reasons") == {"laptop": "open_obligation"}
    assert result.get("status") == "PARTIAL" and result.get("pending") == ["laptop"]
    assert result.get("recovery_required") == ["laptop"]
    assert fleet == ["workstation"]  # never an optional canary
    assert record.get("gaps") == GAPS and record.get("pins", [{}])[-1].get("new") == moved_to


def test_finish_a_gap_then_begin_b_then_pin_then_finish_b_keeps_the_gap():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            a = await store.begin_satellite_push("laptop", PREVIOUS, 10, "A", version_ok=True)
            await store.finish_satellite_push("laptop", a, useful=0, recovery_pending=0, recovery_gaps=[NEW_GAP])
            b = await store.begin_satellite_push("laptop", PREVIOUS, 11, "B", version_ok=True)
            await store.stage_event_push_target_sha(TARGET)
            await store.finish_satellite_push("laptop", b, useful=0, recovery_pending=0, recovery_gaps=[])
            return await kv(store, "event_push.runtime.laptop"), await record_of(store)
        finally:
            store.stop()
    row, record = run(go())
    assert row["recovery_gaps"] is None and row["incarnation"] == "B"  # the row alone has lost it
    assert record.get("gaps") == [NEW_GAP] and record.get("gaps_incarnation") == "A"


def test_interrupted_capture_rolls_back_the_whole_pin_write(monkeypatch):
    real = getattr(store_module, "carry_satellite_obligation", None)

    def interrupted(conn, *args, **kwargs):
        if real:
            real(conn, *args, **kwargs)
        raise RuntimeError("interrupted inside the pin transaction")
    monkeypatch.setattr(store_module, "carry_satellite_obligation", interrupted, raising=False)
    gapped = {**prior_runtime(PREVIOUS), "observation_generation": "g1", "target_sha": PREVIOUS,
              "recovery_gaps": [NEW_GAP]}

    async def go():
        store = Store(":memory:")
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.laptop", json.dumps(gapped))
            try:
                await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)
            except RuntimeError:
                pass
            seen = (await store.get(EVENT_PUSH_TARGET_SHA_KEY), await kv(store, "event_push.runtime.laptop"),
                    await store.get("event_push.obligation.laptop"))
            monkeypatch.setattr(store_module, "carry_satellite_obligation", real, raising=False)
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)
            return seen, await record_of(store)
        finally:
            store.stop()
    (pin, row, record_raw), record = run(go())
    assert pin == PREVIOUS and row == gapped and record_raw is None  # nothing partial committed
    assert record.get("gaps") == [NEW_GAP]  # the retried write carries it


def test_multiple_missed_pins_and_deaf_pushes_keep_one_copy_and_every_move():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            g = await store.begin_satellite_push("laptop", PREVIOUS, 10, "A", version_ok=True)
            await store.finish_satellite_push("laptop", g, useful=0, recovery_pending=0, recovery_gaps=[NEW_GAP])
            await store.stage_event_push_target_sha(TARGET)
            await store.begin_satellite_push("laptop", PREVIOUS, 10, "A", version_ok=False)  # deaf: gaps null
            await store.stage_event_push_target_sha(LATER)
            await store.begin_satellite_push("laptop", PREVIOUS, 10, "A", version_ok=False)
            return await record_of(store)
        finally:
            store.stop()
    record = run(go())
    assert record.get("gaps") == [NEW_GAP]
    assert [(p["old"], p["new"]) for p in record.get("pins", [])] == [(PREVIOUS, TARGET), (TARGET, LATER)]


def test_startup_is_total_and_keeps_raw_unknown_evidence(tmp_path):
    db = str(tmp_path / "sessions.db")
    deep = "[" * 5000 + "]" * 5000
    rows = {"broken": "{", "array": "[1]", "text": '"x"', "null": "null", "deep": deep,
            "oddgaps": json.dumps({**prior_runtime(PREVIOUS), "recovery_gaps": "oops"}),
            "laptop": json.dumps({**prior_runtime(PREVIOUS), "recovery_gaps": [NEW_GAP]}),
            "clean": json.dumps(prior_runtime(PREVIOUS))}

    async def seed():
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            for host, raw in rows.items():
                await store.put(f"event_push.runtime.{host}", raw)
            await store.put("event_push.obligation.array", "not json")
        finally:
            store.stop()

    async def restart():
        store = Store(db, daemon_start=True)
        store.start()
        try:
            return {host: await kv(store, f"event_push.obligation.{host}") for host in rows}
        finally:
            store.stop()
    run(seed())
    records = run(restart())
    for host in ("broken", "array", "text", "null", "deep"):
        assert rows[host] in records[host].get("unparsed", []), host
    assert "not json" in records["array"].get("unparsed", [])
    assert records["oddgaps"].get("gaps") == [] and records["oddgaps"].get("last_row", {}).get("recovery_gaps") == "oops"
    assert records["laptop"].get("gaps") == [NEW_GAP]
    assert records["clean"] == {}


def test_daemon_start_carries_what_the_next_deaf_push_would_erase(tmp_path):
    db = str(tmp_path / "sessions.db")
    gapped = {**prior_runtime(PREVIOUS), "observation_generation": "g1", "target_sha": PREVIOUS, "recovery_gaps": GAPS}

    async def go():
        store = Store(db)
        store.start()
        await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)  # moved by an older tool that carried nothing
        await store.put("event_push.runtime.laptop", json.dumps(gapped))
        store.stop()
        store = Store(db, daemon_start=True)
        store.start()
        try:
            await store.begin_satellite_push("laptop", PREVIOUS, 4321, "prior-boot", version_ok=False)
            return await kv(store, "event_push.runtime.laptop"), await record_of(store)
        finally:
            store.stop()
    row, record = run(go())
    assert row["recovery_gaps"] is None
    assert record.get("gaps") == GAPS


def test_pending_and_undrained_ranges_are_open_obligations_regardless_of_health(tmp_path, fleet):
    healthy_on_target = {**runtime(TARGET), "observation_generation": "g2", "target_sha": TARGET, "incarnation": "new"}

    async def go():
        db = str(tmp_path / "sessions.db")
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(PREVIOUS)))
            await store.put("event_push.runtime.laptop", json.dumps({**prior_runtime(PREVIOUS), "recovery_pending": 3}))
            def undrained_range(conn):
                with conn:
                    conn.execute("INSERT INTO v2_chat_checkpoints VALUES "
                                 "('cp1','laptop','s','g','t','codex','1','n',?,0,0,0,'r1')", ("0" * 64,))
                    conn.execute("INSERT INTO v2_chat_recovery_ranges VALUES ('cp1','r1','',?,5,0)",
                                 (json.dumps({"start": 0, "end": 9, "digest": "0" * 32}),))
            await store.submit(undrained_range)
        finally:
            store.stop()
        original = Store.stage_event_push_target_sha

        async def laptop_recovers(store, *args):
            result = await original(store, *args)
            await store.put("event_push.runtime.laptop", json.dumps(healthy_on_target))
            return result
        Store.stage_event_push_target_sha = laptop_recovers
        try:
            result = await pin_tool(db, tmp_path)
        finally:
            Store.stage_event_push_target_sha = original
        store = Store(db)
        store.start()
        try:
            return result, await record_of(store)
        finally:
            store.stop()
    result, record = run(go())
    assert result.get("reasons") == {"laptop": "open_obligation"}
    assert record.get("pending") == 3 and record.get("undrained") == [["cp1", "r1"]]


@pytest.mark.parametrize("after, reason, outcome", [
    ("delivered", "delivered", "PASS"),
    ("admitted_quiet", "admitted_undelivered", "pending"),
    ("unchanged", "behind", "pending"),
    ("deaf", "behind", "pending"),
    ("absent", "never_observed", "pending"),
    ("not_object", "contradictory", "failed"),
    ("future_stamp", "contradictory", "failed"),
    ("new_gap", "new_gaps_on_pin", "failed"),
    ("carried_then_healthy", "open_obligation", "pending"),
])
def test_optional_outcome_is_explicit_and_never_decides_the_release(tmp_path, monkeypatch, fleet, after, reason, outcome):
    def rows():  # written after the pin moves, so "delivered" is fresh useful proof
        now = time.time()
        on_target = {**runtime(TARGET), "observation_generation": "g2", "target_sha": TARGET, "incarnation": "new",
                     "useful_events": 2, "useful_observed_at_epoch": now}
        return {
            "delivered": on_target,
            "admitted_quiet": {**on_target, "useful_events": 0, "useful_observed_at_epoch": None},
            "unchanged": None,
            "deaf": {**prior_runtime(PREVIOUS), "admitted": False, "observation_generation": None,
                     "recovery_gaps": None, "recovery_pending": None, "useful_events": 0},
            "absent": None,
            "not_object": "[]",
            "future_stamp": {**on_target, "observed_at_epoch": now + 3600},
            "new_gap": {**on_target, "recovery_gaps": [NEW_GAP]},
            "carried_then_healthy": on_target,
        }[after]

    async def go():
        db = str(tmp_path / "sessions.db")
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(PREVIOUS)))
            before = {**prior_runtime(PREVIOUS), "observation_generation": "g1", "target_sha": PREVIOUS}
            if after == "carried_then_healthy":
                before["recovery_gaps"] = [{"stream_id": "laptop:placeholder-old", "reason": "source_file_replaced"}]
            if after != "absent":
                await store.put("event_push.runtime.laptop", json.dumps(before))
        finally:
            store.stop()
        original = Store.stage_event_push_target_sha

        async def laptop_after(store, *args):
            result = await original(store, *args)
            row = rows()
            if row is not None:
                await store.put("event_push.runtime.laptop", row if isinstance(row, str) else json.dumps(row))
            return result
        Store.stage_event_push_target_sha = laptop_after
        try:
            return await pin_tool(db, tmp_path)
        finally:
            Store.stage_event_push_target_sha = original
    result = run(go())
    assert "refused" not in result and result.get("readback") == TARGET
    assert result.get("reasons") == {"laptop": reason}
    optional = result.get("optional") or {}
    if outcome == "PASS":
        assert result.get("status") == "PASS" and result.get("pending") == [] and optional.get("delivered") == ["laptop"]
    elif outcome == "failed":
        assert result.get("status") == "PARTIAL" and optional.get("failed") == {"laptop": reason}
    else:
        assert result.get("status") == "PARTIAL" and optional.get("pending") == ["laptop"]
    assert fleet == ["workstation"]


FAULT = ("CREATE TRIGGER obligation_fault BEFORE INSERT ON kv WHEN NEW.k GLOB 'event_push.obligation.*' "
         "BEGIN SELECT RAISE(ABORT, 'injected storage fault'); END")


def test_storage_fault_in_the_capture_aborts_the_pin_write_without_invalidation(tmp_path):
    """A real SQLite error writing the record leaves pin, row and record exactly as they were."""
    import sqlite3
    db = str(tmp_path / "sessions.db")
    gapped = {**prior_runtime(PREVIOUS), "observation_generation": "g1", "target_sha": PREVIOUS,
              "recovery_gaps": [NEW_GAP]}

    async def go():
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.laptop", json.dumps(gapped))
            await store.submit(lambda conn: conn.execute(FAULT))
            with pytest.raises(sqlite3.DatabaseError, match="injected storage fault"):
                await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)
            return (await store.get(EVENT_PUSH_TARGET_SHA_KEY), await kv(store, "event_push.runtime.laptop"),
                    await store.get("event_push.obligation.laptop"))
        finally:
            store.stop()
    pin, row, record_raw = run(go())
    assert pin == PREVIOUS and row == gapped and record_raw is None


def test_storage_fault_at_daemon_start_aborts_the_start_without_invalidation(tmp_path):
    import sqlite3
    db = str(tmp_path / "sessions.db")
    gapped = {**prior_runtime(PREVIOUS), "observation_generation": "g1", "target_sha": PREVIOUS,
              "recovery_gaps": [NEW_GAP]}

    async def seed():
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.laptop", json.dumps(gapped))
            await store.submit(lambda conn: conn.execute(FAULT))
        finally:
            store.stop()
    run(seed())
    failed = Store(db, daemon_start=True)
    with pytest.raises(Exception, match="injected storage fault"):
        failed.start()
    failed.stop()
    conn = sqlite3.connect(db)
    row = json.loads(conn.execute("SELECT v FROM kv WHERE k='event_push.runtime.laptop'").fetchone()[0])
    record = conn.execute("SELECT v FROM kv WHERE k='event_push.obligation.laptop'").fetchone()
    assert row == gapped and record is None  # nothing invalidated, nothing half-written


@pytest.mark.parametrize("action", ["stage", "rollback"])
@pytest.mark.parametrize("history, reason", [
    ("version_mismatch_unknown", "open_obligation"),
    ("unreadable_gaps", "open_obligation"),
    ("known_clean", "delivered"),
])
def test_unknown_history_is_never_reported_delivered(tmp_path, fleet, history, reason, action):
    """In A nothing clears: any carried record stays open, even when the host later reports clean."""
    old, moved_to = (TARGET, PREVIOUS) if action == "rollback" else (PREVIOUS, TARGET)
    then = time.time() - 600
    before = {
        "version_mismatch_unknown": {"sha": "d" * 40, "target_sha": old, "pid": 1, "incarnation": "old",
                                     "observation_generation": None, "admitted": False, "observed_at": "x",
                                     "observed_at_epoch": then, "last_seen_at_epoch": then, "useful_events": 0,
                                     "useful_observed_at_epoch": None, "recovery_pending": None, "recovery_gaps": None},
        "unreadable_gaps": {**prior_runtime(old), "observation_generation": "g1", "target_sha": old,
                            "incarnation": "old", "recovery_gaps": "oops"},
        "known_clean": {**prior_runtime(old), "observation_generation": "g1", "target_sha": old, "incarnation": "old"},
    }[history]
    name = "rollback_event_push_target_sha" if action == "rollback" else "stage_event_push_target_sha"

    async def go():
        db = str(tmp_path / "sessions.db")
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            if action == "rollback":
                await store.put(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, PREVIOUS)
                await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)
            await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(old)))
            await store.put("event_push.runtime.laptop", json.dumps(before))
        finally:
            store.stop()
        original = getattr(Store, name)

        async def laptop_reports_clean(store, *args):
            result = await original(store, *args)
            now = time.time()
            await store.put("event_push.runtime.laptop", json.dumps({
                **runtime(moved_to), "observation_generation": "g2", "target_sha": moved_to, "incarnation": "new",
                "useful_events": 2, "useful_observed_at_epoch": now}))
            return result
        setattr(Store, name, laptop_reports_clean)
        try:
            return await pin_tool(db, tmp_path, rollback=action == "rollback")
        finally:
            setattr(Store, name, original)
    result = run(go())
    assert result.get("readback") == moved_to and result.get("reasons") == {"laptop": reason}
    obligations = result.get("obligations") or {}
    assert "laptop" in obligations  # per-host evidence is always present
    if reason == "delivered":
        assert result.get("status") == "PASS" and obligations["laptop"] is None
    else:
        assert result.get("status") == "PARTIAL" and result.get("recovery_required") == ["laptop"]
        assert obligations["laptop"] is not None


def _laptop_row(sha, **fields):
    """A completed prior observation A of the laptop on ``sha``."""
    return {**prior_runtime(sha), "observation_generation": "g-a", "target_sha": sha, "pid": 10, "incarnation": "A",
            **fields}


INCOMPLETE = {  # prior observation A -> what A left in the runtime row before B replaced it
    "unfinished_begin": "begin",
    "gaps_missing": {"recovery_gaps": None, "drop": "recovery_gaps"},
    "gaps_not_list": {"recovery_gaps": "oops"},
    "gaps_object": {"recovery_gaps": {}},
    "pending_null": {"recovery_pending": None},
    "pending_missing": {"drop": "recovery_pending"},
    "pending_false": {"recovery_pending": False},
    "pending_float_zero": {"recovery_pending": 0.0},
    "pending_text_zero": {"recovery_pending": "0"},
    "pending_negative": {"recovery_pending": -1},
}
CLEAN_CONTROLS = ("clean_exact", "absent_prior", "same_generation_reuse")


@pytest.mark.parametrize("action", ["stage", "rollback"])
@pytest.mark.parametrize("prior", [*INCOMPLETE, *CLEAN_CONTROLS])
def test_replacing_push_keeps_an_unfinished_or_malformed_observation(tmp_path, fleet, prior, action):
    """A then a replacing B that finishes clean, then a pin move with fresh useful proof: A's unknown stays open."""
    old, moved_to = (TARGET, PREVIOUS) if action == "rollback" else (PREVIOUS, TARGET)
    name = "rollback_event_push_target_sha" if action == "rollback" else "stage_event_push_target_sha"

    async def go():
        db = str(tmp_path / "sessions.db")
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            if action == "rollback":
                await store.put(EVENT_PUSH_TARGET_SHA_PREVIOUS_KEY, PREVIOUS)
                await store.put(EVENT_PUSH_TARGET_SHA_KEY, TARGET)
            await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(old)))
            b_identity = (old, 11, "B")
            if prior in ("unfinished_begin", "same_generation_reuse"):
                await store.begin_satellite_push("laptop", old, 10, "A", version_ok=True)  # never finished
                if prior == "same_generation_reuse":
                    b_identity = (old, 10, "A")  # the same observation, not a replacement
            elif prior == "clean_exact":
                await store.put("event_push.runtime.laptop", json.dumps(_laptop_row(old)))
            elif prior != "absent_prior":
                fields = dict(INCOMPLETE[prior])
                drop = fields.pop("drop", None)
                row = {**_laptop_row(old), **fields}
                row.pop(drop, None)
                await store.put("event_push.runtime.laptop", json.dumps(row))
            b = await store.begin_satellite_push("laptop", *b_identity, version_ok=True)
            await store.finish_satellite_push("laptop", b, useful=1, recovery_pending=0, recovery_gaps=[])
            finished = await kv(store, "event_push.runtime.laptop")
        finally:
            store.stop()
        original = getattr(Store, name)

        async def laptop_reports_clean(store, *args):
            result = await original(store, *args)
            now = time.time()
            await store.put("event_push.runtime.laptop", json.dumps({
                **runtime(moved_to), "observation_generation": "g-c", "target_sha": moved_to, "incarnation": "C",
                "useful_events": 2, "useful_observed_at_epoch": now}))
            return result
        setattr(Store, name, laptop_reports_clean)
        try:
            return finished, await pin_tool(db, tmp_path, rollback=action == "rollback")
        finally:
            setattr(Store, name, original)
    finished, result = run(go())
    assert finished["recovery_gaps"] == [] and finished["recovery_pending"] == 0  # B alone looks clean
    assert result.get("readback") == moved_to
    obligations = result.get("obligations") or {}
    if prior in CLEAN_CONTROLS:
        assert result.get("reasons") == {"laptop": "delivered"} and obligations.get("laptop") is None
        assert result.get("status") == "PASS"
    else:
        assert result.get("reasons") == {"laptop": "open_obligation"}
        assert result.get("status") == "PARTIAL" and result.get("recovery_required") == ["laptop"]
        assert obligations.get("laptop") is not None
    assert fleet == ["workstation"]


@pytest.mark.parametrize("pending, gaps, carried", [
    (0, [], False),
    (False, [], True),
    (0.0, [], True),
    (-1, [], True),
    (None, [], True),
    ("0", [], True),
    (0, None, True),
    (0, {}, True),
])
def test_carry_shortcut_skips_only_an_exact_clean_report(pending, gaps, carried):
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.laptop", json.dumps(
                _laptop_row(PREVIOUS, recovery_pending=pending, recovery_gaps=gaps)))
            await store.stage_event_push_target_sha(TARGET)
            return await store.get("event_push.obligation.laptop")
        finally:
            store.stop()
    record_raw = run(go())
    assert (record_raw is not None) is carried, record_raw


@pytest.mark.parametrize("mismatch", ["old_pin", "deaf"])
def test_repeated_replacing_push_from_a_mismatched_host_writes_only_new_debt(mismatch):
    """A host left on an old pin replaces its row on every push; only a push that adds debt rewrites the record."""
    sha, version_ok = (LATER, True) if mismatch == "old_pin" else (PREVIOUS, False)

    async def go():
        store = Store(":memory:")
        store.start()
        writes = []
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.laptop", json.dumps(_laptop_row(sha, recovery_gaps=[NEW_GAP])))
            await store.submit(lambda conn: conn.set_trace_callback(
                lambda sql: writes.append(sql) if sql.startswith("INSERT") and "event_push.obligation." in sql
                else None))

            async def push():
                await store.begin_satellite_push("laptop", sha, 10, "A", version_ok=version_ok)
                return await store.get("event_push.obligation.laptop")
            first = await push()  # the first carry of a not-clean row creates the record
            created = len(writes)
            repeats = [await push() for _ in range(4)]
            repeated = len(writes) - created

            def undrained_range(conn):
                with conn:
                    conn.execute("INSERT INTO v2_chat_checkpoints VALUES "
                                 "('cp1','laptop','s','g','t','codex','1','n',?,0,0,0,'r1')", ("0" * 64,))
                    conn.execute("INSERT INTO v2_chat_recovery_ranges VALUES ('cp1','r1','',?,5,0)",
                                 (json.dumps({"start": 0, "end": 9, "digest": "0" * 32}),))
            await store.submit(undrained_range)
            extended = await push()  # new debt: written
            again = await push()  # nothing new: not written
            await store.stage_event_push_target_sha(TARGET)  # a pin change always appends
            moved = await store.get("event_push.obligation.laptop")
            return first, created, repeats, repeated, extended, again, moved
        finally:
            store.stop()
    first, created, repeats, repeated, extended, again, moved = run(go())
    assert created == 1 and json.loads(first)["gaps"] == [NEW_GAP]
    assert repeated == 0  # 050a93b5 rewrote the whole record on every replacing push
    assert repeats == [first] * 4
    assert json.loads(extended)["undrained"] == [["cp1", "r1"]] and json.loads(extended)["gaps"] == [NEW_GAP]
    assert again == extended
    record = json.loads(moved)
    assert [(p["old"], p["new"]) for p in record["pins"]] == [(PREVIOUS, TARGET)]
    assert record["gaps"] == [NEW_GAP] and record["undrained"] == [["cp1", "r1"]]


def test_daemon_start_still_refreshes_an_unchanged_record(tmp_path):
    """Daemon start keeps its behavior: it rewrites the record even when the row adds no debt."""
    db = str(tmp_path / "sessions.db")

    async def go():
        store = Store(db)
        store.start()
        try:
            await store.put(EVENT_PUSH_TARGET_SHA_KEY, PREVIOUS)
            await store.put("event_push.runtime.laptop", json.dumps(_laptop_row(LATER, recovery_gaps=[NEW_GAP])))
            await store.begin_satellite_push("laptop", LATER, 10, "A", version_ok=True)
            before = await store.get("event_push.obligation.laptop")
        finally:
            store.stop()
        store = Store(db, daemon_start=True)
        store.start()
        try:
            return before, await store.get("event_push.obligation.laptop")
        finally:
            store.stop()
    before, after = run(go())
    old, new = json.loads(before), json.loads(after)
    assert new["updated_at"] > old["updated_at"] and new["last_row"]["incarnation"] == "A"
    assert {k: new[k] for k in ("gaps", "pending", "undrained", "unparsed", "pins")} == \
        {k: old[k] for k in ("gaps", "pending", "undrained", "unparsed", "pins")}
