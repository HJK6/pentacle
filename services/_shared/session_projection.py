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


