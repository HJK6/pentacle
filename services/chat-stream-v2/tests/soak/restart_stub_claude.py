#!/usr/bin/env python3
"""Stub Claude CLI for the daemon restart-continuity matrix.

Launched through the real tuple path (`--claude-bin`), so it receives the same
argv as Claude (`--session-id <id>` ...) inside a real tmux pane. It renders
the bypass-mode composer chrome the readiness predicate expects, accepts one
bracketed paste + Enter per submission, and appends a USER record to the
transcript the daemon recorded for this seat (held open, as Claude does).

Control is file based so the harness can drive each stage deterministically:

  $RESTART_STUB_CONTROL/mode       normal | hold_ready | withhold_user | busy_user | exit_at_launch | stall | answer
  $RESTART_STUB_CONTROL/answer_s   how long a turn lasts in mode `answer`, which ends every turn like Claude
  $RESTART_STUB_CONTROL/release    created by the harness to end a hold
  $RESTART_STUB_CONTROL/<session>.booting   written while holding readiness
  $RESTART_STUB_CONTROL/<session>.pasted    written when a submission is held
  $RESTART_STUB_CONTROL/<session>.inputs    one JSON line per received submission
  $RESTART_STUB_CONTROL/stub.lease          held by the harness; the stub exits once it is released

`--resume <id>` (the real resume path) reuses that native session id, so the
resumed seat appends to the transcript the first generation wrote.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import termios
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

CONTROL = Path(os.environ["RESTART_STUB_CONTROL"])
TRANSCRIPT_DIR = Path(os.environ["RESTART_STUB_TRANSCRIPT_DIR"])
SESSION = os.environ.get("PENTACLE_TMUX_SESSION") or os.environ.get("PENTACLE_STREAM_ID", "unknown").split(":")[-1]
_ESC = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _mode() -> str:
    try:
        return (CONTROL / "mode").read_text().strip() or "normal"
    except OSError:
        return "normal"


def _wait_release() -> None:
    while not (CONTROL / "release").exists():
        time.sleep(0.05)


def _exit_with_harness() -> None:
    """Exit once the harness releases its lease. The kernel releases it when the
    harness dies by any signal, so the stub never outlives its harness."""
    try:
        lease = open(CONTROL / "stub.lease")
    except OSError:
        return  # no harness lease to follow

    def watch() -> None:
        fcntl.flock(lease, fcntl.LOCK_SH)
        os._exit(0)
    threading.Thread(target=watch, daemon=True).start()


def _chrome() -> None:
    # Like Claude, request bracketed paste so a multi-line paste arrives as one submission.
    sys.stdout.write("\x1b[?2004h\n" + "─" * 40 + "\n❯\n" + "─" * 40 + "\n  ⏵⏵ bypass permissions on\n")
    sys.stdout.flush()


def main() -> int:
    _exit_with_harness()
    argv = sys.argv[1:]
    # `claude --resume <id>` continues the same native session (and transcript).
    flag = next((f for f in ("--session-id", "--resume") if f in argv), None)
    session_id = argv[argv.index(flag) + 1] if flag else uuid.uuid4().hex
    try:
        attrs = termios.tcgetattr(0)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(0, termios.TCSANOW, attrs)
    except termios.error:
        pass
    mode = _mode()
    if mode == "exit_at_launch":
        # The provider process fails before it is ready (no login, CLI error).
        sys.stderr.write("Claude stub: provider unavailable\n")
        return 3
    if mode == "stall":
        # The provider starts but never reaches its ready composer.
        while True:
            time.sleep(3600)
    if mode == "hold_ready":
        (CONTROL / f"{SESSION}.booting").write_text(str(os.getpid()))
        sys.stdout.write("Claude stub booting...\n")
        sys.stdout.flush()
        _wait_release()
    _chrome()
    transcript = None
    pending: list[str] = []
    for raw in sys.stdin:
        # A restart can leave a paste in the composer before Enter. Its close
        # and the next paste's open can share a line. Wait for the last open
        # to close before recording the submission, preserving interior lines.
        if pending or "\x1b[200~" in raw:
            pending.append(raw)
            if "\x1b[201~" not in raw.rsplit("\x1b[200~", 1)[-1]:
                continue
            raw, pending = "".join(pending), []
        text = _ESC.sub("", raw).replace("\r", "").strip()
        if not text:
            continue
        with open(CONTROL / f"{SESSION}.inputs", "a", encoding="utf-8") as log:
            log.write(json.dumps({"at": time.time(), "pid": os.getpid(), "text": text}) + "\n")
        if mode == "withhold_user":
            (CONTROL / f"{SESSION}.pasted").write_text(text)
            _wait_release()
        if transcript is None:
            TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
            transcript = open(TRANSCRIPT_DIR / f"{session_id}.jsonl", "a", encoding="utf-8")
        record = {
            "type": "user", "sessionId": session_id, "uuid": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "cwd": os.getcwd(), "message": {"role": "user", "content": text},
        }
        if mode == "busy_user":
            # Queue chrome from tests/test_submission_predicates.py.
            sys.stdout.write(f"❯ {text}\n  ctrl+x ctrl+s to send now\n")
            _chrome()
            # Like Claude: the enqueue record when queued, then the
            # queued_command attachment (here at once, as before).
            transcript.write(json.dumps({
                "type": "queue-operation", "operation": "enqueue", "sessionId": session_id,
                "timestamp": record["timestamp"], "content": text,
            }) + "\n")
            queued = {**record, "type": "attachment", "attachment": {
                "type": "queued_command", "prompt": text, "origin": {"kind": "human"},
            }}
            del queued["message"]
            transcript.write(json.dumps(queued) + "\n")
            transcript.flush()
            _wait_release()
            mode = "normal"
            record.update(type="assistant", uuid=str(uuid.uuid4()), timestamp=datetime.now(timezone.utc).isoformat(),
                          message={"role": "assistant", "content": [{"type": "text", "text": "Held turn finished"}]})
        transcript.write(json.dumps(record) + "\n")
        transcript.flush()
        if _mode() == "answer":
            time.sleep(float((CONTROL / "answer_s").read_text()))
            transcript.write(json.dumps({**record, "type": "assistant", "uuid": str(uuid.uuid4()),
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "message": {"role": "assistant", "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "Turn finished"}]}}) + "\n")
            transcript.flush()
        sys.stdout.write(f"> {text[:60]}\n")
        _chrome()
    while True:  # keep the seat alive like an idle TUI after stdin closes
        time.sleep(3600)


if __name__ == "__main__":
    sys.exit(main())
