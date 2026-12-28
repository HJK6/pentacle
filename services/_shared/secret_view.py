"""Public card, request framing and fixed-size direct replies for phone-only viewing."""
from __future__ import annotations

import base64
import json
import os
import re
import struct
from typing import Any

SUBKIND = "secret_view"
CARD_KEY = "secret_view"
DECLINE_VALUE = "not_shown"
DECLINE_LABEL = "Don’t show"
DECLINE = {"label": DECLINE_LABEL, "value": DECLINE_VALUE}
SHOWN = "Shown"
FAILED = "Failed"
TITLE = "See a secret"
BODY = "Open Pentacle on your phone to see it."
LIFETIME_MAX_S = 600
VALUE_MAX_BYTES = PADDED_BYTES = 4096
CHALLENGE_TTL_S = 120
CHALLENGE_DOMAIN = "pentacle-secret-reveal-v2"
CHALLENGE_FIELDS = ("challenge_id", "request_id", "store", "name", "credential_id", "key_fingerprint",
                    "asker_stream_id", "asker_generation", "nonce", "expires_at")
SWITCH_ENV = "PENTACLE_SECRET_VIEW_CARDS"
NETWORKS_ENV = "PENTACLE_SECRET_VIEW_NETWORKS"
ASK_KEYS = frozenset({"store", "name"})
DAEMON_KEYS = frozenset({"asker_stream_id", "asker_generation", "asker_display_name", "created_at", "expires_at"})
OUTCOMES = frozenset({"asked", "approval_refused", "could_not_read", "read_not_started", "shown", "expired", "declined"})
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def valid_parameter_path(name: Any) -> bool:
    """Check the supplied path exactly, without normalization or a store lookup."""
    if not isinstance(name, str) or not name.startswith("/") or len(name) > 1290:
        return False
    parts = name[1:].split("/")
    return (2 <= len(parts) <= 10 and parts[0].lower() != "aws"
            and all(part not in (".", "..") and _SEGMENT.fullmatch(part) for part in parts))


def view_name_allowed(name: str) -> bool:
    """An absent list preserves normal access. A configured list must be entirely valid."""
    raw = os.environ.get("PENTACLE_SECRET_VIEW_ALLOWED_NAMES")
    if raw is None:
        return True
    try:
        names = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return isinstance(names, list) and all(valid_parameter_path(item) for item in names) and name in names


def switch_on(environ: dict[str, str] | None = None) -> bool:
    raw = (environ if environ is not None else os.environ).get(SWITCH_ENV, "")
    return raw.strip().lower() in {"1", "true", "on", "yes"}


def is_secret_view_card(card: Any) -> bool:
    return isinstance(card, dict) and card.get("kind") == "input" and card.get("subkind") == SUBKIND


def framed(fields: list[Any]) -> bytes:
    """Length-prefixed UTF-8 fields under the reveal domain, as the consent framing does."""
    return b"".join(struct.pack(">I", len(raw)) + raw
                    for raw in (str(v).encode("utf-8") for v in (CHALLENGE_DOMAIN, *fields)))


def challenge_bytes(row: dict) -> bytes:
    return framed([row[key] for key in CHALLENGE_FIELDS])


def valid_value(raw: Any) -> bool:
    """UTF-8 text, 1 to 4096 bytes, any number of lines, never a NUL (the pad)."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return False
    try:
        encoded = raw.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(encoded) <= VALUE_MAX_BYTES


def pad(value: str) -> str:
    """The value as base64 of exactly PADDED_BYTES bytes: its UTF-8 then NULs. Same length for every value."""
    if not valid_value(value):
        raise ValueError("invalid secret view value")
    raw = value.encode("utf-8")
    return base64.b64encode(raw + b"\x00" * (PADDED_BYTES - len(raw))).decode("ascii")


def unpad(padded: str) -> str:
    """The phone's side of `pad`: the reply's bytes up to the first NUL."""
    return base64.b64decode(padded, validate=True).split(b"\x00", 1)[0].decode("utf-8")
