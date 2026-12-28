"""A turn ends as its result says, also when Cursor leaves the result line without a line end."""
import json
from pathlib import Path
import shlex
import uuid

import pytest

from tests.test_cursor_provider import Pane, last_line, normalized, recorded

FAILED = {"type": "result", "subtype": "error", "is_error": True, "duration_ms": 5, "result": "private text"}


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_cursor_result_without_a_line_end_still_ends_its_turn(tmp_path, outcome):
    answer, result = recorded("cursor_auto.ndjson")[3:]
    result = result if outcome == "success" else FAILED
    agent = tmp_path / "agent"
    agent.write_text(f"#!/bin/bash\nprintf '%s\\n' {shlex.quote(json.dumps(answer))}\nprintf '%s' {shlex.quote(json.dumps(result))}\n")
    agent.chmod(0o700)
    (tmp_path / "stub-state").mkdir()
    pane = Pane(tmp_path, agent, Path("/tmp") / f"cursor-{uuid.uuid4().hex}.sock")
    try:
        pane.paste("one")
        pane.wait(lambda: any(mark in pane.capture() for mark in ("─ #1 done", "! #1 ")) and last_line(pane) == "›")
        shown = pane.capture()
        pane.paste("/exit")
        pane.wait(pane.dead)
        stored = pane.records()
    finally:
        pane.close()

    results = [record for record in stored if record.get("type") == "result"]
    failures = [record for record in stored if record.get("event") == "turn_failed"]
    summaries = [event["text"] for event in normalized(stored) if event["raw"].get("subtype") == "turn-summary"]
    if outcome == "success":
        assert "─ #1 done" in shown and not failures
        assert [record["usage"] for record in results] == [result["usage"]]
        assert summaries == ["Worked for 1s"]
    else:
        assert "! #1 other" in shown and len(failures) == 1
        assert [(record["subtype"], record["is_error"], record["duration_ms"]) for record in results] == [("error", True, 5)]
        assert "private text" not in json.dumps(stored) and not summaries
