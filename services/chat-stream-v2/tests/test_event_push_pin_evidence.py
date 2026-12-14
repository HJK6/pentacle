from __future__ import annotations

import builtins
import importlib.util
from pathlib import Path


def test_pin_import_does_not_require_deploy_controller(monkeypatch):
    original_import = builtins.__import__

    def reject_controller(name, *args, **kwargs):
        if name == "deploy.deploy":
            raise ModuleNotFoundError("controller intentionally unavailable")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_controller)
    path = Path(__file__).resolve().parents[1] / "tools" / "event_push_pin.py"
    spec = importlib.util.spec_from_file_location("isolated_event_push_pin", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


import json
import subprocess
import pytest
from tools.event_push_pin import DeployError, _load_gate_evidence


SHA = "c" * 40


def _row(tier, **overrides):
    row = {
        "tier": tier,
        "command": [],
        "returncode": 0,
        "timed_out": False,
        "counts": {"tests": 3, "failures": 0, "errors": 0, "skipped": 0},
        "passed": True,
        "reason": None,
    }
    row.update(overrides)
    return row


def _evidence(tiers):
    return {
        "schema": "pentacle.v2.gate-evidence.v1",
        "gate": "merge",
        "sha": SHA,
        "source": {
            "sha_before": SHA, "sha_after": SHA,
            "clean_before": True, "clean_after": True,
        },
        "tiers": tiers,
        "passed": True,
    }


def _load(tmp_path, payload):
    path = tmp_path / "gate.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return _load_gate_evidence(path, SHA)


@pytest.mark.parametrize("tiers", [
    [_row("unit"), _row("smoke")],
    [{"tier": "unit", "passed": True}, {"tier": "smoke", "passed": True}],
    [_row("unit"), _row("smoke"), _row("usage_manifest", counts=None)],
], ids=["canonical", "legacy_minimal", "usage_manifest"])
def test_valid_gate_evidence_loads(tmp_path, tiers):
    payload = _evidence(tiers)
    assert _load(tmp_path, payload) == payload


@pytest.mark.parametrize("tiers, message", [
    ([_row("unit", returncode=1), _row("smoke")], "tier unit contradicts passed"),
    ([_row("unit"), _row("smoke", timed_out=True)], "tier smoke contradicts passed"),
    ([_row("unit", counts={"failures": 1, "errors": 0}), _row("smoke")],
     "tier unit contradicts passed"),
    ([_row("unit"), _row("smoke", counts={"failures": 0, "errors": 2})],
     "tier smoke contradicts passed"),
    ([_row("unit"), _row("unit", passed=False, returncode=1), _row("smoke")],
     "repeats tier unit"),
    ([_row("unit"), _row("unit"), _row("smoke")], "repeats tier unit"),
    ([_row("unit"), _row("smoke"), _row("source_integrity", passed=False, returncode=125)],
     "top-level pass contradicts failing tier source_integrity"),
    ([_row("unit"), _row("smoke"), None], "tier row is malformed"),
    ([_row("unit", returncode=True), _row("smoke")], "tier unit contradicts passed"),
], ids=["rc_nonzero", "timed_out", "count_failures", "count_errors",
        "duplicate_conflicting_tier", "duplicate_passing_tier", "failed_extra_row",
        "non_dict_row", "bool_returncode"])
def test_contradictory_gate_evidence_is_refused(tmp_path, tiers, message):
    with pytest.raises(DeployError, match="^gate evidence " + message + "$"):
        _load(tmp_path, _evidence(tiers))


@pytest.mark.parametrize("overrides", [
    {"tier": ""}, {"tier": None}, {"tier": 1},
    {"passed": 1}, {"passed": None},
    {"returncode": False}, {"returncode": 0.0}, {"returncode": None},
    {"timed_out": 0}, {"timed_out": None},
    {"counts": []}, {"counts": {}},
    {"counts": {"failures": False, "errors": 0}},
    {"counts": {"failures": 0, "errors": False}},
    {"counts": {"failures": 0.0, "errors": 0}},
])
def test_malformed_success_fields_are_refused(tmp_path, overrides):
    with pytest.raises(DeployError):
        _load(tmp_path, _evidence([_row("unit") | overrides, _row("smoke")]))


@pytest.mark.parametrize("field, value, message", [
    ("sha", "d" * 40, "gate evidence sha does not match deploy sha"),
    ("passed", False, "gate evidence is not passing"),
    ("tiers", [_row("unit")], "gate evidence is missing a passing v2 unit or smoke tier"),
])
def test_existing_refusals_keep_their_messages(tmp_path, field, value, message):
    payload = _evidence([_row("unit"), _row("smoke")])
    payload[field] = value
    with pytest.raises(DeployError, match="^" + message + "$"):
        _load(tmp_path, payload)


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def merged(tmp_path, monkeypatch):
    """A gated PR head and merge commits over it: one with the head's tree, one that differs, one not over it."""
    from tools import event_push_pin
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", str(repo))
    ident = ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
    (repo / "f").write_text("main")
    _git(repo, "add", "f")
    _git(repo, *ident, "commit", "-qm", "main")
    main = _git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("head")
    _git(repo, *ident, "commit", "-qam", "head")
    head = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    other = _git(repo, "rev-parse", f"{main}^{{tree}}")
    commit = lambda tree_id, *parents: _git(repo, *ident, "commit-tree", tree_id, "-m", "m",
                                            *[arg for parent in parents for arg in ("-p", parent)])
    monkeypatch.setattr(event_push_pin, "REPO_ROOT", repo)
    return {"head": head, "tree": tree, "same": commit(tree, main, head),
            "different": commit(other, main, head), "not_parent": commit(tree, main)}


def _gated(tmp_path, sha):
    payload = _evidence([_row("unit"), _row("smoke")])
    payload.update(sha=sha, source={**payload["source"], "sha_before": sha, "sha_after": sha})
    path = tmp_path / "gate.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_parent_gate_with_the_same_tree_carries_to_the_merge_commit(tmp_path, merged):
    from tools.event_push_pin import _require_gate_evidence
    assert _require_gate_evidence(_gated(tmp_path, merged["head"]), merged["same"]) == {
        "gated_commit": merged["head"], "gated_tree": merged["tree"],
        "release_commit": merged["same"], "release_tree": merged["tree"],
        "same_gate": "gate kind, tiers and validator; the evidence names no profile or runner"}


@pytest.mark.parametrize("release", ["different", "not_parent"])
def test_a_different_tree_or_a_non_parent_gate_needs_an_exact_gate(tmp_path, merged, release):
    with pytest.raises(DeployError, match="^gate evidence sha does not match deploy sha$"):
        _load_gate_evidence(_gated(tmp_path, merged["head"]), merged[release])
