"""The `guidance` fleet check: the guidance cursor run on the heartbeat's due-time scheduler.

The repository path, packet directory and scope list are private deployment settings. They are read from an
owner-only JSON file named by the environment at each pass and passed through unchanged; nothing here supplies a
default. A pass reads in two halves so git never runs in the writer: `collect` plans on a reader (git reads and
the staged packet file) and `apply` writes the plan inside the writer's own transaction.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import guidance_cursor as cursor
import guidance_selector as sel
import thread_tags as tags

CONFIG_ENV = "PENTACLE_GUIDANCE_CHECK_CONFIG"
RETRY_S = 300
OPTIONS = {"ref": str, "initial_since": str, "initial_from": str, "fallback_since": str,
           "max_commits": int, "max_part_bytes": int, "exclude": list}
BLOCKING_GAPS = ("missing_range", "carry_incomplete", "deferred", "truncated")


class GuidanceFault(ValueError):
    """A failed read that the check's backoff and fault path should report under a stable code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def load_config(path=None):
    path = path or os.environ.get(CONFIG_ENV)
    if not path:
        raise GuidanceFault("guidance_config_missing")
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise GuidanceFault("guidance_config_unreadable") from exc
    scopes = raw.get("scopes") if isinstance(raw, dict) else None
    if (not isinstance(scopes, list) or not scopes or len(set(scopes)) != len(scopes)
            or not all(isinstance(scope, str) and scope for scope in scopes)):
        raise GuidanceFault("guidance_config_invalid")
    for field in ("repo", "packet_dir"):
        if not isinstance(raw.get(field), str) or not raw[field]:
            raise GuidanceFault("guidance_config_invalid")
    config = {"repo": raw["repo"], "scopes": scopes, "packet_dir": raw["packet_dir"]}
    for field, kind in OPTIONS.items():
        if field in raw:
            if not isinstance(raw[field], kind) or isinstance(raw[field], bool):
                raise GuidanceFault("guidance_config_invalid")
            config[field] = raw[field]
    selector_config(config)
    return config


def selector_config(config):
    """The selector's own configuration. The scope list is the deployment's, as given."""
    options = {field: config[field] for field in OPTIONS if field in config}
    if "exclude" in options:
        options["exclude"] = tuple(options["exclude"])
    try:
        return sel.Config(repo=config["repo"], scopes=tuple(config["scopes"]), **options)
    except ValueError as exc:
        raise GuidanceFault("guidance_config_invalid") from exc


class GuidanceHandler:
    key = "guidance"

    def __init__(self, *, config_path=None):
        self.config_path = config_path

    def collect(self, conn, now, ctx):
        """Plan the pass on a reader: git reads and the packet file, and nothing in the database."""
        mode = tags.check_settings(conn, self.key)["mode"]
        if mode == "off":
            return {"mode": mode}
        config = load_config(self.config_path)
        try:
            prepared = cursor.prepare(conn, now, mode, cfg=selector_config(config))
        except sel.GitError as exc:
            raise GuidanceFault("guidance_git_error") from exc
        if prepared["status"] == "error":
            raise GuidanceFault(f"guidance_{prepared['reason']}")
        if prepared["status"] == "ready" and ctx.desk_pair(conn):
            try:
                cursor.stage(prepared, config["packet_dir"])
            except OSError as exc:
                raise GuidanceFault("guidance_packet_unwritable") from exc
        return {"mode": mode, "prepared": prepared}

    def apply(self, conn, now, mode, collected, ctx):
        """Write the planned pass in the writer's transaction. The cursor opens none of its own and runs no git."""
        if collected["mode"] != mode:
            return self.result(conn, {"status": "mode_changed", "planned_for": collected["mode"], "now": mode})
        prepared = collected["prepared"]
        if prepared["status"] != "ready":
            return self.result(conn, prepared)
        plan = prepared["plan"]
        pair = ctx.desk_pair(conn) if plan["batch"] or prepared["retry"] else None
        if (plan["batch"] or prepared["retry"]) and pair is None:
            return self.result(conn, {"status": "held_no_desk", "batch_id": plan["batch"] and plan["batch"]["batch_id"]})
        target = {"stream_id": pair[0], "generation": pair[1]} if pair else None
        return self.result(conn, cursor.apply(conn, now, prepared, target))

    @staticmethod
    def result(conn, outcome):
        snapshot = cursor.snapshot(conn)
        waiting = sum(1 for batch in snapshot["batches"] if batch["state"] in ("prepared", "failed"))
        open_gaps = sum(1 for gap in snapshot["gaps"] if gap["kind"] in BLOCKING_GAPS)
        parts = [f"{n} {name}" for n, name in ((waiting, "batches unreviewed"), (open_gaps, "open gaps")) if n]
        result = {"evidence": json.loads(json.dumps(outcome, default=str)),
                  "outstanding": ", ".join(parts) or None, "cursor": snapshot["cursor"]["read_sha"]}
        if outcome["status"] in ("raced", "held_no_desk", "mode_changed"):
            result["retry_after_s"] = RETRY_S
        return result
