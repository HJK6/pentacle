"""Exercise gate base admission with real Git histories and isolated test stages."""
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tools import gate_base, gate_selection, run_gate


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def history(tmp_path, monkeypatch):
    repo = tmp_path / "candidate"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.test")
    (repo / "scripts").mkdir()
    shutil.copy(run_gate.REPO_ROOT / "scripts/gate-env.json", repo / "scripts")
    git(repo, "add", "scripts")

    def commit(message):
        git(repo, "commit", "-qm", message, "--allow-empty")
        return git(repo, "rev-parse", "HEAD")

    stale = commit("Old upstream")
    origin = tmp_path / "stale-origin"
    git(repo, "clone", "-q", "--bare", ".", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "fetch", "-q", "origin")
    fetch_head_before = (repo / ".git/FETCH_HEAD").read_bytes()

    common = commit("Common ancestor")
    target = commit("Authoritative main")
    git(repo, "checkout", "-q", "--detach", common)
    parent = commit("Candidate parent")
    candidate = commit("Candidate")
    authority = tmp_path / "authority"
    git(repo, "clone", "-q", "--bare", ".", str(authority))

    monkeypatch.setattr(gate_base, "AUTHORITY", str(authority))
    monkeypatch.setattr(run_gate, "REPO_ROOT", repo)
    return SimpleNamespace(repo=repo, authority=authority, stale=stale, fetch_head=fetch_head_before,
                           common=common, target=target, parent=parent, candidate=candidate)


@pytest.fixture
def observe_gate(tmp_path, history, monkeypatch):
    seen = []

    def contract(evidence, base, timeout):
        seen.append(("contract", base))
        return run_gate._result("daemon_contract", code=0, passed=True)

    def tier(name, *args, **kwargs):
        seen.append(("tier", name))
        return run_gate._result(name, code=0, passed=True)

    def changed_tests(repo, base):
        seen.append(("selection", base))
        return ["tests/test_fixture.py"], []

    monkeypatch.setattr(run_gate, "_preflight", lambda *args, **kwargs: (0, False))
    monkeypatch.setattr(run_gate, "_run_daemon_contract", contract)
    monkeypatch.setattr(run_gate, "_run_tier", tier)
    monkeypatch.setattr(run_gate, "_run_advisory", lambda *args: None)
    monkeypatch.setattr(gate_selection, "stack", changed_tests)
    monkeypatch.setitem(sys.modules, "quarantine_list", SimpleNamespace(load_quarantine=lambda root: {}))
    monkeypatch.setitem(sys.modules, "select_tests", SimpleNamespace(
        check_coverage=lambda repo, base, head, **kwargs: seen.append(("coverage", base))))

    def run(*options, queued=False):
        window = "hold-" + "1" * 32 if queued else "pytest session"
        monkeypatch.setenv(gate_base.WINDOW_ENV, window)
        evidence = tmp_path / "evidence"
        monkeypatch.setattr(sys, "argv", ["run_gate.py", "merge", "--evidence-dir", str(evidence), *options])
        code = run_gate.main()
        receipt = json.loads((evidence / "v2-merge-evidence.json").read_text())
        return code, receipt, seen

    return run


def assert_verified(receipt, seen, history):
    pin = receipt["base_pin"]
    assert pin["remote"] == str(history.authority)
    assert pin["target_ref"] == "refs/heads/main"
    assert pin["target_tip"] == history.target
    assert pin["merge_base"] == history.common
    assert pin["candidate_sha"] == receipt["sha"] == history.candidate
    assert seen[:3] == [(stage, history.common) for stage in ("coverage", "contract", "selection")]
    assert git(history.repo, "rev-parse", "origin/main") == history.stale
    assert (history.repo / ".git/FETCH_HEAD").read_bytes() == history.fetch_head


def test_standalone_gate_fetches_authority_with_stale_local_origin(history, observe_gate):
    code, receipt, seen = observe_gate("--changed-tests")
    assert code == 0 and receipt["passed"]
    assert_verified(receipt, seen, history)


def test_queued_gate_keeps_prebook_pin_when_main_advances(tmp_path, history, observe_gate, monkeypatch):
    pin = gate_base.fetch_pin(history.repo, history.candidate, 10)
    pin_path = tmp_path / "prebook.json"
    pin_path.write_text(json.dumps(pin))

    tree = git(history.repo, "rev-parse", f"{history.target}^{{tree}}")
    head = git(history.repo, "commit-tree", tree, "-p", history.target, "-p", history.parent, "-m", "Advance main")
    git(history.repo, "push", "-q", str(history.authority), f"{head}:refs/heads/main")
    refreshed = gate_base.fetch_pin(history.repo, history.candidate, 10)
    assert (refreshed["target_tip"], refreshed["merge_base"]) == (head, history.parent)

    calls = []
    real_git = gate_base._git

    def require_local_verification(repo, deadline, *args):
        assert args[0] in {"rev-parse", "merge-base"}, args
        calls.append(args)
        return real_git(repo, deadline, *args)

    monkeypatch.setattr(gate_base, "_git", require_local_verification)
    code, receipt, seen = observe_gate("--base-pin", str(pin_path), "--changed-tests", queued=True)
    assert code == 0 and receipt["passed"]
    assert receipt["base_pin"] == pin and receipt["window"].startswith("hold-")
    assert calls == [
        ("rev-parse", "--verify", f"{pin['fetched_ref']}^{{commit}}"),
        ("merge-base", "--all", history.candidate, history.target),
    ]
    assert_verified(receipt, seen, history)


@pytest.mark.parametrize("fault", ["missing", "malformed", "authority", "sha", "tip", "base", "ref"])
def test_queued_gate_refuses_mismatched_pin_before_any_checks(tmp_path, history, observe_gate, fault):
    options = []
    if fault != "missing":
        pin = gate_base.fetch_pin(history.repo, history.candidate, 10)
        if fault == "ref":
            git(history.repo, "update-ref", pin["fetched_ref"], history.stale)
        else:
            replacements = {
                "authority": {"remote": "origin"},
                "sha": {"candidate_sha": history.common},
                "tip": {"target_tip": history.common},
                "base": {"merge_base": history.stale},
            }
            pin.update(replacements.get(fault, {}))
        path = tmp_path / "pin.json"
        path.write_text("{" if fault == "malformed" else json.dumps(pin))
        options = ["--base-pin", str(path)]

    code, receipt, seen = observe_gate(*options, "--changed-tests", queued=True)
    assert code == 1 and not seen and not receipt["passed"]
    assert [item["reason"] for item in receipt["tiers"]] == ["gate_base_mismatch"]


def test_authority_failure_does_not_fall_back_to_origin(tmp_path, observe_gate, monkeypatch):
    monkeypatch.setattr(gate_base, "AUTHORITY", str(tmp_path / "unavailable"))
    code, receipt, seen = observe_gate("--changed-tests")
    assert code == 1 and not seen and not receipt["passed"]
    assert [item["reason"] for item in receipt["tiers"]] == ["gate_base_unavailable"]
