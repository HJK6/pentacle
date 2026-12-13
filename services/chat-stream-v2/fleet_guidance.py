"""The `guidance` fleet check: run the guidance cursor with scopes and paths taken from deployment config.

The scope list and repository path are private deployment settings. They are read from an owner-only JSON file
named by the environment at each pass and passed through unchanged; nothing here supplies a default.
"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path

CONFIG_ENV = "PENTACLE_GUIDANCE_CHECK_CONFIG"


def available():
    try:
        return hasattr(importlib.import_module("guidance_cursor"), "run_check")
    except ImportError:
        return False


def load_config(path=None):
    path = path or os.environ.get(CONFIG_ENV)
    if not path:
        raise ValueError("guidance_config_missing")
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ValueError("guidance_config_unreadable") from exc
    scopes = raw.get("scopes") if isinstance(raw, dict) else None
    if (not isinstance(scopes, list) or not scopes or len(set(scopes)) != len(scopes)
            or not all(isinstance(scope, str) and scope for scope in scopes)):
        raise ValueError("guidance_config_invalid")
    for field in ("repo", "packet_dir"):
        if not isinstance(raw.get(field), str) or not raw[field]:
            raise ValueError("guidance_config_invalid")
    return {"repo": raw["repo"], "scopes": scopes, "packet_dir": raw["packet_dir"]}


class GuidanceHandler:
    key = "guidance"

    def __init__(self, *, config_path=None, module=None):
        self.config_path = config_path
        self.module = module

    def collect(self, conn, now, ctx):
        return {"cfg": load_config(self.config_path)}

    def apply(self, conn, now, mode, collected, ctx):
        module = self.module or importlib.import_module("guidance_cursor")
        cfg = collected["cfg"]
        result = module.run_check(conn, now, mode, cfg=cfg, desk=ctx.desk(conn), packet_dir=cfg["packet_dir"])
        if not isinstance(result, dict):
            raise ValueError("guidance_result_invalid")
        # An observe result is the returned dict, kept as evidence exactly as given.
        evidence = json.loads(json.dumps(result, default=str))
        outstanding, cursor = result.get("outstanding"), result.get("cursor")
        return {"evidence": evidence, "outstanding": None if outstanding is None else str(outstanding),
                "cursor": None if cursor is None else str(cursor)}
