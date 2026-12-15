"""The pin tool's canary profile is resolved from the runtime's settings, checked by the real drift check."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _shared import spawn_profiles
from pin_fixtures import follow, pin_wall_clock, prior_runtime  # noqa: F401  (autouse clock fixture)
from store import Store
from tools import event_push_pin, spawn_fleet_smoke

PREVIOUS = "a" * 40
TARGET = "b" * 40
SHARED = Path(spawn_profiles.__file__).resolve().parent
LOCAL = "spawn_defaults.local.json"


def settings_tree(root: Path, local: dict | None) -> Path:
    """A disposable settings directory: the shipped file, optionally with a synthetic local overlay."""
    root.mkdir(parents=True)
    shutil.copyfile(SHARED / "spawn_defaults.json", root / "spawn_defaults.json")
    if local is not None:
        (root / LOCAL).write_text(json.dumps({"schema_version": 1, **local}))
    return root


def runtime_resolves(directory: Path) -> dict:
    """What a runtime running from this directory serves in its spawn catalog."""
    shutil.copyfile(SHARED / "spawn_profiles.py", directory / "spawn_profiles.py")
    code = ("import importlib.util, json, sys; "
            "s = importlib.util.spec_from_file_location('rt_profiles', sys.argv[1]); "
            "m = importlib.util.module_from_spec(s); sys.modules['rt_profiles'] = m; s.loader.exec_module(m); "
            "print(json.dumps(m.resolve_test_profile()))")
    out = subprocess.run([sys.executable, "-I", "-c", code, str(directory / "spawn_profiles.py")],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


class Rig:
    """Tooling tree = what the pin tool's own process reads; the live catalog is served separately."""

    def __init__(self, tmp_path, monkeypatch, *, tooling_local, live_local):
        self.tmp_path = tmp_path
        self.tooling = settings_tree(tmp_path / "tooling", tooling_local)
        self.live = settings_tree(tmp_path / "live", live_local)
        self.live_profile = runtime_resolves(self.live)
        monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", self.tooling / "spawn_defaults.json")
        monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", ("workstation",))
        monkeypatch.setattr(event_push_pin, "OPTIONAL_SATELLITE_HOSTS", ())
        monkeypatch.setattr(event_push_pin, "_load_gate_evidence", lambda path, sha: {"sha": sha})
        follow(monkeypatch, Store, ("workstation",))
        self.canary = []
        monkeypatch.setattr(event_push_pin.subprocess, "run", self.run_canary)

    def run_canary(self, command, **kwargs):
        """The real run_cell drift check against the live catalog; stops at the first spawn."""
        snapshot = json.loads(Path(command[command.index("--test-profile-snapshot") + 1]).read_text())
        spawned = []
        message = ""

        class Reached(Exception):
            pass

        def rpc(payload, expected):
            if payload["type"] == "spawn_catalog_get":
                return {"type": "spawn_catalog_get.ok", "catalog_version": "fixture",
                        "test_prompt_profile": self.live_profile}
            spawned.append(payload["type"])
            raise Reached

        try:
            spawn_fleet_smoke.run_cell(command[3], "codex", "promptless", rpc=rpc, wait_ready=None,
                wait_event=None, verify_teardown=None, test_profile_snapshot=snapshot)
        except Exception as exc:  # run_cell reports the stage it stopped at
            message = str(exc)
        self.canary.append({"snapshot": snapshot, "spawned": bool(spawned), "error": message if not spawned else ""})
        if spawned:
            return subprocess.CompletedProcess(command, 0, json.dumps(
                {"ok": True, "status": "PASS", "failures": [], "untested": []}), "")
        return subprocess.CompletedProcess(command, 1, json.dumps(
            {"ok": False, "status": "FAIL", "failures": [message], "untested": []}), message)

    def pin(self, **kwargs):
        async def go():
            db = str(self.tmp_path / "sessions.db")
            store = Store(db)
            store.start()
            try:
                await store.put("event_push.target_sha", PREVIOUS)
                await store.put("event_push.runtime.workstation", json.dumps(prior_runtime(PREVIOUS)))
            finally:
                store.stop()
            return await event_push_pin._run(db, stage=TARGET, rollback=False,
                gate_evidence=self.tmp_path / "gate.json", url="ws://owned-fixture", **kwargs)
        return asyncio.run(go())


LOCAL_A = {"max_live_seats_per_commissioner": 5}
LOCAL_B = {"max_live_seats_per_commissioner": 6}


def test_tooling_tree_without_the_local_file_uses_the_runtime_settings(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, tooling_local=None, live_local=LOCAL_A)
    assert rig.live_profile["settings_sha256"][LOCAL] is not None  # the runtime has the host-local file
    assert spawn_profiles.resolve_test_profile()["settings_sha256"][LOCAL] is None  # the tooling tree does not
    result = rig.pin(settings_dir=rig.live)
    assert [c["spawned"] for c in rig.canary] == [True], rig.canary
    assert result["test_profile"] == rig.live_profile == rig.canary[0]["snapshot"]
    assert result["status"] == "PASS"


def test_without_the_runtime_settings_the_drift_check_still_refuses_the_tooling_snapshot(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, tooling_local=None, live_local=LOCAL_A)
    with pytest.raises(RuntimeError, match="test profile/settings drift before spawn"):
        rig.pin()
    assert not rig.canary[0]["spawned"] and "test profile/settings drift before spawn" in rig.canary[0]["error"]
    assert rig.canary[0]["snapshot"]["settings_sha256"][LOCAL] is None


def test_a_real_mismatch_with_the_installed_runtime_settings_is_still_refused(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, tooling_local=None, live_local=LOCAL_B)
    installed = settings_tree(tmp_path / "installed", LOCAL_A)  # not what the live daemon loaded
    with pytest.raises(RuntimeError, match="test profile/settings drift before spawn"):
        rig.pin(settings_dir=installed)
    assert not rig.canary[0]["spawned"] and "test profile/settings drift before spawn" in rig.canary[0]["error"]


def test_no_local_file_on_either_side_passes(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, tooling_local=None, live_local=None)
    result = rig.pin(settings_dir=rig.live)
    assert rig.canary[0]["spawned"] and result["test_profile"]["settings_sha256"][LOCAL] is None
    assert result["test_profile"] == rig.live_profile


def test_a_local_file_only_on_the_tooling_side_is_refused(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, tooling_local=LOCAL_A, live_local=None)
    with pytest.raises(RuntimeError, match="test profile/settings drift before spawn"):
        rig.pin(settings_dir=rig.tooling)
    assert not rig.canary[0]["spawned"] and "drift before spawn" in rig.canary[0]["error"]


def test_same_tree_without_a_runtime_directory_still_passes(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, tooling_local=LOCAL_A, live_local=LOCAL_A)
    result = rig.pin()
    assert rig.canary[0]["spawned"] and result["test_profile"] == rig.live_profile


def test_a_missing_runtime_settings_directory_refuses_before_any_stage(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, tooling_local=None, live_local=None)
    with pytest.raises(ValueError, match="settings are missing"):
        rig.pin(settings_dir=tmp_path / "absent")
    assert rig.canary == []

    async def staged():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            return await store.get("event_push.target_sha")
        finally:
            store.stop()
    assert asyncio.run(staged()) == PREVIOUS


def test_the_cli_passes_the_runtime_settings_directory(tmp_path, monkeypatch):
    seen = {}

    async def fake_run(db, **kwargs):
        seen.update(kwargs)
        return {"status": "PASS"}
    monkeypatch.setattr(event_push_pin, "_run", fake_run)
    assert event_push_pin.main(["--db", "x", "--stage", TARGET, "--runtime-settings-dir", str(tmp_path)]) == 0
    assert seen["settings_dir"] == tmp_path
    event_push_pin.main(["--db", "x", "--stage", TARGET])
    assert seen["settings_dir"] is None
