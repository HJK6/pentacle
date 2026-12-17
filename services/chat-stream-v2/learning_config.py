"""Closed, data-only learning definitions. Host roots and operator identities never come from a request."""
from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from guidance_selector import canonical, digest

SOURCES = {"changes": {"guidance", "projects", "abilities", "skills", "work"},
           "rotation": {"guidance", "projects", "abilities", "skills", "work"},
           "activity": {"requests", "actions", "decisions", "costs"}}
INCIDENTS = {"duplicate", "missed", "attribution", "authority"}
PRIVATE = re.compile(r"(?i)(?:\b(?:secret|password|passwd|bearer|credential|api[ _-]?key|passcode|private key|"
                     r"access[ _-]?token|session[ _-]?token|authorization:|token[=:]|ssn|birthday|home address|"
                     r"medical|personal|payment card|cvv|otp)\b|(?:sk-|gh[pousr]_|AKIA)[\w-]{6,}|"
                     r"\S+@\S+\.\S+|(?:\d[ ().+-]*){10,}|[a-zA-Z0-9_+/=-]{36,})")


def require(ok, reason="invalid"):
    if not ok:
        raise ValueError("learning_" + reason)


def key(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value), "id")
    return value


def exact(obj, *keys):
    require(isinstance(obj, dict) and set(obj) == set(keys), "fields")


def bounded(n, low, high):
    require(type(n) is int and low <= n <= high, "bounds")
    return n


def reference(value):
    """Opaque message and attempt receipts often contain long decimal runs or UUIDs."""
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9.:_-]{0,159}|[a-f0-9-]{32,64}", value)
            and not re.match(r"(?i)(?:sk-|gh[pousr]_|AKIA|token|password|secret)", value), "reference")
    return value


def prose(value, limit=2048):
    require(isinstance(value, str) and value.strip() and len(value) <= limit
            and not PRIVATE.search(value) and all(c.isprintable() or c == "\n" for c in value), "text")
    return value


def unique(items, choices):
    require(isinstance(items, list) and all(isinstance(x, str) and x in choices for x in items)
            and len(set(items)) == len(items), "selection")


def fingerprint(obj):
    return digest(canonical(obj))


def policy():
    """Pinned at process start. A changed file cannot reload or widen any grant."""
    path = os.getenv("PENTACLE_LEARNING_CONFIG")
    if not path:
        return None
    try:
        with open(path, "rb") as file:
            info = os.fstat(file.fileno())
            raw = file.read(65537)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
                and len(raw) <= 65536 and hashlib.sha256(raw).hexdigest() == os.getenv("PENTACLE_LEARNING_SHA256"))
        cfg = json.loads(raw)
        exact(cfg, "stream", "operator", "repository", "models")
        require(cfg["operator"].startswith("operator:") and cfg["stream"] and os.path.isabs(cfg["repository"]))
        require(isinstance(cfg["models"], list) and cfg["models"] and all(isinstance(m, str) and m for m in cfg["models"]))
        return cfg
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def next_due(schedule, after):
    kind = schedule["kind"]
    if kind == "interval":
        exact(schedule, "kind", "seconds")
        return after + bounded(schedule["seconds"], 60, 315360000)
    require(kind in ("daily", "weekly", "monthly"), "schedule")
    exact(schedule, "kind", "time", "zone", *([] if kind == "daily" else ["day"]))
    require(isinstance(schedule["time"], str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", schedule["time"]), "time")
    try:
        zone = ZoneInfo(schedule["zone"])
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise ValueError("learning_zone") from None
    h, m = map(int, schedule["time"].split(":"))
    date = datetime.fromtimestamp(after, zone).date()
    for _ in range(63):
        if (kind == "daily" or kind == "weekly" and date.isoweekday() == bounded(schedule["day"], 1, 7)
                or kind == "monthly" and date.day == min(bounded(schedule["day"], 1, 31),
                                                        calendar.monthrange(date.year, date.month)[1])):
            local = datetime(date.year, date.month, date.day, h, m, tzinfo=zone)
            # The first fold owns a repeated time. Skip invalid wall minutes on a spring gap.
            while datetime.fromtimestamp(local.timestamp(), zone) != local:
                local += timedelta(minutes=1)
            if local.timestamp() > after:
                return local.timestamp()
        date += timedelta(days=1)
    raise ValueError("learning_schedule")


def following(schedule, due, now):
    if schedule["kind"] == "interval":
        step = schedule["seconds"]
        return due + (1 + int((now - due) // step)) * step
    return next_due(schedule, now)


def validate(cfg, host):
    exact(cfg, "id", "name", "objective", "prompt", "output", "model", "effort", "groups")
    key(cfg["id"])
    for name in ("name", "objective", "prompt", "output"):
        prose(cfg[name])
    require(cfg["model"] in host["models"] and cfg["effort"] in ("low", "medium", "high", "xhigh"), "model")
    require(isinstance(cfg["groups"], dict) and 1 <= len(cfg["groups"]) <= 8, "groups")
    for name, group in cfg["groups"].items():
        key(name)
        exact(group, "source", "filters", "limit", "sample", "start", "schedule")
        source = group["source"]
        require(isinstance(source, str) and source in SOURCES, "source")
        unique(group["filters"], SOURCES[source])
        require(group["filters"], "filters")
        bounded(group["limit"], 1, 200)
        bounded(group["sample"], 0, 200)
        if "costs" in group["filters"]:
            require("actions" in group["filters"], "costs_need_actions")
        start = group["start"]
        if source == "activity":
            bounded(start, 0, 32503680000)
            require("requests" in group["filters"])
        elif source == "rotation":
            require(start == "inventory")
        else:
            require(isinstance(start, str) and re.fullmatch("[0-9a-f]{40}", start), "start")
        require(isinstance(group["schedule"], dict) and "kind" in group["schedule"], "schedule")
        next_due(group["schedule"], 0)
    return fingerprint(cfg)


def examples(commit, since, zone, model):
    """Proposals only. Neither reading these nor staging one installs a loop."""
    def group(source, start, day=None):
        schedule = dict(kind="daily", time="08:00", zone=zone)
        if day:
            schedule.update(kind="weekly", day=day)
        return dict(source=source, start=start, schedule=schedule, filters=sorted(SOURCES[source]), limit=40, sample=10)
    common = dict(model=model, effort="high", output=(
        "Rank supported findings. Cite each source, exact edit, tradeoffs, baseline and follow-up test. "
        "Compare prior changes. Suggest better sources, timing, prompts, tests, consolidation or retirement."))
    return [
        dict(id="memory", name="Memory quality", objective="Improve retrieval and correct application of guidance.",
             groups=dict(changes=group("changes", commit), inventory=group("rotation", "inventory", 1)),
             prompt="Check necessity, brevity, cohesion, duplication, organization, consistency, currency and usefulness. "
                    "Check broken links and suggest precise edits, moves, links, consolidation or deletion.", **common),
        dict(id="assistant", name="Assistant improvement", objective="Improve outcomes and reduce unnecessary work.",
             groups=dict(weekly=group("activity", since, 5)),
             prompt="Study corrections, promises, delays, handoffs, failures, repetitive work, costs and ordinary successes. "
                    "Assess judgment, autonomy, routing, efficiency, reliability, communication, tools, configuration, "
                    "processes, existing and new features and architecture.", **common),
    ]
