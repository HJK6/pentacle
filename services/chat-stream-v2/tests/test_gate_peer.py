"""Exercise bundle admission and the peer's real lock through a fake SSH transport."""
import base64
import hashlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gate_peer", SERVICE / "tools/gate_peer.py")
peer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(peer)


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x",
                    "commit", "--allow-empty", "-m", "initial"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    bundle = tmp_path / "candidate.bundle"
    subprocess.run(["git", "-C", str(repo), "bundle", "create", str(bundle), "HEAD"],
                   check=True, capture_output=True)
    machine = SimpleNamespace(name="x", ssh_target="x")
    monkeypatch.setattr(peer.machines, "load_machines", lambda: (machine,))
    monkeypatch.setattr(peer.subprocess, "check_output", lambda *args, **kwargs: str(repo))
    return ["--peer", "x", "--tier", "contract", "--bundle", str(bundle), "--commit", sha,
            "--venv", "/missing", "--evidence-dir", str(tmp_path / "evidence")]


def fake_ssh(monkeypatch, tmp_path, takeover=False, mismatch=False):
    def command(_target, remote, **_kwargs):
        parts = shlex.split(remote)
        code = parts[2].replace('Path("/tmp")', f'Path({str(tmp_path)!r})')
        code = code.replace('dir="/tmp"', f'dir={str(tmp_path)!r}')
        code = code.replace('Path.home() / ".local/state/pentacle-peer-gate"', f'Path({str(tmp_path / "state")!r})')
        if takeover:
            code = code.replace('(lock / "owner").write_text(run_id)',
                                '(lock / "owner").write_text(run_id)\n    (lock / "owner").write_text("other")')
        if mismatch:
            code = code.replace('path = (repo / selected).resolve()',
                                'commit = "0" * 40\n            path = (repo / selected).resolve()')
        return [sys.executable, "-c", code, *parts[3:]]

    monkeypatch.setattr(peer.machines, "ssh_command", command)


def test_bundle_missing_commit_refuses_before_ssh(candidate, monkeypatch, capsys):
    monkeypatch.setattr(peer.machines, "ssh_command", lambda *args, **kwargs: pytest.fail("unexpected SSH"))
    candidate[candidate.index("--commit") + 1] = "a" * 40
    assert peer.main(candidate) != 0
    assert "commit" in capsys.readouterr().err.lower()


def test_busy_preserves_other_owners_lock(candidate, monkeypatch, tmp_path, capsys):
    lock = tmp_path / "pentacle-peer-gate.lock"
    lock.mkdir()
    (lock / "owner").write_text("other")
    fake_ssh(monkeypatch, tmp_path)
    assert peer.main(candidate) == 73
    assert "busy" in capsys.readouterr().err.lower()
    assert (lock / "owner").read_text() == "other"


def test_remote_failure_removes_owned_lock(candidate, monkeypatch, tmp_path, capsys):
    fake_ssh(monkeypatch, tmp_path)
    assert peer.main(candidate) != 0
    output = capsys.readouterr()
    assert "pass" not in output.out.lower()
    assert "failure" in output.err.lower()
    assert not (tmp_path / "pentacle-peer-gate.lock").exists()


def test_remote_failure_preserves_changed_owner(candidate, monkeypatch, tmp_path):
    fake_ssh(monkeypatch, tmp_path, takeover=True)
    assert peer.main(candidate) != 0
    assert (tmp_path / "pentacle-peer-gate.lock" / "owner").read_text() == "other"


def test_closed_environment_discards_ambient(monkeypatch, tmp_path):
    monkeypatch.setenv("PENTACLE_UNRELATED", "secret")
    monkeypatch.setenv("TMUX", "ambient")
    monkeypatch.setenv("PENTACLE_TEST_ACCOUNT_HOME", str(tmp_path / "account"))
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "scripts").symlink_to(peer.ROOT / "scripts", target_is_directory=True)
    env = peer.closed_env(tmp_path, tmp_path / "venv")
    assert "TMUX" not in env
    assert "PENTACLE_UNRELATED" not in env and "PENTACLE_TEST_ACCOUNT_HOME" not in env
    assert env["HOME"] == str(tmp_path / "home")
    assert env["TMPDIR"] == str(tmp_path / "tmp")
    assert env["PENTACLE_GATE_WINDOW"] == "gate-peer"


def test_worker_limit_refuses_before_ssh(candidate, monkeypatch, capsys):
    monkeypatch.setattr(peer.machines, "ssh_command", lambda *args, **kwargs: pytest.fail("unexpected SSH"))
    with pytest.raises(SystemExit) as exc:
        peer.main([*candidate, "--workers", "5"])
    assert exc.value.code != 0
    assert "worker" in capsys.readouterr().err.lower()


def test_file_path_outside_service_refused(candidate, monkeypatch, capsys):
    monkeypatch.setattr(peer.machines, "ssh_command", lambda *args, **kwargs: pytest.fail("unexpected SSH"))
    candidate[candidate.index("--tier") + 1] = "file"
    assert peer.main([*candidate, "--path", "tests/x.py"]) != 0
    assert "path" in capsys.readouterr().err.lower()


def test_path_requires_file_tier(candidate, monkeypatch, capsys):
    monkeypatch.setattr(peer.machines, "ssh_command", lambda *args, **kwargs: pytest.fail("unexpected SSH"))
    assert peer.main([*candidate, "--path", "services/chat-stream-v2/tests/test_x.py"]) != 0
    assert "path" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("mode", ["success", "no_junit", "mismatch", "tool_bin", "missing_tool_bin", "umask"])
def test_file_tier_runs_selected_file_and_returns_evidence(candidate, monkeypatch, tmp_path, capsys, mode):
    repo = tmp_path / "source"
    scripts = repo / "scripts"
    scripts.mkdir()
    (scripts / "gate_env.py").write_text('''
def load_config():
    return {"profiles": {"pentacle": {"targets": {"v2-pytest": {}}}},
            "search_path": {"darwin": [], "linux": []}, "system_path": []}
def build_env(config, profile, target, **kw):
    return {"PENTACLE_GATE_EVIDENCE_DIR": str(kw["evidence"]), "TMPDIR": str(kw["tmp"]), "PATH": ":".join(str(__import__("pathlib").Path(v["path"]).parent) for v in kw["toolchain"].values()), **kw.get("extra", {})}
''')
    test_file = repo / "services/chat-stream-v2/tests/test_x.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("# selected\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x",
                    "commit", "-m", "fixture"], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                         text=True).stdout.strip()
    bundle = tmp_path / "candidate.bundle"
    bundle.unlink()
    subprocess.run(["git", "-C", str(repo), "bundle", "create", str(bundle), "HEAD"], check=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    tool_bin = tmp_path / "gate-tools"
    if mode == "tool_bin":
        tool_bin.mkdir()
        (tool_bin / "tmux").write_text("#!/bin/sh\nexit 0\n")
        (tool_bin / "tmux").chmod(0o755)
    python = tmp_path / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'''#!{sys.executable}
import json, os, pathlib, sys
if {mode == "tool_bin"!r}:
    assert os.environ["PATH"].split(os.pathsep)[0] == {str(tool_bin)!r}
    assert os.environ.get("TMUX_TMPDIR") == os.environ["TMPDIR"]
if {mode == "umask"!r}:
    assert os.umask(0o022) == 0o022, "file tier must run pytest under the gate umask"
assert sys.argv[1:3] == ["-m", "pytest"]
assert sys.argv[3].endswith("services/chat-stream-v2/tests/test_x.py")
assert sys.argv[4:7] == ["-q", "-p", "no:cacheprovider"]
assert sys.argv[7] == "--junitxml"
if {mode != "no_junit"!r}:
    pathlib.Path(sys.argv[8]).write_text("<testsuites />")
pathlib.Path(os.environ["PENTACLE_GATE_EVIDENCE_DIR"], "extra.json").write_text(json.dumps({{"ok": True}}))
print("file test ran")
''')
    python.chmod(0o755)
    candidate[candidate.index("--tier") + 1] = "file"
    candidate[candidate.index("--commit") + 1] = sha
    candidate[candidate.index("--venv") + 1] = str(python.parent.parent)
    fake_ssh(monkeypatch, tmp_path, mismatch=mode == "mismatch")
    extra = ["--tool-bin", "gate-tools"] if mode in {"tool_bin", "missing_tool_bin"} else []
    ambient = os.umask(0o002 if mode == "umask" else 0o022)  # a peer whose SSH session has umask 002
    try:
        result = peer.main([*candidate, "--path", "services/chat-stream-v2/tests/test_x.py", *extra])
    finally:
        os.umask(ambient)
    if mode not in {"success", "tool_bin", "umask"}:
        assert result != 0
        assert "PASS" not in capsys.readouterr().out
        return
    assert result == 0
    assert "file PASS" in capsys.readouterr().out
    evidence = tmp_path / "evidence"
    assert "file test ran" in (evidence / "runner.log").read_text()
    assert (evidence / "file-junit.xml").is_file()
    assert (evidence / "extra.json").is_file()


def test_file_evidence_rejects_archive_member_with_path(candidate, monkeypatch, tmp_path):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for name, data in (("../x.json", b"{}"), ("file-junit.xml", b"<testsuites />")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    code = "import sys; sys.stdout.buffer.write(bytes.fromhex(%r))" % archive.getvalue().hex()
    monkeypatch.setattr(peer.machines, "ssh_command", lambda *args, **kwargs: [sys.executable, "-c", code])
    candidate[candidate.index("--tier") + 1] = "file"
    assert peer.main([*candidate, "--path", "services/chat-stream-v2/tests/test_x.py"]) == 0
    assert not (tmp_path / "x.json").exists()


HOLD = "hold-" + "0123456789abcdef" * 2
TARGET_PIN = "refs/pentacle/gate-targets/" + "b" * 32
FAKE_GATE_ENV = r"""
import getpass, json, os, pathlib, signal, subprocess, sys, time
args = sys.argv[1:]
value = lambda name: args[args.index(name) + 1]
assert args[:3] == ["run", "--profile", "pentacle"], args
# The declared window reaches gate_env so its subject's whole tree carries the hold.
assert value("--pass-env") == "PENTACLE_GATE_WINDOW" and os.environ["PENTACLE_GATE_WINDOW"] == value("--series")
pin_path = pathlib.Path(value("--base-pin"))
pin = json.loads(pin_path.read_bytes())
assert subprocess.check_output(["git", "rev-parse", pin["fetched_ref"]], text=True).strip() == pin["target_tip"]
assert not pin_path.is_relative_to(pathlib.Path.cwd())
evidence = pathlib.Path(value("--evidence-dir"))
attempt = evidence / "attempts" / "a1"
attempt.mkdir(parents=True)
(attempt / "0001-started.json").write_text(json.dumps({"series": value("--series"), "target": value("--target")}))
mode = os.environ.get("FAKE_MODE", "pass")
outcome = "pass" if mode == "pass" else "test_failure"
if mode == "cancel":
    # The queue's cleanup signals the whole group; the wrapper must outlive it.
    os.kill(os.getppid(), signal.SIGTERM)
    time.sleep(0.5)
    outcome = "cancelled"
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
gate = evidence / "gate"
gate.mkdir()
(gate / "v2-merge-evidence.json").write_text(json.dumps({"sha": sha, "passed": mode == "pass"}))
for name in ("unit.junit.xml", "smoke.log"):
    (gate / name).write_text("user=" + getpass.getuser())
(gate / "unit.progress.jsonl").write_text("{}")
(evidence / "test-attempts.v1.json").write_text(json.dumps({"attempts": [{"attempt_id": "a1"}]}))
(attempt / "0002-terminal.json").write_text(json.dumps({"kind": "terminal", "outcome": outcome}))
print("[gate-env] outcome=%s attempt=a1" % outcome)
sys.exit({"pass": 0, "fail": 1, "cancel": 130}[mode])
"""


def gate_env_candidate(candidate, tmp_path, monkeypatch, mode="pass"):
    repo = tmp_path / "source"
    target_tip = candidate[candidate.index("--commit") + 1]
    subprocess.run(["git", "-C", str(repo), "update-ref", TARGET_PIN, target_tip], check=True)
    (repo / "scripts").mkdir()
    (repo / "scripts/gate_env.py").write_text(FAKE_GATE_ENV.replace('os.environ.get("FAKE_MODE", "pass")', repr(mode)))
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x",
                    "commit", "-m", "fixture"], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                         text=True).stdout.strip()
    tree = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], check=True, capture_output=True,
                          text=True).stdout.strip()
    bundle = tmp_path / "candidate.bundle"
    bundle.unlink()
    subprocess.run(["git", "-C", str(repo), "bundle", "create", str(bundle), "HEAD", TARGET_PIN],
                   check=True, capture_output=True)
    monkeypatch.setattr(peer, "AUTHORITY", str(repo))
    pin = {"remote": str(repo), "target_ref": "refs/heads/main", "candidate_sha": sha,
           "fetched_ref": TARGET_PIN, "target_tip": target_tip, "merge_base": target_tip,
           "pinned_at": "2026-12-10T10:00:00+00:00", "verified": True}
    candidate.extend(("--base-pin", base64.b64encode(json.dumps(pin).encode() + b"\n").decode(),
                      "--bundle-sha256", hashlib.sha256(bundle.read_bytes()).hexdigest(),
                      "--subject-tree", tree))
    python = tmp_path / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
    python.chmod(0o755)
    candidate[candidate.index("--tier") + 1] = "merge"
    candidate[candidate.index("--commit") + 1] = sha
    candidate[candidate.index("--venv") + 1] = str(python.parent.parent)
    monkeypatch.setenv("PENTACLE_GATE_WINDOW", HOLD)
    monkeypatch.setenv("PENTACLE_GATE_HOST", "x")
    fake_ssh(monkeypatch, tmp_path)
    return sha


def manifest_matches(root):
    import hashlib, json
    manifest = json.loads((root / "manifest.json").read_text())
    for name, entry in manifest["files"].items():
        data = (root / name).read_bytes()
        assert entry == {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}, name
    on_disk = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and p.name != "manifest.json")
    assert sorted(manifest["files"]) == on_disk
    return manifest


@pytest.mark.parametrize("passed", [True, False])
def test_gate_env_tier_keeps_originals_and_manifest_before_transfer(candidate, monkeypatch, tmp_path, capsys, passed):
    import getpass, hashlib, json, stat
    sha = gate_env_candidate(candidate, tmp_path, monkeypatch, "pass" if passed else "fail")
    timeouts = []
    run = subprocess.run
    monkeypatch.setattr(peer.subprocess, "run", lambda *a, **kw: (timeouts.append(kw.get("timeout")), run(*a, **kw))[1])
    assert peer.main(candidate) == (0 if passed else 1)
    out = capsys.readouterr().out
    assert ("merge PASS" in out) == passed
    base = tmp_path / "state"
    root = base / HOLD
    assert stat.S_IMODE(base.stat().st_mode) == 0o700 and stat.S_IMODE(root.stat().st_mode) == 0o700
    # The originals stay unredacted on the peer, with the gate_env attempt and its terminal.
    assert (root / "evidence/gate/unit.junit.xml").read_text() == "user=" + getpass.getuser()
    assert json.loads((root / "evidence/attempts/a1/0001-started.json").read_text()) == {
        "series": HOLD, "target": "v2-merge"}
    manifest = manifest_matches(root)
    assert {k: manifest[k] for k in ("run_id", "commit", "tier", "target", "attempt_id", "outcome")} == {
        "run_id": HOLD, "commit": sha, "tier": "merge", "target": "v2-merge", "attempt_id": "a1",
        "outcome": "pass" if passed else "test_failure"}
    assert "evidence/attempts/a1/0002-terminal.json" in manifest["files"] and "runner.log" in manifest["files"]
    assert (root / "base-pin.json").read_bytes() == base64.b64decode(candidate[candidate.index("--base-pin") + 1])
    assert "base-pin.json" in manifest["files"]
    assert manifest["bundle_sha256"] == candidate[candidate.index("--bundle-sha256") + 1]
    assert manifest["subject_tree"] == candidate[candidate.index("--subject-tree") + 1]
    # The transferred copy is redacted; the manifest crosses unchanged and is named centrally.
    evidence = tmp_path / "evidence"
    assert sorted(p.name for p in evidence.iterdir()) == ["0001-started.json", "0002-terminal.json", "manifest.json",
        "runner.log", "smoke.log", "test-attempts.v1.json", "unit.junit.xml", "v2-merge-evidence.json"]
    assert (evidence / "unit.junit.xml").read_text() == "user=[redacted]"
    assert (evidence / "manifest.json").read_bytes() == (root / "manifest.json").read_bytes()
    digest = hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()
    assert f"peer manifest sha256={digest}" in out and f"peer run id={HOLD}" in out
    assert 12600 in timeouts


@pytest.mark.parametrize("corruption", ["missing pin", "wrong candidate", "wrong tip", "old booking", "wrong digest"])
def test_held_merge_refuses_unbound_booking_before_ssh(candidate, monkeypatch, tmp_path, capsys, corruption):
    gate_env_candidate(candidate, tmp_path, monkeypatch)
    index = candidate.index("--base-pin")
    pin = json.loads(base64.b64decode(candidate[index + 1]))
    if corruption == "missing pin":
        del candidate[index:index + 2]
    elif corruption == "wrong digest":
        candidate[candidate.index("--bundle-sha256") + 1] = "0" * 64
    else:
        field, value = {
            "wrong candidate": ("candidate_sha", "a" * 40),
            "wrong tip": ("target_tip", pin["candidate_sha"]),
            "old booking": ("fetched_ref", "refs/pentacle/gate-targets/" + "c" * 32),
        }[corruption]
        pin[field] = value
        candidate[index + 1] = base64.b64encode(json.dumps(pin).encode()).decode()
    monkeypatch.setattr(peer.machines, "ssh_command", lambda *a, **kw: pytest.fail("unexpected SSH"))
    assert peer.main(candidate) != 0
    assert "gate_base_mismatch" in capsys.readouterr().err
    refusal = json.loads((tmp_path / "evidence/peer-base-pin-refusal.json").read_text())
    assert refusal["reason"] == "gate_base_mismatch"
    assert refusal["subject_started"] is False
    assert not (tmp_path / "state").exists()


def test_peer_refuses_wrong_subject_tree_before_starting_wrapper(candidate, monkeypatch, tmp_path, capsys):
    gate_env_candidate(candidate, tmp_path, monkeypatch)
    candidate[candidate.index("--subject-tree") + 1] = "a" * 40
    assert peer.main(candidate) != 0
    assert "gate_base_mismatch" in capsys.readouterr().err
    root = tmp_path / "state" / HOLD
    manifest = manifest_matches(root)
    refusal = json.loads((root / "peer-base-pin-refusal.json").read_text())
    assert manifest["attempt_id"] is None and refusal["subject_started"] is False
    assert not (root / "evidence").exists()


@pytest.mark.parametrize("name,selection", [
    ("v2-merge-capacity", []), ("shared-pytest", ["tests"]), ("npm-test", ["test/*.test.js"]),
])
def test_routed_target_binds_actual_attempt_and_selection(candidate, tmp_path, monkeypatch, name, selection):
    import socket

    script = FAKE_GATE_ENV
    script = script.replace('{"attempt_id": "a1"}', '''{
        "attempt_id": "a1", "status": "complete", "target": value("--target"),
        "series_id": value("--series"), "spec_id": value("--spec"), "primary_outcome": outcome,
        "identities": {"source": {"sha": sha, "dirty": False}}}''').replace(
        '{"kind": "terminal", "outcome": outcome}', '''{"attempt_id": "a1", "stage": "subject_started",
        "effective_selection": [args[i+1] for i, a in enumerate(args) if a == "--select"], "outcome": outcome}''')
    script = script.replace('print("[gate-env]', '''assert value("--queued-commit") == sha
(gate / "pytest.junit.xml").write_text('<testsuite tests="1" />')
(gate / "quarantine.json.final").write_text('{"complete":true}')
(gate / "npm-test-summary.json").write_text('{"passed":true}')
print("[gate-env]''')
    monkeypatch.setitem(globals(), "FAKE_GATE_ENV", script)
    sha = gate_env_candidate(candidate, tmp_path, monkeypatch)
    monkeypatch.syspath_prepend(str(peer.ROOT / "scripts"))
    import gate_env
    monkeypatch.setattr(gate_env, "source_identity", lambda _: {"sha": sha, "dirty": False})
    monkeypatch.setattr(gate_env.routing, "settings", lambda: {"peer": "x"})
    monkeypatch.setattr(peer.machines, "load_machines", lambda: (
        SimpleNamespace(name="x", ssh_target="x", gate_runner_hostname=socket.gethostname()),))
    candidate[candidate.index("--tier") + 1] = "target"
    candidate.extend(["--gate-request", json.dumps({"target": name, "select": selection, "series": HOLD,
                                                      "settings_digest": gate_env.ga.digest_of({"peer": "x"})}),
                      "--spec", "fixture", "--attempt-manifest", str(tmp_path / "run.json")])
    with monkeypatch.context() as drift:
        drift.setattr(gate_env.routing, "settings", lambda: {"peer": "x", "changed": True})
        drift.setattr(peer.machines, "ssh_command", lambda *a, **kw: pytest.fail("SSH after drift"))
        assert peer.main(candidate) != 0
    assert peer.main(candidate) == 0
    manifest = manifest_matches(tmp_path / "state" / HOLD)
    assert manifest["verified_attempt"] and manifest["target"] == name
    assert manifest["runner_host"] == socket.gethostname().split(".")[0].lower()
    assert json.loads((tmp_path / "run.json").read_text())["attempts"][0]["attempt_id"] == "a1"
    assert not (tmp_path / "pentacle-peer-gate.lock").exists()


def test_gate_env_declares_the_peer_window_for_the_peer_tiers():
    import json
    targets = json.loads((peer.ROOT / "scripts/gate-env.json").read_text())["profiles"]["pentacle"]["targets"]
    for name, definition in targets.items():
        if name != "web-gate":
            effective = targets[definition.get("alias", name)]
            assert "PENTACLE_GATE_WINDOW" in effective["pass_env"], name


def test_failed_run_is_still_sealed_with_a_manifest(candidate, monkeypatch, tmp_path, capsys):
    gate_env_candidate(candidate, tmp_path, monkeypatch)
    candidate[candidate.index("--venv") + 1] = str(tmp_path / "no-venv")
    assert peer.main(candidate) != 0
    manifest = manifest_matches(tmp_path / "state" / HOLD)
    assert (manifest["exit_code"], manifest["outcome"]) == (None, None)
    assert not (tmp_path / "pentacle-peer-gate.lock").exists()


def test_cancelled_run_still_leaves_its_terminal_and_manifest(candidate, monkeypatch, tmp_path, capsys):
    gate_env_candidate(candidate, tmp_path, monkeypatch, "cancel")
    assert peer.main(candidate) != 0
    manifest = manifest_matches(tmp_path / "state" / HOLD)
    assert manifest["outcome"] == "cancelled"
    assert not (tmp_path / "pentacle-peer-gate.lock").exists()


def test_retention_prunes_only_expired_runs(candidate, monkeypatch, tmp_path):
    import json, time
    gate_env_candidate(candidate, tmp_path, monkeypatch)
    base = tmp_path / "state"
    old, recent, foreign = base / ("hold-" + "a" * 32), base / ("hold-" + "b" * 32), base / "notes"
    for path, age_days in ((old, 8), (recent, 1), (foreign, 30)):
        path.mkdir(parents=True)
        (path / "manifest.json").write_text(json.dumps({"created_at": time.time() - age_days * 86400}))
    assert peer.main(candidate) == 0
    assert not old.exists() and recent.is_dir() and foreign.is_dir() and (base / HOLD).is_dir()


def test_inspect_verifies_and_forget_removes_only_an_idle_run(candidate, monkeypatch, tmp_path, capsys):
    import json
    gate_env_candidate(candidate, tmp_path, monkeypatch)
    assert peer.main(candidate) == 0
    capsys.readouterr()
    root = tmp_path / "state" / HOLD
    monkeypatch.delenv("PENTACLE_GATE_WINDOW")
    monkeypatch.delenv("PENTACLE_GATE_HOST")
    sent = []
    transport = peer.machines.ssh_command
    monkeypatch.setattr(peer.machines, "ssh_command", lambda target, remote, **kw: (sent.append(remote), transport(target, remote, **kw))[1])
    assert peer.main(["--peer", "x", "--inspect", HOLD]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["outcome"] == "pass" and report["root"].endswith(HOLD)
    (root / "evidence/gate/smoke.log").write_text("changed")
    assert peer.main(["--peer", "x", "--inspect", HOLD]) != 0
    assert json.loads(capsys.readouterr().out)["mismatched"] == ["evidence/gate/smoke.log"]
    lock = tmp_path / "pentacle-peer-gate.lock"
    lock.mkdir()
    (lock / "owner").write_text(HOLD)
    assert peer.main(["--peer", "x", "--forget", HOLD]) != 0
    assert root.is_dir()
    (lock / "owner").unlink()
    lock.rmdir()
    carrier = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", HOLD])
    try:
        assert peer.main(["--peer", "x", "--forget", HOLD]) != 0
        assert root.is_dir()
    finally:
        carrier.kill()
        carrier.wait()
    assert sent and all(HOLD not in remote for remote in sent)
    assert peer.main(["--peer", "x", "--forget", HOLD]) == 0
    assert not root.exists()
    monkeypatch.setattr(peer.machines, "ssh_command", lambda *a, **k: pytest.fail("unexpected SSH"))
    assert peer.main(["--peer", "x", "--forget", "../etc"]) != 0


def test_lease_window_names_the_remote_run_and_host_must_match(candidate, monkeypatch, tmp_path, capsys):
    seen = []

    def command(_target, remote, **_kwargs):
        seen.append(shlex.split(remote))
        return [sys.executable, "-c", "import sys; sys.exit(1)"]

    monkeypatch.setattr(peer.machines, "ssh_command", command)
    monkeypatch.setenv("PENTACLE_GATE_WINDOW", "hold-0123456789abcdef")
    monkeypatch.setenv("PENTACLE_GATE_HOST", "other")
    assert peer.main(candidate) != 0
    assert seen == [] and "host" in capsys.readouterr().err.lower()
    monkeypatch.setenv("PENTACLE_GATE_HOST", "x")
    peer.main(candidate)
    assert seen and "hold-0123456789abcdef" in seen[0][3:]
    monkeypatch.delenv("PENTACLE_GATE_HOST")
    monkeypatch.delenv("PENTACLE_GATE_WINDOW")
    seen.clear()
    peer.main(candidate)
    assert "hold-0123456789abcdef" not in seen[0]


def test_closed_environment_carries_the_lease_window(tmp_path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "scripts").symlink_to(peer.ROOT / "scripts", target_is_directory=True)
    env = peer.closed_env(tmp_path, tmp_path / "venv", window="hold-0123456789abcdef")
    assert env["PENTACLE_GATE_WINDOW"] == "hold-0123456789abcdef"
