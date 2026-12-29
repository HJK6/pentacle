"""Daemon receipt and missing-timer notice for the external heartbeat."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import re
import sqlite3
import time

from commit_wake import CommitWake
from fleet_checks import FleetChecks
from outbound_notices import HEARTBEAT_SILENCE, build_notice_body
from sessions import VerbError
from store_assistant_binding import _seat_conn
from store_routing import _insert_outbound_notice_conn
from thread_ledger import _actor_role
import thread_tags as tags


LOG = logging.getLogger(__name__)
SILENCE_S = 900
RUN_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
STREAM = re.compile(r"[A-Za-z0-9_.-]{1,80}:[A-Za-z0-9_.-]{1,100}")
OUTCOMES = {
    "not_due": {"off", "cooldown", "busy", "active_or_unknown", "previous_input_unknown",
                "healthy", "coverage_unknown", "mode_unconfirmed", "incident"},
    "refused": {"target_invalid", "binding_expired", "dependency_changed"},
    "confirmed": {"landed"},
    "uncertain": {"readback_unknown"},
}
# Outside incidents a timer can report; the outage and dispatch ones come only from passive-capable timers.
INCIDENTS = OUTCOMES["refused"] | {"daemon_unreachable", "dispatch_unanswered", "choice_wait"}
MAIL_STATES = {"intent", "sent", "failed", "unknown", "mail_unavailable"}
TIMER_MODES = {"on", "off", "passive"}
GENUINE_ACTIVITY = ("ASSIST_TEXT", "TOOL_USE", "TOOL_RESULT")


def valid_timestamp(value):
    return type(value) in (int, float) and 0 <= value <= 32_503_680_000


def valid_id(value):
    return isinstance(value, str) and RUN_ID.fullmatch(value)


def valid_stream(value):
    return value is None or isinstance(value, str) and STREAM.fullmatch(value)


def validate_run(run):
    if not isinstance(run, dict) or set(run) - {"id", "at", "outcome", "reason", "stream", "failure"}:
        raise ValueError("heartbeat_run_invalid")
    id_, stamp, outcome, reason = (run.get(key) for key in ("id", "at", "outcome", "reason"))
    if (not valid_id(id_) or not valid_timestamp(stamp) or not valid_stream(run.get("stream"))
            or not isinstance(outcome, str) or not isinstance(reason, str)
            or reason not in OUTCOMES.get(outcome, ())):
        raise ValueError("heartbeat_run_invalid")
    if (failure := run.get("failure")) is not None:
        if (not isinstance(failure, dict)
                or set(failure) != {"id", "first_at", "reason", "version", "mail", "stream"}
                or not valid_id(failure["id"]) or not valid_timestamp(failure["first_at"])
                or failure["first_at"] > stamp
                or not valid_stream(failure["stream"])
                or not isinstance(failure["reason"], str) or failure["reason"] not in INCIDENTS
                or type(failure["version"]) is not int or not 0 < failure["version"] < 2**31
                or not isinstance(failure["mail"], str) or failure["mail"] not in MAIL_STATES):
            raise ValueError("heartbeat_failure_invalid")
    return run


def validate_outage(outage):
    if outage is not None and (
        not isinstance(outage, dict) or set(outage) != {"count", "since"}
        or type(outage["count"]) is not int or not 0 < outage["count"] < 2**31
        or not valid_timestamp(outage["since"])
    ):
        raise ValueError("heartbeat_outage_invalid")
    return outage


def validate_timer(timer):
    if timer is not None and (
        not isinstance(timer, dict) or set(timer) != {"version", "modes"}
        or type(timer["version"]) is not int or not 0 < timer["version"] < 1000
        or not isinstance(timer["modes"], list) or not timer["modes"]
        or not all(isinstance(mode, str) and mode in TIMER_MODES for mode in timer["modes"])
    ):
        raise ValueError("heartbeat_timer_invalid")
    return timer


def epoch(stamp):
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


class DeskHeartbeat:
    def __init__(self, server, *, clock=time.time):
        self.server = server
        self.store = server.store
        self.clock = clock
        self.boot_at = clock()
        self.wake = CommitWake()
        self.fleet = FleetChecks(server, write=self.write, clock=lambda: self.clock(), desk=self.desk)

    async def initialize(self):
        return await self.server.thread_ledger.wait_ready()

    async def write(self, fn):
        return await self.store.submit(fn)

    def wire_handlers(self):
        return {"heartbeat.ping": self.handle, "heartbeat.status": self.handle,
                "heartbeat.checks": self.handle, "heartbeat.check.remove": self.handle}

    async def handle(self, msg):
        auth = msg.get("_auth_context") or {}
        try:
            if not await self.server.thread_ledger.wait_ready():
                raise ValueError("heartbeat_unavailable")
            if msg["type"] == "heartbeat.status":
                result = await self.status(auth)
            elif msg["type"] == "heartbeat.checks":
                result = await self.fleet.read(auth)
            elif msg["type"] == "heartbeat.check.remove":
                result = await self.fleet.remove(auth, msg.get("key"))
            else:
                if auth.get("peer_loopback") is not True or any(auth.get(key) for key in (
                    "scoped_principal", "dot_principal", "service_authenticated",
                )):
                    raise ValueError("heartbeat_native_loopback_required")
                result = await self.ping(msg.get("current"), msg.get("pending"), msg.get("outage"),
                                         msg.get("timer"))
        except ValueError as exc:
            code = str(exc)
            if not code.startswith("heartbeat_"):
                code = "heartbeat_unavailable"
            raise VerbError(code, code) from exc
        return {"type": msg["type"] + ".ok", **result}

    def desk(self, conn):
        composite = self.server.assistant_composite
        if composite is None:
            return None
        binding = composite.owed.binding(conn)
        stream, generation = binding.get("stream_id"), binding.get("generation")
        row = _seat_conn(conn, stream) if stream and generation else None
        if not row or row["status"] != "open" or row["session_generation"] != generation:
            return None
        return row | {"stream_id": stream}

    def settings(self, conn, desk):
        return tags.heartbeat_settings(conn, local_desk=desk is not None and desk["host"] == self.server.local_host)

    def timer_desk(self, row):
        if row is None or row["host"] != self.server.local_host:
            return None
        raw = row.get("observer_binding")
        try:
            observer = json.loads(raw) if isinstance(raw, str) and raw else raw
        except ValueError:
            return None
        if not isinstance(observer, dict):
            return None
        transcript = observer.get("transcript")
        if (observer.get("generation") != row["session_generation"] or not isinstance(transcript, dict)
                or not row.get("jsonl_path") or transcript.get("path") != row["jsonl_path"]
                or not observer.get("pane_pid") or not observer.get("pane_started_at")):
            return None
        result = {key: row[key] for key in
                  ("status", "stream_id", "host", "session_name", "session_generation", "jsonl_path")}
        result["observer_binding"] = {key: observer[key] for key in ("generation", "pane_pid", "pane_started_at")}
        return result

    def coverage(self, row):
        """Say what the local timer can supervise; it never judges a remote desk."""
        if row is None:
            return "none"
        if row["host"] != self.server.local_host:
            return "remote"
        return "local" if self.timer_desk(row) else "unverified"

    def pending_choice(self, conn, desk):
        wait = getattr(self.server.assistant_composite, "choice_wait", None)
        if not desk or not wait:
            return None
        route, created, target, generation = wait
        if (target, generation) != (desk["stream_id"], desk["session_generation"]):
            return None
        since = epoch(created)
        if since is not None and conn.execute("""SELECT 1 FROM v2_assistant_composite_routes
                WHERE route_id=? AND routing_state='queued' AND dispatch_id IS NULL""", (route,)).fetchone():
            return {"id": route, "since": since}

    def pending_dispatch(self, conn, row):
        """Oldest landed operator dispatch to this desk generation with no publication and no desk work since."""
        if row is None:
            return None
        composite = self.server.assistant_composite
        import thread_reply_duty
        candidates = []
        for route in conn.execute(
            f"""SELECT dispatch_id,route_json FROM v2_assistant_composite_routes r
               WHERE stream_id=? AND routing_state='resolved' AND delivery_state='landed'
                 AND dispatch_id IS NOT NULL AND actor_stream_id LIKE 'operator:%'
                 AND route_target=? AND route_target_generation=? {thread_reply_duty.exclude_held(conn)}
                 AND NOT EXISTS (SELECT 1 FROM v2_assistant_composite_publications p
                                 WHERE p.stream_id=r.stream_id AND p.dispatch_id=r.dispatch_id)
               ORDER BY created_at,route_id""",
            (composite.config.stream_id, row["stream_id"], row["session_generation"])):
            try:
                meta = json.loads(route["route_json"] or "{}")
            except ValueError:
                continue
            landed = epoch((meta.get("timings") or {}).get("landed_at"))
            if not meta.get("desk_dispatch") and landed is not None:
                candidates.append((route["dispatch_id"], landed))
        if not candidates:
            return None
        # Walk back only to the latest desk work, or to the oldest candidate if there is none since.
        oldest, latest = min(landed for _, landed in candidates), None
        for event in conn.execute(
            """SELECT recorded_at,json_extract(event_json,'$.kind') AS kind FROM session_event_tail
               WHERE stream_id=? AND session_created_at=? ORDER BY event_id DESC""",
            (row["stream_id"], row["created_at"])):
            if event["recorded_at"] <= oldest:
                break
            if event["kind"] in GENUINE_ACTIVITY:
                latest = event["recorded_at"]
                break
        for dispatch_id, landed in candidates:
            if latest is None or landed >= latest:
                return {"id": dispatch_id, "delivered_at": landed}
        return None

    async def status(self, auth):
        def read(conn):
            role, _, _ = _actor_role(conn, self.server.assistant_composite, self.server, auth)
            if role not in {"operator", "desk"}:
                raise ValueError("heartbeat_unauthorized")
            desk = self.desk(conn)
            last = tags.heartbeat_last_ping(conn)
            recent = conn.execute("""SELECT payload_json,received_at,live_at FROM v2_heartbeat_runs
                                      ORDER BY received_at DESC,rowid DESC LIMIT 20""").fetchall()
            return self.settings(conn, desk) | {
                "desk": {key: desk[key] for key in ("stream_id", "session_generation")} if desk else None,
                "coverage": self.coverage(desk),
                "timer": tags.heartbeat_timer(conn),
                "last_ping": {"id": last["id"], "received_at": last["live_at"],
                              "outage": json.loads(last["outage_json"])} if last else None,
                "recent": [json.loads(row["payload_json"]) | {"received_at": row["received_at"],
                            "live": row["live_at"] is not None} for row in recent],
                "unknown_placement": conn.execute(
                    "SELECT count(*) FROM v2_thread_entries WHERE subject_kind IN ('heartbeat_run','heartbeat_failure')"
                ).fetchone()[0],
            }
        return await self.store.read_feature(read)

    async def ping(self, current, pending, outage, timer=None):
        current = validate_run(current)
        if not isinstance(pending, list) or len(pending) > 24:
            raise ValueError("heartbeat_pending_invalid")
        pending = [validate_run(row) for row in pending]
        ids = {row["id"] for row in pending}
        if current["id"] in ids or len(ids) != len(pending):
            raise ValueError("heartbeat_pending_invalid")
        outage = validate_outage(outage)
        timer = validate_timer(timer)

        def accept(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                now = self.clock()
                for row in pending:
                    tags.record_heartbeat_run(conn, row, now, live=False)
                tags.record_heartbeat_run(conn, current, now, live=True, outage=outage)
                tags.record_heartbeat_timer(conn, timer, now)
                desk = self.desk(conn)
                return self.settings(conn, desk) | {
                    "accepted": [*(row["id"] for row in pending), current["id"]],
                    "desk": self.timer_desk(desk),
                    "coverage": self.coverage(desk),
                    "dispatch": self.pending_dispatch(conn, desk),
                    "choice_wait": self.pending_choice(conn, desk),
                }
        reply = await self.write(accept)
        self.wake.wake()
        return reply

    def silence_notice(self, conn):
        if tags.setting(conn, tags.HEARTBEAT_MODE) not in {"on", "passive"}:
            return None
        last = tags.heartbeat_last_ping(conn)
        base = max(self.boot_at, last["live_at"]) if last else self.boot_at
        if self.clock() - base < SILENCE_S:
            return None
        identity = HEARTBEAT_SILENCE + ":" + (last["id"] if last else "initial")
        if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (identity,)).fetchone():
            return None
        desk = self.desk(conn)
        if desk is None:
            return None
        body = build_notice_body(identity, "The outside heartbeat timer has not pinged for 15 minutes. Check the timer.")
        return {"notice_id": identity, "tell_id": identity, "dedupe_key": identity,
                "kind": HEARTBEAT_SILENCE, "recipient_stream_id": desk["stream_id"], "body": body,
                "metadata": {"recipient_generation": desk["session_generation"]}}

    async def tick(self):
        try:
            if not await self.store.read_feature(self.silence_notice):
                return False
        except (TimeoutError, sqlite3.Error):
            pass

        def enqueue(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if notice := self.silence_notice(conn):
                    _insert_outbound_notice_conn(conn, **notice)
                    return True
                return False
        return await self.write(enqueue)

    async def run_forever(self):
        while True:
            try:
                ready = await self.initialize()
                break
            except ValueError:
                # A slow ledger start is transient; keep waiting rather than end the loop.
                LOG.exception("heartbeat readiness wait failed")
                await self.wake.wait(30)
        if not ready:
            return
        while True:
            await self.wake.wait(30)
            try:
                await self.tick()
            except (TimeoutError, sqlite3.Error, ValueError):
                LOG.exception("heartbeat silence pass failed")
            try:
                await self.fleet.tick()
            except Exception:
                # A check fault never stops the ping and silence loop.
                LOG.exception("fleet check pass failed")
