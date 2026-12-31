"""Run the opt-in functional probe in the installation's own interpreter."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

CLAUDE_QUESTIONS = ("claude_folder_trust_required", "claude_permission_mode_required")


def probe(snapshot):
    from .discovery import run
    providers = [("claude", "--claude-bin"), ("codex", "--codex-bin"),
                 ("gemini", "--gemini-bin"), ("cursor", "--cursor-agent-bin")]
    proc = snapshot.daemon_process
    if proc is None:
        return "fail"
    provider = next((name for name, option in providers if proc.option(option)), None)
    if provider is None:
        return "fail"
    result = run([snapshot.python, Path(__file__).resolve(), provider], timeout=155,
                 cwd=snapshot.root, env=snapshot.cli_environment())
    try:
        value = json.loads(result.stdout)
        if result.returncode == 0 and value == {"replied": True, "closed": True}:
            return "ok"
        if result.returncode != 0 and isinstance(value, dict) and value.get("reason") in CLAUDE_QUESTIONS:
            return value["reason"]
    except ValueError:
        pass
    return "fail"


def _main(provider):
    import asyncio
    import uuid
    from agent_orch.config import load_config
    from agent_orch.wsclient import _operator_envelope_rpc, inspect_stream_once, spawn_catalog_get_once, spawn_once

    config = load_config()
    deadline = time.monotonic() + 120
    stream_id = None
    replied, closed = False, False
    question = None
    request_id = "doctor-" + uuid.uuid4().hex
    try:
        catalog = asyncio.run(spawn_catalog_get_once(config, timeout=10))
        profile = catalog.get("profiles", {}).get("test_prompt", {}).get(provider)
        # A diagnostic must not fall back to the ordinary work profile when
        # the deployment has no usable test tuple or has disabled this provider.
        if (not isinstance(profile, list) or len(profile) != 2
                or not isinstance(profile[0], str) or not profile[0]
                or profile[1] != ("default" if provider in ("gemini", "cursor") else "low")):
            return replied, closed
        payload = {"host": config.host_id, "provider": provider, "parent_stream_id": None,
                   "role": None, "phase": None, "visibility": "hidden", "request_id": request_id,
                   "idempotency_key": request_id, "initial_prompt": "Reply with exactly PENTACLE_DOCTOR_OK.",
                   "objective": "Pentacle functional health check"}
        payload.update(model=profile[0], effort=profile[1])
        response = asyncio.run(spawn_once(config, payload, timeout=min(50, max(1, deadline - time.monotonic()))))
        if provider == "claude" and response.get("type") == "spawn.error" and response.get("error_code") in CLAUDE_QUESTIONS:
            question = response["error_code"]
        stream_id = response.get("stream_id") or (response.get("session") or {}).get("stream_id")
        if not stream_id or question:
            return replied, closed
        while time.monotonic() < deadline:
            value = asyncio.run(inspect_stream_once(config, stream_id, event_tail=30,
                              timeout=min(10, max(0.1, deadline - time.monotonic()))))
            audit = value.get("close_audit") or {}
            reason = audit.get("reason")
            code = reason.split(":", 1)[0] if isinstance(reason, str) else None
            question = code if provider == "claude" and code in CLAUDE_QUESTIONS else None
            if question or (value.get("session") or {}).get("status") == "closed":
                break
            for event in value.get("recent_events", []):
                if event.get("kind") == "ASSIST_TEXT" and "PENTACLE_DOCTOR_OK" in str(event.get("text") or ""):
                    replied = True
                    break
            if replied:
                break
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    finally:
        if stream_id:
            try:
                host, session = stream_id.split(":", 1)
                payload = {"type": "close", "request_id": "doctor-close-" + uuid.uuid4().hex,
                           "host": host, "session_name": session, "reason": "pentacle_doctor_cleanup",
                           "operator_confirm": True, "force": True}
                # The ordinary close helper uses legacy bearer transport.
                # A doctor uses the configured desktop v2 credential and the
                # existing connection-bound operator proof for its own session.
                response = asyncio.run(_operator_envelope_rpc(config, payload, caller=None, prefix="close", timeout=20))
                closed = response.get("type") == "close.ok"
            except Exception:
                closed = False
        result = {"replied": replied, "closed": closed}
        if question:
            result["reason"] = question
        print(json.dumps(result))
    return replied, closed


if __name__ == "__main__":
    try:
        replied, closed = _main(sys.argv[1])
        raise SystemExit(0 if replied and closed else 1)
    except Exception:
        # No provider text, session contents or connection details are forwarded.
        raise SystemExit(1)
