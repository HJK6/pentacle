#!/usr/bin/env python3
"""Install the commit-addressed external heartbeat into the current GUI domain."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile

sys.path.append(str(Path(__file__).resolve().parent))
import release_launchd  # noqa: E402  (sibling module, also when this file is run as a script)


LABEL = "com.pentacle.desk-heartbeat"
SERVICE = "services/chat-stream-v2"


def atomically_write(path, value, mode):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(value)
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def git_bytes(repo, spec):
    return subprocess.check_output(["git", "-C", str(repo), "show", spec], timeout=20)


def render(template, python, script, config, log):
    plist = plistlib.loads(template)
    if plist["Label"] != LABEL or plist["StartInterval"] != 300 or not plist["RunAtLoad"]:
        raise ValueError("unexpected heartbeat plist")
    plist["ProgramArguments"] = [str(python), "-B", str(script), "--config", str(config)]
    plist["StandardErrorPath"] = str(log)
    return plistlib.dumps(plist)


def launchctl(*args):
    return subprocess.run(["launchctl", *args], text=True, capture_output=True, timeout=30)


def load(plist, domain):
    result = launchctl("bootstrap", domain, str(plist))
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip())


def switch_job(plist, rendered):
    domain = f"gui/{os.getuid()}"
    old = plist.read_bytes() if plist.exists() else None
    try:
        # Only launchd naming the job as missing counts as absent.
        was_loaded = release_launchd.job(f"{domain}/{LABEL}") is not None
        if was_loaded:
            release_launchd.stop(f"{domain}/{LABEL}")
    except (release_launchd.RestartError, subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"{LABEL} was not started: {exc}") from None
    try:
        if rendered is None:
            plist.unlink(missing_ok=True)
        else:
            atomically_write(plist, rendered, 0o644)
            load(plist, domain)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        if old is None:
            plist.unlink(missing_ok=True)
        else:
            atomically_write(plist, old, 0o644)
            if was_loaded:
                load(plist, domain)
        raise


def install(repo, release, supplied, seed, plist):
    if not re.fullmatch(r"[0-9a-f]{40}", release):
        raise ValueError("the release must be a full commit SHA")
    config = json.loads(supplied.read_bytes())
    if config.get("proof") or not Path(config["state_dir"]).is_absolute():
        raise ValueError("live install requires a production state directory")
    python = Path(config["python"])
    if not python.is_absolute() or not os.access(python, os.X_OK):
        raise ValueError("the configured interpreter is not executable")
    root = Path(config["state_dir"]).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    installed = root / "releases" / release
    installed.mkdir(mode=0o700, parents=True, exist_ok=True)
    script = installed / "desk_heartbeat.py"
    config_path = installed / "config.json"
    template = git_bytes(repo, f"{release}:{SERVICE}/deploy/{LABEL}.plist")
    atomically_write(script, git_bytes(repo, f"{release}:{SERVICE}/tools/desk_heartbeat.py"), 0o600)
    config_bytes = json.dumps(config, sort_keys=True).encode()
    if config_path.exists() and config_path.read_bytes() != config_bytes:
        raise ValueError("release already has a different config")
    atomically_write(config_path, config_bytes, 0o600)
    if seed is not None:
        subprocess.run([str(python), "-B", str(script), "--config", str(config_path), "--seed-receipt", str(seed)],
                       check=True, timeout=30)
    rendered = render(template, python, script, config_path, root / "heartbeat.log")
    plist.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = plist.with_suffix(".plist.rollback")
    if plist.exists() and plist.read_bytes() != rendered:
        atomically_write(backup, plist.read_bytes(), 0o600)
    switch_job(plist, rendered)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--release")
    mode.add_argument("--rollback", action="store_true")
    mode.add_argument("--uninstall", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--seed-receipt", type=Path)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[3])
    args = parser.parse_args()
    plist = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
    if args.release:
        if args.config is None:
            parser.error("--release requires --config")
        install(args.repo, args.release, args.config, args.seed_receipt, plist)
    elif args.rollback:
        switch_job(plist, plist.with_suffix(".plist.rollback").read_bytes())
    else:
        switch_job(plist, None)


if __name__ == "__main__":
    main()
