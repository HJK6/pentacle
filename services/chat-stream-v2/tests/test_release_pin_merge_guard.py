"""Protected relay dispatch and release pin lifecycle in disposable state."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest


MODULE = Path(__file__).resolve().parents[3] / "tools" / "release_pin_merge_guard.py"
SPEC = importlib.util.spec_from_file_location("release_pin_merge_guard", MODULE)
assert SPEC and SPEC.loader
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)

MAIN = "a" * 40
TREE = "b" * 40
PRIOR = "c" * 40
HEAD = "d" * 40
PIN = (json.dumps({"commit": MAIN, "tree": TREE, "prior_runtime": PRIOR}) + "\n").encode()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    state = tmp_path / "guard"
    state.mkdir(mode=0o700)
    pin = tmp_path / guard.PIN_NAME
    calls = []

    def read_gh(*args):
        if args[0] == "api":
            return MAIN
        return json.dumps({"baseRefName": "main", "state": "OPEN", "headRefOid": HEAD})

    def merge(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(guard, "_read_gh", read_gh)
    monkeypatch.setattr(guard.subprocess, "run", merge)
    return state, pin, calls


def test_open_pin_refuses_and_verified_exact_close_restores_dispatch(rig):
    state, pin, calls = rig
    guard.open_pin(state, pin, PIN)
    assert pin.read_bytes() == PIN
    with pytest.raises(guard.Refusal, match="release_pin_open"):
        guard.land(state, guard.REPO, 1014, HEAD)
    assert calls == []

    proof_dir = pin.parent / "live-run" / "verify-fixture"
    proof_dir.mkdir(parents=True)
    runtime = proof_dir / "runtime-readback.json"
    runtime.write_text("{}\n")
    manifest = f"{guard._digest(PIN)}  release-pin.json\n".encode()
    (pin.parent / "sealed-packet.sha256").write_bytes(manifest)
    proof = proof_dir / "verified.json"
    verification = {"commit": MAIN, "tree": TREE, "pin_sha256": guard._digest(PIN),
                    "seal_sha256": guard._digest(manifest),
                    "evidence_sha256": {runtime.name: guard._digest(runtime.read_bytes())}}
    proof.write_text(json.dumps({**verification, "tree": HEAD}))
    with pytest.raises(guard.Refusal, match="release_pin_proof_mismatch"):
        guard.close_pin(state, pin, verified=proof)
    proof.write_text(json.dumps(verification))
    runtime.write_text("{\"changed\":true}\n")
    with pytest.raises(guard.Refusal, match="release_pin_proof_mismatch"):
        guard.close_pin(state, pin, verified=proof)
    assert (state / guard.MARKER_NAME).exists()
    runtime.write_text("{}\n")
    guard.close_pin(state, pin, verified=proof)
    assert json.loads((pin.parent / "merge-pin-close.json").read_text())["outcome"] == "verified"
    assert guard.land(state, guard.REPO, 1014, HEAD) == 0
    assert calls == [["gh", "pr", "merge", "1014", "-R", guard.REPO, "--merge", "--match-head-commit", HEAD]]


def test_rollback_closes_only_its_pin_and_restored_prior(rig):
    state, pin, _ = rig
    guard.open_pin(state, pin, PIN)
    live = pin.parent / "live-run"
    live.mkdir()
    proof = live / "rollback.json"
    proof.write_text(json.dumps({"pin_sha256": "0" * 64, "daemon_sha": PRIOR}))
    with pytest.raises(guard.Refusal, match="release_pin_proof_mismatch"):
        guard.close_pin(state, pin, rollback=proof)
    proof.write_text(json.dumps({"pin_sha256": guard._digest(PIN), "daemon_sha": MAIN}))
    with pytest.raises(guard.Refusal, match="release_pin_proof_mismatch"):
        guard.close_pin(state, pin, rollback=proof)
    proof.write_text(json.dumps({"pin_sha256": guard._digest(PIN), "daemon_sha": PRIOR}))
    guard.close_pin(state, pin, rollback=proof)
    assert json.loads((pin.parent / "merge-pin-close.json").read_text())["outcome"] == "rolled_back"


@pytest.mark.parametrize("orphan", [False, True])
def test_owner_can_abandon_only_before_apply(rig, orphan):
    state, pin, _ = rig
    guard.open_pin(state, pin, PIN)
    if orphan:
        pin.unlink()
    live = pin.parent / "live-run"
    live.mkdir()
    with pytest.raises(guard.Refusal, match="release_pin_abandon_refused"):
        guard.close_pin(state, pin, abandon="a1234567")
    live.rmdir()
    guard.close_pin(state, pin, abandon="a1234567")
    assert json.loads((pin.parent / "merge-pin-close.json").read_text())["owner_decision"] == "a1234567"


def test_unsafe_missing_or_malformed_state_refuses(rig):
    state, _, calls = rig
    for bad_path in (state / "absent", state / "linked"):
        if bad_path.name == "linked":
            bad_path.symlink_to(state)
        with pytest.raises(guard.Refusal, match="release_pin_guard_state"):
            guard.land(bad_path, guard.REPO, 1014, HEAD)
    marker = state / guard.MARKER_NAME
    marker.write_text("{malformed")
    marker.chmod(0o600)
    with pytest.raises(guard.Refusal, match="release_pin_guard_state"):
        guard.land(state, guard.REPO, 1014, HEAD)
    assert calls == []


def test_lock_wait_is_bounded_and_merge_timeout_has_named_refusal(rig, monkeypatch):
    state, _, _ = rig
    monkeypatch.setattr(guard, "LOCK_SECONDS", 0)
    with guard._lock(state), pytest.raises(guard.Refusal, match="release_pin_guard_busy"):
        guard.land(state, guard.REPO, 1014, HEAD)

    def timeout(args, **kwargs):
        assert kwargs["timeout"] == guard.MERGE_SECONDS
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(guard.subprocess, "run", timeout)
    with pytest.raises(guard.Refusal, match="release_pin_merge_unconfirmed"):
        guard.land(state, guard.REPO, 1014, HEAD)


@pytest.mark.parametrize("first", ["merge", "pin"])
def test_pin_publication_and_github_dispatch_share_the_same_lock(rig, monkeypatch, first):
    state, pin, calls = rig
    holding, contend, continue_first = Event(), Event(), Event()
    real_flock = guard.fcntl.flock

    def observed_lock(fd, operation):
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            contend.set()
            raise

    def read_gh(*args):
        if args[0] == "api":
            if first == "pin":
                holding.set()
                assert continue_first.wait(5)
            return HEAD if calls else MAIN
        return json.dumps({"baseRefName": "main", "state": "OPEN", "headRefOid": HEAD})

    def merge(args, **kwargs):
        calls.append(args)
        holding.set()
        assert continue_first.wait(5)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(guard.fcntl, "flock", observed_lock)
    monkeypatch.setattr(guard, "_read_gh", read_gh)
    monkeypatch.setattr(guard.subprocess, "run", merge)
    actions = {"merge": (guard.land, state, guard.REPO, 1014, HEAD), "pin": (guard.open_pin, state, pin, PIN)}
    other = "pin" if first == "merge" else "merge"
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(*actions[first])
        try:
            assert holding.wait(5)
            loser = pool.submit(*actions[other])
            assert contend.wait(5)
        finally:
            continue_first.set()
        winner.result(timeout=5)
        expected = "release_pin_main_moved" if first == "merge" else "release_pin_open"
        with pytest.raises(guard.Refusal, match=expected):
            loser.result(timeout=5)
    assert bool(calls) == (first == "merge")


TRAILERS = "".join(f"Coverage-Drop: tests/test_drop_{n:02d}.py::test_case\n" for n in range(30))
FAKE_GH = '''import json, os, subprocess, sys
args, repo = sys.argv[1:], os.environ["FAKE_REPO"]
if args[:2] == ["pr", "view"]:
    print(json.dumps({"baseRefName": "main", "state": "OPEN", "headRefOid": os.environ["FAKE_HEAD"]}))
elif args[:2] == ["pr", "merge"]:
    head = args[args.index("--match-head-commit") + 1]
    body = args[args.index("--body") + 1] if "--body" in args else ""
    git = lambda *a, **k: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, text=True, **k).stdout.strip()
    tree = git("merge-tree", "--write-tree", "main", head)
    commit = git("commit-tree", tree, "-p", "main", "-p", head, "-F", "-", input=f"Merge pull request #{args[2]}\\n\\n{body}")
    git("update-ref", "refs/heads/main", commit)
else:
    sys.exit(2)
'''


def test_land_passes_merge_body_through_unchanged(rig):
    state, _, calls = rig
    assert guard.land(state, guard.REPO, 1014, HEAD, body=TRAILERS) == 0
    assert calls == [["gh", "pr", "merge", "1014", "-R", guard.REPO, "--merge", "--match-head-commit", HEAD,
                      "--body", TRAILERS]]


def test_coverage_drop_trailers_survive_byte_equal_on_merged_head(tmp_path):
    repo, bin_dir, state = tmp_path / "origin", tmp_path / "bin", tmp_path / "guard"
    state.mkdir(mode=0o700)
    bin_dir.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                                    text=True).stdout.strip()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git("config", "user.email", "gate@example.invalid")
    git("config", "user.name", "gate")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("switch", "-q", "-c", "lane")
    git("commit", "-q", "--allow-empty", "-m", "lane")
    head = git("rev-parse", "HEAD")
    git("switch", "-q", "main")
    fake = bin_dir / "gh"
    fake.write_text(f"#!{sys.executable}\n{FAKE_GH}")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_REPO": str(repo),
           "FAKE_HEAD": head}
    result = subprocess.run([sys.executable, "-I", str(MODULE), "--state-dir", str(state), "land", "--repo",
                             guard.REPO, "--pr", "1014", "--head", head, "--body", TRAILERS],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert git("rev-parse", "main^2") == head
    message = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%B", "main"], check=True,
                             capture_output=True).stdout
    dropped = [line for line in message.splitlines(keepends=True) if line.startswith(b"Coverage-Drop: ")]
    assert len(dropped) == 30
    assert b"".join(dropped) == TRAILERS.encode()
