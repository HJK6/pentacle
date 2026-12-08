"""Poll-driven admission for the daemon host's shared gate runner."""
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

_ENVELOPE = {"type", "request_id", "from_stream_id", "stream_token", "_auth_context"}
_FIELDS = {
    "ask": {"spec", "commit", "pid", "process_start", "expect_seconds", "max_seconds"},
    "poll": {"id", "secret"},
    "release": {"id", "secret", "exit_code"},
    "status": set(),
    "move": {"id", "first", "before"},
    "hold": {"id", "reason", "until"},
    "resume": {"id"},
    "approve": {"id", "check", "reason"},
    "cancel": {"id", "reason"},
    "quiet_add": {"daily", "reason"},
    "quiet_remove": {"id"},
}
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
        """CREATE TABLE IF NOT EXISTS gate_poll_clock (
            resource TEXT PRIMARY KEY, last_poll REAL NOT NULL, resumed_at REAL NOT NULL
        )""",
    )
    for statement in statements:
        conn.execute(statement)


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


class GateQueue:
    def __init__(self, store, host, *, host_sample, snapshot=snapshot_processes,
                 clock=time.time, core_count=os.cpu_count):
        self.store = store
        self.host = host
        self.resource = f"gate-runner:{host}"
        self.host_sample = host_sample
        self.snapshot = snapshot
        self.clock = clock
        self.core_count = core_count
        self.started_at = clock()
        # Keep a newly queued launcher out of the gap between another poll's
        # process snapshot and its transaction.
        self.snapshot_lock = asyncio.Lock()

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

        notices = []

        async def execute(processes=None, sample=None):
            def op(conn):
                now = self.clock()
                if action == "status":
                    return self._status(conn, processes, sample, now)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if action in {"poll", "release"}:
                        row = self._authenticate(conn, args)
                        if action == "poll":
                            result = self._poll(conn, row, processes, sample, now, front_desk, notices)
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
                            result = self._ask(conn, args, actor, processes, now)
                        elif privileged:
                            result = self._control(conn, action, args, now)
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
                sample = self.host_sample().get(self.host) if action != "ask" else None
                result = await execute(processes, sample)
        else:
            result = await execute()

        for notice in notices:
            try:
                if outbound is not None:
                    await outbound.enqueue(**notice)
                else:
                    log.warning("outbound queue unavailable for %s", notice["dedupe_key"])
            except Exception:
                log.exception("could not enqueue %s", notice["dedupe_key"])
        return result

    def _row(self, conn, ident):
        return conn.execute("SELECT * FROM gate_requests WHERE resource=? AND id=?",
                            (self.resource, ident)).fetchone()

    def _authenticate(self, conn, args):
        ident, secret = (_text(args, field, limit=128) for field in ("id", "secret"))
        row = self._row(conn, ident)
        if row is None or not secrets.compare_digest(_secret_hash(secret), row["secret_hash"]):
            raise ValueError("gate_request_unauthorized")
        return row

    def _line(self, conn):
        return conn.execute(
            "SELECT * FROM gate_requests WHERE resource=? AND state IN ('running', 'waiting') ORDER BY position",
            (self.resource,),
        ).fetchall()

    def _windows(self, conn):
        return [dict(window) for window in conn.execute(
            "SELECT * FROM gate_quiet_windows WHERE resource=? ORDER BY start_minute, id", (self.resource,),
        )]

    def _hold(self, conn, hold_id):
        return conn.execute("SELECT * FROM holds WHERE id=? AND resource=?", (hold_id, self.resource)).fetchone()

    def _live_hold(self, conn, now):
        rows = conn.execute("SELECT * FROM holds WHERE resource=? AND released_at IS NULL",
                            (self.resource,))
        return next((row for row in rows if _live(row, now)), None)

    def _ask(self, conn, args, actor, processes, now):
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
        for row in self._line(conn):
            if row["launcher_pid"] == pid and row["process_start"] == process.start:
                raise ValueError("gate_launcher_already_queued")
        spec = _text(args, "spec", limit=256)
        commit = _text(args, "commit", limit=128)
        position = conn.execute(
            "SELECT coalesce(max(position), 0) + 1 FROM gate_requests WHERE resource=? AND state='waiting'",
            (self.resource,),
        ).fetchone()[0]
        ident, secret = "gate-" + uuid.uuid4().hex, secrets.token_urlsafe(32)
        conn.execute("""
            INSERT INTO gate_requests (
                id, resource, owner_stream, spec, commit_sha, launcher_pid, process_start, secret_hash,
                expect_seconds, max_seconds, position, asked_at, last_poll
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ident, self.resource, actor, spec, commit, pid, process.start, _secret_hash(secret),
              expect, bound, position, now, now))
        return {"id": ident, "secret": secret, "state": "waiting"}

    def _resumed(self, conn, now):
        row = conn.execute("SELECT last_poll, resumed_at FROM gate_poll_clock WHERE resource=?",
                           (self.resource,)).fetchone()
        if row is None or now - max(self.started_at, row["last_poll"]) > SILENCE_SECONDS:
            return now if row is not None else self.started_at
        return max(self.started_at, row["resumed_at"])

    def _disposition(self, conn, row, processes, now, resumed):
        if not _matches(row, processes):
            return "process_exit" if row["state"] == "running" else "abandoned"
        if row["state"] == "running":
            hold = self._hold(conn, row["hold_id"])
            if not _live(hold, now):
                return (hold["release_cause"] or "expired") if hold is not None else "hold_missing"
            if _silent(row, now, resumed) and not any(
                process.live and _descends(processes, process.pid, row["launcher_pid"])
                for process in processes.values()
            ):
                return "launcher_silent"
        return None

    def _end(self, conn, row, now, cause, *, exit_code=None):
        if row["hold_id"]:
            conn.execute("""
                UPDATE holds SET released_at=?, release_cause=?
                WHERE id=? AND resource=? AND released_at IS NULL
            """, (_stamp(now), cause, row["hold_id"], self.resource))
        state = "abandoned" if cause == "abandoned" else "ended"
        actual = 0 if row["started_at"] is None else max(0, now - row["started_at"])
        conn.execute("""
            UPDATE gate_requests SET state=?, ended_at=?, end_cause=?, actual_seconds=?, exit_code=?, failures='{}'
            WHERE id=?
        """, (state, now, cause, actual, exit_code, row["id"]))

    def _terminal(self, row):
        state = "finished" if row["end_cause"] == "command_exit" else "cancelled"
        return {"id": row["id"], "state": state, "cause": row["end_cause"], "position": None}

    def _release(self, conn, row, args, now):
        code = args.get("exit_code")
        if type(code) is not int or not 0 <= code <= 255:
            raise ValueError("gate_arguments_invalid: exit_code")
        if row["state"] == "running":
            hold = self._hold(conn, row["hold_id"])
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

    def _checks(self, row, processes, windows, sample, now):
        approvals = json.loads(row["approvals"])
        failures = {}
        if "runner_process" not in approvals:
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
        if "host_load" not in approvals:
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
        recipient = front_desk(conn)
        if not recipient:
            return
        key = f"gate:{row['id']}:{kind}"
        conn.execute("UPDATE gate_requests SET notices=? WHERE id=?",
                     (json.dumps([*marked, kind]), row["id"]))
        notice_body = (f"Gate {row['id']} from {row['owner_stream']} for {row['spec']} at "
                       f"{row['commit_sha']} {detail}")
        notices.append({"kind": "gate_queue", "dedupe_key": key, "recipient_stream_id": recipient,
                        "body": notice_body, "tell_id": key})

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
        """, (ident, self.resource, row["owner_stream"], f"Gate {row['id']} for {row['spec']}", _stamp(now), end))
        conn.execute("""
            UPDATE gate_requests SET state='running', hold_id=?, started_at=?, load_sample=? WHERE id=?
        """, (ident, now, json.dumps(sample), row["id"]))
        return {"state": "granted", "id": row["id"], "hold_id": ident, "expires_at": end, "position": None}

    def _poll(self, conn, row, processes, sample, now, front_desk, notices):
        ident = row["id"]
        resumed = self._resumed(conn, now)
        conn.execute("""
            INSERT INTO gate_poll_clock (resource, last_poll, resumed_at) VALUES (?, ?, ?)
            ON CONFLICT (resource) DO UPDATE SET last_poll=excluded.last_poll, resumed_at=excluded.resumed_at
        """, (self.resource, now, resumed))
        conn.execute("UPDATE gate_requests SET last_poll=? WHERE id=?", (now, ident))
        windows = self._windows(conn)
        if processes is not None:
            for pending in self._line(conn):
                cause = self._disposition(conn, pending, processes, now, resumed)
                if cause:
                    self._end(conn, pending, now, cause)
                elif pending["state"] == "running":
                    self._overrun(conn, pending, windows, now, front_desk, notices)

        row = self._row(conn, ident)
        waiting = [pending for pending in self._line(conn) if pending["state"] == "waiting"]
        position = _position(waiting, ident)
        if row["state"] in {"ended", "abandoned"}:
            return self._terminal(row)
        if row["cancel_reason"]:
            return {"state": "cancelled", "id": ident, "cause": "cancelled", "position": position}
        reply = {"state": "waiting", "id": ident, "position": position}
        if processes is None:
            return {**reply, "reason": "process_snapshot_unavailable"}
        if row["state"] == "running":
            hold = self._hold(conn, row["hold_id"])
            return {"state": "granted", "id": ident, "hold_id": row["hold_id"],
                    "expires_at": hold["expires_at"], "position": None}
        if _held(row, now):
            return {**reply, "reason": "held"}
        first = next((other for other in waiting if not _held(other, now) and not _silent(other, now, resumed)), None)
        if first is None or first["id"] != ident:
            return reply
        if self._live_hold(conn, now):
            return {**reply, "reason": "runner_busy"}
        failures = self._checks(row, processes, windows, sample, now)
        self._record_checks(conn, row, failures, now, front_desk, notices)
        if failures:
            check, facts = next(iter(failures.items()))
            return {**reply, "reason": check, "facts": facts}
        return self._grant(conn, row, now, sample)

    def _status(self, conn, processes, sample, now):
        resumed = self._resumed(conn, now)
        windows = self._windows(conn)
        live = self._live_hold(conn, now)
        lease = None
        queue = []
        settled = []
        first_pending = True
        for row in self._line(conn):
            view = _request_view(row, now, resumed)
            cause = self._disposition(conn, row, processes, now, resumed) if processes is not None else None
            if cause:
                settled.append({**view, "end_cause": cause})
                if live is not None and live["id"] == row["hold_id"]:
                    live = None
            elif row["state"] == "running":
                hold = self._hold(conn, row["hold_id"])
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
                failures = self._checks(row, processes, windows, sample, now)
                if failures:
                    item["reason"], item["facts"] = next(iter(failures.items()))
        return {"resource": self.resource, "lease": lease, "hold": dict(live) if live else None,
                "queue": queue, "quiet_windows": windows, "host_load": sample,
                "would_end": settled, "snapshot_available": processes is not None}

    def _control(self, conn, action, args, now):
        if action == "quiet_add":
            daily = _text(args, "daily")
            match = _CLOCK_RANGE.fullmatch(daily)
            if not match:
                raise ValueError("gate_quiet_invalid")
            h1, m1, h2, m2 = map(int, match.groups())
            start, end = h1 * 60 + m1, h2 * 60 + m2
            if start == end:
                raise ValueError("gate_quiet_invalid")
            ident = "quiet-" + uuid.uuid4().hex
            conn.execute("INSERT INTO gate_quiet_windows VALUES (?, ?, ?, ?, ?, ?)",
                         (ident, self.resource, daily, start, end, _text(args, "reason")))
            return {"id": ident, "daily": daily}
        ident = _text(args, "id", limit=128)
        if action == "quiet_remove":
            if not conn.execute("DELETE FROM gate_quiet_windows WHERE resource=? AND id=?",
                                (self.resource, ident)).rowcount:
                raise ValueError("gate_quiet_unknown")
            return {"id": ident, "removed": True}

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

    def _move(self, conn, row, args):
        first = args.get("first") is True
        before = args.get("before")
        if first == bool(before) or before == row["id"]:
            raise ValueError("gate_arguments_invalid: specify first or before")
        pending = [item["id"] for item in self._line(conn)
                   if item["state"] == "waiting" and item["id"] != row["id"]]
        if not first and before not in pending:
            raise ValueError("gate_request_not_waiting")
        pending.insert(0 if first else pending.index(before), row["id"])
        conn.executemany("UPDATE gate_requests SET position=? WHERE id=?", enumerate(pending, 1))
