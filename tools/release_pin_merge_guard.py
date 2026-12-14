#!/usr/bin/env python3
"""Serialize the front-desk merge dispatch with the release owner's open pin."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time


REPO = "HJK6/pentacle"
PIN_NAME = "release-pin.json"
MARKER_NAME = "open-pin.json"
LOCK_SECONDS = 50
READ_SECONDS = 8
MERGE_SECONDS = 40
REFUSED = 73
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


class Refusal(RuntimeError):
    """A named refusal before a protected operation."""


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private_file(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or info.st_nlink != 1):
            raise Refusal("release_pin_guard_state")
    except (OSError, Refusal):
        os.close(fd)
        raise
    return fd


@contextmanager
def _lock(state):
    try:
        info = state.lstat()
        if (not state.is_absolute() or not stat.S_ISDIR(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid()):
            raise Refusal("release_pin_guard_state")
        fd = _private_file(state / "merge.lock", os.O_RDWR | os.O_CREAT)
    except OSError as exc:
        raise Refusal("release_pin_guard_state") from exc
    deadline = time.monotonic() + LOCK_SECONDS
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Refusal("release_pin_guard_busy") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _publish(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write((json.dumps(data, sort_keys=True) + "\n").encode())
            output.flush()
            os.fsync(output.fileno())
            temporary.replace(path)
            _sync_dir(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def _pin_path(path):
    if not path.is_absolute() or path.name != PIN_NAME or path.is_symlink():
        raise Refusal("release_pin_invalid_input")
    return path.parent.resolve(strict=True) / PIN_NAME


def _read_marker(state):
    try:
        fd = _private_file(state / MARKER_NAME, os.O_RDONLY)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refusal("release_pin_guard_state") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversized marker")
        marker = json.loads(raw)
        if (type(marker["schema"]) is not int or marker["schema"] != 1
                or any(not _matches(SHA, marker[key]) for key in ("commit", "tree", "prior_runtime"))
                or not _matches(DIGEST, marker["pin_sha256"])
                or not Path(marker["pin_path"]).is_absolute()
                or Path(marker["pin_path"]).name != PIN_NAME):
            raise ValueError("invalid marker")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise Refusal("release_pin_guard_state") from exc
    return marker


def _read_gh(*args):
    try:
        return subprocess.check_output(["gh", *args], text=True, timeout=READ_SECONDS).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("release_pin_github_read_failed") from exc


def open_pin(state, pin_file, raw):
    pin_file = _pin_path(pin_file)
    pin = json.loads(raw)
    identities = {key: pin[key] for key in ("commit", "tree", "prior_runtime")}
    if any(not _matches(SHA, value) for value in identities.values()):
        raise Refusal("release_pin_invalid_input")
    marker = {"schema": 1, **identities, "pin_sha256": _digest(raw), "pin_path": str(pin_file)}
    with _lock(state):
        if _read_marker(state) is not None:
            raise Refusal("release_pin_open")
        if pin_file.exists():
            raise Refusal("release_pin_file_exists")
        if _read_gh("api", f"repos/{REPO}/commits/main", "--jq", ".sha") != marker["commit"]:
            raise Refusal("release_pin_main_moved")
        _publish(state / MARKER_NAME, marker)
        with os.fdopen(_private_file(pin_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        _sync_dir(pin_file.parent)


def land(state, repo, pr, head, body=None):
    if repo.casefold() != REPO.casefold() or pr < 1 or not _matches(SHA, head):
        raise Refusal("release_pin_invalid_target")
    with _lock(state):
        if _read_marker(state) is not None:
            raise Refusal("release_pin_open")
        binding = json.loads(_read_gh("pr", "view", str(pr), "-R", REPO, "--json", "baseRefName,headRefOid,state"))
        if binding["baseRefName"] != "main" or binding["state"] != "OPEN":
            raise Refusal("release_pin_unexpected_base")
        if binding["headRefOid"] != head:
            raise Refusal("release_pin_head_mismatch")
        try:
            body_args = [] if body is None else ["--body", body]
            return subprocess.run(["gh", "pr", "merge", str(pr), "-R", REPO, "--merge",
                                   "--match-head-commit", head, *body_args], timeout=MERGE_SECONDS).returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refusal("release_pin_merge_unconfirmed") from exc


def _verify_completion(pin_file, marker, path, rollback):
    live = pin_file.parent / "live-run"
    path = path.resolve(strict=True)
    if rollback:
        if path != live / "rollback.json":
            raise Refusal("release_pin_proof_mismatch")
    elif path.name != "verified.json" or path.parent.parent != live or not path.parent.name.startswith("verify-"):
        raise Refusal("release_pin_proof_mismatch")
    raw = path.read_bytes()
    proof = json.loads(raw)
    if proof["pin_sha256"] != marker["pin_sha256"]:
        raise Refusal("release_pin_proof_mismatch")
    if rollback:
        if proof["daemon_sha"] != marker["prior_runtime"]:
            raise Refusal("release_pin_proof_mismatch")
    else:
        seal = (pin_file.parent / "sealed-packet.sha256").read_bytes()
        pin_line = f'{marker["pin_sha256"]}  {PIN_NAME}'.encode()
        if ((proof["commit"], proof["tree"]) != (marker["commit"], marker["tree"])
                or proof["seal_sha256"] != _digest(seal) or seal.splitlines().count(pin_line) != 1):
            raise Refusal("release_pin_proof_mismatch")
        evidence = proof["evidence_sha256"]
        if "runtime-readback.json" not in evidence:
            raise Refusal("release_pin_proof_mismatch")
        for name, expected in evidence.items():
            if Path(name).name != name or _digest((path.parent / name).read_bytes()) != expected:
                raise Refusal("release_pin_proof_mismatch")
    return {"outcome": "rolled_back" if rollback else "verified", "proof_sha256": _digest(raw)}


def close_pin(state, pin_file, *, verified=None, rollback=None, abandon=None):
    pin_file = _pin_path(pin_file)
    with _lock(state):
        marker = _read_marker(state)
        if not marker or marker["pin_path"] != str(pin_file):
            raise Refusal("release_pin_proof_mismatch")
        if pin_file.exists() or not abandon:
            if _digest(pin_file.read_bytes()) != marker["pin_sha256"]:
                raise Refusal("release_pin_proof_mismatch")
        if abandon:
            if (not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", abandon)
                    or os.path.lexists(pin_file.parent / "live-run")):
                raise Refusal("release_pin_abandon_refused")
            disposition = {"outcome": "abandoned", "owner_decision": abandon}
        else:
            disposition = _verify_completion(pin_file, marker, verified or rollback, rollback is not None)
        _publish(pin_file.parent / "merge-pin-close.json", {**marker, **disposition})
        (state / MARKER_NAME).unlink()
        _sync_dir(state)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    land_parser = sub.add_parser("land")
    land_parser.add_argument("--repo", required=True)
    land_parser.add_argument("--pr", type=int, required=True)
    land_parser.add_argument("--head", required=True)
    land_parser.add_argument("--body", help="merge commit body, passed to gh unchanged")
    sub.add_parser("open").add_argument("--pin-file", type=Path, required=True)
    close = sub.add_parser("close")
    close.add_argument("--pin-file", type=Path, required=True)
    disposition = close.add_mutually_exclusive_group(required=True)
    disposition.add_argument("--verified", type=Path)
    disposition.add_argument("--rollback", type=Path)
    disposition.add_argument("--abandon")
    args = parser.parse_args(argv)
    try:
        if args.action == "land":
            return land(args.state_dir, args.repo, args.pr, args.head, args.body)
        if args.action == "open":
            open_pin(args.state_dir, args.pin_file, sys.stdin.buffer.read())
        else:
            close_pin(args.state_dir, args.pin_file, verified=args.verified, rollback=args.rollback,
                      abandon=args.abandon)
    except Refusal as exc:
        print(str(exc), file=sys.stderr)
        return REFUSED
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print("release_pin_invalid_input", file=sys.stderr)
        return REFUSED
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
