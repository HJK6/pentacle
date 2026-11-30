"""Exercise bundle admission and the peer's real lock through a fake SSH transport."""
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


def fake_ssh(monkeypatch, tmp_path, takeover=False, mismatch=False, *,
             remote_login="fixture-login", remote_hostname="fixture-host", ssh_target="x", remote_env=None):
    def command(target, remote, **_kwargs):
        assert target == ssh_target
        parts = shlex.split(remote)
        python = parts.index("-c") - 1
        code = parts[python + 2].replace('Path("/tmp")', f'Path({str(tmp_path)!r})')
        code = code.replace('dir="/tmp"', f'dir={str(tmp_path)!r}')
        if takeover:
            code = code.replace('(lock / "owner").write_text(run_id)',
                                '(lock / "owner").write_text(run_id)\n    (lock / "owner").write_text("other")')
        if mismatch:
            code = code.replace('path = (repo / selected).resolve()',
                                'commit = "0" * 40\n            path = (repo / selected).resolve()')
        identity = (
            "import getpass, socket\n"
            f"getpass.getuser = lambda: {remote_login!r}\n"
            f"socket.gethostname = lambda: {remote_hostname!r}\n"
        )
        prefix = parts[:python]
        if remote_env is not None:
            prefix = ["env", "-i", *(f"{key}={value}" for key, value in remote_env.items()), *prefix]
        return [*prefix, sys.executable, "-c", identity + code, *parts[python + 3:]]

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


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize(
    ("remote_login", "remote_hostname", "peer_alias", "ssh_target"),
    [
        ("runner", "peer", "fixture-alias", "fixture-ssh"),
        ("peer", "localhost", "remote_python", "fixture-ssh"),
        ("localhost", "runner", "fixture-alias", "remote_python"),
    ],
    ids=["runner-peer", "peer-localhost", "localhost-runner"],
)
def test_merge_tier_returns_tier_junit_and_logs(
    candidate, monkeypatch, tmp_path, capsys, passed, remote_login, remote_hostname, peer_alias, ssh_target,
):
    repo = tmp_path / "source"
    identities = (remote_login, remote_hostname, peer_alias, ssh_target)
    identity_name = "FIXTURE_" + "_".join(identities) + "_NAME"
    identity_text = "|".join(identities)
    (repo / "scripts").mkdir()
    (repo / "scripts/gate_env.py").write_text(f'''
def load_config():
    return {{"profiles": {{"pentacle": {{"targets": {{"v2-contract": {{}}}}}}}},
            "search_path": {{"darwin": [], "linux": []}}, "system_path": []}}
def build_env(config, profile, target, **kw):
    return {{"PATH": "/usr/bin:/bin", {identity_name!r}: "private fixture value"}}
''')
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x",
                    "commit", "-m", "fixture"], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                         text=True).stdout.strip()
    bundle = tmp_path / "candidate.bundle"
    bundle.unlink()
    subprocess.run(["git", "-C", str(repo), "bundle", "create", str(bundle), "HEAD"], check=True, capture_output=True)
    python = tmp_path / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'''#!{sys.executable}
import json, pathlib, sys
assert sys.argv[1].endswith("tools/run_gate.py") and sys.argv[2:5] == ["merge", "--unit-workers", "2"]
assert "--peer-unit" in sys.argv
assert sys.argv[sys.argv.index("--deadline-seconds") + 1] == "10800"
evidence = pathlib.Path(sys.argv[sys.argv.index("--evidence-dir") + 1])
(evidence / "v2-merge-evidence.json").write_text(json.dumps({{"sha": {sha!r}, "passed": {passed!r}}}))
for name in ("unit.junit.xml", "unit-advisory.junit.xml", "smoke.log", "daemon_contract.log"):
    (evidence / name).write_text({identity_text!r} + "\\n")
(evidence / "unit.progress.jsonl").write_text("{{}}")
print({identity_text!r})
sys.exit(0 if {passed!r} else 1)
''')
    python.chmod(0o755)
    timeouts = []
    run = subprocess.run
    monkeypatch.setattr(peer.subprocess, "run", lambda *a, **kw: (timeouts.append(kw.get("timeout")), run(*a, **kw))[1])
    candidate[candidate.index("--tier") + 1] = "merge"
    candidate[candidate.index("--commit") + 1] = sha
    candidate[candidate.index("--venv") + 1] = str(python.parent.parent)
    candidate[candidate.index("--peer") + 1] = peer_alias
    machine = SimpleNamespace(name=peer_alias, ssh_target=ssh_target)
    monkeypatch.setattr(peer.machines, "load_machines", lambda: (machine,))
    fake_ssh(
        monkeypatch, tmp_path, remote_login=remote_login, remote_hostname=remote_hostname, ssh_target=ssh_target,
        remote_env={"TMUX": "ambient", "FIXTURE_PEER_ENV": "private fixture value", identity_name: "private fixture value"},
    )
    assert peer.main([*candidate, "--deadline-seconds", "10800"]) == (0 if passed else 1)
    assert ("merge PASS" in capsys.readouterr().out) == passed
    assert 11400 in timeouts
    evidence = tmp_path / "evidence"
    env_receipt = (evidence / "peer-env.json").read_text()
    env_names = json.loads(env_receipt)
    assert set(env_names) == {"remote_python", "runner"}
    assert "TMUX" not in env_names["remote_python"]
    assert "TMUX" not in env_names["runner"]
    assert "FIXTURE_PEER_ENV" in env_names["remote_python"]
    assert "FIXTURE_PEER_ENV" not in env_names["runner"]
    for names in env_names.values():
        assert "FIXTURE_[redacted]_[redacted]_[redacted]_[redacted]_NAME" in names
        assert all(identity not in name for name in names for identity in identities)
    assert "private fixture value" not in env_receipt
    assert sorted(p.name for p in evidence.iterdir()) == ["daemon_contract.log", "peer-env.json", "runner.log", "smoke.log",
        "unit-advisory.junit.xml", "unit.junit.xml", "v2-merge-evidence.json"]
    for name in ("unit.junit.xml", "unit-advisory.junit.xml", "runner.log", "smoke.log", "daemon_contract.log"):
        assert (evidence / name).read_text() == "[redacted]|[redacted]|[redacted]|[redacted]\n"
