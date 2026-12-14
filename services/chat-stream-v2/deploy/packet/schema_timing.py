"""Clone-only schema rehearsal and evidence checks for release packets."""
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from itertools import combinations
import json
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic_ns


LIMIT_NS = 20_000_000_000
STORES = ("sessions.db", "sessions_archive.db")
PACKET_SECTION = "pentacle.release-schema-timing.v1"


class TimingError(ValueError):
    pass


@dataclass(frozen=True)
class Step:
    name: str
    run: Callable[[Path], None]
    changes: frozenset[str]
    additive: bool = False
    backfill: bool = False


def require(condition, detail):
    if not condition:
        raise TimingError(detail)


def instant(text):
    try:
        value = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise TimingError("invalid schema receipt timestamp") from None
    require(value.tzinfo is not None, "schema receipt timestamp needs a timezone")
    return value


def utc():
    return datetime.now(timezone.utc).isoformat()


def is_hash(value, length):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def state_digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity(prior, candidate, capture_sha256, captured_at):
    require(is_hash(prior, 40) and is_hash(candidate, 40), "invalid schema source pin")
    require(is_hash(capture_sha256, 64), "invalid schema snapshot receipt digest")
    instant(captured_at)
    return {"prior": prior, "candidate": candidate, "capture_sha256": capture_sha256,
            "captured_at": captured_at}


def check_scope(scope):
    require(isinstance(scope, dict) and set(scope) == {"prior", "candidate", "capture_sha256", "captured_at"},
            "invalid schema timing scope")
    identity(**scope)


def plan_rows(steps):
    steps = tuple(steps)
    for step in steps:
        require(not step.backfill or any(key.startswith("checkpoint:") for key in step.changes),
                f"backfill step {step.name} needs a data checkpoint")
        require(not (step.additive and step.backfill), f"backfill step {step.name} cannot be an additive prebuild")
    rows = [{"name": step.name, "changes": sorted(step.changes), "additive": step.additive,
             "backfill": step.backfill} for step in steps]
    names = [row["name"] for row in rows]
    require(len(set(names)) == len(names) and all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", name) for name in names),
            "invalid or repeated schema step")
    return rows


def file_state(root):
    result = {}
    for database in STORES:
        for suffix in ("", "-wal", "-shm"):
            file = root / (database + suffix)
            if suffix and not file.exists() and not file.is_symlink():
                continue
            try:
                info = file.lstat()
            except OSError as exc:
                raise TimingError(f"cannot read schema snapshot file {file.name}") from exc
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "schema snapshot includes a linked file")
            with file.open("rb") as handle:
                result[file.name] = {"sha256": file_digest(handle, "sha256").hexdigest(), "bytes": info.st_size}
    return result


def catalog(root, checkpoints=None):
    value = {}
    for database in STORES:
        with closing(sqlite3.connect((root / database).as_uri() + "?mode=ro", uri=True)) as db:
            value[f"{database}:pragma:user_version"] = db.execute("PRAGMA user_version").fetchone()[0]
            for kind, name, sql in db.execute("SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL"):
                if not name.startswith("sqlite_"):
                    value[f"{database}:{kind}:{name}"] = sql
    if checkpoints is not None:
        value.update({f"checkpoint:{key}": recorded for key, recorded in checkpoints(root).items()})
    return value


def readback_fingerprint(root):
    """Read the schema and versions through read-only connections."""
    return state_digest(catalog(Path(root).resolve(strict=True)))


def schema_fingerprint(state):
    return state_digest({key: value for key, value in state.items() if not key.startswith("checkpoint:")})


def receipt_object(raw, expected_sha256, label):
    require(isinstance(raw, bytes) and is_hash(expected_sha256, 64)
            and sha256(raw).hexdigest() == expected_sha256, f"{label} raw digest differs from the approved artifact")
    try:
        data = json.loads(raw)
    except (UnicodeError, ValueError) as exc:
        raise TimingError(f"{label} is not valid JSON") from exc
    require(isinstance(data, dict), f"{label} must be an object")
    return data


def changes(before, after):
    return {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


def rehearse(steps, *, scope, capture_receipt, timed, control, full_init, checkpoints, rollback_preimage):
    """Measure the actual migration groups and cross-check full candidate startup."""
    check_scope(scope)
    capture = receipt_object(Path(capture_receipt).read_bytes(), scope["capture_sha256"], "schema snapshot receipt")
    require(capture.get("method") in {"sqlite_backup", "stopped_pair"}
            and capture.get("captured_at") == scope["captured_at"] and capture.get("prior") == scope["prior"],
            "schema snapshot receipt identity differs")
    source, timed, control, preimage = (Path(path).resolve(strict=True)
                                        for path in (capture["snapshot_dir"], timed, control, rollback_preimage))
    live = Path(capture["live_dir"]).resolve()
    protected = tuple(dict.fromkeys((source, preimage)))
    require(all(a != b and a not in b.parents and b not in a.parents
                for a, b in combinations((timed, control, live, *protected), 2)),
            "schema rehearsal paths must be independent of the live store and retained copies")
    protected_states = {path: file_state(path) for path in protected}
    source_state = protected_states[source]
    require(capture.get("snapshot_files") == source_state, "schema snapshot bytes differ from the capture receipt")
    require(file_state(timed) == file_state(control) == source_state, "schema rehearsal copies differ from source")
    steps = tuple(steps)
    inventory = plan_rows(steps)
    recorded = []
    before = catalog(timed, checkpoints)
    initial_state = state_digest(before)
    initial_schema = schema_fingerprint(before)
    full_state = full_schema = None
    try:
        for step in steps:
            started = utc()
            tick = monotonic_ns()
            try:
                step.run(timed)
            except Exception as exc:
                recorded.append({"name": step.name, "started_at": started, "finished_at": utc(),
                                 "duration_ns": monotonic_ns() - tick, "passed": False,
                                 "error_class": type(exc).__name__})
                break
            duration = monotonic_ns() - tick
            finished = utc()
            after = catalog(timed, checkpoints)
            actual = changes(before, after)
            require(actual == step.changes, f"schema step {step.name} changed an unexpected object or checkpoint")
            recorded.append({"name": step.name, "started_at": started, "finished_at": finished,
                             "duration_ns": duration, "state_sha256": state_digest(after), "passed": True})
            before = after
        else:
            full_init(control)
            require(catalog(control, checkpoints) == before,
                    "full initialization differs from the measured schema steps")
            full_state = state_digest(before)
            full_schema = schema_fingerprint(before)
    finally:
        require(all(file_state(path) == contents for path, contents in protected_states.items()),
                "schema rehearsal source or rollback bytes changed")
    return {"schema": "pentacle.schema-timing.v1", "scope": scope, "inventory": inventory, "steps": recorded,
            "completed_at": utc(), "initial_state_sha256": initial_state, "full_init_state_sha256": full_state,
            "initial_schema_sha256": initial_schema, "full_init_schema_sha256": full_schema,
            "snapshot_files": source_state, "rollback_preimage_sha256": state_digest(protected_states[preimage]),
            "total_ns": sum(row["duration_ns"] for row in recorded)}


def required_prebuilds(timing, inventory, scope, sealed_at, *, receipt_sha256):
    """Check the digest-bound timing receipt before seal and return any slow steps."""
    require(is_hash(receipt_sha256, 64) and state_digest(timing) == receipt_sha256,
            "schema timing receipt digest differs from the seal")
    require(isinstance(timing, dict) and timing.get("schema") == "pentacle.schema-timing.v1" and timing.get("scope") == scope
            and timing.get("inventory") == inventory, "missing or mismatched schema timing receipt")
    check_scope(scope)
    rows = timing.get("steps")
    require(isinstance(rows, list) and len(rows) == len(inventory), "schema timing does not cover the exact inventory")
    previous = instant(scope["captured_at"])
    completed = instant(timing.get("completed_at"))
    require(previous <= completed <= instant(sealed_at), "schema timing is outside the preseal interval")
    state_fields = ("initial_state_sha256", "full_init_state_sha256", "initial_schema_sha256", "full_init_schema_sha256")
    require(all(is_hash(timing.get(key), 64) for key in state_fields), "missing full initialization result")
    require(is_hash(timing.get("rollback_preimage_sha256"), 64) and isinstance(timing.get("snapshot_files"), dict),
            "missing source or rollback byte evidence")
    require(len({step["name"] for step in inventory}) == len(inventory), "duplicate schema step")
    slow = {}
    total = 0
    for expected, measured in zip(inventory, rows, strict=True):
        require(isinstance(measured, dict) and measured.get("name") == expected["name"]
                and measured.get("passed") is True and is_hash(measured.get("state_sha256"), 64),
                "invalid or failed schema step timing")
        duration = measured.get("duration_ns")
        started, finished = instant(measured.get("started_at")), instant(measured.get("finished_at"))
        require(previous <= started <= finished <= completed and type(duration) is int and duration >= 0,
                "invalid schema step duration or timestamp")
        previous = finished
        total += duration
        if duration > LIMIT_NS:
            require(expected["additive"] is True, f"slow schema step {expected['name']} needs a compatible redesign")
            slow[expected["name"]] = expected
    require(total == timing.get("total_ns"), "schema timing total differs from its steps")
    expected_state = rows[-1]["state_sha256"] if rows else timing["initial_state_sha256"]
    require(expected_state == timing["full_init_state_sha256"], "full initialization state differs")
    if not rows:
        require(timing["initial_schema_sha256"] == timing["full_init_schema_sha256"], "empty inventory changed the schema")
    return slow


def verify_prebuilds(slow, proofs, inventory, scope, sealed_at, *, artifacts, expected_schema, readback=None):
    """Check approved prebuilds before sealing, then compare live readbacks at apply."""
    require(isinstance(proofs, dict) and isinstance(artifacts, dict) and set(proofs) == set(artifacts) == set(slow),
            "missing or extra schema prebuild proof or artifact")
    retimed_inventory = [{**row, "changes": []} if row["name"] in slow else row for row in inventory]
    for name in slow:
        proof = proofs[name]
        require(isinstance(proof, dict), "invalid schema prebuild proof")
        artifact = artifacts[name]
        require(isinstance(artifact, dict) and set(artifact) == {"retiming", "prior_compatibility"},
                "invalid schema prebuild artifacts")
        built_at = instant(proof.get("completed_at"))
        require(proof.get("schema") == "pentacle.schema-prebuild.v1" and proof.get("step") == name
                and proof.get("scope") == scope and proof.get("prior_compatible") is True
                and is_hash(proof.get("observed_schema_sha256"), 64), "invalid schema prebuild proof")
        timing = receipt_object(artifact["retiming"], proof.get("retiming_raw_sha256"), "schema retiming receipt")
        require(timing == proof.get("retiming") and isinstance(timing.get("scope"), dict),
                "schema prebuild retiming proof differs from its artifact")
        compatibility = receipt_object(artifact["prior_compatibility"], proof.get("prior_compatibility_sha256"),
                                       "prior compatibility receipt")
        require(compatibility.get("prior") == scope["prior"] and compatibility.get("candidate") == scope["candidate"]
                and compatibility.get("observed_schema_sha256") == proof["observed_schema_sha256"]
                and compatibility.get("passed") is True
                and built_at <= instant(compatibility.get("completed_at")) <= instant(sealed_at),
                "schema prebuild prior compatibility differs")
        fresh = timing["scope"]
        require(fresh.get("prior") == scope["prior"] and fresh.get("candidate") == scope["candidate"]
                and fresh.get("capture_sha256") != scope["capture_sha256"]
                and instant(scope["captured_at"]) <= built_at <= instant(fresh.get("captured_at")),
                "schema prebuild needs a fresh postbuild clone")
        require(not required_prebuilds(timing, retimed_inventory, fresh, sealed_at,
                                       receipt_sha256=proof.get("retiming_sha256")),
                "schema prebuild rerun still exceeds 20 seconds")
        require(timing["full_init_schema_sha256"] == expected_schema,
                "postbuild initialization differs from the reviewed final schema")
        require(timing.get("initial_schema_sha256") == proof["observed_schema_sha256"],
                "postbuild clone schema differs from the prepared instance")
        if readback is not None:
            require(readback.get(name) == proof["observed_schema_sha256"],
                    f"prepared schema drifted before restarting for {name}")


def build_packet_section(raw, expected_sha256, inventory, scope, sealed_at, *, prior_activated_at, prebuilds, artifacts):
    """Return the validated timing data to embed in the sealed release packet."""
    timing = receipt_object(raw, expected_sha256, "schema timing receipt")
    section = {"schema": PACKET_SECTION, "scope": scope, "inventory_ids": [row["name"] for row in inventory],
               "timing": timing, "timing_raw_sha256": expected_sha256,
               "timing_canonical_sha256": state_digest(timing), "prebuilds": prebuilds}
    _check_packet_section(section, timing, inventory, scope, sealed_at, prior_activated_at, artifacts, readback=None)
    return section


def verify_packet_section(section, raw, inventory, scope, sealed_at, *, prior_activated_at, artifacts, readback):
    """Check the sealed timing section and the read-only prebuild fingerprints at apply."""
    require(isinstance(section, dict) and isinstance(readback, dict), "invalid schema timing section or readback")
    timing = receipt_object(raw, section.get("timing_raw_sha256"), "schema timing receipt")
    _check_packet_section(section, timing, inventory, scope, sealed_at, prior_activated_at, artifacts, readback)


def _check_packet_section(section, timing, inventory, scope, sealed_at, prior_activated_at, artifacts, readback):
    require(set(section) == {"schema", "scope", "inventory_ids", "timing", "timing_raw_sha256",
                             "timing_canonical_sha256", "prebuilds"}
            and section["schema"] == PACKET_SECTION and section["scope"] == scope
            and section["inventory_ids"] == [row["name"] for row in inventory] and section["timing"] == timing,
            "schema timing section differs from its scope, inventory or artifact")
    check_scope(scope)
    require(instant(prior_activated_at) <= instant(scope["captured_at"]), "schema snapshot predates the serving prior")
    slow = required_prebuilds(timing, inventory, scope, sealed_at, receipt_sha256=section["timing_canonical_sha256"])
    verify_prebuilds(slow, section["prebuilds"], inventory, scope, sealed_at, artifacts=artifacts,
                     expected_schema=timing["full_init_schema_sha256"], readback=readback)
