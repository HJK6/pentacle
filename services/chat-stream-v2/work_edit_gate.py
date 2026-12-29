"""One uncached edit decision per verified edit call. No work or seat writes."""
from __future__ import annotations

import asyncio
from collections import Counter
import json
import logging
from pathlib import Path
import re
import shlex
import time
import uuid

from store_watch_wake import _session
from store_work_index import _state_conn
from work_attendance import attendance_desk_conn, attendance_ids
from work_owed import _observation

log = logging.getLogger("chat_streamd_v2.edit_gate")
ROUTES = ("account", "bare", "peer", "resume", "handoff", "no-connectors", "codex")


def attendance(conn, stream, generation, provider):
    row = _session(conn, stream)
    if (not row or row["session_generation"] != generation or row["status"] != "open"
            or row["provider"] != provider):
        return None, {}, "seat_unknown"
    role = "desk" if attendance_desk_conn(conn) == (stream, generation) else row["role"]
    state = _state_conn(conn)
    if not state.get("available"):
        return role, {}, "index_unavailable"
    items = {key: _observation(conn, state, key) for key in sorted(attendance_ids(row))}
    statuses = {key: value["status"] for key, value in items.items()}
    if "in_progress" in statuses.values():
        return role, statuses, "in_progress"
    if any(not value["known"] for value in items.values()):
        return role, statuses, "item_unknown"
    return role, statuses, "not_started" if items else "no_item"


def guidance(stream, role, statuses, fleet):
    if role == "qa":
        return "Review in a new separate clone without a remote."
    if role == "desk":
        return "Commission a lead for this work."
    if "analysis" in statuses.values() or (role == "planner" and not statuses):
        return "Prepare outside a code repository or ask the item's owner to start it."
    if statuses:
        return "Ask your parent or the front desk to resume the item."
    assign = "agent-orch spec assign " + shlex.quote(stream)
    if not fleet:
        return ("In the process workspace, pick an existing item and follow the move to in_progress in "
                "process/README.md, or create a new item with your own name, title and summary.\n"
                "python3 scripts/new_work_item.py example change --status in_progress "
                "--title 'Example change' --summary 'Implement the requested change.'\n"
                f"{assign} spec_example__change")
    # Read the exact revisions required by the publisher from the selected local folder.
    move = ('import hashlib,json,pathlib,sys; p=pathlib.Path(sys.argv[1]); '
            'print(json.dumps(dict(item_id="spec_"+p.name.replace("-","_"),status="in_progress",'
            'expected={str(f):hashlib.sha256(f.read_bytes()).hexdigest() '
            'for f in (p/"spec.md",p/"summary.md")})))')
    return ("Create or pick the item. In the memory workspace set item to its current folder, then run\n"
            f'python3 -c {shlex.quote(move)} "$item" | python3 scripts/memory_client.py move && '
            f'{assign} "spec_$(printf %s "${{item##*/}}" | tr - _)"')


def configuration(path, memory):
    try:
        mode = path.read_text().strip() if path else "observe"
    except FileNotFoundError:
        mode = "observe"
    if mode not in ("observe", "enforce"):
        return "off", (), False
    if not memory or not memory.is_dir():
        return mode, None, False
    # A bundled workspace is inside the product repository. Never exempt its parent.
    remotes = []
    if (memory / ".git").exists():
        from tools.edit_gate import origins
        remotes = origins(memory, None, time.monotonic() + 0.7)
    return mode, remotes, (memory / "scripts/memory_client.py").is_file()


class EditGate:
    def __init__(self, store, memory):
        self.store = store
        self.memory = memory
        database = getattr(store, "path", None)
        self.path = (Path(database).with_name("edit-gate.mode")
                     if isinstance(database, (str, Path)) and database and database != ":memory:" else None)
        self.counts = Counter()

    async def check(self, msg):
        reply = {"type": "work.edit.check.ok", "decision": "allow"}
        auth = msg.get("_auth_context") or {}
        stream = auth.get("stream_id") if auth.get("token_verified") else None
        route = msg.get("route") if msg.get("route") in ROUTES else "unknown"
        codex = route == "codex"
        role, statuses, remotes = None, {}, []
        try:
            mode, memory, fleet = await asyncio.to_thread(configuration, self.path, self.memory)
            reply["mode"] = "observe" if codex and mode != "off" else mode
            if mode == "off":
                return reply
            trees = msg["trees"]
            if not isinstance(trees, list) or not all(isinstance(tree, list) for tree in trees):
                raise ValueError("invalid trees")
            remotes = [remote for tree in trees for remote in tree]
            if any(not re.fullmatch(r"[^/@:?\s]+/[^@?#\s]+", remote) for remote in remotes):
                remotes = []
                raise ValueError("invalid repository")
            reason = "seat_unknown"
            if stream and auth.get("session_generation"):
                role, statuses, reason = await self.store.read_feature(
                    lambda conn: attendance(conn, stream, auth["session_generation"],
                                            "codex" if codex else "claude"), deadline_s=0.5)
                if msg.get("cause") in ("memory_unknown", "repository_unknown"):
                    reason = msg["cause"]
                elif memory is None:
                    reason = "memory_unknown"
                elif not set(remotes).difference(memory):
                    reason = "memory" if remotes else "no_remote"
            if not codex and reason in ("no_item", "not_started"):
                detail = ", ".join(f"{key} ({value})" for key, value in statuses.items())
                message = ("No work item in progress. " + detail + "\n" + guidance(stream, role, statuses, fleet))
                reply.update(decision="refuse" if mode == "enforce" else "allow",
                             message=message, review=role == "qa")
        except Exception as exc:
            log.warning("edit check unavailable (%s)", type(exc).__name__)
            reason, remotes = "check_error", []
        reply["reason"] = reason
        outcome = reply["decision"]
        if outcome == "allow" and reason in ("no_item", "not_started"):
            outcome = "would_refuse"
        self.counts[route + "." + outcome] += 1
        record = dict(seat=stream, role=role, route=route, origins=remotes,
                      reason=reason, mode=reply.get("mode"), outcome=outcome)
        if codex and outcome == "would_refuse":
            record["receipt"] = uuid.uuid4().hex
        log.info("edit_gate %s", json.dumps(record))
        return reply
