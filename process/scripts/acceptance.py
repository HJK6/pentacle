"""One reading of a work item's acceptance checks, and the rule for finished work.

Standard library only. process/scripts/acceptance.py is the same file, so the
public workspace runs without the daemon; a test keeps both copies equal.
pentacle-chat-core/tests/fixtures/acceptance-cases.json holds the expected
results that every reader and client shares.
"""
from __future__ import annotations

import os
import re
from datetime import date

# Raise when the same text can read differently, so stored results are read again.
VERSION = 1
# Work completed from this day on must have every check resolved. Older records only
# warn. PENTACLE_COMPLETION_CHECKS=off, or None here, turns the rule off.
RULE_START = date(2026, 12, 31)

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_SECTION = re.compile(r"^##[ \t]+Acceptance Criteria[ \t]*$", re.I)
_ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s")
# Any one-character mark, a missing one or stray spaces: an unknown mark is an open check, not a hidden one.
_BOX = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[(\s*[^\]\s\d]?\s*)\](?![(\[:])[ \t]*(.*)$")
_EXAMPLE = re.compile(r"(`+).*?\1|(?<!\w)([\"']).*?\2(?!\w)", re.S)
_TRACKED = re.compile(r"\btracked:\s*spec_[A-Za-z0-9_-]+\s*\((?:external_event|operator_action|new_scope)\)[\s.*_]*\Z")
_TEMPLATE = re.compile(r"(?:\*\*[^*]+\*\*\s*[—–:-]*\s*)?<[^<>]+>[\s.]*")
_EMPTY_REASONS = {"reason", "why", "tbd", "todo", "example"}
FIX = "Check it once it is verified, or end the row with (waived: why it does not apply)."


def rule_start() -> date | None:
    """The first completion day the rule holds for, or None while it is off."""
    return None if os.environ.get("PENTACLE_COMPLETION_CHECKS", "").strip().lower() == "off" else RULE_START


def _waiver(text: str) -> int | None:
    """Where the row's ``(waived: reason)`` starts, when it gives a reason. It is the last
    thing in the row, or it stands right after the bold label the row starts with."""
    end = len(text.rstrip(" \t\n.*_"))
    label = re.match(r"\*\*[^*]+\*\*[\s*_]*", text)
    for match in re.finditer(r"\(\s*waived:", text, re.I):
        start, depth, close = match.start(), 0, end - 1
        for index in range(start, end):
            depth += {"(": 1, ")": -1}.get(text[index], 0)
            if depth == 0:
                close = index
                break
        if text[close] != ")" or close != end - 1 and not (label and label.end() == start):
            continue
        reason = text[match.end():close].strip(" \t\n.*_")
        if (re.search(r"\w", reason) and not re.fullmatch(r"<[^<>]*>", reason)
                and reason.lower() not in _EMPTY_REASONS):
            return start
    return None


def _row(mark: str, body: str, line: int, parked: bool) -> dict:
    # Quoted and code examples decide nothing. Blank them in place, so offsets stay valid.
    declared = _EXAMPLE.sub(lambda match: " " * len(match[0]) if re.search("waived:|tracked:", match[0], re.I)
                            else match[0], body)
    waiver, tracked = _waiver(declared), _TRACKED.search(declared)
    cut = [at for at in (waiver, tracked and tracked.start()) if at is not None]
    text = body[:min(cut, default=len(body))].rstrip(" \t\n*_")
    checked, why = mark.lower() == "x", None
    if not text.strip() or _TEMPLATE.fullmatch(body.strip()):
        disposition, why = "open", "says nothing yet, write what is checked or delete the row"
    elif tracked and not checked:
        disposition = "tracked"
    elif waiver is not None:
        disposition = "waived"
    elif checked:
        disposition = "done"
    else:
        disposition = "parked" if parked else "open"
        if mark != " ":
            why = "has an unknown mark, use [ ] or [x]"
        elif re.search("waived", declared, re.I):
            why = "is open, a waiver counts only as (waived: reason) at the end of the row or right after its bold label"
    bold = re.match(r"\*\*(.+?)\*\*", body, re.S)
    title = " ".join((bold[1] if bold else text).split())
    return {"title": title if len(title) <= 120 else title[:119] + "…", "disposition": disposition, "line": line,
            "why": why or f"is {disposition}"}


def parse_acceptance(text: str, *, parked: bool = False) -> dict:
    """``{rows, counts, error}`` for the whole Acceptance Criteria section of a spec.

    A row runs over its wrapped lines. ``error`` is None, ``missing``, ``empty``,
    ``repeated`` (two sections) or ``unclosed`` (a code fence hides the rest).
    """
    rows, fence, sections, inside, group, current = [], None, 0, False, "", None

    def finish():
        nonlocal current
        if current:
            mark, body, line, custom = current
            rows.append(_row(mark, body, line, parked and custom))
        current = None

    for number, line in enumerate(text.splitlines(), 1):
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            finish()
            fence = marker[1]
            continue
        heading = re.match(r"^(#{1,6})[ \t]+(.*?)[ \t]*$", line)
        if heading:
            finish()
            if len(heading[1]) <= 2:
                inside, group = bool(_SECTION.match(line)), ""
                sections += inside
            elif len(heading[1]) == 3:
                group = heading[2]
            continue
        if not inside:
            continue
        box = _BOX.match(line)
        if box:
            finish()
            current = [box[1], box[2], number, group == "Custom"]
        elif current and line.strip() and not _ITEM.match(line) and line.lstrip()[0] not in ">|":
            current[1] += "\n" + line.strip()
        else:
            finish()
    finish()
    counts = {name: 0 for name in ("passed", "waived", "open", "tracked", "parked")}
    for row in rows:
        counts["passed" if row["disposition"] == "done" else row["disposition"]] += 1
    counts["total"] = len(rows)
    error = ("unclosed" if fence else "missing" if not sections else "repeated" if sections > 1
             else "empty" if not rows else None)
    return {"rows": rows, "counts": counts, "error": error}


_ERRORS = {
    "missing": "spec.md has no `## Acceptance Criteria` section. Add it with `- [x] <what was verified>` rows.",
    "empty": "`## Acceptance Criteria` has no checks. Add `- [x] <what was verified>` rows.",
    "repeated": "spec.md has more than one `## Acceptance Criteria` section. Keep one.",
    "unclosed": "A code fence in spec.md is never closed, so checks may be hidden. Close it.",
}


def unresolved(text: str, *, skip=()) -> list[str]:
    """What keeps this spec from counting as finished, one line per finding; empty when nothing does.

    ``skip`` holds line numbers the caller itself resolves in the same write.
    """
    parsed = parse_acceptance(text)
    if parsed["error"]:
        return [_ERRORS[parsed["error"]]]
    return [f"line {row['line']} “{row['title'][:60]}” {row['why']}" for row in parsed["rows"]
            if row["disposition"] not in ("done", "waived") and row["line"] not in skip]


def explain(identity: str, findings: list[str]) -> str:
    shown = "; ".join(findings[:5]) + (f"; and {len(findings) - 5} more" if len(findings) > 5 else "")
    several = "checks are" if len(findings) > 1 else "check is"
    return (f"{identity}: {len(findings)} acceptance {several} not resolved. {shown}. {FIX} Then try again."
            if findings and findings[0].startswith("line ") else f"{identity}: {shown}")


def finished_findings(text: str, completed_at) -> tuple[list[str], list[str]]:
    """``(errors, warnings)`` for a spec already filed as completed.

    A record finished before the rule started only warns, and nobody rewrites it.
    One without a readable completion date counts as new.
    """
    start = rule_start()
    findings = unresolved(text) if start else []
    try:
        old = start is not None and date.fromisoformat(str(completed_at).strip("'\"")[:10]) < start
    except ValueError:
        old = False
    return ([], findings) if old else (findings, [])
