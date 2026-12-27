"""Enroll a job for one bounded, authenticated warning to the primary desk."""

import hashlib
import json
import os
import re
import stat
import time
from datetime import datetime
from pathlib import Path

from message_envelopes import build_notice_body
from sessions import VerbError


VERB = "scheduled_job.warning"
NOTICE_KIND = "scheduled_job_warning"
INPUT_STALE = "scheduled_job_warning_desk_changed"
CONFIG_ENV = "PENTACLE_SCHEDULED_JOB_PRODUCERS_CONFIG"
PREFIX = "scheduled-job:"
_ACTOR = re.compile(r"scheduled-job:[a-z][a-z0-9-]{0,47}")
_FAULT = re.compile(r"[a-z][a-z0-9-]{0,47}")
_REQUEST = re.compile(r"[!-~]{1,120}")
_WHEN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_FIELDS = {"type", "request_id", "from_stream_id", "stream_token", "fault", "when", "count", "receipt"}


def reserved(actor):
    return isinstance(actor, str) and actor.startswith(PREFIX)


def private_text(path: str, limit: int) -> str | None:
    """Read an exact-mode owned regular file without following a final symlink."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "getuid"):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_uid == os.getuid() and info.st_size <= limit):
                return None
            data = stream.read(limit + 1)
        return data.decode("utf-8") if len(data) <= limit else None
    except (OSError, ValueError, UnicodeError):
        return None


def _unique_enrollment(pairs):
    entries = dict(pairs)
    if len(entries) != len(pairs):
        raise ValueError("duplicate job enrollment")
    return entries


def load() -> dict[str, str]:
    path = os.environ.get(CONFIG_ENV)
    if not path:
        return {}
    data = private_text(path, 16 * 1024)
    if data is None:
        return {}
    try:
        entries = json.loads(data, object_pairs_hook=_unique_enrollment)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(entries, dict) or len(entries) > 32:
        return {}
    if any(not _ACTOR.fullmatch(actor) or not isinstance(path, str) or not Path(path).is_absolute()
           for actor, path in entries.items()):
        return {}
    return entries


def build_warning(message: dict, actor: str) -> tuple[str, str] | None:
    """Return a stable tell key and a server-rendered body from closed fields."""
    if set(message) != _FIELDS or message["from_stream_id"] != actor:
        return None
    fault, when, count, receipt = (message[key] for key in ("fault", "when", "count", "receipt"))
    request = message["request_id"]
    if not (isinstance(request, str) and _REQUEST.fullmatch(request)
            and isinstance(fault, str) and _FAULT.fullmatch(fault)
            and isinstance(when, str) and _WHEN.fullmatch(when)
            and type(count) is int and 1 <= count <= 1_000_000
            and isinstance(receipt, str) and 1 <= len(receipt) <= 160
            and all(_PART.fullmatch(part) for part in receipt.split("/"))):
        return None
    try:
        datetime.fromisoformat(when)
    except ValueError:
        return None
    fault_key = json.dumps((actor, fault, when, receipt), separators=(",", ":")).encode("ascii")
    notice_id = "scheduled-warning-" + hashlib.sha256(fault_key).hexdigest()
    body = f"BLOCKER {actor} reported {fault} at {when} (count {count}). Receipt {receipt}."
    return notice_id, body


def register(server):
    rate = WarningRate()

    async def accept(msg):
        auth = msg.get("_auth_context") or {}
        actor = auth.get("service_actor")
        if auth.get("service_authenticated") is not True or not reserved(actor):
            raise VerbError("system_producer_auth_required", "verified scheduled job required")
        warning = build_warning({key: value for key, value in msg.items() if not key.startswith("_")}, actor)
        if warning is None:
            raise VerbError("system_producer_payload_invalid", "invalid scheduled job warning")
        desk = server._front_desk_composite()
        if desk is None:
            raise VerbError("assistant_tell_unauthorized", "primary desk unavailable")
        if not rate.admit(actor, time.monotonic()):
            raise VerbError("system_producer_rate_limited", "scheduled job warning rate exceeded")
        notice_id, body = warning
        await server.store.enqueue_outbound_notice(
            notice_id=notice_id, kind=NOTICE_KIND, dedupe_key=notice_id, tell_id=notice_id,
            recipient_stream_id=desk.config.stream_id, source_stream_id=actor,
            body=build_notice_body(notice_id, body),
        )
        return {
            "type": f"{VERB}.ok", "request_id": msg["request_id"],
            "status": "accepted", "notice_id": notice_id,
        }

    def read_token(path):
        return (private_text(path, 4096) or "").strip() or None

    server.register_file_service(VERB, owns=reserved, sources=load, read_token=read_token, handler=accept)


def reserve_input(owner, conn, tell_id, delivery):
    """Fence the claimed desk and mark possible input in the tell's transaction."""
    from store_lifecycle_authority import configured, front_desk_principal

    desk = front_desk_principal(conn, configured(conn))
    if (not desk or desk["stream_id"] != delivery["to_stream_id"]
            or desk["session_generation"] != delivery["proof_generation"]):
        raise VerbError(INPUT_STALE, "primary desk changed before input", phase="not_started")
    saved = conn.execute(
        """UPDATE v2_outbound_notices SET metadata=json_set(metadata, '$.input_reserved', 1)
           WHERE notice_id=? AND tell_id=? AND kind=? AND lease_owner=? AND lease_until>?
             AND recipient_stream_id=? AND json_extract(metadata, '$.recipient_generation')=?
             AND delivered_at IS NULL AND terminal_at IS NULL
             AND COALESCE(json_extract(metadata, '$.input_reserved'), 0)=0""",
        (tell_id, tell_id, NOTICE_KIND, owner, time.time(), desk["stream_id"], desk["session_generation"]),
    )
    if saved.rowcount != 1:
        raise VerbError(INPUT_STALE, "notice claim changed before input", phase="not_started")


class WarningRate:
    """Six attempts per minute for each job, across its connections."""

    def __init__(self):
        self.attempts: dict[str, list[float]] = {}

    def admit(self, actor: str, now: float) -> bool:
        fresh = {}
        for job, attempts in self.attempts.items():
            remaining = [at for at in attempts if now - at < 60]
            if remaining:
                fresh[job] = remaining
        self.attempts = fresh
        attempts = self.attempts.setdefault(actor, [])
        if len(attempts) >= 6:
            return False
        attempts.append(now)
        return True
