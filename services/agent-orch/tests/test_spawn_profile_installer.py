import hashlib
import io
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[1] / "deploy" / "install_fleet_spawn_tooling.py"
SPEC = importlib.util.spec_from_file_location("install_fleet_spawn_tooling", SCRIPT)
assert SPEC and SPEC.loader
installer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = installer
SPEC.loader.exec_module(installer)

RUNTIME_SELECTOR = SCRIPT.parent / "runtime_python.py"
SELECTOR_SPEC = importlib.util.spec_from_file_location("runtime_python", RUNTIME_SELECTOR)
assert SELECTOR_SPEC and SELECTOR_SPEC.loader
runtime_python = importlib.util.module_from_spec(SELECTOR_SPEC)
sys.modules[SELECTOR_SPEC.name] = runtime_python
SELECTOR_SPEC.loader.exec_module(runtime_python)


def _localhost_bundle(tmp_path: Path, commit: str) -> tuple[Path, dict[str, object]]:
    bundle = tmp_path / f"bundle-{commit[:8]}"
    bundle.mkdir()
    _dependency_bundle, dependency = installer._runtime_dependency_bundle(bundle)
    archive = bundle / "pentacle.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(SCRIPT.parents[1], arcname="services/agent-orch")
        tar.add(SCRIPT.parents[2] / "_shared", arcname="services/_shared")
        tar.add(bundle / "runtime-deps", arcname="runtime-deps")
    manifest: dict[str, object] = {
        "commit": commit,
        "stamp": f"rollout-{commit[:8]}",
        "archive_sha256": installer._sha256(archive),
        "contract": {"sha256": installer._sha256(SCRIPT.parents[2] / "_shared" / "spawn_profiles.py")},
        "catalog_version": "spawn-catalog-v2",
        "provider_packages": {"codex": {"binary": "codex"}},
        "runtime_package": {
            "sha256": installer._archive_tree_sha256(archive, "services/agent-orch/agent_orch"),
            "requires_python": ">=3.11",
            "interpreter_selector": {
                "path": installer.RUNTIME_SELECTOR_PATH,
                "sha256": installer._archive_member_sha256(archive, installer.RUNTIME_SELECTOR_PATH),
            },
            "asset_schema": {"sha256": installer._archive_member_sha256(archive, "services/_shared/asset_schema.py")},
            "dependencies": dependency,
        },
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return bundle, manifest


def _localhost_runner(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
    if argv[0] == "sh":
        return subprocess.run(argv, text=True, capture_output=True, check=False)
    if argv[0] == "ssh":
        return subprocess.run(argv[-1], shell=True, text=True, capture_output=True, check=False)
    if argv[0] == "scp":
        destination = Path(argv[-1].split(":", 1)[1])
        destination.mkdir(parents=True, exist_ok=True)
        for source in argv[1:-1]:
            shutil.copy2(source, destination / Path(source).name)
        return subprocess.CompletedProcess(argv, 0, "", "")
    raise AssertionError(f"unexpected command: {argv}")


def test_default_install_targets_only_this_user_local_machine() -> None:
    assert installer.HOSTS == {"local": ("localhost", str(Path.home() / ".local/share/pentacle/releases"))}


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("ambient_umask", [0o022, 0o002])
def test_helper_source_stage_is_inert_full_source_and_immutable(tmp_path, local, ambient_umask):
    bundle = tmp_path / "helper-bundle"
    bundle.mkdir()
    data = b"# helper closure stand-in\n"
    with tarfile.open(bundle / "pentacle.tar", "w") as archive:
        info = tarfile.TarInfo("services/chat-stream-v2/provider_account_host.py")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    commit = "a" * 40
    manifest = {"commit": commit, "archive_sha256": installer._sha256(bundle / "pentacle.tar")}
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    target = installer.Target("peer", "peer.example.invalid", str(tmp_path / "releases"), local)
    previous_umask = os.umask(ambient_umask)
    try:
        release = Path(installer.stage_helper_source(target, bundle, commit, manifest, runner=_localhost_runner))
    finally:
        os.umask(previous_umask)
    assert (release / "app/services/chat-stream-v2/provider_account_host.py").read_bytes() == data
    assert (release / "app").stat().st_mode & 0o777 == 0o700
    for path in (release / "pentacle.tar", release / "manifest.json",
                 release / "app/services/chat-stream-v2/provider_account_host.py"):
        assert path.stat().st_mode & 0o777 == 0o600
    assert not (Path(target.root) / "active").exists()
    assert not list(release.glob("**/.venv"))
    assert installer.stage_helper_source(target, bundle, commit, manifest, runner=_localhost_runner) == str(release)
    source = release / "app/services/chat-stream-v2/provider_account_host.py"
    source.write_text("# unrelated immutable collision\n")
    with pytest.raises(subprocess.CalledProcessError):
        installer.stage_helper_source(target, bundle, commit, manifest, runner=_localhost_runner)
    assert source.read_text() == "# unrelated immutable collision\n"


def test_helper_source_refuses_archive_path_escape_before_transport(tmp_path):
    with tarfile.open(tmp_path / "pentacle.tar", "w") as archive:
        entry = tarfile.TarInfo("../escape.py"); entry.size = 1
        archive.addfile(entry, io.BytesIO(b"x"))
    manifest = {"commit": "a" * 40, "archive_sha256": installer._sha256(tmp_path / "pentacle.tar")}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    calls = []
    with pytest.raises(ValueError, match="member_invalid"):
        installer.stage_helper_source(installer.Target("peer", "peer.example.invalid", str(tmp_path / "releases")),
            tmp_path, "a" * 40, manifest, runner=lambda *a, **kw: calls.append(a))
    assert calls == []


@pytest.mark.parametrize("mapping", [{}, {"office": {}}, {"office": {"ssh": "office", "release_root": "relative"}}, {"office": {"ssh": "-oProxyCommand=bad", "release_root": "/tmp/releases"}}])
def test_invalid_fleet_configuration_is_rejected_before_target_selection(tmp_path, mapping):
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps(mapping))
    with pytest.raises(ValueError):
        installer._load_hosts(str(path))


def test_configured_local_target_does_not_depend_on_its_name(tmp_path):
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"office": {"ssh": "localhost", "release_root": "/tmp/releases"}}))
    hosts = installer._load_hosts(str(path))
    target = installer._targets(["office"], "office", {}, hosts)[0]
    assert (target.name, target.root, target.local) == ("office", "/tmp/releases", True)


def test_macos_path_launchers_include_homebrew_precedence() -> None:
    target = installer.Target("hostb", "hostb", "/Users/example/.local/share/pentacle/releases")

    assert installer._path_launchers(target) == [
        "/Users/example/.local/bin/agent-orch",
        "/opt/homebrew/bin/agent-orch",
    ]


def test_installer_cli_documents_all_handoff_capable_peers() -> None:
    help_result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        text=True,
        capture_output=True,
    )
    assert help_result.returncode == 0
    assert "--host-config" in help_result.stdout

    invalid_result = subprocess.run(
        [sys.executable, str(SCRIPT), "--commit", "a" * 40, "--hosts", "unknown", "--dry-run"],
        text=True,
        capture_output=True,
    )
    assert invalid_result.returncode == 2
    assert "configured hosts" in invalid_result.stderr


def test_main_selects_local_run_host_and_ssh_target_alias(monkeypatch, tmp_path: Path) -> None:
    targets: list[installer.Target] = []
    stage_options: list[dict[str, object]] = []
    monkeypatch.setenv("PENTACLE_RELEASE_ROLLOUT_LOCK", str(tmp_path / "rollout.lock"))
    monkeypatch.setattr(installer, "_rollout_stamp", lambda *_args, **_kwargs: "rollout-test")
    monkeypatch.setattr(installer, "_archive", lambda *_args, **_kwargs: {"stamp": "rollout-test"})

    def fake_stage(target, *_args, **kwargs):
        targets.append(target)
        stage_options.append(kwargs)
        return "staged_verified"

    monkeypatch.setattr(installer, "stage", fake_stage)
    monkeypatch.setattr(installer, "_read_pointer", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(installer, "activate", lambda *_args, **_kwargs: {"active": None, "previous": None})
    host_config = tmp_path / "hosts.json"
    host_config.write_text(json.dumps({
        "travel": {"ssh": "travel-ssh", "release_root": "/tmp/travel-releases"},
        "hub": {"ssh": "hub-ssh", "release_root": "/tmp/hub-releases"},
    }))
    monkeypatch.setattr(
        installer.sys,
        "argv",
        [
            "install",
            "--commit",
            "a" * 40,
            "--hosts",
            "travel,hub",
            "--host-config",
            str(host_config),
            "--run-host",
            "travel",
            "--ssh-target",
            "hub=hub-alias",
            "--sftp-timeout",
            "5",
            "--dry-run",
        ],
    )

    assert installer.main() == 0
    assert [(target.name, target.ssh, target.local) for target in targets] == [
        ("travel", "travel-ssh", True),
        ("hub", "hub-alias", False),
    ]
    assert [options["sftp_timeout"] for options in stage_options] == [5, 5]

    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def recording_runner(argv: list[str], **_kwargs: object) -> Result:
        calls.append(argv)
        return Result()

    installer._remote(targets[0], "true", dry_run=False, runner=recording_runner)
    installer._remote(targets[1], "true", dry_run=False, runner=recording_runner)
    assert calls == [
        ["sh", "-lc", "true"],
        ["ssh", "-o", "BatchMode=yes", "hub-alias", "sh -lc true"],
    ]
    assert installer._scp_argv(targets[1], tmp_path / "bundle", "/tmp/staging") == [
        "scp",
        str(tmp_path / "bundle" / "pentacle.tar"),
        str(tmp_path / "bundle" / "manifest.json"),
        "hub-alias:/tmp/staging/",
    ]


def test_remote_transport_argv_and_sftp_bound_are_unchanged(monkeypatch, tmp_path: Path) -> None:
    target = installer.Target("local", "remote-alias", "/tmp/releases")
    command = "printf '%s' 'alpha beta'"
    assert installer._remote_argv(target, command) == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "remote-alias",
        f"sh -lc {shlex.quote(command)}",
    ]

    (tmp_path / "pentacle.tar").write_bytes(b"archive")
    monkeypatch.setattr(installer, "_verify_release", lambda *_args, **_kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ["verify"])))
    monkeypatch.setattr(installer, "_read_pointer", lambda *_args, **_kwargs: None)
    seen: list[tuple[list[str], dict[str, object]]] = []

    def successful_runner(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(RuntimeError, match="release_hash_verify_failed:local"):
        installer.stage(
            target,
            tmp_path,
            "a" * 40,
            {
                "archive_sha256": "b" * 64,
                "stamp": "rollout-test",
                "runtime_package": {"requires_python": ">=3.11"},
            },
            dry_run=False,
            runner=successful_runner,
        )
    scp_calls = [(argv, kwargs) for argv, kwargs in seen if argv[0] == "scp"]
    assert len(scp_calls) == 1
    scp_argv, scp_kwargs = scp_calls[0]
    staging = f"{target.root}/{'a' * 40}.staging"
    assert scp_argv == [
        "scp",
        str(tmp_path / "pentacle.tar"),
        str(tmp_path / "manifest.json"),
        f"remote-alias:{staging}/",
    ]
    assert scp_kwargs["timeout"] == 120


def test_installer_rejects_hostile_commit_before_remote_work() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--commit", "abc;touch /tmp/pwned", "--hosts", "hosta", "--dry-run"],
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "full immutable" in result.stderr


def test_manifest_contract_and_stamp_come_from_requested_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    contract = repo / "services" / "_shared" / "spawn_profiles.py"
    contract.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    commit_env = os.environ.copy()
    commit_env.update(
        {
            "GIT_AUTHOR_NAME": "Pentacle Test",
            "GIT_AUTHOR_EMAIL": "pentacle-test@example.invalid",
            "GIT_COMMITTER_NAME": "Pentacle Test",
            "GIT_COMMITTER_EMAIL": "pentacle-test@example.invalid",
        }
    )
    old_bytes = b'CATALOG_VERSION = "spawn-catalog-v1"\n'
    contract.write_bytes(old_bytes)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "old"], check=True, env=commit_env)
    assert subprocess.check_output(
        ["git", "-C", str(repo), "show", "-s", "--format=%an <%ae>|%cn <%ce>", "HEAD"],
        text=True,
    ).strip() == "Pentacle Test <pentacle-test@example.invalid>|Pentacle Test <pentacle-test@example.invalid>"
    old_commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    contract.write_text('CATALOG_VERSION = "spawn-catalog-v2"\n')
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "new"], check=True, env=commit_env)
    destination = tmp_path / "bundle"
    destination.mkdir()
    manifest = installer._archive(repo, old_commit, destination)

    with tarfile.open(destination / "pentacle.tar") as archive:
        archived = archive.extractfile("services/_shared/spawn_profiles.py")
        assert archived is not None
        assert archived.read() == old_bytes
    digest = hashlib.sha256(old_bytes).hexdigest()
    assert manifest["catalog_version"] == "spawn-catalog-v1"
    assert manifest["contract"]["sha256"] == digest
    assert manifest["stamp"] == f"{old_commit[:12]}-{digest[:12]}"


def test_archive_refuses_when_the_runtime_dependency_is_missing(tmp_path, monkeypatch) -> None:
    """An installer interpreter without websockets must not write a manifest
    that silently lacks runtime_package (stage() then fails after staging)."""
    repo = Path(__file__).resolve().parents[3]
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    def missing(name):
        raise installer.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(installer.importlib.metadata, "distribution", missing)
    destination = tmp_path / "bundle"
    destination.mkdir()
    with pytest.raises(ValueError, match="runtime_dependency_missing"):
        installer._archive(repo, commit, destination)
    assert not (destination / "manifest.json").exists()


def test_optional_dependency_absent_is_skipped_not_fatal(tmp_path, monkeypatch) -> None:
    """`six` ships only with older python-dateutil; a build host on a current boto3 install has no
    `six` distribution. The bundle must still build, skipping `six`, rather than raise
    runtime_dependency_missing (the hosted-CI failure mode on an interpreter without `six`)."""
    assert "six" in installer._OPTIONAL_RUNTIME_DEPENDENCIES
    real = installer.importlib.metadata.distribution

    def missing_six(name):
        if name == "six":
            raise installer.importlib.metadata.PackageNotFoundError(name)
        return real(name)

    monkeypatch.setattr(installer.importlib.metadata, "distribution", missing_six)
    destination = tmp_path / "bundle"
    destination.mkdir()
    _dir, dependencies = installer._runtime_dependency_bundle(destination)
    assert "six" not in dependencies
    assert {"websockets", "boto3", "botocore", "jmespath", "s3transfer",
            "python-dateutil", "urllib3"} <= set(dependencies)
    assert not (destination / "runtime-deps" / "six").exists()


def test_remote_passes_one_shell_quoted_command() -> None:
    seen = []

    class Result:
        returncode = 0
        stderr = ""
        stdout = "ok\n"

    command = "printf '%s' 'alpha beta' && test x = x"
    output = installer._remote(
        installer.Target("test", "example", "/tmp/root"), command, dry_run=False,
        runner=lambda argv, **_kwargs: seen.append(argv) or Result(),
    )
    assert output == "ok"
    assert len(seen[0]) == 5
    assert seen[0][-1].startswith("sh -lc ")
    local = subprocess.run(seen[0][-1], shell=True, text=True, capture_output=True)
    assert local.returncode == 0
    assert local.stdout == "alpha beta"


def test_release_verification_binds_complete_manifest() -> None:
    seen = []

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    manifest = {
        "schema": "PentacleReleaseManifestV1", "commit": "a" * 40,
        "stamp": "rollout-stamp", "archive_sha256": "b" * 64,
        "contract": {"path": "services/_shared/spawn_profiles.py", "sha256": "c" * 64},
        "catalog_version": "spawn-catalog-v2", "provider_packages": {"codex": {}},
    }
    installer._verify_release(
        installer.Target("test", "example", "/tmp/root"), "a" * 40, manifest, dry_run=False,
        runner=lambda argv, **_kwargs: seen.append(argv) or Result(),
    )
    assert "rollout-stamp" in seen[0][-1]


def test_release_verification_rejects_tampered_manifest_when_python_optimized(tmp_path: Path) -> None:
    commit = "a" * 40
    release = tmp_path / commit
    contract = release / "app" / "services" / "_shared" / "spawn_profiles.py"
    contract.parent.mkdir(parents=True)
    archive = release / "pentacle.tar"
    archive.write_bytes(b"archive")
    contract.write_bytes(b"contract")
    manifest = {
        "schema": "PentacleReleaseManifestV1", "commit": commit,
        "stamp": "expected-stamp", "archive_sha256": hashlib.sha256(b"archive").hexdigest(),
        "contract": {
            "path": "services/_shared/spawn_profiles.py",
            "sha256": hashlib.sha256(b"contract").hexdigest(),
        },
        "catalog_version": "spawn-catalog-v2", "provider_packages": {"codex": {}},
    }
    (release / "manifest.json").write_text(json.dumps({**manifest, "stamp": "tampered-stamp"}))
    seen = []

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    installer._verify_release(
        installer.Target("test", "example", str(tmp_path)), commit, manifest, dry_run=False,
        runner=lambda argv, **_kwargs: seen.append(argv) or Result(),
    )
    result = subprocess.run(
        seen[0][-1], shell=True, text=True, capture_output=True,
        env={**os.environ, "PYTHONOPTIMIZE": "1"},
    )
    assert result.returncode != 0


def test_release_verification_hash_command_executes(tmp_path: Path) -> None:
    commit = "a" * 40
    root = tmp_path / "releases"
    release = root / commit
    profile = release / "app" / "services" / "_shared" / "spawn_profiles.py"
    profile.parent.mkdir(parents=True)
    profile.write_bytes(b"profile contract")
    archive = release / "pentacle.tar"
    archive.write_bytes(b"release archive")
    manifest = {
        "commit": commit,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "contract": {"sha256": hashlib.sha256(profile.read_bytes()).hexdigest()},
        "catalog_version": "spawn-catalog-v2",
        "provider_packages": {"codex": {"binary": "codex"}},
    }
    (release / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")

    def local_runner(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.run(shlex.split(argv[-1]), text=True, capture_output=True, check=False)

    installer._verify_release(
        installer.Target("test", "local", str(root)),
        commit,
        manifest,
        dry_run=False,
        runner=local_runner,
    )


def test_stage_prepares_runtime_after_the_final_release_path_exists(monkeypatch, tmp_path: Path) -> None:
    commit = "a" * 40
    target = installer.Target("test", "example", str(tmp_path / "releases"))
    calls: list[str] = []
    verify_calls = 0

    def fake_verify(*_args, **_kwargs) -> None:
        nonlocal verify_calls
        verify_calls += 1
        if verify_calls == 1:
            raise subprocess.CalledProcessError(1, ["verify"])

    monkeypatch.setattr(installer, "_verify_release", fake_verify)
    monkeypatch.setattr(installer, "_remote", lambda _target, command, **_kwargs: calls.append(command) or "")

    assert installer.stage(target, tmp_path, commit, {"archive_sha256": "b" * 64, "stamp": "rollout-test", "runtime_package": {"requires_python": ">=3.11"}}, dry_run=True) == "staged_verified"
    move_index = next(index for index, command in enumerate(calls) if " mv " in f" {command} ")
    runtime_index = next(index for index, command in enumerate(calls) if "venv" in command)
    assert move_index < runtime_index
    assert f"{commit}.staging/runtime" not in calls[runtime_index]


def test_stage_never_replaces_an_active_release_that_fails_verification(monkeypatch, tmp_path: Path) -> None:
    commit = "a" * 40
    target = installer.Target("test", "example", str(tmp_path / "releases"))
    release = f"{target.root}/{commit}"
    commands: list[str] = []

    monkeypatch.setattr(installer, "_verify_release", lambda *_args, **_kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ["verify"])))
    monkeypatch.setattr(installer, "_remote", lambda _target, command, **_kwargs: commands.append(command) or (release if "readlink" in command else ""))

    try:
        installer.stage(target, tmp_path, commit, {"archive_sha256": "b" * 64}, dry_run=True)
    except RuntimeError as exc:
        assert str(exc) == "active_release_failed_verification:test"
    else:
        raise AssertionError("invalid active release was replaced")
    assert not any("rm -rf" in command for command in commands)


def test_stage_leaves_launcher_and_legacy_residue_until_activation(tmp_path: Path) -> None:
    root = tmp_path / "home" / ".local" / "share" / "pentacle" / "releases"
    target = installer.Target("test", "localhost", str(root))
    old_commit, new_commit = "a" * 40, "b" * 40
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old_commit)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new_commit)

    assert installer.stage(target, old_bundle, old_commit, old_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    old_release = root / old_commit
    (root / "active").symlink_to(old_release)
    legacy_root = root.parents[1] / "agent-orch-releases"
    legacy_launcher = legacy_root / "current" / "bin" / "agent-orch"
    legacy_launcher.parent.mkdir(parents=True)
    legacy_launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher = Path(installer._stable_launcher(target))
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(legacy_launcher)

    assert installer.stage(target, new_bundle, new_commit, new_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"

    assert os.readlink(launcher) == str(legacy_launcher)
    assert legacy_root.is_dir()
    assert (root / "active").resolve() == old_release

    installer.activate(target, new_commit, new_manifest, str(old_release), dry_run=False, runner=_localhost_runner)
    assert os.readlink(launcher) == str(root / "active" / "runtime" / "bin" / "agent-orch")
    assert (root / "active").resolve() == root / new_commit


def test_rollout_lock_refuses_second_run_with_running_stamp(tmp_path: Path) -> None:
    lock_path = tmp_path / "rollout.lock"
    first = installer.RolloutLock(lock_path, "rollout-running")
    first.acquire()
    try:
        with pytest.raises(RuntimeError, match="rollout-running"):
            installer.RolloutLock(lock_path, "rollout-second").acquire()
    finally:
        first.release()


def test_main_serializes_overlapping_rollouts_and_reports_running_stamp(monkeypatch, tmp_path: Path, capsys) -> None:
    started = threading.Event()
    release = threading.Event()
    first_result: list[int] = []
    monkeypatch.setenv("PENTACLE_RELEASE_ROLLOUT_LOCK", str(tmp_path / "rollout.lock"))
    monkeypatch.setattr(installer, "_rollout_stamp", lambda *_args, **_kwargs: "rollout-running")

    def blocked_stage(*_args, **kwargs):
        if not kwargs["dry_run"]:
            started.set()
            assert release.wait(timeout=5)
        return "staged_verified"

    monkeypatch.setattr(installer, "_archive", lambda *_args, **_kwargs: {"stamp": "rollout-running"})
    monkeypatch.setattr(installer, "stage", blocked_stage)
    monkeypatch.setattr(installer, "_read_pointer", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(installer, "activate", lambda *_args, **_kwargs: {"active": None, "previous": None})
    argv = ["install", "--commit", "a" * 40, "--hosts", "local"]
    receipt = tmp_path / "preflight.json"
    monkeypatch.setattr(installer.sys, "argv", argv + ["--preflight", str(receipt)])
    assert installer.main() == 0
    monkeypatch.setattr(installer.sys, "argv", argv + ["--preflight-receipt", str(receipt)])

    worker = threading.Thread(target=lambda: first_result.append(installer.main()))
    worker.start()
    assert started.wait(timeout=5)

    assert installer.main() == 1
    release.set()
    worker.join(timeout=10)

    assert first_result == [0]
    captured = capsys.readouterr()
    assert "rollout_in_progress:rollout-running" in captured.out
    assert all(json.loads(line)["ok"] in {True, False} for line in captured.out.splitlines() if line)


def test_progress_lines_flush_as_they_are_emitted(monkeypatch) -> None:
    stream = io.StringIO()
    flushes = 0

    def flush() -> None:
        nonlocal flushes
        flushes += 1

    monkeypatch.setattr(stream, "flush", flush)
    monkeypatch.setattr(installer, "_PROGRESS_STREAM", stream)

    installer._progress("stage_start", host="hostb", bytes=42)

    assert "stage_start" in stream.getvalue()
    assert "hostb" in stream.getvalue()
    assert flushes == 1


def test_sftp_timeout_is_configurable_and_names_target(monkeypatch, tmp_path: Path) -> None:
    target = installer.Target("hostb", "hostb", str(tmp_path / "releases"))
    (tmp_path / "pentacle.tar").write_bytes(b"archive")
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(installer, "_verify_release", lambda *_args, **_kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ["verify"])))
    monkeypatch.setattr(installer, "_remote", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(installer, "_read_pointer", lambda *_args, **_kwargs: None)

    def blocked_runner(_argv: list[str], **kwargs: object) -> None:
        calls.append(kwargs)
        raise subprocess.TimeoutExpired("scp", 5)

    with pytest.raises(RuntimeError, match="sftp_timeout:hostb:5s"):
        installer.stage(
            target,
            tmp_path,
            "a" * 40,
            {"archive_sha256": "b" * 64, "stamp": "rollout-test"},
            dry_run=False,
            runner=blocked_runner,
            sftp_timeout=5,
        )
    assert calls[0]["timeout"] == 5


def test_runtime_prepare_is_self_contained() -> None:
    command = installer._runtime_prepare_command("/tmp/release", ">=3.11")
    assert "--system-site-packages" not in command
    assert "pip', 'install'" not in command
    assert "runtime-deps" in command
    assert "runtime_python.py" in command
    assert "websockets" in installer._runtime_verify_command("/tmp/release", {"runtime_package": {"sha256": "a" * 64, "requires_python": ">=3.11", "interpreter_selector": {"path": installer.RUNTIME_SELECTOR_PATH, "sha256": "b" * 64}}, "catalog_version": "spawn-catalog-v2"})


def test_runtime_requires_python_gate_rejects_version_skew() -> None:
    assert runtime_python.version_satisfies((3, 9, 7), ">=3.11") is False
    assert runtime_python.version_satisfies((3, 11, 0), ">=3.11") is True


def test_runtime_prepare_rejects_python_3_9_for_requires_python_3_11(tmp_path: Path) -> None:
    release = tmp_path / ("a" * 40)
    services = release / "app" / "services"
    shutil.copytree(SCRIPT.parents[1], services / "agent-orch")
    shutil.copytree(SCRIPT.parents[2] / "_shared", services / "_shared")
    _bundle, _dependency = installer._runtime_dependency_bundle(release / "app")
    old_python = tmp_path / "python3.9"
    old_python.write_text("#!/bin/sh\nprintf '3.9.7\\n'\n", encoding="utf-8")
    old_python.chmod(0o755)

    rejected = subprocess.run(
        ["sh", "-lc", installer._runtime_prepare_command(str(release), ">=3.11")],
        text=True,
        capture_output=True,
        env={**os.environ, "PENTACLE_RUNTIME_PYTHON": str(old_python)},
    )

    assert rejected.returncode != 0
    assert "runtime_python_unsatisfied:>=3.11" in rejected.stderr
    assert not (release / "runtime").exists()


def test_runtime_prepare_builds_a_launchable_final_release(tmp_path: Path) -> None:
    release = tmp_path / ("a" * 40)
    services = release / "app" / "services"
    shutil.copytree(SCRIPT.parents[1], services / "agent-orch")
    shutil.copytree(SCRIPT.parents[2] / "_shared", services / "_shared")
    _bundle, dependency = installer._runtime_dependency_bundle(release / "app")

    prepared = subprocess.run(["sh", "-lc", installer._runtime_prepare_command(str(release), ">=3.11")], text=True, capture_output=True)
    assert prepared.returncode == 0, prepared.stderr
    runtime_python = release / "runtime" / "bin" / "python"
    verified = subprocess.run(
        [str(runtime_python), "-I", "-c", "import agent_orch, websockets, boto3; from _shared import spawn_profiles"],
        text=True,
        capture_output=True,
    )
    assert verified.returncode == 0, verified.stderr
    launcher = release / "runtime" / "bin" / "agent-orch"
    launched = subprocess.run([str(launcher), "--help"], text=True, capture_output=True)
    assert launched.returncode == 0, launched.stderr
    assert ".staging" not in launcher.read_text(encoding="utf-8")
    manifest = {
        "catalog_version": "spawn-catalog-v2",
        "runtime_package": {
            "sha256": installer._tree_sha256(services / "agent-orch" / "agent_orch"),
            "requires_python": ">=3.11",
            "interpreter_selector": {
                "path": installer.RUNTIME_SELECTOR_PATH,
                "sha256": installer._sha256(services / "agent-orch" / "deploy" / "runtime_python.py"),
            },
            "asset_schema": {"sha256": installer._sha256(services / "_shared" / "asset_schema.py")},
            "dependencies": dependency,
        },
    }
    verified_release = subprocess.run(["sh", "-lc", installer._runtime_verify_command(str(release), manifest)], text=True, capture_output=True)
    assert verified_release.returncode == 0, verified_release.stderr
    canonical_asset_schema = services / "_shared" / "asset_schema.py"
    canonical_bytes = canonical_asset_schema.read_bytes()
    canonical_asset_schema.write_bytes(canonical_bytes + b"\n# tampered\n")
    canonical_tampered = subprocess.run(["sh", "-lc", installer._runtime_verify_command(str(release), manifest)], text=True, capture_output=True)
    assert canonical_tampered.returncode != 0
    canonical_asset_schema.write_bytes(canonical_bytes)
    dependency_init = next((release / "runtime").glob("lib/python*/site-packages/websockets/__init__.py"))
    dependency_init.write_text(dependency_init.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    tampered = subprocess.run(["sh", "-lc", installer._runtime_verify_command(str(release), manifest)], text=True, capture_output=True)
    assert tampered.returncode != 0


def test_localhost_ssh_stage_activate_concurrent_launch_and_rollback(tmp_path: Path) -> None:
    root_base = Path(str(tmp_path).removeprefix("/private"))
    root = root_base / "home" / ".local" / "share" / "pentacle" / "releases"
    target = installer.Target("hosta", "localhost", str(root))
    old_commit, new_commit = "a" * 40, "b" * 40
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old_commit)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new_commit)

    stage_result = installer.stage(target, old_bundle, old_commit, old_manifest, dry_run=False, runner=_localhost_runner)
    assert stage_result == "staged_verified"
    old_release = f"{root}/{old_commit}"
    installer.activate(target, old_commit, old_manifest, None, dry_run=False, runner=_localhost_runner)
    assert installer.stage(target, new_bundle, new_commit, new_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    new_release = f"{root}/{new_commit}"

    tamper_cases = {
        "archive": Path(new_release) / "pentacle.tar",
        "manifest": Path(new_release) / "manifest.json",
        "contract": Path(new_release) / "app" / "services" / "_shared" / "spawn_profiles.py",
        "catalog": Path(new_release) / "app" / "services" / "_shared" / "spawn_profiles.py",
        "launcher": Path(new_release) / "runtime" / "bin" / "agent-orch",
        "runtime_package": next((Path(new_release) / "runtime").glob("lib/python*/site-packages/agent_orch/cli.py")),
    }
    for path in tamper_cases.values():
        original = path.read_bytes()
        path.write_bytes(original + b"\n# tampered\n")
        try:
            installer.activate(target, new_commit, new_manifest, old_release, dry_run=False, runner=_localhost_runner)
        except subprocess.CalledProcessError:
            pass
        else:
            raise AssertionError(f"tampered release activated: {path}")
        assert (root / "active").resolve() == Path(old_release).resolve()
        path.write_bytes(original)
        installer._verify_release(target, new_commit, new_manifest, dry_run=False, runner=_localhost_runner)

    installer.activate(target, new_commit, new_manifest, old_release, dry_run=False, runner=_localhost_runner)

    launcher = Path(installer._stable_launcher(target))
    observed: list[str] = []
    failures: list[str] = []
    stop = threading.Event()

    def invoke() -> None:
        while not stop.is_set():
            try:
                result = subprocess.run([str(launcher), "--help"], text=True, capture_output=True)
                if result.returncode:
                    failures.append(result.stderr)
                else:
                    observed.append(str(launcher.resolve()))
            except OSError as exc:
                failures.append(str(exc))

    worker = threading.Thread(target=invoke)
    worker.start()
    try:
        installer.activate(target, old_commit, old_manifest, new_release, dry_run=False, runner=_localhost_runner)
        installer.activate(target, new_commit, new_manifest, old_release, dry_run=False, runner=_localhost_runner)
    finally:
        stop.set()
        worker.join(timeout=10)

    assert observed
    assert not failures
    assert set(observed) <= {
        str(Path(old_release).resolve() / "runtime/bin/agent-orch"),
        str(Path(new_release).resolve() / "runtime/bin/agent-orch"),
    }
    rollback = installer.rollback(target, old_release, dry_run=False, runner=_localhost_runner)
    assert rollback["active"] == old_release
    assert rollback["commit"] == old_commit


def test_rollback_reports_verified_previous_release_identity(monkeypatch, tmp_path: Path) -> None:
    commit = "b" * 40
    target = installer.Target("test", "example", str(tmp_path / "releases"))
    previous = str(tmp_path / "releases" / commit)
    manifest = {
        "commit": commit,
        "catalog_version": "spawn-catalog-v2",
        "runtime_package": {"sha256": "a" * 64},
    }
    verified = []

    def fake_remote(_target, command, **_kwargs):
        if "manifest.json" in command:
            return json.dumps(manifest)
        if "os.path.realpath" in command:
            return previous + "/runtime/bin/agent-orch"
        if "readlink" in command:
            return previous
        return ""

    monkeypatch.setattr(installer, "_remote", fake_remote)
    monkeypatch.setattr(installer, "_verify_release", lambda *_args, **_kwargs: verified.append(_args[1:3]))

    state = installer.rollback(target, previous, dry_run=False)

    assert state["commit"] == commit
    assert state["catalog_version"] == "spawn-catalog-v2"
    assert verified == [(commit, manifest)]


def test_stage_does_not_migrate_live_legacy_state(monkeypatch, tmp_path: Path) -> None:
    target = installer.Target("test", "local", str(tmp_path / "releases"))
    old_release = tmp_path / "releases" / "old"
    old_release.mkdir(parents=True)
    (tmp_path / "releases" / "active").symlink_to(old_release)

    monkeypatch.setattr(installer, "_verify_release", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(installer, "_snapshot_legacy_residue", lambda *_args, **_kwargs: None)
    migrated: list[str] = []
    monkeypatch.setattr(
        installer,
        "_migrate_legacy_residue",
        lambda _target, stamp, **_kwargs: migrated.append(stamp),
    )

    installer.stage(target, tmp_path, "a" * 40, {"archive_sha256": "b" * 64, "stamp": "rollout-test"}, dry_run=True)
    assert (tmp_path / "releases" / "active").resolve() == old_release
    assert migrated == []


def test_stage_migrates_legacy_residue_and_rollback_restores_launcher(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "home" / ".local" / "share" / "pentacle" / "releases"
    target = installer.Target("test", "localhost", str(root))
    old_commit, new_commit = "a" * 40, "b" * 40
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old_commit)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new_commit)
    user_base = tmp_path / "python-user-base"
    monkeypatch.setenv("PYTHONUSERBASE", str(user_base))

    assert installer.stage(target, old_bundle, old_commit, old_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    old_release = root / old_commit
    (root / "active").symlink_to(old_release)
    launcher = Path(installer._stable_launcher(target))
    legacy_root = root.parents[1] / "agent-orch-releases"
    legacy_launcher = legacy_root / "current" / "bin" / "agent-orch"
    legacy_launcher.parent.mkdir(parents=True)
    legacy_launcher.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
    legacy_launcher.chmod(0o755)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(legacy_launcher)
    pth = user_base / "legacy-agent-orch.pth"
    pth.parent.mkdir(parents=True)
    pth.write_text("/Users/example/repos/pentacle/services/agent-orch\\n", encoding="utf-8")

    assert installer.stage(target, new_bundle, new_commit, new_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    assert pth.exists()
    assert legacy_root.is_dir()
    assert os.readlink(launcher) == str(legacy_launcher)
    assert not (root / "rollouts" / f"{new_manifest['stamp']}.agent-orch-releases").exists()

    installer.activate(target, new_commit, new_manifest, str(old_release), dry_run=False, runner=_localhost_runner)
    assert not pth.exists()
    assert not os.path.lexists(legacy_root)
    assert (root / "rollouts" / f"{new_manifest['stamp']}.agent-orch-releases").is_dir()
    rollback = installer.rollback(target, str(old_release), stamp=str(new_manifest["stamp"]), dry_run=False, runner=_localhost_runner)

    assert rollback["active"] == str(old_release)
    assert os.readlink(launcher) == str(legacy_launcher)
    assert legacy_root.is_dir()


@pytest.mark.parametrize(
    ("needle", "replacement"),
    (
        (
            "os.replace(legacy_root, legacy_backup)",
            "os.replace(legacy_root, legacy_backup); raise RuntimeError('injected_after_legacy_move')",
        ),
        (
            "path.unlink()",
            "path.unlink(); raise RuntimeError('injected_after_pth_remove')",
        ),
    ),
)
def test_stage_migration_failure_restores_full_legacy_state(
    monkeypatch, tmp_path: Path, needle: str, replacement: str
) -> None:
    root = tmp_path / "home" / ".local" / "share" / "pentacle" / "releases"
    target = installer.Target("test", "localhost", str(root))
    old_commit, new_commit = "a" * 40, "b" * 40
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old_commit)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new_commit)
    user_base = tmp_path / "python-user-base"
    monkeypatch.setenv("PYTHONUSERBASE", str(user_base))

    assert installer.stage(target, old_bundle, old_commit, old_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    old_release = root / old_commit
    (root / "active").symlink_to(old_release)
    launcher = Path(installer._stable_launcher(target))
    legacy_root = root.parents[1] / "agent-orch-releases"
    legacy_launcher = legacy_root / "current" / "bin" / "agent-orch"
    legacy_launcher.parent.mkdir(parents=True)
    legacy_launcher.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
    legacy_launcher.chmod(0o755)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(legacy_launcher)
    pth = user_base / "legacy-agent-orch.pth"
    pth.parent.mkdir(parents=True)
    pth_text = "/Users/example/repos/pentacle/services/agent-orch\\n"
    pth.write_text(pth_text, encoding="utf-8")

    injected = False

    def failing_runner(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal injected
        if (
            argv[0] == "ssh"
            and not injected
            and needle in argv[-1]
            and shlex.split(argv[-1])[-1].endswith(" 1")
        ):
            argv = [*argv[:-1], argv[-1].replace(needle, replacement, 1)]
            injected = True
        return _localhost_runner(argv, **kwargs)

    assert installer.stage(target, new_bundle, new_commit, new_manifest, dry_run=False, runner=failing_runner) == "staged_verified"
    with pytest.raises(subprocess.CalledProcessError):
        installer.activate(target, new_commit, new_manifest, str(old_release), dry_run=False, runner=failing_runner)

    assert injected
    installer.rollback(target, str(old_release), stamp=str(new_manifest["stamp"]), dry_run=False, runner=_localhost_runner)
    assert (root / "active").resolve() == old_release
    assert os.readlink(launcher) == str(legacy_launcher)
    assert legacy_launcher.is_file()
    assert pth.read_text(encoding="utf-8") == pth_text
    assert not os.path.lexists(root / "rollouts" / f"{new_manifest['stamp']}.agent-orch-releases")


def test_stage_preserves_checkout_backed_launcher_before_activation(tmp_path: Path) -> None:
    root = tmp_path / "home" / ".local" / "share" / "pentacle" / "releases"
    target = installer.Target("test", "localhost", str(root))
    commit = "a" * 40
    bundle, manifest = _localhost_bundle(tmp_path, commit)
    checkout_launcher = tmp_path / "checkout" / "services" / "agent-orch" / "agent-orch"
    checkout_launcher.parent.mkdir(parents=True)
    checkout_launcher.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
    checkout_launcher.chmod(0o755)
    launcher = Path(installer._stable_launcher(target))
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(checkout_launcher)

    assert installer.stage(target, bundle, commit, manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"

    assert os.readlink(launcher) == str(checkout_launcher)


def test_stage_migrates_homebrew_user_site_checkout_topology(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "home" / ".local" / "share" / "pentacle" / "releases"
    target = installer.Target("hostb", "localhost", str(root))
    old_commit, new_commit = "a" * 40, "b" * 40
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old_commit)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new_commit)
    assert installer.stage(target, old_bundle, old_commit, old_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    old_release = root / old_commit
    (root / "active").symlink_to(old_release)
    homebrew_launcher = tmp_path / "opt" / "homebrew" / "bin" / "agent-orch"
    checkout_launcher = tmp_path / "home" / "Library" / "Python" / "3.13" / "bin" / "agent-orch"
    checkout_launcher.parent.mkdir(parents=True)
    checkout_launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    checkout_launcher.chmod(0o755)
    homebrew_launcher.parent.mkdir(parents=True)
    homebrew_launcher.symlink_to(checkout_launcher)
    pth = tmp_path / "home" / "Library" / "Python" / "3.13" / "lib" / "python" / "site-packages" / "__editable__.agent_orch-0.1.0.pth"
    pth.parent.mkdir(parents=True)
    pth.write_text("/Users/example/deploy/pentacle/services/agent-orch\n", encoding="utf-8")
    monkeypatch.setattr(
        installer,
        "_path_launchers",
        lambda _target: [installer._stable_launcher(target), str(homebrew_launcher)],
        raising=False,
    )

    assert installer.stage(target, new_bundle, new_commit, new_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"

    assert os.readlink(homebrew_launcher) == str(checkout_launcher)
    assert pth.exists()

    installer.activate(target, new_commit, new_manifest, str(old_release), dry_run=False, runner=_localhost_runner)
    assert not pth.exists()
    assert os.readlink(homebrew_launcher) == str(root / "active" / "runtime" / "bin" / "agent-orch")

    installer.rollback(target, str(old_release), stamp=str(new_manifest["stamp"]), dry_run=False, runner=_localhost_runner)
    assert os.readlink(homebrew_launcher) == str(checkout_launcher)
    assert pth.exists()


def test_homebrew_migration_failure_restores_bootstrap_cli(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "home" / ".local" / "share" / "pentacle" / "releases"
    target = installer.Target("hostb", "localhost", str(root))
    old_commit, new_commit = "a" * 40, "b" * 40
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old_commit)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new_commit)
    assert installer.stage(target, old_bundle, old_commit, old_manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    (root / "active").symlink_to(root / old_commit)
    homebrew_launcher = tmp_path / "opt" / "homebrew" / "bin" / "agent-orch"
    checkout_launcher = tmp_path / "home" / "Library" / "Python" / "3.13" / "bin" / "agent-orch"
    checkout_launcher.parent.mkdir(parents=True)
    checkout_launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    checkout_launcher.chmod(0o755)
    homebrew_launcher.parent.mkdir(parents=True)
    homebrew_launcher.symlink_to(checkout_launcher)
    pth = tmp_path / "home" / "Library" / "Python" / "3.13" / "lib" / "python" / "site-packages" / "__editable__.agent_orch-0.1.0.pth"
    pth.parent.mkdir(parents=True)
    pth_text = "/Users/example/deploy/pentacle/services/agent-orch\n"
    pth.write_text(pth_text, encoding="utf-8")
    monkeypatch.setattr(installer, "_path_launchers", lambda _target: [installer._stable_launcher(target), str(homebrew_launcher)])

    injected = False

    def failing_runner(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal injected
        if argv[0] == "ssh" and not injected and "path.unlink()" in argv[-1] and shlex.split(argv[-1])[-1].endswith(" 1"):
            argv = [*argv[:-1], argv[-1].replace("path.unlink()", "path.unlink(); raise RuntimeError('injected_homebrew_pth_remove')", 1)]
            injected = True
        return _localhost_runner(argv, **kwargs)

    assert installer.stage(target, new_bundle, new_commit, new_manifest, dry_run=False, runner=failing_runner) == "staged_verified"
    with pytest.raises(subprocess.CalledProcessError):
        installer.activate(target, new_commit, new_manifest, str(root / old_commit), dry_run=False, runner=failing_runner)

    assert injected
    installer.rollback(target, str(root / old_commit), stamp=str(new_manifest["stamp"]), dry_run=False, runner=_localhost_runner)
    assert (root / "active").resolve() == root / old_commit
    assert os.readlink(homebrew_launcher) == str(checkout_launcher)
    assert pth.read_text(encoding="utf-8") == pth_text


def test_pointer_replacement_does_not_follow_directory_symlink(tmp_path: Path) -> None:
    root = tmp_path / "releases"
    old_release = root / "old"
    new_release = root / "new"
    old_release.mkdir(parents=True)
    new_release.mkdir()
    (root / "active").symlink_to(old_release)
    command = installer._replace_pointer_command(
        installer.Target("test", "local", str(root)),
        "active",
        str(new_release),
    )
    result = subprocess.run(["sh", "-lc", command], text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert (root / "active").resolve() == new_release
    assert not (old_release / "active.new").exists()


def test_activation_replaces_existing_active_and_previous_symlinks(tmp_path: Path) -> None:
    commit = "b" * 40
    stamp = "rollout-test"
    root = tmp_path / "releases"
    release = root / commit
    profile = release / "app" / "services" / "_shared" / "spawn_profiles.py"
    profile.parent.mkdir(parents=True)
    profile.write_bytes(b"profile contract")
    archive = release / "pentacle.tar"
    archive.write_bytes(b"release archive")
    manifest = {
        "commit": commit,
        "stamp": stamp,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "contract": {"sha256": hashlib.sha256(profile.read_bytes()).hexdigest()},
        "catalog_version": "spawn-catalog-v2",
        "provider_packages": {"codex": {"binary": "codex"}},
    }
    (release / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    old_release = root / "old"
    old_release.mkdir()
    for pointer in ("active", "previous", f"rollouts/{stamp}.previous", f"rollouts/{stamp}.release"):
        path = root / pointer
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(old_release)

    def local_runner(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.run(shlex.split(argv[-1]), text=True, capture_output=True, check=False)

    state = installer.activate(
        installer.Target("test", "local", str(root)),
        commit,
        manifest,
        str(old_release),
        dry_run=False,
        runner=local_runner,
    )
    assert state == {"active": str(release), "previous": str(old_release)}
    assert (root / "active").resolve() == release
    assert (root / "previous").resolve() == old_release
    assert (root / "rollouts" / f"{stamp}.previous").resolve() == old_release
    assert (root / "rollouts" / f"{stamp}.release").resolve() == release
    assert not any(old_release.glob("*.new"))


def test_main_without_hosts_defaults_to_local_dry_run(monkeypatch, tmp_path):
    targets = []
    monkeypatch.setenv("PENTACLE_RELEASE_ROLLOUT_LOCK", str(tmp_path / "rollout.lock"))
    monkeypatch.setattr(installer, "_rollout_stamp", lambda *a, **k: "rollout-test")
    monkeypatch.setattr(installer, "_archive", lambda *a, **k: {"stamp": "rollout-test"})
    monkeypatch.setattr(installer, "_read_pointer", lambda *a, **k: None)
    def stage(target, *args, **kwargs):
        assert kwargs["dry_run"] is True
        targets.append(target)
        return "dry_run"
    monkeypatch.setattr(installer, "stage", stage)
    monkeypatch.setattr(installer, "activate", lambda *a, **k: {})
    monkeypatch.setattr(installer.sys, "argv", ["install", "--commit", "a" * 40, "--dry-run"])
    assert installer.main() == 0
    assert [(target.name, target.local) for target in targets] == [("local", True)]


def test_custom_map_without_local_requires_explicit_selection(monkeypatch, tmp_path):
    host_config = tmp_path / "hosts.json"
    host_config.write_text(json.dumps({"office": {"ssh": "localhost", "release_root": "/tmp/releases"}}))
    monkeypatch.setattr(installer.sys, "argv", ["install", "--commit", "a" * 40, "--host-config", str(host_config), "--dry-run"])
    with pytest.raises(SystemExit) as error:
        installer.main()
    assert error.value.code == 2



def _release_preimage(root: Path):
    """Identity and bytes: rebuilding byte-equal assets still replaces consumers."""
    return {
        str(path.relative_to(root)): (
            path.lstat().st_ino, path.lstat().st_mtime_ns, path.lstat().st_mode,
            os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None,
        ) for path in [root, *sorted(root.rglob("*"))]
    }


def test_repeated_same_sha_stage_refuses_shared_app_without_mutation(tmp_path):
    commit = "c" * 40
    root = tmp_path / "home/.local/share/pentacle/releases"
    target = installer.Target("test", "localhost", str(root))
    bundle, manifest = _localhost_bundle(tmp_path, commit)
    app = root / commit / "app"
    for name, data in [("renderer/dist/web/bundle.js", b"generated web"),
                       ("node_modules/native/spawn-helper", b"native dependency")]:
        path = app / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    # CLI active is deliberately elsewhere: web's direct path was the missed consumer.
    (root / "active").symlink_to(root / ("d" * 40))
    (root / "web-current").symlink_to(app)
    stale = root / (commit + ".staging")
    stale.mkdir()
    (stale / "sentinel").write_bytes(b"must remain on refusal")
    before = _release_preimage(root)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="existing_release_failed_verification:test"):
            installer.stage(target, bundle, commit, manifest, dry_run=False, runner=_localhost_runner)
        assert _release_preimage(root) == before


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling_symlink"])
def test_unverified_existing_release_entry_is_never_replaced(tmp_path, kind):
    commit = "e" * 40
    root = tmp_path / "home/.local/share/pentacle/releases"
    root.mkdir(parents=True)
    target = installer.Target("test", "localhost", str(root))
    bundle, manifest = _localhost_bundle(tmp_path, commit)
    destination = root / commit
    if kind == "file":
        destination.write_bytes(b"consumer-owned file")
    else:
        other = tmp_path / "consumer"
        if kind == "symlink":
            other.mkdir()
            (other / "asset").write_bytes(b"consumer asset")
        destination.symlink_to(other)
    before = _release_preimage(root)
    with pytest.raises(RuntimeError, match="existing_release_failed_verification:test"):
        installer.stage(target, bundle, commit, manifest, dry_run=False, runner=_localhost_runner)
    assert _release_preimage(root) == before


def test_same_sha_verified_resume_preserves_shared_generated_assets(tmp_path):
    commit = "f" * 40
    root = tmp_path / "home/.local/share/pentacle/releases"
    target = installer.Target("test", "localhost", str(root))
    bundle, manifest = _localhost_bundle(tmp_path, commit)
    assert installer.stage(target, bundle, commit, manifest, dry_run=False, runner=_localhost_runner) == "staged_verified"
    app = root / commit / "app"
    for name in ["renderer/dist/web/bundle.js", "node_modules/native/spawn-helper"]:
        path = app / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"generated consumer asset")
    (root / "active").symlink_to(root / commit)
    (root / "web-current").symlink_to(app)
    before = _release_preimage(root / commit)
    pointers = {name: os.readlink(root / name) for name in ["active", "web-current"]}
    for _ in range(2):
        assert installer.stage(target, bundle, commit, manifest, dry_run=False, runner=_localhost_runner) == "resumed_verified"
        assert _release_preimage(root / commit) == before
        assert {name: os.readlink(root / name) for name in pointers} == pointers


@pytest.mark.parametrize("alias", ["localhost", "127.0.0.1", "::1", "local-alias", "user@localhost"])
def test_declared_local_target_never_uses_ssh(alias, tmp_path):
    target = installer._targets(["here"], "here", {}, {"here": (alias, str(tmp_path))})[0]
    assert installer._remote_argv(target, "true") == ["sh", "-lc", "true"]
    (tmp_path / "active").symlink_to("expected-release")
    assert installer._read_pointer(target, "active", dry_run=False) == "expected-release"


@pytest.mark.parametrize("alias", ["localhost", "LOCALHOST.", "127.0.0.1", "127.0.0.2", "::1", "user@[::1]"])
def test_remote_target_cannot_alias_loopback(alias):
    with pytest.raises(ValueError, match="loopback_target_not_run_host:peer"):
        installer._targets(["peer"], "here", {}, {"peer": (alias, "/tmp/releases")})


def test_actual_local_stage_activate_and_rollback_without_ssh(tmp_path):
    root = tmp_path / ".local/share/pentacle/releases"
    target = installer._targets(["here"], "here", {}, {"here": ("localhost", str(root))})[0]
    calls = []

    def local_only(argv, **kwargs):
        assert argv[0] == "sh", argv
        calls.append(argv)
        return subprocess.run(argv, **kwargs)

    old, new = "a" * 40, "b" * 40
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new)
    assert installer.stage(target, old_bundle, old, old_manifest, dry_run=False, runner=local_only) == "staged_verified"
    installer.activate(target, old, old_manifest, None, dry_run=False, runner=local_only)
    assert installer.stage(target, new_bundle, new, new_manifest, dry_run=False, runner=local_only) == "staged_verified"
    installer.activate(target, new, new_manifest, str(root / old), dry_run=False, runner=local_only)
    assert (root / "active").resolve() == root / new
    installer.rollback(target, str(root / old), stamp=new_manifest["stamp"], dry_run=False, runner=local_only)
    assert (root / "active").resolve() == root / old
    assert calls


def test_rollback_to_websockets_only_predecessor_does_not_require_boto3(tmp_path, monkeypatch):
    """Regression: a release that predates boto3 vendoring declares only websockets in its manifest.
    Rolling back to it must verify it against ITS OWN manifest and never import boto3 (which that
    runtime does not carry), or the pointer is never restored and the newer release stays active."""
    root = tmp_path / ".local/share/pentacle/releases"
    target = installer._targets(["here"], "here", {}, {"here": ("localhost", str(root))})[0]

    def local_only(argv, **kwargs):
        assert argv[0] == "sh", argv
        return subprocess.run(argv, **kwargs)

    old, new = "a" * 40, "b" * 40
    full = installer.RUNTIME_DEPENDENCIES
    # Old release: websockets only — a genuine pre-boto3 predecessor.
    monkeypatch.setattr(installer, "RUNTIME_DEPENDENCIES", (("websockets", ("websockets",)),))
    old_bundle, old_manifest = _localhost_bundle(tmp_path, old)
    assert set(old_manifest["runtime_package"]["dependencies"]) == {"websockets"}
    # New release: the full boto3 tree.
    monkeypatch.setattr(installer, "RUNTIME_DEPENDENCIES", full)
    new_bundle, new_manifest = _localhost_bundle(tmp_path, new)
    assert "boto3" in new_manifest["runtime_package"]["dependencies"]

    assert installer.stage(target, old_bundle, old, old_manifest, dry_run=False, runner=local_only) == "staged_verified"
    installer.activate(target, old, old_manifest, None, dry_run=False, runner=local_only)
    assert installer.stage(target, new_bundle, new, new_manifest, dry_run=False, runner=local_only) == "staged_verified"
    installer.activate(target, new, new_manifest, str(root / old), dry_run=False, runner=local_only)
    assert (root / "active").resolve() == root / new
    # Before the fix, rollback's verify imported boto3 in the websockets-only runtime, raised
    # ModuleNotFoundError and left `new` active. The pointer must now reach `old`.
    installer.rollback(target, str(root / old), stamp=new_manifest["stamp"], dry_run=False, runner=local_only)
    assert (root / "active").resolve() == root / old


@pytest.fixture
def preflight_main(monkeypatch, tmp_path):
    lock = tmp_path / "rollout.lock"
    monkeypatch.setenv("PENTACLE_RELEASE_ROLLOUT_LOCK", str(lock))
    monkeypatch.setattr(installer, "_rollout_stamp", lambda *_a, **_kw: "rollout-test")
    manifest = {"stamp": "rollout-test", "runtime_package": {"dependencies": {"websockets": {"version": "test", "sha256": "c" * 64}}}}
    monkeypatch.setattr(installer, "_archive", lambda *_a, **_kw: manifest)
    calls = []
    monkeypatch.setattr(installer, "stage", lambda target, *_a, **kw: calls.append(("stage", target.name, kw["dry_run"])) or "planned")
    monkeypatch.setattr(installer, "activate", lambda target, *_a, **kw: calls.append(("activate", target.name, kw["dry_run"])) or {})
    monkeypatch.setattr(installer, "_read_pointer", lambda *_a, **_kw: None)
    config = tmp_path / "hosts.json"
    config.write_text(json.dumps({"here": {"ssh": "here-alias", "release_root": str(tmp_path / "here")},
                                  "peer": {"ssh": "peer-alias", "release_root": "/tmp/peer"}}))
    argv = ["install", "--commit", "a" * 40, "--repo", str(tmp_path), "--hosts", "here,peer",
            "--run-host", "here", "--host-config", str(config)]

    def invoke(*extra):
        monkeypatch.setattr(installer.sys, "argv", argv + list(extra))
        return installer.main()

    return invoke, calls, lock, tmp_path / "preflight.json", config, manifest


def test_preflight_runs_full_plan_without_lock_and_emits_exact_interpreter(preflight_main):
    invoke, calls, lock, receipt, config, _ = preflight_main
    assert invoke("--preflight", str(receipt)) == 0
    assert calls == [("stage", "here", True), ("stage", "peer", True),
                     ("activate", "here", True), ("activate", "peer", True)]
    assert not lock.exists()
    value = json.loads(receipt.read_text())
    assert value["target_verification"] == "not_executed"
    assert value["apply_argv"][:2] == [os.path.abspath(sys.executable), str(SCRIPT.resolve())]
    assert value["binding"]["python"]["prefix"] == sys.prefix
    calls.clear()
    assert invoke("--preflight-receipt", str(receipt)) == 0
    assert lock.exists()
    assert calls == [("stage", "here", False), ("stage", "peer", False),
                     ("activate", "here", False), ("activate", "peer", False)]


@pytest.mark.parametrize("change", ["commit", "repo", "run_host", "alias", "root", "config", "timeout", "resume", "python", "dependency", "script"])
def test_preflight_refuses_changed_inputs_before_lock_or_targets(preflight_main, monkeypatch, tmp_path, change, capsys):
    invoke, calls, lock, receipt, config, manifest = preflight_main
    assert invoke("--preflight", str(receipt)) == 0
    calls.clear()
    extra = []
    if change == "commit": extra = ["--commit", "b" * 40]
    elif change == "repo": extra = ["--repo", str(tmp_path / "other")]
    elif change == "run_host": extra = ["--run-host", "peer"]
    elif change == "alias": extra = ["--ssh-target", "peer=another-alias"]
    elif change == "timeout": extra = ["--sftp-timeout", "9"]
    elif change == "resume": extra = ["--resume", "rollout-other"]
    elif change == "config": config.write_text(config.read_text() + "\n")
    elif change == "root":
        data = json.loads(config.read_text()); data["here"]["release_root"] += "-other"; config.write_text(json.dumps(data))
    elif change == "python":
        alternate = tmp_path / "python-alias"; alternate.symlink_to(sys.executable)
        monkeypatch.setattr(installer.sys, "executable", str(alternate))
    elif change == "dependency": manifest["runtime_package"]["dependencies"]["websockets"]["sha256"] = "d" * 64
    elif change == "script":
        real_hash = installer._sha256
        monkeypatch.setattr(installer, "_sha256", lambda path: "e" * 64 if Path(path).resolve() == SCRIPT.resolve() else real_hash(path))
    assert invoke("--preflight-receipt", str(receipt), *extra) == 1
    assert "preflight_binding_mismatch" in capsys.readouterr().out
    assert not lock.exists() and not calls


@pytest.mark.parametrize("payload", [None, "bad JSON", "[]", '{"schema":"wrong","ok":true}', '{"schema":"PentacleFleetPreflightV1","ok":false}'])
def test_missing_or_invalid_preflight_cannot_install(preflight_main, payload):
    invoke, calls, lock, receipt, _, _ = preflight_main
    if payload is not None:
        receipt.write_text(payload)
    assert invoke(*(["--preflight-receipt", str(receipt)] if payload is not None else [])) == 1
    assert not lock.exists() and not calls


def test_rollback_needs_neither_forward_receipt_nor_dependency_bundle(preflight_main, monkeypatch):
    invoke, calls, lock, _, _, _ = preflight_main
    monkeypatch.setattr(installer, "_archive", lambda *_a, **_kw: pytest.fail("rollback must not bundle dependencies"))
    monkeypatch.setattr(installer, "rollback", lambda target, *_a, **_kw: calls.append(("rollback", target.name)) or {})
    assert invoke("--rollback", "rollout-old") == 0
    assert calls == [("rollback", "here"), ("rollback", "peer")]
    assert lock.exists()


def test_full_cli_preflight_with_real_archive_and_missing_dependency_refusal(tmp_path):
    repo = SCRIPT.parents[3]
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    receipt, lock = tmp_path / "receipt.json", tmp_path / "lock"
    env = dict(os.environ, PENTACLE_RELEASE_ROLLOUT_LOCK=str(lock))
    args = [str(SCRIPT), "--commit", sha, "--repo", str(repo), "--preflight", str(receipt)]
    result = subprocess.run([sys.executable, *args], env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not lock.exists()
    record = json.loads(result.stdout)
    assert record["dry_run"] is True and "activation" in record["hosts"]["local"]
    bound = json.loads(receipt.read_text())
    assert bound["binding"]["commit"] == sha
    assert bound["binding"]["runtime_package"]["dependencies"]["websockets"]["sha256"]
    assert bound["binding"]["runtime_package"]["dependencies"]["boto3"]["sha256"]
    empty_venv = tmp_path / "no-deps"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(empty_venv)], check=True)
    args[-1] = str(tmp_path / "bad-receipt.json")
    failed = subprocess.run([str(empty_venv / "bin/python"), *args], env=env, text=True, capture_output=True)
    assert failed.returncode == 1
    assert "runtime_dependency_missing" in failed.stdout
    assert not lock.exists() and not Path(args[-1]).exists()


def test_real_preflight_never_executes_target_commands(monkeypatch, tmp_path):
    repo = SCRIPT.parents[3]
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    original_popen = subprocess.Popen
    commands = []

    def only_source_git(argv, *args, **kwargs):
        assert isinstance(argv, list) and argv[:3] == ["git", "-C", str(repo)], argv
        assert argv[3] in {"rev-parse", "show", "archive"}, argv
        commands.append(argv)
        return original_popen(argv, *args, **kwargs)

    # Popen also intercepts run/check_output defaults captured when imported.
    monkeypatch.setattr(subprocess, "Popen", only_source_git)
    lock = tmp_path / "lock"
    monkeypatch.setenv("PENTACLE_RELEASE_ROLLOUT_LOCK", str(lock))
    monkeypatch.setattr(installer.sys, "argv", ["install", "--commit", sha, "--repo", str(repo),
                                               "--preflight", str(tmp_path / "receipt.json")])
    assert installer.main() == 0
    assert commands and not lock.exists()


def test_private_artifact_preflight_binds_metadata_and_rechecks_permissions(preflight_main, tmp_path):
    invoke, calls, lock, receipt, _, _ = preflight_main
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    artifact = directory / "coordination.json"
    artifact.write_text('{"synthetic":true}')
    artifact.chmod(0o600)
    options = ["--private-artifact", str(artifact)]
    assert invoke("--preflight", str(receipt), *options) == 0
    value = json.loads(receipt.read_text())
    assert value["binding"]["private_artifacts"] == [{"path": str(artifact), "uid": os.getuid(), "mode": 0o600,
                                                     "parent_uid": os.getuid(), "parent_mode": 0o700}]
    assert value["apply_argv"][-2:] == options
    calls.clear()
    directory.chmod(0o755)
    assert invoke("--preflight-receipt", str(receipt), *options) == 1
    assert not lock.exists() and not calls


@pytest.mark.parametrize("fault", ["parent_mode", "file_mode", "parent_owner", "file_owner", "directory_leaf", "fifo", "missing", "leaf_symlink", "parent_symlink", "ancestor_symlink", "dotdot", "relative"])
def test_private_artifact_refuses_before_archive_lock_or_target(preflight_main, monkeypatch, tmp_path, fault):
    invoke, calls, lock, receipt, _, _ = preflight_main
    outer = tmp_path / "outer"
    directory = outer / "private"
    directory.mkdir(parents=True, mode=0o700)
    artifact = directory / "coordination.json"
    artifact.write_text('{"synthetic":true}')
    artifact.chmod(0o600)
    target = artifact
    if fault == "parent_mode": directory.chmod(0o755)
    elif fault == "file_mode": artifact.chmod(0o644)
    elif fault in {"parent_owner", "file_owner"}:
        from types import SimpleNamespace
        method = "fstat" if fault == "parent_owner" else "stat"
        original = getattr(installer.os, method)
        def different_owner(*args, **kwargs):
            info = original(*args, **kwargs)
            return SimpleNamespace(st_uid=os.getuid() + 1, st_mode=info.st_mode)
        monkeypatch.setattr(installer.os, method, different_owner)
    elif fault == "directory_leaf": artifact.unlink(); artifact.mkdir(mode=0o600)
    elif fault == "fifo": artifact.unlink(); os.mkfifo(artifact, 0o600)
    elif fault == "missing": artifact.unlink()
    elif fault == "leaf_symlink":
        actual = directory / "actual"; artifact.rename(actual); artifact.symlink_to(actual)
    elif fault == "parent_symlink":
        link = outer / "link"; link.symlink_to(directory, target_is_directory=True); target = link / artifact.name
    elif fault == "ancestor_symlink":
        link = tmp_path / "outer-link"; link.symlink_to(outer, target_is_directory=True); target = link / "private" / artifact.name
    elif fault == "dotdot": target = directory / ".." / "private" / artifact.name
    elif fault == "relative": target = Path("private") / artifact.name
    monkeypatch.setattr(installer, "_archive", lambda *_a, **_kw: pytest.fail("invalid private file reached archive"))
    assert invoke("--preflight", str(receipt), "--private-artifact", str(target)) == 1
    assert not lock.exists() and not calls and not receipt.exists()


def test_archive_rebuild_is_identical_and_resume_preserves_immutable_release(tmp_path, monkeypatch):
    repo = SCRIPT.parents[3]
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    original_bundle = installer._runtime_dependency_bundle
    artifacts = []
    for index in range(4):
        def dependency_bundle(destination):
            bundle, identity = original_bundle(destination)
            cache = bundle / "websockets" / "__pycache__"
            cache.mkdir(exist_ok=True)
            (cache / "unbound.pyc").write_bytes(bytes([index]))
            if index == 2:
                for cached in sorted(bundle.rglob("__pycache__"), key=lambda path: len(path.parts), reverse=True):
                    shutil.rmtree(cached)
            if index == 3:
                with (bundle / "websockets" / "__init__.py").open("a") as handle:
                    handle.write("\n# changed dependency content\n")
                identity["sha256"] = installer._tree_sha256(bundle)
            metadata_variant = 1 if index == 1 else 0
            for path in [bundle.parent, bundle, *bundle.rglob("*")]:
                path.chmod((0o755 if metadata_variant else 0o700) if path.is_dir() else
                           (0o644 if metadata_variant else 0o600))
                os.utime(path, (1000000000 + metadata_variant, 1000000000 + metadata_variant))
            return bundle, identity

        monkeypatch.setattr(installer, "_runtime_dependency_bundle", dependency_bundle)
        destination = tmp_path / f"build-{index}"
        destination.mkdir()
        previous_umask = os.umask(0o022 if index == 1 else 0o077)
        try:
            manifest = installer._archive(repo, commit, destination)
        finally:
            os.umask(previous_umask)
        artifacts.append((destination, manifest))
    first, second, cache_only, altered = artifacts
    assert first[1]["runtime_package"] == second[1]["runtime_package"]
    assert first[1] == second[1] == cache_only[1]
    for filename in ("pentacle.tar", "manifest.json"):
        assert (first[0] / filename).read_bytes() == (second[0] / filename).read_bytes() == (cache_only[0] / filename).read_bytes()
    assert first[1]["archive_sha256"] != altered[1]["archive_sha256"]
    with tarfile.open(first[0] / "pentacle.tar") as archive:
        dependency_members = [member for member in archive.getmembers() if member.name.startswith("runtime-deps")]
        assert dependency_members
        assert not any("__pycache__" in Path(member.name).parts for member in dependency_members)
        assert all(member.mtime == 0 and member.uid == 0 and member.gid == 0 for member in dependency_members)
        assert all(member.mode == (0o755 if member.isdir() else 0o644) for member in dependency_members)

    root = tmp_path / "home/.local/share/pentacle/releases"
    target = installer.Target("here", "localhost", str(root), local=True)

    def local_only(argv, **kwargs):
        assert argv[0] == "sh", argv
        return subprocess.run(argv, **kwargs)

    assert installer.stage(target, first[0], commit, first[1], dry_run=False, runner=local_only) == "staged_verified"
    installer.activate(target, commit, first[1], None, dry_run=False, runner=local_only)
    assert installer.stage(target, second[0], commit, second[1], dry_run=False, runner=local_only) == "resumed_verified"
    installed_archive = root / commit / "pentacle.tar"
    before = installer._sha256(installed_archive)
    with pytest.raises(RuntimeError, match="active_release_failed_verification"):
        installer.stage(target, altered[0], commit, altered[1], dry_run=False, runner=local_only)
    assert installer._sha256(installed_archive) == before
    assert (root / "active").resolve() == root / commit


def test_archive_is_portable_across_installed_dependency_wheels(tmp_path, monkeypatch):
    """Exercise the release builder with real dependency files, varying only
    native wheel/install artifacts; retained source/version still binds identity.
    """
    from types import SimpleNamespace

    # This test fakes a single installed distribution (websockets) under one site tree, so it
    # exercises the per-package vendoring/portability path with that package alone; the full
    # boto3 dependency set is covered by the real-archive and launchable-release tests.
    monkeypatch.setattr(installer, "RUNTIME_DEPENDENCIES", (("websockets", ("websockets",)),))
    distribution = installer.importlib.metadata.distribution("websockets")
    source = Path(distribution.locate_file(""))
    metadata = next(source.glob("websockets-*.dist-info"))
    repo = SCRIPT.parents[3]
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    artifacts = []
    for index, platform in enumerate(("linux", "darwin", "windows", "source-change", "version-change")):
        site = tmp_path / platform / "site-packages"
        shutil.copytree(source / "websockets", site / "websockets")
        info = site / metadata.name
        shutil.copytree(metadata, info)
        package = site / "websockets"
        native = {"linux": "speedups.cpython-313-x86_64-linux-gnu.so",
                  "darwin": "speedups.cpython-313-darwin.so",
                  "windows": "speedups.cp313-win_amd64.pyd"}.get(platform, "speedups.so")
        (package / native).write_bytes(f"native {platform}".encode())
        (package / "orphan.pyc").write_bytes(f"bytecode {platform}".encode())
        for filename in ("WHEEL", "RECORD", "INSTALLER", "REQUESTED", "direct_url.json"):
            (info / filename).write_text(f"wheel/install {platform}\n")
        version = distribution.version
        if platform == "source-change":
            with (package / "__init__.py").open("a") as handle:
                handle.write("\n# changed portable source\n")
        if platform == "version-change":
            version += ".post1"
            original_info = info
            info = info.with_name(f"websockets-{version}.dist-info")
            original_info.rename(info)
            text = (info / "METADATA").read_text()
            (info / "METADATA").write_text(text.replace(f"Version: {distribution.version}\n", f"Version: {version}\n"))
        monkeypatch.setattr(installer.importlib.metadata, "distribution",
                            lambda _name, root=site, value=version:
                            SimpleNamespace(version=value, locate_file=lambda _path: root))
        destination = tmp_path / f"archive-{index}"
        destination.mkdir()
        manifest = installer._archive(repo, commit, destination)
        artifacts.append((destination, manifest))

    first = artifacts[0]
    for destination, manifest in artifacts[1:3]:
        assert manifest == first[1]
        assert (destination / "pentacle.tar").read_bytes() == (first[0] / "pentacle.tar").read_bytes()
    for _destination, manifest in artifacts[3:]:
        assert manifest["runtime_package"]["dependencies"] != first[1]["runtime_package"]["dependencies"]
        assert manifest["archive_sha256"] != first[1]["archive_sha256"]
    portable = first[0] / "runtime-deps" / "websockets"
    retained = [path.relative_to(portable).as_posix() for path in portable.rglob("*") if path.is_file()]
    assert any(path.endswith("/METADATA") for path in retained)
    assert any("LICENSE" in path for path in retained)
    assert any(path.endswith("/entry_points.txt") for path in retained)
    assert not any(path.endswith((".so", ".pyd", ".dll", ".dylib", ".pyc", ".pyo")) for path in retained)
    assert not any(Path(path).name in {"WHEEL", "RECORD", "INSTALLER", "REQUESTED", "direct_url.json"}
                   for path in retained)
    # Import/function proof uses the built portable tree in a fresh isolated
    # interpreter, so an ambient native accelerator cannot satisfy the test.
    subprocess.run([sys.executable, "-I", "-c", """
import importlib.metadata, importlib.util, pathlib, sys
sys.path.insert(0, sys.argv[1])
import websockets
from websockets.utils import apply_mask
assert pathlib.Path(websockets.__file__).is_relative_to(pathlib.Path(sys.argv[1]))
assert importlib.metadata.version('websockets') == sys.argv[2]
assert importlib.util.find_spec('websockets.speedups') is None
assert apply_mask(b'hello', b'1234') == bytes(a ^ b'1234'[i % 4] for i, a in enumerate(b'hello'))
""", str(portable), distribution.version], check=True)


def test_exact_provider_manifest_uses_shared_reviewed_snapshot():
    services=str(SCRIPT.parents[2])
    if services not in sys.path: sys.path.insert(0,services)
    from _shared.provider_cli_release import manifest,digest
    pin={"schema":1,"revision":7,"providers":{
        provider:{"version":version,"artifacts":{"darwin-arm64":{
            "provenance":"https://releases.example.test/"+provider,
            "native_sha256":"a"*64,"resource_sha256":"b"*64}}}
        for provider,version in (("claude","2.1.312"),("codex","0.160.0"))}}
    metadata=manifest(pin)
    assert metadata["codex"]["required_version"]=="0.160.0"
    assert metadata["claude"]["pin_revision"]==7
    assert metadata["codex"]["pin_digest"]==digest(pin)
    assert all("minimum_version" not in entry for entry in metadata.values())
    assert metadata["claude"]["artifacts"]==pin["providers"]["claude"]["artifacts"]


def test_archive_and_installed_helpers_bind_matching_private_test_settings(tmp_path):
    repo = tmp_path / 'repo'
    shared = repo / 'services/_shared'
    shared.mkdir(parents=True)
    source = SCRIPT.parents[2] / '_shared'
    for name in ('spawn_profiles.py', 'spawn_defaults.json'):
        shutil.copy2(source / name, shared / name)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Pentacle Agent',
        '-c', 'user.email=agent@users.noreply.github.com', 'commit', '-qm', 'fixture'], check=True)
    commit = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    overlay = json.dumps({'schema_version': 1, 'profiles': {'test_prompt': {
        'codex': {'model': 'gpt-5.6-luna', 'effort': 'low'}}}}).encode()
    bundle = tmp_path / 'bundle'; bundle.mkdir()
    manifest = installer._archive(repo, commit, bundle, spawn_settings=overlay)
    assert manifest['test_settings'] == {
        'spawn_defaults.json': installer._sha256(shared / 'spawn_defaults.json'),
        'spawn_defaults.local.json': hashlib.sha256(overlay).hexdigest()}
    target = installer.Target('fixture', 'localhost', str(tmp_path / 'releases'), True)
    release = Path(installer.stage_helper_source(target, bundle, commit, manifest))
    installed = release / 'app/services/_shared/spawn_defaults.local.json'
    assert installed.read_bytes() == overlay
    installer.verify_helper_source(target, commit, manifest)
    installed.chmod(0o600); installed.write_bytes(overlay + b' ')
    with pytest.raises(subprocess.CalledProcessError):
        installer.verify_helper_source(target, commit, manifest)


@pytest.fixture
def provider_snapshot_replay(monkeypatch, tmp_path, capsys):
    services = str(SCRIPT.parents[2])
    monkeypatch.syspath_prepend(services)
    from _shared.provider_cli_release import manifest as provider_manifest

    fixture = tmp_path / "private replay fixtures"
    fixture.mkdir(mode=0o700)
    pin = {"schema": 1, "revision": 7, "providers": {
        provider: {"version": version, "artifacts": {"darwin-arm64": {
            "provenance": "https://releases.example.test/" + provider,
            "native_sha256": "a" * 64, "resource_sha256": "b" * 64}}}
        for provider, version in (("claude", "2.1.312"), ("codex", "0.160.0"))}}
    snapshot = fixture / "provider pin.json"
    snapshot.write_text(json.dumps(pin))
    private = fixture / "private packet.json"
    private.write_text('{"synthetic": true}')
    private.chmod(0o600)
    config = fixture / "hosts.json"
    root = fixture / "home/.local/share/pentacle/releases"
    config.write_text(json.dumps({"here": {"ssh": "localhost", "release_root": str(root)},
                                  "peer": {"ssh": "peer.invalid", "release_root": "/tmp/replay/.local/share/pentacle/releases"}}))
    receipt, lock = fixture / "preflight.json", fixture / "rollout.lock"
    monkeypatch.setenv("PENTACLE_RELEASE_ROLLOUT_LOCK", str(lock))
    repo = SCRIPT.parents[3]
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    argv = [str(SCRIPT), "--commit", commit, "--repo", str(repo), "--hosts", "here,peer",
            "--host-config", str(config), "--run-host", "here", "--private-artifact", str(private),
            "--resume", "rollout-snapshot"]
    calls = []

    def transport(target, command, *, dry_run, **kwargs):
        calls.append((target.name, dry_run, command))
        assert dry_run, "replay must never mutate a target"
        return ""

    monkeypatch.setattr(installer, "_remote", transport)

    def invoke(arguments):
        monkeypatch.setattr(installer.sys, "argv", list(arguments))
        result = installer.main()
        return result, json.loads(capsys.readouterr().out)

    return {"invoke": invoke, "argv": argv, "snapshot": snapshot, "pin": pin,
            "packages": provider_manifest(pin), "receipt": receipt, "lock": lock,
            "config": config, "root": root, "calls": calls}


def test_recorded_apply_replays_provider_snapshot_through_full_main(provider_snapshot_replay, monkeypatch):
    f = provider_snapshot_replay
    # Relative input and spaces must round-trip as one resolved argv element.
    monkeypatch.chdir(f["snapshot"].parent)
    code, preflight = f["invoke"](f["argv"] + ["--provider-cli-pin-file", f["snapshot"].name,
                                                "--preflight", str(f["receipt"])])
    assert code == 0
    receipt = json.loads(f["receipt"].read_text())
    recorded = receipt["apply_argv"]
    assert recorded[recorded.index("--provider-cli-pin-file") + 1] == str(f["snapshot"].resolve())
    # Independently varied caller environment/cwd cannot replace the accepted input.
    monkeypatch.chdir(f["snapshot"].parent.parent)
    monkeypatch.setenv("LANG", "C")
    monkeypatch.setenv("TZ", "UTC")
    code, replay = f["invoke"](recorded[1:] + ["--dry-run"])
    assert code == 0
    assert replay["manifest"]["provider_packages"] == preflight["manifest"]["provider_packages"] == f["packages"]
    assert replay["manifest"]["runtime_package"] == preflight["manifest"]["runtime_package"]
    assert receipt["binding"]["provider_packages"] == f["packages"]
    assert receipt["binding"]["provider_snapshot"] == {
        "path": str(f["snapshot"].resolve()), "sha256": hashlib.sha256(f["snapshot"].read_bytes()).hexdigest()}
    assert {host for host, _, _ in f["calls"]} == {"here", "peer"}
    assert all(dry_run for _, dry_run, _ in f["calls"])
    assert not f["lock"].exists() and not f["root"].exists()


@pytest.mark.parametrize("change", ["bytes", "version", "revision", "artifact", "missing", "invalid",
                                    "other_path", "other_content", "omitted", "packages", "host_config"])
def test_recorded_apply_refuses_snapshot_drift_before_lock_or_transport(provider_snapshot_replay, monkeypatch, change):
    f = provider_snapshot_replay
    code, _ = f["invoke"](f["argv"] + ["--provider-cli-pin-file", str(f["snapshot"]),
                                       "--preflight", str(f["receipt"])])
    assert code == 0
    recorded = json.loads(f["receipt"].read_text())["apply_argv"][1:]
    f["calls"].clear()
    pin = f["pin"]
    if change == "bytes":
        f["snapshot"].write_text(f["snapshot"].read_text() + "\n")
    elif change in {"version", "revision", "artifact", "other_content"}:
        if change in {"version", "other_content"}: pin["providers"]["codex"]["version"] = "0.161.0"
        elif change == "revision": pin["revision"] += 1
        else: pin["providers"]["claude"]["artifacts"]["darwin-arm64"]["native_sha256"] = "d" * 64
        target = f["snapshot"] if change != "other_content" else f["snapshot"].with_name("other pin.json")
        target.write_text(json.dumps(pin))
        recorded[recorded.index("--provider-cli-pin-file") + 1] = str(target)
    elif change == "missing": f["snapshot"].unlink()
    elif change == "invalid": f["snapshot"].write_text("not JSON")
    elif change == "other_path":
        target = f["snapshot"].with_name("identical pin.json")
        target.write_bytes(f["snapshot"].read_bytes())
        recorded[recorded.index("--provider-cli-pin-file") + 1] = str(target)
    elif change == "omitted":
        index = recorded.index("--provider-cli-pin-file")
        del recorded[index:index + 2]
    elif change == "packages":
        archive = installer._archive
        def mismatching_archive(*args, **kwargs):
            manifest = archive(*args, **kwargs)
            manifest["provider_packages"]["codex"]["required_version"] = "0.161.0"
            return manifest
        monkeypatch.setattr(installer, "_archive", mismatching_archive)
    elif change == "host_config": f["config"].write_text(f["config"].read_text() + "\n")
    # Omit --dry-run deliberately: a bad decision would reach a live mutation sink.
    code, replay = f["invoke"](recorded)
    assert code == 1 and replay["ok"] is False
    if change not in {"missing", "invalid"}:
        assert "preflight_binding_mismatch" in replay["error"]
    assert not f["calls"] and not f["lock"].exists() and not f["root"].exists()


def test_recorded_apply_preserves_explicit_unpinned_policy(provider_snapshot_replay):
    f = provider_snapshot_replay
    code, preflight = f["invoke"](f["argv"] + ["--preflight", str(f["receipt"])])
    assert code == 0
    receipt = json.loads(f["receipt"].read_text())
    assert "--provider-cli-pin-file" not in receipt["apply_argv"]
    code, replay = f["invoke"](receipt["apply_argv"][1:] + ["--dry-run"])
    assert code == 0
    assert preflight["manifest"]["provider_packages"] == replay["manifest"]["provider_packages"] == {
        name: {"managed_admission": "pin_snapshot_required"} for name in ("claude", "codex")}
    assert receipt["binding"]["provider_snapshot"] is None
    # Adding a pin after unpinned preflight requires a fresh receipt too.
    f["calls"].clear()
    code, replay = f["invoke"](receipt["apply_argv"][1:] + ["--provider-cli-pin-file", str(f["snapshot"])])
    assert code == 1 and "preflight_binding_mismatch" in replay["error"]
    assert not f["calls"] and not f["lock"].exists()


def test_preflight_binds_loaded_bytes_and_interrupted_replay_can_resume(provider_snapshot_replay, monkeypatch):
    f = provider_snapshot_replay
    original = f["snapshot"].read_bytes()
    archive = installer._archive

    def replace_after_load(*args, **kwargs):
        f["snapshot"].write_bytes(original + b"\n")
        return archive(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(installer, "_archive", replace_after_load)
        code, preflight = f["invoke"](f["argv"] + ["--provider-cli-pin-file", str(f["snapshot"]),
                                                   "--preflight", str(f["receipt"])])
    assert code == 0
    receipt = json.loads(f["receipt"].read_text())
    assert receipt["binding"]["provider_snapshot"]["sha256"] == hashlib.sha256(original).hexdigest()
    f["calls"].clear()
    code, replay = f["invoke"](receipt["apply_argv"][1:])
    assert code == 1 and not f["calls"] and not f["lock"].exists()
    f["snapshot"].write_bytes(original)

    def interrupted_archive(*args, **kwargs):
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(installer, "_archive", interrupted_archive)
        with pytest.raises(KeyboardInterrupt):
            f["invoke"](receipt["apply_argv"][1:])
    assert not f["calls"] and not f["lock"].exists()
    assert json.loads(f["receipt"].read_text()) == receipt
    code, replay = f["invoke"](receipt["apply_argv"][1:] + ["--dry-run"])
    assert code == 0
    assert replay["manifest"]["provider_packages"] == preflight["manifest"]["provider_packages"]


def test_full_cli_recorded_snapshot_survives_process_restart(tmp_path):
    pin = {"schema": 1, "revision": 1, "providers": {
        provider: {"version": version, "artifacts": {"darwin-arm64": {
            "provenance": "https://releases.example.test/" + provider,
            "native_sha256": "a" * 64, "resource_sha256": "b" * 64}}}
        for provider, version in (("claude", "2.1.312"), ("codex", "0.160.0"))}}
    snapshot = tmp_path / "provider pin.json"
    snapshot.write_text(json.dumps(pin))
    repo = SCRIPT.parents[3]
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    receipt, lock = tmp_path / "preflight.json", tmp_path / "rollout.lock"
    config, root = tmp_path / "hosts.json", tmp_path / "home/.local/share/pentacle/releases"
    config.write_text(json.dumps({"local": {"ssh": "localhost", "release_root": str(root)}}))
    env = dict(os.environ, PENTACLE_RELEASE_ROLLOUT_LOCK=str(lock))
    preflight = subprocess.run([sys.executable, str(SCRIPT), "--repo", str(repo), "--commit", commit,
                               "--host-config", str(config), "--provider-cli-pin-file", str(snapshot),
                               "--preflight", str(receipt)], env=env, capture_output=True, text=True)
    assert preflight.returncode == 0, preflight.stdout + preflight.stderr
    recorded = json.loads(receipt.read_text())["apply_argv"]
    replay = subprocess.run(recorded + ["--dry-run"], cwd=tmp_path,
                            env=dict(env, LANG="C", TZ="UTC"), capture_output=True, text=True)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert json.loads(preflight.stdout)["manifest"]["provider_packages"] == json.loads(replay.stdout)["manifest"]["provider_packages"]
    # A subsequent process cannot reuse the persisted receipt after byte drift.
    snapshot.write_text(snapshot.read_text() + "\n")
    refused = subprocess.run(recorded, env=env, capture_output=True, text=True)
    assert refused.returncode == 1 and "preflight_binding_mismatch" in refused.stdout
    assert not lock.exists() and not root.exists()


@pytest.fixture
def guard_runner(tmp_path):
    def run(argv, **kwargs):
        assert argv[:2] == ["sh", "-lc"]
        return subprocess.run(["sh", "-c", argv[2]], env=dict(os.environ, HOME=str(tmp_path)), **kwargs)
    return run


@pytest.mark.parametrize("prior", ["absent", "reviewed", "legacy", "unrelated", "tampered", "replaced", "first-failure"])
def test_tmux_guard_activation_and_stamped_rollback(tmp_path, monkeypatch, prior, guard_runner):
    # Exercise the real launcher snapshot and restore, without migrating any host site packages.
    monkeypatch.setattr(installer, "_migrate_legacy_residue", lambda *args, **kwargs: None)
    root = tmp_path / ".local/share/pentacle/releases"
    target = installer.Target("local", "localhost", str(root), True)
    path = tmp_path / ".local/bin/tmux"
    source = SCRIPT.parent / "bin/tmux"
    path.parent.mkdir(parents=True)
    if prior == "reviewed":
        shutil.copy(source, path)
    if prior == "legacy":
        path.write_bytes(b"#!/bin/sh\nexit 64\n")
        path.chmod(0o711)
        monkeypatch.setattr(installer, "LEGACY_TMUX_SHA256", hashlib.sha256(path.read_bytes()).hexdigest(), raising=False)
    if prior == "unrelated":
        path.write_text("private executable")
    repo = tmp_path / "project"
    contract = repo / "services/_shared/spawn_profiles.py"
    contract.parent.mkdir(parents=True)
    contract.write_text('CATALOG_VERSION = "spawn-catalog-v2"\n')
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in ("previous", "next"):
        if name == "next":
            wrapper = repo / "services/agent-orch/deploy/bin/tmux"
            wrapper.parent.mkdir(parents=True)
            shutil.copy(source, wrapper)
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", name], check=True)
        commit = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()
        release = root / commit
        release.mkdir(parents=True)
        manifest = installer._archive(repo, commit, release)
        subprocess.run(["tar", "-xf", release / "pentacle.tar", "-C", release], check=True)
        (release / "app").mkdir()
        (release / "services").rename(release / "app/services")
        if name == "previous":
            previous = str(release)
            (root / "active").symlink_to(previous)
    if prior == "first-failure":
        (root / "active").unlink()

        def fail_switch(argv, **kwargs):
            if str(root / "active.new") in argv[-1]:
                assert not path.exists()
                raise RuntimeError("switch failed")
            return guard_runner(argv, **kwargs)

        with pytest.raises(RuntimeError, match="switch failed"):
            installer.activate(target, commit, manifest, None, dry_run=False, runner=fail_switch)
        with pytest.raises(RuntimeError, match="rollback_previous_missing"):
            installer.rollback(target, None, stamp=manifest["stamp"], dry_run=False, runner=guard_runner)
        assert not path.exists() and not (root / "active").exists()
        return
    if prior == "tampered":
        (release / "app/services/agent-orch/deploy/bin/tmux").write_text("changed after staging")
    if prior in ("unrelated", "tampered"):
        with pytest.raises(subprocess.CalledProcessError):
            installer.activate(target, commit, manifest, previous, dry_run=False, runner=guard_runner)
        assert os.readlink(root / "active") == previous
        assert (path.read_text() if path.exists() else None) == ("private executable" if prior == "unrelated" else None)
        return
    installer.activate(target, commit, manifest, previous, dry_run=False, runner=guard_runner)
    assert path.read_bytes() == source.read_bytes() and os.access(path, os.X_OK)
    fake = tmp_path / "fake"
    fake.write_text("#!/bin/sh\nexit 42\n")
    fake.chmod(0o700)
    env = dict(PATH=str(path.parent) + ":/usr/bin:/bin", TMUX="fixture", PENTACLE_REAL_TMUX=str(fake))
    assert subprocess.run([path, "kill-server"], env=env).returncode == 64
    assert subprocess.run([path, "-L", "fixture", "kill-server"], env=env).returncode == 42
    if prior == "replaced":
        path.unlink()
        path.write_text("other tool")
        with pytest.raises(subprocess.CalledProcessError):
            installer.rollback(target, previous, stamp=manifest["stamp"], dry_run=False, runner=guard_runner)
        assert path.read_text() == "other tool"
        return
    installer.rollback(target, previous, stamp=manifest["stamp"], dry_run=False, runner=guard_runner)
    assert not path.is_symlink()
    if prior == "legacy":
        assert path.read_bytes() == b"#!/bin/sh\nexit 64\n" and path.stat().st_mode & 0o777 == 0o711
    else:
        assert path.read_bytes() == source.read_bytes() if prior == "reviewed" else not path.exists()


def test_guard_only_then_cli_ownership_and_rollback(tmp_path, guard_runner):
    target = installer.Target("local", "localhost", str(tmp_path / ".local/share/pentacle/releases"), True)
    guard = tmp_path / ".local/bin/tmux"
    source = SCRIPT.parent / "bin/tmux"
    guard.parent.mkdir(parents=True)
    cli = guard.with_name("agent-orch")
    cli.write_text("original CLI")

    def run(stamp, **kwargs):
        cmd = installer._tmux_guard_command(target, stamp, **kwargs)
        installer._remote(target, cmd, dry_run=False, runner=guard_runner)

    args = dict(source=str(source), digest=installer._sha256(source))
    with pytest.raises(subprocess.CalledProcessError):
        run("guard-alone", source=str(source), digest="0" * 64)
    assert not guard.exists()
    run("guard-alone", **args)
    run("later-cli", **args)
    run("later-cli")
    assert guard.read_bytes() == source.read_bytes()
    with pytest.raises(RuntimeError, match="rollback_previous_missing"):
        installer.rollback(target, None, stamp="guard-alone", dry_run=False, runner=guard_runner)
    assert not guard.exists()
    run("guard-alone")
    assert not guard.exists() and cli.read_text() == "original CLI"
    assert not (Path(target.root) / "active").exists()


@pytest.mark.parametrize("redirect", ["custom", "symlink"])
def test_tmux_guard_cannot_escape_user_bin(tmp_path, guard_runner, redirect):
    outside = tmp_path / "outside"
    outside.mkdir()
    if redirect == "custom":
        root = outside / "opt/app/releases"
    else:
        root = tmp_path / ".local/share/pentacle/releases"
        (tmp_path / ".local").mkdir()
        (tmp_path / ".local/bin").symlink_to(outside)
    target = installer.Target("local", "localhost", str(root), True)
    source = SCRIPT.parent / "bin/tmux"
    cmd = installer._tmux_guard_command(target, "custom-guard", source=str(source), digest=installer._sha256(source))
    if redirect == "custom":
        installer._remote(target, cmd, dry_run=False, runner=guard_runner)
        path = tmp_path / ".local/bin/tmux"
        assert path.read_bytes() == source.read_bytes()
        undo = installer._tmux_guard_command(target, "custom-guard")
        installer._remote(target, undo, dry_run=False, runner=guard_runner)
        assert not path.exists()
    else:
        with pytest.raises(subprocess.CalledProcessError) as failure:
            installer._remote(target, cmd, dry_run=False, runner=guard_runner)
        assert "tmux_guard_destination" in failure.value.stderr
    assert not list(outside.rglob("tmux"))


def test_tmux_guard_fleet_unwind_continues_after_missing_previous(preflight_main, monkeypatch, capsys):
    invoke, calls, lock, receipt, config, manifest = preflight_main
    assert invoke("--preflight", str(receipt)) == 0
    capsys.readouterr()
    restored = []

    def fail_peer(target, *args, **kwargs):
        if target.name == "peer":
            raise RuntimeError("switch failed")
        return {}

    def restore(target, *args, **kwargs):
        restored.append(target.name)
        if target.name == "peer":
            raise RuntimeError("rollback_previous_missing:peer")
        return {"active": "old"}

    monkeypatch.setattr(installer, "activate", fail_peer)
    monkeypatch.setattr(installer, "rollback", restore)
    assert invoke("--preflight-receipt", str(receipt)) == 1
    assert restored == ["peer", "here"]
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == "switch failed"
    assert "rollback_previous_missing" in result["hosts"]["peer"]["rollback_error"]
    assert result["hosts"]["here"]["rollback"] == {"active": "old"}


def test_tmux_guard_manual_rollback_continues_after_missing_previous(preflight_main, monkeypatch, capsys):
    invoke, calls, *_ = preflight_main

    def restore(target, *args, **kwargs):
        calls.append(target.name)
        if target.name == "here":
            raise RuntimeError("rollback_previous_missing:here")
        return {"active": "old"}

    monkeypatch.setattr(installer, "rollback", restore)
    assert invoke("--rollback", "rollout-old") == 1
    assert calls == ["here", "peer"]
    result = json.loads(capsys.readouterr().out)
    assert "rollback_previous_missing" in result["hosts"]["here"]["rollback_error"]
    assert result["hosts"]["peer"]["rollback"] == {"active": "old"}
