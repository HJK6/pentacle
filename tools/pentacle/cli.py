"""Public command line. Only explicitly projected facts reach output."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .releases import OFFICIAL_REMOTE


NO_CHECKOUT = ("No Git checkout found. Check the install path and Git installation. "
               "For a source archive, use git clone as shown in the README.")
NO_MANIFEST = ("Could not verify the release list. Check the release source and network. "
               "For a shallow clone, run git fetch --unshallow and retry.")


def common(parser):
    for flag in ("install", "config", "daemon-url", "web-url", "release-remote"):
        parser.add_argument("--" + flag, default=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    common(result)
    commands = result.add_subparsers(dest="command", required=True)
    version = commands.add_parser("version", help="show installed and running identities")
    common(version)
    doctor = commands.add_parser("doctor", help="check the installation")
    common(doctor)
    doctor.add_argument("--live", action="store_true")
    update = commands.add_parser("update", help="check releases or prepare the upgrade checklist")
    common(update)
    modes = update.add_mutually_exclusive_group()
    for mode in ("check", "prepare", "backup", "install-rules", "verify-rules", "restore-rules"):
        modes.add_argument("--" + mode, action="store_true")
    update.add_argument("--ack-required-actions", action="store_true")
    update.add_argument("--stage-rules", type=Path, metavar="DIR", help="stage shared rules for a memory publisher")
    update.add_argument("--from-plan", action="store_true", help="save rule rollback data in the current upgrade plan")
    return result


def version_text(value):
    installed = value["install"]
    unknown = value["manifest"]["source"] == "none"
    version = installed["version"] or ("unverified" if unknown or not installed["commit"] else "development")
    print(f"Installed: {version} {installed['commit'] or 'unknown'}")
    print(f"Daemon: {value['daemon']['commit'] or 'unknown'}")
    print(f"Web: {value['web']['build_commit'] or 'unknown'} (build {value['web']['build_id'] or 'unknown'})")
    print(f"Latest stable: {value['latest']['version'] or 'unknown'}")
    print(f"Release source: {installed['release_remote']}; manifest {value['manifest']['source']}")
    if not installed["commit"]:
        print(NO_CHECKOUT)
    elif unknown:
        print(NO_MANIFEST)
    stamp = value["manifest"]["fetched_at"]
    if stamp:
        print(f"Manifest fetched: {stamp}")
    if value["manifest"]["source"] == "cache":
        from datetime import datetime, timezone
        days = max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds() // 86400))
        print(f"Cached manifest age: {days} days; online release status unknown.")
    if value["behind_releases"] is not None:
        print(f"Releases behind recorded latest: {value['behind_releases']}")


def doctor_text(value):
    version_text(value["identity"])
    group = None
    for check in value["checks"]:
        prefix = check["id"].split(".")[0]
        if prefix != group:
            print(f"\n{prefix}")
            group = prefix
        blocked = f" (blocked by {', '.join(check['blocked_by'])})" if check["blocked_by"] else ""
        print(f"  {check['id']:<24} {check['status']:<4} {check['finding']}{blocked}")
        if check["fix"]:
            print(f"    Fix: {check['fix']}")
    print("\n" + ", ".join(f"{count} {status}" for status, count in value["summary"].items()))
    if any(c["id"] == "live.reply" and c["status"] == "skip" for c in value["checks"]):
        print("Reply not verified. After setup, bin/pentacle doctor --live opens and closes a short provider chat.")


def main(argv=None, *, default_install=None):
    args = parser().parse_args(argv)
    from .discovery import separate_web
    install = getattr(args, "install", None) or default_install or Path(__file__).resolve().parents[2]
    config = "host.json" if separate_web(Path(install).expanduser()) else "pentacle.config.js"
    defaults = {"install": str(install),
                "config": os.environ.get("PENTACLE_CONFIG") or "~/.config/pentacle/" + config,
                "daemon_url": os.environ.get("PENTACLE_DAEMON_URL"),
                "web_url": os.environ.get("PENTACLE_WEB_URL") or "http://127.0.0.1:7795",
                "release_remote": os.environ.get("PENTACLE_RELEASE_REMOTE") or OFFICIAL_REMOTE, "json": False}
    for name, value in defaults.items():
        if not hasattr(args, name):
            setattr(args, name, value)
    try:
        if args.command in {"version", "doctor"}:
            from .doctor import Snapshot, report
            snapshot = Snapshot(args)
            if args.command == "version":
                value = snapshot.identity
                print(json.dumps(value)) if args.json else version_text(value)
                return 0
            value = report(snapshot, live=args.live, show_titles=not args.json)
            print(json.dumps(value)) if args.json else doctor_text(value)
            return 1 if value["summary"]["fail"] else 0
        from .update import update
        return update(args)
    except KeyboardInterrupt:
        print("pentacle: interrupted; run the same command to continue.", file=sys.stderr)
        return 130
    except Exception:
        # Subprocess output and exception text can contain credentials or config.
        print("pentacle: an internal error prevented the command from completing.", file=sys.stderr)
        return 70
