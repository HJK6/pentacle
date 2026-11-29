"""Prove each contract case detects a source fault in a scratch checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[2]
REPO = SERVICE.parents[1]


@dataclass(frozen=True)
class Fault:
    node: str
    source: str
    before: str
    after: str
    assertion: str


FAULTS = {
    "C1": Fault(
        "test_protocol.py::test_c1_handshake_and_errors", "server.py",
        '            frames[0].setdefault("request_id", request_id)\n',
        '            frames[0].setdefault("request_id", request_id)\n'
        '        if verb == "hello" and len(frames) > 1 and frames[1].get("type") == "snapshot":\n'
        '            frames.insert(0, dict(frames[1]))\n',
        "C1 expected the correlated hello immediately after welcome",
    ),
    "C2": Fault(
        "test_lifecycle.py::test_c2_session_lifecycle", "spawnctl.py",
        '                if session is not None:\n                    return {\n'
        '                        "type": "spawn.ok", "ok": True,\n',
        '                if session is not None:\n'
        '                    await self._tmux_for(host).run(\n'
        '                        "new-window", "-d", "-t", f"={recorded_name}:", "sleep", "30",\n'
        '                    )\n'
        '                    return {\n                        "type": "spawn.ok", "ok": True,\n',
        "C2 spawn replay changed the whole-server pane census",
    ),
    "C3": Fault(
        "test_send.py::test_c3_send_lands_once", "comms.py",
        '"receipt_id": receipt_id, "delivery": delivery,\n            "submission_confirmed": submission_confirmed,',
        '"receipt_id": receipt_id, "delivery": delivery,\n            "submission_confirmed": False,',
        "C3 send reply lost confirmation",
    ),
    "C4": Fault(
        "test_send.py::test_c4_overlapping_send_and_disconnected_initiator", "store.py",
        "OR (? != '' AND optimistic_id=? AND display_text=?",
        "OR (? = '' AND optimistic_id=? AND display_text=?",
        "C4 overlapping physical request did not coalesce",
    ),
    "C5": Fault(
        "test_send.py::test_c5_honest_send_failure", "comms.py",
        'if confirmation_pending:\n                result.update({\n                    "do_not_resubmit": True,',
        'if confirmation_pending:\n                result.update({\n                    "do_not_resubmit": False,',
        "C5 send was not honestly marked unconfirmed",
    ),
    "C6": Fault(
        "test_events.py::test_c6_append_and_live_identity", "ingest.py",
        '        await broadcast({"type": "chat.event", "event": projected[0]})\n',
        '        await broadcast({"type": "chat.event", "event": projected[0]})\n'
        '        if corrected.get("kind") == "ASSIST_TEXT":\n'
        '            last_text = getattr(append_ingested_event, "_fault_last_text", {})\n'
        '            if last_text.get(stream_id) == corrected.get("text"):\n'
        '                await broadcast({"type": "chat.event", "event": projected[0]})\n'
        '            last_text[stream_id] = corrected.get("text")\n'
        '            append_ingested_event._fault_last_text = last_text\n',
        "C6 live event prefix through the sentinel differs",
    ),
    "C7": Fault(
        "test_events.py::test_c7_history_and_reconnect", "server.py",
        '        preview["text"] = prefix + suffix\n',
        '        preview["text"] = ("x" + prefix[1:] if prefix else prefix) + suffix\n',
        "C7 preview did not retain a nonempty prefix of the original text",
    ),
    "C7-cursor": Fault(
        "test_events.py::test_c7_history_and_reconnect", "server.py",
        "                _page_composite = self._composite_for(stream_id)\n",
        "                if before_daemon_seq is not None:\n"
        "                    page = [{key: value for key, value in row.items() if key != 'timestamp'}\n"
        "                            for row in page]\n"
        "                _page_composite = self._composite_for(stream_id)\n",
        "C7 reconstructed history is not client consumable",
    ),
    "C8": Fault(
        "test_lifecycle.py::test_c8_restart_continuity", "server.py",
        '"sessions": snapshot_sessions,',
        '"sessions": [],',
        "C8 first snapshot did not restore exactly the surviving fixture seat",
    ),
    "C9": Fault(
        "test_send.py::test_c9_send_receipts_across_restart", "comms.py",
        '"delivery": winner_delivery,\n            "submission_confirmed": winner_confirmed,',
        '"delivery": "accepted",\n            "submission_confirmed": winner_confirmed,',
        "C9 acknowledged replay lost its landed state",
    ),
    "C10": Fault(
        "test_seat_auth.py::test_c10_retired_seat_is_fenced", "server.py",
        'raise VerbError("compact_self_only", "compact requires the calling seat\'s token")',
        'raise VerbError("unknown_session", "compact requires the calling seat\'s token")',
        "C10 a retired token could still compact",
    ),
    "C11": Fault(
        "test_seat_auth.py::test_c11_authenticated_tell_is_deduplicated", "comms.py",
        '\n            return {**prior["reply"], "duplicate": True}',
        '\n            return {**prior["reply"], "duplicate": False}',
        "C11 identical tell was not recognized as a duplicate",
    ),
    "C12": Fault(
        "test_pressure.py::test_c12_slow_consumer_isolation", "server.py",
        '        verb = str(msg.get("type") or "")\n        request_id = msg.get("request_id")\n',
        '        verb = str(msg.get("type") or "")\n        request_id = msg.get("request_id")\n'
        '        if verb == "send":\n'
        '            backlogged = [peer for peer, queue in self._client_send_queues.items()\n'
        '                          if peer is not websocket and queue.qsize() >= 8]\n'
        '            for peer in backlogged:\n'
        '                self._drop_slow_consumer(peer)\n',
        "C12 stalled subscriber was evicted before healthy completion",
    ),
    "C13": Fault(
        "test_summary_history_identity.py::test_inventory_and_snapshot_report_same_summary_source_identity",
        "sessions.py",
        '        result["summary_source_event"] = {"daemon_seq": source_seq}\n',
        '        result["summary_source_event"] = {"daemon_seq": source_seq - 1}\n',
        "C13 list_sessions summary source differs from its durable event",
    ),
    "C14": Fault(
        "test_summary_history_identity.py::test_history_reply_carries_selected_generation_after_same_stream_reopens",
        "server.py",
        '    if session_generation:\n        envelope["session_generation"] = session_generation\n',
        '    if session_generation and complete:\n        envelope["session_generation"] = session_generation\n',
        "C14 history frame lost its lifecycle generation",
    ),
}


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args])


def _run(service, output, name, nodes, workers):
    junit = output / f"{name}.xml"
    log = output / f"{name}.log"
    env = dict(os.environ)
    for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)
    with log.open("wb") as stream:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--tb=short", "--timeout-method=signal",
             "-p", "no:rerunfailures", "-n", str(workers), "--max-worker-restart=0",
             f"--junitxml={junit}", *nodes],
            cwd=service, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=300,
        )
    return result.returncode, ET.parse(junit).findall(".//testcase")


def _assert_baseline(result, selected):
    code, cases = result
    names = {FAULTS[case].node.split("::")[1] for case in selected}
    if code != 0 or len(cases) != len(names) or {node.get("name") for node in cases} != names:
        raise RuntimeError("the unchanged contract cases did not all pass")
    if any(len(node) for node in cases):
        raise RuntimeError("the unchanged contract cases included a failure, error or skip")


def _fault(service, output, case, fault, identity):
    path = service / fault.source
    original = path.read_bytes()
    source = original.decode("utf-8")
    if source.count(fault.before) != 1:
        raise RuntimeError(f"{case}: fault anchor does not apply exactly once in {fault.source}")
    path.write_bytes(source.replace(fault.before, fault.after, 1).encode("utf-8"))
    try:
        patch = _git(service, "diff", "--", fault.source)
        if not patch:
            raise RuntimeError(f"{case}: fault did not change the subject")
        (output / f"{case}.diff").write_bytes(patch)
        code, cases = _run(service, output, case, [f"tests/contract/{fault.node}"], 0)
    finally:
        path.write_bytes(original)
    failure = cases[0].find("failure") if len(cases) == 1 else None
    detected = (
        code == 1 and failure is not None
        and cases[0].get("name") == fault.node.split("::")[1]
        and cases[0].find("error") is None
        and fault.assertion in failure.get("message", "")
        and failure.get("message", "").startswith("AssertionError")
    )
    return {**identity, "case": case, "node": f"tests/contract/{fault.node}",
            "patch_sha256": hashlib.sha256(patch).hexdigest(), "detected": detected,
            "assertion": failure.get("message") if failure is not None else None, "returncode": code}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True, help="new directory outside the checkout")
    parser.add_argument("--case", choices=FAULTS, action="append", help="select a fault (default: all)")
    args = parser.parse_args()
    output = args.evidence.resolve()
    if output.is_relative_to(REPO):
        parser.error("--evidence must be outside the checkout")
    if _git(REPO, "status", "--porcelain"):
        parser.error("the subject checkout must be clean")
    selected = args.case or list(FAULTS)
    if len(selected) != len(set(selected)):
        parser.error("each --case must be unique")
    output.mkdir(parents=True)
    commit = _git(REPO, "rev-parse", "HEAD").decode().strip()
    main_ref = "refs/remotes/origin/main"
    main_commit = _git(REPO, "rev-parse", main_ref).decode().strip()
    public_base = _git(REPO, "merge-base", commit, main_commit).decode().strip()
    identity = {"base_commit": commit, "public_base": public_base,
                "runner": platform.platform(), "python": platform.python_version()}
    lines = output / "detections.jsonl"
    with tempfile.TemporaryDirectory(prefix="chat-contract-faults-") as temporary, lines.open("w") as receipt:
        checkout = Path(temporary) / "checkout"
        _git(REPO, "clone", "--quiet", "--local", "--no-hardlinks", "--no-checkout", str(REPO), str(checkout))
        _git(checkout, "update-ref", main_ref, main_commit)
        _git(checkout, "checkout", "--quiet", "--detach", commit)
        service = checkout / SERVICE.relative_to(REPO)
        nodes = list(dict.fromkeys(f"tests/contract/{FAULTS[case].node}" for case in selected))
        _assert_baseline(_run(service, output, "unchanged", nodes, 2), selected)
        green = True
        for case in selected:
            record = _fault(service, output, case, FAULTS[case], identity)
            receipt.write(json.dumps(record) + "\n")
            receipt.flush()
            print(f"{case}: {'detected' if record['detected'] else 'failed detection'}", flush=True)
            green &= record["detected"]
    return 0 if green else 1


if __name__ == "__main__":
    sys.exit(main())
