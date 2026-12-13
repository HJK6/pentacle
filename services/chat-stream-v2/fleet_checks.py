"""Configurable fleet checks driven by the heartbeat's existing 30-second wake.

Each wake does one cheap due-time comparison. A due check reads its source outside the writer, then commits
one short transaction that rechecks mode, owner, source state and identity before it records evidence or
raises a notice. Nothing here calls a model, spawns a seat or changes a lane, item or resolver row.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time as dtime, timedelta
import hashlib
import json
import logging
import sqlite3
import time
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from outbound_notices import build_notice_body
import thread_delivery_resolver as resolver
import thread_tags as tags
from store_routing import _insert_outbound_notice_conn
from store_work_lanes import _session_conn
from store_work_index import _decode_observations, _state_conn, effective_membership_ids_conn
from thread_ledger import _actor_role
from work_attendance import WORKING_STATUSES, attendance_conn, attendance_ids, attendance_rows_conn, item_seat
from work_unattended import _epoch


LOG = logging.getLogger(__name__)
GAP_AGE_S = 600
BACKOFF_BASE_S = 30
BACKOFF_MAX_S = 600
FAULT_AFTER = 3
LIST_LIMIT = 50
GAP_NOTICE, FAULT_NOTICE = tags.CHECK_NOTICE_KINDS
# Daily checks fire at a local wall-clock time, so a daylight-saving change never moves them.
ANCHORS = {"guidance": ("America/Chicago", 8, 55)}
TRANSFER_DONE = ("committed", "complete", "cancelled", "failed", "expired")
ERRORS = (TimeoutError, sqlite3.Error, OSError, ValueError)


def next_due(key, interval_s, after):
    """The next evaluation after `after`; a daily default follows the key's local anchor."""
    anchor = ANCHORS.get(key)
    if anchor is None or interval_s != tags.CHECK_KEYS[key]:
        return after + interval_s
    zone = ZoneInfo(anchor[0])
    day = datetime.fromtimestamp(after, zone).date()
    for offset in range(3):
        local = datetime.combine(day + timedelta(days=offset), dtime(anchor[1], anchor[2]), tzinfo=zone)
        if local.timestamp() > after:
            return local.timestamp()
    return after + interval_s


def _digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _cap(rows):
    return rows[:LIST_LIMIT]


def _live(row):
    return (row.get("status", "open") == "open" and not row.get("presumed_dead_at")
            and row.get("pane_status") != "pane_dead" and row.get("offline_since_ts") is None)


def classify(conn, now, desk, *, only=None):
    """Verdict per open working lane: gap, covered, healthy, excluded, idle or unknown. Reads only."""
    lanes = [dict(row) for row in conn.execute(
        "SELECT lane_id,title,bound_stream_id,bound_generation FROM v2_assistant_composite_lanes "
        "WHERE work_state='active' ORDER BY lane_id")]
    if only is not None:
        lanes = [lane for lane in lanes if lane["lane_id"] in only]
    verdicts = {}
    if not lanes:
        return verdicts
    state = _state_conn(conn)
    membership = effective_membership_ids_conn(conn)["membership"]
    owned = {}
    for lane in lanes:
        for spec in membership.get(lane["lane_id"], ()):
            owned.setdefault(spec, set()).add(lane["lane_id"])
    if only is not None:
        for row in conn.execute("SELECT lane_id FROM v2_assistant_composite_lanes WHERE work_state='active'"):
            for spec in membership.get(row[0], ()):
                owned.setdefault(spec, set()).add(row[0])
    specs = sorted({spec for lane in lanes for spec in membership.get(lane["lane_id"], ())})
    observations = _decode_observations(conn, specs, state) if state["available"] else {}
    attendance = attendance_conn(conn)
    deferred = {spec for spec, until in conn.execute("SELECT spec_id,until_at FROM v2_work_item_deferrals")
                if (_epoch(until) or 0) > now}
    waits, seats = set(), {}
    for row in attendance_rows_conn(conn):
        if not item_seat(row, row["stream_id"], desk):
            continue
        for spec in attendance_ids(row):
            seats.setdefault(spec, []).append(row["stream_id"])
            try:
                card = json.loads(row.get("status_card") or "{}")
            except ValueError:
                card = {}
            eta = _epoch(card.get("eta_at")) if isinstance(card, dict) else None
            if eta is not None and eta > now and _live(row):
                waits.add(spec)
    try:
        moving = {row[0] for row in conn.execute(
            f"""SELECT s.source FROM v2_host_transfer_seats s JOIN v2_host_transfers t USING(command_id)
                WHERE t.state NOT IN ({",".join("?" * len(TRANSFER_DONE))}) AND t.expires_at>?""",
            (*TRANSFER_DONE, now))}
    except sqlite3.OperationalError:
        moving = set()
    for lane in lanes:
        lane_id, bound = lane["lane_id"], lane["bound_stream_id"]
        base = {"title": lane["title"], "bound": [bound, lane["bound_generation"]] if bound else None, "specs": []}
        members = membership.get(lane_id, ())
        if not members:
            verdicts[lane_id] = base | {"verdict": "idle", "reason": "no_items"}
            continue
        if not state["available"]:
            verdicts[lane_id] = base | {"verdict": "unknown", "reason": "index_unavailable"}
            continue
        working, unseen = [], []
        for spec in members:
            member = (observations.get(spec) or {}).get("member") or {}
            if (member.get("observation") or {}).get("quality") != "fresh":
                unseen.append(spec)
            elif member.get("status") in WORKING_STATUSES:
                working.append(spec)
        if not working:
            verdicts[lane_id] = base | ({"verdict": "unknown", "reason": "observation_not_fresh"} if unseen
                                        else {"verdict": "idle", "reason": "no_working_items"})
            continue
        if desk is None:
            verdicts[lane_id] = base | {"verdict": "unknown", "reason": "desk_unknown", "specs": working}
            continue
        _, led = resolver.lane_owner(conn, lane_id, desk)
        if led:
            verdicts[lane_id] = base | {"verdict": "healthy", "reason": "lane_lead", "specs": working}
            continue
        if any(len(owned.get(spec, ())) > 1 for spec in working):
            verdicts[lane_id] = base | {"verdict": "unknown", "reason": "conflicting_ownership", "specs": working}
            continue
        bound_row = _session_conn(conn, bound) if bound else None
        if bound and bound_row is None:
            verdicts[lane_id] = base | {"verdict": "unknown", "reason": "bound_seat_unrecorded", "specs": working}
            continue
        uncovered = [spec for spec in working if not attendance.owners.get(spec)]
        if not uncovered:
            verdicts[lane_id] = base | {"verdict": "covered", "reason": "item_lead", "specs": working}
            continue
        uncertain = [spec for spec in uncovered if attendance.uncertain.get(spec)]
        pending = [spec for spec in uncovered if spec not in uncertain]
        held = [spec for spec in pending if spec in deferred or spec in waits
                or bound in moving or any(stream in moving for stream in seats.get(spec, ()))]
        remaining = [spec for spec in pending if spec not in held]
        if remaining:
            reason = "no_owner" if not bound else "lead_not_eligible"
            verdicts[lane_id] = base | {"verdict": "gap", "reason": reason, "specs": remaining}
        elif uncertain:
            verdicts[lane_id] = base | {"verdict": "unknown", "reason": "seat_liveness_unverified", "specs": uncertain}
        else:
            verdicts[lane_id] = base | {"verdict": "excluded", "reason": "valid_wait_or_handoff", "specs": held}
    return verdicts


def associated_notices(conn, specs):
    """Item-tracking desk notices that already name these items as unattended."""
    found = {}
    for spec in specs:
        row = conn.execute("""SELECT notice_id FROM v2_item_tracking WHERE spec_id=? AND cleared_at IS NULL
                              AND verified=1 AND notice_id IS NOT NULL
                              AND json_extract(causes,'$.unattended') IS NOT NULL""", (spec,)).fetchone()
        if row:
            found[spec] = row[0]
    return found


class FleetHandler:
    """The built-in `fleet` check: working lanes with no eligible routing owner."""

    key = "fleet"

    def collect(self, conn, now, ctx):
        desk = ctx.desk_pair(conn)
        return {"desk": list(desk) if desk else None, "lanes": classify(conn, now, desk)}

    def apply(self, conn, now, mode, collected, ctx):
        lanes = collected["lanes"]
        episodes = self.track(conn, now, lanes)
        due = [(e, ripe) for e in episodes
               if (ripe := [s for s in sorted(e["seen"]) if s not in e["handled"] and now - e["seen"][s] >= GAP_AGE_S])]
        sends, associated, held = [], {}, []
        desk = ctx.desk_pair(conn)
        if due:
            # Dispatch recheck: the lane, its owner and its items as they are now, never as first scanned.
            fresh = classify(conn, now, desk, only={e["lane_id"] for e, _ in due}) if desk else {}
            for episode, ripe in due:
                verdict = fresh.get(episode["lane_id"])
                if not verdict or verdict["verdict"] != "gap":
                    held.append({"lane_id": episode["lane_id"], "reason": (verdict or {}).get("reason", "no_longer_open")
                                 if desk else "desk_unknown"})
                    continue
                still = [spec for spec in ripe if spec in verdict["specs"]]
                known = associated_notices(conn, still)
                if known:
                    associated[episode["lane_id"]] = known
                    if mode == "on":
                        for spec, notice in known.items():
                            episode["handled"][spec] = {"state": "associated", "notice_id": notice}
                        self.save(conn, episode)
                new = [spec for spec in still if spec not in known]
                if new:
                    sends.append((episode, verdict, new))
        notice_id = None
        if sends and mode == "on":
            notice_id = self.notify(conn, desk, sends, ctx)
        counts = {}
        for verdict in lanes.values():
            counts[verdict["verdict"]] = counts.get(verdict["verdict"], 0) + 1
        evidence = {"desk": collected["desk"], "counts": counts,
                    "gaps": _cap([{"lane_id": lane_id, "reason": v["reason"], "specs": v["specs"][:LIST_LIMIT]}
                                  for lane_id, v in sorted(lanes.items()) if v["verdict"] == "gap"]),
                    "unknown": _cap([{"lane_id": lane_id, "reason": v["reason"]}
                                     for lane_id, v in sorted(lanes.items()) if v["verdict"] == "unknown"]),
                    "associated": _cap([{"lane_id": lane_id, "notices": sorted(set(found.values()))}
                                        for lane_id, found in sorted(associated.items())]),
                    "held": _cap(held)}
        evidence["would_send" if mode == "observe" else "sent"] = _cap(
            [{"lane_id": e["lane_id"], "occurrence": e["occurrence"], "specs": specs[:LIST_LIMIT]}
             for e, _, specs in sends])
        if notice_id:
            evidence["notice_id"] = notice_id
        return {"evidence": evidence, "outstanding": self.outstanding(conn)}

    @staticmethod
    def summary(episode):
        states = {entry["state"] for entry in episode["handled"].values()}
        if any(spec not in episode["handled"] for spec in episode["seen"]):
            return "pending"
        return "unconfirmed" if "unconfirmed" in states else "notified" if "notified" in states else "associated"

    def save(self, conn, episode):
        conn.execute("UPDATE v2_fleet_gap SET handled_json=?,state=? WHERE lane_id=? AND occurrence=?",
                     (json.dumps(episode["handled"], sort_keys=True), self.summary(episode),
                      episode["lane_id"], episode["occurrence"]))

    def load(self, conn):
        episodes = []
        for row in conn.execute("SELECT * FROM v2_fleet_gap WHERE closed_at IS NULL ORDER BY lane_id"):
            episode = dict(row)
            episode["seen"] = json.loads(row["spec_seen_json"])
            episode["handled"] = json.loads(row["handled_json"])
            episodes.append(episode)
        return episodes

    def reconcile(self, conn, episode):
        """A notice withdrawn unsent returns its items to pending; a lost receipt stays unconfirmed, never resent."""
        for spec, entry in list(episode["handled"].items()):
            if entry["state"] not in {"notified", "unconfirmed"}:
                continue
            notice = conn.execute("SELECT delivered_at,terminal_at,terminal_reason FROM v2_outbound_notices "
                                  "WHERE notice_id=?", (entry["notice_id"],)).fetchone()
            if notice is None or notice["delivered_at"] or not notice["terminal_at"]:
                continue
            if notice["terminal_reason"] == tags.CHECK_OFF_REASON:
                del episode["handled"][spec]
            else:
                entry["state"] = "unconfirmed"

    def track(self, conn, now, lanes):
        """Open, refresh and close gap episodes from the scanned verdicts. Bookkeeping only; nothing is sent."""
        episodes = {e["lane_id"]: e for e in self.load(conn)}
        for lane_id, episode in episodes.items():
            verdict = lanes.get(lane_id)
            if verdict is not None and verdict["verdict"] == "gap":
                specs = set(verdict["specs"])
                episode["seen"] = {spec: episode["seen"].get(spec, now) for spec in sorted(specs)}
                episode["handled"] = {spec: entry for spec, entry in episode["handled"].items() if spec in specs}
                self.reconcile(conn, episode)
                bound = verdict["bound"] or [None, None]
                conn.execute("""UPDATE v2_fleet_gap SET last_seen_at=?,spec_seen_json=?,bound_stream_id=?,bound_generation=?,
                                reason=? WHERE lane_id=? AND occurrence=?""",
                             (now, json.dumps(episode["seen"], sort_keys=True), bound[0], bound[1], verdict["reason"],
                              lane_id, episode["occurrence"]))
                self.save(conn, episode)
            elif (verdict is not None and verdict["verdict"] == "unknown"
                  and any(spec in episode["handled"] for spec in episode["seen"])):
                continue
            else:
                # Resolved, or unknown before anything was sent: a fresh gap restarts its own ten minutes.
                self.reconcile(conn, episode)
                handled = bool(episode["handled"])
                conn.execute("UPDATE v2_fleet_gap SET closed_at=?,state=? WHERE lane_id=? AND occurrence=?",
                             (now, episode["state"] if handled else
                              "unknown" if verdict is not None and verdict["verdict"] == "unknown" else "resolved",
                              lane_id, episode["occurrence"]))
        for lane_id, verdict in lanes.items():
            if verdict["verdict"] != "gap" or lane_id in episodes:
                continue
            last = conn.execute("SELECT max(occurrence) FROM v2_fleet_gap WHERE lane_id=?", (lane_id,)).fetchone()[0] or 0
            bound = verdict["bound"] or [None, None]
            conn.execute("""INSERT INTO v2_fleet_gap(lane_id,occurrence,first_seen_at,last_seen_at,state,spec_seen_json,
                            handled_json,bound_stream_id,bound_generation,reason) VALUES (?,?,?,?,'pending',?,'{}',?,?,?)""",
                         (lane_id, last + 1, now, now, json.dumps({spec: now for spec in verdict["specs"]}, sort_keys=True),
                          bound[0], bound[1], verdict["reason"]))
        return self.load(conn)

    def notify(self, conn, desk, sends, ctx):
        # The pass is part of the identity: a notice withdrawn unsent is a new action when the check is on again.
        identity = "fleet-gap:" + _digest([ctx.pass_id, sorted(f"{e['lane_id']}:{e['occurrence']}" for e, _, _ in sends)])[:32]
        lines = [f"- {e['lane_id']}" + (f" ({v['title']})" if v.get("title") else "")
                 + f": {', '.join(specs)}; {v['reason'].replace('_', ' ')}" for e, v, specs in sends]
        text = ("Fleet check: working lanes below have had no eligible routing owner for over ten minutes. "
                "Nothing was changed. Decide per lane whether to assign a lead, rebind it or pause it.\n" + "\n".join(lines))
        metadata = {"check": "fleet", "recipient_generation": desk[1],
                    "gaps": [{"lane_id": e["lane_id"], "occurrence": e["occurrence"], "specs": specs}
                             for e, _, specs in sends]}
        _insert_outbound_notice_conn(conn, notice_id=identity, tell_id=identity, kind=GAP_NOTICE, dedupe_key=identity,
                                     recipient_stream_id=desk[0], body=build_notice_body(identity, text), metadata=metadata)
        for episode, _, specs in sends:
            for spec in specs:
                episode["handled"][spec] = {"state": "notified", "notice_id": identity}
            self.save(conn, episode)
        return identity

    def outstanding(self, conn):
        counts = {"pending": 0, "notified": 0, "unconfirmed": 0}
        for episode in self.load(conn):
            for spec in episode["seen"]:
                state = episode["handled"].get(spec, {"state": "pending"})["state"]
                if state in counts:
                    counts[state] += 1
        return ", ".join(f"{n} {name}" for name, n in counts.items() if n) or None


class StubHandler:
    """Placeholder for a key whose reviewed handler has not been registered in this build."""

    def __init__(self, key):
        self.key = key

    def collect(self, conn, now, ctx):
        return {}

    def apply(self, conn, now, mode, collected, ctx):
        return {"evidence": {"handler": "stub"}, "outstanding": None}


# The guidance key stays on its stub. Wiring the real cursor is a separate integration change built against
# its merged API: it needs that module's own config type, no writer transaction around its own, and its git
# reads outside the writer.
HANDLERS = {"fleet": FleetHandler(), "guidance": StubHandler("guidance")}


def register_handler(key, handler):
    """Install the reviewed handler for a built-in key. A new kind still needs a default in thread_tags."""
    if key not in tags.CHECK_KEYS:
        raise ValueError("heartbeat_check_unknown")
    HANDLERS[key] = handler


class FleetChecks:
    def __init__(self, server, *, write, clock=time.time, desk=None):
        """`write` is the heartbeat's own writer caller; checks add none of their own."""
        self.server = server
        self.store = server.store
        self.write = write
        self.clock = clock
        self.handlers = HANDLERS
        self.desk = desk or (lambda conn: None)

    def context(self, pass_id):
        def pair(conn):
            row = self.desk(conn)
            return (row["stream_id"], row["session_generation"]) if row else None
        return SimpleNamespace(server=self.server, desk=self.desk, desk_pair=pair, pass_id=pass_id)

    def authorize(self, conn, auth):
        try:
            role, _, _ = _actor_role(conn, self.server.assistant_composite, self.server, auth)
        except ValueError as exc:
            raise ValueError("heartbeat_unauthorized") from exc
        if role not in {"operator", "desk"}:
            raise ValueError("heartbeat_unauthorized")

    async def read(self, auth):
        now = self.clock()

        def view(conn):
            self.authorize(conn, auth)
            overrides = {row[0] for row in conn.execute("SELECT k FROM kv WHERE k LIKE 'check.%'")}
            rows = []
            for key in tags.CHECK_KEYS:
                state = conn.execute("SELECT * FROM v2_fleet_check_state WHERE key=?", (key,)).fetchone()
                state = dict(state) if state else {}
                config = tags.check_settings(conn, key)
                evidence = conn.execute("SELECT pass_id,at,mode,payload_json FROM v2_fleet_check_evidence "
                                        "WHERE key=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
                try:
                    error = json.loads(state["last_error"]) if state.get("last_error") else None
                except ValueError:
                    error = None
                rows.append({
                    "key": key, **config,
                    "source": "override" if overrides & {f"check.{key}.mode", f"check.{key}.interval_s"} else "default",
                    "last_eval_at": state.get("last_eval_at"),
                    "next_eval_at": (state.get("backoff_until") or state.get("next_due_at"))
                    if config["mode"] != "off" else None,
                    "outstanding_reason": state.get("outstanding_reason"),
                    "failures": state.get("fail_count", 0), "last_error": error, "cursor": state.get("cursor"),
                    "fault_notice_id": state.get("fault_notice_id"),
                    "last_evidence": {"pass_id": evidence[0], "at": evidence[1], "mode": evidence[2],
                                      "payload": json.loads(evidence[3])} if evidence else None,
                })
            return {"checks": rows, "now": now}
        return await self.store.read_feature(view)

    async def remove(self, auth, key):
        def operation(conn):
            self.authorize(conn, auth)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                removed = tags.remove_check(conn, key)
                config = tags.check_settings(conn, key)
            return {"key": key, "removed": removed, **config}
        return await self.write(operation)

    def plan(self, conn, now):
        due, schedule = [], []
        for key in tags.CHECK_KEYS:
            config = tags.check_settings(conn, key)
            if config["mode"] == "off":
                continue
            state = conn.execute("SELECT next_due_at,backoff_until FROM v2_fleet_check_state WHERE key=?", (key,)).fetchone()
            if state and state[1] and now < state[1]:
                continue
            if state and state[0] is not None:
                if now >= state[0]:
                    due.append(key)
            elif key in ANCHORS and config["interval_s"] == tags.CHECK_KEYS[key]:
                schedule.append(key)
            else:
                due.append(key)
        return {"due": due, "schedule": schedule}

    async def tick(self):
        """One cheap comparison; returns the keys that ran."""
        now = self.clock()
        plan = await self.store.read_feature(lambda conn: self.plan(conn, now))
        for key in plan["schedule"]:
            await self.write(lambda conn, key=key: self.set_schedule(conn, key, now))
        return [key for key in plan["due"] if await self.run(key)]

    def set_schedule(self, conn, key, now):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            config = tags.check_settings(conn, key)
            if config["mode"] != "off":
                conn.execute("""INSERT INTO v2_fleet_check_state(key,next_due_at) VALUES (?,?)
                                ON CONFLICT(key) DO UPDATE SET next_due_at=excluded.next_due_at
                                WHERE next_due_at IS NULL""", (key, next_due(key, config["interval_s"], now)))

    async def run(self, key):
        """Evaluate one due check: read outside the writer, then one recheck-and-commit transaction."""
        handler = self.handlers[key]
        pass_id = str(uuid4())
        ctx = self.context(pass_id)
        now = self.clock()
        try:
            collected = await self.store.read_feature(lambda conn: handler.collect(conn, now, ctx), slow=True)
        except ERRORS as exc:
            return await self.write(lambda conn: self.failed(conn, key, self.clock(), exc))
        try:
            return await self.write(lambda conn: self.commit(conn, key, handler, collected, ctx))
        except sqlite3.Error as exc:
            return await self.write(lambda conn: self.failed(conn, key, self.clock(), exc))

    def commit(self, conn, key, handler, collected, ctx):
        now = self.clock()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            config = tags.check_settings(conn, key)
            if config["mode"] == "off":
                return False
            result = handler.apply(conn, now, config["mode"], collected, ctx)
            digest = _digest(result["evidence"])
            state = conn.execute("SELECT last_digest,last_mode FROM v2_fleet_check_state WHERE key=?", (key,)).fetchone()
            if state is None or (state[0], state[1]) != (digest, config["mode"]):
                conn.execute("INSERT INTO v2_fleet_check_evidence(key,pass_id,at,mode,payload_json) VALUES (?,?,?,?,?)",
                             (key, ctx.pass_id, now, config["mode"], json.dumps(result["evidence"], sort_keys=True)))
            conn.execute("""INSERT INTO v2_fleet_check_state(key,cursor,last_eval_at,next_due_at,outstanding_reason,fail_count,
                            backoff_until,last_error,last_digest,last_mode) VALUES (?,?,?,?,?,0,NULL,NULL,?,?)
                            ON CONFLICT(key) DO UPDATE SET cursor=coalesce(excluded.cursor,cursor),last_eval_at=excluded.last_eval_at,
                            next_due_at=excluded.next_due_at,outstanding_reason=excluded.outstanding_reason,fail_count=0,
                            backoff_until=NULL,last_error=NULL,last_digest=excluded.last_digest,last_mode=excluded.last_mode""",
                         (key, result.get("cursor"), now, next_due(key, config["interval_s"], now),
                          result.get("outstanding"), digest, config["mode"]))
        return True

    def failed(self, conn, key, now, exc):
        """Back off a failed read; the third failure in on mode raises one persistent fault."""
        code = getattr(exc, "code", None) or type(exc).__name__
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            config = tags.check_settings(conn, key)
            if config["mode"] == "off":
                return False
            row = conn.execute("SELECT fail_count,last_error,fault_notice_id FROM v2_fleet_check_state WHERE key=?",
                               (key,)).fetchone()
            count = (row[0] if row else 0) + 1
            try:
                first = json.loads(row[1])["first_at"] if row and row[1] else now
            except (ValueError, KeyError, TypeError):
                first = now
            backoff = min(BACKOFF_BASE_S * 2 ** (count - 1), BACKOFF_MAX_S)
            fault = row[2] if row else None
            if count >= FAULT_AFTER and config["mode"] == "on" and not fault:
                desk = self.context("fault").desk_pair(conn)
                if desk:
                    fault = f"fleet-check-fault:{key}:{int(first)}"
                    text = (f"The {key} check could not read its source {count} times in a row ({code}). "
                            "It keeps retrying with backoff and raises this once.")
                    _insert_outbound_notice_conn(
                        conn, notice_id=fault, tell_id=fault, kind=FAULT_NOTICE, dedupe_key=fault,
                        recipient_stream_id=desk[0], body=build_notice_body(fault, text),
                        metadata={"check": key, "recipient_generation": desk[1]})
            conn.execute("""INSERT INTO v2_fleet_check_state(key,fail_count,backoff_until,last_error,outstanding_reason,
                            fault_notice_id) VALUES (?,?,?,?,?,?)
                            ON CONFLICT(key) DO UPDATE SET fail_count=excluded.fail_count,backoff_until=excluded.backoff_until,
                            last_error=excluded.last_error,outstanding_reason=excluded.outstanding_reason,
                            fault_notice_id=excluded.fault_notice_id""",
                         (key, count, now + backoff, json.dumps({"code": code, "first_at": first, "at": now}),
                          f"read_failed:{code}", fault))
        return False
