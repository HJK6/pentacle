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
GIT_REASONS = (
    "could not resolve host", "connection timed out", "operation timed out", "connection refused", "connection reset",
    "failed to connect", "couldn't connect to server", "no route to host", "network is unreachable",
    "hung up unexpectedly", "ssl certificate problem", "server certificate verification failed",
    "authentication failed", "could not read username",
    "could not read password", "terminal prompts disabled", "permission denied", "host key verification failed",
    "repository not found", "does not appear to be a git repository", "not a git repository",
    "could not read from remote repository", "couldn't find remote ref", "unknown revision", "bad object",
    "bad revision", "ambiguous argument", "needed a single revision", "not our ref", "early eof",
    "index file corrupt", "no space left on device", "dubious ownership", "cannot lock ref",
)
WINDOW_ENV = "PENTACLE_GATE_WINDOW"
SHA = re.compile(r"[0-9a-f]{40}")
PIN_REF = re.compile(PIN_PREFIX + r"[0-9a-f]{32}")
BasePin = dict[str, str | bool | None]


class BaseError(RuntimeError):
    def __init__(self, reason: str, detail: str, evidence: BasePin):
        super().__init__(detail)
        self.reason = reason
        self.evidence = evidence


def _provenance(candidate: str | None) -> BasePin:
    return {
        "remote": AUTHORITY, "target_ref": TARGET_REF, "candidate_sha": candidate,
        "fetched_ref": None, "target_tip": None, "merge_base": None, "pinned_at": None,
        "verified": False,
    }


def _git_reason(stderr: str) -> str:
    """The known git reasons in `stderr`, in our own words: git's text can hold an address or a
    credential in any shape, so none of it is ever repeated."""
    text = " ".join(stderr.lower().split())
    found = sorted((text.find(reason), reason) for reason in GIT_REASONS if reason in text)
    reasons = [reason for _, reason in found]
    if status := re.search(r"the requested url returned error: ([0-9]{3})(?![0-9])", text):
        reasons.append(f"the requested url returned error: {status[1]}")
    return "; ".join(reasons[:3]) or ("a reason this check does not print" if text else "")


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
        detail = _git_reason(result.stderr)
        raise ValueError(f"git {args[0]} failed (exit {result.returncode})" + (f": {detail}" if detail else ""))
    return result.stdout.strip()


def _oid(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("expected one full commit SHA")
    return value


def _merge_base(repo: Path, deadline: float, candidate: str, tip: str) -> str:
    if _git(repo, deadline, "rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("cannot verify complete ancestry in a shallow repository")
    return _oid(_git(repo, deadline, "merge-base", "--all", candidate, tip))


def fetch_pin(repo: Path, candidate: str, timeout: float) -> BasePin:
    """Fetch into a run-specific ref so concurrent fetches cannot replace the target."""
    deadline = time.monotonic() + timeout
    fetched_ref = PIN_PREFIX + uuid.uuid4().hex
    record = _provenance(candidate)
    record["fetched_ref"] = fetched_ref
    try:
        _oid(candidate)
        if _git(repo, deadline, "ls-remote", "--get-url", AUTHORITY) != AUTHORITY:
            raise ValueError("Git configuration rewrites the authoritative remote URL")
        _git(repo, deadline, "fetch", "--no-tags", "--no-write-fetch-head",
             "--no-recurse-submodules", "--refmap=", AUTHORITY, f"{TARGET_REF}:{fetched_ref}")
        tip = _oid(_git(repo, deadline, "rev-parse", "--verify", f"{fetched_ref}^{{commit}}"))
        record["target_tip"] = tip
        record["merge_base"] = _merge_base(repo, deadline, candidate, tip)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        detail = "authoritative fetch or merge-base lookup timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        raise BaseError("gate_base_unavailable", detail, record) from exc
    record.update(verified=True, pinned_at=datetime.now(timezone.utc).isoformat())
    return record


def resolve(repo: Path, candidate: str, pin_file: Path | None, window: str, timeout: float) -> BasePin:
    if not re.fullmatch(r"hold-[0-9a-f]{32}", window):
        return fetch_pin(repo, candidate, timeout)

    record = _provenance(candidate)
    if pin_file is None:
        raise BaseError("gate_base_mismatch", "queued gate requires a base pin created before booking", record)

    deadline = time.monotonic() + timeout
    try:
        pin = json.loads(pin_file.read_text(encoding="utf-8"))
        if not isinstance(pin, dict):
            raise ValueError("base pin must be a JSON object")
        fetched_ref = pin.get("fetched_ref")
        if not isinstance(fetched_ref, str) or not PIN_REF.fullmatch(fetched_ref):
            raise ValueError("invalid gate target ref")
        record["fetched_ref"] = fetched_ref
        tip = _oid(_git(repo, deadline, "rev-parse", "--verify", f"{fetched_ref}^{{commit}}"))
        record["target_tip"] = tip
        base = _merge_base(repo, deadline, candidate, tip)
        record["merge_base"] = base
        if pin.get("remote") != AUTHORITY or pin.get("target_ref") != TARGET_REF:
            raise ValueError("base pin does not name the authoritative target")
        if pin.get("candidate_sha") != candidate:
            raise ValueError("base pin candidate does not match the checked-out HEAD")
        if pin.get("target_tip") != tip:
            raise ValueError("base pin target tip does not match the fetched ref")
        if pin.get("merge_base") != base:
            raise ValueError("base pin merge base does not match the candidate and target tip")
        timestamp = pin.get("pinned_at")
        if not isinstance(timestamp, str):
            raise ValueError("missing base pin timestamp")
        pinned_at = datetime.fromisoformat(timestamp)
        if pinned_at.utcoffset() is None:
            raise ValueError("missing timezone on base pin")
        record["pinned_at"] = pinned_at.isoformat()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        detail = "local base pin verification timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        raise BaseError("gate_base_mismatch", detail, record) from exc
    record["verified"] = True
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new pin file, outside the candidate checkout")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[3]
    candidate = None
    failure = None
    try:
        candidate = _git(repo, time.monotonic() + BASE_TIMEOUT_S, "rev-parse", "--verify", "HEAD")
        pin = fetch_pin(repo, candidate, BASE_TIMEOUT_S)
    except (BaseError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        failure = str(exc)
        pin = exc.evidence if isinstance(exc, BaseError) else _provenance(candidate)
        pin.update(reason="gate_base_unavailable", error=failure)
    try:
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(pin, output, indent=2)
            output.write("\n")
    except OSError as exc:
        print(f"[v2-gate] gate_base_unavailable: {exc}", file=sys.stderr)
        return 2
    if failure is not None:
        print(f"[v2-gate] gate_base_unavailable: {failure}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
