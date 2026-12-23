"""Exercise gate base admission with real Git histories and isolated test stages."""
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import gate_base, gate_selection, run_gate


ROOT = Path(__file__).resolve().parents[3]
DAEMON_TESTS = Path("services/chat-stream-v2/tests")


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
    for path in ("gate-env.json", "test-selection.json", "quarantine_plugin.py", "quarantine_list.py"):
        shutil.copy(ROOT / "scripts" / path, repo / "scripts")
    (repo / "scripts/quarantine-v2.json").write_text('{"version": 2, "nonblocking_tests": []}')
    shutil.copy(ROOT / ".gitignore", repo)
    (repo / DAEMON_TESTS).mkdir(parents=True)
    (repo / DAEMON_TESTS / "test_control.py").write_text("def test_stays(): pass\n")

    def commit(message):
        git(repo, "add", "-A")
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
    return SimpleNamespace(repo=repo, authority=authority, origin=origin, stale=stale, fetch_head=fetch_head_before,
                           common=common, target=target, parent=parent, candidate=candidate, commit=commit)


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
    def run(*options, queued=False, real_coverage=False):
        if real_coverage:
            monkeypatch.syspath_prepend(str(ROOT / "scripts"))
            monkeypatch.setenv("V2_PYTHON_BIN", sys.executable)
        else:
            monkeypatch.setitem(sys.modules, "quarantine_list", SimpleNamespace(load_quarantine=lambda root: {}))
            monkeypatch.setitem(sys.modules, "select_tests", SimpleNamespace(
                check_coverage=lambda repo, base, head, **kwargs: seen.append(("coverage", base))))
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
    assert pin["verified"] is True
    assert seen[:3] == [(stage, history.common) for stage in ("coverage", "contract", "selection")]
    assert (history.repo / ".git/FETCH_HEAD").read_bytes() == history.fetch_head


def test_standalone_gate_fetches_authority_with_stale_local_origin(history, observe_gate):
    code, receipt, seen = observe_gate("--changed-tests")
    assert code == 0 and receipt["passed"]
    assert_verified(receipt, seen, history)
    assert git(history.repo, "rev-parse", "origin/main") == history.stale


def test_single_branch_clone_does_not_need_origin_main(history, observe_gate):
    git(history.origin, "update-ref", "refs/heads/single-branch", history.stale)
    git(history.repo, "remote", "set-branches", "origin", "single-branch")
    git(history.repo, "update-ref", "-d", "refs/remotes/origin/main")
    git(history.repo, "fetch", "-q", "origin")
    history.fetch_head = (history.repo / ".git/FETCH_HEAD").read_bytes()
    assert git(history.repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin") == "refs/remotes/origin/single-branch"
    code, receipt, seen = observe_gate("--changed-tests")
    assert code == 0 and receipt["passed"]
    assert_verified(receipt, seen, history)
    assert not git(history.repo, "for-each-ref", "refs/remotes/origin/main")


def test_fresh_independent_main_advance_passes_at_common_ancestor(history, observe_gate):
    git(history.repo, "checkout", "-q", "main")
    advanced = history.commit("Advance main without merging the candidate")
    git(history.repo, "push", "-q", str(history.authority), f"{advanced}:refs/heads/main")
    git(history.repo, "checkout", "-q", "--detach", history.candidate)
    history.target = advanced
    code, receipt, seen = observe_gate("--changed-tests")
    assert code == 0 and receipt["passed"]
    assert_verified(receipt, seen, history)
    assert receipt["base_pin"]["target_tip"] != receipt["base_pin"]["merge_base"]


def test_real_comparator_detects_blocking_test_removed_since_stale_origin(
        tmp_path, history, observe_gate, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from select_tests import check_coverage

    repo = history.repo
    git(repo, "checkout", "-q", "main")
    lost_test = DAEMON_TESTS / "test_intervening.py"
    (repo / lost_test).write_text("def test_blocking_from_main(): pass\n")
    main_with_test = history.commit("Add a blocking test on public main")
    git(repo, "push", "-q", str(history.authority), "main")
    git(repo, "checkout", "-q", "--detach", main_with_test)
    git(repo, "rm", "-q", str(lost_test))
    (repo / DAEMON_TESTS / "test_candidate.py").write_text("def test_candidate(): pass\n")
    candidate = history.commit("Remove the blocking test on the candidate")
    git(repo, "update-ref", "refs/heads/main", history.stale)

    nested = tmp_path / "nested-detached"
    git(repo, "clone", "-q", "--shared", "--no-checkout", ".", str(nested))
    git(nested, "checkout", "-q", "--detach", candidate)
    old_base = git(nested, "merge-base", "HEAD", "origin/main")
    assert old_base == history.stale
    check_coverage(nested, old_base, candidate, python=sys.executable, timeout=20)
    assert "Coverage loss" not in capsys.readouterr().out

    monkeypatch.setattr(run_gate, "REPO_ROOT", nested)
    code, receipt, seen = observe_gate(real_coverage=True)
    assert code == 1 and not receipt["passed"]
    assert receipt["base_pin"]["verified"] is True
    assert receipt["base_pin"]["merge_base"] == receipt["base_pin"]["target_tip"] == main_with_test
    assert receipt["base_pin"]["candidate_sha"] == candidate
    assert receipt["tiers"][0]["reason"] == "coverage_loss"
    assert "Coverage loss daemon::tests/test_intervening.py::test_blocking_from_main: 1 -> 0" in capsys.readouterr().out
    assert seen[0] == ("contract", main_with_test)


@pytest.mark.parametrize("queued", [True, False], ids=["queued", "unleased"])
def test_gate_pin_when_main_advances(tmp_path, history, observe_gate, monkeypatch, queued):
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

    if queued:
        monkeypatch.setattr(gate_base, "_git", require_local_verification)
    code, receipt, seen = observe_gate("--base-pin", str(pin_path), "--changed-tests", queued=queued)
    assert code == 0 and receipt["passed"]
    if queued:
        assert receipt["base_pin"] == pin and receipt["window"].startswith("hold-")
        assert calls == [
            ("rev-parse", "--verify", f"{pin['fetched_ref']}^{{commit}}"),
            ("rev-parse", "--is-shallow-repository"),
            ("merge-base", "--all", history.candidate, history.target),
        ]
    else:
        assert receipt["base_pin"]["fetched_ref"] != pin["fetched_ref"]
        history.target, history.common = head, history.parent
    assert_verified(receipt, seen, history)


@pytest.mark.parametrize("queued", [False, True], ids=["unleased", "queued"])
def test_shallow_history_cannot_verify_an_apparently_unique_older_base(
        tmp_path, history, observe_gate, monkeypatch, queued):
    repo = history.repo
    old = history.stale
    tree = git(repo, "rev-parse", f"{old}^{{tree}}")

    def commit(message, *parents):
        parent_args = [arg for parent in parents for arg in ("-p", parent)]
        return git(repo, "commit-tree", tree, *parent_args, "-m", message)

    common = commit("True common ancestor", old)
    target = commit("Authoritative target", common)
    side = commit("Independent old branch", old)
    parent = commit("Edge cut by depth limit", common)
    recent = commit("Newer branch", parent)
    candidate = commit("Candidate combining independent histories", side, recent)
    git(repo, "push", "-q", str(history.authority), f"+{target}:refs/heads/main")
    git(repo, "update-ref", "refs/heads/shallow-tip", candidate)

    full = gate_base.fetch_pin(repo, candidate, 10)
    assert full["target_tip"] == target and full["merge_base"] == common
    shallow = tmp_path / "shallow"
    git(repo, "clone", "-q", "--depth=3", "--single-branch", "--branch", "shallow-tip", repo.as_uri(), str(shallow))
    git(shallow, "fetch", "-q", str(history.authority), "refs/heads/main")
    assert git(shallow, "merge-base", "--all", candidate, target) == old
    monkeypatch.setattr(run_gate, "REPO_ROOT", shallow)
    options = []
    if queued:
        git(shallow, "update-ref", full["fetched_ref"], target)
        path = tmp_path / "prebook.json"
        path.write_text(json.dumps(full))
        options = ["--base-pin", str(path)]

    code, receipt, seen = observe_gate(*options, "--changed-tests", queued=queued)
    assert code == 1 and not seen and not receipt["passed"]
    failure = receipt["tiers"][0]
    assert [item["tier"] for item in receipt["tiers"]] == ["setup"]
    assert failure["reason"] == ("gate_base_mismatch" if queued else "gate_base_unavailable")
    assert "shallow" in failure["error"]
    assert receipt["base_pin"]["candidate_sha"] == candidate
    assert receipt["base_pin"]["target_tip"] == target and receipt["base_pin"]["merge_base"] is None


@pytest.mark.parametrize("fault", ["missing", "malformed", "authority", "sha", "tip", "base", "ref", "timestamp"])
def test_queued_gate_refuses_mismatched_pin_before_any_checks(tmp_path, history, observe_gate, fault):
    options = []
    if fault != "missing":
        pin = gate_base.fetch_pin(history.repo, history.candidate, 10)
        if fault == "ref":
            git(history.repo, "update-ref", pin["fetched_ref"], history.stale)
        elif fault == "timestamp":
            pin.pop("pinned_at")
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
    pin = receipt["base_pin"]
    assert pin["verified"] is False and pin["candidate_sha"] == history.candidate
    assert pin["remote"] == str(history.authority) and pin["target_ref"] == "refs/heads/main"
    if fault in {"authority", "sha", "tip", "base", "timestamp"}:
        assert (pin["target_tip"], pin["merge_base"]) == (history.target, history.common)
    elif fault == "ref":
        assert (pin["target_tip"], pin["merge_base"]) == (history.stale, history.stale)
    else:
        assert pin["target_tip"] is None and pin["merge_base"] is None


@pytest.mark.parametrize("failure", ["remote", "target"])
def test_authority_failure_does_not_fall_back_to_origin(tmp_path, history, observe_gate, monkeypatch, failure):
    if failure == "remote":
        monkeypatch.setattr(gate_base, "AUTHORITY", str(tmp_path / "unavailable"))
    else:
        git(history.authority, "update-ref", "-d", "refs/heads/main")
    code, receipt, seen = observe_gate("--changed-tests")
    assert code == 1 and not seen and not receipt["passed"]
    assert [item["reason"] for item in receipt["tiers"]] == ["gate_base_unavailable"]
    pin = receipt["base_pin"]
    assert pin["candidate_sha"] == history.candidate and pin["target_ref"] == "refs/heads/main"
    assert pin["remote"] == gate_base.AUTHORITY and pin["target_tip"] is None and pin["merge_base"] is None


def test_a_failed_authoritative_fetch_says_why(history, tmp_path, monkeypatch):
    monkeypatch.setattr(gate_base, "AUTHORITY", str(tmp_path / "no-such-repository"))
    with pytest.raises(gate_base.BaseError) as raised:
        gate_base.fetch_pin(history.repo, history.candidate, 20.0)
    assert "git fetch failed (exit 128): " in str(raised.value)
    assert "does not appear to be a git repository" in str(raised.value)


def _git_failure(monkeypatch, stderr):
    monkeypatch.setattr(gate_base.subprocess, "run",
                        lambda args, **kwargs: subprocess.CompletedProcess(args, 128, "", stderr))
    with pytest.raises(ValueError) as raised:
        gate_base._git(Path("."), gate_base.time.monotonic() + 10, "fetch")
    return str(raised.value)


_ADDRESSES = [
    "https://invented-user:invented-secret@example.test/r.git",
    "https://invented-secret@example.test/r.git",
    "HTTP://invented@user:invented-secret@example.test/r.git",
    "https://example.test/r.git?access_token=invented-secret&x=1",
    "https://example.test/r.git?x=1&sig=invented-secret",
    "https://invented-\x1bsecret@example.test/r.git",
    "https://invented-first\ninvented-second@example.test/r",
    "https://example.test/r?token=invented-first\ninvented-second&next=1",
    "https://invented-first\n    invented-second@example.test/r",
    "https://example.test/r?token=invented-first\n    invented-second",
    "https://invented-first\u00a0invented-second@example.test/r",
    "https://example.test/r?token=invented-first\u00a0invented-second",
    "https:/\u200b/invented-secret@example.test/r",
    "https:/\u034f/invented-secret@example.test/r",
    "https:/\ufe0f/invented-secret@example.test/r",
    "https://example.test/r?to\u202eken=invented-first\u2066invented-second",
    "https%3A%2F%2Finvented-user%3Ainvented-secret%40example.test%2Fr",
    "https://invented%40user:invented%3Apass@example.test/r",
    "https://invented-a@one.test/r,https://invented-b@two.test/r",
    "https://invented-a@one.test/rhttps://invented-b@two.test/r",
    "invented-user\n@host.example.test:r.git",
    "/private/invented-owner's-invented-path",
    "/private/invented \\' invented-path",
]


@pytest.mark.parametrize("quote", ["'", ""], ids=["quoted", "bare"])
@pytest.mark.parametrize("address", _ADDRESSES)
def test_git_failure_text_never_repeats_git(monkeypatch, address, quote):
    message = _git_failure(monkeypatch, f"fatal: unable to access {quote}{address}{quote}: Permission denied (publickey).")
    assert message == "git fetch failed (exit 128): permission denied"


@pytest.mark.parametrize("stderr, reason", [
    ("fatal: unable to access 'https://invented-secret@example.test/r.git/': Could not resolve host: example.test\n",
     ": could not resolve host"),
    ("fatal: couldn't find remote ref main\n", ": couldn't find remote ref"),
    ("fatal: unable to access 'https://example.test/r.git/': The requested URL returned error: 403\n",
     ": the requested url returned error: 403"),
    ("fatal: Could not read from\n    remote repository.\n", ": could not read from remote repository"),
    ("fatal: unable to access 'https://example.test/r.git/': Failed to connect to example.test port 443 after 10 ms: "
     "Couldn't connect to server\n", ": failed to connect; couldn't connect to server"),
    ("fatal: unable to access 'https://example.test/r.git/': server certificate verification failed. "
     "CAfile: none CRLfile: none\n", ": server certificate verification failed"),
    ("fatal: something invented\n", ": a reason this check does not print"),
    ("", ""),
])
def test_real_git_messages_keep_their_reason(monkeypatch, stderr, reason):
    assert _git_failure(monkeypatch, stderr) == "git fetch failed (exit 128)" + reason
