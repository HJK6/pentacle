"""Poll-driven admission for the daemon host's shared gate runner and configured peer runners.

The daemon host's resource keeps its local process and load checks. A peer
resource is admitted from one fresh observation taken over the daemon's peer
route; its run is bound to the lease by hold id and cleaned up by the daemon.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
import re
import secrets
import subprocess
import time
import uuid


log = logging.getLogger(__name__)

VERBS = ("ask", "poll", "release", "status", "move", "hold", "resume", "approve",
         "cancel", "quiet_add", "quiet_remove")
CHECKS = ("runner_process", "quiet_window", "host_load")
MAX_SECONDS = 14400
DEFAULT_MAX_SECONDS = 8400
RELEASE_SECONDS = 120
SILENCE_SECONDS = 90
MARGIN_SECONDS = 600
NOTICE_SECONDS = 300
PEER_OBSERVE_SECONDS = 8
PEER_STALE_SECONDS = 90
PEER_BIND_SECONDS = 180
PEER_RECONCILE_SECONDS = 30
PEER_LOCK = "/tmp/pentacle-peer-gate.lock"

_ENVELOPE = {"type", "request_id", "from_stream_id", "stream_token", "_auth_context"}
_FIELDS = {
    "ask": {"spec", "commit", "pid", "process_start", "expect_seconds", "max_seconds", "run_host", "profile"},
    "poll": {"id", "secret"},
    "release": {"id", "secret", "exit_code"},
    "status": {"host", "id"},
    "move": {"id", "first", "before"},
    "hold": {"id", "reason", "until"},
    "resume": {"id"},
    "approve": {"id", "check", "reason"},
    "cancel": {"id", "reason"},
    "quiet_add": {"daily", "reason", "host", "owner"},
    "quiet_remove": {"id"},
}
_PEER_COLUMNS = ("run_host", "profile", "peer_process", "peer_duplicates", "peer_cleanup")
_RECORD_JSON = ("approvals", "failures", "notices", "load_sample", "peer_process", "peer_duplicates", "peer_cleanup")
_CLOCK_RANGE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])-([01][0-9]|2[0-3]):([0-5][0-9])")
_INTERPRETER = re.compile(r"(?:python(?:[23](?:\.[0-9]+)?)?|bash|zsh|sh|dash)")
_SCRIPT_FLAGS = {"-I", "-u", "-B", "-E", "-s", "-S", "-O", "-OO", "-l", "-x"}


def initialize(conn):
    statements = (
        """CREATE TABLE IF NOT EXISTS gate_requests (
            id TEXT PRIMARY KEY, resource TEXT NOT NULL, owner_stream TEXT NOT NULL,
            spec TEXT NOT NULL, commit_sha TEXT NOT NULL, launcher_pid INTEGER NOT NULL,
            process_start TEXT NOT NULL, secret_hash TEXT NOT NULL,
            expect_seconds INTEGER NOT NULL, max_seconds INTEGER NOT NULL,
            position INTEGER NOT NULL, asked_at REAL NOT NULL, last_poll REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'waiting', hold_id TEXT, started_at REAL,
            ended_at REAL, end_cause TEXT, actual_seconds REAL, exit_code INTEGER,
            held_reason TEXT, held_until REAL, cancel_reason TEXT,
            approvals TEXT NOT NULL DEFAULT '{}', failures TEXT NOT NULL DEFAULT '{}',
            notices TEXT NOT NULL DEFAULT '[]', load_sample TEXT
        )""",
        """CREATE INDEX IF NOT EXISTS gate_requests_line ON gate_requests(resource, state, position)""",
        """CREATE UNIQUE INDEX IF NOT EXISTS gate_requests_running ON gate_requests(resource)
            WHERE state = 'running'""",
        """CREATE TABLE IF NOT EXISTS gate_quiet_windows (
            id TEXT PRIMARY KEY, resource TEXT NOT NULL, daily TEXT NOT NULL,
            start_minute INTEGER NOT NULL, end_minute INTEGER NOT NULL, reason TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS gate_quiet_claim_owners (
            id TEXT PRIMARY KEY,
            owner_stream TEXT NOT NULL, owner_generation TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS gate_poll_clock (
            resource TEXT PRIMARY KEY, last_poll REAL NOT NULL, resumed_at REAL NOT NULL
        )""",
    )
    for statement in statements:
        conn.execute(statement)
    # Peer runner facts are additive and NULL on every daemon-host row.
    present = {row[1] for row in conn.execute("PRAGMA table_info(gate_requests)")}
    for column in _PEER_COLUMNS:
        if column not in present:
            conn.execute(f"ALTER TABLE gate_requests ADD COLUMN {column} TEXT")


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _instant(value):
    if not isinstance(value, str):
        raise ValueError("gate_time_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.utcoffset() != timedelta(0):
            raise ValueError
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("gate_time_invalid") from exc


def _live(row, now):
    return (row is not None and row["released_at"] is None
            and (not row["expires_at"] or _instant(row["expires_at"]) > now))


def _text(args, field, *, limit=1000):
    value = args.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise ValueError(f"gate_arguments_invalid: {field}")
    return value.strip()


def _secret_hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    start: str
    stat: str
    command: str

    @property
    def live(self):
        return not self.stat.startswith("Z")


def snapshot_processes():
    """Read identity, ancestry and argv from the same bounded ps invocation."""
    output = subprocess.check_output(
        ["/bin/ps", "-ww", "-axo", "pid=,ppid=,lstart=,stat=,command="],
        env={"LC_ALL": "C", "TZ": "UTC0"}, text=True, errors="replace", timeout=5,
    )
    processes = {}
    for line in output.splitlines():
        fields = line.split(None, 8)
        if len(fields) == 9 and fields[0].isdigit() and fields[1].isdigit():
            pid, ppid = map(int, fields[:2])
            processes[pid] = Process(pid, ppid, " ".join(fields[2:7]), fields[7], fields[8])
    if not processes:
        raise ValueError("empty ps snapshot")
    return processes


def _script_argv(command):
    words = command.split()
    if words and _INTERPRETER.fullmatch(os.path.basename(words[0]).lower()):
        words = words[1:]
        while words and words[0] in _SCRIPT_FLAGS:
            words = words[1:]
    return words


def _launcher(process):
    words = _script_argv(process.command)
    return (len(words) >= 3 and os.path.basename(words[0]) == "agent-orch"
            and words[1:3] == ["gate", "run"])


def _gate_mode(words):
    # run_gate.py uses one positional gate. Its value-bearing long options
    # may precede it, and --changed-tests is a switch without a value.
    args = iter(words)
    for arg in args:
        if arg == "--":
            return next(args, None)
        if arg.startswith("--"):
            if "=" not in arg and arg != "--changed-tests":
                next(args, None)
        elif not arg.startswith("-"):
            return arg
    return None


def _reserved(process):
    if not process.live:
        return None
    words = _script_argv(process.command)
    if not words:
        return None
    name = os.path.basename(words[0])
    if name == "run_gate.py":
        mode = _gate_mode(words[1:])
        return f"{name} {mode}" if mode in {"unit", "merge", "soak"} else None
    if name in {"run-nightly-soak.sh", "plain_release.sh"}:
        return name
    if words[0] == "deploy/coordinated.py" or words[0].endswith("/deploy/coordinated.py"):
        return "deploy/coordinated.py"
    return None


def _descends(processes, pid, ancestor):
    seen = set()
    while pid in processes and pid not in seen:
        seen.add(pid)
        pid = processes[pid].ppid
        if pid == ancestor:
            return True
    return False


def _matches(row, processes):
    process = processes.get(row["launcher_pid"])
    return bool(process and process.live and process.start == row["process_start"])


def _window_hit(windows, now, end):
    midnight = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today = midnight.timestamp()
    hits = []
    for window in windows:
        for day in (-86400, 0, 86400):
            start_at = today + day + window["start_minute"] * 60
            end_at = today + day + window["end_minute"] * 60
            if end_at <= start_at:
                end_at += 86400
            if now < end_at and start_at < end:
                hits.append((start_at, {**window, "end_at": _stamp(end_at)}))
    return min(hits, key=lambda hit: hit[0])[1] if hits else None


def _held(row, now):
    return row["held_reason"] is not None and (row["held_until"] is None or row["held_until"] > now)


def _silent(row, now, resumed):
    return now - max(row["last_poll"], resumed) >= SILENCE_SECONDS


def _position(rows, ident):
    return next((index for index, row in enumerate(rows, 1) if row["id"] == ident), None)


def _request_view(row, now, resumed):
    return {
        "id": row["id"], "owner_stream": row["owner_stream"], "spec": row["spec"],
        "commit": row["commit_sha"], "state": row["state"], "hold_id": row["hold_id"],
        "started_at": _stamp(row["started_at"]) if row["started_at"] is not None else None,
        "silent": _silent(row, now, resumed), "held": _held(row, now),
        "held_reason": row["held_reason"], "cancel_reason": row["cancel_reason"],
        "held_until": _stamp(row["held_until"]) if row["held_until"] is not None else None,
        "expect_seconds": row["expect_seconds"], "approvals": json.loads(row["approvals"]),
    }


def _record(row):
    """One request in any state for the FD's request-to-lease-to-execution readback."""
    record = {key: row[key] for key in row.keys() if key not in {"secret_hash", "commit_sha"}}
    record["commit"] = row["commit_sha"]
    for key in _RECORD_JSON:
        if record.get(key) is not None:
            record[key] = json.loads(record[key])
    for key in ("asked_at", "last_poll", "started_at", "ended_at", "held_until"):
        if record.get(key) is not None:
            record[key] = _stamp(record[key])
    return record


@dataclass(frozen=True)
class PeerObservation:
    """Facts read from a peer in one call; `view` is None when they cannot be trusted."""
    view: dict | None
    processes: tuple = ()
    lock: dict | None = None
    reason: str | None = None

    @property
    def ok(self):
        return self.view is not None

    def unavailable(self):
        return {"source": "unavailable", "reason": self.reason}


def _peer_process(item):
    if not isinstance(item, dict):
        raise ValueError("process_invalid")
    for key in ("pid", "ppid", "pgid"):
        if type(item.get(key)) is not int:
            raise ValueError("process_invalid")
    if (type(item.get("started")) not in {int, float} or not all(
            isinstance(item.get(key), str) for key in ("identity", "stat", "command"))
            or not isinstance(item.get("window"), (str, type(None)))):
        raise ValueError("process_invalid")
    return {key: item[key] for key in ("pid", "ppid", "pgid", "identity", "started", "stat", "command", "window")}


def _peer_observation(raw, expected, now):
    """Fail closed on anything but a current, well-formed observation of the expected host."""
    try:
        if not isinstance(raw, dict):
            raise ValueError("observation_invalid")
        host = raw.get("host")
        if not isinstance(host, str) or host.lower() != expected.lower():
            raise ValueError("wrong_host")
        if abs(now - _instant(raw.get("clock"))) > PEER_STALE_SECONDS:
            raise ValueError("stale")
        load, cores, boot = raw.get("cpu_load_1m"), raw.get("logical_cores"), raw.get("boot_id")
        if type(load) not in {int, float} or not math.isfinite(load) or load < 0:
            raise ValueError("load_invalid")
        if type(cores) is not int or cores <= 0:
            raise ValueError("cores_invalid")
        if not isinstance(boot, str) or not boot:
            raise ValueError("boot_invalid")
        if not isinstance(raw.get("processes"), list):
            raise ValueError("process_invalid")
        processes = tuple(_peer_process(item) for item in raw["processes"])
        lock = raw.get("lock")
        if (not isinstance(lock, dict) or type(lock.get("exists")) is not bool
                or not isinstance(lock.get("owner"), (str, type(None)))):
            raise ValueError("lock_invalid")
    except ValueError as exc:
        return PeerObservation(None, reason=str(exc).split(":", 1)[0])
    view = {"host": host, "system": raw.get("system"), "boot_id": boot, "cpu_load_1m": load,
            "logical_cores": cores, "clock": raw["clock"], "observed_at": _stamp(now), "source": "peer"}
    return PeerObservation(view, processes, {"exists": lock["exists"], "owner": lock["owner"]})


def _argv_carries(process, hold):
    return hold in process["command"].split()


def _carries(process, hold):
    return not process["stat"].startswith("Z") and (
        _argv_carries(process, hold) or process["window"] == hold)


def _roots(processes, hold):
    """Launched runs for a hold: argv carriers whose parent is not itself one."""
    carriers = {p["pid"]: p for p in processes if _argv_carries(p, hold) and not p["stat"].startswith("Z")}
    return sorted((p for p in carriers.values() if p["ppid"] not in carriers),
                  key=lambda p: (p["started"], p["pid"]))


def _target(process):
    return {"pid": process["pid"], "pgid": process["pgid"], "identity": process["identity"]}


class GateQueue:
    def __init__(self, store, host, *, host_sample, snapshot=snapshot_processes,
                 clock=time.time, core_count=os.cpu_count, peers=None):
        self.store = store
        self.host = host
        self.resource = f"gate-runner:{host}"
        self.host_sample = host_sample
        self.snapshot = snapshot
        self.clock = clock
        self.core_count = core_count
        # The daemon's peer route: runner(host) -> configuration or None,
        # observe(host) -> facts, cleanup(host, hold_id, targets, release_lock=...).
        self.peers = peers
        self.started_at = clock()
        # Keep a newly queued launcher out of the gap between another poll's
        # process snapshot and its transaction.
        self.snapshot_lock = asyncio.Lock()
        # A peer observation never holds snapshot_lock: a slow route must not
        # delay the daemon host's own launchers.
        self._observe_locks = {}
        self._cleanup_tasks = {}
        self._cleanup_again = set()

    def _host_of(self, resource):
        return resource.split(":", 1)[1]

    def _peer_config(self, host):
        config = self.peers.runner(host) if self.peers is not None and host != self.host else None
        return config if isinstance(config, dict) and config.get("profiles") else None

    def _resource(self, host):
        if host is None or host == self.host:
            return self.resource
        if not isinstance(host, str) or self._peer_config(host) is None:
            raise ValueError("gate_host_unsupported")
        return f"gate-runner:{host}"

    async def _observe(self, host):
        expected = (self._peer_config(host) or {}).get("hostname") or host
        async with self._observe_locks.setdefault(host, asyncio.Lock()):
            try:
                raw = await asyncio.wait_for(self.peers.observe(host), PEER_OBSERVE_SECONDS + 1)
            except (Exception, asyncio.TimeoutError) as exc:  # noqa: BLE001 - any route failure fails closed
                log.warning("gate peer observation failed host=%s: %s", host, type(exc).__name__)
                return PeerObservation(None, reason=f"route_{type(exc).__name__}")
        return _peer_observation(raw, expected, self.clock())

    async def _route(self, args):
        """Resource of an authenticated poll or release, checked before any peer observation."""
        ident, secret = (_text(args, field, limit=128) for field in ("id", "secret"))
        # Routing only: the writer transaction re-authenticates the row it acts on.
        row = await self.store.read_feature(lambda conn: conn.execute(
            "SELECT resource, secret_hash FROM gate_requests WHERE id=?", (ident,)).fetchone())
        if row is None or not secrets.compare_digest(_secret_hash(secret), row["secret_hash"]):
            raise ValueError("gate_request_unauthorized")
        return row["resource"]

    async def request(self, action, args, auth, *, identity, front_desk, outbound):
        if action not in _FIELDS or args.keys() - _ENVELOPE - _FIELDS[action]:
            raise ValueError("gate_arguments_invalid")
        if action in {"ask", "poll", "release"} and not auth.get("peer_loopback"):
            raise ValueError("gate_host_unsupported")
        if action == "ask" and (not auth.get("token_verified") or auth.get("scoped_principal")
                                or auth.get("dot_principal")):
            raise ValueError("gate_unauthorized")
        if action == "status" and not any(auth.get(key) for key in (
            "operator_authenticated", "token_verified", "service_authenticated",
            "scoped_principal", "dot_principal",
        )):
            raise ValueError("gate_unauthorized")

        resource = self.resource
        if action == "ask":
            resource = self._resource(args.get("run_host"))
            if resource != self.resource and args.get("profile") not in self._peer_config(
                    self._host_of(resource))["profiles"]:
                raise ValueError("gate_profile_ineligible")
        elif action in {"poll", "release"}:
            resource = await self._route(args)
        elif action == "status" and "id" in args:
            return await self._read(_text(args, "id", limit=128))
        elif action in {"status", "quiet_add"}:
            resource = self._resource(args.get("host"))
        host = self._host_of(resource)
        peer = resource != self.resource
        observation = await self._observe(host) if peer and action in {"poll", "status"} else None

        notices = []

        async def execute(processes=None, sample=None):
            def op(conn):
                now = self.clock()
                if action == "status":
                    return self._status(conn, resource, processes, sample, observation, now)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if action in {"poll", "release"}:
                        row = self._authenticate(conn, args)
                        if action == "poll":
                            result = self._poll(conn, row, processes, sample, observation, now, front_desk, notices)
                        else:
                            result = self._release(conn, row, args, now)
                    else:
                        try:
                            # Asking is seat-owned even if this connection also
                            # supplied a separately valid operator credential.
                            caller = {**auth, "operator_authenticated": False} if action == "ask" else auth
                            actor, privileged = identity(conn, caller)
                        except ValueError as exc:
                            raise ValueError("gate_unauthorized") from exc
                        if action == "ask":
                            result = self._ask(conn, resource, args, actor, processes, now)
                        elif action == "quiet_remove":
                            result = self._quiet_remove(conn, args, actor, auth.get("session_generation"), privileged)
                        elif privileged or action == "cancel" and (
                                self._row(conn, _text(args, "id", limit=128)) or {"owner_stream": None}
                        )["owner_stream"] == actor:
                            # The booker may cancel its own request.
                            result = self._control(conn, resource, action, args, now)
                        else:
                            raise ValueError("gate_unauthorized")
                    conn.commit()
                    return result
                except BaseException:
                    conn.rollback()
                    raise

            return await self.store.submit(op)

        if action in {"ask", "poll", "status"}:
            async with self.snapshot_lock:
                try:
                    processes = await asyncio.to_thread(self.snapshot)
                except (OSError, ValueError, subprocess.SubprocessError):
                    log.warning("gate queue process snapshot unavailable", exc_info=True)
                    processes = None
                sample = self.host_sample().get(self.host) if action != "ask" and not peer else None
                result = await execute(processes, sample)
        else:
            result = await execute()

        if peer and action in {"poll", "release"}:
            self._schedule_cleanup(host)
        for notice in notices:
            try:
                if outbound is not None:
                    await outbound.enqueue(**notice)
                else:
                    log.warning("outbound queue unavailable for %s", notice["dedupe_key"])
            except Exception:
                log.exception("could not enqueue %s", notice["dedupe_key"])
        return result

    async def _read(self, ident):
        row = await self.store.read_feature(lambda conn: conn.execute(
            "SELECT * FROM gate_requests WHERE id=?", (ident,)).fetchone())
        if row is None:
            raise ValueError("gate_request_unknown")
        return {"request": _record(row)}

    def _row(self, conn, ident):
        return conn.execute("SELECT * FROM gate_requests WHERE id=?", (ident,)).fetchone()

    def _authenticate(self, conn, args):
        ident, secret = (_text(args, field, limit=128) for field in ("id", "secret"))
        row = self._row(conn, ident)
        if row is None or not secrets.compare_digest(_secret_hash(secret), row["secret_hash"]):
            raise ValueError("gate_request_unauthorized")
        return row

    def _line(self, conn, resource):
        return conn.execute(
            "SELECT * FROM gate_requests WHERE resource=? AND state IN ('running', 'waiting') ORDER BY position",
            (resource,),
        ).fetchall()

    def _windows(self, conn, resource):
        return [dict(window) for window in conn.execute(
            "SELECT * FROM gate_quiet_windows WHERE resource=? ORDER BY start_minute, id", (resource,),
        )]

    def _hold(self, conn, hold_id, resource):
        return conn.execute("SELECT * FROM holds WHERE id=? AND resource=?", (hold_id, resource)).fetchone()

    def _live_hold(self, conn, resource, now):
        rows = conn.execute("SELECT * FROM holds WHERE resource=? AND released_at IS NULL",
                            (resource,))
        return next((row for row in rows if _live(row, now)), None)

    def _ask(self, conn, resource, args, actor, processes, now):
        pid = args.get("pid")
        process = (processes or {}).get(pid) if type(pid) is int else None
        if not process or not process.live or process.start != args.get("process_start") or not _launcher(process):
            raise ValueError("gate_host_unsupported")
        bound = args.get("max_seconds", DEFAULT_MAX_SECONDS)
        if type(bound) is int and bound > MAX_SECONDS:
            raise ValueError("gate_max_too_long")
        expect = args.get("expect_seconds")
        if type(expect) is not int or type(bound) is not int or not 0 < expect <= bound:
            raise ValueError("gate_expect_invalid")
        # One launcher books one runner, whichever resource it asked for first.
        if conn.execute("""
            SELECT 1 FROM gate_requests WHERE state IN ('running', 'waiting') AND launcher_pid=? AND process_start=?
        """, (pid, process.start)).fetchone():
            raise ValueError("gate_launcher_already_queued")
        spec = _text(args, "spec", limit=256)
        commit = _text(args, "commit", limit=128)
        position = conn.execute(
            "SELECT coalesce(max(position), 0) + 1 FROM gate_requests WHERE resource=? AND state='waiting'",
            (resource,),
        ).fetchone()[0]
        ident, secret = "gate-" + uuid.uuid4().hex, secrets.token_urlsafe(32)
        peer = resource != self.resource
        conn.execute("""
            INSERT INTO gate_requests (
                id, resource, owner_stream, spec, commit_sha, launcher_pid, process_start, secret_hash,
                expect_seconds, max_seconds, position, asked_at, last_poll, run_host, profile
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ident, resource, actor, spec, commit, pid, process.start, _secret_hash(secret),
              expect, bound, position, now, now,
              self._host_of(resource) if peer else None, args["profile"] if peer else None))
        return {"id": ident, "secret": secret, "state": "waiting"}

    def _resumed(self, conn, resource, now):
        row = conn.execute("SELECT last_poll, resumed_at FROM gate_poll_clock WHERE resource=?",
                           (resource,)).fetchone()
        if row is None or now - max(self.started_at, row["last_poll"]) > SILENCE_SECONDS:
            return now if row is not None else self.started_at
        return max(self.started_at, row["resumed_at"])

    def _disposition(self, conn, row, processes, now, resumed):
        if not _matches(row, processes):
            return "process_exit" if row["state"] == "running" else "abandoned"
        if row["state"] == "running":
            hold = self._hold(conn, row["hold_id"], row["resource"])
            if not _live(hold, now):
                return (hold["release_cause"] or "expired") if hold is not None else "hold_missing"
            if _silent(row, now, resumed) and not any(
                process.live and _descends(processes, process.pid, row["launcher_pid"])
                for process in processes.values()
            ):
                return "launcher_silent"
        return None

    def _peer_disposition(self, row, observation, now):
        """End a running peer row whose execution was lost or never started."""
        if row["state"] != "running" or observation is None or not observation.ok:
            return None
        granted = json.loads(row["load_sample"] or "null") or {}
        if granted.get("boot_id") and granted["boot_id"] != observation.view["boot_id"]:
            return "peer_lost"
        if (row["peer_process"] is None and not _roots(observation.processes, row["hold_id"])
                and now - row["started_at"] > PEER_BIND_SECONDS):
            return "peer_unbound"
        return None

    def _bind(self, conn, row, observation, now):
        """Record the first launched run for the lease; queue other launched runs for killing."""
        if row["state"] != "running" or observation is None or not observation.ok:
            return
        roots = _roots(observation.processes, row["hold_id"])
        bound = json.loads(row["peer_process"] or "null")
        if bound is None and roots:
            first = roots[0]
            bound = {**_target(first), "command_sha256": hashlib.sha256(first["command"].encode()).hexdigest(),
                     "first_seen": _stamp(now)}
        if bound is None:
            return
        duplicates = json.loads(row["peer_duplicates"] or "[]")
        known = {(item["pid"], item["identity"]) for item in duplicates}
        for root in roots:
            if (root["pid"], root["identity"]) == (bound["pid"], bound["identity"]):
                bound["last_seen"] = _stamp(now)
            elif (root["pid"], root["identity"]) not in known:
                duplicates.append({**_target(root), "seen_at": _stamp(now), "state": "pending"})
        conn.execute("UPDATE gate_requests SET peer_process=?, peer_duplicates=? WHERE id=?",
                     (json.dumps(bound), json.dumps(duplicates) if duplicates else None, row["id"]))

    def _end(self, conn, row, now, cause, *, exit_code=None):
        if row["hold_id"]:
            conn.execute("""
                UPDATE holds SET released_at=?, release_cause=?
                WHERE id=? AND resource=? AND released_at IS NULL
            """, (_stamp(now), cause, row["hold_id"], row["resource"]))
        state = "abandoned" if cause == "abandoned" else "ended"
        actual = 0 if row["started_at"] is None else max(0, now - row["started_at"])
        # A started peer run owes cleanup from this same transaction, so a crash
        # between commit and the remote signal cannot lose it.
        cleanup = (json.dumps({"state": "pending", "since": _stamp(now)})
                   if row["resource"] != self.resource and row["hold_id"] else None)
        conn.execute("""
            UPDATE gate_requests SET state=?, ended_at=?, end_cause=?, actual_seconds=?, exit_code=?, failures='{}',
                peer_cleanup=coalesce(?, peer_cleanup)
            WHERE id=?
        """, (state, now, cause, actual, exit_code, cleanup, row["id"]))

    def _terminal(self, row):
        state = "finished" if row["end_cause"] == "command_exit" else "cancelled"
        return {"id": row["id"], "state": state, "cause": row["end_cause"], "position": None}

    def _release(self, conn, row, args, now):
        code = args.get("exit_code")
        if type(code) is not int or not 0 <= code <= 255:
            raise ValueError("gate_arguments_invalid: exit_code")
        if row["state"] == "running":
            hold = self._hold(conn, row["hold_id"], row["resource"])
            if not _live(hold, now):
                cause = (hold["release_cause"] or "expired") if hold is not None else "hold_missing"
            else:
                cause = "cancelled" if row["cancel_reason"] else "command_exit"
            self._end(conn, row, now, cause, exit_code=code)
        elif row["state"] in {"ended", "abandoned"}:
            conn.execute("UPDATE gate_requests SET exit_code=coalesce(exit_code, ?) WHERE id=?", (code, row["id"]))
        else:
            raise ValueError("gate_request_not_started")
        return {"id": row["id"], "released": True}

    def _checks(self, row, processes, windows, sample, now, observation=None):
        approvals = json.loads(row["approvals"])
        failures = {}
        peer = row["resource"] != self.resource
        if peer and (observation is None or not observation.ok):
            # An untrusted observation is not a fact an approval can waive.
            facts = (observation or PeerObservation(None, reason="not_observed")).unavailable()
            failures["host_load"] = facts
            failures["runner_process"] = facts
        elif "runner_process" not in approvals:
            if peer:
                owner = observation.lock["owner"]
                for process in sorted(observation.processes, key=lambda proc: proc["pid"]):
                    name = _reserved(Process(process["pid"], process["ppid"], process["identity"],
                                             process["stat"], process["command"]))
                    if not name and owner and _carries(process, owner):
                        name = "peer gate lock owner"
                    if name:
                        failures["runner_process"] = {"process": name, "pid": process["pid"]}
                        break
            else:
                for process in sorted(processes.values(), key=lambda proc: proc.pid):
                    name = _reserved(process)
                    if name:
                        failures["runner_process"] = {"process": name, "pid": process.pid}
                        break
        if "quiet_window" not in approvals:
            window = _window_hit(windows, now, now + row["expect_seconds"] + MARGIN_SECONDS)
            if window:
                failures["quiet_window"] = {"window": window["id"], "daily": window["daily"],
                                            "end_at": window["end_at"], "expect_seconds": row["expect_seconds"]}
        if peer and observation is not None and observation.ok:
            load, cores = observation.view["cpu_load_1m"], observation.view["logical_cores"]
            if "host_load" not in approvals and load > cores:
                failures["host_load"] = {"cpu_load_1m": load, "logical_cores": cores,
                                         "observed_at": observation.view["observed_at"], "source": "peer"}
        elif not peer and "host_load" not in approvals:
            cores = self.core_count()
            load = sample.get("cpu_load_1m") if sample else None
            stamp = sample.get("sampled_at") if sample else None
            try:
                age = now - _instant(stamp)
            except ValueError:
                age = None
            if (age is None or age > 90 or age < 0 or not cores
                    or type(load) not in {int, float} or not math.isfinite(load) or load > cores):
                failures["host_load"] = {"cpu_load_1m": load, "logical_cores": cores, "sampled_at": stamp}
        return failures

    def _notice(self, conn, row, kind, front_desk, notices, detail):
        marked = json.loads(row["notices"])
        if kind in marked or not front_desk:
            return
        # The desk binding: its generation fences the notice, and a desk rebind retargets it.
        binding = front_desk(conn) or {}
        recipient = binding.get("stream_id")
        if not recipient:
            return
        key = f"gate:{row['id']}:{kind}"
        conn.execute("UPDATE gate_requests SET notices=? WHERE id=?",
                     (json.dumps([*marked, kind]), row["id"]))
        notice_body = (f"Gate {row['id']} from {row['owner_stream']} for {row['spec']} at "
                       f"{row['commit_sha']} {detail}")
        notices.append({"kind": "gate_queue", "dedupe_key": key, "recipient_stream_id": recipient,
                        "body": notice_body, "tell_id": key,
                        "metadata": {"authority_generation": binding.get("generation")}})

    def _record_checks(self, conn, row, failures, now, front_desk, notices):
        before = json.loads(row["failures"])
        failing_since = {name: before.get(name, now) for name in failures}
        conn.execute("UPDATE gate_requests SET failures=? WHERE id=?",
                     (json.dumps(failing_since), row["id"]))
        for name, facts in failures.items():
            if now - failing_since[name] >= NOTICE_SECONDS:
                self._notice(conn, self._row(conn, row["id"]), name, front_desk, notices,
                             f"is waiting on {name} ({json.dumps(facts, sort_keys=True)}). "
                             "It starts automatically when the check passes. "
                             f'To override: agent-orch gate approve {row["id"]} --check {name} --reason "reason". '
                             f'To defer: agent-orch gate hold {row["id"]} --reason "reason".')

    def _overrun(self, conn, row, windows, now, front_desk, notices):
        elapsed = now - row["started_at"]
        if elapsed <= row["expect_seconds"] + MARGIN_SECONDS:
            return
        window = _window_hit(windows, now, now + 1e-6)
        if window:
            self._notice(conn, row, "overrun", front_desk, notices,
                         f'has run {elapsed:.0f}s (expected {row["expect_seconds"]}s) '
                         f'in quiet window {window["id"]} ({window["daily"]} UTC). '
                         f'To stop it: agent-orch gate cancel {row["id"]} --reason "reason".')

    def _grant(self, conn, row, now, sample):
        ident = "hold-" + uuid.uuid4().hex
        end = _stamp(now + row["max_seconds"] + RELEASE_SECONDS)
        conn.execute("""
            INSERT INTO holds (id, resource, owner_stream, reason, acquired_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (ident, row["resource"], row["owner_stream"], f"Gate {row['id']} for {row['spec']}", _stamp(now), end))
        conn.execute("""
            UPDATE gate_requests SET state='running', hold_id=?, started_at=?, load_sample=? WHERE id=?
        """, (ident, now, json.dumps(sample), row["id"]))
        return {"state": "granted", "id": row["id"], "hold_id": ident, "expires_at": end, "position": None}

    def _settle(self, conn, resource, processes, observation, now, resumed, windows, front_desk, notices):
        """End every row whose launcher or peer execution is gone; bind live peer runs."""
        for pending in self._line(conn, resource):
            cause = self._disposition(conn, pending, processes, now, resumed)
            cause = cause or self._peer_disposition(pending, observation, now)
            if cause:
                self._end(conn, pending, now, cause)
            elif pending["state"] == "running":
                self._bind(conn, pending, observation, now)
                self._overrun(conn, pending, windows, now, front_desk, notices)

    def _poll(self, conn, row, processes, sample, observation, now, front_desk, notices):
        ident, resource = row["id"], row["resource"]
        resumed = self._resumed(conn, resource, now)
        conn.execute("""
            INSERT INTO gate_poll_clock (resource, last_poll, resumed_at) VALUES (?, ?, ?)
            ON CONFLICT (resource) DO UPDATE SET last_poll=excluded.last_poll, resumed_at=excluded.resumed_at
        """, (resource, now, resumed))
        conn.execute("UPDATE gate_requests SET last_poll=? WHERE id=?", (now, ident))
        windows = self._windows(conn, resource)
        if processes is not None:
            self._settle(conn, resource, processes, observation, now, resumed, windows, front_desk, notices)

        row = self._row(conn, ident)
        waiting = [pending for pending in self._line(conn, resource) if pending["state"] == "waiting"]
        position = _position(waiting, ident)
        if row["state"] in {"ended", "abandoned"}:
            return self._terminal(row)
        if row["cancel_reason"]:
            return {"state": "cancelled", "id": ident, "cause": "cancelled", "position": position}
        reply = {"state": "waiting", "id": ident, "position": position}
        if processes is None:
            return {**reply, "reason": "process_snapshot_unavailable"}
        if row["state"] == "running":
            hold = self._hold(conn, row["hold_id"], resource)
            return {"state": "granted", "id": ident, "hold_id": row["hold_id"],
                    "expires_at": hold["expires_at"], "position": None}
        if _held(row, now):
            return {**reply, "reason": "held"}
        first = next((other for other in waiting if not _held(other, now) and not _silent(other, now, resumed)), None)
        if first is None or first["id"] != ident:
            return reply
        if self._live_hold(conn, resource, now):
            return {**reply, "reason": "runner_busy"}
        failures = self._checks(row, processes, windows, sample, now, observation)
        self._record_checks(conn, row, failures, now, front_desk, notices)
        if failures:
            check, facts = next(iter(failures.items()))
            return {**reply, "reason": check, "facts": facts}
        return self._grant(conn, row, now, observation.view if resource != self.resource else sample)

    def _status(self, conn, resource, processes, sample, observation, now):
        resumed = self._resumed(conn, resource, now)
        windows = self._windows(conn, resource)
        live = self._live_hold(conn, resource, now)
        lease = None
        queue = []
        settled = []
        first_pending = True
        for row in self._line(conn, resource):
            view = _request_view(row, now, resumed)
            cause = self._disposition(conn, row, processes, now, resumed) if processes is not None else None
            cause = cause or self._peer_disposition(row, observation, now)
            if cause:
                settled.append({**view, "end_cause": cause})
                if live is not None and live["id"] == row["hold_id"]:
                    live = None
            elif row["state"] == "running":
                hold = self._hold(conn, row["hold_id"], resource)
                lease = {**view, "expires_at": hold["expires_at"] if hold else None}
            else:
                queue.append({**view, "position": len(queue) + 1})
        for item in queue:
            if item["held"] or item["silent"] or not first_pending:
                continue
            first_pending = False
            if processes is None:
                item["reason"] = "process_snapshot_unavailable"
            elif live:
                item["reason"] = "runner_busy"
            else:
                row = self._row(conn, item["id"])
                failures = self._checks(row, processes, windows, sample, now, observation)
                if failures:
                    item["reason"], item["facts"] = next(iter(failures.items()))
        reply = {"resource": resource, "lease": lease, "hold": dict(live) if live else None,
                 "queue": queue, "quiet_windows": windows, "host_load": sample,
                 "would_end": settled, "snapshot_available": processes is not None}
        if resource != self.resource:
            reply["host_load"] = (observation.view if observation.ok
                                  else {"host": self._host_of(resource), **observation.unavailable()})
            reply["lock"] = observation.lock
            reply["pending_cleanup"] = [row["id"] for row in conn.execute("""
                SELECT id FROM gate_requests WHERE resource=? AND (json_extract(peer_cleanup, '$.state')='pending'
                    OR peer_duplicates LIKE '%"state": "pending"%') ORDER BY ended_at
            """, (resource,))]
        return reply

    def _control(self, conn, resource, action, args, now):
        if action == "quiet_add":
            daily = _text(args, "daily")
            match = _CLOCK_RANGE.fullmatch(daily)
            if not match:
                raise ValueError("gate_quiet_invalid")
            h1, m1, h2, m2 = map(int, match.groups())
            start, end = h1 * 60 + m1, h2 * 60 + m2
            if start == end:
                raise ValueError("gate_quiet_invalid")
            owner = generation = None
            if "owner" in args:
                from store_routing import _assistant_actor_conn

                # Owner release is honored only on this daemon host's runner.
                if resource != self.resource:
                    raise ValueError("gate_quiet_owner_peer")

                owner = _text(args, "owner", limit=200)
                host, _, name = owner.partition(":")
                active = conn.execute(
                    "SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?", (host, name),
                ).fetchone()
                try:
                    generation = active["generation"] if active else None
                    _assistant_actor_conn(conn, owner, generation)
                except ValueError as exc:
                    raise ValueError("gate_quiet_owner_invalid") from exc
            ident = "quiet-" + uuid.uuid4().hex
            conn.execute("INSERT INTO gate_quiet_windows VALUES (?, ?, ?, ?, ?, ?)",
                         (ident, resource, daily, start, end, _text(args, "reason")))
            if owner is not None:
                conn.execute("INSERT INTO gate_quiet_claim_owners VALUES (?, ?, ?)", (ident, owner, generation))
            return {"id": ident, "daily": daily, **({"owner_stream": owner} if owner else {})}
        ident = _text(args, "id", limit=128)

        row = self._row(conn, ident)
        if row is None:
            raise ValueError("gate_request_unknown")
        if action == "cancel" and row["state"] == "running":
            conn.execute("UPDATE gate_requests SET cancel_reason=coalesce(cancel_reason, ?) WHERE id=?",
                         (_text(args, "reason"), ident))
            return {"id": ident, "state": "cancelling"}
        if row["state"] != "waiting":
            raise ValueError("gate_request_not_waiting")
        if action == "cancel":
            conn.execute("UPDATE gate_requests SET cancel_reason=? WHERE id=?", (_text(args, "reason"), ident))
            self._end(conn, row, now, "cancelled")
        elif action == "move":
            self._move(conn, row, args)
        elif action == "hold":
            until = _instant(args["until"]) if "until" in args else None
            if until is not None and until <= now:
                raise ValueError("gate_time_invalid")
            conn.execute("UPDATE gate_requests SET held_reason=?, held_until=?, failures='{}' WHERE id=?",
                         (_text(args, "reason"), until, ident))
        elif action == "resume":
            conn.execute("UPDATE gate_requests SET held_reason=NULL, held_until=NULL WHERE id=?", (ident,))
        elif action == "approve":
            check = args.get("check")
            if check not in CHECKS:
                raise ValueError("gate_check_unknown")
            approvals = json.loads(row["approvals"])
            approvals[check] = _text(args, "reason")
            conn.execute("UPDATE gate_requests SET approvals=? WHERE id=?", (json.dumps(approvals), ident))
        return {"id": ident, "state": "cancelled" if action == "cancel" else "waiting"}

    def _quiet_remove(self, conn, args, actor, generation, privileged):
        ident = _text(args, "id", limit=128)
        query = "DELETE FROM gate_quiet_windows WHERE id=?"
        params = (ident,)
        if not privileged:
            # An owner releases only its own claim on this daemon host's runner.
            query += """ AND resource=? AND EXISTS (SELECT 1 FROM gate_quiet_claim_owners
                          WHERE id=gate_quiet_windows.id AND owner_stream=? AND owner_generation=?)"""
            params += (self.resource, actor, generation)
        if not conn.execute(query, params).rowcount:
            raise ValueError("gate_quiet_unknown" if privileged else "gate_unauthorized")
        conn.execute("DELETE FROM gate_quiet_claim_owners WHERE id=?", (ident,))
        return {"id": ident, "removed": True}

    def _move(self, conn, row, args):
        first = args.get("first") is True
        before = args.get("before")
        if first == bool(before) or before == row["id"]:
            raise ValueError("gate_arguments_invalid: specify first or before")
        pending = [item["id"] for item in self._line(conn, row["resource"])
                   if item["state"] == "waiting" and item["id"] != row["id"]]
        if not first and before not in pending:
            raise ValueError("gate_request_not_waiting")
        pending.insert(0 if first else pending.index(before), row["id"])
        conn.executemany("UPDATE gate_requests SET position=? WHERE id=?", enumerate(pending, 1))

    # -- peer supervision -------------------------------------------------

    def _schedule_cleanup(self, host):
        task = self._cleanup_tasks.get(host)
        if task is not None and not task.done():
            self._cleanup_again.add(host)
            return
        self._cleanup_tasks[host] = asyncio.create_task(self._cleanup(host), name=f"gate-peer-cleanup:{host}")

    async def drain(self):
        """Wait for scheduled peer cleanup (tests and shutdown)."""
        while tasks := [task for task in self._cleanup_tasks.values() if not task.done()]:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _cleanup(self, host):
        while True:
            self._cleanup_again.discard(host)
            try:
                await self._cleanup_once(host)
            except Exception:  # noqa: BLE001 - a failed cleanup stays pending for the next trigger
                log.exception("gate peer cleanup failed host=%s", host)
            if host not in self._cleanup_again:
                return

    async def _cleanup_once(self, host):
        resource = f"gate-runner:{host}"
        rows = await self.store.read_feature(lambda conn: conn.execute("""
            SELECT * FROM gate_requests WHERE resource=? AND (json_extract(peer_cleanup, '$.state')='pending'
                OR peer_duplicates LIKE '%"state": "pending"%') ORDER BY ended_at
        """, (resource,)).fetchall())
        if not rows:
            return
        observation = await self._observe(host)
        for row in rows:
            hold = row["hold_id"]
            ending = row["state"] != "running"
            duplicates = json.loads(row["peer_duplicates"] or "[]")
            pending = [item for item in duplicates if item["state"] == "pending"]
            if not observation.ok:
                await self._record_cleanup(row["id"], ending, {"state": "pending", "reason": observation.reason},
                                           duplicates)
                continue
            if ending:
                # Signal only what this observation shows alive. The bound run and known duplicates keep
                # their recorded identity, so a reused pid reads back as a mismatch and is never signalled.
                observed = {process["pid"] for process in observation.processes}
                bound = json.loads(row["peer_process"] or "null")
                targets = {}
                for item in ([bound] if bound else []) + pending:
                    if item["pid"] in observed:
                        targets.setdefault(item["pid"], _target(item))
                for process in observation.processes:
                    if _carries(process, hold):
                        targets.setdefault(process["pid"], _target(process))
                # One signal per process group, through its leader when the leader is a target.
                groups = {}
                for target in sorted(targets.values(), key=lambda item: item["pid"]):
                    if target["pgid"] not in groups or target["pid"] == target["pgid"]:
                        groups[target["pgid"]] = target
                chosen = sorted(groups.values(), key=lambda item: item["pid"])
                owned_lock = observation.lock["owner"] == hold
            else:
                # A duplicate in the bound run's own group is part of that run: never signal it.
                bound = json.loads(row["peer_process"] or "null") or {}
                for item in pending:
                    if item["pgid"] == bound.get("pgid"):
                        item["state"] = "shares_bound_group"
                chosen = [_target(item) for item in pending if item["state"] == "pending"]
                owned_lock = False
            if not chosen and not owned_lock:
                outcome = {"state": "not_running", "results": {}, "lock": "absent"}
            else:
                try:
                    reply = await self.peers.cleanup(host, hold, chosen, release_lock=ending)
                    results = reply["results"]
                    states = set(results.values())
                    remaining = reply.get("remaining") or []
                    state = ("pending" if remaining
                             else "identity_mismatch" if "identity_mismatch" in states
                             else "done" if "killed" in states or reply.get("lock") == "removed" else "not_running")
                    outcome = {"state": state, "results": results, "lock": reply.get("lock")}
                    if remaining:
                        # A carrier outlived the signal or appeared after the observation:
                        # the lock stays and the next pass observes again.
                        outcome.update(reason="carrier_remaining", remaining=remaining)
                except Exception as exc:  # noqa: BLE001 - recorded and retried
                    outcome = {"state": "pending", "reason": f"route_{type(exc).__name__}"}
            if outcome["state"] != "pending":
                for item in duplicates:
                    if item["state"] == "pending":
                        item["state"] = outcome["results"].get(str(item["pid"]), "gone")
            outcome["at"] = _stamp(self.clock())
            await self._record_cleanup(row["id"], ending, outcome, duplicates)

    async def _record_cleanup(self, ident, ending, outcome, duplicates):
        def op(conn):
            if ending:
                conn.execute("UPDATE gate_requests SET peer_cleanup=?, peer_duplicates=? WHERE id=?",
                             (json.dumps(outcome), json.dumps(duplicates) if duplicates else None, ident))
            else:
                conn.execute("UPDATE gate_requests SET peer_duplicates=? WHERE id=?",
                             (json.dumps(duplicates) if duplicates else None, ident))
            conn.commit()
        await self.store.submit(op)

    async def reconcile(self):
        """End and clean peer rows nobody polls: a dead launcher or a restarted daemon."""
        if self.peers is None:
            return
        resources = await self.store.read_feature(lambda conn: [row["resource"] for row in conn.execute("""
            SELECT DISTINCT resource FROM gate_requests WHERE resource!=? AND (state='running'
                OR json_extract(peer_cleanup, '$.state')='pending' OR peer_duplicates LIKE '%"state": "pending"%')
        """, (self.resource,))])
        for resource in resources:
            host = self._host_of(resource)
            observation = await self._observe(host)
            async with self.snapshot_lock:
                try:
                    processes = await asyncio.to_thread(self.snapshot)
                except (OSError, ValueError, subprocess.SubprocessError):
                    log.warning("gate queue process snapshot unavailable", exc_info=True)
                    processes = None

                def op(conn):
                    now = self.clock()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        resumed = self._resumed(conn, resource, now)
                        windows = self._windows(conn, resource)
                        if processes is not None:
                            self._settle(conn, resource, processes, observation, now, resumed, windows, None, [])
                        conn.commit()
                    except BaseException:
                        conn.rollback()
                        raise

                await self.store.submit(op)
            self._schedule_cleanup(host)
        await self.drain()

    async def run_reconciler(self):
        """Daemon task: reconcile at start, then every PEER_RECONCILE_SECONDS."""
        while True:
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the sweep must not stop the daemon
                log.exception("gate peer reconcile failed")
            await asyncio.sleep(PEER_RECONCILE_SECONDS)
