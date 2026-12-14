"""Exercise a configured peer runner resource behind the one gate queue.

The local launcher table and the peer's observation are both controlled, so
each assertion pins which host's facts admitted, bound or cleaned up a run.
"""
from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timezone

import pytest

from coordination_holds import Holds
from gate_queue import GateQueue, Process
from outbound_notices import OutboundNoticeQueue
from store import Store


OP = {"operator_authenticated": True, "operator_principal": "operator:test"}
LOCAL = {"peer_loopback": True}
PEER = "peerbox"
PROFILE = "v2-merge-capacity"
PEER_BIND_SECONDS = 180
PEER_GATE = "/opt/fixture/venv/bin/python /tmp/peer-gate-x/repo/services/chat-stream-v2/tools/run_gate.py merge"


class FakePeers:
    """The daemon's peer route: configuration, one observation, one cleanup."""

    def __init__(self, harness):
        self.h = harness
        self.config = {PEER: {"profiles": [PROFILE]}}
        self.hostname = "PeerBox"
        self.boot_id = "boot-1"
        self.load = 2.0
        self.cores = 16
        self.skew = 0
        self.processes = []
        self.lock_owner = None
        self.fail = None
        self.hang = False
        self.observed = 0
        self.signals = []
        self.cleanups = []
        self.signal_fail = False
        self.immortal = set()

    def runner(self, host):
        return self.config.get(host)

    async def observe(self, host):
        assert host == PEER
        self.observed += 1
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail:
            raise self.fail
        return {
            "host": self.hostname, "system": "Linux", "boot_id": self.boot_id,
            "cpu_load_1m": self.load, "logical_cores": self.cores,
            "clock": self.h.at(self.h.now + self.skew), "processes": [dict(p) for p in self.processes],
            "lock": {"exists": self.lock_owner is not None, "owner": self.lock_owner},
        }

    async def cleanup(self, host, hold_id, targets, *, release_lock=True):
        """Verify each target's identity, kill its group, then drop the lock this hold owns."""
        assert host == PEER
        self.cleanups.append(hold_id)
        self.signals.extend((t["pid"], t["pgid"], t["identity"]) for t in targets)
        if self.signal_fail:
            raise OSError("ssh: connect timed out")
        results = {}
        for target in targets:
            live = next((p for p in self.processes if p["pid"] == target["pid"]), None)
            if live is None:
                results[str(target["pid"])] = "gone"
            elif live["identity"] != target["identity"]:
                results[str(target["pid"])] = "identity_mismatch"
            else:
                self.processes = [p for p in self.processes
                                  if p["pgid"] != target["pgid"] or p["pid"] in self.immortal]
                results[str(target["pid"])] = "killed"
        remaining = sorted(p["pid"] for p in self.processes
                           if hold_id in p["command"].split() or p["window"] == hold_id) if release_lock else []
        lock = "absent"
        if self.lock_owner is not None:
            lock = "kept"
            if release_lock and not remaining and self.lock_owner == hold_id:
                self.lock_owner, lock = None, "removed"
        return {"results": results, "lock": lock, "remaining": remaining}

    def run(self, pid, command, *, ppid=1, pgid=None, identity=None, window=None):
        identity = identity or f"boot-1:{pid}0"
        started = identity.rsplit(":", 1)[1]
        self.processes.append({"pid": pid, "ppid": ppid, "pgid": pgid or pid, "stat": "S", "identity": identity,
                               "started": int(started) if started.isdigit() else pid, "command": command,
                               "window": window})


class Harness:
    def __init__(self, store):
        self.store = store
        self.now = datetime(2026, 12, 8, 10, tzinfo=timezone.utc).timestamp()
        self.processes = {}
        self.loads = {}
        self.outbound = OutboundNoticeQueue(store)
        self.holds = Holds(store)
        self.peers = FakePeers(self)
        self.restart()

    def restart(self):
        # Main's queue has no peer seam; omitting it there lets RED reach each behavioural assertion.
        peers = {"peers": self.peers} if "peers" in inspect.signature(GateQueue).parameters else {}
        self.queue = GateQueue(
            self.store, "fixture", host_sample=lambda: self.loads, snapshot=lambda: dict(self.processes),
            clock=lambda: self.now, core_count=lambda: 18, **peers,
        )

    def at(self, value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")

    def sample(self):
        self.loads["fixture"] = {"cpu_load_1m": 5, "sampled_at": self.at(self.now)}

    def advance(self, seconds):
        self.now += seconds
        self.sample()

    def process(self, pid, command="/bin/python3 -I /bin/agent-orch gate run -- sleep 20"):
        self.processes[pid] = Process(pid, 1, f"birth-{pid}", "S", command)

    async def call(self, action, args=None, auth=OP):
        return await self.queue.request(
            action, args or {}, auth, identity=self.holds._identity,
            front_desk=lambda conn: {"stream_id": "fixture:desk", "generation": "desk-generation"}, outbound=self.outbound,
        )

    async def ask(self, pid, **fields):
        self.process(pid)
        args = {"pid": pid, "process_start": f"birth-{pid}", "spec": f"spec-{pid}",
                "commit": "a" * 40, "expect_seconds": 30, "max_seconds": 8400, **fields}
        reply = await self.call("ask", args, self.worker)
        return {key: reply[key] for key in ("id", "secret")}

    async def peer_ask(self, pid, **fields):
        return await self.ask(pid, run_host=PEER, profile=PROFILE, **fields)

    async def poll(self, request):
        reply = await self.call("poll", request, LOCAL)
        await self.drain()
        return reply

    async def release(self, request, code=0):
        assert (await self.call("release", {**request, "exit_code": code}, LOCAL))["released"]
        await self.drain()

    async def drain(self):
        if hasattr(self.queue, "drain"):
            await self.queue.drain()

    async def sql(self, query, args=()):
        return await self.store.submit(lambda conn: [dict(row) for row in conn.execute(query, args)])

    async def row(self, request):
        return (await self.sql("SELECT * FROM gate_requests WHERE id=?", (request["id"],)))[0]


def run(tmp_path, scenario):
    async def go():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            h = Harness(store)
            seat = await store.open_session("fixture", "worker", provider="claude")
            h.worker = {**LOCAL, "token_verified": True, "stream_id": "fixture:worker",
                        "session_generation": seat["session_generation"]}
            h.sample()
            await scenario(h)
        finally:
            assert store.stop()
    asyncio.run(go())


async def refused(coro):
    with pytest.raises(ValueError) as exc:
        await coro
    return str(exc.value).split(":", 1)[0]


def test_run_host_selects_only_a_configured_peer_with_a_listed_profile(tmp_path):
    async def scenario(h):
        assert await refused(h.ask(101, run_host="elsewhere", profile=PROFILE)) == "gate_host_unsupported"
        assert await refused(h.ask(102, run_host=PEER)) == "gate_profile_ineligible"
        assert await refused(h.ask(103, run_host=PEER, profile="darwin-only")) == "gate_profile_ineligible"
        local = await h.ask(104, run_host="fixture")
        peer = await h.peer_ask(105)
        assert (await h.row(local))["resource"] == "gate-runner:fixture"
        row = await h.row(peer)
        assert (row["resource"], row["run_host"], row["profile"]) == (f"gate-runner:{PEER}", PEER, PROFILE)
        h.peers.config = {}
        assert await refused(h.peer_ask(106)) == "gate_host_unsupported"
    run(tmp_path, scenario)


def test_local_and_peer_resources_lease_concurrently_with_their_own_rules(tmp_path):
    async def scenario(h):
        await h.call("quiet_add", {"daily": "09:55-11:00", "reason": "local only"})
        local = await h.ask(101)
        peer = await h.peer_ask(102)
        assert (await h.poll(local))["reason"] == "quiet_window"
        grant = await h.poll(peer)
        assert grant["state"] == "granted"
        assert h.peers.observed == 1
        await h.call("quiet_add", {"daily": "09:55-11:00", "reason": "peer too", "host": PEER})
        second = await h.peer_ask(103)
        assert (await h.poll(second))["reason"] == "runner_busy"
        await h.call("approve", {"id": local["id"], "check": "quiet_window", "reason": "slice"})
        assert (await h.poll(local))["state"] == "granted"
        running = await h.sql("SELECT resource FROM gate_requests WHERE state='running' ORDER BY resource")
        assert [r["resource"] for r in running] == ["gate-runner:fixture", f"gate-runner:{PEER}"]
        local_status = await h.call("status")
        peer_status = await h.call("status", {"host": PEER})
        assert local_status["resource"] == "gate-runner:fixture"
        assert [w["reason"] for w in local_status["quiet_windows"]] == ["local only"]
        assert peer_status["resource"] == f"gate-runner:{PEER}"
        assert [w["reason"] for w in peer_status["quiet_windows"]] == ["peer too"]
        assert peer_status["lease"]["id"] == peer["id"]
        assert [item["id"] for item in peer_status["queue"]] == [second["id"]]
        assert (peer_status["host_load"]["host"], peer_status["host_load"]["source"]) == ("PeerBox", "peer")
    run(tmp_path, scenario)


@pytest.mark.parametrize("change,check,unavailable", [
    (lambda p: setattr(p, "fail", OSError("ssh: connection refused")), "host_load", True),
    (lambda p: setattr(p, "fail", asyncio.TimeoutError()), "host_load", True),
    (lambda p: setattr(p, "hostname", "OtherBox"), "host_load", True),
    (lambda p: setattr(p, "skew", -91), "host_load", True),
    (lambda p: setattr(p, "cores", None), "host_load", True),
    (lambda p: setattr(p, "load", 16.5), "host_load", False),
    (lambda p: p.run(900, PEER_GATE), "runner_process", False),
])
def test_peer_admission_reads_one_fresh_peer_observation_and_fails_closed(tmp_path, change, check, unavailable):
    async def scenario(h):
        h.process(800, "python3 services/chat-stream-v2/tools/run_gate.py merge")  # local only
        request = await h.peer_ask(101)
        change(h.peers)
        reply = await h.poll(request)
        assert (reply["state"], reply["reason"]) == ("waiting", check)
        assert (reply["facts"].get("source") == "unavailable") == unavailable
        assert h.peers.observed == 1
        assert (await h.row(request))["state"] == "waiting"
    run(tmp_path, scenario)


def test_peer_grant_records_the_observation_and_ignores_local_load_and_processes(tmp_path):
    async def scenario(h):
        h.loads["fixture"] = {"cpu_load_1m": 99, "sampled_at": h.at(h.now)}
        h.process(800, "python3 services/chat-stream-v2/tools/run_gate.py merge")
        request = await h.peer_ask(101)
        assert (await h.poll(request))["state"] == "granted"
        sample = (await h.call("status", {"id": request["id"]}))["request"]["load_sample"]
        assert (sample["host"], sample["boot_id"], sample["cpu_load_1m"], sample["logical_cores"]) == (
            "PeerBox", "boot-1", 2.0, 16)
        assert "processes" not in sample
        assert datetime.fromisoformat(sample["observed_at"].replace("Z", "+00:00")).timestamp() == h.now
    run(tmp_path, scenario)


def test_peer_execution_binds_by_hold_id_and_kills_duplicates(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> /venv url {'a' * 40} merge 2 {hold} 1024", identity="boot-1:777")
        h.peers.run(901, PEER_GATE, ppid=900, pgid=900, identity="boot-1:778")
        h.peers.run(950, f"python3 -c <peer> /venv url {'a' * 40} merge 2 {hold} 1024", identity="boot-1:999")
        h.peers.run(960, "python3 -c <peer> unrelated-run 1024")
        h.advance(20)
        assert (await h.poll(request))["state"] == "granted"
        record = (await h.call("status", {"id": request["id"]}))["request"]
        assert record["peer_process"]["pid"] == 900
        assert record["peer_process"]["identity"] == "boot-1:777"
        assert [d["pid"] for d in record["peer_duplicates"]] == [950]
        assert h.peers.signals == [(950, 950, "boot-1:999")]
        assert {p["pid"] for p in h.peers.processes} == {900, 901, 960}
        h.advance(20)
        await h.poll(request)
        assert h.peers.signals == [(950, 950, "boot-1:999")]
    run(tmp_path, scenario)


def test_unbound_peer_grant_ends_and_a_boot_change_ends_peer_lost(tmp_path):
    async def scenario(h):
        unbound = await h.peer_ask(101)
        await h.poll(unbound)
        h.advance(PEER_BIND_SECONDS - 1)
        assert (await h.poll(unbound))["state"] == "granted"
        h.advance(2)
        assert (await h.poll(unbound))["state"] == "cancelled"
        assert (await h.row(unbound))["end_cause"] == "peer_unbound"
        await h.release(unbound, 125)

        lost = await h.peer_ask(102)
        hold = (await h.poll(lost))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}")
        h.advance(20)
        await h.poll(lost)
        h.peers.boot_id = "boot-2"
        h.peers.processes = []
        h.advance(20)
        assert (await h.poll(lost))["state"] == "cancelled"
        assert (await h.row(lost))["end_cause"] == "peer_lost"
    run(tmp_path, scenario)


@pytest.mark.parametrize("ending", ["cancel", "launcher_exit", "expired", "restart_then_poll"])
def test_every_peer_end_kills_the_bound_group_after_identity_check(tmp_path, ending):
    async def scenario(h):
        request = await h.peer_ask(101, max_seconds=60)
        waiting = await h.peer_ask(102)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.run(901, PEER_GATE, ppid=900, pgid=900)
        h.advance(20)
        await h.poll(request)
        if ending == "cancel":
            await h.call("cancel", {"id": request["id"], "reason": "operator"})
            assert (await h.poll(request))["state"] == "cancelled"
            await h.release(request, 125)
        elif ending == "launcher_exit":
            del h.processes[101]
            await h.poll(waiting)
        elif ending == "expired":
            h.advance(60 + 121)
            await h.poll(waiting)
        else:
            del h.processes[101]
            h.restart()
            await h.poll(waiting)
        row = await h.row(request)
        assert row["state"] == "ended"
        assert h.peers.signals == [(900, 900, "boot-1:777")]
        cleanup = (await h.call("status", {"id": request["id"]}))["request"]["peer_cleanup"]
        assert cleanup["state"] == "done"
        assert not any(p["pgid"] == 900 for p in h.peers.processes)
    run(tmp_path, scenario)


def test_mismatched_identity_is_never_signalled_and_pending_cleanup_keeps_admission_closed(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        waiting = await h.peer_ask(102)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.run(901, PEER_GATE, ppid=900, pgid=900)
        h.advance(20)
        await h.poll(request)
        h.peers.signal_fail = True
        del h.processes[101]
        assert (await h.poll(waiting))["reason"] == "runner_process"
        assert (await h.call("status", {"id": request["id"]}))["request"]["peer_cleanup"]["state"] == "pending"
        h.peers.signal_fail = False
        h.advance(20)
        assert (await h.poll(waiting))["reason"] == "runner_process"  # cleanup ran after this decision
        assert (await h.call("status", {"id": request["id"]}))["request"]["peer_cleanup"]["state"] == "done"
        h.advance(20)
        hold = (await h.poll(waiting))["hold_id"]
        h.peers.run(910, f"python3 -c <peer> {hold}", identity="boot-1:888")
        h.advance(20)
        await h.poll(waiting)
        # The pid is reused by an unrelated process before the end.
        h.peers.processes.clear()
        h.peers.run(910, "/fixture/unrelated-process", identity="boot-1:reused")
        await h.release(waiting, 0)
        cleanup = (await h.call("status", {"id": waiting["id"]}))["request"]["peer_cleanup"]
        assert cleanup["state"] == "identity_mismatch"
        assert any(p["pid"] == 910 for p in h.peers.processes)
    run(tmp_path, scenario)


@pytest.mark.parametrize("surviving_carrier", [False, True])
def test_ending_hold_releases_only_its_owned_lock_after_identity_mismatch(tmp_path, surviving_carrier):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        h.peers.lock_owner = hold
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.advance(20)
        await h.poll(request)
        assert (await h.call("status", {"id": request["id"]}))["request"]["peer_process"]["identity"] == "boot-1:777"

        h.peers.processes.clear()
        h.peers.run(900, "/fixture/unrelated-process", identity="boot-1:reused")
        unrelated = h.peers.processes[0].copy()
        if surviving_carrier:
            h.peers.run(930, "/fixture/surviving-carrier", window=hold)
            h.peers.immortal.add(930)
        await h.release(request, 0)

        record = (await h.call("status", {"id": request["id"]}))["request"]
        assert record["state"] == "ended"
        cleanup = record["peer_cleanup"]
        assert cleanup["results"]["900"] == "identity_mismatch"
        if surviving_carrier:
            assert (cleanup["state"], cleanup["reason"], cleanup["remaining"]) == ("pending", "carrier_remaining", [930])
            assert cleanup["lock"] == "kept" and h.peers.lock_owner == hold
            h.peers.processes = [unrelated]
            h.advance(30)
            await h.queue.reconcile()
            cleanup = (await h.call("status", {"id": request["id"]}))["request"]["peer_cleanup"]

        assert (cleanup["state"], cleanup["lock"]) == ("identity_mismatch", "removed")
        assert h.peers.lock_owner is None and h.peers.processes == [unrelated]
        assert request["id"] not in (await h.call("status", {"host": PEER}))["pending_cleanup"]
        assert (await h.poll(await h.peer_ask(102)))["state"] == "granted"
    run(tmp_path, scenario)


def test_status_by_id_returns_the_terminal_fd_record(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.advance(20)
        await h.poll(request)
        h.peers.processes = []
        h.advance(20)
        await h.release(request, 0)
        record = (await h.call("status", {"id": request["id"]}, h.worker))["request"]
        for key, value in {
            "resource": f"gate-runner:{PEER}", "run_host": PEER, "profile": PROFILE, "hold_id": hold,
            "state": "ended", "end_cause": "command_exit", "exit_code": 0, "commit": "a" * 40,
        }.items():
            assert record[key] == value
        assert record["peer_process"]["identity"] == "boot-1:777"
        assert record["peer_cleanup"]["state"] == "not_running"
        assert record["load_sample"]["host"] == "PeerBox"
        assert "secret_hash" not in record
    run(tmp_path, scenario)


def test_local_rows_never_touch_the_peer_route(tmp_path):
    async def scenario(h):
        request = await h.ask(101)
        assert (await h.poll(request))["state"] == "granted"
        await h.release(request)
        status = await h.call("status")
        assert status["resource"] == "gate-runner:fixture"
        assert h.peers.observed == 0 and h.peers.signals == []
        record = (await h.row(request))
        assert record["run_host"] is None and record["peer_process"] is None
    run(tmp_path, scenario)


def test_reconcile_ends_and_cleans_a_dead_launchers_row_without_any_poller(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.run(930, "/usr/bin/tmux -L gate new-session -d", identity="boot-1:800", window=hold)
        h.peers.lock_owner = hold
        h.advance(20)
        await h.poll(request)
        del h.processes[101]
        h.restart()
        h.advance(30)
        await h.queue.reconcile()
        row = await h.row(request)
        assert (row["state"], row["end_cause"]) == ("ended", "process_exit")
        assert sorted(h.peers.signals) == [(900, 900, "boot-1:777"), (930, 930, "boot-1:800")]
        assert h.peers.processes == [] and h.peers.lock_owner is None
        record = (await h.call("status", {"id": request["id"]}))["request"]
        assert record["peer_cleanup"]["state"] == "done"
    run(tmp_path, scenario)


def test_cleanup_is_durable_from_the_ending_transaction_and_catches_an_unbound_run(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        # The run started but no poll observed it before the launcher released.
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.signal_fail = True
        await h.release(request, 255)
        record = (await h.call("status", {"id": request["id"]}))["request"]
        assert record["peer_process"] is None
        assert record["peer_cleanup"]["state"] == "pending"
        h.peers.signal_fail = False
        h.restart()
        await h.queue.reconcile()
        record = (await h.call("status", {"id": request["id"]}))["request"]
        assert record["peer_cleanup"]["state"] == "done"
        assert h.peers.processes == []
    run(tmp_path, scenario)


def test_cancelled_run_clears_its_lock_so_the_next_peer_run_is_admitted(tmp_path):
    async def scenario(h):
        first = await h.peer_ask(101)
        second = await h.peer_ask(102)
        hold = (await h.poll(first))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.run(901, PEER_GATE, ppid=900, pgid=900)
        h.peers.lock_owner = hold
        h.advance(20)
        await h.poll(first)
        await h.call("cancel", {"id": first["id"], "reason": "operator"})
        await h.poll(first)
        await h.release(first, 125)
        assert h.peers.lock_owner is None
        assert (await h.poll(second))["state"] == "granted"
        status = await h.call("status", {"host": PEER})
        assert status["lock"] == {"exists": False, "owner": None}
    run(tmp_path, scenario)


def test_a_stale_foreign_lock_is_reported_but_does_not_fail_admission(tmp_path):
    async def scenario(h):
        h.peers.lock_owner = "0123abcd"
        request = await h.peer_ask(101)
        assert (await h.poll(request))["state"] == "granted"
        assert (await h.call("status", {"host": PEER}))["lock"]["owner"] == "0123abcd"
    run(tmp_path, scenario)


def test_a_hung_peer_observation_does_not_delay_a_local_poll(tmp_path):
    async def scenario(h):
        peer = await h.peer_ask(101)
        local = await h.ask(102)
        h.peers.hang = True
        stuck = asyncio.create_task(h.poll(peer))
        await asyncio.sleep(0.05)
        reply = await asyncio.wait_for(h.poll(local), timeout=2)
        assert reply["state"] == "granted"
        stuck.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stuck
    run(tmp_path, scenario)


def test_approve_cannot_override_an_unavailable_peer_observation(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        h.peers.hostname = "OtherBox"
        for check in ("host_load", "runner_process"):
            await h.call("approve", {"id": request["id"], "check": check, "reason": "try"})
        reply = await h.poll(request)
        assert reply["state"] == "waiting" and reply["facts"]["source"] == "unavailable"
        h.peers.hostname = "PeerBox"
        h.peers.load = 99
        assert (await h.poll(request))["state"] == "granted"
    run(tmp_path, scenario)


def test_one_launcher_cannot_queue_on_two_runners_and_peer_windows_are_removed_by_id(tmp_path):
    async def scenario(h):
        await h.ask(101)
        args = {"pid": 101, "process_start": "birth-101", "spec": "s", "commit": "a" * 40,
                "expect_seconds": 30, "run_host": PEER, "profile": PROFILE}
        assert await refused(h.call("ask", args, h.worker)) == "gate_launcher_already_queued"
        window = await h.call("quiet_add", {"daily": "01:00-02:00", "reason": "peer", "host": PEER})
        assert (await h.call("quiet_remove", {"id": window["id"]}))["removed"]
    run(tmp_path, scenario)


def test_quiet_claim_owner_is_refused_on_a_peer_runner_before_any_row(tmp_path):
    async def scenario(h):
        owner = h.worker["stream_id"]
        claim = {"daily": "01:00-02:00", "reason": "restart", "owner": owner}
        assert await refused(h.call("quiet_add", {**claim, "host": PEER})) == "gate_quiet_owner_peer"
        assert await h.sql("SELECT id FROM gate_quiet_windows") == []
        assert await h.sql("SELECT id FROM gate_quiet_claim_owners") == []

        local = await h.call("quiet_add", {**claim, "host": "fixture"})
        assert local["owner_stream"] == owner
        peer = await h.call("quiet_add", {"daily": "01:00-02:00", "reason": "peer", "host": PEER})
        assert await refused(h.call("quiet_remove", {"id": peer["id"]}, h.worker)) == "gate_unauthorized"
        assert (await h.call("quiet_remove", {"id": local["id"]}, h.worker))["removed"]
        assert (await h.call("quiet_remove", {"id": peer["id"]}))["removed"]
        assert await h.sql("SELECT id FROM gate_quiet_windows") == []
        assert await h.sql("SELECT id FROM gate_quiet_claim_owners") == []
    run(tmp_path, scenario)


def test_hostname_override_matches_a_differently_named_peer(tmp_path):
    async def scenario(h):
        h.peers.config = {PEER: {"profiles": [PROFILE], "hostname": "PeerBox.local"}}
        h.peers.hostname = "PeerBox.local"
        request = await h.peer_ask(101)
        assert (await h.poll(request))["state"] == "granted"
    run(tmp_path, scenario)


def test_a_wrong_secret_is_refused_before_any_peer_observation(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        for action in ("poll", "release"):
            fields = {"id": request["id"], "secret": "wrong", **({"exit_code": 0} if action == "release" else {})}
            assert await refused(h.call(action, fields, LOCAL)) == "gate_request_unauthorized"
        assert h.peers.observed == 0
    run(tmp_path, scenario)


def test_a_surviving_carrier_keeps_the_lock_and_cleanup_pending_until_it_is_gone(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.run(901, "stuck child", ppid=900, pgid=900, window=hold)
        h.peers.immortal.add(901)
        h.peers.lock_owner = hold
        h.advance(20)
        await h.poll(request)
        await h.release(request, 0)
        cleanup = (await h.call("status", {"id": request["id"]}))["request"]["peer_cleanup"]
        assert (cleanup["state"], cleanup["reason"], cleanup["remaining"]) == ("pending", "carrier_remaining", [901])
        assert h.peers.lock_owner == hold
        h.peers.immortal.clear()
        await h.queue.reconcile()
        cleanup = (await h.call("status", {"id": request["id"]}))["request"]["peer_cleanup"]
        assert cleanup["state"] == "done" and h.peers.lock_owner is None and h.peers.processes == []
        # The leader was already gone, so the surviving carrier itself was signalled.
        assert h.peers.signals[-1] == (901, 900, "boot-1:9010")
    run(tmp_path, scenario)


def test_an_env_only_carrier_mid_run_is_neither_bound_nor_a_duplicate(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.run(930, "/usr/bin/tmux -L gate new-session -d", identity="boot-1:800", window=hold)
        for _ in range(2):
            h.advance(20)
            assert (await h.poll(request))["state"] == "granted"
        record = (await h.call("status", {"id": request["id"]}))["request"]
        assert record["peer_process"]["pid"] == 900 and record["peer_duplicates"] is None
        assert h.peers.signals == [] and any(p["pid"] == 930 for p in h.peers.processes)
    run(tmp_path, scenario)


def test_a_duplicate_in_the_bound_group_is_never_signalled(tmp_path):
    async def scenario(h):
        request = await h.peer_ask(101)
        hold = (await h.poll(request))["hold_id"]
        h.peers.run(900, f"python3 -c <peer> {hold}", identity="boot-1:777")
        h.peers.run(950, f"bash retry {hold}", ppid=1, pgid=900, identity="boot-1:999")
        h.advance(20)
        await h.poll(request)
        record = (await h.call("status", {"id": request["id"]}))["request"]
        assert [(d["pid"], d["state"]) for d in record["peer_duplicates"]] == [(950, "shares_bound_group")]
        assert h.peers.signals == []
    run(tmp_path, scenario)


def test_the_additive_schema_upgrades_a_populated_table_and_is_idempotent():
    import sqlite3
    from gate_queue import initialize
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    # gate_requests exactly as main created it before peer runners.
    conn.execute("""CREATE TABLE gate_requests (
        id TEXT PRIMARY KEY, resource TEXT NOT NULL, owner_stream TEXT NOT NULL,
        spec TEXT NOT NULL, commit_sha TEXT NOT NULL, launcher_pid INTEGER NOT NULL,
        process_start TEXT NOT NULL, secret_hash TEXT NOT NULL,
        expect_seconds INTEGER NOT NULL, max_seconds INTEGER NOT NULL,
        position INTEGER NOT NULL, asked_at REAL NOT NULL, last_poll REAL NOT NULL,
        state TEXT NOT NULL DEFAULT 'waiting', hold_id TEXT, started_at REAL,
        ended_at REAL, end_cause TEXT, actual_seconds REAL, exit_code INTEGER,
        held_reason TEXT, held_until REAL, cancel_reason TEXT,
        approvals TEXT NOT NULL DEFAULT '{}', failures TEXT NOT NULL DEFAULT '{}',
        notices TEXT NOT NULL DEFAULT '[]', load_sample TEXT)""")
    conn.execute("""INSERT INTO gate_requests (id, resource, owner_stream, spec, commit_sha, launcher_pid,
        process_start, secret_hash, expect_seconds, max_seconds, position, asked_at, last_poll)
        VALUES ('gate-old', 'gate-runner:fixture', 'fixture:worker', 's', 'c', 1, 'p', 'h', 1, 2, 1, 0, 0)""")
    initialize(conn)
    initialize(conn)
    row = dict(conn.execute("SELECT * FROM gate_requests").fetchone())
    assert row["id"] == "gate-old" and row["resource"] == "gate-runner:fixture"
    assert all(row[column] is None for column in ("run_host", "profile", "peer_process", "peer_duplicates", "peer_cleanup"))
