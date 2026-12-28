"""The admitted message is stored once, before its turn's output, whatever Cursor echoes."""
import json
from pathlib import Path
import shlex
import uuid

import pytest

from tests.test_cursor_provider import Pane, last_line, normalized, recorded


def user(text):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


@pytest.mark.parametrize("echo", ["absent", "empty", "unrelated", "matching", "late", "twice"])
def test_cursor_records_admitted_input_before_output(tmp_path, echo):
    answer, result = recorded("cursor_auto.ndjson")[3:]

    def script(text):
        records = {"absent": [answer, result], "empty": [user(""), answer, result],
                   "unrelated": [user("other"), answer, result], "matching": [user(text), answer, result],
                   "late": [answer, user(text), result], "twice": [user(text), answer, user(text), result]}[echo]
        return "printf '%s\\n' " + " ".join(shlex.quote(json.dumps(record)) for record in records)

    # The prompt is the last argument. Each of the two turns can only echo its own.
    agent = tmp_path / "agent"
    agent.write_text('#!/bin/bash\ncase "${!#}" in\n' + "".join(f"{text}) {script(text)} ;;\n" for text in ("one", "two"))
                     + "*) exit 2 ;;\nesac\n")
    agent.chmod(0o700)
    (tmp_path / "stub-state").mkdir()
    pane = Pane(tmp_path, agent, Path("/tmp") / f"cursor-{uuid.uuid4().hex}.sock")
    try:
        for n, text in enumerate(("one", "two"), 1):
            pane.paste(text)
            pane.wait(lambda: f"─ #{n} done" in pane.capture() and last_line(pane) == "›")
        pane.paste("/exit")
        pane.wait(pane.dead)
        stored = pane.records()
    finally:
        pane.close()

    events = normalized(stored)
    turn = lambda text: [("USER", text), ("ASSIST_TEXT", "OK"), ("SYSTEM", "Worked for 1s")]
    assert [(e["kind"], e["text"]) for e in events
            if e["kind"] in ("USER", "ASSIST_TEXT") or e["raw"].get("subtype") == "turn-summary"] == turn("one") + turn("two")
    identities = [(e["raw"]["jsonl_record_uuid"], e["raw"]["jsonl_event_index"]) for e in events]
    assert len(set(identities)) == len(events)
    assert [(e["raw"]["jsonl_record_uuid"], e["raw"]["jsonl_event_index"]) for e in normalized(stored)] == identities
