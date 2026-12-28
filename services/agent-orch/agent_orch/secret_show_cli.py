"""Ask for one inline phone reveal. The CLI never calls AWS or prints the RPC response."""
from __future__ import annotations

import asyncio
import json
import os

from _shared import secret_view as sv
from . import prompt_protocol


def build_view_envelope(name, producer):
    return prompt_protocol.build_envelope(
        title=sv.TITLE, body=sv.BODY, response_mode="single_choice",
        raw_options=[prompt_protocol.parse_option_json(json.dumps(sv.DECLINE))],
        card={"v": 1, "kind": "input", "subkind": sv.SUBKIND, sv.CARD_KEY: {"store": "ssm", "name": name}},
        producer_stream_id=producer)


def show_command(args, *, ask_once, load_config, credential_unavailable):
    if not sv.valid_parameter_path(args.name):
        print(json.dumps({"type": "secret.show.error", "ok": False, "error_code": "secret_view_request_invalid"}))
        return 2
    producer = (getattr(args, "from_stream_id", None) or os.environ.get("PENTACLE_STREAM_ID")
                or os.environ.get("AGENT_ORCH_STREAM_ID"))
    envelope = build_view_envelope(args.name, producer)
    qid = envelope["question_id"]
    payload = {"type": "prompt.ask", "envelope": envelope,
               "actions": prompt_protocol.notification_actions(envelope), "severity": "info"}
    try:
        response = asyncio.run(ask_once(load_config(), payload, timeout=30.0))
    except credential_unavailable:
        raise
    except Exception:
        response = {}
    if isinstance(response, dict) and response.get("error_code") == "secret_view_name_not_allowed":
        print(json.dumps({"type": "secret.show.error", "ok": False, "question_id": qid,
                          "error_code": "secret_view_name_not_allowed", "message": "Viewing this entry is not allowed."}))
        return 1
    if not isinstance(response, dict) or response.get("type") not in ("prompt.ask.ok", "prompt.ask.held"):
        print(json.dumps({"type": "secret.show.error", "ok": False, "question_id": qid,
                          "error_code": "secret_view_unavailable"}))
        return 1
    print(json.dumps({"type": "secret.show.ok", "ok": True, "question_id": qid, "state": "requested"}))
    return 0
