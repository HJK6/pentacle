"""Release schema timing uses independent SQLite copies and checks the seal boundary."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import shutil
import sqlite3

import pytest

from deploy.packet import schema_timing as timing


def write(root, sql):
    with closing(sqlite3.connect(root / "sessions.db")) as db:
        db.executescript(sql)


def make_index(root):
    write(root, "CREATE INDEX IF NOT EXISTS event_order ON event(position);")


def rebuild(root):
    write(root, "CREATE TABLE replacement(position INTEGER);"
                "INSERT INTO replacement SELECT position FROM event;"
                "INSERT INTO migration_state VALUES ('event_rebuild');")


def backfill(root):
    write(root, "UPDATE replacement SET position=position+10;"
                "INSERT INTO migration_state VALUES ('event_backfill');")


def checkpoints(root):
    with closing(sqlite3.connect((root / "sessions.db").as_uri() + "?mode=ro", uri=True)) as db:
        state = {marker: True for (marker,) in db.execute("SELECT name FROM migration_state")}
        if "event_backfill" in state:
            state["event_backfill"] = [row[0] for row in db.execute("SELECT position FROM replacement ORDER BY position")]
        return state


INDEX = timing.Step("index", make_index, frozenset({"sessions.db:index:event_order"}), True)
REBUILD = timing.Step("rebuild", rebuild, frozenset({"sessions.db:table:replacement", "checkpoint:event_rebuild"}))
BACKFILL = timing.Step("backfill", backfill, frozenset({"checkpoint:event_backfill"}), backfill=True)


def fixture(root, *, prepare=None, initialize_source=None):
    source, trial, control, live, preimage = (root / name for name in ("source", "trial", "control", "live", "preimage"))
    source.mkdir(parents=True)
    live.mkdir()
    if initialize_source is None:
        write(source, "CREATE TABLE event(position INTEGER); INSERT INTO event VALUES (42);"
                      "CREATE TABLE migration_state(name TEXT PRIMARY KEY);")
    else:
        initialize_source(source)
    with closing(sqlite3.connect(source / "sessions_archive.db")) as archive:
        archive.execute("CREATE TABLE history(position INTEGER)")
    if prepare is not None:
        prepare(source)
    shutil.copytree(source, trial)
    shutil.copytree(source, control)
    shutil.copytree(source, preimage)
    shutil.copy2(source / "sessions.db", live / "sessions.db")
    capture = {"method": "sqlite_backup", "prior": "a" * 40,
               "live_dir": str(live), "snapshot_dir": str(source), "captured_at": timing.utc(),
               "snapshot_files": timing.file_state(source)}
    receipt = root / "capture.json"
    receipt.write_text(json.dumps(capture))
    scope = timing.identity("a" * 40, "b" * 40, sha256(receipt.read_bytes()).hexdigest(), capture["captured_at"])
    return {"scope": scope, "capture_receipt": receipt, "timed": trial, "control": control,
            "checkpoints": checkpoints if initialize_source is None else lambda _: {}, "rollback_preimage": preimage}


def rehearse(steps, inputs, *, full_init=None):
    def initialize(root):
        for step in steps:
            step.run(root)

    return timing.rehearse(steps, full_init=full_init or initialize, **inputs)


def admit(result, inventory, scope, sealed_at):
    return timing.required_prebuilds(result, inventory, scope, sealed_at,
                                     receipt_sha256=timing.state_digest(result))


def test_real_index_rebuild_and_backfill_with_full_init_control(tmp_path):
    inputs = fixture(tmp_path)
    steps = (INDEX, REBUILD, BACKFILL)
    source = tmp_path / "source"
    source_bytes = (source / "sessions.db").read_bytes()
    result = rehearse(steps, inputs)
    sealed_at = timing.utc()
    assert not admit(result, timing.plan_rows(steps), inputs["scope"], sealed_at)
    timing.verify_prebuilds({}, {}, timing.plan_rows(steps), inputs["scope"], sealed_at, artifacts={},
                           expected_schema=result["full_init_schema_sha256"])
    with closing(sqlite3.connect(inputs["timed"] / "sessions.db")) as db:
        assert db.execute("SELECT position FROM replacement").fetchone() == (52,)
    assert (source / "sessions.db").read_bytes() == source_bytes


def test_real_store_initializer_matches_measured_index_and_version(tmp_path):
    from store import CLOSE_AUDIT_INDEX_DDL, SCHEMA_VERSION, Store

    def actual_startup(root):
        store = Store(str(root / "sessions.db"))
        store.start()
        assert store.stop()

    def prior_shape(root):
        actual_startup(root)
        write(root, "DROP INDEX ix_v2_close_audit_stream; PRAGMA user_version = 0;")

    def migrate(root):
        write(root, f"{CLOSE_AUDIT_INDEX_DDL}; PRAGMA user_version = {SCHEMA_VERSION};")

    inputs = fixture(tmp_path, initialize_source=prior_shape)
    changes = {"sessions.db:index:ix_v2_close_audit_stream", "sessions.db:pragma:user_version"}
    result = rehearse((timing.Step("store-startup-migration", migrate, frozenset(changes)),), inputs, full_init=actual_startup)
    assert result["initial_state_sha256"] != result["full_init_state_sha256"]
    assert result["full_init_schema_sha256"] == timing.readback_fingerprint(inputs["control"])


def test_full_initializer_catches_version_and_backfill_only_changes(tmp_path):
    steps = (REBUILD, BACKFILL)

    def different_backfill(root):
        for step in steps:
            step.run(root)
        write(root, "UPDATE replacement SET position=99")

    with pytest.raises(timing.TimingError, match="full initialization differs"):
        rehearse(steps, fixture(tmp_path / "data"), full_init=different_backfill)
    with pytest.raises(timing.TimingError, match="full initialization differs"):
        rehearse((), fixture(tmp_path / "version"), full_init=lambda root: write(root, "PRAGMA user_version=9"))
    with pytest.raises(timing.TimingError, match="needs a data checkpoint"):
        timing.plan_rows((replace(BACKFILL, changes=frozenset()),))


@pytest.mark.parametrize("extra", ["CREATE TABLE surprise (x);",
                                  "INSERT INTO migration_state VALUES ('unmeasured');"])
def test_full_initialization_detects_unmeasured_schema_or_checkpoint(tmp_path, extra):
    inputs = fixture(tmp_path)

    def full_init(root):
        make_index(root)
        write(root, extra)

    with pytest.raises(timing.TimingError, match="full initialization differs"):
        rehearse((INDEX,), inputs, full_init=full_init)


def test_reviewed_empty_inventory_still_runs_full_init(tmp_path):
    inputs = fixture(tmp_path)
    result = rehearse((), inputs)
    assert not admit(result, [], inputs["scope"], timing.utc())


def test_failed_sql_records_failure_and_blocks_seal(tmp_path):
    inputs = fixture(tmp_path)

    def fails(root):
        write(root, "CREATE INDEX doomed ON missing_table(x)")

    step = timing.Step("broken", fails, frozenset())
    result = rehearse((step,), inputs, full_init=lambda _: pytest.fail("failed rehearsal ran full initialization"))
    assert result["steps"][0]["error_class"] == "OperationalError"
    assert result["steps"][0]["passed"] is False
    with pytest.raises(timing.TimingError):
        admit(result, timing.plan_rows((step,)), inputs["scope"], timing.utc())


def test_rehearsal_refuses_live_path_and_linked_copy(tmp_path):
    inputs = fixture(tmp_path)
    live = tmp_path / "live"
    with pytest.raises(timing.TimingError, match="independent"):
        rehearse((INDEX,), dict(inputs, timed=live))
    link = inputs["timed"] / "sessions.db"
    link.unlink()
    link.hardlink_to(tmp_path / "source/sessions.db")
    with pytest.raises(timing.TimingError, match="linked"):
        rehearse((INDEX,), inputs)


@pytest.mark.parametrize("variant", ("missing", "duplicate", "extra", "failed", "late", "scope", "total"))
def test_missing_adulterated_or_late_timing_refuses(tmp_path, variant):
    inputs = fixture(tmp_path)
    result = rehearse((INDEX,), inputs)
    timing_rows = result["steps"]
    if variant == "missing":
        result = None
    elif variant in ("duplicate", "extra"):
        timing_rows.append({**timing_rows[0], "name": "other" if variant == "extra" else "index"})
    elif variant == "failed":
        timing_rows[0]["passed"] = False
    elif variant == "late":
        result["completed_at"] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    elif variant == "scope":
        result["scope"] = {**result["scope"], "candidate": "c" * 40}
    else:
        result["total_ns"] += 1
    with pytest.raises(timing.TimingError):
        admit(result, timing.plan_rows((INDEX,)), inputs["scope"], timing.utc())


def test_twenty_seconds_passes_and_slow_rebuild_refuses(tmp_path, monkeypatch):
    inputs = fixture(tmp_path)
    ticks = iter([0, timing.LIMIT_NS, 0, timing.LIMIT_NS + 1])
    monkeypatch.setattr(timing, "monotonic_ns", lambda: next(ticks))
    steps = (INDEX, REBUILD)
    result = rehearse(steps, inputs)
    assert result["steps"][0]["duration_ns"] == timing.LIMIT_NS
    with pytest.raises(timing.TimingError, match="compatible redesign"):
        admit(result, timing.plan_rows(steps), inputs["scope"], timing.utc())
    result["steps"][1]["duration_ns"] -= 1
    result["total_ns"] -= 1
    assert admit(result, timing.plan_rows(steps), inputs["scope"], timing.utc()) == {}


def test_slow_index_in_multi_step_release_retimes_full_initialization(tmp_path, monkeypatch):
    inputs = fixture(tmp_path / "before")
    ticks = iter([0, timing.LIMIT_NS + 1, 0, 5000, 0, 5000, 0, 1000, 0, 5000, 0, 5000])
    monkeypatch.setattr(timing, "monotonic_ns", lambda: next(ticks))
    steps = (INDEX, REBUILD, BACKFILL)
    inventory = timing.plan_rows(steps)
    slow_timing = rehearse(steps, inputs)
    built_at = timing.utc()

    def prepare(root):
        make_index(root)
        write(root, "INSERT INTO event VALUES (77)")

    fresh = fixture(tmp_path / "after", prepare=prepare)
    fast_timing = rehearse((replace(INDEX, changes=frozenset()), REBUILD, BACKFILL), fresh)
    digest = timing.readback_fingerprint(tmp_path / "after" / "source")
    assert digest != fast_timing["full_init_schema_sha256"]
    assert fast_timing["full_init_state_sha256"] != slow_timing["full_init_state_sha256"]
    retiming_raw = json.dumps(fast_timing).encode()
    scope = inputs["scope"]
    compatibility_raw = json.dumps({"prior": scope["prior"], "candidate": scope["candidate"],
                                    "observed_schema_sha256": digest, "passed": True,
                                    "completed_at": timing.utc()}).encode()
    sealed_at = timing.utc()
    slow = admit(slow_timing, inventory, scope, sealed_at)
    proof = {"schema": "pentacle.schema-prebuild.v1", "step": INDEX.name, "scope": inputs["scope"],
             "completed_at": built_at, "prior_compatible": True,
             "observed_schema_sha256": digest, "retiming": fast_timing,
             "retiming_sha256": timing.state_digest(fast_timing), "retiming_raw_sha256": sha256(retiming_raw).hexdigest(),
             "prior_compatibility_sha256": sha256(compatibility_raw).hexdigest()}
    artifacts = {"index": {"retiming": retiming_raw, "prior_compatibility": compatibility_raw}}
    expected_schema = slow_timing["full_init_schema_sha256"]
    with pytest.raises(timing.TimingError, match="missing or extra"):
        timing.verify_prebuilds(slow, {}, inventory, scope, sealed_at, artifacts={}, expected_schema=expected_schema)
    stale = deepcopy(proof)
    stale["retiming"]["scope"]["capture_sha256"] = scope["capture_sha256"]
    stale_raw = json.dumps(stale["retiming"]).encode()
    stale["retiming_raw_sha256"] = sha256(stale_raw).hexdigest()
    with pytest.raises(timing.TimingError, match="fresh"):
        timing.verify_prebuilds(slow, {"index": stale}, inventory, scope, sealed_at,
                               artifacts={"index": dict(artifacts["index"], retiming=stale_raw)}, expected_schema=expected_schema)
    incorrect = deepcopy(proof)
    incorrect["retiming"]["full_init_schema_sha256"] = "d" * 64
    incorrect_raw = json.dumps(incorrect["retiming"]).encode()
    incorrect.update(retiming_raw_sha256=sha256(incorrect_raw).hexdigest(), retiming_sha256=timing.state_digest(incorrect["retiming"]))
    with pytest.raises(timing.TimingError, match="differs from the reviewed final schema"):
        timing.verify_prebuilds(slow, {"index": incorrect}, inventory, scope, sealed_at,
                               artifacts={"index": dict(artifacts["index"], retiming=incorrect_raw)}, expected_schema=expected_schema)
    raw = json.dumps(slow_timing).encode()
    section = timing.build_packet_section(raw, sha256(raw).hexdigest(), inventory, scope, sealed_at,
                                          prior_activated_at=scope["captured_at"], prebuilds={"index": proof}, artifacts=artifacts)
    for artifact in ("retiming", "prior_compatibility"):
        with pytest.raises(timing.TimingError, match="raw digest differs"):
            timing.verify_packet_section(section, raw, inventory, scope, sealed_at,
                                         prior_activated_at=scope["captured_at"], readback={"index": digest},
                                         artifacts={"index": dict(artifacts["index"], **{artifact: b"{}"})})
    for bad in ({"index": "d" * 64}, {}):
        with pytest.raises(timing.TimingError, match="drifted"):
            timing.verify_packet_section(section, raw, inventory, scope, sealed_at,
                                         prior_activated_at=scope["captured_at"], artifacts=artifacts, readback=bad)
    timing.verify_packet_section(section, raw, inventory, scope, sealed_at,
                                 prior_activated_at=scope["captured_at"], artifacts=artifacts, readback={"index": digest})


def test_coordinated_duration_edit_does_not_match_the_seal(tmp_path):
    inputs = fixture(tmp_path)
    receipt = rehearse((INDEX,), inputs)
    sealed_digest = timing.state_digest(receipt)
    receipt["steps"][0]["duration_ns"] += 1
    receipt["total_ns"] += 1
    with pytest.raises(timing.TimingError, match="digest differs"):
        timing.required_prebuilds(receipt, timing.plan_rows((INDEX,)), inputs["scope"], timing.utc(),
                                  receipt_sha256=sealed_digest)


def test_packet_section_binds_raw_receipt_and_embedded_state(tmp_path):
    inputs = fixture(tmp_path)
    scope = inputs["scope"]
    steps = (INDEX, REBUILD)
    timing_data = rehearse(steps, inputs)
    raw = json.dumps(timing_data, indent=2).encode()
    raw_hash = sha256(raw).hexdigest()
    inventory = timing.plan_rows(steps)
    sealed_at = timing.utc()
    checks = {"prior_activated_at": scope["captured_at"], "artifacts": {}}
    section = timing.build_packet_section(raw, raw_hash, inventory, scope, sealed_at, prebuilds={}, **checks)
    assert json.loads(json.dumps(section))["inventory_ids"] == [INDEX.name, REBUILD.name]
    timing.verify_packet_section(section, raw, inventory, scope, sealed_at, readback={}, **checks)

    timing_data["steps"][0]["duration_ns"] += 1
    timing_data["total_ns"] += 1
    tampered = json.dumps(timing_data, indent=2).encode()
    with pytest.raises(timing.TimingError, match="raw digest differs"):
        timing.build_packet_section(tampered, raw_hash, inventory, scope, sealed_at, prebuilds={}, **checks)
    with pytest.raises(timing.TimingError, match="differs from its scope, inventory or artifact"):
        timing.verify_packet_section(dict(section, timing=timing_data), raw, inventory, scope, sealed_at, readback={}, **checks)
    with pytest.raises(timing.TimingError, match="predates the serving prior"):
        timing.verify_packet_section(section, raw, inventory, scope, sealed_at, artifacts={}, readback={},
                                     prior_activated_at=(timing.instant(sealed_at) + timedelta(seconds=1)).isoformat())


def test_capture_binds_snapshot_bytes_before_rehearsal(tmp_path):
    inputs = fixture(tmp_path)
    for root in (tmp_path / "source", inputs["timed"], inputs["control"]):
        write(root, "UPDATE event SET position=43")
    with pytest.raises(timing.TimingError, match="snapshot bytes differ from the capture receipt"):
        rehearse((INDEX,), inputs)


def test_rollback_preimage_cannot_be_used_as_working_copy(tmp_path):
    inputs = fixture(tmp_path)
    retained = inputs["rollback_preimage"]
    original = (retained / "sessions.db").read_bytes()
    result = rehearse((INDEX,), inputs)
    assert result["rollback_preimage_sha256"] == timing.state_digest(timing.file_state(retained))
    assert (retained / "sessions.db").read_bytes() == original
    with pytest.raises(timing.TimingError, match="retained copies"):
        rehearse((INDEX,), dict(inputs, rollback_preimage=retained, timed=retained))


@pytest.mark.parametrize("phase", ("step", "full_init"))
@pytest.mark.parametrize("retained", ("source", "preimage"))
def test_rehearsal_refuses_when_source_or_rollback_bytes_change(tmp_path, retained, phase):
    inputs = fixture(tmp_path)
    target = tmp_path / retained

    def touch(_root):
        write(target, "INSERT INTO event VALUES (7)")

    if phase == "step":
        steps, full_init = (timing.Step("touches-retained-copy", touch, frozenset()),), None
    else:
        steps, full_init = (), touch
    with pytest.raises(timing.TimingError, match="source or rollback bytes changed"):
        rehearse(steps, inputs, full_init=full_init)
