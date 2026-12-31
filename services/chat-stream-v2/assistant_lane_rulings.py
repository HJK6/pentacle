"""Durable, request-scoped final rulings for assistant-owned lanes.

The host admission freeze is deliberately independent of this state machine.
An approved intent still passes through the ordinary spawn/close path.
"""

from __future__ import annotations

from store_host_transfer import effective_ruling, successor
import asyncio
from datetime import datetime, timezone
from contextlib import nullcontext
from contextvars import Context
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid

from thread_reply_duty import UNANSWERED_AFTER_SECONDS, landed_at, return_due
IDLE_CHECK_SECONDS = 15.0
from pathlib import Path
from typing import Any

from store_assistant_binding import _binding_conn, _seat_conn
from store_lifecycle_authority import MAX_REASON, scrub
from store_routing import outbound_notice_unchanged_conn
from store_watch_wake import coalesce_notice_conn
from _shared.spawn_objective import resolve_objective


RULING_REQUESTS_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_lane_rulings (
    ruling_request_id TEXT PRIMARY KEY,
    request_key TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,
    intent_digest TEXT NOT NULL,
    intent_json TEXT NOT NULL,
    requester_stream_id TEXT NOT NULL,
    requester_generation TEXT NOT NULL,
    authority_stream_id TEXT NOT NULL,
    authority_generation TEXT NOT NULL,
    target_stream_id TEXT,
    target_generation TEXT,
    linked_from TEXT,
    created_at REAL NOT NULL,
    deadline REAL NOT NULL,
    state TEXT NOT NULL,
    ruling TEXT,
    reason TEXT,
    conditions TEXT,
    ruling_key TEXT,
    ruling_digest TEXT,
    outcome_json TEXT,
    mirror_sent INTEGER NOT NULL DEFAULT 0,
    covered INTEGER NOT NULL DEFAULT 0,
    work_item TEXT NOT NULL DEFAULT '',
    answer TEXT
)
"""
ASSISTANT_LANE_OWNERSHIP_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_bart_lanes (
    target_stream_id TEXT NOT NULL,
    target_generation TEXT NOT NULL,
    admitted_at REAL NOT NULL,
    primary_stream_id TEXT NOT NULL,
    primary_generation TEXT NOT NULL,
    admission_request_id TEXT NOT NULL,
    PRIMARY KEY(target_stream_id,target_generation)
)
"""
RULING_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_lane_ruling_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ruling_request_id TEXT NOT NULL,
    event TEXT NOT NULL,
    actor_stream_id TEXT NOT NULL,
    actor_generation TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at REAL NOT NULL
)
"""

_STREAM_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$")
_ACTION_KINDS = {"spawn", "send", "session_close", "composite_admit", "composite_close", "question", "advice"}
_TERMINAL = {"done", "denied", "revised", "approved_but_not_closed", "release_blocked", "withdrawn", "answered"}
#: Reasons the daemon itself records when a request leaves `pending` without a ruling.
_UNRULED_REASONS = ("deadline", "authority_unavailable", "authority_disabled")
#: kv record of the authority loss already told to the front desk.
_AUTHORITY_LOSS_KEY = "assistant.authority.loss_notice"
log = logging.getLogger("chat_streamd_v2.assistant_lane_rulings")


def _pending_overdue_conn(conn: sqlite3.Connection, rid: str, now: float) -> dict[str, Any] | None:
    return effective_ruling(conn, conn.execute(
        "SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=? "
        "AND state='pending' AND covered=1 AND deadline<=?", (rid, now),
    ).fetchone())


def _overdue_requester_replay_conn(
    conn: sqlite3.Connection, row: dict[str, Any], notice_id: str,
) -> tuple[str, str, str | None] | None:
    current = row["requester_stream_id"], row["requester_generation"]
    original = row["_original_custody"].get("requester")
    if original is None or current == (original["stream_id"], original["generation"]):
        return None
    prior = conn.execute(
        "SELECT recipient_stream_id, source_stream_id, metadata, delivered_at, terminal_at "
        "FROM v2_outbound_notices WHERE notice_id=?", (notice_id,),
    ).fetchone()
    if prior is None or not (generation := json.loads(prior["metadata"]).get("authority_generation")):
        return None
    recorded = prior["recipient_stream_id"], generation
    # Transfer carries pending notices. Completed rows retain their original route.
    effective = successor(conn, *recorded) if prior["delivered_at"] or prior["terminal_at"] else recorded
    if effective == current:
        return prior["recipient_stream_id"], generation, prior["source_stream_id"]
    return None


def _overdue_notice_conn(conn: sqlite3.Connection, rid: str, now: float, role: str) -> dict[str, Any] | None:
    """The overdue reminder the writer would coalesce for one role, or None. Read-only."""
    from advisor_sessions import owns_conn

    row = _pending_overdue_conn(conn, rid, now)
    if row is None:
        return None
    recipient, generation = row[f"{role}_stream_id"], row[f"{role}_generation"]
    if not recipient or not generation or (recipient == row["authority_stream_id"] and owns_conn(conn, row)):
        return None
    source_stream_id = row["requester_stream_id"]
    if role == "authority":
        notice_id = f"assistant-lane-ruling:{rid}:overdue:{generation}"
    else:
        notice_id = f"assistant-lane-ruling-overdue:{rid}"
        if row["action"] == "question":
            notice_id += f":{generation}"
        elif (replay := _overdue_requester_replay_conn(conn, row, notice_id)) is not None:
            recipient, generation, source_stream_id = replay
    body = "ruling overdue, request still pending; nothing was started\n" + json.loads(
        row["intent_json"])["_ruling_packet"]
    return dict(
        notice_id=notice_id, kind="assistant_lane_ruling_result", dedupe_key=notice_id,
        recipient_stream_id=recipient, tell_id=notice_id,
        source_stream_id=source_stream_id, body=body,
        metadata={"authority_generation": generation, "ruling_request_id": rid},
    )


def overdue_recipient_is_current_conn(
    conn: sqlite3.Connection, rid: str, role: str, stream_id: str, generation: str,
) -> bool:
    from advisor_sessions import owns_conn

    row = _pending_overdue_conn(conn, rid, time.time())
    if row is None or role not in {"requester", "authority"}:
        return False
    if (row[f"{role}_stream_id"], row[f"{role}_generation"]) != (stream_id, generation):
        return False
    if role == "authority" and owns_conn(conn, row):
        return False
    seat = _seat_conn(conn, stream_id)
    return bool(seat and seat["status"] == "open" and seat["session_generation"] == generation)


def _compact_outcome(outcome: Any) -> dict[str, Any] | None:
    """Keep release facts in the notice; full detail stays on the ruling row."""
    if not isinstance(outcome, dict):
        return None
    fields = ("type", "ok", "state", "stream_id", "error", "error_code", "reason",
              "already_closed", "admitted_count", "admitted_scope", "admitted_set_authoritative")
    compact = {key: outcome[key] for key in fields if key in outcome}
    if outcome.get("error_code") == "work_last_owner":
        compact.update({key: outcome[key] for key in ("expected_generation", "items", "retry_request_id") if key in outcome})
    if outcome.get("type") == "send.result":
        compact.update({key: outcome[key] for key in ("delivery", "receipt_id", "request_id", "reconcile")
                        if key in outcome})
    if isinstance(outcome.get("admitted_sessions"), list):
        compact["admitted_sessions"] = [
            seat if isinstance(seat, str) else seat["stream_id"]
            for seat in outcome["admitted_sessions"]
            if isinstance(seat, str) or (isinstance(seat, dict) and isinstance(seat.get("stream_id"), str))
        ]
    delivery = outcome.get("initial_prompt_delivery")
    if isinstance(delivery, dict):
        compact["initial_prompt_delivery"] = {
            key: delivery[key] for key in ("state", "delivery_status", "error", "error_code", "reason")
            if key in delivery
        }
    return compact


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _commission_digest(intent: dict[str, Any]) -> str:
    excluded = {"request_id", "idempotency_key", "retry", "timeout", "stream_token",
                "_auth_context", "_ruling_release", "_ruling_packet"}
    return _digest({key: value for key, value in intent.items() if key not in excluded})


def advisor_never_chosen_conn(conn: sqlite3.Connection) -> bool:
    """No stored trace of an advisor, also not of one that was taken back. The first loss notice only says that there is none."""
    return not conn.execute(
        "SELECT EXISTS (SELECT 1 FROM kv WHERE k='assistant.guidelines.advisor' "
        "OR k GLOB 'assistant.authority.*' AND NOT (k=? AND v=?)) "
        "OR EXISTS (SELECT 1 FROM v2_assistant_lane_rulings WHERE authority_stream_id!='')",
        (_AUTHORITY_LOSS_KEY, _canonical({"state": "unconfigured", "epoch": 1, "open": True}))).fetchone()[0]


def _spawn_intent(row, expected=None):
    identity = ("request_key", "intent_digest", "requester_stream_id", "requester_generation", "target_stream_id")
    if not row or row["action"] != "spawn" or not row["covered"] or expected and any(row[k] != expected[k] for k in identity):
        return None
    try:
        intent = json.loads(row["intent_json"])
        key = row["request_key"].removeprefix("spawn:")
        if (isinstance(intent, dict) and _commission_digest(intent) == row["intent_digest"]
                and intent.get("request_id") == key and (intent.get("idempotency_key") or key) == key):
            return intent
    except (TypeError, ValueError):
        return None


def _question_digest(intent: dict[str, Any]) -> str:
    from notify import Notify
    material = Notify._prompt_notice_material(intent["envelope"], intent["actions"])
    return _commission_digest({**material, "severity": intent["severity"]})


def _work_item(spec_id: str) -> tuple[dict[str, Any], str | None]:
    item = {"spec_id": spec_id, "title": "", "status": "", "lane_ids": [], "lane_titles": [], "small": False,
            "agent_authored_goal": "", "origin": None, "origin_missing": True}
    try:
        from _shared.spec_reader import SpecReader
        status, _, _, text = SpecReader(None).read(spec_id)
        from work_item_admission import small_tag
        item["small"] = small_tag(text)
        item["status"] = status
        item["spec_content_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        match = re.search(r"(?m)^title:\s*['\"]?(.+?)['\"]?\s*$", text)
        if match:
            item["title"] = scrub(match.group(1), 600) or ""
        goal = re.search(r"(?ims)^## Goal\s*\n(.*?)(?=^## |\Z)", text)
        if goal:
            item["agent_authored_goal"] = scrub(goal.group(1), 600) or ""
        # Locate the operator request by content in any Tracking section.
        tracking_level = None
        fence = None
        for line in text.splitlines():
            fence_marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if fence_marker:
                marker = fence_marker.group(1)
                if fence is None:
                    fence = marker
                elif marker[0] == fence[0] and len(marker) >= len(fence):
                    fence = None
                continue
            if fence is not None:
                continue
            heading = re.match(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$", line)
            if heading:
                level, title = len(heading.group(1)), heading.group(2)
                if re.match(r"(?i)^tracking\b", title):
                    tracking_level = level
                elif tracking_level is not None and level <= tracking_level:
                    tracking_level = None
                continue
            if tracking_level is not None:
                origin = re.search(r"(?i)\boperator[\s_-]+request\b(.*)", line)
                if origin:
                    value = origin.group(1).strip().lstrip("*_ ")
                    value = re.sub(r"^\([^)]*\)\s*", "", value).lstrip("*_ :—–-\t")
                    value = value.strip().strip('"“”')
                    if value:
                        item.update(origin=scrub(value, 600) or "", origin_missing=False,
                                    origin_line=scrub(line, 600) or "")
                        break
        return item, None
    except Exception as exc:
        return item, "spec_unresolved" if isinstance(exc, ValueError) and str(exc) == "spec_unresolved" else "spec_unavailable"


def _brief_excerpt(text: str, intent: dict[str, Any]) -> tuple[str, str]:
    """Select display data only; a caller's heading never supplies authority."""
    boundary = intent.get("initial_prompt_baseline_end")
    if isinstance(boundary, int) and not isinstance(boundary, bool) and 0 <= boundary <= len(text):
        chosen, rule = text[boundary:], "composer_boundary"
    else:
        headings = list(re.finditer(r"(?m)^# ", text))
        chosen, rule = (text[headings[-1].start():], "last_top_level_heading") if headings else (text, "first_1600")
    return scrub(chosen, 1600) or "", rule


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _acceptance_brief(intent: dict[str, Any]) -> str:
    explicit = str(intent.get("acceptance") or "").strip()
    if explicit:
        return explicit[:2000]
    prompt = str(intent.get("initial_prompt") or "")
    match = re.search(r"(?im)^\s*(?:#{1,4}\s*)?acceptance(?:\s+criteria)?\s*:?\s*(.*)$", prompt)
    if match:
        rest = prompt[match.start(1):]
        return re.split(r"(?m)^\s*#{1,4}\s+", rest, maxsplit=1)[0].strip()[:2000]
    return "not specified in spawn intent"


class AssistantLaneRulings:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.store = server.store
        self._worker: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._release_locks: dict[str, asyncio.Lock] = {}
        self._authority_lock = asyncio.Lock()
        from advisor_sessions import AdvisorSessions
        self.advisor_sessions = AdvisorSessions(self)
        try:
            configured = float(os.environ.get("PENTACLE_RULING_SLA_S", "600"))
        except ValueError:
            configured = 600.0
        self.sla_s = min(3600.0, max(1.0, configured))

    def _composite(self) -> Any:
        return self.server.assistant_composite

    @staticmethod
    def _audit_conn(conn: sqlite3.Connection, request_id: str, event: str,
                    stream_id: str, generation: str, detail: str = "") -> None:
        conn.execute("INSERT INTO v2_assistant_lane_ruling_audit "
                     "(ruling_request_id,event,actor_stream_id,actor_generation,detail,created_at) "
                     "VALUES (?,?,?,?,?,?)",
                     (request_id, event, stream_id, generation, detail[:500], time.time()))

    async def _audit(self, request_id: str, event: str, stream_id: str,
                     generation: str, detail: str = "") -> None:
        def op(conn: sqlite3.Connection) -> None:
            with conn:
                self._audit_conn(conn, request_id, event, stream_id, generation, detail)
        await self.store.submit(op)

    async def binding(self) -> dict[str, Any]:
        return await self.store.submit(self.binding_conn)

    async def request_binding(self, action: str) -> dict[str, Any]:
        from advisor_sessions import KINDS_KEY, json_record
        def read(conn):
            kinds = json_record(conn, KINDS_KEY, [])
            if action in kinds:
                raw = conn.execute("SELECT v FROM kv WHERE k='assistant.authority.stream_id'").fetchone()
                selected = raw[0] if raw else self._composite().env_config.authority_stream_id
                if selected != "disabled":
                    return {"state": "sessions", "stream_id": "", "generation": "", "source": "kv"}
            return self.binding_conn(conn)
        return await self.store.submit(read)

    def binding_conn(self,conn) -> dict[str, Any]:
        """Same existing binding, readable within an account/input transaction."""
        from store_assistant_binding import _seat_conn, front_desk_aliases_conn
        import store_lifecycle_authority as lifecycle_authority
        composite = self._composite()
        if composite is None or not composite.enabled or not composite.config.direct_primary:
            return {"state": "unconfigured", "source": "none", "stream_id": "", "generation": ""}
        raw=conn.execute("SELECT v FROM kv WHERE k='assistant.authority.stream_id'").fetchone()
        value=raw[0] if raw else None
        source = "kv" if value is not None else "env"
        selected = str(value if value is not None else composite.env_config.authority_stream_id).strip()
        if not selected:
            return {"state": "unconfigured", "source": source, "stream_id": "", "generation": ""}
        if selected in {"disabled", "sessions"}:
            return {"state": selected, "source": "kv", "stream_id": "", "generation": ""}
        if not _STREAM_RE.fullmatch(selected):
            raise ValueError("assistant_authority_stream_id_invalid")
        if selected == composite.config.direct_primary_stream_id or (
                self.server.sessions.assistant.front_desk_mode
                and selected in front_desk_aliases_conn(conn,lifecycle_authority.configured(conn))):
            # A selection of a proved FD seat is the logical primary, so it
            # follows the binding; an independent advisor stays independent.
            return {"state": "same_primary", "source": source,
                    "stream_id": composite.config.direct_primary_stream_id,
                    "generation": composite.config.direct_primary_generation}
        host, _, name = selected.partition(":")
        seat = _seat_conn(conn,selected)
        generation = str((seat or {}).get("session_generation") or "")
        available = bool(seat and seat.get("status") == "open"
                         and seat.get("pane_status") == "pane_alive"
                         and seat.get("no_connectors", 0) == 0
                         and generation)
        return {"state": "ready" if available else "unavailable", "source": source,
                "stream_id": selected, "generation": generation}

    async def record_dead_shape(self, stream: str, generation: str, seat: dict, brief_file: str,
                                *, recorded_by: str = '') -> None:
        try:
            digest = hashlib.sha256(Path(brief_file).read_bytes()).hexdigest()
        except OSError as exc:
            raise ValueError('assistant_authority_brief_unreadable') from exc
        def op(conn):
            with conn:
                current = _seat_conn(conn, stream)
                if current is None:
                    raise ValueError('shape_row_unavailable')
                if current.get('no_connectors', 0) != 0:
                    raise ValueError('assistant_authority_target_no_connectors')
                if current.get('session_generation') != generation or self._authority_loss_evidence(current) is None:
                    raise ValueError('shape_generation_conflict')
                account = current.get('account_binding')
                if isinstance(account, str):
                    try:
                        account = json.loads(account)
                    except ValueError:
                        account = None
                shape = {'stream_id': stream, 'generation': generation, 'provider': current.get('provider'),
                    'model': current.get('effective_model') or current.get('requested_model'),
                    'effort': current.get('effective_effort') or current.get('requested_effort'),
                    'role': current.get('role'), 'visibility': current.get('visibility'),
                    'spec_id': current.get('spec_id'), 'account_observed':
                    ({k: account.get(k) for k in ('alias','provider','host')} if isinstance(account, dict) else None),
                    'parent_mode': 'assistant', 'brief_path': brief_file, 'brief_sha256': digest,
                    'recorded_at': time.time(), 'recorded_by': recorded_by}
                conn.execute('INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)', ('assistant.authority.shape', _canonical(shape)))
        await self.store.submit(op)

    async def configure(self, value: str, *, actor_stream_id: str, actor_generation: str,
                        brief_file: str | None = None, service: object = None,
                        expected_old: tuple[str, str] | None = None,
                        frozen_brief_sha: str | None = None,
                        restore_episode: dict | None = None,
                        expected_primary: tuple[str, str] | None = None) -> dict[str, Any]:
        from assistant_authority_restore import SERVICE_CAPABILITY
        is_service = service is SERVICE_CAPABILITY
        composite = self._composite()
        if composite is None or (not is_service and (actor_stream_id, actor_generation) != (
            composite.config.direct_primary_stream_id, composite.config.direct_primary_generation,
        )):
            raise ValueError("assistant_authority_config_unauthorized")
        if value not in {"disabled", "sessions"} and value and not _STREAM_RE.fullmatch(value):
            raise ValueError("assistant_authority_stream_id_invalid")
        if value not in {"disabled", "sessions"} and not brief_file:
            raise ValueError("assistant_authority_brief_required: agent-orch assistant authority --set <stream_id> --brief-file <path>")
        brief_sha = ""
        if is_service and frozen_brief_sha:
            brief_sha = frozen_brief_sha
        elif brief_file:
            try:
                brief_sha = hashlib.sha256(Path(brief_file).read_bytes()).hexdigest()
            except OSError as exc:
                raise ValueError("assistant_authority_brief_unreadable") from exc
        if value and value not in {"disabled", "sessions"}:
            host, _, name = value.partition(":")
            seat = await self.store.fetch_session(host, name)
            if (seat is None or seat.get("status") != "open"
                    or seat.get("pane_status") != "pane_alive"
                    or not seat.get("session_generation")):
                raise ValueError("assistant_authority_target_unavailable")
        disabled_rows = []
        async with self._authority_lock:
            def configure_conn(conn: sqlite3.Connection) -> None:
                with conn:
                    if is_service:
                        primary = _binding_conn(conn, composite._env_binding(), name=composite.env_config.name,
                                                include_target=False)
                        if not expected_primary or (primary.get('stream_id'), primary.get('generation')) != expected_primary:
                            raise ValueError('assistant_authority_primary_changed')
                        current = conn.execute("SELECT v FROM kv WHERE k='assistant.authority.stream_id'").fetchone()
                        selected = current[0] if current else composite.env_config.authority_stream_id
                        old = _seat_conn(conn, expected_old[0]) if expected_old else None
                        if (not expected_old or selected != expected_old[0] or
                            (old and (old.get('session_generation') != expected_old[1] or
                                      self._authority_loss_evidence(old) is None))):
                            raise ValueError('binding_moved')
                    else:
                        # The actor must still be the eligible bound primary
                        # (open, current generation, not retired) inside the
                        # same transaction as the write.
                        import store_lifecycle_authority
                        principal = store_lifecycle_authority.front_desk_principal(
                            conn, store_lifecycle_authority.front_desk_spec(composite))
                        if principal is None or (principal["stream_id"], principal["session_generation"]) != (
                                actor_stream_id, actor_generation):
                            raise ValueError("assistant_authority_config_unauthorized")
                    if not is_service and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_authority_restore_episode'").fetchone():
                        conn.execute("UPDATE v2_authority_restore_episode SET state='superseded',last_error='binding_moved',updated_at=? WHERE state IN ('pending','spawning','unresolved','exhausted')", (time.time(),))
                    from advisor_sessions import owns_conn, KINDS_KEY, json_record
                    if value == "sessions" and set(json_record(conn, KINDS_KEY, [])) != _ACTION_KINDS:
                        raise ValueError("assistant_authority_all_session_kinds_required")
                    conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)",
                                 ("assistant.authority.stream_id", value))
                    if value and value not in {"disabled", "sessions"} and value != composite.config.direct_primary_stream_id:
                        authority = _seat_conn(conn, value)
                        if (authority is None or authority.get("status") != "open"
                                or authority.get("pane_status") != "pane_alive" or not authority.get("session_generation")):
                            raise ValueError("assistant_authority_target_unavailable")
                        if authority.get("no_connectors", 0) != 0:
                            # The saved replacement shape would start with the account's tools.
                            raise ValueError("assistant_authority_target_no_connectors")
                        generation = authority["session_generation"]
                        if is_service and generation != actor_generation:
                            raise ValueError('assistant_authority_target_generation_changed')
                        account = authority.get("account_binding")
                        if isinstance(account, str):
                            try:
                                account = json.loads(account)
                            except ValueError:
                                account = None
                        observed = ({k: account.get(k) for k in ("alias", "provider", "host")}
                                    if isinstance(account, dict) else None)
                        shape = {"stream_id": value, "generation": generation,
                                 "provider": authority.get("provider"),
                                 "model": authority.get("effective_model") or authority.get("requested_model"),
                                 "effort": authority.get("effective_effort") or authority.get("requested_effort"),
                                 "role": authority.get("role"), "visibility": authority.get("visibility"),
                                 "spec_id": authority.get("spec_id"), "account_observed": observed,
                                 "parent_mode": "assistant", "brief_path": brief_file,
                                 "brief_sha256": brief_sha, "recorded_at": time.time(),
                                 "recorded_by": actor_stream_id}
                        conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)",
                                     ("assistant.authority.shape", _canonical(shape)))
                        if is_service:
                            if not restore_episode:
                                raise ValueError('assistant_authority_restore_episode_required')
                            episode_id, seq = restore_episode['episode_id'], restore_episode['attempt_seq']
                            changed = conn.execute("UPDATE v2_authority_restore_episode SET state='restored',successor=?,last_error=NULL,updated_at=? WHERE episode_id=? AND attempt_seq=? AND state IN ('spawning','unresolved')",
                                (value, time.time(), episode_id, seq)).rowcount
                            if not changed:
                                raise ValueError('assistant_authority_restore_episode_changed')
                            conn.execute("INSERT INTO v2_authority_restore_audit(episode_id,attempt_seq,event,detail,created_at) VALUES(?,?,'adopted',?,?)",
                                (episode_id, seq, _canonical({'account_binding': account, 'generation': generation}), time.time()))
                            notice_id = f'authority-restore:authority_restored:{episode_id}'
                            notice = dict(notice_id=notice_id, kind='assistant_lane_ruling_result', dedupe_key=notice_id,
                                recipient_stream_id=composite.config.direct_primary_stream_id, tell_id=notice_id,
                                source_stream_id=actor_stream_id, episode_id=None, created_at=None,
                                body='[Assistant lane ruling] ' + _canonical({'event': 'authority_restored',
                                    'old': expected_old[0], 'new': value, 'generation': generation, 'attempt_seq': seq}),
                                metadata={'authority_generation': composite.config.direct_primary_generation})
                            coalesce_notice_conn(conn, notice, None)
                        rows = list(conn.execute("SELECT * FROM v2_assistant_lane_rulings WHERE covered=1 AND state='pending'"))
                        for raw in rows:
                            row = dict(raw)
                            if owns_conn(conn, row):
                                continue
                            conn.execute("UPDATE v2_assistant_lane_rulings SET authority_stream_id=?,authority_generation=? WHERE ruling_request_id=?",
                                         (value, generation, row["ruling_request_id"]))
                            notice_id = f"assistant-lane-ruling:{row['ruling_request_id']}:{generation}"
                            notice = dict(notice_id=notice_id, kind="assistant_lane_ruling_request", dedupe_key=notice_id,
                                recipient_stream_id=value, tell_id=notice_id, source_stream_id=row["requester_stream_id"],
                                episode_id=None, created_at=None, body=json.loads(row["intent_json"])["_ruling_packet"],
                                metadata={"authority_generation": generation, "ruling_request_id": row["ruling_request_id"]})
                            coalesce_notice_conn(conn, notice, None)
                    elif value != "disabled":
                        for row in conn.execute("SELECT * FROM v2_assistant_lane_rulings WHERE state='pending'").fetchall():
                            if not owns_conn(conn, row) and (value == "sessions" or row["covered"]):
                                conn.execute("UPDATE v2_assistant_lane_rulings SET authority_stream_id='',authority_generation='' WHERE ruling_request_id=?",
                                             (row["ruling_request_id"],))
            await self.store.submit(configure_conn)
            result = await self.binding()
            if result["state"] in {"disabled", "unconfigured", "same_primary"}:
                disabled_rows = await self._disable_pending(include_covered=result["state"] == "disabled")
        # Publication acquires the producer lifecycle lock; never wait for it
        # while holding the authority lock needed by a fresh ask.
        for request in disabled_rows:
            await self._release(request)
            if request["action"] != "question":
                await self._notify_unruled(request)
        self._ensure_worker()
        return {"type": "assistant.authority.ok", **result}

    async def configure_sessions(self, kinds, *, actor_stream_id, actor_generation, account=None,
                                 model=None, expected_model=None):
        from advisor_sessions import KINDS_KEY, SHAPE_KEY, json_record, owns_conn
        from _shared.spawn_profiles import SpawnProfileError, resolve_spawn, require_spawnable
        modifying_model = model is not None or expected_model is not None
        if modifying_model and (not all(isinstance(v, str) and v.strip() for v in (model, expected_model)) or account is not None):
            raise ValueError("assistant_session_model_invalid")
        if not isinstance(kinds, str):
            raise ValueError("assistant_session_kinds_invalid")
        selected = set() if kinds == "none" else set(kinds.split(","))
        if not selected <= _ACTION_KINDS or "" in selected:
            raise ValueError("assistant_session_kinds_invalid")
        if account is not None and (not isinstance(account, str) or not account.strip()):
            raise ValueError("assistant_session_account_invalid")
        async with self.advisor_sessions.lock, self._authority_lock:
            def plan(conn):
                import store_lifecycle_authority as lifecycle
                composite = self._composite()
                if composite is None:
                    raise ValueError("assistant_authority_config_unauthorized")
                principal = lifecycle.front_desk_principal(conn, lifecycle.front_desk_spec(composite))
                if not principal or (principal["stream_id"], principal["session_generation"]) != (actor_stream_id, actor_generation):
                    raise ValueError("assistant_authority_config_unauthorized")
                old = set(json_record(conn, KINDS_KEY, []))
                if modifying_model and selected != old:
                    raise ValueError("assistant_session_model_kinds_conflict")
                removed = old - selected
                binding = self.binding_conn(conn)
                if removed and binding["state"] != "ready":
                    raise ValueError("assistant_authority_seat_required")
                shape = json_record(conn, SHAPE_KEY, None)
                if modifying_model:
                    if not isinstance(shape, dict):
                        raise ValueError("assistant_session_shape_required")
                    if shape.get("model") != expected_model:
                        raise ValueError("assistant_session_model_conflict")
                    try:
                        resolved = resolve_spawn(provider=shape.get("provider"), model=model, effort=shape.get("effort"))
                        require_spawnable(resolved["provider"], resolved["model"])
                    except SpawnProfileError as exc:
                        raise ValueError(exc.code) from exc
                    shape["model"] = resolved["model"]
                if shape is None and selected:
                    original = json_record(conn, "assistant.authority.shape", {})
                    shape = {k: original.get(k) for k in ("provider", "model", "effort")}
                    shape["account"] = (original.get("account_observed") or {}).get("alias")
                    if not all(shape.get(k) for k in ("provider", "model", "effort", "account")):
                        raise ValueError("assistant_session_shape_required")
                if account is not None:
                    if shape is None:
                        raise ValueError("assistant_session_shape_required")
                    shape["account"] = account
                return removed, binding, shape
            removed, binding, _ = await self.store.submit(plan)
            rows = await self.store.submit(lambda c: [dict(r) for r in c.execute(
                "SELECT * FROM v2_assistant_lane_rulings WHERE state='pending'")
                if r["action"] in removed and (not r["authority_stream_id"] or owns_conn(c, r))])
            for row in rows:
                if not await self.advisor_sessions.close_request(row["ruling_request_id"], "reissued"):
                    raise ValueError("assistant_session_cleanup_pending")
            def apply(conn):
                with conn:
                    # Validate actor and ready generation again after async cleanup.
                    _, current, shape_now = plan(conn)
                    if removed and (current["stream_id"], current["generation"]) != (binding["stream_id"], binding["generation"]):
                        raise ValueError("assistant_authority_target_generation_changed")
                    # An explicit "none" on a fresh installation must not create advisor history.
                    if not selected and current["state"] == "unconfigured" and advisor_never_chosen_conn(conn):
                        return
                    conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (KINDS_KEY, _canonical(sorted(selected))))
                    if shape_now is not None:
                        conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (SHAPE_KEY, _canonical(shape_now)))
                    for row in rows:
                        current = conn.execute("SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=?",
                                               (row["ruling_request_id"],)).fetchone()
                        if current is None or current["state"] != "pending":
                            continue
                        conn.execute("UPDATE v2_assistant_lane_rulings SET authority_stream_id=?,authority_generation=? WHERE ruling_request_id=?",
                                     (binding["stream_id"], binding["generation"], row["ruling_request_id"]))
                        notice_id = f"assistant-lane-ruling:{row['ruling_request_id']}:{binding['generation']}"
                        coalesce_notice_conn(conn, dict(notice_id=notice_id, kind="assistant_lane_ruling_request",
                            dedupe_key=notice_id, recipient_stream_id=binding["stream_id"], tell_id=notice_id,
                            source_stream_id=row["requester_stream_id"], episode_id=None, created_at=None,
                            body=self.packet(row), metadata={"authority_generation": binding["generation"],
                                "ruling_request_id": row["ruling_request_id"]}), None)
            await self.store.submit(apply)
        self._ensure_worker()
        return {"type": "assistant.authority.ok", **await self.binding(), **await self.advisor_sessions.status()}

    @staticmethod
    def _safe_intent(msg: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in msg.items()
                if key not in {"stream_token", "_auth_context", "_ruling_release",
                               "_ruling_report", "_ruling_report_waiver", "assignment_exempt"}}

    async def _known_covered(self, key: str, auth: dict[str, Any]) -> bool:
        if not auth.get("token_verified"):
            return False
        return await self.store.submit(lambda conn: self._covered_conn(conn, key, auth))

    @staticmethod
    def _covered_conn(conn, key: str, auth: dict[str, Any]) -> bool:
        if not auth.get("token_verified"):
            return False
        row = conn.execute(
            "SELECT requester_stream_id,requester_generation,covered FROM v2_assistant_lane_rulings WHERE request_key=?",
            (key,)).fetchone()
        return bool(row and row["covered"] and (row["requester_stream_id"], row["requester_generation"]) ==
                    (auth.get("stream_id"), auth.get("session_generation")))

    async def question_row(self, producer: str, generation: str, question_id: str) -> dict[str, Any] | None:
        key = f"question:{producer}:{generation}:{question_id}"
        return await self.store.submit(lambda conn: _row(conn.execute(
            "SELECT * FROM v2_assistant_lane_rulings WHERE request_key=?", (key,)).fetchone()))

    async def advise(self, msg: dict[str, Any], *, actor_stream_id: str,
                     actor_generation: str) -> dict[str, Any]:
        spec = str(msg.get("work_item") or "")
        key = f"advice:{actor_stream_id}:{msg.get('request_id') or uuid.uuid4().hex}"
        prior = await self.store.submit(lambda c: c.execute(
            "SELECT work_item FROM v2_assistant_lane_rulings WHERE request_key=?", (key,)).fetchone())
        item, error = (({"spec_id": prior[0]}, None) if prior else
                       (None, None) if spec == "none" else await asyncio.to_thread(_work_item, spec))
        if not spec or error:
            raise ValueError(error or "assistant_advice_work_item_required")
        body = msg.get("body")
        if not isinstance(body, str) or not body.strip():
            raise ValueError("assistant_advice_body_required")
        request = await self._create(action="advice",
            key=key,
            intent={"body": body, "work_item": "" if spec == "none" else spec},
            requester=actor_stream_id, requester_generation=actor_generation,
            binding=await self.request_binding("advice"), target="", target_generation="",
            covered=True, work_item=item)
        if request["state"] == "pending":
            await self._enqueue_notice(request)
            self._ensure_worker()
        return {"type": "assistant.advise.ok", "ruling_request_id": request["ruling_request_id"],
                "state": request["state"]}

    async def answer(self, msg: dict[str, Any], *, actor_stream_id: str,
                     actor_generation: str) -> dict[str, Any]:
        rid, key, body = msg.get("ruling_request_id"), msg.get("request_id"), msg.get("body")
        if not rid or not key or not isinstance(body, str) or not body.strip():
            raise ValueError("assistant_answer_payload_invalid")
        if len(body.encode("utf-8")) > 6000:
            raise ValueError("assistant_answer_text_too_long")
        digest = _digest({"answer": body})
        def op(conn):
            with conn:
                row = effective_ruling(conn, conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=?", (rid,)).fetchone())
                if row is None or row["action"] != "advice":
                    raise ValueError("assistant_answer_advice_required")
                from store_host_transfer import require_active
                require_active(conn, actor_stream_id, actor_generation)
                seat = _seat_conn(conn, actor_stream_id)
                if ((row["authority_stream_id"], row["authority_generation"]) != (actor_stream_id, actor_generation)
                        or not seat or seat.get("status") != "open"
                        or seat.get("session_generation") != actor_generation):
                    raise ValueError("assistant_ruling_authority_unverified")
                if row["ruling_key"]:
                    if row["ruling_key"] == key and row["ruling_digest"] == digest:
                        return True
                    raise ValueError("assistant_ruling_conflict")
                if row["state"] != "pending":
                    raise ValueError("assistant_ruling_stale")
                if _commission_digest(json.loads(row["intent_json"])) != row["intent_digest"]:
                    raise ValueError("assistant_ruling_intent_corrupt")
                conn.execute("UPDATE v2_assistant_lane_rulings SET state='answered',answer=?,ruling_key=?,ruling_digest=? "
                             "WHERE ruling_request_id=?", (body, key, digest, rid))
                notice_id = "advisor-answer:" + rid
                coalesce_notice_conn(conn, dict(notice_id=notice_id, kind="assistant_lane_ruling_result",
                    dedupe_key=notice_id, recipient_stream_id=row["requester_stream_id"], tell_id=notice_id,
                    source_stream_id=actor_stream_id, episode_id=None, created_at=None,
                    body="[Advisor answer] " + _canonical({"ruling_request_id": rid,
                        "work_item": row["work_item"], "body": body}),
                    metadata={"authority_generation": row["requester_generation"]}), None)
                self._audit_conn(conn, rid, "answered", actor_stream_id, actor_generation)
                return False
        async with self._authority_lock:
            duplicate = await self.store.submit(op)
        if not duplicate:
            self._wake.set()
        return {"type": "assistant.answer.ok", "ruling_request_id": rid,
                "state": "answered", "duplicate": duplicate}

    async def question_row_by_id(self, question_id: str) -> dict[str, Any] | None:
        return await self.store.submit(lambda conn: _row(conn.execute(
            "SELECT * FROM v2_assistant_lane_rulings WHERE action='question' AND json_extract(intent_json,'$.envelope.question_id')=? ORDER BY created_at DESC LIMIT 1", (question_id,)).fetchone()))

    async def withdraw_question(self, producer: str, generation: str, question_id: str) -> dict[str, Any] | None:
        key = f"question:{producer}:{generation}:{question_id}"
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            with conn:
                row = conn.execute("SELECT * FROM v2_assistant_lane_rulings WHERE request_key=?", (key,)).fetchone()
                if row is None:
                    return None
                conn.execute("UPDATE v2_assistant_lane_rulings SET state='withdrawn' WHERE request_key=? AND state='pending'", (key,))
                changed = conn.execute("SELECT changes()").fetchone()[0]
                result = dict(conn.execute("SELECT * FROM v2_assistant_lane_rulings WHERE request_key=?", (key,)).fetchone())
                if changed:
                    self._audit_conn(conn, result["ruling_request_id"], "withdrawn", producer, generation)
                    rid = result["ruling_request_id"]
                    notice_id = "assistant-lane-ruling-withdrawn:" + rid
                    if result["authority_stream_id"] and result["authority_generation"]:
                        coalesce_notice_conn(conn, dict(notice_id=notice_id, kind="assistant_lane_ruling_result",
                            dedupe_key=notice_id, recipient_stream_id=result["authority_stream_id"], tell_id=notice_id,
                            source_stream_id=producer, episode_id=None, created_at=None,
                            body=f"[Assistant lane ruling] {rid} withdrawn", metadata={"authority_generation": result["authority_generation"], "ruling_request_id": rid}), None)
                result["_withdrawn_now"] = bool(changed)
                return result
        row = await self.store.submit(op)
        return row

    async def request_question(self, frozen: dict[str, Any], auth: dict[str, Any], *, spec_omitted: bool) -> dict[str, Any] | None:
        composite = self._composite()
        producer = str(auth.get("stream_id") or "")
        generation = str(auth.get("session_generation") or "")
        qid = str(frozen["envelope"].get("question_id") or "")
        known = await self.question_row(producer, generation, qid)
        if not auth.get("token_verified") or (not known and (
                composite is None or not composite.enabled or not composite.config.direct_primary
                or (producer, generation) != (composite.config.direct_primary_stream_id,
                                               composite.config.direct_primary_generation))):
            return None
        if known and spec_omitted:
            original = json.loads(known["intent_json"])["envelope"]
            frozen = {**frozen, "envelope": {**frozen["envelope"], "spec_id": original.get("spec_id")}}
        spec = str(frozen["envelope"].get("spec_id") or "")
        item, error = await asyncio.to_thread(_work_item, spec) if spec else (None, "no_spec")
        if item is not None:
            item["lane_ids"] = [lane["lane_id"] for lane in await self.store.open_lanes_for_spec(spec)]
        questions = await self.server.notify._db.call("list_agent_questions", producer_stream_id=producer)
        from datetime import datetime, timezone, timedelta
        threshold = datetime.now(timezone.utc) - timedelta(hours=24)
        recent = {"open": sum(q.get("state") == "open" for q in questions),
                  "last_24h": sum(datetime.fromisoformat(q["created_at"].replace("Z", "+00:00")) >= threshold for q in questions)}
        request = await self._create(action="question", key=f"question:{producer}:{generation}:{qid}",
            intent=frozen, requester=producer, requester_generation=generation, binding=await self.request_binding("question"),
            target=producer, target_generation="", covered=True, work_item=item, work_item_error=error,
            recent_cards=recent)
        if request["state"] == "bypassed":
            # prompt.ask holds the producer lifecycle lock throughout admission.
            await self._release(request, lifecycle_locked=True)
            request = await self._fetch(request["ruling_request_id"])
        elif request["state"] == "pending":
            await self._enqueue_notice(request)
            self._ensure_worker()
        return self.question_reply(request)

    @staticmethod
    def question_reply(row: dict[str, Any]) -> dict[str, Any]:
        state = row["state"]
        rid = row["ruling_request_id"]
        if state == "done" and row.get("outcome_json"):
            return json.loads(row["outcome_json"])
        if state in {"pending", "approved", "bypassed", "unruled_disabled"}:
            result = {"type": "prompt.ask.held", "ruling_request_id": rid, "ruling_state": state,
                      "authority_stream_id": row.get("authority_stream_id") or None}
            if state in {"bypassed", "unruled_disabled"}:
                result["publishing"] = True
            return result
        result = {"type": "prompt.ask.ruled", "ruling_request_id": rid, "ruling_state": state,
                  "reason": row.get("reason"), "conditions": row.get("conditions")}
        if state == "release_blocked":
            result["error"] = json.loads(row.get("outcome_json") or "{}")
        return result

    async def request_spawn(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        from spawnctl import front_desk_commission, front_desk_exemption
        from store import effective_assignment, normalize_spec_ids
        from sessions import VerbError
        from _shared.spawn_profiles import SpawnProfileError, require_spawnable, resolve_spawn, validate_v2
        composite = self._composite()
        auth = msg.get("_auth_context") or {}
        key = str(msg.get("idempotency_key") or msg.get("request_id") or "")
        known = await self._known_covered("spawn:" + key, auth) if key else False
        if not known and (not front_desk_commission(msg, composite)
                          or str(msg.get("role") or "").lower() == "qa"):
            return None
        binding = await self.request_binding("spawn")
        message = self._safe_intent(msg)
        errors: list[dict[str, str]] = []

        def correction(code: str, field: str, text: str) -> None:
            if len(errors) < 8:
                errors.append({"code": code, "field": field, "correction": scrub(text, 500) or ""})

        brief = ""
        if str(message.get("objective") or "").strip():
            message.pop("objective_source", None)
            if known:
                objective, _, _ = resolve_objective(message["objective"], objective_supported=True,
                                                     parent_stream_id=message.get("parent_stream_id"))
                message["objective"] = objective
        if known:
            # Frozen daemon decisions survive mutable parent bindings and forged
            # caller keys. Legacy requests without the key remain byte-identical.
            prior = await self.store.submit(lambda conn: effective_ruling(conn, conn.execute(
                "SELECT * FROM v2_assistant_lane_rulings WHERE request_key=?", ("spawn:" + key,)
            ).fetchone()))
            frozen = _spawn_intent(prior)
            if frozen is None:
                return {"type": "spawn.ruling_refused", "error_code": "assistant_ruling_intent_corrupt"}
            if "assignment_exempt" in frozen:
                message["assignment_exempt"] = frozen["assignment_exempt"]
            if not str(message.get("objective") or "").strip() and frozen.get("objective_source") == "derived":
                message["objective"] = frozen.get("objective")
                message["objective_source"] = frozen["objective_source"]
        if not known:
            brief_reader = getattr(self.server.spawnctl, "_brief_from_message", None)
            try:
                brief = await brief_reader(message) if callable(brief_reader) else str(message.get("initial_prompt") or "")
            except VerbError as exc:
                correction(exc.code, "initial_prompt", "Supply one readable initial prompt or an available prompt blob, then resubmit.")
            objective, source, error = resolve_objective(
                message.get("objective"), objective_supported=message.get("objective_supported"),
                parent_stream_id=message.get("parent_stream_id"), brief=brief,
                title=message.get("title"), objective_source=message.get("objective_source"),
            )
            if error:
                correction(error, "objective", "Supply the commission objective as one nonempty line of at most 120 characters.")
            else:
                if not str(message.get("objective") or "").strip():
                    message["objective_source"] = source
                message["objective"] = objective
        if not key:
            raise ValueError("assistant_ruling_spawn_key_required")
        # A CLI retry carries a fresh RPC request ID. Keep the daemon intent
        # stable under its idempotency key, including an implicit seat name.
        message["request_id"] = key
        if not message.get("session_name"):
            message["session_name"] = "v2-" + hashlib.sha256(key.encode()).hexdigest()[:12]
        target = f"{message.get('host') or self.server.local_host}:{message['session_name']}"
        # R4: item (1)'s task link is checked when a new ruling request is admitted, not at release.
        if binding["state"] == "disabled" and not known:
            return None
        starts = getattr(self.server.spawnctl, "start_threads", None)
        if not known and starts is not None and (refusal := await starts.refusal(msg)):
            raise refusal
        decision = auth.get("wip_decision")
        if decision and (not known or prior["state"] not in ("release_blocked", "approved", "done")):
            raise VerbError("wip_override_not_blocked", "Retry the approved WIP refusal with the original key.")
        spawnctl = self.server.spawnctl
        spec_id = str(message.get("spec_id") or "")
        item = None
        if not known:
            exempt = front_desk_exemption(msg, composite)
            if exempt and not normalize_spec_ids(message.get("spec_ids"), message.get("spec_id")):
                message["assignment_exempt"] = exempt
            # These are the same pure tuple predicates used by _resolve_launch;
            # account choice was authorized by Server before entering admission.
            # A command-only launch has no provider tuple to validate here.
            provider = str(message.get("provider") or "").strip()
            if provider or message.get("schema") is not None:
                try:
                    if message.get("schema") is not None:
                        validate_v2(schema=str(message["schema"]), provider=provider,
                            model=str(message.get("model") or ""), effort=str(message.get("effort") or ""),
                            host=target.split(":", 1)[0], spawn_profile=str(message.get("spawn_profile") or ""),
                            catalog_version=str(message.get("catalog_version") or ""),
                            resolution_source=str(message.get("resolution_source") or ""))
                    else:
                        resolve_spawn(provider=provider, model=message.get("model"), effort=message.get("effort"),
                                      host=target.split(":", 1)[0], legacy=True)
                    if not message.get("handoff") and provider and message.get("model"):
                        require_spawnable(provider, message["model"])
                except SpawnProfileError as exc:
                    field = {"spawn_model_unsupported": "model", "spawn_model_retired": "model", "spawn_provider_unavailable": "provider",
                             "spawn_effort_unsupported": "effort", "spawn_pair_unsupported": "effort",
                             "spawn_schema_unsupported": "schema", "spawn_profile_unknown": "spawn_profile",
                             "spawn_catalog_version_conflict": "catalog_version"}.get(exc.code, "provider_tuple")
                    correction(exc.code, field, "Resolve the provider/model/effort tuple using the current spawn catalog, then resubmit.")
            try:
                if hasattr(spawnctl, "_work_link_refusal"):
                    host, name = target.split(":", 1)
                    authenticated = {**message, "_auth_context": {**auth, "covered_admission": True}}
                    spec_binding = await spawnctl._resolve_spec_binding(authenticated, host, name)
                    spec_id = str(effective_assignment(spec_binding) or "")
                    refusal = await spawnctl._work_link_refusal(authenticated, spec_binding)
                    if refusal is not None:
                        # The resolved spec is still independently readable.
                        correction(refusal.code, "role" if refusal.code == "work_owner_required" else "spec_id", str(refusal))
                elif not spec_id and not message.get("assignment_exempt"):
                    raise VerbError("work_assignment_required", f"{auth['stream_id']} requires an assigned spec")
            except VerbError as exc:
                code = ("spec_unavailable" if exc.code == "spec_unresolved" and "spec_resolution" in exc.extra
                        and exc.extra["spec_resolution"] is None else exc.code)
                correction(code, "spec_id", "Restore fresh spec resolution before resubmitting." if code == "spec_unavailable"
                           else "Supply a resolvable assigned --spec-id for this commission.")
                spec_id = ""  # Origin and link depend on this prerequisite.
            if message.get("assignment_exempt"):
                spec_id = ""
            if spec_id:
                item, item_error = await asyncio.to_thread(_work_item, spec_id)
                if item_error:
                    correction(item_error, "spec_id", "Restore readable canonical spec content before resubmitting."
                               if item_error == "spec_unavailable" else "Supply a uniquely resolvable canonical --spec-id.")
                if hasattr(self.store, "open_lanes_for_spec"):
                    lanes = await self.store.open_lanes_for_spec(spec_id)
                    item["lane_ids"] = [lane["lane_id"] for lane in lanes]
                    item["lane_titles"] = [lane["title"] for lane in lanes]
            if errors:
                raise VerbError("spawn_preflight_failed", "Repair the admission packet and submit a new intent.", errors=errors)
        request = await self._create(
            action="spawn", key="spawn:" + key, intent=message,
            requester=str(auth["stream_id"]), requester_generation=str(auth["session_generation"]),
            binding=binding, target=target, target_generation="", covered=True,
            work_item=item, brief_text=brief,
        )
        if (known and (request["state"] == "release_blocked" or decision and request["state"] == "approved")
                and request.get("ruling") == "approve"):
            await self._release({**request, "_decision": decision}, retry_approved=True)
            request = await self._fetch(request["ruling_request_id"])
            if _spawn_intent(request, prior) is None:
                return {"type": "spawn.ruling_refused", "error_code": "assistant_ruling_intent_corrupt"}
        if request["state"] == "bypassed":
            if request.get("without_advisor"):
                msg["_without_advisor"] = True  # Recheck under the reservation lock.
            return None
        if request["state"] == "done" and request.get("outcome_json"):
            return {**json.loads(request["outcome_json"]), "ruling_request_id": request["ruling_request_id"],
                    "unruled": request["ruling"] is None}
        if request["state"] in {"denied", "revised", "release_blocked"}:
            from commissioner_capacity import refusal_readback
            return {"type": "spawn.ruling_refused", "ruling_request_id": request["ruling_request_id"],
                    "state": request["state"], "reason": request["reason"], **refusal_readback(request)}
        await self._enqueue_notice(request)
        self._ensure_worker()
        return {"type": "spawn.pending_ruling", "ruling_request_id": request["ruling_request_id"],
                "state": request["state"], "stream_id": target,
                "spawn_request_id": message.get("request_id")}

    async def request_send(self, msg: dict[str, Any], *, target: str) -> dict[str, Any] | None:
        from comms import validate_send_attachments, sanitize_injectable
        from sessions import VerbError
        from store import effective_assignment
        composite = self._composite()
        auth = msg.get("_auth_context") or {}
        host, _, name = target.partition(":")
        def read(conn):
            # The seat and its covered ruling on one submission; the key needs the seat's generation.
            from store_specs import session_row_conn
            seat = session_row_conn(conn, host, name)
            if not seat:
                return None, None, False
            key = f"send:{target}:{seat.get('session_generation') or ''}:{msg.get('msg_id', 0)}"
            return seat, key, self._covered_conn(conn, key, auth)
        seat, key, known = await self.store.submit(read)
        if not seat:
            return None
        generation = str(seat.get("session_generation") or "")
        policy = getattr(self.server.sessions, "assistant", None)
        if not known and (composite is None or not composite.enabled or not composite.config.direct_primary
                or auth.get("ruled_release") or msg.get("qa_spec_id") is not None
                or not auth.get("token_verified") or seat.get("status") != "open"
                or target == auth.get("stream_id") or (policy is not None and policy.protects(seat))
                or (auth.get("stream_id"), auth.get("session_generation")) != (
                    composite.config.direct_primary_stream_id, composite.config.direct_primary_generation)):
            return None
        binding = await self.request_binding("send")
        if binding["state"] == "disabled" and not known:
            return None
        spec_id = effective_assignment(seat) if not known else None
        if not known and not spec_id:
            raise VerbError("work_assignment_required", f"{target} requires an assigned spec")
        if "text" in msg and "message" in msg and msg["text"] != msg["message"]:
            raise VerbError("assistant_ruling_send_body_ambiguous", "assistant_ruling_send_body_ambiguous")
        body = msg.get("message") if "message" in msg else msg.get("text")
        body = "" if body is None else str(body)
        if msg.get("sanitize"):
            body = sanitize_injectable(body)
        raw_attachments = msg.get("attachments")
        try:
            attachments = validate_send_attachments(raw_attachments) if raw_attachments else []
        except ValueError as exc:
            raise VerbError("attachment_invalid", str(exc)) from exc
        intent = {"to_stream_id": target, "target_generation": generation, "msg_id": msg.get("msg_id", 0),
                  "body": body, "inbox": msg.get("inbox"), "attachments": attachments,
                  "from_stream_id": str(msg.get("from_stream_id") or auth["stream_id"]),
                  **{k: msg[k] for k in ("home_message_id", "thread_id") if k in msg}}
        item, error = await asyncio.to_thread(_work_item, str(spec_id)) if spec_id else (None, None)
        if item is not None:
            item["lane_ids"] = [lane["lane_id"] for lane in await self.store.open_lanes_for_spec(spec_id)]
        request = await self._create(action="send", key=key,
            intent=intent, requester=str(auth["stream_id"]), requester_generation=str(auth["session_generation"]),
            binding=binding, target=target, target_generation=generation, covered=True, work_item=item,
            work_item_error=error)
        if request["state"] == "bypassed":
            return None
        rid = request["ruling_request_id"]
        if request["state"] in {"approved", "done"} and request.get("outcome_json"):
            return {**json.loads(request["outcome_json"]), "ruling_request_id": rid}
        if request["state"] in {"denied", "revised", "release_blocked"}:
            return {"type": "send.ruling_refused", "ruling_request_id": rid,
                    "state": request["state"], "reason": request["reason"]}
        await self._enqueue_notice(request)
        self._ensure_worker()
        return {"type": "send.result", "delivery": "not_landed", "queued_for_redelivery": True,
                "submission_confirmed": False, "action_committed": True, "reason": "pending_ruling",
                "ruling_request_id": rid}

    async def request_close(self, msg: dict[str, Any], *, target_stream_id: str,
                            target_generation: str, auth: dict[str, Any]) -> dict[str, Any] | None:
        if msg.get("_ruling_release") is self:
            return None
        # One canonical SELECT for direct lookup and historical custody scan.
        query, = (
            "SELECT * FROM v2_assistant_bart_lanes WHERE target_stream_id=? AND target_generation=?",
        )
        def effective_ownership(conn):
            row = conn.execute(query, (target_stream_id, target_generation)).fetchone()
            if row is not None:
                return effective_ruling(conn, row)
            # Admission provenance stays immutable. Locate moved custody by
            # exact committed succession, never by a reused seat name.
            for row in conn.execute(query.partition(" WHERE ")[0]):
                owned = effective_ruling(conn, row)
                if (owned['target_stream_id'], owned['target_generation']) == (target_stream_id, target_generation):
                    return owned
            return None
        owned = await self.store.submit(effective_ownership)
        if owned is None:
            return None
        if auth.get("operator_authenticated"):
            await self._audit("operator-override:" + str(msg.get("request_id") or uuid.uuid4().hex),
                              "operator_override", str(auth.get("operator_principal") or "operator"),
                              "", f"target={target_stream_id};generation={target_generation}")
            return None
        binding = await self.request_binding("session_close")
        if binding["state"] in {"disabled", "unconfigured", "same_primary"}:
            return None
        requester = str(auth.get("stream_id") or "")
        generation = str(auth.get("session_generation") or "")
        if not requester or not generation:
            raise ValueError("assistant_lane_close_requester_unverified")
        message = self._safe_intent(msg)
        expected = message.get("expected_generation")
        if expected is not None and (not isinstance(expected, str) or expected.strip() != target_generation):
            raise ValueError("lifecycle_generation_mismatch")
        message["expected_generation"] = target_generation
        key = str(message.get("request_id") or "")
        if not key:
            raise ValueError("assistant_ruling_close_key_required")
        policy = self.server.sessions.assistant
        async with policy.authority_lock:
            prior = await self.store.submit(lambda conn: effective_ruling(conn, conn.execute(
                "SELECT * FROM v2_assistant_lane_rulings WHERE request_key=?",
                ("session_close:" + key,),
            ).fetchone()))
            prior_intent = json.loads(prior["intent_json"]) if prior else {}
            prior_safe = self._safe_intent(prior_intent)
            if prior:
                # Legacy intents omitted the wire fence, but their reservation
                # already bound a generation. Normalize only for comparison;
                # never rewrite the durable intent or its digest on replay.
                prior_safe.setdefault("expected_generation", prior["target_generation"])
            if prior:
                if (prior["requester_stream_id"] != requester or prior["requester_generation"] != generation
                        or prior["target_stream_id"] != target_stream_id or prior["target_generation"] != target_generation
                        or prior_safe != message):
                    raise ValueError("assistant_ruling_request_key_conflict")
                message = prior_intent
            else:
                try:
                    report = await asyncio.wait_for(self.store.find_report(
                        target_stream_id, statuses=("done", "error", "aborted"),
                        session_generation=target_generation), timeout=5)
                    report_status = "missing"
                except Exception:
                    report, report_status = None, "unknown"
                if report is None:
                    message["_ruling_report"] = {"status": report_status}
                else:
                    message["_ruling_report"] = {
                        "report_id": report.get("report_id"), "summary": str(report.get("summary") or "")[:1200],
                        "qa_verdict": report.get("qa_verdict"), "residuals": report.get("next_action"),
                        "digest": _digest(report),
                    }
            request = await self._create(
                action="session_close", key="session_close:" + key, intent=message,
                requester=requester, requester_generation=generation, binding=binding,
                target=target_stream_id, target_generation=target_generation,
            )
        if prior and self._attendance_blocked(request):
            await self._release(request, retry_approved=True)
            request = await self._fetch(request["ruling_request_id"])
            if self._attendance_blocked(request):
                return {"type": "close.error", **json.loads(request["outcome_json"]),
                        "ruling_request_id": request["ruling_request_id"], "request_id": key}
        if request["state"] == "bypassed":
            return None
        if request["state"] == "done" and request.get("outcome_json"):
            return {**json.loads(request["outcome_json"]), "ruling_request_id": request["ruling_request_id"]}
        if request["state"] in {"denied", "revised", "approved_but_not_closed", "release_blocked"}:
            return {"type": "close.ruling_refused", "ruling_request_id": request["ruling_request_id"],
                    "state": request["state"], "reason": request["reason"]}
        if request["_binding_state"] == "unavailable":
            await self._expire(request["ruling_request_id"], "authority_unavailable")
            completed = await self._fetch(request["ruling_request_id"])
            if completed and completed["state"] == "done" and completed["outcome_json"]:
                return {**json.loads(completed["outcome_json"]), "ruling_request_id": request["ruling_request_id"],
                        "unruled": True}
            return {"type": "close.ruling_release_blocked", "ruling_request_id": request["ruling_request_id"],
                    "state": completed["state"] if completed else "unknown"}
        await self._enqueue_notice(request)
        self._ensure_worker()
        return {"type": "close.pending_ruling", "ruling_request_id": request["ruling_request_id"],
                "state": request["state"], "stream_id": target_stream_id}

    async def request_composite(self, msg: dict[str, Any], *, actor_stream_id: str,
                                actor_generation: str, operation: str, lane_id: str,
                                expected_lane_version: int | None) -> dict[str, Any] | None:
        if msg.get("_ruling_release") is self:
            return None
        composite = self._composite()
        if composite is None or (actor_stream_id, actor_generation) != (
            composite.config.direct_primary_stream_id, composite.config.direct_primary_generation,
        ):
            return None
        action = "composite_admit" if operation == "lane.admit" else "composite_close"
        binding = await self.request_binding(action)
        if binding["state"] in {"disabled", "unconfigured", "same_primary"}:
            return None
        if action == "composite_close":
            previous = await self.store.submit(lambda conn: conn.execute(
                "SELECT 1 FROM v2_assistant_lane_rulings WHERE action='composite_admit' "
                "AND target_stream_id=? AND state='done' LIMIT 1", (lane_id,),
            ).fetchone() is not None)
            if not previous:  # pre-activation lane
                return None
        message = self._safe_intent(msg)
        message["_ruling_composite"] = {"dispatch_id": msg.get("dispatch_id"),
                                         "lane_id": lane_id, "expected_lane_version": expected_lane_version}
        key = str(message.get("request_id") or "")
        if not key:
            raise ValueError("assistant_ruling_operation_key_required")
        request = await self._create(
            action=action, key=action + ":" + key, intent=message,
            requester=actor_stream_id, requester_generation=actor_generation,
            binding=binding, target=lane_id, target_generation="",
        )
        if request["state"] == "bypassed":
            return None
        if request["state"] == "done" and request.get("outcome_json"):
            return {**json.loads(request["outcome_json"]), "ruling_request_id": request["ruling_request_id"]}
        if request["state"] in {"denied", "revised", "release_blocked"}:
            return {"type": "assistant.operation.ruling_refused",
                    "ruling_request_id": request["ruling_request_id"],
                    "state": request["state"], "reason": request["reason"]}
        if request["_binding_state"] == "unavailable":
            await self._expire(request["ruling_request_id"], "authority_unavailable")
            completed = await self._fetch(request["ruling_request_id"])
            if completed and completed["state"] == "done" and completed["outcome_json"]:
                return {**json.loads(completed["outcome_json"]), "ruling_request_id": request["ruling_request_id"],
                        "unruled": True}
            return {"type": "assistant.operation.ruling_release_blocked",
                    "ruling_request_id": request["ruling_request_id"],
                    "state": completed["state"] if completed else "unknown"}
        await self._enqueue_notice(request)
        self._ensure_worker()
        return {"type": "assistant.operation.pending_ruling",
                "ruling_request_id": request["ruling_request_id"], "state": request["state"],
                "lane_id": lane_id}

    @staticmethod
    def _without_advisor_conn(conn, binding, action, intent):
        """Only ordinary commissions on an installation with no advisor history."""
        from account_runtime import pool_override_requested
        return (binding["state"] == "unconfigured" and action in {"spawn", "send", "advice"}
                and not (action == "spawn" and pool_override_requested(intent))
                and advisor_never_chosen_conn(conn))

    async def _create(
        self, *, action: str, key: str, intent: dict[str, Any], requester: str,
        requester_generation: str, binding: dict[str, Any], target: str,
        target_generation: str, linked_from: str = "", covered: bool = False,
        work_item: dict[str, Any] | None = None, work_item_error: str | None = None,
        recent_cards: dict[str, int] | None = None,
        brief_text: str | None = None,
    ) -> dict[str, Any]:
        if action not in _ACTION_KINDS:
            raise ValueError("assistant_ruling_action_invalid")
        request_id = "ruling-" + uuid.uuid4().hex
        intent_digest = _question_digest(intent) if action == "question" else (_commission_digest(intent) if covered else _digest(intent))
        now = time.time()
        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            with conn:
                without_advisor = self._without_advisor_conn(conn, binding, action, intent)
                if without_advisor and action == "advice":
                    from sessions import VerbError
                    raise VerbError("assistant_authority_unconfigured", "No advisor is set up.")
                existing = effective_ruling(conn, conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE request_key=?", (key,)
                ).fetchone())
                if existing:
                    if (existing["intent_digest"] != intent_digest
                            or existing["requester_stream_id"] != requester
                            or existing["requester_generation"] != requester_generation):
                        raise ValueError("assistant_ruling_intent_changed" if covered else "assistant_ruling_request_key_conflict")
                    return existing
                if without_advisor:
                    return {"state": "bypassed", "without_advisor": True}
                if action == "question":
                    prior_link = ""
                elif not linked_from:
                    prior = conn.execute(
                        "SELECT ruling_request_id FROM v2_assistant_lane_rulings WHERE action=? "
                        "AND target_stream_id=? AND requester_stream_id=? AND state='revised' "
                        "ORDER BY created_at DESC LIMIT 1", (action, target, requester),
                    ).fetchone()
                    prior_link = str(prior[0]) if prior else ""
                else:
                    prior_link = linked_from
                stored_intent = dict(intent)
                if covered:
                    packet = {"ruling_request_id": request_id, "action": action, "target": target,
                              "deadline": now + self.sla_s, "intent_digest": intent_digest,
                              "requester": requester, "covered": True, "work_item": work_item}
                    if action in {"spawn", "send"}:
                        from assistant_priorities import snapshot
                        state = snapshot(conn, self._composite().config.stream_id)
                        packet["priorities"] = {"revision": state["revision"], "items": [{k: item[k] for k in ("rank", "label", "owner")} for item in state["items"]]}
                    if action == "spawn" and intent.get("assignment_exempt"):
                        packet["exempt"] = intent["assignment_exempt"]
                    if work_item_error:
                        packet["work_item_error"] = work_item_error
                    if action == "advice":
                        packet.update(body=intent["body"], answer_command=
                            f"agent-orch assistant answer --ruling-request-id {request_id} --request-id <key> --body-file <path>")
                    elif action == "send":
                        packet.update(target_generation=target_generation, msg_id=intent.get("msg_id"),
                                      prompt_excerpt=str(intent.get("body") or "")[:1600],
                                      attachment_count=len(intent.get("attachments") or []))
                    elif action == "question":
                        envelope = intent["envelope"]
                        packet["question"] = {key: envelope.get(key) for key in (
                            "question_id", "title", "body", "context", "response_mode", "options",
                            "allow_custom", "ttl_seconds", "spec_id")}
                        packet["question"]["severity"] = intent["severity"]
                        packet["recent_cards"] = recent_cards
                    else:
                        packet["brief"] = {key: intent[key] for key in
                            ("objective", "provider", "model", "effort", "spec_id", "role", "budget", "eta",
                             "evidence", "evidence_refs", "risk", "risks", "exclusions") if key in intent}
                        packet["brief"]["acceptance"] = _acceptance_brief(
                            {**intent, "initial_prompt": brief_text} if action == "spawn" and brief_text is not None else intent)
                        if action == "spawn":
                            for brief_key in ("objective", "role", "provider", "model", "effort"):
                                packet["brief"].setdefault(brief_key, "")
                            excerpt, rule = _brief_excerpt(brief_text or "", intent)
                            packet["brief"].update(brief_excerpt=excerpt, excerpt_rule=rule)
                            packet = {"objective": intent.get("objective"),
                                      "acceptance": packet["brief"]["acceptance"], "work_item": work_item,
                                      "spec_content_sha256": (work_item or {}).get("spec_content_sha256"),
                                      **{key: value for key, value in packet.items() if key != "work_item"}}
                        elif intent.get("initial_prompt"):
                            packet["brief"]["brief_excerpt"] = str(intent["initial_prompt"])[:1600]
                        packet["brief"] = {key: scrub(value, 2000) if isinstance(value, str)
                                           else scrub(_canonical(value), 2000) for key, value in packet["brief"].items()}
                        if action == "spawn":
                            packet["objective"] = packet["brief"].get("objective")
                            packet["acceptance"] = packet["brief"]["acceptance"]
                    stored_intent["_ruling_packet"] = "[Assistant lane ruling request]\n" + json.dumps(packet, ensure_ascii=True)
                spec = str((work_item or {}).get("spec_id") or "")
                if action == "session_close":
                    from store import effective_assignment
                    spec = str(effective_assignment(_seat_conn(conn, target) or {}) or "")
                conn.execute(
                    "INSERT INTO v2_assistant_lane_rulings (ruling_request_id,request_key,action,intent_digest,intent_json,"
                    "requester_stream_id,requester_generation,authority_stream_id,authority_generation,target_stream_id,"
                    "target_generation,linked_from,created_at,deadline,state,covered,work_item) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (request_id, key, action, intent_digest, _canonical(stored_intent), requester,
                     requester_generation, binding["stream_id"], binding["generation"], target,
                     target_generation, prior_link or None, now, now + self.sla_s,
                     "bypassed" if action == "question" and binding["state"] in {"disabled", "unconfigured"} else "pending", int(covered), spec),
                )
                if action == "question" and binding["state"] in {"disabled", "unconfigured"}:
                    conn.execute("UPDATE v2_assistant_lane_rulings SET reason='bypassed' WHERE ruling_request_id=?", (request_id,))
                    self._audit_conn(conn, request_id, "bypassed", requester, requester_generation)
                self._audit_conn(conn, request_id, "request", requester, requester_generation, action)
                return dict(conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=?", (request_id,)
                ).fetchone())
        async with self._authority_lock:
            binding = await self.request_binding(action)
            if action == "advice" and binding["state"] == "disabled":
                raise ValueError("assistant_authority_disabled")
            if binding["state"] == "disabled" or (not covered and binding["state"] in {"unconfigured", "same_primary"}):
                existing = await self.store.submit(lambda conn: conn.execute(
                    "SELECT 1 FROM v2_assistant_lane_rulings WHERE request_key=?", (key,)).fetchone())
                if existing is None and action != "question":
                    return {"state": "bypassed"}
            if covered and binding["state"] in {"unconfigured", "same_primary"}:
                binding = {**binding, "stream_id": "", "generation": ""}
            request = await self.store.submit(op)
            if request.get("ruling_request_id") == request_id:
                self._wake.set()
            request["_binding_state"] = binding["state"]
            return request

    async def _fetch(self, request_id: str) -> dict[str, Any] | None:
        from store_host_transfer import effective_ruling
        return await self.store.submit(lambda conn: effective_ruling(conn, conn.execute(
            "SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=?", (request_id,)
        ).fetchone()))

    async def latest_for_target(self, target_stream_id: str) -> dict[str, Any] | None:
        row = await self.store.submit(lambda conn: effective_ruling(conn, conn.execute(
            "SELECT * FROM v2_assistant_lane_rulings WHERE target_stream_id=? "
            "ORDER BY created_at DESC LIMIT 1", (target_stream_id,),
        ).fetchone()))
        if row is None:
            return None
        question_id = json.loads(row["intent_json"]).get("envelope", {}).get("question_id") if row["action"] == "question" else None
        held = await self.store.submit(lambda conn: [dict(r) for r in conn.execute(
            "SELECT ruling_request_id,state,intent_json FROM v2_assistant_lane_rulings WHERE action='question' AND requester_stream_id=? AND state IN ('pending','approved','unruled_disabled','bypassed') ORDER BY created_at DESC", (target_stream_id,))])
        return {"ruling_request_id": row["ruling_request_id"], "action": row["action"],
                "held_questions": [{"ruling_request_id": q["ruling_request_id"], "state": q["state"],
                                    "question_id": json.loads(q["intent_json"])["envelope"]["question_id"]} for q in held],
                **({"question_id": question_id} if question_id else {}),
                "state": row["state"], "ruling": row["ruling"], "reason": row["reason"],
                "authority_stream_id": row["authority_stream_id"],
                "authority_generation": row["authority_generation"],
                "target_generation": row["target_generation"],
                "created_at": row["created_at"], "deadline": row["deadline"],
                "outcome": json.loads(row["outcome_json"]) if row["outcome_json"] else None}

    async def await_spawn(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        request_id = str(msg.get("spawn_request_id") or "")
        stream_id = str(msg.get("stream_id") or msg.get("to_stream_id") or "")
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            if request_id:
                found = conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE action='spawn' "
                    "AND json_extract(intent_json,'$.request_id')=? ORDER BY created_at DESC LIMIT 1",
                    (request_id,),
                ).fetchone()
            elif stream_id:
                found = conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE action='spawn' "
                    "AND target_stream_id=? ORDER BY created_at DESC LIMIT 1",
                    (stream_id,),
                ).fetchone()
            else:
                return None
            return _row(found)
        row = await self.store.submit(op)
        if row is None or row["state"] == "done":
            return None
        from commissioner_capacity import refusal_readback
        return {"type": "await_spawn.ok", "ok": row["state"] not in {"denied", "revised", "release_blocked"},
                "state": "pending_ruling" if row["state"] == "pending" else row["state"],
                "ruling_request_id": row["ruling_request_id"], "stream_id": row["target_stream_id"],
                "spawn_request_id": json.loads(row["intent_json"]).get("request_id"),
                "reason": row["reason"], **refusal_readback(row)}

    async def _enqueue_notice(self, request: dict[str, Any]) -> None:
        rid = request["ruling_request_id"]
        if not request.get("authority_stream_id") or await self.advisor_sessions.owns(request):
            return
        if request.get("covered"):
            if not request.get("authority_stream_id") or not request.get("authority_generation"):
                return
            notice_id = f"assistant-lane-ruling:{rid}:{request['authority_generation']}"
            body = json.loads(request["intent_json"])["_ruling_packet"]
            await self.store.enqueue_outbound_notice(
                notice_id=notice_id, kind="assistant_lane_ruling_request", dedupe_key=notice_id,
                recipient_stream_id=request["authority_stream_id"], tell_id=notice_id,
                source_stream_id=request["requester_stream_id"], body=body,
                metadata={"authority_generation": request["authority_generation"], "ruling_request_id": rid})
            return
        # The ruling intent is immutable. Its notice already owns the original
        # body/source and delivery history; transfer projects only undelivered
        # recipient custody. Rebuilding from an effective ruling would rewrite
        # that provenance or replay a delivered request.
        if await self.store.submit(lambda c: c.execute(
                "SELECT 1 FROM v2_outbound_notices WHERE notice_id IN (?,?)",
                ("assistant-lane-ruling:" + rid,
                 f"assistant-lane-ruling:{rid}:{request['authority_generation']}")).fetchone() is not None):
            return
        body = self.packet(request)
        await self.store.enqueue_outbound_notice(
            notice_id="assistant-lane-ruling:" + rid, kind="assistant_lane_ruling_request",
            dedupe_key="assistant-lane-ruling:" + rid, recipient_stream_id=request["authority_stream_id"],
            tell_id="assistant-lane-ruling:" + rid, source_stream_id=request["requester_stream_id"],
            body=body, metadata={"authority_generation": request["authority_generation"],
                                 "ruling_request_id": rid},
        )

    def _enqueue_overdue_notice_conn(self, conn: sqlite3.Connection, rid: str, now: float, role: str) -> None:
        with conn:
            if (notice := _overdue_notice_conn(conn, rid, now, role)) is not None:
                coalesce_notice_conn(conn, notice, None)

    async def _overdue_unchanged(self, rid: str, now: float) -> bool:
        """Would either overdue writer change a row? Only a proven no for both skips them."""
        def read(conn: sqlite3.Connection) -> bool:
            # Without a report this kind takes coalesce's plain insertion path.
            return all(notice is None or outbound_notice_unchanged_conn(conn, **notice)
                       for notice in (_overdue_notice_conn(conn, rid, now, role)
                                      for role in ("authority", "requester")))
        try:
            return await self.store.read_feature(read)
        except Exception:
            return False

    @staticmethod
    def packet(request: dict[str, Any]) -> str:
        intent = json.loads(request["intent_json"])
        if request.get("covered"):
            return intent["_ruling_packet"]
        fields = {key: intent.get(key) for key in ("objective", "provider", "model", "effort", "spec_id", "role", "budget", "eta", "_ruling_report")
                  if intent.get(key) is not None}
        if request["action"] == "spawn":
            fields["acceptance"] = _acceptance_brief(intent)
        if intent.get("initial_prompt"):
            fields["brief_excerpt"] = str(intent["initial_prompt"])[:1600]
        return "[Assistant lane ruling request]\n" + _canonical({
            "ruling_request_id": request["ruling_request_id"], "action": request["action"],
            "target": request["target_stream_id"], "brief": fields,
            "deadline": request["deadline"], "intent_digest": request["intent_digest"],
        })

    async def ruling(self, msg: dict[str, Any], *, actor_stream_id: str, actor_generation: str) -> dict[str, Any]:
        rid = str(msg.get("ruling_request_id") or "")
        ruling = str(msg.get("ruling") or "")
        reason = str(msg.get("reason") or "").strip()
        conditions = str(msg.get("conditions") or "").strip()
        key = str(msg.get("request_id") or "")
        if not rid or not key or ruling not in {"approve", "revise", "deny"}:
            raise ValueError("assistant_ruling_payload_invalid")
        if ruling in {"revise", "deny"} and not reason:
            raise ValueError("assistant_ruling_reason_required")
        if len(reason) > 1000 or len(conditions) > 2000:
            raise ValueError("assistant_ruling_text_too_long")
        digest = _digest({"ruling": ruling, "reason": reason, "conditions": conditions})
        now = time.time()
        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            with conn:
                request = effective_ruling(conn, conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=?", (rid,)
                ).fetchone())
                if request is None:
                    raise ValueError("assistant_ruling_unknown_request")
                if request["action"] == "advice":
                    raise ValueError("assistant_ruling_advice_requires_answer")
                from store_host_transfer import require_active
                require_active(conn, actor_stream_id, actor_generation)
                if (actor_stream_id, actor_generation) != (
                    request["authority_stream_id"], request["authority_generation"],
                ):
                    raise ValueError("assistant_ruling_authority_unverified")
                advisor = _seat_conn(conn, actor_stream_id)
                if (advisor is None or advisor.get("status") != "open"
                        or advisor.get("session_generation") != actor_generation):
                    raise ValueError("assistant_ruling_authority_unavailable")
                intent = json.loads(request["intent_json"])
                if (_question_digest(intent) if request["action"] == "question" else (_commission_digest(intent) if request.get("covered") else _digest(intent))) != request["intent_digest"]:
                    raise ValueError("assistant_ruling_intent_corrupt")
                if request["ruling_key"]:
                    if request["ruling_key"] == key and request["ruling_digest"] == digest:
                        return {**request, "duplicate": True}
                    raise ValueError("assistant_ruling_conflict")
                if request["state"] != "pending" or (not request.get("covered") and now >= request["deadline"]):
                    raise ValueError("assistant_ruling_stale")
                if request["target_generation"] and (not request.get("covered") or ruling == "approve"):
                    target = _seat_conn(conn, request["target_stream_id"])
                    if target is None or target.get("session_generation") != request["target_generation"]:
                        raise ValueError("assistant_ruling_target_generation_changed")
                new_state = {"approve": "approved", "revise": "revised", "deny": "denied"}[ruling]
                conn.execute(
                    "UPDATE v2_assistant_lane_rulings SET state=?,ruling=?,reason=?,conditions=?,ruling_key=?,ruling_digest=? "
                    "WHERE ruling_request_id=? AND state='pending'",
                    (new_state, ruling, reason, conditions, key, digest, rid),
                )
                self._audit_conn(conn, rid, "ruling", actor_stream_id, actor_generation, ruling)
                saved = conn.execute("SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=?",
                                     (rid,)).fetchone()
                return effective_ruling(conn, saved) if request["action"] == "spawn" else dict(saved)
        try:
            async with self._authority_lock:
                row = await self._fetch(rid)
                if row is not None and row.get("covered") and not await self.advisor_sessions.owns(row):
                    binding = await self.binding()
                    if (actor_stream_id, actor_generation) != (binding["stream_id"], binding["generation"]):
                        raise ValueError("assistant_ruling_authority_unverified")
                request = await self.store.submit(op)
        except ValueError as exc:
            await self._audit(rid, "refused", actor_stream_id, actor_generation, str(exc))
            raise
        if not request.get("duplicate"):
            self._wake.set()
        if request["state"] == "approved":
            await self._release(request)
        elif request["state"] in {"revised", "denied"} and not request.get("duplicate"):
            await self._result_notice(request)
        latest = await self._fetch(rid)
        return {"type": "assistant.ruling.ok", "ruling_request_id": rid,
                "state": latest["state"], "duplicate": bool(request.get("duplicate")),
                "outcome": json.loads(latest["outcome_json"]) if latest.get("outcome_json") else None}

    @staticmethod
    def _result_body(request):
        rid = request["ruling_request_id"]
        return "[Assistant lane ruling] " + _canonical({
                "ruling_request_id": rid, "action": request["action"],
                "target": request["target_stream_id"], "ruling": request["ruling"],
                "state": request["state"], "reason": request["reason"],
                "conditions": request["conditions"],
                "outcome": _compact_outcome(json.loads(request["outcome_json"])) if request.get("outcome_json") else None,
                "detail_ref": {"table": "v2_assistant_lane_rulings", "ruling_request_id": rid},
            })

    async def _result_notice(self, request: dict[str, Any]) -> None:
        composite = getattr(self.server, "assistant_composite", None)
        digest = getattr(composite, "front_desk_digest", None)
        if (digest is not None and digest.matches(request["requester_stream_id"])
                and request["state"] == "done" and request["action"] == "spawn"
                and not request.get("conditions")):
            return
        rid = request["ruling_request_id"]
        body = self._result_body(request)
        notice_id = "assistant-lane-ruling-result:" + rid
        if request["action"] in {"spawn", "session_close"} and request.get("ruling") == "approve":
            previous = await self.store.submit(lambda conn: conn.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id=?", (notice_id,)).fetchone())
            if previous is not None and previous[0] != body:
                notice_id += ":" + hashlib.sha256(body.encode()).hexdigest()
        await self.store.enqueue_outbound_notice(
            notice_id=notice_id, kind="assistant_lane_ruling_result", dedupe_key=notice_id,
            recipient_stream_id=request["requester_stream_id"], tell_id=notice_id,
            source_stream_id=request["authority_stream_id"], body=body,
            metadata={"authority_generation": request["requester_generation"]},
        )

    async def _expire(self, rid: str, reason: str) -> None:
        now = time.time()
        def op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            with conn:
                conn.execute(
                    "UPDATE v2_assistant_lane_rulings SET state='unruled',reason=? "
                    "WHERE ruling_request_id=? AND state='pending' AND covered=0", (reason, rid),
                )
                if conn.execute("SELECT changes()").fetchone()[0]:
                    actor = conn.execute("SELECT authority_stream_id,authority_generation FROM "
                                         "v2_assistant_lane_rulings WHERE ruling_request_id=?", (rid,)).fetchone()
                    self._audit_conn(conn, rid, "timeout", actor[0], actor[1], reason)
                return effective_ruling(conn, conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id=?", (rid,)
                ).fetchone())
        request = await self.store.submit(op)
        if request and request["state"] == "unruled":
            await self._release(request)
            await self._notify_unruled(request)

    @staticmethod
    def _unruled_outcome(request: dict[str, Any]) -> str | None:
        """What became of an unruled request, from its persisted release state.

        None while the release is not final. ``admitted`` means the release was
        accepted, not that a spawned seat is ready.
        """
        state = request["state"]
        if state == "done":
            return "admitted unruled"
        if state in {"release_blocked", "approved_but_not_closed"}:
            try:
                outcome = json.loads(request.get("outcome_json") or "{}")
            except ValueError:
                outcome = {}
            outcome = outcome if isinstance(outcome, dict) else {}
            code = outcome.get("error_code")
            if not code and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(outcome.get("error") or "")):
                code = outcome["error"]  # fence refusals persist their code as the error itself
            code = re.sub(r"[^A-Za-z0-9_.-]", "", str(code or "release_failed"))[:80] or "release_failed"
            return f"not released, blocked ({code})"
        return None

    async def _mirror_unruled(self, request: dict[str, Any], outcome: str) -> None:
        if request.get("mirror_sent"):
            return
        composite = self._composite()
        if composite is None or not composite.enabled:
            return
        rid = request["ruling_request_id"]
        line = (f"Astra unavailable; {outcome}: {request['action']} "
                f"{request['target_stream_id']} ({rid}; {request.get('reason') or 'deadline'}).")
        # ISO like every other composite row: the preview contract rejects a numeric timestamp.
        now = time.time()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z"
        event = {"stream_id": composite.config.stream_id, "provider": "composite",
                 "kind": "ASSIST_TEXT", "text": line, "publish_kind": "status",
                 "timestamp": stamp, "attachments": [],
                 "raw": {"assistant_composite": True, "ruling_request_id": rid}}
        event_id = await self.store.append_session_event(
            composite.config.stream_id, event, identity="ruling-unruled:" + rid, limit=100,
        )
        inserted = event_id is not None
        if event_id is None:
            previous = await self.store.submit(lambda conn: self.store.first_session_event_by_identity_conn(
                conn, composite.config.stream_id, "ruling-unruled:" + rid))
            if previous is None:
                raise ValueError("assistant_ruling_mirror_receipt_missing")
            event_id = int(previous["event_id"])
            event = json.loads(previous["event_json"])
        if inserted:
            composite._advance_summary({**event, "daemon_seq": event_id})
        if self.server.broadcast is not None:
            await self.server.broadcast({"type": "chat.event", "event": {**event, "daemon_seq": event_id}})
        def mark_mirrored(conn: sqlite3.Connection) -> None:
            with conn:
                conn.execute("UPDATE v2_assistant_lane_rulings SET mirror_sent=1 WHERE ruling_request_id=?", (rid,))
        await self.store.submit(mark_mirrored)

    async def _notify_unruled(self, request: dict[str, Any]) -> None:
        """Report an unruled request once its release outcome is persisted.

        A timeout (deadline) tells only the requesting seat; an unavailable or
        disabled authority still mirrors to the operator composite surface.
        Both state what the release did: admitted, or blocked with its code.
        """
        current = await self._fetch(request["ruling_request_id"])
        if current is None:
            return
        outcome = self._unruled_outcome(current)
        if outcome is None:
            return  # release still in progress or deferred; a later tick reports it
        if str(current.get("reason") or "") == "deadline":
            await self._notice_requester_unruled(current, outcome)
        else:
            await self._mirror_unruled(current, outcome)

    @staticmethod
    def _authority_loss_evidence(seat: dict[str, Any] | None) -> str | None:
        """Proof that the bound authority seat is gone, or None when unknown.

        A seat that is open with no recorded pane death (as right after a
        daemon start, before liveness is reconciled) is not treated as lost.
        """
        if seat is None:
            return "seat_unknown"
        if seat.get("status") != "open":
            return "seat_closed"
        if seat.get("pane_status") == "pane_dead" or seat.get("presumed_dead_at"):
            return "pane_dead"
        return None

    async def _check_authority_loss(self) -> None:
        """Expire pending rulings and tell the desk once on authority loss.

        Reads the liveness the reconciler already recorded; it runs with no
        request pending. It never rebinds; pending requests use the same
        unavailable-authority expiry as new requests. One notice per continuous
        loss of one (stream, generation); a verified recovery or a rebind
        rearms it. The record is durable, so a daemon restart does not repeat it.
        """
        composite = self._composite()
        if composite is None or not composite.enabled or not composite.config.direct_primary:
            return
        try:
            binding = await self.binding()
        except ValueError:
            return
        if binding["state"] == "sessions":
            return
        raw = await self.store.get(_AUTHORITY_LOSS_KEY)
        try:
            told = json.loads(raw) if raw else {}
        except ValueError:
            told = {}
        if binding["state"] in {"unconfigured", "same_primary"}:
            state = binding["state"]
            if told.get("open") and told.get("state") == state:
                return
            epoch = int(told.get("epoch") or 0) + 1
            notice_id = f"assistant-authority-lost:{state}:{epoch}"
            notice = dict(notice_id=notice_id, kind="assistant_lane_ruling_result", dedupe_key=notice_id,
                recipient_stream_id=composite.config.direct_primary_stream_id, tell_id=notice_id,
                source_stream_id="", episode_id=None, created_at=None,
                body="[Assistant lane ruling] " + _canonical({"event": "authority_unconfigured", "state": state}),
                metadata={"authority_generation": composite.config.direct_primary_generation})
            record = _canonical({"state": state, "epoch": epoch, "open": True})
            def unconfigured(conn):
                with conn:
                    coalesce_notice_conn(conn, notice, None)
                    conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (_AUTHORITY_LOSS_KEY, record))
            await self.store.submit(unconfigured)
            return
        if binding["state"] != "unavailable":
            if getattr(self.server, "authority_restore", None):
                await self.server.authority_restore.recovered()
            if told.get("open"):
                await self.store.put(_AUTHORITY_LOSS_KEY, _canonical({**told, "open": False}))
            return
        stream_id, generation = binding["stream_id"], binding["generation"]
        host, _, name = stream_id.partition(":")
        seat = await self.store.fetch_session(host, name)
        evidence = self._authority_loss_evidence(seat)
        if evidence is None:
            restore = getattr(self.server, "authority_restore", None)
            if restore:
                restore.clear_loss()
            return
        restore = getattr(self.server, "authority_restore", None)
        if restore:
            await restore.observe(stream_id, generation, evidence, seat)
            if not await restore.primary():
                return
            if seat is None and not generation:
                shape = await restore.shape()
                if shape and shape.get('stream_id') == stream_id:
                    generation = shape.get('generation') or ''
        pending = await self.store.submit(lambda conn: [row[0] for row in conn.execute(
            "SELECT ruling_request_id FROM v2_assistant_lane_rulings "
            "WHERE state='pending' AND authority_stream_id=? AND authority_generation=?",
            (stream_id, generation),
        )])
        for request_id in pending:
            await self._expire(request_id, "authority_unavailable")
        if told.get("open") and told.get("stream_id") == stream_id and told.get("generation") == generation:
            return
        epoch = int(told.get("epoch") or 0) + 1
        notice_id = f"assistant-authority-lost:{stream_id}:{generation or '-'}:{epoch}"
        notice = dict(
            notice_id=notice_id, kind="assistant_lane_ruling_result", dedupe_key=notice_id,
            recipient_stream_id=composite.config.direct_primary_stream_id,
            tell_id=notice_id, source_stream_id=stream_id, episode_id=None, created_at=None,
            body="[Assistant lane ruling] " + _canonical({
                "event": "authority_unavailable", "authority": stream_id, "generation": generation,
                "evidence": evidence,
                "effect": "covered new work remains pending; other lane actions may release unruled",
                "restore": await restore.status() if restore else {"state": "disabled", "episode_id": None, "next_attempt_at": None},
            }),
            metadata={"authority_generation": composite.config.direct_primary_generation},
        )
        record = _canonical({"stream_id": stream_id, "generation": generation, "epoch": epoch, "open": True})
        def op(conn: sqlite3.Connection) -> None:
            # One transaction: a crash cannot leave the notice without its epoch,
            # which would make the next loss reuse this notice id and be deduped.
            with conn:
                coalesce_notice_conn(conn, notice, None)
                conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (_AUTHORITY_LOSS_KEY, record))
        await self.store.submit(op)

    async def _notice_requester_unruled(self, request: dict[str, Any], outcome: str) -> None:
        """Deliver a deadline-passed notice to the requesting seat only.

        The operator chat is deliberately not mirrored: a quietly-missed SLA is
        the requester's lane concern, not an operator-facing status line.
        """
        if request.get("mirror_sent"):
            return
        rid = request["ruling_request_id"]
        minutes = max(1, int(round(self.sla_s / 60.0)))
        body = ("[Assistant lane ruling] "
                f"Ruling deadline passed (no answer in {minutes} min); {outcome}: "
                f"{request['action']} {request['target_stream_id']} ({rid}).")
        await self.store.enqueue_outbound_notice(
            notice_id="assistant-lane-ruling-unruled:" + rid,
            kind="assistant_lane_ruling_result", dedupe_key="assistant-lane-ruling-unruled:" + rid,
            recipient_stream_id=request["requester_stream_id"],
            tell_id="assistant-lane-ruling-unruled:" + rid,
            source_stream_id=request["authority_stream_id"],
            body=body, metadata={"authority_generation": request["requester_generation"],
                                 "ruling_request_id": rid},
        )
        def mark(conn: sqlite3.Connection) -> None:
            with conn:
                conn.execute("UPDATE v2_assistant_lane_rulings SET mirror_sent=1 WHERE ruling_request_id=?", (rid,))
        await self.store.submit(mark)

    @staticmethod
    def _attendance_blocked(request):
        return (request["action"] == "session_close" and request["state"] == "approved_but_not_closed"
                and request.get("ruling") == "approve"
                and json.loads(request.get("outcome_json") or "{}").get("error_code") == "work_last_owner")

    async def _release(self, request: dict[str, Any], *, lifecycle_locked: bool = False,
                       retry_approved: bool = False) -> None:
        if request["action"] == "advice":
            return
        # A question must be published while its producer is still the current
        # open generation. Handoff/close hold this same lock across question
        # transfer and retirement. Take it before the release lock: an immediate
        # bypass already holds it in prompt.ask, so reversing the order deadlocks.
        lifecycle = nullcontext()
        if request["action"] == "question" and not lifecycle_locked:
            sessions = self.server.sessions
            lock_factory = getattr(sessions, "_lifecycle_lock", None)
            producer = str(request["requester_stream_id"])
            if callable(lock_factory) and ":" in producer:
                lifecycle = lock_factory(*producer.split(":", 1))
        # One order with alias input and binding writers: FD effect gate, then
        # lifecycle. An immediate bypass already holds lifecycle inside its
        # requester's own live call, so it takes no gate.
        fd_fence = self.server.sessions.assistant.front_desk_mode and not lifecycle_locked
        gate = self.store.front_desk_fence() if fd_fence else nullcontext()
        async with gate, lifecycle:
            await self._release_serial(request, fd_fence=fd_fence, retry_approved=retry_approved)

    async def _release_serial(self, request: dict[str, Any], *, fd_fence: bool = False,
                              retry_approved: bool = False) -> None:
        rid = request["ruling_request_id"]
        lock = self._release_locks.setdefault(rid, asyncio.Lock())
        async with lock:
            current = await self._fetch(rid)
            blocked_spawn = (current and current["action"] == "spawn" and current["state"] == "release_blocked")
            if (retry_approved and current and current.get("ruling") == "approve"
                    and (blocked_spawn or self._attendance_blocked(current))):
                if blocked_spawn:
                    if _spawn_intent(current, request) is None:
                        return
                    if request.get("_decision") and json.loads(current["outcome_json"] or "{}").get("error_code") != "wip_cap_exceeded":
                        raise ValueError("wip_override_not_blocked")
                # Caller matched the original identity, target generation and intent.
                # Serialize re-arm with release so a replay cannot overwrite success.
                def rearm(conn):
                    with conn:
                        return conn.execute("UPDATE v2_assistant_lane_rulings SET state='approved' "
                                            "WHERE ruling_request_id=? AND action=? AND state=? AND ruling='approve' "
                                            "AND outcome_json IS ? AND intent_json IS ? AND intent_digest IS ?",
                                            (rid, current["action"], current["state"], current["outcome_json"],
                                             current["intent_json"], current["intent_digest"])).rowcount
                if not await self.store.submit(rearm):
                    return
                current = await self._fetch(rid)
            if current is None or current["state"] not in {"approved", "unruled", "unruled_disabled", "bypassed"}:
                return
            if current.get("covered") and current["state"] == "unruled":
                return
            intent = (_spawn_intent(current, request) if request["action"] == "spawn" and request["covered"]
                      else json.loads(current["intent_json"]))
            if intent is None:
                await self._mark(rid, "release_blocked", {"error_code": "assistant_ruling_intent_corrupt"})
                return
            intent.pop("_ruling_packet", None)
            original = current.get('_original_custody', {})
            for key in ('parent_stream_id','handoff_from_stream_id','from_stream_id'):
                for who in ('requester','target'):
                    if intent.get(key) and intent[key] == original.get(who, {}).get('stream_id'):
                        intent[key] = current[who + '_stream_id']
            intent["_auth_context"] = {
                "token_verified": True, "stream_id": current["requester_stream_id"],
                "session_generation": current["requester_generation"],
                # The assignment was checked when this request was admitted.
                "ruled_release": True,
            }
            if blocked_spawn and request.get("_decision") and current["state"] == "approved" and current["ruling"] == "approve":
                intent["_auth_context"]["wip_decision"] = request["_decision"]
            # Under fd_fence no binding change commits between this check and
            # the effect.
            if fd_fence and await self._fd_requester_superseded(rid, current):
                return
            requester_host, _, requester_name = current["requester_stream_id"].partition(":")
            requester = await self.store.fetch_session(requester_host, requester_name)
            if requester is None or requester.get("status") != "open" or requester.get("session_generation") != current["requester_generation"]:
                await self._mark(rid, "release_blocked", {"error": "requester_generation_changed"})
                return
            try:
                if current["action"] == "question":
                    asker = intent.pop("_auth_context", None)
                    # Ruling recovery starts alongside the notification store.
                    await self.server.notify._await_ready()
                    result = await self.server.notify._prompt_publish(
                        intent, request_id=f"ruled-question:{rid}", released_for=asker)
                    if result.get("type") != "prompt.ask.ok":
                        await self._mark(rid, "release_blocked", result)
                        return
                elif current["action"] == "spawn":
                    if intent.get("objective_source") == "derived":
                        intent = {**intent}
                        intent.pop("objective", None)
                    result = await self.server.spawnctl.spawn(intent, self.server.local_host)
                    if result.get("type") != "spawn.ok":
                        await self._mark(rid, "release_blocked", result)
                        return
                    stream_id = str(result.get("stream_id") or current["target_stream_id"])
                    host, _, name = stream_id.partition(":")
                    seat = await self.store.fetch_session(host, name)
                    if seat and seat.get("session_generation"):
                        await self._record_ownership(current, stream_id, seat["session_generation"])
                elif current["action"] == "send":
                    target_host, _, target_name = current["target_stream_id"].partition(":")
                    target = await self.store.fetch_session(target_host, target_name)
                    if not target or target.get("status") != "open" or target.get("session_generation") != current["target_generation"]:
                        await self._mark(rid, "release_blocked", {"error": "target_generation_changed"})
                        return
                    request_id = f"ruled-send:{rid}"
                    receipt = await self.store.get_send_receipt(current["target_stream_id"], request_id, include_submission_identity=True)
                    if receipt is None:
                        message = {"to_stream_id": current["target_stream_id"], "text": intent["body"],
                                   "attachments": intent["attachments"], "inbox": intent["inbox"],
                                   "msg_id": intent["msg_id"], "from_stream_id": intent["from_stream_id"],
                                   "request_id": request_id, "_auth_context": intent["_auth_context"],
                                   **{k: intent[k] for k in ("home_message_id", "thread_id") if k in intent}}
                        await self.server._send_to_resolved_session(message, target_host, target_name,
                                                                    current["target_stream_id"], None)
                        receipt = await self.store.get_send_receipt(current["target_stream_id"], request_id, include_submission_identity=True)
                    if receipt is None:
                        await self._mark(rid, "release_blocked", {"error": "send_receipt_missing", "request_id": request_id})
                        return
                    outcome = {"type": "send.result", "delivery": receipt.get("delivery"),
                               "receipt_id": receipt.get("receipt_id"), "request_id": request_id}
                    command = f"agent-orch send-receipt {current['target_stream_id']} {request_id}"
                    if receipt.get("delivery") == "landed":
                        await self._mark(rid, "done", outcome)
                    elif receipt.get("delivery") == "not_landed":
                        await self._mark(rid, "release_blocked", {**outcome, "error": "send_not_landed", "reconcile": command})
                    else:
                        from datetime import datetime
                        created = datetime.fromisoformat(str(receipt["first_created_at"]).replace("Z", "+00:00")).timestamp()
                        if time.time() - created >= self.sla_s:
                            await self._mark(rid, "release_blocked", {**outcome, "error": "delivery_unproven", "reconcile": command})
                            notice_id = f"assistant-lane-ruling-unproven:{rid}"
                            await self.store.enqueue_outbound_notice(notice_id=notice_id, kind="assistant_lane_ruling_result",
                                dedupe_key=notice_id, recipient_stream_id=current["requester_stream_id"], tell_id=notice_id,
                                source_stream_id=current["authority_stream_id"], body=f"Delivery unproven; reconcile with {command}",
                                metadata={"authority_generation": current["requester_generation"]})
                        elif current.get("outcome_json") != _canonical(outcome):
                            await self._mark(rid, "approved", outcome)
                    return
                elif current["action"] == "session_close":
                    target_host, _, target_name = current["target_stream_id"].partition(":")
                    target = await self.store.fetch_session(target_host, target_name)
                    admitted = original.get('target', {'stream_id': current['target_stream_id'],
                                                       'generation': current['target_generation']})
                    expected = current["target_generation"]
                    if (intent.get("expected_generation", admitted['generation']) != admitted['generation'] or target is None
                            or target.get("session_generation") != expected):
                        await self._mark(rid, "approved_but_not_closed", {"error": "target_generation_changed"})
                        return
                    # Project only this release invocation. Keep the durable
                    # original intent, digest and report provenance unchanged.
                    intent.update(host=target_host, session_name=target_name, expected_generation=expected)
                    intent["_ruling_release"] = self
                    result = await self.server._on_close(intent)
                    if result.get("type") == "close.deferred":
                        # Safe deferral is still actionable. The existing tick
                        # retries this state through all ordinary close fences.
                        if current.get("outcome_json") != _canonical(result):
                            await self._mark(rid, current["state"], result)
                        return
                    if result.get("type") not in {"close.ok", "close.already_closed"}:
                        await self._mark(rid, "approved_but_not_closed" if current["state"] == "approved" else "release_blocked", result)
                        return
                elif current["action"] in {"composite_admit", "composite_close"}:
                    intent["_ruling_release"] = self
                    result = await self._composite().operation(
                        intent, actor_stream_id=current["requester_stream_id"])
                else:  # pragma: no cover
                    raise ValueError("assistant_ruling_action_invalid")
            except Exception as exc:
                if getattr(exc, "code", "") in {"spawn_frozen", "authority_retired", "authority_prepared"}:
                    return
                if current["action"] == "spawn" and getattr(exc, "code", "") == "account_pool_busy":
                    return
                failed_state = ("approved_but_not_closed" if current["action"] in {"session_close", "composite_close"}
                                and current["state"] == "approved" else "release_blocked")
                await self._mark(rid, failed_state, {"error": str(exc)[:300],
                    "error_code": getattr(exc, "code", "release_failed"),
                    **getattr(exc, "extra", {}),
                    **({"retry_request_id": intent["request_id"]} if getattr(exc, "code", "") == "work_last_owner" else {})})
                return
            await self._mark(rid, "done", result)

    async def _record_ownership(self, request: dict[str, Any], stream_id: str, generation: str) -> None:
        def op(conn: sqlite3.Connection) -> None:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO v2_assistant_bart_lanes VALUES (?,?,?,?,?,?)",
                    (stream_id, generation, time.time(), request["requester_stream_id"],
                     request["requester_generation"], request["ruling_request_id"]),
                )
        await self.store.submit(op)

    async def _fd_requester_superseded(self, rid: str, current: dict[str, Any]) -> bool:
        """An unexecuted FD-requested ruling never executes under a successor FD.

        The intent stays immutable; it is closed as superseded and its one
        result notice reaches the current FD, which may file a new request.
        """
        if not self.server.sessions.assistant.front_desk_mode:
            return False
        requester = (current["requester_stream_id"], current["requester_generation"])
        effective = await self.store.lifecycle_authority_effective()
        principal = (effective.get("binding_stream_id"), effective.get("binding_generation"))
        if (not all(principal) or principal == requester or not effective.get("binding_available")
                or requester[0] not in await self.store.front_desk_aliases()):
            return False
        # The ordinary result notice is the single notice; claim-time
        # retargeting delivers it to the current front desk.
        await self._mark(rid, "release_blocked", {"error": "requester_superseded",
            "superseded_by": {"stream_id": principal[0], "generation": principal[1]},
            "next": "file a new request under the current front desk if still needed"})
        return True

    async def _mark(self, rid: str, state: str, outcome: dict[str, Any]) -> None:
        code = outcome.get("error_code")
        if state == "release_blocked" and code in {
            "account_pool_blocked", "account_pool_cap_reached", "account_pool_meter_unavailable",
        }:
            outcome = {**outcome, "error": code, "error_detail": outcome.get("error")}

        def op(conn: sqlite3.Connection) -> None:
            with conn:
                conn.execute(
                    "UPDATE v2_assistant_lane_rulings SET state=?,outcome_json=? WHERE ruling_request_id=? AND state IN ('approved','unruled','unruled_disabled','bypassed')",
                    (state, _canonical(outcome), rid),
                )
                actor = conn.execute("SELECT requester_stream_id,requester_generation FROM "
                                     "v2_assistant_lane_rulings WHERE ruling_request_id=?", (rid,)).fetchone()
                self._audit_conn(conn, rid, "release", actor[0], actor[1], state)
        await self.store.submit(op)
        if state in {"done", "release_blocked", "approved_but_not_closed"}:
            request = await self._fetch(rid)
            if request is not None:
                await self._result_notice(request)

    async def _disable_pending(self, *, include_covered: bool = True) -> list[dict[str, Any]]:
        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            with conn:
                eligible = "state='pending' AND action!='advice'" if include_covered else (
                    "state='pending' AND covered=0 AND NOT EXISTS (SELECT 1 FROM v2_advisor_sessions s "
                    "WHERE s.ruling_request_id=v2_assistant_lane_rulings.ruling_request_id AND s.ended_at IS NULL)")
                pending = list(conn.execute("SELECT ruling_request_id,authority_stream_id,authority_generation "
                                            "FROM v2_assistant_lane_rulings WHERE " + eligible))
                conn.execute("UPDATE v2_assistant_lane_rulings SET state='unruled_disabled',reason='authority_disabled' "
                             "WHERE " + eligible)
                for rid, stream_id, generation in pending:
                    self._audit_conn(conn, rid, "disabled", stream_id, generation)
                return [effective_ruling(conn, row) for row in conn.execute(
                    "SELECT * FROM v2_assistant_lane_rulings WHERE state='unruled_disabled'")]
        return await self.store.submit(op)

    async def _mark_unanswered(self, now: float | None = None, *, periodic: bool = False) -> None:
        composite = self._composite()
        if composite is None or not composite.enabled:
            return
        now = time.time() if now is None else now
        stream_id = composite.config.stream_id
        def write(conn, *, probe=False):
            with nullcontext() if probe else conn:
                if not self.store._strict_publication_state_conn(conn, stream_id)["enabled"]:
                    return []
                host, _, name = stream_id.partition(":")
                session = conn.execute("SELECT created_at FROM sessions WHERE host=? AND session_name=? "
                                       "AND status='open' AND provider='composite'", (host, name)).fetchone()
                if session is None:
                    return []
                from store_routing import pending_input
                from thread_home_route import exclude_open
                rows = conn.execute(
                    "SELECT r.* FROM v2_assistant_composite_routes r WHERE r.stream_id=? "
                    "AND r.routing_state='resolved' AND r.delivery_state='landed' "
                    "AND json_extract(r.route_json,'$.admission_mode')='direct_primary' "
                    "AND COALESCE(json_extract(r.route_json,'$.desk_dispatch'),0)=0 "
                    f"AND {pending_input(first=True)} {exclude_open(conn)}"
                    "AND json_extract(r.route_json,'$.unanswered_marker_recorded') IS NULL",
                    (stream_id,)).fetchall()
                inserted = []
                for row in rows:
                    payload = json.loads(row["route_json"] or "{}")
                    landed = landed_at(payload)
                    if landed is None or now - landed < UNANSWERED_AFTER_SECONDS:
                        continue
                    if probe:
                        return True
                    timestamp = datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z")
                    event = {"stream_id": stream_id, "provider": "composite", "kind": "ASSIST_TEXT",
                             "text": f"No reply from {composite.config.title} yet to this message.", "publish_kind": "unanswered",
                             "reply_to_message_id": row["input_identity"], "timestamp": timestamp,
                             "attachments": [], "raw": {"assistant_composite": True,
                             "dispatch_id": row["dispatch_id"], "publish_kind": "unanswered"}}
                    event_id = self.store._insert_session_event_conn(
                        conn, stream_id, session["created_at"], event, "dispatch-unanswered:" + row["dispatch_id"])
                    conn.execute("UPDATE v2_assistant_composite_routes SET route_json=json_set("
                                 "COALESCE(route_json,'{}'),'$.unanswered_marker_recorded',1) WHERE route_id=?",
                                 (row["route_id"],))
                    if event_id is not None:
                        inserted.append({**event, "daemon_seq": event_id})
                return inserted
        try:
            if periodic and not await self.store.read_feature(lambda conn: bool(write(conn, probe=True))):
                return
        except Exception:
            log.exception("assistant unanswered-marker probe failed; running the sweep")
        for event in await self.store.submit(write):
            composite._advance_summary(event)
            if self.server.broadcast is not None:
                try:
                    await self.server.broadcast({"type": "chat.event", "event": event})
                except Exception:
                    from ingest import report_broadcast_failure
                    await report_broadcast_failure(self.server.broadcast, [event], "unanswered")
                    raise

    def _retire_orphan_conn(self, conn, row):
        """Never execute work held before upgrade. Record the refusal and tell its requester together."""
        binding = self.binding_conn(conn)
        if binding["source"] == "none":
            return False  # No current desk from which to establish the installation's policy.
        intent = _spawn_intent(row) if row["action"] == "spawn" else {}
        if intent is None or not self._without_advisor_conn(conn, binding, row["action"], intent):
            return False
        rid = row["ruling_request_id"]
        reason = ("No advisor is set up." if row["action"] == "advice" else
                  "No advisor is set up. If the work is still needed, submit it with a new key.")
        with conn:
            changed = conn.execute("UPDATE v2_assistant_lane_rulings SET state='release_blocked',reason=? "
                                   "WHERE ruling_request_id=? AND state='pending' AND authority_stream_id=''",
                                   (reason, rid)).rowcount
            if changed:
                stream, generation = row["requester_stream_id"], row["requester_generation"]
                self._audit_conn(conn, rid, "release", stream, generation, "release_blocked")
                notice = "assistant-lane-ruling-result:" + rid
                coalesce_notice_conn(conn, dict(notice_id=notice, dedupe_key=notice, tell_id=notice,
                    kind="assistant_lane_ruling_result", recipient_stream_id=stream, source_stream_id="",
                    body=self._result_body({**row, "state": "release_blocked", "reason": reason}),
                    episode_id=None, created_at=None, metadata={"authority_generation": generation}))
        return True

    async def tick(self, *, periodic: bool = False) -> bool:
        advisor_pending = False
        try:
            advisor_pending = await self.advisor_sessions.tick(periodic=periodic)
        except Exception:
            log.exception("assistant advisor-session check failed; will retry")
        try:
            await (self._mark_unanswered(periodic=True) if periodic else self._mark_unanswered())
        except Exception:
            log.exception("assistant unanswered-marker check failed; will retry")
        try:
            await return_due(self._composite())
        except Exception:
            log.exception("thread lead return check failed; will retry")
        try:
            await self._check_authority_loss()
        except Exception:
            log.exception("assistant lane ruling authority-loss check failed; will retry")
        now = time.time()
        # The last clause re-reports an unruled request whose release is final but
        # whose outcome line was not written yet (a crash between the two).
        rows = await self.store.submit(lambda conn: [effective_ruling(conn, row) for row in conn.execute(
            "SELECT * FROM v2_assistant_lane_rulings WHERE state='pending' "
            "OR state IN ('approved','unruled','unruled_disabled','bypassed') "
            "OR (mirror_sent=0 AND ruling IS NULL AND reason IN (?,?,?) "
            "    AND action != 'question' AND state IN ('done','release_blocked','approved_but_not_closed'))",
            _UNRULED_REASONS,
        )])
        for row in rows:
            if row["state"] == "pending":
                if row.get("covered"):
                    if not row["authority_stream_id"] and await self.store.submit(
                            lambda conn: self._retire_orphan_conn(conn, row)):
                        continue
                    await self._enqueue_notice(row)
                    if row["deadline"] <= now:
                        rid = row["ruling_request_id"]
                        if not await self._overdue_unchanged(rid, now):
                            # A requester conflict must leave the authority reminder committed.
                            await self.store.submit(lambda conn: self._enqueue_overdue_notice_conn(conn, rid, now, "authority"))
                            await self.store.submit(lambda conn: self._enqueue_overdue_notice_conn(conn, rid, now, "requester"))
                elif row["deadline"] <= now:
                    await self._expire(row["ruling_request_id"], "deadline")
                else:
                    await self._enqueue_notice(row)
            else:
                await self._release(row)
                if row["action"] != "question" and row["ruling"] is None and row["reason"] in _UNRULED_REASONS:
                    await self._notify_unruled(row)
        return advisor_pending or bool(rows)

    def wake(self) -> None:
        """Run the next pass now. The regular check stays the safety net."""
        self._wake.set()

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name="assistant-lane-rulings", context=Context())

    async def start(self) -> None:
        self._ensure_worker()
        await self.tick()

    async def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
        await self.advisor_sessions.stop()

    async def _run(self) -> None:
        pending = True
        while True:
            try:
                async with asyncio.timeout(1.0 if pending else IDLE_CHECK_SECONDS):
                    await self._wake.wait()
            except TimeoutError:
                pass
            self._wake.clear()
            try:
                pending = await self.tick(periodic=True)
            except Exception:
                pending = True
                log.exception("assistant lane ruling reconciliation failed; will retry")
