"""Tag episodes and source-backed entries in the chat store."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import subprocess

import yaml

from retention import RetentionError, history_query as _history_query
from store_work_index import _state_conn, effective_membership_ids_conn
from _shared.spawn_profiles import SpawnProfileError, resolve_fresh_spawn
from _shared.specs_parser import load_frontmatter
from _shared.work_goals import EPIC_ID, LANE_ID

LEGACY_CUTOFF = "thread.legacy.cutoff"
HOME_DISCUSSIONS = "assistant.home.discussions"
PROTECTED_HOME = "assistant.home.protection"
SHARED_HOME_HISTORY = "assistant.home.shared_history"
APPEND_V2 = "thread.append.v2.enabled"
ASSET_WRITES = "thread.assets.writes"
EVOLUTION = "thread.evolution.writes"
LANE_OWNERSHIP = "thread.lane.ownership"
START_REQUIRE = "thread.start.require.mode"
PLANNER = "thread.new_idea.planner"
REQUIRED = "thread.tags.required"
KINDS = "thread.tags.kinds"
LEAD_PUBLISH_MODE = "thread.lead.publish.mode"
# Whether a marked Home message goes to its thread's lead. A write of observe or on names a ruling.
HOME_ROUTE = "thread.home.route.mode"
STATUS_ENFORCEMENT = "thread.status.enforcement.enabled"
# off, on, or the thread IDs of a trial.
CLOSE_CHECK = "thread.close.check"
CLOSE_NOTICE = "thread.close.notice"
ROLLING = "thread.review.rolling"
# One switch for the summary request, its reminder, saving and reading; then its length limit.
MESSAGE_SUMMARY = "message.summary.enabled"
MESSAGE_SUMMARY_MIN = "message.summary.min_characters"
# Turning this off drains frozen passes and restores compatibility for new input.
ENFORCE = "thread.first_reply_enforcement"
FILING = "thread.filing.enabled"
ROLLING_REQUIRES = (STATUS_ENFORCEMENT, CLOSE_CHECK, CLOSE_NOTICE)
DELIVERY_SHADOW = "thread.delivery.shadow.enabled"
LEAD_MODE = "thread.delivery.lead.mode"
REQUEST_DELIVERY = "thread.delivery.request.enabled"
SUBSCRIPTION_DELIVERY = "thread.delivery.subscriptions.enabled"
PARENT_REPORT_DELIVERY = "thread.delivery.parent_report.enabled"
SUBSCRIBER_TIMING = "thread.delivery.subscriber_timing.enabled"
HEARTBEAT_MODE = "heartbeat.mode"
HEARTBEAT_IDLE = "heartbeat.idle_minutes"
# Last timer self-report; passive is refused until a recent ping proves the loaded timer supports it.
HEARTBEAT_TIMER = "heartbeat.timer"
TIMER_PROOF_S = 900
PASSIVE_TIMER_VERSION = 2
# Built-in fleet checks: a key and its default interval. A new kind needs a reviewed handler in fleet_checks.py.
CHECK_KEYS = {"fleet": 300, "guidance": 86400}
CHECK_MODES = ("off", "observe", "on")
CHECK_INTERVAL_RANGE = (60, 86400)
CHECK_NOTICE_KINDS = ("fleet_gap", "fleet_check_fault")
CHECK_OFF_REASON = "fleet_check_off"
# Reasons that mean a notice was withdrawn before anything was sent; its items return to pending.
CHECK_WITHDRAWN = (CHECK_OFF_REASON, "fleet_gap_released")
CHECK_SETTINGS = {f"check.{key}.{field}": (key, field) for key in CHECK_KEYS for field in ("mode", "interval_s")}
DEFAULTS = {
    LEGACY_CUTOFF: "off",
    PROTECTED_HOME: "off",
    HOME_DISCUSSIONS: "off",
    SHARED_HOME_HISTORY: "off",
    APPEND_V2: "on",
    ASSET_WRITES: "off",
    EVOLUTION: "off",
    LANE_OWNERSHIP: "off",
    START_REQUIRE: "on",
    PLANNER: "claude/claude-fable-5-2/high",
    LEAD_PUBLISH_MODE: "reply", HOME_ROUTE: "off",
    STATUS_ENFORCEMENT: "on",
    CLOSE_CHECK: "on",
    CLOSE_NOTICE: "on",
    ROLLING: "off",
    REQUIRED: "on", KINDS: "goal,lane,management,idea,issue,general_question,thread", ENFORCE: "on", FILING: "on", DELIVERY_SHADOW: "on", REQUEST_DELIVERY: "on",
    LEAD_MODE: "on", SUBSCRIPTION_DELIVERY: "on", PARENT_REPORT_DELIVERY: "on", SUBSCRIBER_TIMING: "on",
    HEARTBEAT_MODE: "off", HEARTBEAT_IDLE: "60",
    MESSAGE_SUMMARY: "off", MESSAGE_SUMMARY_MIN: "400",
    **{name: "off" if field == "mode" else str(CHECK_KEYS[key]) for name, (key, field) in CHECK_SETTINGS.items()},
    "check.fleet.mode": "on",
}
# Managed desk copies, item reminders, parent reports and subscriber timing always use the
# rows. The keys stay readable; a stored off is not in effect and cannot be set again.
# Evolution stays off: governed lifecycle writes keep their own authority checks without it.
# The rest are fixed at their live values.
RETIRED = frozenset({SUBSCRIPTION_DELIVERY, PARENT_REPORT_DELIVERY, SUBSCRIBER_TIMING, EVOLUTION, REQUEST_DELIVERY,
                     REQUIRED, APPEND_V2, FILING, KINDS})
TAG_REQUIRED_CODE = "assistant_publish_tags_required"
KIND_NAME = re.compile(r"[^\x00-\x1f\x7f,:]+")
GENERIC_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
THREAD_ID = re.compile(r"thr-[0-9a-f]{32}")
REASON_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
QUESTION_KINDS = {"question", "answer"}
SUBJECT_KINDS = {"operator_message", "publication", "direct_message", "direct_reply", "tell", "spec_completion",
                 "ruling", "spec_change", "report", "notice", "delivery", "request"} | QUESTION_KINDS
SUBJECT_MATCH = "subject_kind=? AND subject_stream=? AND subject_id=?"
NONE = ("none", "")
# general_question is exclusively bare and cannot share a subject with other tags.
BARE_KINDS = frozenset({"management", "idea", "issue", "general_question"})
BARE_ONLY = frozenset({"general_question"})
GENERAL_QUESTION = ("general_question", "")
LANE_EVENT_TABLE = "v2_work_lane_events"
PUBLICATION_TABLE = "v2_assistant_composite_publications"
RECEIPT_TABLE = "v2_send_receipts"
ROUTE_TABLE = "v2_assistant_composite_routes"
RULING_TABLE = "v2_assistant_lane_rulings"
RULING_AUDIT_TABLE = "v2_assistant_lane_ruling_audit"
QUESTION_TABLE = "agent_questions"
COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
STAMP_TRAILER_FORMAT = (
    "%H%x00%ct%x00%(trailers:key=Memory-Request-Id,valueonly)"
    "%x00%(trailers:key=Memory-Spec-Change,valueonly,separator=%x1e)"
)

DDL = (
    """CREATE TABLE IF NOT EXISTS v2_thread_tags (
        id INTEGER PRIMARY KEY, subject_kind TEXT NOT NULL, subject_stream TEXT NOT NULL,
        subject_id TEXT NOT NULL, target_kind TEXT NOT NULL, target_id TEXT NOT NULL,
        origin TEXT NOT NULL, set_by TEXT NOT NULL, set_generation TEXT, set_at TEXT NOT NULL,
        retired_by TEXT, retired_generation TEXT, retired_at TEXT, none_reason TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_tags_subject
        ON v2_thread_tags(subject_kind,subject_stream,subject_id,id)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_thread_tags_live
        ON v2_thread_tags(subject_kind,subject_stream,subject_id,target_kind,target_id)
        WHERE retired_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS idx_thread_tags_target
        ON v2_thread_tags(target_kind,target_id,subject_kind,subject_stream,subject_id)
        WHERE retired_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS v2_thread_entries (
        subject_kind TEXT NOT NULL, subject_stream TEXT NOT NULL, subject_id TEXT NOT NULL,
        entry_kind TEXT NOT NULL, happened_at TEXT NOT NULL, author TEXT NOT NULL,
        opening_words TEXT NOT NULL, detail TEXT NOT NULL, pointer_json TEXT NOT NULL,
        source_missing INTEGER NOT NULL DEFAULT 0, written_at TEXT NOT NULL,
        PRIMARY KEY(subject_kind, subject_stream, subject_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_entries_time
        ON v2_thread_entries(happened_at DESC,subject_id,subject_kind,subject_stream)""",
    """CREATE INDEX IF NOT EXISTS idx_thread_entries_stream
        ON v2_thread_entries(subject_stream,happened_at DESC,subject_id)""",
    """CREATE TABLE IF NOT EXISTS v2_heartbeat_runs (
        id TEXT PRIMARY KEY, stream TEXT NOT NULL, outcome TEXT NOT NULL, happened_at REAL NOT NULL,
        received_at REAL NOT NULL, live_at REAL, payload_json TEXT NOT NULL, outage_json TEXT NOT NULL,
        written_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_heartbeat_last_live ON v2_heartbeat_runs(live_at DESC)
        WHERE live_at IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_heartbeat_recent ON v2_heartbeat_runs(received_at DESC)""",
    """CREATE TABLE IF NOT EXISTS v2_heartbeat_failures (
        id TEXT PRIMARY KEY, stream TEXT NOT NULL, first_at REAL NOT NULL, reason TEXT NOT NULL,
        version INTEGER NOT NULL, mail TEXT NOT NULL, written_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v2_fleet_check_state (
        key TEXT PRIMARY KEY, cursor TEXT, last_eval_at REAL, next_due_at REAL, outstanding_reason TEXT,
        fail_count INTEGER NOT NULL DEFAULT 0, backoff_until REAL, last_error TEXT, fault_notice_id TEXT,
        last_digest TEXT, last_mode TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS v2_fleet_check_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, pass_id TEXT NOT NULL, at REAL NOT NULL,
        mode TEXT NOT NULL, payload_json TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_fleet_check_evidence ON v2_fleet_check_evidence(key,id DESC)""",
    """CREATE TABLE IF NOT EXISTS v2_fleet_gap (
        lane_id TEXT NOT NULL, occurrence INTEGER NOT NULL, first_seen_at REAL NOT NULL, last_seen_at REAL NOT NULL,
        closed_at REAL, state TEXT NOT NULL, spec_seen_json TEXT NOT NULL, handled_json TEXT NOT NULL DEFAULT '{}',
        bound_stream_id TEXT, bound_generation TEXT, reason TEXT,
        PRIMARY KEY(lane_id,occurrence)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_fleet_gap_open ON v2_fleet_gap(lane_id) WHERE closed_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS v2_thread_filing_state (
        source TEXT NOT NULL, subject_stream TEXT NOT NULL DEFAULT '',
        subject_id TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL DEFAULT 0,
        happened_at TEXT, reply_state TEXT,
        PRIMARY KEY(source, subject_stream, subject_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_filing_waiting
        ON v2_thread_filing_state(subject_stream,subject_id) WHERE reply_state='waiting'""",
    """CREATE INDEX IF NOT EXISTS idx_thread_question_waiting
        ON v2_thread_filing_state(position) WHERE source='question_wait'""",
    f"CREATE INDEX IF NOT EXISTS idx_thread_route_position ON {ROUTE_TABLE}(event_id)",
    f"""CREATE INDEX IF NOT EXISTS idx_thread_ruling_verdict
        ON {RULING_AUDIT_TABLE}(ruling_request_id,id) WHERE event='ruling'""",
    """CREATE TABLE IF NOT EXISTS v2_thread_publication_refusals (
        id INTEGER PRIMARY KEY, refused_at TEXT NOT NULL, request_id TEXT NOT NULL,
        stream_id TEXT NOT NULL, actor_stream_id TEXT NOT NULL, actor_generation TEXT,
        dispatch_id TEXT, reason TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_publication_refusals_time
        ON v2_thread_publication_refusals(refused_at,id)""",
)


class PublicationTagsRequired(ValueError):
    def __init__(self, conn, *, unavailable=False):
        choices = ", ".join("--tag " + (kind if kind in BARE_KINDS else kind + ":<id>")
                            for kind in routing_kinds(conn, unavailable=unavailable))
        super().__init__(f"{TAG_REQUIRED_CODE}: use {choices} or --tag none --none-reason '<reason>'")


def initialize(conn):
    for statement in DDL:
        conn.execute(statement)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(v2_thread_tags)")}
    if "none_reason" not in columns:
        conn.execute("ALTER TABLE v2_thread_tags ADD COLUMN none_reason TEXT")


def timestamp(value=None):
    return (value or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(
        timespec="microseconds").replace("+00:00", "Z")


def record_publication_refusal(conn, *, publication_key, stream_id, actor_stream_id,
                               actor_generation, dispatch_id):
    conn.execute("""INSERT INTO v2_thread_publication_refusals
        (refused_at, request_id, stream_id, actor_stream_id, actor_generation, dispatch_id, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (timestamp(), publication_key, stream_id, actor_stream_id, actor_generation,
         dispatch_id or None, TAG_REQUIRED_CODE))


def instant(value):
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def setting_value(name, value):
    if not isinstance(name, str) or name not in DEFAULTS or not isinstance(value, str):
        raise ValueError("thread_setting_invalid")
    if name == HOME_DISCUSSIONS:
        if value in {"off", "enforce"}:
            return value
        raise ValueError("thread_setting_invalid")
    if name == CLOSE_CHECK and value not in {"on", "off"}:
        threads = value.split(",")
        if len(set(threads)) == len(threads) and all(THREAD_ID.fullmatch(thread) for thread in threads):
            return value
        raise ValueError("thread_setting_invalid")
    if name == PLANNER:
        parts = value.split("/")
        if len(parts) in (3, 4) and all(part.strip() for part in parts):
            return value
        raise ValueError("thread_setting_invalid")
    if name == LEAD_PUBLISH_MODE:
        if value in {"off", "post", "reply"}:
            return value
        raise ValueError("thread_setting_invalid")
    if name == HEARTBEAT_IDLE:
        if re.fullmatch(r"[1-9][0-9]{0,3}", value) and int(value) <= 1440:
            return value
        raise ValueError("thread_setting_invalid")
    if name == MESSAGE_SUMMARY_MIN:
        if re.fullmatch(r"[1-9][0-9]{0,4}", value):
            return value
        raise ValueError("thread_setting_invalid")
    if name in CHECK_SETTINGS:
        if CHECK_SETTINGS[name][1] == "mode":
            if value in CHECK_MODES:
                return value
        elif re.fullmatch(r"[1-9][0-9]{0,5}", value) and CHECK_INTERVAL_RANGE[0] <= int(value) <= CHECK_INTERVAL_RANGE[1]:
            return value
        raise ValueError("thread_setting_invalid")
    if (name in (LEAD_MODE, HOME_ROUTE) and value == "observe" or name == LANE_OWNERSHIP and value == "prepare"
            or name == PROTECTED_HOME and value == "paused"):
        return value
    if name != KINDS:
        if value in {"on", "off"} or name == HEARTBEAT_MODE and value == "passive":
            return value
    else:
        kinds = [part.strip() for part in value.split(",")]
        if all(KIND_NAME.fullmatch(kind) and kind != "none" for kind in kinds):
            return ",".join(dict.fromkeys(kinds))
    raise ValueError("thread_setting_invalid")


def _planner_default(preferred=None):
    """Use an installed local launcher and an advertised fresh model. Spawn owns account selection."""
    import shutil
    from _shared.spawn_profiles import catalog
    from launch import _shell_executable
    from machines import load_machines

    local = next((m for m in load_machines() if m.is_local), None)
    if local:
        available = catalog()["available_models"]
        choices = (DEFAULTS[PLANNER], "codex/gpt-6.3-astra/high")
        for choice in sorted(choices, key=lambda item: item.partition("/")[0] != preferred):
            provider, model, effort = choice.split("/")
            if effort not in available.get(provider, {}).get(model, {}).get("efforts", ()):
                continue
            if shutil.which(_shell_executable(getattr(local, provider + "_bin"))):
                return choice
    # Preserve the original first-use guidance when neither launcher is ready.
    return DEFAULTS[PLANNER]


def setting(conn, name, *, local_desk=False, planner_provider=None):
    if not isinstance(name, str) or name not in DEFAULTS:
        raise ValueError("thread_setting_invalid")
    if name in RETIRED:
        return DEFAULTS[name]
    row = conn.execute("SELECT v FROM kv WHERE k=?", (name,)).fetchone()
    if row:
        try:
            return setting_value(name, row[0])
        except ValueError:
            # A damaged choice must never opt the operator in.
            return "off" if DEFAULTS[name] == "on" or name == LEAD_PUBLISH_MODE else DEFAULTS[name]
    if name == HEARTBEAT_MODE and local_desk:
        timer = heartbeat_timer(conn)
        # Only the read-only timer may supply a default. Mail-capable timers require consent.
        if passive_timer_ready(timer) and timer["modes"] in (["off", "passive"], ["passive", "off"]):
            return "passive"
    return _planner_default(planner_provider) if name == PLANNER else DEFAULTS[name]


def require_legacy_writer(conn):
    if setting(conn, LEGACY_CUTOFF) == "on":
        raise ValueError("thread_writer_upgrade_required")


def routing_kinds(conn, *, unavailable=False):
    """The validated kind setting lives in core kv, independently of ledger tables."""
    if unavailable and not conn.execute("SELECT 1 FROM kv WHERE k=?", (KINDS,)).fetchone():
        return ["goal", "lane", *sorted(BARE_KINDS)]
    return setting(conn, KINDS).split(",")


def tag_argument(conn):
    kinds = routing_kinds(conn)
    choices = ", ".join(kind if kind in BARE_KINDS else kind + ":id" for kind in kinds)
    return f" --tag <{choices} or none> (none requires --none-reason)"


def set_setting(conn, name, value, *, host=None):
    value = setting_value(name, value)
    if name == HOME_DISCUSSIONS and value != "off":
        if any(setting(conn, k) != "on" for k in (ENFORCE, PROTECTED_HOME)):
            raise ValueError("home_discussion_policy_required")
    if setting(conn, HOME_DISCUSSIONS) != "off" and name in {ENFORCE, PROTECTED_HOME} and value != "on":
        raise ValueError("home_discussion_disable_first")
    if name == ROLLING and value == "on" and any(setting(conn, key) != "on" for key in ROLLING_REQUIRES):
        raise ValueError("thread_review_prerequisites")
    if name in ROLLING_REQUIRES and value != "on" and setting(conn, ROLLING) == "on":
        raise ValueError("thread_review_disable_first")
    if (name == STATUS_ENFORCEMENT and value == "off" and setting(conn, CLOSE_CHECK) != "off"
            and conn.execute("SELECT 1 FROM kv WHERE k=?", (CLOSE_CHECK,)).fetchone()):
        # Only a saved check or trial needs a separate stop. The default follows counting.
        raise ValueError("thread_close_check_disable_first")
    if name == LANE_OWNERSHIP and value == "on":
        from store_work_lanes import require_accountable_lane_census
        require_accountable_lane_census(conn)
    if name == PLANNER:
        # Check availability only on write. Retiring a model must not change the saved choice.
        provider, model, effort = value.split("/")[:3]
        try:
            resolve_fresh_spawn(provider=provider, model=model, effort=effort, host=host)
        except SpawnProfileError as exc:
            raise ValueError("thread_setting_invalid") from exc
    if name in RETIRED:
        if value != DEFAULTS[name]:
            raise ValueError("thread_setting_retired")
        # A saved choice stays. An earlier release reads it after a rollback.
        conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO NOTHING", (name, value))
        return value
    if name == HEARTBEAT_MODE and value == "passive":
        if not passive_timer_ready(heartbeat_timer(conn)):
            raise ValueError("heartbeat_timer_upgrade_required")
    conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (name, value))
    if name in CHECK_SETTINGS:
        check_changed(conn, CHECK_SETTINGS[name][0], stop=name.endswith(".mode") and value != "on")
    if name == HEARTBEAT_MODE and value == "off":
        conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='heartbeat_off'
                        WHERE kind='heartbeat_silence' AND delivered_at IS NULL AND terminal_at IS NULL
                          AND (lease_until IS NULL OR lease_until <= unixepoch('now'))""", (timestamp(),))
    return value


def check_changed(conn, key, *, stop):
    """A changed or removed check is due again from the new setting; unsent actions stop when it no longer sends."""
    conn.execute("UPDATE v2_fleet_check_state SET next_due_at=NULL,backoff_until=NULL WHERE key=?", (key,))
    if stop:
        # A fault notice withdrawn here ends that fault episode; a later run of failures raises a new one.
        conn.execute("UPDATE v2_fleet_check_state SET fault_notice_id=NULL WHERE key=?", (key,))
        conn.execute(f"""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=?
                         WHERE kind IN ({",".join("?" * len(CHECK_NOTICE_KINDS))}) AND json_extract(metadata,'$.check')=?
                           AND delivered_at IS NULL AND terminal_at IS NULL
                           AND (lease_until IS NULL OR lease_until <= unixepoch('now'))""",
                     (timestamp(), CHECK_OFF_REASON, *CHECK_NOTICE_KINDS, key))
        if key == "guidance":
            # Its batches return to failed, so a later pass re-queues them; a leased one is refused at delivery.
            import guidance_cursor
            guidance_cursor.withdraw_queued(conn, CHECK_OFF_REASON, datetime.now(timezone.utc).timestamp())


def check_settings(conn, key):
    return {"mode": setting(conn, f"check.{key}.mode"), "interval_s": int(setting(conn, f"check.{key}.interval_s"))}


def remove_check(conn, key):
    """Stop the check and reset its interval. Preserve state and evidence."""
    if not isinstance(key, str) or key not in CHECK_KEYS:
        raise ValueError("heartbeat_check_unknown")
    mode = f"check.{key}.mode"
    removed = conn.execute("DELETE FROM kv WHERE k=?", (f"check.{key}.interval_s",)).rowcount
    if DEFAULTS[mode] == "on":
        removed += conn.execute("""INSERT INTO kv(k,v) VALUES (?, 'off')
            ON CONFLICT(k) DO UPDATE SET v='off' WHERE v!='off'""", (mode,)).rowcount
    else:
        removed += conn.execute("DELETE FROM kv WHERE k=?", (mode,)).rowcount
    check_changed(conn, key, stop=True)
    return bool(removed)


def second(column):
    """A receipt can have its time in whole seconds. Within one second nobody knows what came first."""
    return f"substr({column},1,19)"


def send_receipt_high_water(conn):
    return conn.execute(f"""SELECT max(
        coalesce((SELECT high_water FROM v2_send_receipt_sequence WHERE singleton=1),0),
        coalesce((SELECT max(rowid) FROM {RECEIPT_TABLE}),0),
        coalesce((SELECT position FROM v2_thread_filing_state WHERE source='receipts'
                  AND subject_stream='' AND subject_id=''),0))""").fetchone()[0]


def ensure_filing_started(conn):
    now = timestamp()
    first_second = now[:19] + "Z"
    first = conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,happened_at)
        VALUES ('started',?)""", (first_second,)).rowcount
    high = send_receipt_high_water(conn)
    conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,happened_at,position)
        VALUES ('direct_input_started',?,?)""", (now, high))
    if first and high and not conn.execute("SELECT 1 FROM kv WHERE k=?", (FILING,)).fetchone():
        # An upgrade can start inside the last pre-upgrade receipt's UTC second.
        # Bound automatic activation by the writer position, including archived receipts.
        conn.execute("""INSERT OR IGNORE INTO v2_thread_filing_state(source,position)
            VALUES ('receipts',?)""", (high,))


def parse_tag(value, kinds):
    if value == "none":
        return NONE
    if isinstance(value, str):
        if value in BARE_KINDS and value in kinds:
            return value, ""
        kind, separator, identity = value.partition(":")
        pattern = {"goal": EPIC_ID, "lane": LANE_ID, "thread": THREAD_ID}.get(kind, GENERIC_ID)
        if separator and kind in kinds and kind not in BARE_ONLY and pattern.fullmatch(identity):
            return kind, identity
    raise ValueError("thread_tag_invalid")


def is_exclusive(target):
    """A tag that must be the only tag on its subject or reply."""
    return target == NONE or target == GENERAL_QUESTION


def assert_tag_set(targets):
    """One classification must be a single exact set: an exclusive tag (none or
    general_question) may not share the set with any other tag."""
    if len(targets) > 1 and any(is_exclusive(target) for target in targets):
        raise ValueError("thread_tag_invalid")


def tag_text(target):
    kind, identity = target
    if not identity and (kind == "none" or kind in BARE_KINDS):
        return kind
    return ":".join(target)


def normalize_none_reason(value):
    if not isinstance(value, str) or REASON_CONTROL.search(value):
        raise ValueError("thread_tag_invalid")
    reason = value.strip()
    if not 1 <= len(reason) <= 200:
        raise ValueError("thread_tag_invalid")
    return reason


def episodes(conn, subject):
    return [dict(row) for row in conn.execute(
        f"SELECT * FROM v2_thread_tags WHERE {SUBJECT_MATCH} ORDER BY id", subject)]


def live_tags(conn, subject):
    return [(row[0], row[1]) for row in conn.execute(
        f"SELECT target_kind,target_id FROM v2_thread_tags WHERE {SUBJECT_MATCH} "
        "AND retired_at IS NULL ORDER BY id", subject)]


@dataclass(frozen=True)
class Entry:
    subject: tuple[str, str, str]
    kind: str
    happened_at: str
    author: str
    text: str
    pointer: dict
    detail: str = ""
    missing: bool = False
    verified_answer: bool = False

    def values(self, written_at):
        return (*self.subject, self.kind, timestamp(instant(self.happened_at)), self.author,
                " ".join(self.text.split())[:160], self.detail, json.dumps(self.pointer, sort_keys=True),
                int(self.missing), written_at)


INSERT_ENTRY = """INSERT INTO v2_thread_entries (
    subject_kind,subject_stream,subject_id,entry_kind,happened_at,author,
    opening_words,detail,pointer_json,source_missing,written_at
) VALUES (?,?,?,?,?,?,?,?,?,?,?)"""


def private_entry(entry):
    """Shared projections carry source references, never private conversation previews."""
    from thread_direct import reserved_name
    if entry is not None and any(reserved_name(stream) for stream in (
            entry.subject[1], entry.author, entry.pointer.get("asker"), entry.pointer.get("recipient_stream_id"))):
        return replace(entry, text="Private thread source")
    return entry


def ensure_entry(conn, entry):
    conn.execute(INSERT_ENTRY + " ON CONFLICT DO NOTHING", private_entry(entry).values(timestamp()))


HEARTBEAT_SUBJECTS = {"heartbeat_run", "heartbeat_failure"}
HEARTBEAT_REBUILD_SUBJECTS = """
        UNION SELECT 'heartbeat_run',stream,id FROM v2_heartbeat_runs
        WHERE written_at<=? AND outcome IN ('confirmed','uncertain') AND ('heartbeat_run',stream,id)>(?,?,?)
        UNION SELECT 'heartbeat_failure',stream,id FROM v2_heartbeat_failures
        WHERE written_at<=? AND ('heartbeat_failure',stream,id)>(?,?,?)"""


def heartbeat_settings(conn, *, local_desk):
    return {"mode": setting(conn, HEARTBEAT_MODE, local_desk=local_desk),
            "idle_minutes": int(setting(conn, HEARTBEAT_IDLE))}


def heartbeat_timer(conn):
    row = conn.execute("SELECT v FROM kv WHERE k=?", (HEARTBEAT_TIMER,)).fetchone()
    try:
        return json.loads(row[0]) if row else None
    except ValueError:
        return None


def passive_timer_ready(timer):
    return (isinstance(timer, dict) and type(timer.get("version")) is int
            and timer["version"] >= PASSIVE_TIMER_VERSION and isinstance(timer.get("modes"), list)
            and "passive" in timer["modes"] and type(timer.get("at")) in (float, int)
            and 0 <= datetime.now(timezone.utc).timestamp() - timer["at"] <= TIMER_PROOF_S)


def record_heartbeat_timer(conn, timer, now):
    """Keep the latest timer's own report; a legacy ping without one withdraws any earlier proof."""
    if timer is None:
        conn.execute("DELETE FROM kv WHERE k=?", (HEARTBEAT_TIMER,))
        return
    conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (HEARTBEAT_TIMER, json.dumps(timer | {"at": now}, sort_keys=True, separators=(",", ":"))))


def heartbeat_last_ping(conn):
    return conn.execute(
        "SELECT id,live_at,outage_json FROM v2_heartbeat_runs WHERE live_at IS NOT NULL "
        "ORDER BY live_at DESC,rowid DESC LIMIT 1"
    ).fetchone()


def heartbeat_entry(conn, subject):
    kind, stream, identity = subject
    if kind == "heartbeat_run":
        row = conn.execute("SELECT * FROM v2_heartbeat_runs WHERE id=? AND stream=?", (identity, stream)).fetchone()
        if row is None or row["outcome"] not in {"confirmed", "uncertain"}:
            return None
        outcome = row["outcome"]
        pointer = {"source": "heartbeat_run", "id": identity, "marker": identity[-8:],
                   "placement": "unknown", "placement_reason": "seatless_timer",
                   "proposed_timing": "immediate", "outcome": outcome}
        happened = timestamp(datetime.fromtimestamp(row["happened_at"], timezone.utc))
        return Entry(subject, "delivery", happened, "heartbeat", "Heartbeat delivery", pointer,
                     detail="immediate" if outcome == "confirmed" else "record_only")
    row = conn.execute("SELECT * FROM v2_heartbeat_failures WHERE id=? AND stream=?", (identity, stream)).fetchone()
    if row is None:
        return None
    happened = timestamp(datetime.fromtimestamp(row["first_at"], timezone.utc))
    pointer = {"source": "heartbeat_failure", "id": identity, "placement": "unknown",
               "placement_reason": "seatless_timer", "reason": row["reason"], "mail": row["mail"]}
    title = {"daemon_unreachable": "Heartbeat could not reach the daemon",
             "choice_wait": "A choice is holding an operator message",
             "dispatch_unanswered": "Operator dispatch is unanswered"}.get(row["reason"],
                                                                           "Heartbeat could not reach the desk")
    return Entry(subject, "failure", happened, "heartbeat", title, pointer, detail="heartbeat")


def record_heartbeat_run(conn, run, now, *, live, outage=None):
    identity, stream = run["id"], run.get("stream") or ""
    payload = json.dumps(run, sort_keys=True, separators=(",", ":"))
    prior = conn.execute("SELECT payload_json FROM v2_heartbeat_runs WHERE id=?", (identity,)).fetchone()
    if prior:
        if prior["payload_json"] != payload:
            raise ValueError("heartbeat_run_conflict")
        return
    written_at = timestamp()
    conn.execute("""INSERT INTO v2_heartbeat_runs VALUES (?,?,?,?,?,?,?,?,?)""",
                 (identity, stream, run["outcome"], run["at"], now, now if live else None,
                  payload, json.dumps(outage), written_at))
    if run["outcome"] in {"confirmed", "uncertain"}:
        entry = heartbeat_entry(conn, ("heartbeat_run", stream, identity))
        conn.execute(INSERT_ENTRY, entry.values(written_at))
    if failure := run.get("failure"):
        record_heartbeat_failure(conn, failure, written_at)


def record_heartbeat_failure(conn, failure, written_at):
    identity, stream = failure["id"], failure["stream"] or ""
    first_at, reason, version, mail = (failure[k] for k in ("first_at", "reason", "version", "mail"))
    prior = conn.execute("SELECT * FROM v2_heartbeat_failures WHERE id=?", (identity,)).fetchone()
    if prior:
        if (prior["stream"], prior["first_at"], prior["reason"]) != (stream, first_at, reason):
            raise ValueError("heartbeat_episode_conflict")
        if prior["version"] >= version:
            if prior["version"] == version and prior["mail"] != mail:
                raise ValueError("heartbeat_episode_conflict")
            return
    conn.execute("""INSERT INTO v2_heartbeat_failures VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET version=excluded.version,
                    mail=excluded.mail,written_at=excluded.written_at""",
                 (identity, stream, first_at, reason, version, mail, written_at))
    entry = heartbeat_entry(conn, ("heartbeat_failure", stream, identity))
    conn.execute(INSERT_ENTRY + """ ON CONFLICT(subject_kind,subject_stream,subject_id) DO UPDATE SET
                  pointer_json=excluded.pointer_json,written_at=excluded.written_at""", entry.values(written_at))


def apply_tag(conn, entry, target, action, *, origin, actor, generation=None, none_reason=None,
              before_change=None, preserve_source=False):
    """Apply one action inside the caller's write transaction."""
    if action not in {"add", "remove"} or (action == "remove" and target == NONE):
        raise ValueError("thread_tag_invalid")
    if action == "add" and target[0] == "thread" and not preserve_source:
        from thread_registry import canonical_thread_id
        target = ("thread", canonical_thread_id(conn, target[1]))
    live = {(row["target_kind"], row["target_id"]): row for row in conn.execute(
        f"SELECT * FROM v2_thread_tags WHERE {SUBJECT_MATCH} AND retired_at IS NULL", entry.subject)}
    selected = live.get(target)
    if action == "remove" and selected is None:
        return None
    unchanged = action == "add" and selected is not None and (
        none_reason is None or selected["none_reason"] == none_reason)
    # Adding an exclusive tag (none or general_question) retires the rest; adding
    # any other tag retires a live exclusive tag. A set is never left mixed.
    retire = [target] if action == "remove" else [
        key for key in live if is_exclusive(key) or is_exclusive(target)]
    if before_change is not None:
        proposed = live.keys() - retire
        if action == "add":
            proposed.add(target)
        before_change(conn, entry.subject, proposed or {NONE}, selected["none_reason"] if unchanged else none_reason)
    if unchanged:
        return dict(selected)
    now = timestamp()
    conn.executemany("UPDATE v2_thread_tags SET retired_by=?,retired_generation=?,retired_at=? "
                     "WHERE id=? AND retired_at IS NULL",
                     ((actor, generation, now, live[key]["id"]) for key in retire))
    if action == "remove":
        if len(live) > 1:
            return dict(selected) | {"retired_by": actor, "retired_generation": generation, "retired_at": now}
        target = NONE
    if not live:
        conn.execute(INSERT_ENTRY + " ON CONFLICT DO NOTHING", private_entry(entry).values(now))
    tag_id = conn.execute(
        """INSERT INTO v2_thread_tags (
            subject_kind,subject_stream,subject_id,target_kind,target_id,origin,set_by,set_generation,set_at,
            none_reason
        ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (*entry.subject, *target, origin, actor, generation, now, none_reason)).lastrowid
    if target[0] == "thread" and entry.author == "operator":
        import thread_discussion
        thread_discussion.filed(conn, target[1], entry)
    return dict(conn.execute("SELECT * FROM v2_thread_tags WHERE id=?", (tag_id,)).fetchone())


def add_tags(conn, entry, targets, *, origin, actor="daemon", generation=None, none_reason=None,
             preserve_source=False):
    for target in targets:
        apply_tag(conn, entry, target, "add", origin=origin, actor=actor, generation=generation,
                  none_reason=none_reason, preserve_source=preserve_source)


def _goal_for_spec(conn, spec, state):
    row = conn.execute(
        "SELECT json_extract(record_json,'$.last_good._epic') FROM v2_work_item_observations WHERE spec_id=?",
        (spec,)).fetchone()
    goals = state.get("goal_observations", {})
    return row[0] if row and row[0] in goals else None


def spec_targets(conn, spec, *, snapshot=None):
    if not spec or not conn.execute(
        "SELECT 1 FROM v2_work_item_observations WHERE spec_id=?", (spec,)).fetchone():
        return [NONE]
    if snapshot is None:
        snapshot = effective_membership_ids_conn(conn)
    goal = _goal_for_spec(conn, spec, snapshot["state"])
    lanes = member_lanes(spec, snapshot)
    return ([("goal", goal)] if goal else []) + ([("lane", lanes[0])] if len(lanes) == 1 else []) or [NONE]


def member_lanes(spec, snapshot):
    return [lane for lane, members in snapshot["membership"].items() if spec in members]


def seat_assignment(conn, stream):
    host, _, name = stream.partition(":")
    return conn.execute(
        """SELECT COALESCE(assigned_spec_id, CASE WHEN json_valid(spec_ids) AND
            json_array_length(spec_ids)=1 THEN spec_id END) AS work_item, g.generation, s.parent_stream_id
        FROM sessions s LEFT JOIN v2_session_generations g
        ON g.host=s.host AND g.session_name=s.session_name
        WHERE s.host=? AND s.session_name=?""", (host, name)).fetchone()


def seat_targets(conn, stream, *, front_desk, snapshot=None):
    if stream == front_desk:
        return [NONE]
    row = seat_assignment(conn, stream)
    return spec_targets(conn, row["work_item"] if row else None, snapshot=snapshot)


def unresolved(conn, targets):
    try:
        state = _state_conn(conn)
        if not state.get("available"):
            return None
        return [tag_text((kind, identity)) for kind, identity in targets if
                (kind == "goal" and identity not in state.get("goal_observations", {}))
                or (kind == "lane" and conn.execute(
                    "SELECT 1 FROM v2_assistant_composite_lanes WHERE lane_id=?", (identity,)).fetchone() is None)
                or (kind == "thread" and conn.execute(
                    "SELECT 1 FROM v2_threads WHERE thread_id=?", (identity,)).fetchone() is None)]
    except (sqlite3.Error, ValueError):
        return None


def operator_entry(row):
    kind = "operator_message"
    if row is None or not str(row["actor_stream_id"] or "").startswith("operator:"):
        return None
    if json.loads(row["route_json"] or "{}").get("desk_dispatch"):
        return None
    return Entry((kind, row["stream_id"], row["input_identity"]), kind, row["created_at"],
                 "operator", row["body"], {"route_id": row["route_id"]})


def open_questions(path):
    if path is None:
        raise OSError("thread question store path unavailable")
    db = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True, timeout=0)
    db.row_factory = sqlite3.Row
    return closing(db)


def question_row(db, identity):
    return db.execute(f"SELECT * FROM {QUESTION_TABLE} WHERE question_id=?", (identity,)).fetchone()


def question_entry(row):
    if row is None or not row["created_at"]:
        return None
    identity = row["question_id"]
    envelope = json.loads(row["envelope"])
    if not isinstance(envelope, dict):
        envelope = {}
    return Entry(("question", "", identity), "question", row["created_at"],
                 row["producer_stream_id"] or "unknown", envelope.get("title") or envelope.get("body") or "",
                 {"question_id": identity})


def answer_entry(row):
    if row is None or row["state"] not in {"answered", "consumed"} or not row["answered_at"]:
        return None
    answer = json.loads(row["answer"] or "null")
    if not isinstance(answer, dict) or answer.get("state") == "dismissed":
        return None
    identity = row["question_id"]
    actor_class, stream = answer.get("actor_class"), answer.get("actor_stream_id")
    if actor_class == "direct_operator":
        author, detail = "operator", ""
    elif stream:
        author, detail = stream, "relay"
    else:
        author, detail = "unknown", actor_class or "unverified"
    selections = answer.get("selections") or []
    multiple = ", ".join(str(value) for value in selections) if isinstance(selections, list) and len(selections) > 1 else ""
    choice = answer.get("choice")
    text = answer.get("text") or answer.get("custom_text") or multiple or answer.get("label")
    if not text:
        text = str(choice) if choice is not None else ""
    question = dict(row)
    generation = question.get("producer_session_generation")
    try:
        envelope = json.loads(question.get("envelope") or "{}")
    except (ValueError, TypeError):
        envelope = {}
    if not generation and isinstance(envelope, dict):
        generation = envelope.get("producer_session_generation")
    return Entry(("answer", "", identity), "answer", row["answered_at"], author, text,
                 {"question_id": identity, "notification_id": question.get("notification_id"),
                  "asker": question.get("producer_stream_id"), "asker_generation": generation}, detail,
                 verified_answer=answer.get("actor_verified") is True)


def ruling_entry(row, audit):
    if row is None or audit is None or not row["ruling"]:
        return None
    identity = row["ruling_request_id"]
    when = timestamp(datetime.fromtimestamp(audit["created_at"], timezone.utc))
    return Entry(("ruling", "", identity), "ruling", when, audit["actor_stream_id"], row["reason"] or "",
                 {"ruling_request_id": identity, "audit_id": audit["id"]}, f"{row['action']}:{row['ruling']}")


def publication_text(conn, stream, key):
    """Read the visible publication. Older payloads may only have event text."""
    row = conn.execute(f"""SELECT canonical_payload_json, event_id FROM {PUBLICATION_TABLE}
        WHERE stream_id=? AND publication_key=? AND merged_into_event_id IS NULL""", (stream, key)).fetchone()
    if row is None:
        return None
    payload = json.loads(row["canonical_payload_json"])
    if isinstance(payload, dict) and isinstance(payload.get("message"), str):
        return payload["message"]
    source = bound_event(conn, row["event_id"])
    if source is not None and source["stream_id"] == stream:
        event = json.loads(source["event_json"])
        if isinstance(event, dict):
            return event.get("text")
    return None


def publication_entry(conn, row, *, event=None):
    if row is None or row["merged_into_event_id"] is not None:
        return None
    subject = ("publication", row["stream_id"], row["publication_key"])
    pointer = {"publication_key": row["publication_key"]}
    payload = json.loads(row["canonical_payload_json"])
    if row["publish_kind"] == "lane_update":
        update = payload["lane_update"]
        lane_event = conn.execute(
            f"SELECT event_id FROM {LANE_EVENT_TABLE} WHERE lane_id=? AND source_id=? "
            "AND publication_event_id=?", (update["lane_id"], update["source"]["id"], row["event_id"])).fetchone()
        if lane_event is not None:
            pointer["lane_event_id"] = lane_event[0]
        return Entry(subject, "lane_update", row["created_at"], "daemon", update["summary"], pointer,
                     update["kind"])
    if event is None:
        source = bound_event(conn, row["event_id"])
        event = json.loads(source["event_json"]) if source else {}
    author = (event.get("raw") or {}).get("actor_stream_id")
    if not author:
        setter = conn.execute(
            f"SELECT set_by FROM v2_thread_tags WHERE {SUBJECT_MATCH} AND origin='publish' ORDER BY id LIMIT 1",
            subject).fetchone()
        author = setter[0] if setter else "unknown"
    return Entry(subject, "publication", row["created_at"], author, payload.get("message") or "",
                 pointer)


def direct_receipt(row):
    return (row["state"] == "landed" and row["delivery"] == "landed" and row["actor_trusted"] == 1
            and str(row["actor_stream_id"] or "").startswith("operator:"))


def proven_receipt(row):
    """A direct input its receiver proved, also when the proof came after the deadline."""
    from store import _send_late_proof
    return (direct_receipt(row) and row["submission_confirmed"]
            or _send_late_proof(row) and row["actor_trusted"] == 1
            and str(row["actor_stream_id"] or "").startswith("operator:"))


def direct_message_entry(conn, row):
    if not direct_receipt(row):
        return None
    from thread_delivery_events import canonical_dispatch_subject
    if canonical_dispatch_subject(conn, row):
        return None
    stream = row["to_stream_id"]
    from thread_composite import route
    owner = route(conn, row["request_id"])
    if owner and stream in (owner["stream_id"], owner["route_target"]):
        # Both admission and physical receipts are witnesses of the same USER.
        return None
    host, _, seat = stream.partition(":")
    if conn.execute("SELECT 1 FROM sessions WHERE host=? AND session_name=? AND provider='composite'",
                    (host, seat)).fetchone():
        return None
    kind = "direct_message"
    return private_entry(Entry((kind, stream, row["request_id"]), kind, row["created_at"], "operator", row["display_text"],
                 {"request_id": row["request_id"], "receipt_rowid": row["receipt_rowid"]}))


def history_query(conn, sql, parameters=(), *, receipt_stream=None):
    required = conn.execute("SELECT archive_path FROM v2_send_receipt_sequence WHERE singleton=1").fetchone()
    if required and required[0] and not getattr(conn, "history_archive_path", None):
        raise RetentionError("thread ledger archive coverage unavailable")
    return _history_query(conn, sql, parameters, receipt_stream=receipt_stream)


def archived_event_table(conn):
    # The paired history API validates the archive file and its identity.
    history_query(conn, f"SELECT 1 FROM {RECEIPT_TABLE} WHERE 0")
    if "receipt_archive" in {row[1] for row in conn.execute("PRAGMA database_list")} and conn.execute(
            "SELECT 1 FROM receipt_archive.sqlite_schema WHERE name='session_event_tail'").fetchone():
        return "receipt_archive.session_event_tail"
    return None


def bound_event(conn, event_id):
    from receipt_proof import find_bound_event
    row = find_bound_event(conn, event_id)
    if row is None and archived_event_table(conn):
        row = find_bound_event(conn, event_id, retained=True)
    return row


def is_turn_final(event):
    raw = event.get("raw") or {}
    return (event.get("kind") == "ASSIST_TEXT" and not raw.get("is_sidechain")
            and ((raw.get("transport") == "claude-jsonl" and raw.get("stop_reason") == "end_turn")
                 or (raw.get("transport") == "codex-rollout" and raw.get("phase") == "final_answer")))


def direct_reply_entry(row):
    event = json.loads(row["event_json"])
    if not is_turn_final(event):
        return None
    kind = "direct_reply"
    stream = row["stream_id"]
    happened = row["event_ts"] or timestamp(datetime.fromtimestamp(row["recorded_at"], timezone.utc))
    return private_entry(Entry((kind, stream, str(row["event_id"])), kind, happened, stream, event.get("text") or "",
                 {"event_id": row["event_id"], "session_created_at": row["session_created_at"]}))


def completion_entry(row):
    if row is None or row["operation"] != "item_change":
        return None
    payload = json.loads(row["payload_json"])
    nxt = payload.get("next") or {}
    if nxt.get("status") != "completed" or (payload.get("prior") or {}).get("status") == "completed":
        return None
    kind = "spec_completion"
    return Entry((kind, "", row["event_id"]), kind, row["created_at"], "daemon",
                 nxt.get("status_line") or "", {"lane_event_id": row["event_id"]}, payload["spec_id"])


def receipt_rows(conn, request_id, stream=None):
    restriction = " AND to_stream_id=?" if stream is not None else ""
    parameters = (request_id, stream) if stream is not None else (request_id,)
    return history_query(
        conn, f"SELECT rowid AS receipt_rowid,* FROM {RECEIPT_TABLE} WHERE request_id=?"
        + restriction + " ORDER BY rowid", parameters, receipt_stream=stream)


def memory_git(root, *args, input=None):
    if root is None or not (root / ".git").exists():
        raise OSError("memory Git repository unavailable")
    try:
        return subprocess.run(
            ["git", *args], cwd=root, input=input, capture_output=True, check=True,
            text=True, encoding="utf-8", timeout=5,
        ).stdout
    except (subprocess.SubprocessError, UnicodeError) as exc:
        raise OSError(f"memory Git {args[0]} failed") from exc


def memory_commits(root, *revisions):
    raw = memory_git(root, "log", "--first-parent", "-z", f"--format={STAMP_TRAILER_FORMAT}",
                     *revisions, "--")
    fields = raw.split("\0")[:-1]
    return [
        (sha, int(seconds), request.strip(), stamps.split("\x1e") if stamps else [])
        for sha, seconds, request, stamps in (
            fields[i:i + 4] for i in range(0, len(fields), 4)
        )
    ]


def spec_change_entry(root, commit):
    sha, seconds, request, trailers = commit
    if not trailers or "error" in trailers:
        return None
    try:
        stamps = [json.loads(trailer) for trailer in trailers]
        first = stamps[0]
        item, path = first["item"], first["path"]
        path_parts = path.split("/")
        if (not request or not item.startswith("spec_")
                or len(path_parts) != 4 or path_parts[0] != "work"
                or any(part in {"", ".", ".."} for part in path_parts)
                or path_parts[-1] not in {"log.md", "spec.md"}
                or any(stamp["item"] != item or stamp["path"] != path for stamp in stamps)):
            raise ValueError("inconsistent publisher stamp")
        progress = (path_parts[-1] == "log.md" and len(stamps) == 1
                    and first["part"] == "log" and first["kind"] == "append")
        if path_parts[-1] == "log.md" and not progress:
            raise ValueError("invalid progress stamp")
        tracking = next((stamp for stamp in stamps
                         if stamp["part"] == "tracking" and stamp["kind"] == "append"), None)
        detail = "track" if progress or (len(stamps) == 1 and tracking is not None) else "save"
        words = (tracking or first)["words"]
        path_parts[-1] = "spec.md"
        meta = load_frontmatter(memory_git(root, "show", f"{sha}:{'/'.join(path_parts)}"))
        if meta.get("id") != item or not isinstance(words, str):
            raise ValueError("publisher stamp does not match spec")
        goal = meta.get("epic")
        target = ("goal", goal) if isinstance(goal, str) and EPIC_ID.fullmatch(goal) else NONE
        entry = Entry(
            ("spec_change", "", f"{item}@{sha}"), "spec_change",
            timestamp(datetime.fromtimestamp(seconds, timezone.utc)), first.get("seat") or "unknown",
            words, {"commit": sha, "path": path, "request_id": request, "stamps": stamps},
            detail=detail,
        )
        return entry, target
    except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        raise OSError("invalid memory publisher stamp or spec frontmatter") from exc


def resolve(conn, kind, identity, stream=None, *, question_db=None, memory_root=None):
    """Resolve via source identity. Return None only when the source is absent."""
    if kind == "thread_event" and stream in (None, ""):
        from thread_registry import resolve as resolve_event
        return resolve_event(conn, identity)
    if kind == "delivery" and stream in (None, ""):
        from thread_delivery_events import resolve
        return resolve(conn, identity)
    if kind in HEARTBEAT_SUBJECTS and stream is not None:
        return heartbeat_entry(conn, (kind, stream, identity))
    if kind == "tell":
        from thread_peer_ingress import resolve as resolve_peer
        return private_entry(resolve_peer(conn, identity, stream))
    if kind == "request" and stream:
        from thread_request import resolve as resolve_request
        return resolve_request(conn, identity, stream)
    if kind in {"report", "notice"}:
        from thread_source_events import resolve as resolve_source
        return private_entry(resolve_source(conn, kind, identity, stream))
    if kind == "spec_change" and stream in (None, ""):
        item, _, sha = identity.rpartition("@")
        if not item.startswith("spec_") or not COMMIT_SHA.fullmatch(sha):
            return None
        object_type = memory_git(memory_root, "cat-file", "--batch-check=%(objecttype)", input=sha + "\n")
        if object_type.strip() != "commit":
            return None
        commit, = memory_commits(memory_root, "--max-count=1", sha)
        result = spec_change_entry(memory_root, commit)
        if result is not None and result[0].subject[2] == identity:
            return result[0]
        return None
    if kind == "direct_message":
        from thread_peer_ingress import resolve_operator_tell
        by_stream = {}
        for row in receipt_rows(conn, identity, stream):
            if row["to_stream_id"] not in by_stream and (entry := direct_message_entry(conn, row)):
                by_stream[row["to_stream_id"]] = entry
        if tell := resolve_operator_tell(conn, identity, stream):
            recipient = tell.subject[1]
            send = by_stream.get(recipient)
            existing = conn.execute(f"SELECT pointer_json FROM v2_thread_entries WHERE {SUBJECT_MATCH}",
                                    tell.subject).fetchone()
            saved = json.loads(existing[0]) if existing else {}
            if (send is None or saved.get("tell_id") == tell.pointer["tell_id"] or
                    not saved.get("receipt_rowid") and instant(tell.happened_at) < instant(send.happened_at)):
                by_stream[recipient] = tell
        if len(by_stream) > 1:
            raise ValueError("thread_subject_ambiguous")
        return private_entry(next(iter(by_stream.values()), None))
    if kind == "operator_message":
        restriction = " AND stream_id=?" if stream is not None else ""
        parameters = (identity, stream) if stream is not None else (identity,)
        rows = history_query(conn, f"SELECT * FROM {ROUTE_TABLE} WHERE input_identity=?" + restriction, parameters)
        entries = [entry for row in rows if (entry := operator_entry(row)) is not None]
        if len(entries) > 1:
            raise ValueError("thread_subject_ambiguous")
        return next(iter(entries), None)
    if kind == "publication":
        row = conn.execute(f"SELECT * FROM {PUBLICATION_TABLE} WHERE publication_key=?", (identity,)).fetchone()
        return publication_entry(conn, row) if row and (stream is None or row["stream_id"] == stream) else None
    if kind == "direct_reply":
        if not identity.isdecimal() or len(identity) > 19 or not 0 < int(identity) < 2**63:
            return None
        row = bound_event(conn, int(identity))
        return direct_reply_entry(row) if row and (stream is None or row["stream_id"] == stream) else None
    if kind == "spec_completion" and stream in (None, ""):
        return completion_entry(conn.execute(
            f"SELECT * FROM {LANE_EVENT_TABLE} WHERE event_id=?", (identity,)).fetchone())
    if kind in QUESTION_KINDS and stream in (None, ""):
        row = question_row(question_db, identity)
        return private_entry(question_entry(row) if kind == "question" else answer_entry(row))
    if kind == "ruling" and stream in (None, ""):
        row = conn.execute(f"SELECT * FROM {RULING_TABLE} WHERE ruling_request_id=?", (identity,)).fetchone()
        audit = conn.execute(f"""SELECT * FROM {RULING_AUDIT_TABLE}
            WHERE ruling_request_id=? AND event='ruling' ORDER BY id LIMIT 1""", (identity,)).fetchone()
        return ruling_entry(row, audit)
    return None


def file_classification(conn, stream_id, inputs, actor, generation, *, correction=False, since=None, ledger=None):
    """Project exact decisions, keeping per-input reasons and retirement history."""
    for identity, decision in inputs.items():
        route = conn.execute(f"SELECT * FROM {ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                             (stream_id, identity)).fetchone()
        entry = operator_entry(route)
        if entry is None:
            raise ValueError("assistant_classify_dispatch_state_invalid")
        if since and any(r["set_at"] > since and r["origin"] == "correction"
                         for r in episodes(conn, entry.subject)):
            continue
        # The decisions were validated on admission. A later kinds change
        # cannot invalidate the filing of a previously accepted decision.
        targets = [tuple(value.split(":", 1)) if ":" in value else (value, "") for value in decision["tags"]]
        add_tags(conn, entry, targets, origin="correction" if correction else "classify",
                 actor=actor, generation=generation, none_reason=decision.get("none_reason"))
        for target in live_tags(conn, entry.subject):
            if target not in targets:
                apply_tag(conn, entry, target, "remove", origin="correction", actor=actor, generation=generation)
        if ledger is not None and decision.get("status_by_thread"):
            from thread_status_enforcement import file_desk_labels
            file_desk_labels(conn, ledger, entry.subject, decision["status_by_thread"], actor, generation)


def validate_publication_tags(conn, tags, *, tags_present, none_reason, none_reason_present, required,
                              unavailable=False, accepted=False):
    """Validate a publication's classification tags and optional none reason,
    returning (targets, reason) with targets None when none were supplied. Shared
    by live filing and deferred (ledger-outage) filing so both enforce the same
    rules. Raises PublicationTagsRequired when a required tag is missing, or
    assistant_publish_* on an invalid tag set or reason. Writes nothing."""
    if not tags_present:
        if none_reason_present:
            raise ValueError("assistant_publish_tags_invalid")
        if required:
            # No silent acknowledgment default: every first reply, an
            # acknowledgment included, carries an explicit classification.
            raise PublicationTagsRequired(conn, unavailable=unavailable)
        return None, None
    kinds = routing_kinds(conn, unavailable=unavailable)
    try:
        if not isinstance(tags, list) or not tags:
            raise ValueError("thread_tag_invalid")
        if accepted:
            kinds = [value.split(":", 1)[0] for value in tags]
        targets = list(dict.fromkeys(parse_tag(value, kinds) for value in tags))
        assert_tag_set(targets)
        reason = None
        if none_reason_present:
            if targets != [NONE]:
                raise ValueError("thread_tag_invalid")
            reason = normalize_none_reason(none_reason)
    except ValueError as exc:
        raise ValueError("assistant_publish_tags_invalid") from exc
    if targets == [NONE] and reason is None and required:
        # A none classification must say what is missing; never a silent default.
        raise ValueError("assistant_publish_none_reason_required")
    return targets, reason


def classified_sets(conn, stream_id, inputs):
    """Read immutable first-reply markers, including the rows of merged members."""
    return dict(conn.execute(
        f"""SELECT reply_to_message_id, json_extract(canonical_payload_json,'$.classified_set')
            FROM {PUBLICATION_TABLE}
            WHERE stream_id=? AND reply_to_message_id IN (SELECT value FROM json_each(?))
              AND json_type(canonical_payload_json,'$.classified_set')='text'""",
        (stream_id, json.dumps(inputs))))


def publication_effects(conn, stored, tags, *, actor, generation, is_ack, tags_present,
                        none_reason=None, none_reason_present=False, deferred_at=None, derived_none=False, accepted=False):
    subject = ("publication", stored["stream_id"], stored["publication_key"])
    if not stored["duplicate"]:
        payload = json.loads(stored["canonical_payload_json"])
        targets, reason = validate_publication_tags(
            conn, tags, tags_present=tags_present, none_reason=none_reason,
            none_reason_present=none_reason_present, required=not deferred_at and not derived_none,
            accepted=bool(accepted or deferred_at or payload.get("classified_set")))
        if targets is not None:
            add_tags(conn, publication_entry(conn, stored, event=stored["event"]), targets,
                     origin="publish", actor=actor, generation=generation, none_reason=None if derived_none else reason)
            inputs = [stored["reply_to_message_id"], *(payload.get("reply_to_message_ids") or [])]
            # A preexisting identical correction creates no new classification episode.
            # Receipt membership protects the input even when filing is deferred.
            classified = classified_sets(conn, stored["stream_id"], inputs)
            for identity in dict.fromkeys(filter(None, inputs)):
                if identity in classified:
                    continue
                row = conn.execute(
                    f"SELECT * FROM {ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                    (stored["stream_id"], identity)).fetchone()
                entry = operator_entry(row)
                if entry and deferred_at and any(ep["origin"] == "correction" and ep["set_at"] > deferred_at
                                                 for ep in episodes(conn, entry.subject)):
                    continue
                if entry is not None and (targets != [NONE] or not live_tags(conn, entry.subject)):
                    add_tags(conn, entry, targets, origin="reply", actor=actor, generation=generation)
    targets = live_tags(conn, subject)
    return {"tags": [tag_text(tag) for tag in targets], "tags_unresolved": unresolved(conn, targets)}
