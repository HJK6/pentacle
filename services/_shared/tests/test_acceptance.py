"""One reading of the acceptance checks, shared by the daemon, the public workspace and the clients."""
from datetime import timedelta
import json
from pathlib import Path
import string

import pytest

from _shared import acceptance
from _shared.specs_parser import CHECK_ROWS, parse_work_facts
from _shared.work_observations import advance_observation

ROOT = Path(__file__).resolve().parents[3]
CASES = json.loads((ROOT / "pentacle-chat-core/tests/fixtures/acceptance-cases.json").read_text())["cases"]
HEAD = "---\nid: spec_demo__checks\ntitle: Checks\ncreated_at: 2026-01-01\n---\n"
PARKED = "## Tracking\n- parked: 2026-01-02 operator:decision — Wait for the keys.\n"


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_shared_cases(case):
    parsed = acceptance.parse_acceptance(case["text"], parked=case.get("parked", False))
    assert [{key: row[key] for key in ("title", "disposition")} for row in parsed["rows"]] == case["rows"]
    assert (parsed["counts"], parsed["error"]) == (case["counts"], case["error"])
    lines = case["text"].splitlines()
    assert all("[" in lines[row["line"] - 1] for row in parsed["rows"])
    findings = acceptance.unresolved(case["text"])
    assert (not findings) is case["complete"]
    if findings:
        said = acceptance.explain("spec_demo__checks", findings)
        assert "spec_demo__checks" in said and ("(waived: " in said or "## Acceptance Criteria" in said)


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_the_daemon_sends_totals_and_rows_from_one_reading(case):
    text = HEAD + (PARKED if case.get("parked") else "") + case["text"]
    facts = parse_work_facts(text, "", case["status"])
    counts, checks = case["counts"], facts.get("checks")
    if counts is None:  # Nobody can say what these checks are, so no number may look like progress.
        assert (facts["ac_checked"], facts["ac_total"], facts["criteria"], checks) == (None, None, [], None)
        assert facts["acceptance_error"] == case["error"]
        return
    listed = case["error"] != "missing"
    assert {key: checks[key] for key in counts} == counts
    assert facts["ac_total"] == (counts["total"] if listed else None)
    assert facts["ac_checked"] == (counts["passed"] + counts["waived"] if listed else None)
    assert checks["listed"] == len(facts["criteria"]) == min(CHECK_ROWS, counts["total"])
    left = [row for row in case["rows"] if row["disposition"] not in ("done", "waived")]
    assert [row for row in facts["criteria"] if row["disposition"] not in ("done", "waived")] == left
    assert facts["criteria"] == [row for row in case["rows"] if row in facts["criteria"]]


PLACES = ["## Backup {} restore", "### Backup {} restore", "{} restore", "- {} restore", "1. {} restore", "> {} restore",
          "- Backup {} restore", "Backup {} restore", "| Backup | {} |"]


@pytest.mark.parametrize("sign", ["", *string.punctuation, "a", "7", "é", "—"])
def test_no_neighbour_hides_a_box(sign):
    """Every sign of the keyboard directly before, after and around the box."""
    for place in PLACES:
        for before, after in {(sign, ""), ("", sign), (sign, sign)} - {("`", "`")}:  # That is code.
            line = place.format(before + "[ ]" + after)
            found = acceptance.unresolved(f"## Acceptance Criteria\n- [x] One\n\n{line}\n\n- [ ] Below\n")
            assert [row.split(" “")[0] for row in found] == ["line 4", "line 6"], line
            for mark in "x", "?", "":  # A main heading with any box ends nothing, unless it is a link.
                line = f"## Backup {before}[{mark}]{after} restore"
                found = acceptance.unresolved(f"## Acceptance Criteria\n- [x] One\n{line}\n- [ ] Below\n")
                assert ("Below" in str(found)) is not after.startswith("("), line


def test_the_public_workspace_carries_the_same_parser():
    assert (ROOT / "process/scripts/acceptance.py").read_bytes() == Path(acceptance.__file__).read_bytes()


def test_one_function_knows_day_and_setting(monkeypatch):
    start = acceptance.RULE_START
    for setting, day, holds in [("", start, True), ("", start - timedelta(days=1), False), ("", None, True),
                                ("", "soon", True), ("off", start, False), ("off", None, False)]:
        monkeypatch.setenv("PENTACLE_COMPLETION_CHECKS", setting)
        assert acceptance.applies(day and str(day)) is holds
        assert acceptance.judge("no checks", day and str(day))[not holds] != []


def observe(previous, facts, digest, now):
    return advance_observation("spec_demo__checks", previous, {
        "quality": "fresh", "facts": facts, "source_hash": digest, "path": "/fixture"}, now=now, settle_s=0, sweep=True)


def test_reading_an_unchanged_file_with_a_new_parser_is_no_activity():
    text = HEAD + "## Acceptance Criteria\n- [x] One\n- [ ] Two (waived: no phone part)\n"
    now = parse_work_facts(text, "", "in_progress")
    # What the former parser stored for the same file: the template example counted, no totals by result.
    before = {key: value for key, value in now.items() if key not in ("checks", "_acceptance_version")}
    before |= {"ac_checked": 1, "criteria": []}
    record, _ = observe(None, before, "same", 1)
    reread, change = observe(record, now, "same", 2)
    assert change is None and reread["progress_at"] is None
    assert reread["member"]["checks"]["waived"] == 1 and reread["member"]["ac_checked"] == 2
    # An edit made before the first new reading cannot tell a pass from a waiver.
    _, change = observe(record, now, "edited", 2)
    assert "ac_waived" not in change["prior"] and change["next"]["ac_waived"] == 1
    # A change beyond the rows that are sent is a change too.
    many = HEAD + "## Acceptance Criteria\n" + "- [x] Done\n" * 40
    first, _ = observe(None, parse_work_facts(many + "- [ ] Last (waived: no screen)\n", "", "in_progress"), "a", 1)
    second, change = observe(first, parse_work_facts(many + "- [x] Last\n", "", "in_progress"), "b", 2)
    assert second["member"]["obs_rev"] == 2 and (change["prior"]["ac_waived"], change["next"]["ac_waived"]) == (1, 0)
    # From then on it can.
    _, change = observe(reread, parse_work_facts(text.replace("- [ ] Two (waived: no phone part)", "- [x] Two"), "", "in_progress"), "edited", 3)
    assert (change["prior"]["ac_waived"], change["next"]["ac_waived"]) == (1, 0)
