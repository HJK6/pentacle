"""Run a sealed release through an adapter imported by the reviewed site launcher."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Protocol

from .release_pin import Refusal, ReleasePin, fields, hex_id, load_release_pin, require, timestamp, unique_json
from .schema_timing import TimingError, verify_packet_section


class ReleaseActions(Protocol):
    """Site code implements these methods with reviewed release operations."""

    def verify_staging(self, packet: ReleasePin) -> None: ...
    def schema_inventory(self, packet: ReleasePin) -> list[dict]: ...
    def schema_readback(self, packet: ReleasePin) -> tuple[str, str]: ...
    def observe(self, packet: ReleasePin) -> dict: ...
    def capture(self, packet: ReleasePin, attempt: Path) -> dict: ...
    def verify_preimage(self, packet: ReleasePin, attempt: Path, preimage: dict) -> None: ...
    def apply(self, packet: ReleasePin, attempt: Path, preimage: dict) -> None: ...
    def verify(self, packet: ReleasePin, attempt: Path) -> None: ...
    def rollback(self, packet: ReleasePin, attempt: Path, preimage: dict) -> None: ...


def utc_now():
    return datetime.now(timezone.utc)


def read_record(directory, name):
    try:
        item = unique_json((directory / name).read_bytes())
    except OSError:
        raise Refusal(f"missing release attempt receipt: {name}") from None
    require(isinstance(item, dict), f"bad release attempt receipt: {name}")
    return item


def write_record(directory, name, value):
    with (directory / name).open("x") as handle:
        json.dump(value, handle, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


@contextmanager
def lock_attempt(directory, *, create=False):
    try:
        lock = (directory / ".lock").open("x" if create else "r+")
    except FileNotFoundError:
        raise Refusal("no admitted attempt for this release pin") from None
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("another operation is using this release attempt") from None
        yield


class ReleaseRunner:
    def __init__(self, *, source, remote, attempts, actions: ReleaseActions, clock=utc_now):
        self.source = Path(source)
        self.remote = remote
        self.attempts = Path(attempts)
        self.actions = actions
        self.clock = clock

    def git(self, *args):
        try:
            return subprocess.check_output(
                ("git", "-C", self.source, *args), text=True, stderr=subprocess.PIPE,
                timeout=10, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            ).strip()
        except (OSError, subprocess.SubprocessError):
            raise Refusal("cannot verify authorized source or ancestry") from None

    def verify_source(self, packet):
        prior, candidate, proof = (packet.plan[key] for key in ("prior", "candidate", "gating"))
        require(self.git("remote", "get-url", "origin") == self.remote and not self.git("status", "--porcelain"),
                "release source has the wrong remote or is dirty")
        landed, tree, prior_tree, tested_tree = self.git(
            "rev-parse", "HEAD", "HEAD^{tree}", f"{prior['commit']}^{{tree}}", f"{proof['tested']}^{{tree}}",
        ).splitlines()
        require((landed, tree, prior_tree, tested_tree) == (candidate["commit"], candidate["tree"],
                                                          prior["tree"], candidate["tree"]),
                "source, prior tree or tested tree differs from the release pin")
        require(tuple(self.git("show", "-s", "--format=%P", landed).split()) == candidate["parents"],
                "landed parents differ from the release pin")
        self.git("merge-base", "--is-ancestor", prior["commit"], landed)
        self.git("merge-base", "--is-ancestor", proof["tested"], landed)
        self.git("merge-base", "--is-ancestor", proof["base"], proof["tested"])
        self.git("merge-base", "--is-ancestor", landed, "refs/remotes/origin/main")
        for item in packet.plan["items"].values():
            self.git("merge-base", "--is-ancestor", item["commit"], landed)

    @staticmethod
    def require_prior(observed, packet, *, original_pid):
        prior = packet.plan["prior"]
        keys = ("commit", "tree", "mode", "pid") if original_pid else ("commit", "tree", "mode")
        require(all(observed.get(key) == prior[key] for key in keys)
                and type(observed.get("pid")) is int and observed["pid"] > 0,
                "serving prior SHA, tree, mode or PID differs from the approved preimage")

    @staticmethod
    def require_candidate(observed, packet):
        candidate = packet.plan["candidate"]
        require(observed.get("commit") == candidate["commit"] and observed.get("tree") == candidate["tree"]
                and type(observed.get("pid")) is int and observed["pid"] > 0
                and observed["pid"] != packet.plan["prior"]["pid"],
                "candidate is not serving at a fresh PID with the approved source identity")

    @staticmethod
    def require_activation(observed, packet):
        expected = dict(packet.plan["prior"]["mode"])
        if packet.plan["activation"]["row1"]:
            expected.update(configured="on", effective="on")
        require(observed.get("mode") == expected, "candidate Row 1 mode differs from the approved activation")

    def verify_schema(self, packet):
        inventory = self.actions.schema_inventory(packet)
        require(tuple(row["name"] for row in inventory) == packet.plan["schema_steps"],
                "packet schema steps differ from the reviewed inventory")
        section = packet.evidence_copy("schema_section")
        protected_sha, current_sha = self.actions.schema_readback(packet)
        require(protected_sha == section["timing"].get("rollback_preimage_sha256"),
                "retained schema rehearsal rollback preimage drifted")
        prebuilds = section.get("prebuilds")
        require(isinstance(prebuilds, dict), "invalid schema prebuild proof list")
        if not prebuilds:
            require(current_sha == section["timing"].get("initial_schema_sha256"),
                    "serving schema differs from its reviewed starting state")
        attachments = {}
        if "schema_prebuild" in packet.evidence:
            for step, value in packet.evidence_copy("schema_prebuild").items():
                files = fields(value, ("retiming", "prior_compatibility"), "schema prebuild evidence")
                require(all(isinstance(raw, str) for raw in files.values()), "invalid raw schema prebuild receipts")
                attachments[step] = {key: text.encode("utf8") for key, text in files.items()}
        try:
            verify_packet_section(section, packet.schema_timing_bytes, inventory, section["scope"],
                                  packet.plan["sealed_at"], prior_activated_at=packet.plan["prior"]["activated_at"],
                                  artifacts=attachments, readback=dict.fromkeys(prebuilds, current_sha))
        except TimingError as exc:
            raise Refusal(str(exc)) from None

    def check(self, packet):
        self.verify_source(packet)
        self.actions.verify_staging(packet)
        self.verify_schema(packet)
        return {"pin_sha256": packet.sha256, "candidate": packet.plan["candidate"]["commit"],
                "tree": packet.plan["candidate"]["tree"], "hosts": packet.plan["hosts"]}

    def apply(self, packet):
        window = packet.apply_window(self.clock())
        self.check(packet)
        prior = self.actions.observe(packet)
        self.require_prior(prior, packet, original_pid=True)
        admitted_at = self.clock()
        require(packet.apply_window(admitted_at) == window, "apply cutoff passed during preflight")

        attempt = self.attempts / packet.sha256
        try:
            attempt.mkdir(mode=0o700)
        except FileExistsError:
            raise Refusal("this release pin already has an attempt") from None
        with lock_attempt(attempt, create=True):
            write_record(attempt, "admitted.json", {"pin_sha256": packet.sha256, "window": window.name,
                                                    "admitted_at": admitted_at.isoformat()})
            require(packet.apply_window(self.clock()) == window, "apply cutoff passed at admission")
            captured = self.actions.capture(packet, attempt)
            require(captured.get("runtime") == prior and hex_id(captured.get("sha256"), 64),
                    "captured rollback preimage differs from the serving prior")
            self.actions.verify_preimage(packet, attempt, captured)
            write_record(attempt, "before.json", captured)
            self.verify_source(packet)
            self.actions.verify_staging(packet)
            self.verify_schema(packet)
            require(self.actions.observe(packet) == prior, "serving prior drifted during preimage capture")
            require(packet.apply_window(self.clock()) == window, "apply cutoff passed during preimage capture")
            self.actions.apply(packet, attempt, captured)
            observed = self.actions.observe(packet)
            self.require_candidate(observed, packet)
            self.require_activation(observed, packet)
            write_record(attempt, "applied.json", observed)
            return observed

    def verify(self, packet):
        attempt = self.attempts / packet.sha256
        with lock_attempt(attempt):
            window = self.read_admission(packet, attempt)
            require(window.start <= self.clock() < window.rollback_until,
                    "outside the admitted window's verify bounds")
            require(not (attempt / "rolled-back.json").exists(), "this release attempt was already rolled back")
            prior = read_record(attempt, "before.json")
            self.require_prior(prior.get("runtime") or {}, packet, original_pid=True)
            self.actions.verify_preimage(packet, attempt, prior)
            applied = read_record(attempt, "applied.json")
            self.require_candidate(applied, packet)
            self.require_activation(applied, packet)
            require(self.actions.observe(packet) == applied, "installed candidate drifted before verify")
            self.actions.verify(packet, attempt)
            require(self.actions.observe(packet) == applied, "installed candidate drifted during verify")
            return applied

    @staticmethod
    def read_admission(packet, attempt):
        record = read_record(attempt, "admitted.json")
        window = next((window for window in packet.windows if window.name == record.get("window")), None)
        require(record.get("pin_sha256") == packet.sha256 and window is not None
                and window.start <= timestamp(record.get("admitted_at")) < window.cutoff,
                "attempt does not bind the approved pin and admitted window")
        return window

    def rollback(self, packet):
        attempt = self.attempts / packet.sha256
        with lock_attempt(attempt):
            window = self.read_admission(packet, attempt)
            require(window.start <= self.clock() < window.rollback_until,
                    "outside the admitted window's rollback bounds")
            require(not (attempt / "rolled-back.json").exists(), "this release attempt was already rolled back")
            prior = read_record(attempt, "before.json")
            self.require_prior(prior.get("runtime") or {}, packet, original_pid=True)
            self.actions.verify_preimage(packet, attempt, prior)
            active = self.actions.observe(packet)
            if active.get("commit") == packet.plan["prior"]["commit"]:
                self.require_prior(active, packet, original_pid=False)
            else:
                self.require_candidate(active, packet)
                if (attempt / "applied.json").exists():
                    require(active == read_record(attempt, "applied.json"), "candidate PID or identity changed before rollback")
            require(self.clock() < window.rollback_until, "rollback window expired during readback")
            self.actions.rollback(packet, attempt, prior)
            restored = self.actions.observe(packet)
            self.require_prior(restored, packet, original_pid=False)
            if active.get("commit") != restored["commit"]:
                require(active["pid"] != restored["pid"], "put-back did not replace the candidate PID")
            write_record(attempt, "rolled-back.json", restored)
            return restored


def main(runner: ReleaseRunner, argv=None):
    """Entry for a fixed site launcher. No packet or CLI argument locates code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("check", "apply", "verify", "rollback"))
    parser.add_argument("pin", type=Path)
    parser.add_argument("--expected-pin-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        packet = load_release_pin(args.pin, args.expected_pin_sha256)
        outcome = {"check": runner.check, "apply": runner.apply, "verify": runner.verify, "rollback": runner.rollback}[
            args.operation
        ](packet)
    except (OSError, Refusal) as exc:
        print(f"REFUSED: {exc if isinstance(exc, Refusal) else type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(outcome, sort_keys=True))
    return 0
