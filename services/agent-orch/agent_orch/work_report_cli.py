"""Read work evidence, optionally as the isolated publisher."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid

from .config import load_config
from . import wsclient
from .send_boundary import reader_identity_ready, send_frame

READER = "work-report-reader"
TOKEN_ENV = "PENTACLE_WORK_REPORT_READER_TOKEN"


async def _read(config, verb, fields, *, timeout):
    """One attempt bounded to twenty seconds, using the launcher's reader identity when present."""
    timeout = min(20.0, max(0.01, timeout))
    deadline = time.monotonic() + timeout
    prefix = {"work.report.get": "work-report", "work.item.seats": "work-seats", "work.lane.state": "work-lane",
              "work.wait.check": "work-wait", "work.release.certification": "work-certification"}[verb]
    request_id = f"{prefix}-{uuid.uuid4()}"
    try:
        async with asyncio.timeout(timeout):
            explicit = READER if TOKEN_ENV in os.environ else None
            identity = reader_identity_ready(explicit)
            hello = wsclient._rpc_hello(config, from_stream_id=explicit)
            async with wsclient.websockets.connect(config.ws_url, open_timeout=timeout, close_timeout=0,
                                                   max_size=wsclient.WEBSOCKET_MAX_SIZE) as ws:
                await send_frame(ws, hello, identity, config=config, explicit_from_stream_id=explicit, compact=False)
                await send_frame(ws, {"type": verb, "request_id": request_id, **fields}, identity, config=config,
                                 explicit_from_stream_id=explicit, compact=False)
                return await wsclient._read_rpc_response(ws, request_id, prefix=verb, deadline=deadline)
    except Exception:
        # Transport/auth details can contain URLs or secrets; keep the public
        # failure typed and bounded. No retry and no fall back to a seat token.
        return {"type": f"{verb}.error", "error_code": "unavailable", "request_id": request_id}


async def get_report(config, report_id: str, *, timeout: float = 20.0) -> dict:
    return await _read(config, "work.report.get", {"report_id": report_id}, timeout=timeout)


async def get_item_seats(config, spec_id: str, *, timeout: float = 20.0) -> dict:
    return await _read(config, "work.item.seats", {"spec_id": spec_id}, timeout=timeout)


def _main(argv, *, command, field, lookup, ok_type):
    parser = argparse.ArgumentParser(prog=command)
    parser.add_argument(field)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)
    response = asyncio.run(lookup(load_config(), getattr(args, field), timeout=args.timeout))
    print(json.dumps(response, separators=(",", ":")))
    return 0 if response.get("type") == ok_type else 1


def main(argv) -> int:
    return _main(argv, command="agent-orch report get", field="report_id", lookup=get_report,
                 ok_type="work.report.get.ok")


def seats_main(argv) -> int:
    return _main(argv, command="agent-orch work seats", field="spec_id", lookup=get_item_seats,
                 ok_type="work.item.seats.ok")


async def get_lane_state(config, lane_id, *, timeout=20.0):
    return await _read(config, "work.lane.state", {"lane_id": lane_id}, timeout=timeout)


async def get_certification(config, certification_id, *, timeout=20.0):
    return await _read(config, "work.release.certification", {"certification_id": certification_id}, timeout=timeout)


def certification_main(argv):
    return _main(argv, command="agent-orch work certification", field="certification_id",
                 lookup=get_certification, ok_type="work.release.certification.ok")


async def get_wait_check(config, check, *, timeout=20.0):
    return await _read(config, "work.wait.check", {"check": json.loads(check)}, timeout=timeout)


def wait_check_main(argv):
    return _main(argv, command="agent-orch work wait-check", field="check", lookup=get_wait_check,
                 ok_type="work.wait.check.ok")


def lane_state_main(argv):
    return _main(argv, command="agent-orch work lane-state", field="lane_id", lookup=get_lane_state,
                 ok_type="work.lane.state.ok")


def edit_check_main(argv):
    """Private hook transport. Require the current seat, even on loopback."""
    import sys
    from .role_baseline import resolve_memory_repo_path
    from .send_boundary import defer_stream_token, seat_only_config

    config = seat_only_config(load_config())
    if argv == ["--memory-root"]:
        print(resolve_memory_repo_path(config) or "")
        return 0
    fields = json.load(sys.stdin)
    payload = defer_stream_token({"type": "work.edit.check", "request_id": str(uuid.uuid4()),
        "route": fields["route"], "trees": fields["trees"], "cause": fields.get("cause")}, require=True)
    answer = asyncio.run(wsclient._one_shot_rpc(config, payload, prefix="work.edit.check", timeout=2))
    print(json.dumps(answer))
    return 0 if answer.get("type") == "work.edit.check.ok" else 1
