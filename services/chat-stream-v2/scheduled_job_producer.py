"""Enroll a job for one bounded, authenticated warning to the primary desk."""

import hashlib
import json
import os
import re
import stat
from datetime import datetime
from pathlib import Path


VERB = "scheduled_job.warning"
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
    tell_id = "scheduled-warning-" + hashlib.sha256(fault_key).hexdigest()
    body = f"BLOCKER {actor.removeprefix(PREFIX)} reported {fault} at {when} (count {count}). Receipt {receipt}."
    return tell_id, body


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
