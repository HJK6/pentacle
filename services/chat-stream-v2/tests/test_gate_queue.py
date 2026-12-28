"""Exercise gate admission with the real writer and a controlled process table."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from dataclasses import replace

import pytest

from coordination_holds import Holds
from gate_queue import GateQueue, Process
from outbound_notices import OutboundNoticeQueue
from sessions import VerbError
from store import Store


OP = {"operator_authenticated": True, "operator_principal": "operator:test"}
LOCAL = {"peer_loopback": True}
RESOURCE = "gate-runner:fixture"

# The gate command and release command come from docs/internal/live_codex_smoke.md and
# docs/plain_daemon_release.md. The soak command is the launch agent's argv in
# deploy/com.pentacle.nightly-soak.plist. The coordinated helper path is pinned
# by deploy/coordinated_runtime.py and the reserved-process contract.
RESERVED = (
    # Recorded from the process table of the gate host on 2026-12-08, running C4's merge gate.
    ("/opt/homebrew/Cellar/python@3.13/3.13.15/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/"
     "Contents/MacOS/Python /opt/fixture/repos/c4/services/chat-stream-v2/tools/run_gate.py merge "
     "--evidence-dir /opt/fixture/evidence/gate --basetemp /private/tmp/ge-501/57a81dc0/b "
     "--unit-workers 4 --deadline-seconds 10515 --deadline-reserve-seconds 60", "run_gate.py merge"),
    ("python3 services/chat-stream-v2/tools/run_gate.py merge", "run_gate.py merge"),
    ("python3 services/chat-stream-v2/tools/run_gate.py unit", "run_gate.py unit"),
    ("python3 services/chat-stream-v2/tools/run_gate.py --changed-tests --evidence-dir /tmp/gate merge",
     "run_gate.py merge"),
    ("python3 services/chat-stream-v2/tools/run_gate.py soak", "run_gate.py soak"),
    ("/bin/zsh /opt/fixture/.pentacle/nightly-soak/run-nightly-soak.sh", "run-nightly-soak.sh"),
    ("/bin/zsh services/chat-stream-v2/deploy/plain_release.sh " + "a" * 40, "plain_release.sh"),
    ("python3 services/chat-stream-v2/deploy/coordinated.py", "deploy/coordinated.py"),
)


class Harness:
    def __init__(self, store):
        self.store = store
        self.now = datetime(2026, 12, 8, 10, tzinfo=timezone.utc).timestamp()
        self.processes = {}
        self.fail_snapshot = False
        self.loads = {}
        self.bound = "fixture:desk"
        self.outbound = OutboundNoticeQueue(store)
        self.holds = Holds(store)
        self.restart()

    def restart(self):
        self.queue = GateQueue(
            self.store, "fixture", host_sample=lambda: self.loads,
            snapshot=self.snapshot, clock=lambda: self.now, core_count=lambda: 18,
        )

    def snapshot(self):
        if self.fail_snapshot:
            raise subprocess.TimeoutExpired("ps", 5)
        return dict(self.processes)

    def sample(self, value=5, *, age=0, host="fixture"):
        self.loads[host] = {"cpu_load_1m": value, "sampled_at": self.at(self.now - age)}

    def at(self, value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")

    def advance(self, seconds, *, sample=True):
        self.now += seconds
        if sample:
            self.sample()

    def process(self, pid, command="/bin/python3 -I /bin/agent-orch gate run -- sleep 20", *, ppid=1, stat="S"):
        self.processes[pid] = Process(pid, ppid, f"birth-{pid}", stat, command)

    async def call(self, action, args=None, auth=OP):
        return await self.queue.request(
            action, args or {}, auth, identity=self.holds._identity,
            front_desk=lambda conn: {"stream_id": self.bound, "generation": "desk-generation"}, outbound=self.outbound,
        )

    async def ask(self, pid, *, auth=None, **fields):
        if pid not in self.processes:
            self.process(pid)
        args = {"pid": pid, "process_start": self.processes[pid].start, "spec": f"spec-{pid}",
                "commit": "a" * 40, "expect_seconds": 30, "max_seconds": 8400, **fields}
        reply = await self.call("ask", args, self.worker if auth is None else auth)
        return {key: reply[key] for key in ("id", "secret")}

    async def poll(self, request):
        reply = await self.call("poll", request, LOCAL)
        await self.assert_runner()
        return reply

    async def release(self, request, code=0):
        reply = await self.call("release", {**request, "exit_code": code}, LOCAL)
        assert reply["released"]

    async def control(self, action, request=None, **fields):
        return await self.call(action, {**({"id": request["id"]} if request else {}), **fields})

    async def sql(self, query, args=()):
        return await self.store.submit(lambda conn: [dict(row) for row in conn.execute(query, args)])

    async def row(self, request):
        return (await self.sql("SELECT * FROM gate_requests WHERE id=?", (request["id"],)))[0]

    async def notices(self):
        return await self.sql("SELECT * FROM v2_outbound_notices ORDER BY dedupe_key")

    async def live_holds(self):
        return [row for row in await self.sql("SELECT * FROM holds WHERE resource=?", (RESOURCE,))
                if row["released_at"] is None
                and datetime.fromisoformat(row["expires_at"]).timestamp() > self.now]

    async def assert_runner(self):
        running = await self.sql("SELECT * FROM gate_requests WHERE state='running'")
        live = await self.live_holds()
        assert len(running) <= 1 and len(live) <= 1
        if running and not self.fail_snapshot:
            assert live[0]["id"] == running[0]["hold_id"]
            assert live[0]["owner_stream"] == running[0]["owner_stream"]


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


@pytest.mark.parametrize("code", [0, 17])
def test_fifo_release_and_replay(tmp_path, code):
    async def scenario(h):
        a = await h.ask(101, auth={**h.worker, **OP})
        b, c = [await h.ask(pid) for pid in (102, 103)]
        late, early = await asyncio.gather(h.poll(b), h.poll(a))
        assert late["state"] == "waiting"
        assert early["state"] == "granted"
        assert (await h.live_holds())[0]["id"] == early["hold_id"]
        h.advance(21)
        await h.release(a, code)
        row = await h.row(a)
        assert (row["exit_code"], row["expect_seconds"], row["actual_seconds"]) == (code, 30, 21)
        assert (await h.poll(c))["position"] == 2
        next_grant = await h.poll(b)
        assert next_grant["state"] == "granted"
        await h.release(a, 99)
        assert (await h.row(a))["exit_code"] == code
        assert (await h.live_holds())[0]["id"] == next_grant["hold_id"]
        await h.release(b)
        assert (await h.poll(c))["state"] == "granted"
    run(tmp_path, scenario)


@pytest.mark.parametrize("command,reserved", [
    ("/bin/sleep 20", False), (RESERVED[0][0], True),
])
def test_dead_launcher_status_is_read_only_and_orphan_gate_blocks(tmp_path, command, reserved):
    async def scenario(h):
        a, b = [await h.ask(pid) for pid in (101, 102)]
        await h.poll(a)
        del h.processes[101]
        h.process(107, command)
        before = await h.row(a)
        status = await h.call("status", auth=h.worker)
        assert status["lease"] is None and status["would_end"][0]["end_cause"] == "process_exit"
        assert await h.row(a) == before
        assert len(await h.live_holds()) == 1
        next_grant = await h.poll(b)
        if reserved:
            assert next_grant["reason"] == "runner_process"
            assert next_grant["facts"]["pid"] == 107
            del h.processes[107]
            next_grant = await h.poll(b)
        assert next_grant["state"] == "granted"
        assert (await h.row(a))["end_cause"] == "process_exit"
        assert (await h.sql("SELECT release_cause FROM holds WHERE id=?", (before["hold_id"],))) == [
            {"release_cause": "process_exit"},
        ]
        await h.release(a, 14)
        assert (await h.row(a))["exit_code"] == 14
        assert (await h.live_holds())[0]["id"] == next_grant["hold_id"]
    run(tmp_path, scenario)


def test_lease_expiry_and_failed_snapshot(tmp_path):
    async def scenario(h):
        a, b = [await h.ask(pid, max_seconds=30) for pid in (101, 102)]
        grant = await h.poll(a)
        assert datetime.fromisoformat(grant["expires_at"]).timestamp() - h.now == 150
        h.advance(151)
        h.fail_snapshot = True
        assert (await h.poll(b))["reason"] == "process_snapshot_unavailable"
        assert (await h.row(b))["last_poll"] == h.now
        assert (await h.row(a))["state"] == "running"
        h.fail_snapshot = False
        assert (await h.poll(b))["state"] == "granted"
        assert (await h.poll(a))["state"] == "cancelled"
        assert (await h.row(a))["end_cause"] == "expired"
    run(tmp_path, scenario)


def test_move_timed_and_manual_holds(tmp_path):
    async def scenario(h):
        a, b, c, d = [await h.ask(pid) for pid in (101, 102, 103, 104)]
        await h.control("move", d, before=b["id"])
        await h.control("move", c, first=True)
        assert [row["id"] for row in (await h.call("status"))["queue"]] == [
            row["id"] for row in (c, a, d, b)
        ]
        await h.control("hold", c, reason="defer")
        await h.control("hold", a, reason="defer temporarily", until=h.at(h.now + 15))
        assert (await h.poll(c))["reason"] == "held"
        assert (await h.poll(d))["state"] == "granted"
        await h.release(d)
        h.advance(15)
        assert (await h.poll(a))["state"] == "granted"
        await h.release(a)
        await h.control("resume", c)
        assert (await h.poll(c))["state"] == "granted"
        await h.release(c)
        assert (await h.poll(b))["state"] == "granted"
    run(tmp_path, scenario)


def test_explicit_cancel_maintains_lease_until_child_stops(tmp_path):
    async def scenario(h):
        a, b, c = [await h.ask(pid) for pid in (101, 102, 103)]
        await h.control("cancel", b, reason="waiting cancellation")
        assert (await h.poll(b))["state"] == "cancelled"
        assert (await h.row(b))["actual_seconds"] == 0
        await h.poll(a)
        await h.control("cancel", a, reason="running cancellation")
        assert (await h.poll(a))["state"] == "cancelled"
        assert (await h.poll(c))["reason"] == "runner_busy"
        await h.release(a, 125)
        assert (await h.row(a))["end_cause"] == "cancelled"
        assert (await h.poll(c))["state"] == "granted"
    run(tmp_path, scenario)


@pytest.mark.parametrize("force,cause", [(False, "released"), (True, "forced")])
def test_existing_hold_release_ends_request(tmp_path, force, cause):
    async def scenario(h):
        # Holds' clock is real: align the queue fixture clock with it.
        h.now = datetime.now(timezone.utc).timestamp()
        h.sample()
        a, b = [await h.ask(pid) for pid in (101, 102)]
        hold = (await h.poll(a))["hold_id"]
        actor = OP if force else h.worker
        await h.holds.request("release", {"hold_id": hold, "force": force}, actor)
        assert (await h.poll(a))["state"] == "cancelled"
        assert (await h.row(a))["end_cause"] == cause
        assert (await h.poll(b))["state"] == "granted"
    run(tmp_path, scenario)


def test_authorization_status_and_argument_fields(tmp_path):
    async def scenario(h):
        a = await h.ask(101)
        h.process(102)
        h.process(103, "/bin/sleep 30")
        checks = [
            (102, {"auth": h.worker | {"peer_loopback": False}}, "gate_host_unsupported"),
            (102, {"process_start": "reused"}, "gate_host_unsupported"),
            (103, {}, "gate_host_unsupported"),
            (102, {"max_seconds": 14401}, "gate_max_too_long"),
            (102, {"expect_seconds": 0}, "gate_expect_invalid"),
            (102, {"expect_seconds": 14401}, "gate_expect_invalid"),
            (102, {"expect_seconds": None}, "gate_expect_invalid"),
            (102, {"quiet_window": "skip"}, "gate_arguments_invalid"),
            (102, {"auth": OP | LOCAL}, "gate_unauthorized"),
        ]
        for pid, args, error in checks:
            with pytest.raises(ValueError, match=error):
                await h.ask(pid, **args)
        with pytest.raises(ValueError, match="gate_request_unauthorized"):
            await h.call("poll", {**a, "secret": "wrong"}, LOCAL)
        for verb in ("move", "hold", "resume", "approve", "quiet_add", "quiet_remove"):
            with pytest.raises(ValueError, match="gate_unauthorized"):
                await h.call(verb, {"id": a["id"]} if verb != "quiet_add" else {}, h.worker)
        with pytest.raises(ValueError, match="gate_unauthorized"):
            await h.call("status", auth={})
        before = await h.row(a)
        assert (await h.call("status", auth=h.worker))["queue"][0]["id"] == a["id"]
        assert await h.row(a) == before
        assert await h.sql("SELECT * FROM gate_poll_clock") == []
    run(tmp_path, scenario)


def test_booker_cancels_only_its_own_gate(tmp_path):
    async def scenario(h):
        h.sample()
        running, waiting, third = await h.ask(101), await h.ask(102), await h.ask(103)
        assert (await h.poll(running))["state"] == "granted"
        other = await h.store.open_session("fixture", "other", provider="claude")
        other_auth = {**h.worker, "stream_id": "fixture:other", "session_generation": other["session_generation"]}
        for request in (running, waiting):
            with pytest.raises(ValueError, match="^gate_unauthorized$"):
                await h.call("cancel", {"id": request["id"], "reason": "not mine"}, other_auth)
        assert await h.call("cancel", {"id": waiting["id"], "reason": "superseded"}, h.worker) == {
            "id": waiting["id"], "state": "cancelled"}
        assert await h.call("cancel", {"id": running["id"], "reason": "superseded"}, h.worker) == {
            "id": running["id"], "state": "cancelling"}
        assert (await h.row(waiting))["end_cause"] == "cancelled"
        # The front desk keeps its powers over any request.
        assert (await h.control("cancel", third, reason="desk"))["state"] == "cancelled"
    run(tmp_path, scenario)


def test_exact_owner_releases_quiet_claim_after_queue_reopen(tmp_path):
    async def scenario(h):
        owner = h.worker["stream_id"]
        claim = await h.control("quiet_add", daily="10:00-10:04", reason="restart", owner=owner)
        later = await h.control("quiet_add", daily="11:00-11:05", reason="later restart", owner=owner)
        request = await h.ask(101)
        assert (await h.poll(request))["reason"] == "quiet_window"

        h.restart()
        assert (await h.poll(request))["reason"] == "quiet_window"
        assert await h.call("quiet_remove", {"id": claim["id"]}, h.worker) == {
            "id": claim["id"], "removed": True,
        }
        assert await h.sql("SELECT id FROM gate_quiet_windows") == [{"id": later["id"]}]
        assert await h.sql("SELECT id FROM gate_quiet_claim_owners") == [{"id": later["id"]}]
        assert (await h.poll(request))["state"] == "granted"
        await h.release(request)
    run(tmp_path, scenario)


def test_quiet_claim_owner_cannot_release_as_another_generation_or_resource(tmp_path):
    async def scenario(h):
        owner = h.worker["stream_id"]
        claim = await h.control("quiet_add", daily="10:00-10:04", reason="restart", owner=owner)
        target = {"id": claim["id"]}
        other = await h.store.open_session("fixture", "other", provider="claude")
        other_auth = {**h.worker, "stream_id": "fixture:other", "session_generation": other["session_generation"]}
        for auth in (other_auth, {**h.worker, "scoped_principal": "test-scope"},
                     {**h.worker, "dot_principal": "test-dot"}, {**LOCAL, "service_authenticated": True}):
            with pytest.raises(ValueError, match="^gate_unauthorized$"):
                await h.call("quiet_remove", target, auth)
        with pytest.raises(ValueError, match="^gate_unauthorized$"):
            await h.call("quiet_add", {"daily": "10:00-10:05", "reason": "other", "owner": owner}, h.worker)
        with pytest.raises(ValueError, match="^gate_quiet_owner_invalid$"):
            await h.control("quiet_add", daily="10:00-10:05", reason="other", owner="fixture:missing")

        foreign_queue = GateQueue(h.store, "peer-fixture", host_sample=lambda: {})
        with pytest.raises(ValueError, match="^gate_unauthorized$"):
            await foreign_queue.request("quiet_remove", target, h.worker, identity=h.holds._identity,
                                        front_desk=None, outbound=None)
        await h.store.mark_closed("fixture", "worker", closed_at=h.at(h.now), pane_status="pane_dead")
        with pytest.raises(ValueError, match="^gate_unauthorized$"):
            await h.call("quiet_remove", target, h.worker)
        resumed = await h.store.open_session("fixture", "worker", provider="claude")
        assert resumed["session_generation"] != h.worker["session_generation"]
        resumed_auth = {**h.worker, "session_generation": resumed["session_generation"]}
        with pytest.raises(ValueError, match="^gate_unauthorized$"):
            await h.call("quiet_remove", target, resumed_auth)

        assert await h.sql("SELECT id FROM gate_quiet_windows") == [target]
        assert (await h.control("quiet_remove", claim))["removed"]
        assert await h.sql("SELECT * FROM gate_quiet_claim_owners") == []
    run(tmp_path, scenario)


def test_existing_unowned_quiet_window_remains_administrative(tmp_path):
    # Start the real Store on a DB containing a quiet window from before ownership existed.
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as conn:
        conn.execute("""CREATE TABLE gate_quiet_windows (
            id TEXT PRIMARY KEY, resource TEXT, daily TEXT, start_minute INTEGER,
            end_minute INTEGER, reason TEXT)""")
        conn.execute("INSERT INTO gate_quiet_windows VALUES (?,?,?,?,?,?)",
                     ("quiet-legacy", RESOURCE, "10:00-10:04", 600, 604, "legacy"))
        conn.commit()

    async def scenario(h):
        claim = {"id": "quiet-legacy"}
        request = await h.ask(101)
        assert (await h.poll(request))["reason"] == "quiet_window"
        with pytest.raises(ValueError, match="^gate_unauthorized$"):
            await h.call("quiet_remove", claim, h.worker)
        assert (await h.control("quiet_remove", claim))["removed"]
        assert (await h.poll(request))["state"] == "granted"
        await h.release(request)
    run(tmp_path, scenario)


@pytest.mark.parametrize("expiry", [False, True])
def test_manual_hold_blocks_grant_without_notice(tmp_path, expiry):
    async def scenario(h):
        # Holds' clock is real. Place a hold against its normal entry and
        # align the queue fixture clock with that real acquisition instant.
        h.now = datetime.now(timezone.utc).timestamp()
        h.sample()
        result = await h.holds.request("acquire", {"resource": RESOURCE, "reason": "maintenance",
                                                 "expires_at": h.at(h.now + 600)}, OP)
        a = await h.ask(101)
        assert (await h.poll(a))["reason"] == "runner_busy"
        h.advance(320)
        assert (await h.poll(a))["reason"] == "runner_busy"
        assert await h.notices() == []
        if expiry:
            h.advance(281)
        else:
            await h.holds.request("release", {"hold_id": result["hold"]["id"]}, OP)
        assert (await h.poll(a))["state"] == "granted"
    run(tmp_path, scenario)


@pytest.mark.parametrize("argv,name", RESERVED)
def test_reserved_commands_and_focused_run(tmp_path, argv, name):
    async def scenario(h):
        a = await h.ask(101)
        h.process(102, argv)
        h.process(103, "/bin/sh -c 'python3 tools/run_gate.py merge'")
        h.process(104, "python3 scripts/gate_env.py run --target v2-pytest")
        h.process(109, "python3 tools/run_gate.py --evidence-dir merge smoke")
        reply = await h.poll(a)
        assert reply["reason"] == "runner_process"
        assert reply["facts"] == {"pid": 102, "process": name}
        del h.processes[102]
        assert (await h.poll(a))["state"] == "granted"
        h.process(102, argv, ppid=101)
        b = await h.ask(105)
        assert (await h.poll(b))["reason"] == "runner_busy"
        assert await h.notices() == []
    run(tmp_path, scenario)


def test_quiet_window_wrap_and_expected_fit(tmp_path):
    async def scenario(h):
        h.now = datetime(2026, 12, 8, 23, 40, tzinfo=timezone.utc).timestamp()
        h.sample()
        window = await h.control("quiet_add", daily="23:55-00:20", reason="fixture")
        short = await h.ask(101, expect_seconds=60, max_seconds=3600)
        long = await h.ask(102, expect_seconds=300, max_seconds=3600)
        assert (await h.poll(short))["state"] == "granted"
        await h.release(short)
        # The long command fits exactly at 23:55 if started at 23:40.
        h.advance(1)
        reply = await h.poll(long)
        assert reply["reason"] == "quiet_window"
        assert reply["facts"]["window"] == window["id"]
        assert reply["facts"]["end_at"].startswith("2026-12-09T00:20:00")
        h.advance(20 * 60)
        assert (await h.poll(long))["reason"] == "quiet_window"
        h.advance(20 * 60)
        assert (await h.poll(long))["state"] == "granted"
    run(tmp_path, scenario)


def test_stale_high_and_other_host_load(tmp_path):
    async def scenario(h):
        a = await h.ask(101)
        h.sample(19)
        assert (await h.poll(a))["reason"] == "host_load"
        h.sample(1, host="other")
        h.sample(1, age=91)
        assert (await h.poll(a))["reason"] == "host_load"
        h.sample(18, age=90)
        assert (await h.poll(a))["state"] == "granted"
        assert json.loads((await h.row(a))["load_sample"]) == h.loads["fixture"]
    run(tmp_path, scenario)


@pytest.mark.parametrize("mode", ["ordinary", "enqueue_fails", "unbound"])
def test_per_check_notice_and_scoped_approval(tmp_path, mode):
    async def scenario(h):
        a = await h.ask(101)
        h.process(106, RESERVED[0][0])
        h.sample(20)
        real_outbound = h.outbound
        attempts = []

        class Broken:
            async def enqueue(self, **notice):
                attempts.append(notice["dedupe_key"])
                raise OSError("fixture enqueue error")

        if mode == "enqueue_fails":
            h.outbound = Broken()
        elif mode == "unbound":
            h.bound = None
        assert (await h.poll(a))["reason"] == "runner_process"
        h.advance(299, sample=False)
        h.sample(20)
        await h.poll(a)
        assert await h.notices() == []
        h.advance(1, sample=False)
        h.sample(20)
        await h.poll(a)
        if mode == "unbound":
            assert json.loads((await h.row(a))["notices"]) == []
            h.bound = "fixture:desk"
            await h.poll(a)
        rows = await h.notices()
        if mode == "enqueue_fails":
            assert rows == [] and len(attempts) == 2
            h.outbound = real_outbound
        else:
            assert len(rows) == 2
            notice = next(row for row in rows if row["dedupe_key"].endswith("runner_process"))
            assert notice["dedupe_key"] == f"gate:{a['id']}:runner_process"
            assert notice["recipient_stream_id"] == "fixture:desk"
            assert all(text in notice["body"] for text in ("106", "spec-101", "gate approve", "gate hold"))
        await h.control("approve", a, check="runner_process", reason="verified safe")
        assert (await h.poll(a))["reason"] == "host_load"
        h.advance(301, sample=False)
        h.sample(20)
        await h.poll(a)
        assert await h.notices() == rows
        h.sample()
        assert (await h.poll(a))["state"] == "granted"
        assert json.loads((await h.row(a))["approvals"]) == {"runner_process": "verified safe"}
    run(tmp_path, scenario)


def test_quiet_failures_clear_before_notice_and_outbound_never_blocks_admission(tmp_path):
    async def scenario(h):
        calls = []

        class Broken:
            async def enqueue(self, **notice):
                calls.append(notice)
                raise OSError("fixture enqueue error")

        h.outbound = Broken()
        window = await h.control("quiet_add", daily="10:00-10:04", reason="short window")
        a, b = [await h.ask(pid) for pid in (101, 102)]
        assert (await h.poll(a))["reason"] == "quiet_window"
        h.advance(240)
        assert (await h.poll(a))["state"] == "granted"
        assert calls == []
        await h.release(a, 22)
        await h.control("quiet_remove", window)
        assert (await h.poll(b))["state"] == "granted"
        await h.release(b)
        assert await h.notices() == []
    run(tmp_path, scenario)


@pytest.mark.parametrize("other_polls", [False, True])
def test_overrun_only_inside_window_and_keeps_lease(tmp_path, other_polls):
    async def scenario(h):
        a = await h.ask(101)
        b = await h.ask(102)
        await h.poll(a)
        h.process(106, RESERVED[0][0], ppid=101)
        h.advance(631)
        actor = b if other_polls else a
        await h.poll(actor)
        assert await h.notices() == []
        await h.control("quiet_add", daily="10:10-10:20", reason="fixture")
        await h.poll(actor)
        await h.poll(actor)
        assert len(await h.live_holds()) == 1
        notices = await h.notices()
        assert len(notices) == 1 and notices[0]["dedupe_key"] == f"gate:{a['id']}:overrun"
        assert "gate cancel" in notices[0]["body"]
        await h.release(a)
        assert (await h.row(a))["actual_seconds"] == 631
    run(tmp_path, scenario)


def test_restart_seat_independence_and_pid_reuse(tmp_path):
    async def scenario(h):
        a, b, c = [await h.ask(pid) for pid in (101, 102, 103)]
        first = await h.poll(a)
        await h.store.mark_closed("fixture", "worker", closed_at=h.at(h.now), pane_status="pane_dead")
        h.advance(102)
        h.restart()
        assert (await h.poll(a))["hold_id"] == first["hold_id"]
        assert len(await h.sql("SELECT * FROM holds")) == 1
        assert (await h.poll(c))["state"] == "waiting"
        await h.release(a)
        assert (await h.poll(b))["state"] == "granted"
        h.processes[102] = replace(h.processes[102], start="different")
        assert (await h.poll(c))["state"] == "granted"
        assert (await h.row(b))["end_cause"] == "process_exit"
    run(tmp_path, scenario)


@pytest.mark.parametrize("descendant", ["none", "zombie", "live"])
def test_silence_after_restart_and_stall(tmp_path, descendant):
    async def scenario(h):
        a, b, c = [await h.ask(pid) for pid in (101, 102, 103)]
        # Keep the resource active while the first launcher is stopped.
        await h.poll(b)
        h.advance(60)
        await h.poll(b)
        h.advance(30)
        status = await h.call("status")
        assert status["queue"][0]["silent"]
        assert (await h.poll(b))["state"] == "granted"
        if descendant != "none":
            h.process(106, "sleep 120", ppid=102, stat="Z" if descendant == "zombie" else "S")
        h.advance(91)
        first_after_gap = await h.poll(c)
        assert first_after_gap["state"] == "waiting"
        assert not (await h.call("status"))["lease"]["silent"]
        h.restart()
        assert not (await h.call("status"))["lease"]["silent"]
        h.advance(60)
        await h.poll(c)
        h.advance(30)
        verdict = await h.poll(c)
        if descendant != "live":
            assert verdict["state"] == "granted"
            assert (await h.row(b))["end_cause"] == "launcher_silent"
            await h.release(c)
            assert (await h.poll(a))["state"] == "granted"
        else:
            assert verdict["reason"] == "runner_busy"
            assert (await h.call("status"))["lease"]["silent"]
        assert await h.notices() == []
    run(tmp_path, scenario)


async def desk_rebind(store, notice, *, old="fixture:old-desk", new="fixture:new-desk"):
    """Enqueue `notice` to the bound desk `old`, rebind the desk to `new`, then claim it."""
    seats = {}
    for stream in (old, new):
        host, name = stream.split(":", 1)
        seats[stream] = (await store.open_session(host, name, provider="claude", pane_status="pane_alive"))["session_generation"]
    store.lifecycle_front_desk = {"name": "assistant", "env_binding": {"stream_id": old, "generation": seats[old]}}
    await store.enqueue_outbound_notice(recipient_stream_id=old, tell_id=notice["notice_id"],
                                        metadata={"authority_generation": seats[old]}, **notice)
    await store.recover_assistant_binding(name="assistant", target_stream_id=new, target_generation=seats[new])
    claimed = await store.claim_outbound_notice(notice["notice_id"], owner="drain", lease_s=60, force=True)
    return claimed, seats


def test_gate_notice_retargets_on_desk_rebind_and_fences_stale_generation(tmp_path):
    async def scenario(h):
        a = await h.ask(101)
        h.process(106, RESERVED[0][0])
        h.sample(20)
        await h.poll(a)
        h.advance(300, sample=False)
        h.sample(20)
        await h.poll(a)
        produced = (await h.notices())[0]
        assert produced["kind"] == "gate_queue"
        assert json.loads(produced["metadata"])["authority_generation"] == "desk-generation"

        notice = {"notice_id": "gate:rebind", "kind": "gate_queue", "dedupe_key": "gate:rebind", "body": "Gate rebind"}
        claimed, seats = await desk_rebind(h.store, notice)
        meta = json.loads(claimed["metadata"])
        assert claimed["recipient_stream_id"] == "fixture:new-desk"
        assert meta["authority_generation"] == seats["fixture:new-desk"]
        assert meta["front_desk_retargeted_from"] == ["fixture:old-desk"]

        # Without a desk to retarget to, a stale desk generation is fenced, never pasted.
        h.store.lifecycle_front_desk = None
        pasted = []

        class Fence:
            async def deliver_outbound_notice(self, msg, *, check_existing=False):
                generation = msg.get("_notification_answer_generation")
                host, name = msg["stream_id"].split(":", 1)
                current = await h.store.fetch_session(host, name)
                if generation and current.get("session_generation") != generation:
                    raise VerbError("unknown_session", "asking generation is gone")
                pasted.append(msg["tell_id"])
                return {"delivery_status": "delivered"}

        await h.store.enqueue_outbound_notice(notice_id="gate:stale", kind="gate_queue", dedupe_key="gate:stale",
                                              recipient_stream_id="fixture:new-desk", tell_id="gate:stale",
                                              body="Gate stale", metadata={"authority_generation": "retired-generation"})
        await OutboundNoticeQueue(h.store, Fence()).deliver_now("gate:stale")
        stale = (await h.sql("SELECT * FROM v2_outbound_notices WHERE notice_id='gate:stale'"))[0]
        assert pasted == [] and stale["terminal_at"] and stale["delivered_at"] is None
    run(tmp_path, scenario)
