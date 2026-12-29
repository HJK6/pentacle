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
# Work completed from this day on must have every check resolved (see `applies`).
RULE_START = date(2026, 12, 31)

# What may stand before a fence or a box: blanks, quote signs, list signs and numbers, in any mix.
_LEAD = r"^((?:[\s>]|(?:[-*+]|\d{1,9}[.)])(?=[\s>\[]))*)"
_FENCE = re.compile(_LEAD + r"(`{3,}|~{3,})(.*)$")
_HEADING = re.compile(r"^#{1,2}[ \t]")
_SECTION = re.compile(r"^##[ \t]+Acceptance Criteria[ \t]*$", re.I)
_ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s")
# A box is a bracket pair with at most one character in it, whatever stands before or after it.
# Only a round bracket right after it makes it a link. It makes the line a check, also in a
# heading. After a list sign one word in it does too, so an unknown mark stays open instead of
# disappearing; there links, footnotes and numbered notes are none.
_BOX = re.compile(_LEAD.replace(">", ">#", 1) + r"\[(?!\^\w|\s*\d+\s*\])(\s*([^\]\s]*)\s*)\](.*)$")
_PAIR = re.compile(r"\[\s*(?:\w|[^\]\s\w]*)\s*\](?!\()")
# An empty box anywhere else in the text cannot be placed, so its row is open.
_LOOSE = re.compile(r"\[\s+\]")
_CODE = re.compile(r"(`+).*?\1", re.S)
_EXAMPLE = re.compile(r"(`+).*?\1|(?<!\w)([\"']).*?\2(?!\w)", re.S)
_TRACKED = re.compile(r"\btracked:\s*spec_[A-Za-z0-9_-]+\s*\((?:external_event|operator_action|new_scope)\)[\s.*_]*\Z")
_TEMPLATE = re.compile(r"(?:\*\*[^*]+\*\*\s*[—–:-]*\s*)?<[^<>]+>[\s.]*")
_EMPTY_REASONS = {"", "reason", "your reason", "a real reason", "why", "why it does not apply", "tbd", "todo", "example"}
FIX = ("Check it once it is verified, or end the row with (waived: <reason>) and your reason in it. "
       "An example belongs in a closed code fence.")


def applies(completed_at=None) -> bool:
    """Whether the rule holds for work completed on that day. Everything that enforces it asks here.

    PENTACLE_COMPLETION_CHECKS=off turns it off. Without a readable day the work counts as new.
    """
    if os.environ.get("PENTACLE_COMPLETION_CHECKS", "").strip().lower() == "off":
        return False
    try:
        return date.fromisoformat(str(completed_at).strip("'\"")[:10]) >= RULE_START
    except ValueError:
        return True


def visible_lines(text: str) -> list[str]:
    """Every line, blank where it belongs to a code fence. A fence that never closes hides nothing.

    A fence is in doubt when a line stands further left than it or outside its quote, or a
    heading or another fence mark stands in it. From there to the next section every check stays visible:
    a wrong refusal costs one edit, a hidden check would pass unseen.
    """
    lines, shown, close, clear = text.expandtabs(4).splitlines(), [], -1, True
    for at, line in enumerate(lines):
        opened = _FENCE.match(line)
        if at <= close:
            line = "" if clear or _FENCE.match(line) else re.sub(r"^\s*#+", "-", line)
        elif opened and not (opened[2][0] == "`" and "`" in opened[3]):  # That is code within one line.
            column, depth, line = len(opened[1]), opened[1].count(">"), ""
            for end in range(at + 1, len(lines)):
                mark = _FENCE.match(lines[end])
                same = mark and mark[2].startswith(opened[2])
                lead = re.match(r"\s*(?:>\s*){0,%d}" % depth, lines[end])[0]
                closes = (same and mark[1] == lead and lead.count(">") == depth and len(lead) < column + 4
                          and not mark[3].strip())
                if (lead != lines[end] and len(lead) < column or lead.count(">") < depth
                        or not closes and (same or _HEADING.match(lines[end]))):
                    clear = False
                if closes:
                    close = end
                    break
        elif _HEADING.match(line):
            clear = True
        shown.append(line)
    return shown


def _waiver(text: str) -> tuple[int, int] | None:
    """Where the row's ``(waived: reason)`` stands, when it is closed and gives a reason. It is
    the last thing in the row, or it stands right after the bold label the row starts with."""
    end = len(text.rstrip(" \t\n.*_"))
    label = re.match(r"\*\*[^*]+\*\*[\s*_]*", text)
    for match in re.finditer(r"\(\s*waived:", text, re.I):
        start, depth = match.start(), 0
        for index in range(start, end):
            depth += {"(": 1, ")": -1}.get(text[index], 0)
            if depth == 0:
                break
        if depth or index != end - 1 and not (label and label.end() == start):
            continue
        reason = re.sub(r"<[^<>]*>", " ", text[match.end():index])  # A placeholder says nothing.
        if " ".join(re.sub(r"^[\W_]+|[\W_]+$", "", reason).lower().split()) not in _EMPTY_REASONS:
            return start, index + 1
    return None


def _box(line: str) -> tuple[str, str] | None:
    """``(mark, text)`` of the check in this line. Without a list sign only a box counts, no word.
    An empty box that stands elsewhere in the line makes the whole line an open check."""
    box = _BOX.match(line)
    if box and not box[4].startswith("(" if len(box[3]) < 2 else ("(", "[", ":")) and (
            len(box[3]) < 2 or box[1].strip(" >#")):
        return box[2], box[4].strip()
    return ("", line.strip()) if _LOOSE.search(_CODE.sub("", line)) else None


def _row(mark: str, body: str, line: int, parked: bool) -> dict:
    # Quoted and code examples decide nothing. Blank them in place, so offsets stay valid.
    declared = _EXAMPLE.sub(lambda match: " " * len(match[0]) if re.search("waived:|tracked:", match[0], re.I)
                            else match[0], body)
    waiver = _waiver(declared)
    # Work handed to another item is not done here, whatever the box or a waiver beside it says.
    rest = declared if waiver is None else declared[:waiver[0]] + " " * (waiver[1] - waiver[0]) + declared[waiver[1]:]
    tracked = _TRACKED.search(rest)
    cut = [at for at in (waiver and waiver[0], tracked and tracked.start()) if at is not None]
    text = body[:min(cut, default=len(body))].rstrip(" \t\n*_")
    checked = mark.lower() == "x"
    if not text.strip() or _TEMPLATE.fullmatch(body.strip()):
        disposition, why = "open", "says nothing yet, write what is checked or delete the row"
    elif _LOOSE.search(_CODE.sub("", body)):
        disposition, why = "open", "has a box that does not start its row, give every check its own `- [ ]` row"
    elif not checked and mark != " ":
        disposition, why = "open", "has an unknown mark, use [ ] or [x]"
    elif tracked:
        disposition, why = "tracked", "is tracked in another item, so it is not finished here"
    elif waiver is not None:
        disposition, why = "waived", "is waived"
    elif checked:
        disposition, why = "done", "is done"
    else:
        disposition, why = ("parked", "is parked") if parked else ("open", "is open")
        if re.search("waived", declared, re.I):
            why += (", a waiver counts only as (waived: <reason>) with a real reason and closed brackets, "
                    "at the end of the row or right after its bold label")
    bold = re.match(r"\*\*(.+?)\*\*", body, re.S)
    title = " ".join((bold[1] if bold else text).split())
    return {"title": title if len(title) <= 120 else title[:119] + "…", "disposition": disposition, "line": line,
            "why": why}


def parse_acceptance(text: str, *, parked: bool = False) -> dict:
    """``{rows, counts, error}`` for the whole Acceptance Criteria section of a spec.

    A row runs over its wrapped lines. ``error`` is None, ``missing``, ``empty`` or
    ``repeated``; then ``counts`` is None, nobody can say which section holds.
    """
    rows, sections, inside, group, current = [], 0, False, "", None

    def finish():
        nonlocal current
        if current:
            mark, body, line, custom = current
            rows.append(_row(mark, body, line, parked and custom))
        current = None

    for number, line in enumerate(visible_lines(text), 1):
        heading = re.match(r"^(#{1,6})[ \t]+(.*?)[ \t]*$", line)
        box = _box(line)
        if heading and len(heading[1]) <= 2 and not box and not _PAIR.search(line):
            inside, group = bool(_SECTION.match(line)), ""
            sections += inside
        elif heading and len(heading[1]) == 3:
            group = heading[2]
        if (current and not box and not heading and line.strip()
                and not _ITEM.match(line) and line.lstrip()[0] not in ">|"):
            current[1] += "\n" + line.strip()
            continue
        finish()
        if inside and box:
            current = [*box, number, group == "Custom"]
            if heading:
                finish()
    finish()
    counts = {name: 0 for name in ("passed", "waived", "open", "tracked", "parked")}
    for row in rows:
        counts["passed" if row["disposition"] == "done" else row["disposition"]] += 1
    counts["total"] = len(rows)
    error = "missing" if not sections else "repeated" if sections > 1 else "empty" if not rows else None
    return {"rows": rows, "counts": None if error == "repeated" else counts, "error": error}


_ERRORS = {
    "missing": "spec.md has no `## Acceptance Criteria` section outside a code fence. "
               "Add it with `- [x] <what was verified>` rows.",
    "empty": "`## Acceptance Criteria` has no checks. Add `- [x] <what was verified>` rows.",
    "repeated": "spec.md has more than one `## Acceptance Criteria` section. Keep one.",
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


def judge(text: str, completed_at=None) -> tuple[list[str], list[str]]:
    """``(errors, warnings)`` for a spec completed on that day. Where the rule does not
    hold everything only warns, and nobody rewrites an older record."""
    findings = unresolved(text)
    return (findings, []) if applies(completed_at) else ([], findings)
