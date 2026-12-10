"""Run the peer probe and cleanup programs on this host against real processes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import gate_peer_route
from gate_queue import PEER_LOCK, _peer_observation, _roots
from machines import _machine_from_dict


HOLD = "hold-" + "f" * 32


def program(source, lock):
    return source.replace(repr(PEER_LOCK), repr(str(lock)))


def run_json(source, lock, *argv):
    result = subprocess.run([sys.executable, "-c", program(source, lock), *argv],
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture
def run(tmp_path):
    env = {**os.environ, "PENTACLE_GATE_WINDOW": HOLD}
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", HOLD],
                             env=env, start_new_session=True)
    yield child
    if child.poll() is None:
        child.kill()
    child.wait()


def test_probe_reports_the_run_its_lock_and_never_itself(tmp_path, run):
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "owner").write_text(HOLD)
    raw = run_json(gate_peer_route.PROBE, lock)
    observation = _peer_observation(raw, socket.gethostname(), time.time())
    assert observation.ok, observation.reason
    assert observation.lock == {"exists": True, "owner": HOLD}
    assert observation.view["logical_cores"] == os.cpu_count()
    mine = [p for p in observation.processes if p["pid"] == run.pid]
    assert mine and mine[0]["pgid"] == run.pid
    if platform.system() == "Linux":
        assert mine[0]["window"] == HOLD
        assert mine[0]["identity"].startswith(raw["boot_id"] + ":")
    assert [root["pid"] for root in _roots(observation.processes, HOLD)] == [run.pid]
    assert HOLD not in gate_peer_route.PROBE


def test_cleanup_kills_a_verified_group_and_removes_only_its_own_lock(tmp_path, run):
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "owner").write_text(HOLD)
    raw = run_json(gate_peer_route.PROBE, lock)
    target = next({"pid": p["pid"], "pgid": p["pgid"], "identity": p["identity"]}
                  for p in raw["processes"] if p["pid"] == run.pid)
    stale = {**target, "identity": "not-this-process"}
    reply = run_json(gate_peer_route.CLEANUP, lock, json.dumps([stale]), "0" * 64, "1")
    assert reply == {"results": {str(run.pid): "identity_mismatch"}, "lock": "kept", "remaining": []}
    assert run.poll() is None
    digest = hashlib.sha256(HOLD.encode()).hexdigest()
    reply = run_json(gate_peer_route.CLEANUP, lock, json.dumps([target]), digest, "1")
    assert reply == {"results": {str(run.pid): "killed"}, "lock": "removed", "remaining": []}
    assert run.wait(timeout=10) == -signal.SIGTERM
    assert not lock.exists()


def test_cleanup_keeps_a_foreign_lock_and_reports_a_gone_target(tmp_path):
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "owner").write_text("someone-else")
    gone = {"pid": 2 ** 22 - 3, "pgid": 2 ** 22 - 3, "identity": "x"}
    reply = run_json(gate_peer_route.CLEANUP, lock, json.dumps([gone]), "0" * 64, "1")
    assert reply == {"results": {str(gone["pid"]): "gone"}, "lock": "kept", "remaining": []}
    assert (lock / "owner").read_text() == "someone-else"


@pytest.mark.parametrize(("owner", "survivor", "release", "expected_lock"), [
    pytest.param(HOLD, False, True, "removed", id="owned-empty"),
    pytest.param(HOLD, True, True, "kept", id="owned-with-carrier"),
    pytest.param("someone-else", False, True, "kept", id="foreign"),
    pytest.param(None, False, True, "kept", id="missing-owner"),
    pytest.param(HOLD, False, False, "kept", id="release-disabled"),
])
def test_cleanup_checks_lock_custody_independently_of_identity_mismatch(tmp_path, owner, survivor, release, expected_lock):
    lock = tmp_path / "lock"
    lock.mkdir()
    if owner is not None:
        (lock / "owner").write_text(owner)
    env = os.environ.copy()
    env.pop("PENTACLE_GATE_WINDOW", None)
    sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
    unrelated = subprocess.Popen(sleep, env=env, start_new_session=True)
    processes = [unrelated]
    try:
        remaining = []
        if survivor:
            carrier = subprocess.Popen([*sleep, HOLD], env=env, start_new_session=True)
            processes.append(carrier)
            remaining.append(carrier.pid)
        stale = {"pid": unrelated.pid, "pgid": unrelated.pid, "identity": "not-this-process"}
        digest = hashlib.sha256(HOLD.encode()).hexdigest()
        reply = run_json(gate_peer_route.CLEANUP, lock, json.dumps([stale]), digest, str(int(release)))
        assert reply == {"results": {str(unrelated.pid): "identity_mismatch"},
                         "lock": expected_lock, "remaining": remaining}
        assert all(process.poll() is None for process in processes)
        assert lock.exists() == (expected_lock == "kept")
        if expected_lock == "kept" and owner is not None:
            assert (lock / "owner").read_text() == owner
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()


def test_gate_runner_configuration_is_remote_only_and_validated():
    base = {"name": "peerbox", "ssh_target": "user@peer"}
    machine = _machine_from_dict({**base, "gate_runner": {"profiles": ["v2-merge-capacity"], "hostname": "PeerBox"}})
    assert (machine.gate_runner_profiles, machine.gate_runner_hostname) == (("v2-merge-capacity",), "PeerBox")
    for bad in ({"profiles": []}, {"profiles": "x"}, {"profiles": ["ok"], "extra": 1}, {"profiles": ["a b"]}, "yes"):
        assert _machine_from_dict({**base, "gate_runner": bad}).gate_runner_profiles == ()
    local = _machine_from_dict({"name": "daemonhost", "gate_runner": {"profiles": ["v2-merge-capacity"]}})
    assert local.gate_runner_profiles == ()


def test_route_uses_a_dedicated_bounded_connection_and_hashes_the_lock_owner():
    calls = []

    async def run_command(host, *argv, timeout, multiplex, checked):
        calls.append((host, argv, timeout, multiplex, checked))
        return 0, json.dumps({"results": {}, "lock": "absent"}), ""

    machine = _machine_from_dict({"name": "peerbox", "ssh_target": "u@p", "gate_runner": {"profiles": ["p"]}})
    hosts = SimpleNamespace(peers={"peerbox": machine}, run_command=run_command)
    route = gate_peer_route.GatePeerRoute(hosts)
    assert route.runner("peerbox") == {"profiles": ["p"]}
    assert route.runner("daemonhost") is None
    asyncio.run(route.observe("peerbox"))
    asyncio.run(route.cleanup("peerbox", HOLD, [{"pid": 1, "pgid": 1, "identity": "i"}], release_lock=False))
    (_, probe, t1, m1, c1), (_, clean, t2, m2, c2) = calls
    assert probe[:2] == ("python3", "-c") and (t1, m1, c1) == (8, False, True)
    assert (t2, m2, c2) == (gate_peer_route.CLEANUP_SECONDS, False, True)
    assert all(HOLD not in arg for arg in (*probe, *clean)) and clean[-1] == "0"


def test_cleanup_keeps_the_lock_while_an_untargeted_carrier_lives(tmp_path, run):
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "owner").write_text(HOLD)
    late = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", HOLD], start_new_session=True)
    try:
        raw = run_json(gate_peer_route.PROBE, lock)
        target = next({"pid": p["pid"], "pgid": p["pgid"], "identity": p["identity"]}
                      for p in raw["processes"] if p["pid"] == run.pid)
        digest = hashlib.sha256(HOLD.encode()).hexdigest()
        reply = run_json(gate_peer_route.CLEANUP, lock, json.dumps([target]), digest, "1")
        assert reply == {"results": {str(run.pid): "killed"}, "lock": "kept", "remaining": [late.pid]}
        assert late.poll() is None and (lock / "owner").read_text() == HOLD
    finally:
        late.kill()
        late.wait()
