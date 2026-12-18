"""Issuer-side placement for closed gate_env targets. No remote shell commands."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

from gate_attempts import digest_of, sha256_file

SETTING = "PENTACLE_GATE_ROUTING"
WINDOW = "PENTACLE_GATE_WINDOW"
PORTABLE = frozenset({
    "v2-unit", "v2-contract", "v2-smoke", "v2-merge", "v2-merge-capacity", "v2-merge-ci",
    "v2-unit-ci-shard", "v2-pytest", "v2-quarantined", "shared-pytest", "cli-pytest", "npm-test",
})


def settings():
    path = Path(os.environ[SETTING])
    if not path.is_absolute():
        raise ValueError(f"{SETTING} must name an absolute issuer settings file")
    cfg = json.loads(path.read_text())
    if (not isinstance(cfg, dict) or cfg.get("issuer") != socket.gethostname()
            or not isinstance(cfg.get("peer"), str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]*", cfg["peer"])
            or cfg["peer"].lower() == cfg["issuer"].split(".")[0].lower()
            or not isinstance(cfg.get("venv"), str) or not Path(cfg["venv"]).is_absolute()
            or ("tool_bin" in cfg and (not isinstance(cfg["tool_bin"], str)
                or not cfg["tool_bin"] or Path(cfg["tool_bin"]).is_absolute() or ".." in Path(cfg["tool_bin"]).parts))
            or not isinstance(cfg.get("host_paths"), list) or not cfg["host_paths"]
            or not all(isinstance(p, str) and p and not p.startswith("/") and ".." not in p.split("/")
                       for p in cfg["host_paths"])
            or not isinstance(cfg.get("expect_seconds"), dict)
            or not all(k in PORTABLE or k == "web-gate" for k in cfg["expect_seconds"])
            or not all(type(v) is int and 0 < v <= 14400 for v in cfg["expect_seconds"].values())
            or set(cfg) - {"issuer", "peer", "venv", "tool_bin", "host_paths", "expect_seconds",
                           "spec", "instruction_root"}):
        raise ValueError(f"invalid {SETTING} settings or wrong issuer")
    return cfg


def configure(args):
    cfg = settings()
    if args.target not in PORTABLE and args.target != "web-gate":
        raise ValueError("unclassified target")
    if not os.environ.get("AGENT_ORCH_STREAM_ID"):
        raise ValueError("a verified issuer seat is required")
    if args.spec is None:
        args.spec = cfg.get("spec")
    if not isinstance(args.spec, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", args.spec):
        raise ValueError("missing or invalid --spec")
    if args.expect_seconds is None:
        args.expect_seconds = cfg["expect_seconds"].get(args.target)
    if not args.expect_seconds or not 0 < args.expect_seconds <= args.max_seconds <= 14400:
        raise ValueError("missing or invalid --expect-seconds")
    return cfg


def placement(cfg, target, selection, npm_files, changed, *, browser=False):
    """A whole booking is local if any selected or changed path needs the issuer."""
    if target["kind"] == "web_gate":
        return "web host"
    root = target.get("select", {}).get("root", "")
    selected = set(npm_files) if target["kind"] == "npm_test" else {
        str(Path(root) / name.split("::")[0]) for name in selection
    }
    if browser:
        return "web integration"
    for entry in cfg["host_paths"]:
        path = entry.rstrip("/")
        if any(p == path or p.startswith(path + "/") for p in selected | set(changed)):
            return "host path"
        if any(path.startswith(p + "/") for p in selected):
            return "host selection"
    return None


def git(checkout, *args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=checkout,
                                   timeout=60, stderr=subprocess.PIPE).decode("utf-8", "surrogateescape")


def check_peer(peer):
    reply = json.loads(subprocess.check_output(
        ["agent-orch", "gate", "status", "--host", peer, "--json"], timeout=15))
    if (not isinstance(reply, dict) or reply.get("resource") != f"gate-runner:{peer}" or not reply.get("snapshot_available")
            or not isinstance(reply.get("host_load"), dict) or reply["host_load"].get("source") != "peer"):
        raise ValueError("peer observation unavailable, check gate status and runner eligibility")


def route(cfg, args, target, selection, npm_files, checkout, pin, pin_path, evidence, snapshot, browser):
    changed = git(checkout, "diff", "--name-only", "--no-renames", "-z",
                  pin["merge_base"], pin["candidate_sha"], "--").split("\0")
    reason = placement(cfg, target, selection, npm_files, changed, browser=browser)
    if reason:
        return {"runner": "local", "reason": reason}, [], []
    peer = cfg["peer"]
    if set(args.pass_env) - {"AGENT_ORCH_MEMORY_REPO"}:
        raise ValueError("undeclared peer environment input")
    check_peer(peer)
    request = {"settings_digest": digest_of(cfg), "target": args.target, "select": selection, "series": args.series,
               "changed_tests": args.changed_tests, "shard_index": args.shard_index,
               "shard_count": args.shard_count, "timeout_seconds": args.timeout_seconds,
               "history_complete": args.history_complete, "prior_attempt": args.prior_attempt,
               "rebuild": args.rebuild, "hook_suite": args.hook_suite}
    if snapshot:
        remote = cfg.get("instruction_root")
        if not remote or not Path(remote).is_absolute():
            raise ValueError("missing peer instruction_root for CLI snapshot")
        request.update(instruction_root=remote, instruction_digest=snapshot["manifest"]["sha256"])
    if len(json.dumps(request)) > 48000:
        raise ValueError("peer selection exceeds the SSH argument budget")
    bundle = pin_path.with_name("candidate.bundle")
    git(checkout, "bundle", "create", str(bundle), "HEAD", pin["fetched_ref"])
    tree = git(checkout, "rev-parse", pin["candidate_sha"] + "^{tree}").strip()
    cmd = [sys.executable, str(checkout / "services/chat-stream-v2/tools/gate_peer.py"),
           "--peer", peer, "--tier", "target", "--gate-request", json.dumps(request, separators=(",", ":")),
           "--commit", pin["candidate_sha"], "--bundle", str(bundle), "--bundle-sha256", sha256_file(bundle),
           "--subject-tree", tree, "--base-pin", base64.b64encode(pin_path.read_bytes()).decode(),
           "--venv", cfg["venv"], "--spec", args.spec, "--evidence-dir", str(evidence)]
    if args.attempt_manifest:
        cmd += ["--attempt-manifest", str(args.attempt_manifest.resolve())]
    if args.purpose:
        cmd += ["--purpose", args.purpose]
    if cfg.get("tool_bin"):
        cmd += ["--tool-bin", cfg["tool_bin"]]
    return ({"runner": peer, "profile": args.target, "tree": tree},
            ["--host", peer, "--profile", args.target], cmd)
