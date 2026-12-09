#!/usr/bin/env python3
"""Pin the authoritative merge target before submitting a gate to the runner queue."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


AUTHORITY = "https://github.com/HJK6/pentacle.git"
TARGET_REF = "refs/heads/main"
PIN_PREFIX = "refs/pentacle/gate-targets/"
BASE_TIMEOUT_S = 20.0
WINDOW_ENV = "PENTACLE_GATE_WINDOW"
SHA = re.compile(r"[0-9a-f]{40}")
PIN_REF = re.compile(PIN_PREFIX + r"[0-9a-f]{32}")


class BaseError(RuntimeError):
    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def _git(repo: Path, deadline: float, *args: str) -> str:
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise ValueError("Git base resolution exceeded its time budget")
    result = subprocess.run(
        ["git", "--no-replace-objects", *args], cwd=repo, check=False, capture_output=True,
        text=True, timeout=timeout,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"},
    )
    if result.returncode:
        raise ValueError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout.strip()


def _oid(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("expected one full commit SHA")
    return value


def fetch_pin(repo: Path, candidate: str, timeout: float) -> dict[str, str]:
    """Fetch into a run-specific ref so concurrent fetches cannot replace the target."""
    deadline = time.monotonic() + timeout
    fetched_ref = PIN_PREFIX + uuid.uuid4().hex
    try:
        _oid(candidate)
        if _git(repo, deadline, "ls-remote", "--get-url", AUTHORITY) != AUTHORITY:
            raise ValueError("Git configuration rewrites the authoritative remote URL")
        _git(repo, deadline, "fetch", "--no-tags", "--no-write-fetch-head",
             "--no-recurse-submodules", "--refmap=", AUTHORITY, f"{TARGET_REF}:{fetched_ref}")
        tip = _oid(_git(repo, deadline, "rev-parse", "--verify", f"{fetched_ref}^{{commit}}"))
        base = _oid(_git(repo, deadline, "merge-base", "--all", candidate, tip))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        detail = "authoritative fetch or merge-base lookup timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        raise BaseError("gate_base_unavailable", detail) from exc
    return {
        "remote": AUTHORITY, "target_ref": TARGET_REF, "fetched_ref": fetched_ref,
        "target_tip": tip, "merge_base": base, "candidate_sha": candidate,
        "pinned_at": datetime.now(timezone.utc).isoformat(),
    }


def resolve(repo: Path, candidate: str, pin_file: Path | None, window: str, timeout: float) -> dict[str, str]:
    if pin_file is None:
        if re.fullmatch(r"hold-[0-9a-f]{32}", window):
            raise BaseError("gate_base_mismatch", "queued gate requires a base pin created before booking")
        return fetch_pin(repo, candidate, timeout)

    deadline = time.monotonic() + timeout
    try:
        pin = json.loads(pin_file.read_text(encoding="utf-8"))
        if not isinstance(pin, dict) or pin.get("remote") != AUTHORITY or pin.get("target_ref") != TARGET_REF:
            raise ValueError("base pin does not name the authoritative target")
        if pin.get("candidate_sha") != candidate:
            raise ValueError("base pin candidate does not match the checked-out HEAD")
        fetched_ref = pin["fetched_ref"]
        if not isinstance(fetched_ref, str) or not PIN_REF.fullmatch(fetched_ref):
            raise ValueError("invalid gate target ref")
        pinned_at = datetime.fromisoformat(pin["pinned_at"])
        if pinned_at.utcoffset() is None:
            raise ValueError("missing timezone on base pin")
        tip, base = _oid(pin["target_tip"]), _oid(pin["merge_base"])
        if _git(repo, deadline, "rev-parse", "--verify", f"{fetched_ref}^{{commit}}") != tip:
            raise ValueError("base pin target tip does not match the fetched ref")
        if _git(repo, deadline, "merge-base", "--all", candidate, tip) != base:
            raise ValueError("base pin merge base does not match the candidate and target tip")
    except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired) as exc:
        detail = "local base pin verification timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        raise BaseError("gate_base_mismatch", detail) from exc
    return {
        "remote": AUTHORITY, "target_ref": TARGET_REF, "fetched_ref": fetched_ref,
        "target_tip": tip, "merge_base": base, "candidate_sha": candidate,
        "pinned_at": pinned_at.isoformat(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new pin file, outside the candidate checkout")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[3]
    try:
        candidate = _git(repo, time.monotonic() + BASE_TIMEOUT_S, "rev-parse", "--verify", "HEAD")
        pin = fetch_pin(repo, candidate, BASE_TIMEOUT_S)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(pin, output, indent=2)
            output.write("\n")
    except (BaseError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"[v2-gate] gate_base_unavailable: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
