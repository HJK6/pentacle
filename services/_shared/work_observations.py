"""File reads and last-good observation transitions for the shared specs index.

The specs subsystem owns discovery and debounce. The daemon Store owns durable
snapshots and commits these transitions alongside lane history.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import yaml
from datetime import datetime, timezone
from pathlib import Path

from .acceptance import VERSION as ACCEPTANCE_VERSION
from .specs_parser import WORK_SPEC_ID_RE, load_frontmatter, parse_work_facts

MATERIAL_FIELDS = ("status", "ac_checked", "ac_total", "estimate", "estimate_exempt", "status_text", "next_action_text", "criteria", "checks", "transitions")
# What a change event says about the item before and after.
EVENT_FIELDS = ("status", "ac_checked", "ac_total", "estimate", "estimate_exempt")


class WorkFilesUnsettled(ValueError):
    """A source changed during the read or has not reached the quiet window."""


def timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def progress_stamp(epoch: float) -> str:
    """Progress times are UTC to the second."""
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _signature(path: Path) -> tuple:
    if path.is_symlink():
        raise ValueError("work_source_symlink")
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def read_work_candidate(folder: Path, status: str, *, now: float, quiet_s: float,
                        previous: dict | None = None) -> dict:
    """Read exactly the two source files, checking identities around the read."""
    paths = (folder / "spec.md", folder / "summary.md")
    before = [_signature(p) for p in paths]
    contents = [p.read_bytes() for p in paths]
    texts = [content.decode("utf-8") for content in contents]
    after = [_signature(p) for p in paths]
    unsettled = (before != after or any(now - p.stat().st_mtime < quiet_s for p in paths)
                 or not all(text.strip() for text in texts))
    digest = hashlib.sha256(json.dumps([status, *texts], ensure_ascii=False).encode()).hexdigest()
    # Desk identity affects only analysis custody, never the source revision.
    desk = os.environ.get("PENTACLE_ASSISTANT_PRIMARY_NAME", "").strip().casefold() if status == "analysis" else None
    from .checkpoint_policy import policy_revision
    if (not unsettled and previous is not None and previous.get("quality") == "fresh"
            and previous.get("_analysis_desk_key") == desk
            and previous.get("path") == str(folder) and previous.get("source_hash") == digest):
        facts = previous.get("facts", {})
        if (facts.get("checkpoint_policy_revision") == policy_revision()
                and facts.get("_acceptance_version") == ACCEPTANCE_VERSION):
            return copy.deepcopy(previous)
    try:
        fm = load_frontmatter(texts[0])
    except (ValueError, yaml.YAMLError):
        if unsettled:
            raise WorkFilesUnsettled("work_files_unsettled") from None
        raise
    identity = fm.get("id")
    if not isinstance(identity, str) or not WORK_SPEC_ID_RE.fullmatch(identity):
        if unsettled:
            raise WorkFilesUnsettled("work_files_unsettled")
        raise ValueError("work_declared_id_invalid")
    if unsettled:
        return {"spec_id": identity, "quality": "stale", "error": "work_files_unsettled", "path": str(folder)}
    facts = parse_work_facts(*texts, status)
    if status == "analysis":
        owner = fm.get("owner")
        facts["_analysis_desk"] = bool(desk and isinstance(owner, str) and owner.strip().casefold() == desk
                                       and load_frontmatter(texts[1]).get("owner") == owner)
    facts["title"] = facts["title"] if isinstance(facts["title"], str) else None
    return {"spec_id": identity, "quality": "fresh", "facts": facts,
            **({"_analysis_desk_key": desk} if desk is not None else {}),
            "source_hash": digest, "path": str(folder), "error": None,
            "document_revisions": {name: hashlib.sha256(content).hexdigest()
                                   for name, content in zip(("spec.md", "summary.md"), contents)}}


def unresolved_member(spec_id: str, quality: str = "missing", error: str | None = None) -> dict:
    return {"spec_id": spec_id, "title": None, "status": quality if quality in ("missing", "ambiguous") else "missing",
            "terminal": None, "ac_checked": None, "ac_total": None, "estimate": None, "estimate_exempt": False,
            "status_text": None, "next_action_text": None, "source_changed_at": None,
            "observation": {"quality": quality, "observed_at": None, "error": error}, "obs_rev": 1}


def _event_facts(facts: dict) -> dict:
    # A reading without check totals cannot tell a pass from a waiver, so it names no waivers.
    checks = facts.get("checks")
    return {**{k: facts.get(k) for k in EVENT_FIELDS}, **({"ac_waived": checks["waived"]} if checks else {})}


def advance_observation(spec_id: str, previous: dict | None, candidate: dict, *, now: float,
                        settle_s: float, sweep: bool) -> tuple[dict, dict | None]:
    """Return a persistent record and optional material transition, without I/O.

    Incident timing/counters survive restart. Watcher callbacks cannot count as
    multiple periodic sweeps. Losing the entire root never settles items missing.
    """
    record = copy.deepcopy(previous) if previous else {
        "member": unresolved_member(spec_id), "last_good": None, "source_hash": None,
        "path": None, "incident": None, "bad_since": None, "bad_sweeps": 0, "progress_at": None,
    }
    record["member"].setdefault("estimate_exempt", False)
    old = record.get("last_good")
    if old is not None:
        old.setdefault("estimate_exempt", False)
    quality = candidate["quality"]
    error = candidate.get("error")
    change = None
    if quality == "fresh":
        facts = {"estimate_exempt": False, **candidate["facts"]}
        if facts.pop("_analysis_desk", False):
            record["analysis_desk"] = True
        else:
            record.pop("analysis_desk", None)
        material = old is not None and any(old.get(k) != facts.get(k) for k in MATERIAL_FIELDS)
        rev = record["member"]["obs_rev"] + int(material)
        source_changed = (timestamp(now) if record.get("source_hash") != candidate["source_hash"]
                          else record["member"]["source_changed_at"])
        organization = {"_epic", "_epic_error"}
        organization_only = (old is not None
            and any(old.get(key) != facts.get(key) for key in organization)
            and all(old.get(key) == facts.get(key) for key in (old.keys() | facts.keys()) - organization))
        progress_changed = (record.get("progress_changed_at", record["member"].get("source_changed_at"))
                            if organization_only or record.get("source_hash") == candidate["source_hash"]
                            else source_changed)
        member = {"spec_id": spec_id, **facts, "source_changed_at": source_changed,
                  "observation": {"quality": "fresh", "observed_at": timestamp(now), "error": None}, "obs_rev": rev}
        checkpoint_changed = (old is not None and old.get("checkpoint_revision") is not None
                              and old.get("checkpoint_revision") != facts.get("checkpoint_revision")
                              and old.get("checkpoint_policy_revision") == facts.get("checkpoint_policy_revision")
                              and record.get("source_hash") != candidate["source_hash"])
        member["checkpoint_changed_at"] = timestamp(now) if checkpoint_changed else record["member"].get("checkpoint_changed_at")
        member["checkpoint_first_observed_at"] = (record["member"].get("checkpoint_first_observed_at") or timestamp(now))
        member["goal_source"] = {"spec_id": spec_id, "revision": (candidate.get("document_revisions") or {}).get("spec.md")}
        # A Status line is comparable only under one policy revision; otherwise
        # the new line is a baseline, as for checkpoint_changed_at.
        prior_line = (old.get("status_line") if old is not None and old.get("checkpoint_policy_revision")
                      == facts.get("checkpoint_policy_revision") else None)
        # A new parser version reads an unchanged file differently: a new baseline, no activity.
        reread = (old is not None and record.get("source_hash") == candidate["source_hash"]
                  and old.get("_acceptance_version") != facts.get("_acceptance_version"))
        progressed = old is not None and not reread and (
            old.get("status") != facts.get("status")
            or isinstance(old.get("ac_checked"), int) and isinstance(facts.get("ac_checked"), int)
            and facts["ac_checked"] > old["ac_checked"]
            or prior_line is not None and facts.get("status_line") not in (None, prior_line))
        if progressed:
            record["progress_source_revisions"] = candidate.get("document_revisions") or {}
            record["progress_epoch"] = now
        if material and not reread:
            change = {"spec_id": spec_id, "obs_rev": rev,
                      "prior": {**_event_facts(old), "status_line": prior_line,
                                "blocked_line": old.get("blocked_line")},
                      "next": {**_event_facts(facts), "status_line": facts.get("status_line"),
                               "blocked_line": facts.get("blocked_line")},
                      "source_changed_at": source_changed}
        record.update(member=member, last_good=copy.deepcopy(facts), path=candidate["path"],
                      progress_at=progress_stamp(now) if progressed else record.get("progress_at"),
                      source_hash=candidate["source_hash"], progress_changed_at=progress_changed,
                      document_revisions=candidate.get("document_revisions") or {},
                      incident=None, bad_since=None, bad_sweeps=0)
    else:
        if quality in ("missing", "ambiguous"):
            if record.get("incident") != quality:
                record.update(incident=quality, bad_since=now, bad_sweeps=0)
            record["bad_sweeps"] += int(sweep)
            settled = record["bad_sweeps"] >= 2 and now - record["bad_since"] >= settle_s
            if not settled and (old is not None or quality == "ambiguous"):
                quality = "stale"
        else:
            record.update(incident=None, bad_since=None, bad_sweeps=0)
        member = record["member"]
        if quality in ("missing", "ambiguous"):
            member = {**unresolved_member(spec_id, quality), "obs_rev": member["obs_rev"],
                      "source_changed_at": member["source_changed_at"], "observation": dict(member["observation"]),
                      "checkpoint_changed_at": member.get("checkpoint_changed_at"),
                      "checkpoint_first_observed_at": member.get("checkpoint_first_observed_at")}
        elif old is not None:
            member = {**member, **old}
        member["observation"] = {**member["observation"], "quality": quality, "error": error}
        member["checkpoint_state"] = "unverifiable"
        record["member"] = member
    return record, change
