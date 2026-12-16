"""Credential metadata projection for session acknowledgements."""

from __future__ import annotations


def public_session_reply(response: dict[str, object]) -> dict[str, object]:
    """Drop credential metadata from CLI write acknowledgements."""
    public = dict(response)
    public.pop("pool_id", None)
    session = response.get("session")
    if isinstance(session, dict):
        private_fields = {"token_hash", "token_hash_version", "jsonl_path", "observer_binding", "account_binding"}
        public_session = {key: value for key, value in session.items() if key not in private_fields}
        usage = public_session.get("usage")
        if isinstance(usage, dict):
            public_session["usage"] = {key: value for key, value in usage.items() if key != "account_binding"}
        override = public_session.get("pool_override")
        if isinstance(override, dict):
            public_session["pool_override"] = {key: value for key, value in override.items() if key != "pool_id"}
        public["session"] = public_session
    return public




def public_usage(value: object) -> object:
    """Remove account binding from an outward usage snapshot."""
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key != "account_binding"}


def public_report(value: object) -> object:
    """Project report usage without changing its stored representation."""
    if not isinstance(value, dict):
        return value
    result = dict(value)
    if "usage_snapshot" in result:
        result["usage_snapshot"] = public_usage(result["usage_snapshot"])
    return result


def public_session_usage(row: dict[str, object]) -> dict[str, object]:
    result = dict(row)
    if "usage" in result:
        result["usage"] = public_usage(result["usage"])
    return result
