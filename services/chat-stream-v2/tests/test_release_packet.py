"""Exercise sealed release entry points with real Git and owned runtime fixtures."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import subprocess

import pytest

from deploy.packet.release_pin import ACTIVATION, GATE_TIERS, Refusal, canonical_digest, digest, load_release_pin
from deploy.packet.release_runner import ReleaseRunner, main
from deploy.packet.schema_timing import build_packet_section
from test_plain_release import rig


def git(directory, *args):
    return subprocess.check_output(["git", "-C", directory, *args], text=True, stderr=subprocess.PIPE).strip()


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / "src"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    git(repo, "config", "user.name", "Release Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    remote = str(tmp_path / "public.git")
    git(repo, "remote", "add", "origin", remote)
    subject = repo / "version"
    subject.write_text("prior")
    git(repo, "add", "version")
    git(repo, "commit", "-qm", "prior")
    prior, prior_tree = git(repo, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    git(repo, "switch", "-c", "tested")
    subject.write_text("candidate")
    git(repo, "commit", "-qam", "tested")
    tested = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "--no-edit", "tested")
    landed, tree = git(repo, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    git(repo, "update-ref", "refs/remotes/origin/main", landed)
    return repo, remote, prior, prior_tree, tested, landed, tree


def write_json(path, value):
    data = json.dumps(value, sort_keys=True).encode()
    path.write_bytes(data)
    return digest(data)


def pin_data(source, *, same_tree=True, prior_mode="off"):
    _, _, prior, prior_tree, tested, landed, tree = source
    identity = {"commit": prior, "tree": prior_tree, "pid": 400, "activated_at": "2026-11-10T12:00:00Z",
                "mode": {"configured": prior_mode, "effective": prior_mode, "master": True}}
    schema = {"schema": "pentacle.schema-timing.v1", "completed_at": "2026-11-10T19:47:00Z",
              "scope": {"prior": prior, "candidate": landed, "capture_sha256": "b" * 64,
                        "captured_at": "2026-11-10T19:45:00Z"}, "steps": [], "total_ns": 0,
              "initial_state_sha256": "a" * 64, "full_init_state_sha256": "a" * 64,
              "initial_schema_sha256": "c" * 64, "full_init_schema_sha256": "c" * 64,
              "rollback_preimage_sha256": "d" * 64, "snapshot_files": {}, "inventory": []}
    fixture = {"schema": "pentacle.release-pin.v1", "prior": identity,
               "candidate": {"commit": landed, "tree": tree, "parents": [prior, tested]},
               "gating": {"mode": "same_tree" if same_tree else "exact_landed",
                          "tested": tested if same_tree else landed, "base": prior,
                          "lease_id": "gate-fixture"},
               "hosts": ["host-a", "host-b"], "activation": dict.fromkeys(ACTIVATION, False), "items": {},
               "sealed_at": "2026-11-10T19:55:00Z", "schema_steps": [],
               "schema_timing_sha256": canonical_digest(schema), "artifacts": {},
               "windows": {"stage_open": "2026-11-10T19:00:00Z",
                           "primary": {"start": "2026-11-10T20:00:00Z", "cutoff": "2026-11-10T20:20:00Z",
                                       "rollback_until": "2026-11-10T20:25:00Z"},
                           "fallback": {"start": "2026-11-10T21:00:00Z", "cutoff": "2026-11-10T21:20:00Z",
                                        "rollback_until": "2026-11-10T21:25:00Z"}}}
    fixture["activation"]["row1"] = prior_mode != "on"
    gate_subject = fixture["gating"]["tested"]
    evidence = {
        "stage": {"commit": landed, "tree": tree, "completed_at": "2026-11-10T19:50:00Z", "hosts": fixture["hosts"][:]},
        "prior": deepcopy(identity), "helper": {"route": "plain"},
        "gate": {"schema": "pentacle.v2.gate-evidence.v1", "generated_at": "2026-11-10T18:40:00Z",
                 "gate": "merge", "finished": True, "passed": True, "sha": gate_subject,
                 "source": {"sha_before": gate_subject, "sha_after": gate_subject,
                            "clean_before": True, "clean_after": True},
                 "tiers": [{"tier": tier, "passed": True, "contract_base": prior} for tier in sorted(GATE_TIERS)],
                 "window": None if same_tree else "hold-fixture"},
        "lease": {"id": "gate-fixture", "hold_id": "hold-fixture", "commit": gate_subject,
                  "started_at": "2026-11-10T18:30:00Z", "expires_at": "2026-11-10T19:00:00Z"},
        "schema_timing": schema,
    }
    return fixture, evidence


def seal(root, fixture, evidence):
    root.mkdir(exist_ok=True)
    bound = {}
    for key, payload in evidence.items():
        path = root / (key + ".json")
        bound[key] = {"path": path.name, "sha256": write_json(path, payload)}
    schema = evidence["schema_timing"]
    section = build_packet_section(
        (root / "schema_timing.json").read_bytes(), bound["schema_timing"]["sha256"], schema["inventory"],
        schema["scope"], fixture["sealed_at"], prior_activated_at=fixture["prior"]["activated_at"],
        prebuilds={}, artifacts={},
    )
    path = root / "schema_section.json"
    bound["schema_section"] = {"path": path.name, "sha256": write_json(path, section)}
    terminal = {"schema": "pentacle.test-attempt-event.v1", "attempt_id": "release-test",
                "at": "2026-11-10T18:41:00Z", "state": "terminal", "outcome": "pass",
                "evidence": [{"sha256": bound["gate"]["sha256"]}]}
    path = root / "terminal.json"
    bound["terminal"] = {"path": path.name, "sha256": write_json(path, terminal)}
    if fixture["gating"]["mode"] == "same_tree":
        approval = {"ruling": "fixture-approved", "candidate": fixture["candidate"]["commit"],
                    "tested": fixture["gating"]["tested"], "tree": fixture["candidate"]["tree"],
                    "proofs": {key: bound[key]["sha256"] for key in ("gate", "terminal", "lease")}}
        path = root / "approval.json"
        bound["approval"] = {"path": path.name, "sha256": write_json(path, approval)}
    fixture["artifacts"] = bound
    path = root / "release-pin.json"
    return path, write_json(path, fixture)


class FixtureActions:
    def __init__(self, prior):
        self.state = deepcopy(prior)
        self.calls = []
        self.interrupt = False
        self.schema_current = True

    def verify_staging(self, packet):
        require_route = packet.evidence["helper"]["route"]
        assert require_route == "plain"

    def schema_inventory(self, packet):
        return []

    def schema_readback(self, packet):
        return "d" * 64, ("c" if self.schema_current else "0") * 64

    def observe(self, packet):
        return deepcopy(self.state)

    def capture(self, packet, attempt):
        self.calls.append("capture")
        plist = plistlib.dumps(self.state["mode"], fmt=plistlib.FMT_BINARY)
        (attempt / "before.plist").write_bytes(plist)
        return {"runtime": deepcopy(self.state), "sha256": digest(plist)}

    def verify_preimage(self, packet, attempt, preimage):
        if digest((attempt / "before.plist").read_bytes()) != preimage["sha256"]:
            raise Refusal("preimage drift")

    def apply(self, packet, attempt, preimage):
        self.calls.append("apply")
        if self.interrupt:
            raise Refusal("apply interrupted")
        candidate = packet.plan["candidate"]
        mode = dict(preimage["runtime"]["mode"])
        if packet.plan["activation"]["row1"]:
            mode.update(configured="on", effective="on")
        self.state = {"commit": candidate["commit"], "tree": candidate["tree"], "pid": 401, "mode": mode}

    def verify(self, packet, attempt):
        self.calls.append("verify")

    def rollback(self, packet, attempt, preimage):
        self.calls.append("rollback")
        self.state = {**preimage["runtime"], "pid": 402,
                      "mode": plistlib.loads((attempt / "before.plist").read_bytes())}


def runner_for(tmp_path, source, prior):
    repo, remote = source[:2]
    attempts = tmp_path / "attempts"
    attempts.mkdir(exist_ok=True)
    actions = FixtureActions(prior)
    clock = [datetime(2026, 11, 10, 20, 1, tzinfo=timezone.utc)]
    return ReleaseRunner(source=repo, remote=remote, attempts=attempts, actions=actions, clock=lambda: clock[0]), actions, clock


@pytest.mark.parametrize(("same_tree", "mode"), ((True, "off"), (False, "on")))
def test_common_entry_checks_applies_verifies_and_puts_back(tmp_path, source, same_tree, mode):
    plan, evidence = pin_data(source, same_tree=same_tree, prior_mode=mode)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    for verb in ("check", "apply", "verify", "rollback"):
        assert main(runner, [verb, str(path), "--expected-pin-sha256", expected]) == 0
    assert actions.calls == ["capture", "apply", "verify", "rollback"]
    assert actions.state["mode"] == plan["prior"]["mode"]
    assert actions.state["commit"] == plan["prior"]["commit"] and actions.state["pid"] == 402


@pytest.mark.parametrize("field", ("sha", "host", "window", "action"))
@pytest.mark.parametrize("recompute", (False, True))
def test_tamper_refuses_before_reserving_or_mutating(tmp_path, source, field, recompute):
    plan, evidence = pin_data(source)
    path, approved = seal(tmp_path / "packet", plan, evidence)
    if field == "sha":
        plan["candidate"]["commit"] = "e" * 40
    elif field == "host":
        plan["hosts"].append("unauthorized-host")
    elif field == "window":
        plan["windows"]["primary"]["cutoff"] = "2026-11-10T19:59:00Z"
    else:
        plan["activation"]["run_command"] = True
    altered = write_json(path, plan)
    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    assert main(runner, ["apply", str(path), "--expected-pin-sha256", altered if recompute else approved]) == 2
    assert actions.calls == [] and not list(runner.attempts.iterdir())


@pytest.mark.parametrize("artifact", ("gate", "terminal", "lease", "schema_timing", "approval"))
def test_bound_receipt_changes_refuse_before_mutation(tmp_path, source, artifact):
    plan, evidence = pin_data(source)
    path, approved = seal(tmp_path / "packet", plan, evidence)
    (path.parent / (artifact + ".json")).write_text("{}")
    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    assert main(runner, ["apply", str(path), "--expected-pin-sha256", approved]) == 2
    assert actions.calls == [] and not list(runner.attempts.iterdir())


@pytest.mark.parametrize("link", ("symbolic", "hard"))
def test_receipt_cannot_reference_a_link(tmp_path, source, link):
    plan, evidence = pin_data(source)
    path, approved = seal(tmp_path / "packet", plan, evidence)
    file = path.parent / "gate.json"
    outside = tmp_path / "outside.json"
    file.rename(outside)
    if link == "symbolic":
        file.symlink_to(outside)
    else:
        os.link(outside, file)
    with pytest.raises(Refusal):
        load_release_pin(path, approved)


def test_failed_primary_claim_prevents_fallback_reapply(tmp_path, source):
    plan, evidence = pin_data(source)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    runner, actions, clock = runner_for(tmp_path, source, plan["prior"])
    actions.interrupt = True
    packet = load_release_pin(path, expected)
    with pytest.raises(Refusal, match="apply interrupted"):
        runner.apply(packet)
    clock[0] = datetime(2026, 11, 10, 21, 1, tzinfo=timezone.utc)
    with pytest.raises(Refusal, match="already has an attempt"):
        runner.apply(packet)
    assert actions.calls == ["capture", "apply"]
    assert (runner.attempts / expected / "before.json").is_file()


def test_prebuilt_schema_drift_blocks_apply_without_claim(tmp_path, source):
    plan, evidence = pin_data(source)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    actions.schema_current = False
    with pytest.raises(Refusal, match="serving schema differs"):
        runner.apply(load_release_pin(path, expected))
    assert not list(runner.attempts.iterdir()) and actions.calls == []


def test_verify_and_rollback_refuse_drifted_preimage_and_expired_window(tmp_path, source):
    plan, evidence = pin_data(source)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    runner, _, clock = runner_for(tmp_path, source, plan["prior"])
    packet = load_release_pin(path, expected)
    runner.apply(packet)
    (runner.attempts / expected / "before.plist").write_bytes(b"altered")
    with pytest.raises(Refusal, match="preimage drift"):
        runner.verify(packet)
    with pytest.raises(Refusal, match="preimage drift"):
        runner.rollback(packet)
    clock[0] = datetime(2026, 11, 10, 20, 25, tzinfo=timezone.utc)
    with pytest.raises(Refusal, match="verify bounds"):
        runner.verify(packet)
    with pytest.raises(Refusal, match="rollback bounds"):
        runner.rollback(packet)


@pytest.mark.parametrize("field,value", (("pid", 912), ("tree", "3" * 40), ("mode", {})))
def test_serving_prior_drift_refuses_before_mutation(tmp_path, source, field, value):
    plan, evidence = pin_data(source)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    actions.state[field] = value
    with pytest.raises(Refusal, match="serving prior"):
        runner.apply(load_release_pin(path, expected))
    assert actions.calls == [] and not list(runner.attempts.iterdir())


def test_candidate_wrong_mode_leaves_rollback_available(tmp_path, source, monkeypatch):
    plan, evidence = pin_data(source)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    original_apply = actions.apply

    def apply_wrong_mode(*args):
        original_apply(*args)
        actions.state["mode"] = deepcopy(plan["prior"]["mode"])

    monkeypatch.setattr(actions, "apply", apply_wrong_mode)
    packet = load_release_pin(path, expected)
    with pytest.raises(Refusal, match="candidate Row 1"):
        runner.apply(packet)
    assert not (runner.attempts / expected / "applied.json").exists()
    assert runner.rollback(packet)["mode"] == plan["prior"]["mode"]


def test_verifier_reads_original_schema_bytes(tmp_path, source):
    plan, evidence = pin_data(source)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    packet = load_release_pin(path, expected)
    schema_path = path.parent / "schema_timing.json"
    original_bytes = schema_path.read_bytes()
    schema_path.write_text("{}")
    assert packet.schema_timing_bytes == original_bytes
    mutable = packet.evidence_copy("schema_timing")
    mutable["scope"]["prior"] = "changed"
    assert packet.evidence["schema_timing"]["scope"]["prior"] == plan["prior"]["commit"]


def test_exact_landed_routes_through_plain_release_and_checked_putback(tmp_path, rig):
    from test_plain_release import DEPLOY, PREFIX, changing_plist, invoke

    env, runtime, state, shas, _, calls, plist, original, _, key = changing_plist(rig, tmp_path, "off")
    origin = git(runtime, "remote", "get-url", "origin")
    landed_source = tmp_path / "accepted"
    git(tmp_path, "clone", origin, landed_source)
    git(landed_source, "checkout", "--detach", shas["target"])
    prior, landed = shas["prior"], shas["target"]
    tree = git(landed_source, "rev-parse", "HEAD^{tree}")
    prior_tree = git(landed_source, "rev-parse", f"{prior}^{{tree}}")
    fixture = (landed_source, origin, prior, prior_tree, landed, landed, tree)
    plan, evidence = pin_data(fixture, same_tree=False)
    plan["candidate"]["parents"] = [prior]
    plan["prior"]["pid"] = evidence["prior"]["pid"] = 100
    path, approved = seal(tmp_path / "packet", plan, evidence)

    class PlainActions(FixtureActions):
        def observe(self, packet):
            current = json.loads(state.read_bytes())
            commit = current["serving"]
            configured = plistlib.loads(plist.read_bytes())["EnvironmentVariables"][key]
            return {"commit": commit, "tree": git(landed_source, "rev-parse", f"{commit}^{{tree}}"),
                    "pid": current["pid"], "mode": {"configured": configured, "effective": configured, "master": True}}

        def capture(self, packet, attempt):
            actual = plist.read_bytes()
            (attempt / "before.plist").write_bytes(actual)
            return {"runtime": self.observe(packet), "sha256": digest(actual)}

        def apply(self, packet, attempt, preimage):
            release = invoke(env, packet.plan["candidate"]["commit"])
            assert release.returncode == 0, release

        def verify(self, packet, attempt):
            self.launchd("verify", "candidate", str(self.observe(packet)["pid"]))

        def rollback(self, packet, attempt, preimage):
            current = self.observe(packet)
            self.launchd("stop", calls["bootout"][1], str(current["pid"]))
            self.launchd("install", "prior")
            git(runtime, "checkout", "--detach", packet.plan["prior"]["commit"])
            subprocess.run(["launchctl", *calls["bootstrap"]], env=env, check=True, timeout=10)
            self.launchd("verify", "prior", str(self.observe(packet)["pid"]))

        @staticmethod
        def launchd(action, *argv):
            if action != "stop":
                argv = (str(plist), env[PREFIX + "PREIMAGE_DIR"] + ".launchd", *argv)
            subprocess.run([env[PREFIX + "RUNTIME_PYTHON"], str(DEPLOY / "release_launchd.py"), action, *argv],
                           env=env, check=True, timeout=10)

    attempts = tmp_path / "attempts"
    attempts.mkdir()
    runner = ReleaseRunner(source=landed_source, remote=origin, attempts=attempts, actions=PlainActions(plan["prior"]),
                           clock=lambda: datetime(2026, 11, 10, 20, 1, tzinfo=timezone.utc))
    for operation in ("check", "apply", "verify", "rollback"):
        assert main(runner, [operation, str(path), "--expected-pin-sha256", approved]) == 0
    assert plist.read_bytes() == original and plist.stat().st_mode & 0o777 == 0o640
    observed = json.loads(state.read_bytes())
    assert observed["restarts"] == [landed, prior] and observed["pid"] == 102
    assert observed["calls"] == [calls["bootout"], calls["clone"], calls["bootstrap"],
                                 calls["bootout"], calls["bootstrap"]]


@pytest.mark.parametrize("defect, refusal", (
    ("stale_snapshot", "schema timing does not bind"),
    ("reordered_steps", "schema timing does not bind"),
    ("incompatible_slow_step", "needs a compatible redesign"),
))
def test_resigned_invalid_schema_refuses_before_mutation(tmp_path, source, defect, refusal):
    plan, evidence = pin_data(source)
    path, _ = seal(tmp_path / "packet", plan, evidence)
    schema = evidence["schema_timing"]
    for name in ("rebuild", "backfill"):
        schema["inventory"].append({"name": name, "changes": ["checkpoint:" + name],
                                    "additive": False, "backfill": True})
        schema["steps"].append({"name": name, "started_at": "2026-11-10T19:46:00Z",
                                "finished_at": "2026-11-10T19:46:00Z", "duration_ns": 1,
                                "passed": True, "state_sha256": "a" * 64})
    names = ["rebuild", "backfill"]
    if defect == "stale_snapshot":
        schema["scope"]["captured_at"] = "2026-11-10T11:00:00Z"
    elif defect == "reordered_steps":
        names.reverse()
    else:
        schema["steps"][0]["duration_ns"] = 21_000_000_000
    schema["total_ns"] = sum(row["duration_ns"] for row in schema["steps"])
    plan["schema_steps"] = names
    plan["schema_timing_sha256"] = canonical_digest(schema)
    raw_sha = write_json(path.parent / "schema_timing.json", schema)
    plan["artifacts"]["schema_timing"]["sha256"] = raw_sha
    section = {"schema": "pentacle.release-schema-timing.v1", "scope": schema["scope"],
               "inventory_ids": names, "timing": schema, "timing_raw_sha256": raw_sha,
               "timing_canonical_sha256": plan["schema_timing_sha256"], "prebuilds": {}}
    plan["artifacts"]["schema_section"]["sha256"] = write_json(path.parent / "schema_section.json", section)
    approved = write_json(path, plan)

    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    actions.schema_inventory = lambda packet: schema["inventory"]
    with pytest.raises(Refusal, match=refusal):
        runner.apply(load_release_pin(path, approved))
    assert actions.calls == [] and not list(runner.attempts.iterdir())


def test_cutoff_during_attempt_creation_never_captures_or_applies(tmp_path, source):
    plan, evidence = pin_data(source)
    path, expected = seal(tmp_path / "packet", plan, evidence)
    runner, actions, _ = runner_for(tmp_path, source, plan["prior"])
    packet = load_release_pin(path, expected)
    cutoff = packet.windows[0].cutoff
    before_cutoff = datetime(2026, 11, 10, 20, 19, 59, tzinfo=timezone.utc)
    ticks = iter((before_cutoff, before_cutoff, cutoff))
    runner.clock = lambda: next(ticks)
    with pytest.raises(Refusal, match="outside an authorized apply window"):
        runner.apply(packet)
    attempt = runner.attempts / expected
    admitted = json.loads((attempt / "admitted.json").read_bytes())
    assert admitted["admitted_at"] == before_cutoff.isoformat()
    assert actions.calls == [] and not (attempt / "before.json").exists()
