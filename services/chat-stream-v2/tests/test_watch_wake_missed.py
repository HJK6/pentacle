"""Wakes survive fleet-card faults; an overdue wake raises one delivered alert.

Incident 2026-10-02: a lane card cleared with `status --eta none` made every
tick raise in `_fleet_overrun`, rolling back due wakes for ~19h.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

from ledger import apply_status_card_update
from outbound_notices import OutboundNoticeConfig, OutboundNoticeQueue
from sessions import Sessions
from main import assemble_sessions
from store import Store
from store_watch_wake import _fleet_overrun
from watch_wake import WatchWake

CLEARED = apply_status_card_update(
    apply_status_card_update(None, {"eta": "30m"}, now_iso="2026-10-02T03:00:00Z"),
    {"eta": "none"}, now_iso="2026-10-02T03:50:00Z",
)


class _RecordingComms:
    def __init__(self):
        self.calls = []

    async def deliver_outbound_notice(self, message, *, check_existing=False):
        self.calls.append(dict(message))
        return {"type": "tell.ok", "delivery_status": "delivered", "submission_confirmed": True,
                "delivery_ack_at": "2026-10-02T12:00:00Z"}


async def _fleet(store, sessions):
    """A fleet root with one lane whose card has a cleared ETA (the live shape)."""
    root = await sessions.open("local", "root", provider="shell", no_watch=True)
    await store.update_session("local", "root", pane_status="pane_alive")
    lead = await sessions.open("local", "lead", provider="shell", role="lead", no_watch=True,
                               parent_stream_id="local:root")
    await store.update_session("local", "lead", status_card=json.dumps(CLEARED))
    binding = ("local:root", root["session_generation"])
    obs = {"local:root": {"session_generation": root["session_generation"], "online": True,
                          "pane_status": "pane_alive"},
           "local:lead": {"session_generation": lead["session_generation"], "working": False}}
    return root, binding, obs


async def _notices(store, kind):
    return await store.submit(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind=? ORDER BY created_at", (kind,))])


def test_cleared_or_malformed_eta_is_no_overrun():
    assert CLEARED["eta_at"] is None and CLEARED["eta_set_at"] is None
    for card in (CLEARED, {}, {"eta_set_at": "2026-10-02T03:00:00Z", "eta_at": None},
                 {"eta_set_at": 5, "eta_at": "2026-10-02T03:30:00Z"}, {"eta_set_at": "bogus", "eta_at": "x"}):
        assert _fleet_overrun(card, 1790950000) is None
    valid = {"eta_set_at": "2026-10-02T03:00:00Z", "eta_at": "2026-10-02T03:10:00Z"}
    at_20 = datetime.fromisoformat("2026-10-02T03:20:00+00:00").timestamp()
    assert _fleet_overrun(valid, at_20) == 100.0


def test_due_wake_fires_despite_cleared_lane_eta():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="local")
            root, binding, obs = await _fleet(store, sessions)
            gen = root["session_generation"]
            await store.register_watch_wake("wake", "local:root", gen,
                                            {"request_id": "w", "due_at": 110, "note": "resume", "urgent": False}, now=100)
            assert await store.evaluate_watch_wake(obs, now=109, root_binding=binding) == 0
            await store.evaluate_watch_wake(obs, now=110, root_binding=binding)
            await store.evaluate_watch_wake(obs, now=111, root_binding=binding)
            assert len(await _notices(store, "wake")) == 1
            assert (await store.list_watch_wake("wake", "local:root", gen))[0]["state"] == "consumed"
        finally:
            store.stop()
    asyncio.run(run())


def test_fleet_failure_rolls_back_only_fleet_work(monkeypatch, caplog):
    """SAVEPOINT isolation, independent of the null-ETA input fix."""
    import store_watch_wake

    def boom(conn, *args, **kwargs):
        conn.execute("INSERT INTO v2_fleet_switch_state VALUES ('probe', 1, 0)")
        raise RuntimeError("fleet fault")

    monkeypatch.setattr(store_watch_wake, "_evaluate_fleet_conn", boom)

    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="local")
            root, binding, obs = await _fleet(store, sessions)
            await store.register_watch_wake("wake", "local:root", root["session_generation"],
                                            {"request_id": "w", "due_at": 110, "note": "", "urgent": False}, now=100)
            assert await store.evaluate_watch_wake(obs, now=110, root_binding=binding) == 1
            assert len(await _notices(store, "wake")) == 1
            assert (await store.list_watch_wake("wake", "local:root", root["session_generation"]))[0]["state"] == "consumed"
            probe = await store.submit(lambda c: c.execute(
                "SELECT COUNT(*) FROM v2_fleet_switch_state WHERE kind='probe'").fetchone()[0])
            assert probe == 0  # the fleet write rolled back with its savepoint
            assert "fleet evaluation failed" in caplog.text
        finally:
            store.stop()
    asyncio.run(run())


def test_missed_wake_alarm_delivered_once_across_restart(monkeypatch):
    """Scheduler stalled: alarm fires after grace, once, survives restart; the late
    wake still fires exactly once when the scheduler recovers."""
    import store_watch_wake

    def stalled(conn, *args, **kwargs):
        raise RuntimeError("scheduler stalled")

    async def phase(path, clock, *, stall, deliver=False):
        store = Store(path)
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="local")
            comms = _RecordingComms()
            outbound = OutboundNoticeQueue(store, comms, config=OutboundNoticeConfig(lease_s=0.1, max_attempts=3))
            ww = WatchWake(store, sessions, outbound, clock=lambda: clock[0])
            if stall:
                # Stall the whole wake pass the way the live AttributeError did.
                monkeypatch.setattr(store_watch_wake, "_evaluate_conn", stalled)
            else:
                monkeypatch.undo()
            await ww.wake_tick()
            if deliver:
                for notice in await _notices(store, "wake_missed"):
                    await outbound.deliver_now(notice["notice_id"])
            return comms.calls, await _notices(store, "wake_missed"), await _notices(store, "wake")
        finally:
            store.stop()

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sessions.db")
            store = Store(path)
            store.start()
            sessions = assemble_sessions(store, local_host="local")
            owner = await sessions.open("local", "owner", provider="shell", no_watch=True)
            await store.register_watch_wake("wake", "local:owner", owner["session_generation"],
                                            {"request_id": "w", "due_at": 1000, "note": "E1 window", "urgent": False},
                                            now=100)
            store.stop()

            clock = [1000 + 299]  # due but inside grace: no alarm yet
            _, missed, wakes = await phase(path, clock, stall=True)
            assert missed == [] and wakes == []
            clock[0] = 1000 + 301
            calls, missed, wakes = await phase(path, clock, stall=True, deliver=True)
            assert len(missed) == 1 and wakes == []
            assert missed[0]["recipient_stream_id"] == "local:owner"
            assert missed[0]["delivered_at"] is not None
            assert len(calls) == 1 and calls[0]["urgent"] is False
            assert "Missed wake" in calls[0]["message"] and "E1 window" in calls[0]["message"]
            clock[0] = 1000 + 900  # restart, still stalled: no duplicate alarm
            _, missed, wakes = await phase(path, clock, stall=True)
            assert len(missed) == 1 and wakes == []
            clock[0] = 1000 + 960  # recovered: the wake itself fires once, no new alarm
            _, missed, wakes = await phase(path, clock, stall=False)
            assert len(missed) == 1 and len(wakes) == 1
            _, missed, wakes = await phase(path, clock, stall=False)
            assert len(missed) == 1 and len(wakes) == 1
    asyncio.run(run())


def test_late_recovery_pass_alerts_and_fires_once():
    """Daemon down past due+grace: the first pass both alerts and fires, once."""
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="local")
            comms = _RecordingComms()
            outbound = OutboundNoticeQueue(store, comms, config=OutboundNoticeConfig(lease_s=0.1, max_attempts=3))
            clock = [100]
            ww = WatchWake(store, sessions, outbound, clock=lambda: clock[0])
            owner = await sessions.open("local", "owner", provider="shell", no_watch=True)
            await store.register_watch_wake("wake", "local:owner", owner["session_generation"],
                                            {"request_id": "w", "due_at": 1000, "note": "late", "urgent": False}, now=100)
            clock[0] = 1000 + 600
            await ww.wake_tick()
            await ww.wake_tick()
            missed, wakes = await _notices(store, "wake_missed"), await _notices(store, "wake")
            assert len(missed) == 1 and len(wakes) == 1
            for notice in missed + wakes:
                assert await outbound.deliver_now(notice["notice_id"]) is True
            assert sorted(c["message"].split("]")[-1].split(":")[0].strip() for c in comms.calls) == ["Missed wake", "Timed wake"]
        finally:
            store.stop()
    asyncio.run(run())


def test_on_time_wake_never_alerts():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="local")
            clock = [100]
            ww = WatchWake(store, sessions, clock=lambda: clock[0])
            owner = await sessions.open("local", "owner", provider="shell", no_watch=True)
            await store.register_watch_wake("wake", "local:owner", owner["session_generation"],
                                            {"request_id": "w", "due_at": 1000, "note": "", "urgent": False}, now=100)
            for t in (1000, 1070, 1400, 5000):
                clock[0] = t
                await ww.wake_tick()
            assert await _notices(store, "wake_missed") == [] and len(await _notices(store, "wake")) == 1
        finally:
            store.stop()
    asyncio.run(run())


def test_no_alarm_for_fired_cancelled_or_dead_owner_wakes():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="local")
            owner = await sessions.open("local", "owner", provider="shell", no_watch=True)
            gone = await sessions.open("local", "gone", provider="shell", no_watch=True)
            gen = owner["session_generation"]
            for rid in ("fired", "cancelled"):
                await store.register_watch_wake("wake", "local:owner", gen,
                                                {"request_id": rid, "due_at": 1000, "note": "", "urgent": False}, now=100)
            await store.register_watch_wake("wake", "local:gone", gone["session_generation"],
                                            {"request_id": "dead", "due_at": 1000, "note": "", "urgent": False}, now=100)
            cancelled = [r for r in await store.list_watch_wake("wake", "local:owner", gen) if r["request_id"] == "cancelled"][0]
            await store.cancel_watch_wake("wake", "local:owner", gen, cancelled["id"], request_id="c1")
            await store.update_session("local", "gone", status="closed")
            await store.evaluate_watch_wake({}, now=1000)  # fires "fired"; retires the dead owner's wake
            assert await store.missed_wake_alarm(now=5000, grace_s=300) == 0
            assert await _notices(store, "wake_missed") == []
        finally:
            store.stop()
    asyncio.run(run())


async def _register(store, seat, request_id, due_at):
    await store.register_watch_wake("wake", seat["stream_id"], seat["session_generation"],
                                    {"request_id": request_id, "due_at": due_at, "note": "", "urgent": False}, now=100)


def test_wake_loop_and_full_pass_fire_a_wake_once_and_the_loop_leaves_the_rest():
    """The loop has no fresh observations, so watches, fleet notices and retirement stay with the pass."""
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="local")
            _root, binding, obs = await _fleet(store, sessions)
            clock = [1000]
            ww = WatchWake(store, sessions, clock=lambda: clock[0], root_binding=lambda: binding)
            owner = await sessions.open("local", "owner", provider="shell", no_watch=True)
            child = await sessions.open("local", "child", provider="shell", no_watch=True, parent_stream_id="local:owner")
            gone = await sessions.open("local", "gone", provider="shell", no_watch=True)
            await _register(store, owner, "due", 1000)
            await _register(store, owner, "later", 9000)
            await _register(store, gone, "dead-owner", 1000)
            await store.register_watch_wake("watch", "local:owner", owner["session_generation"], {
                "request_id": "quiet", "child_stream_id": "local:child", "triggers": ["quiet=1"], "repeat": False}, now=100)
            await store.update_session("local", "gone", status="closed")

            async def rows(table):
                return await store.submit(lambda c: [dict(r) for r in c.execute(f"SELECT * FROM {table}")])
            before = {r["id"]: r for r in await rows("v2_watch_wake")}
            for _ in range(2):
                await ww.wake_tick()
            after = {r["id"]: r for r in await rows("v2_watch_wake")}
            changed = [json.loads(r["data"])["due_at"] for key, r in after.items() if r != before[key]]
            assert changed == [1000] and await rows("v2_fleet_seat_idle") == []
            assert [n["kind"] for n in await rows("v2_outbound_notices")] == ["wake"]

            obs["local:child"] = {"session_generation": child["session_generation"], "working": False}
            await store.evaluate_watch_wake(obs, now=1000, root_binding=binding)
            assert len(await _notices(store, "wake")) == 1 and len(await _notices(store, "watch")) == 1
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("read, writes", [("nothing due", []), ("due", ["alarm", "wakes"]), ("unknown", ["alarm", "wakes"])])
def test_wake_round_uses_the_writer_only_when_a_wake_may_be_due(read, writes):
    seen = []

    class _Store:
        async def wakes_due(self, *, now):
            if read == "unknown":
                raise TimeoutError("feature reader busy")
            return read == "due"

        async def missed_wake_alarm(self, *, now, grace_s):
            seen.append("alarm")
            raise RuntimeError("alarm failed")  # must not keep the wakes from firing

        async def evaluate_watch_wake(self, observations, *, now, wakes_only):
            assert observations == {} and wakes_only is True
            seen.append("wakes")

    asyncio.run(WatchWake(_Store(), None).wake_tick())
    assert seen == writes


def test_daemon_fires_a_due_wake_while_a_reconciler_pass_is_stuck(tmp_path, isolated_tmux_env):
    """2026-12-23: passes took over five minutes, so wakes came that late and were reported missed."""
    from _shared.tmux_belt import carry_belt
    script = r'''
import asyncio, json, os, sys, time
from pathlib import Path
import main, server, local_admin, watch_wake
from reconciler import SessionReconciler
root = Path(sys.argv[1])
main._spec_catalog = lambda _sessions: None
registry_init = server.operator_auth.OperatorCredentialRegistry.__init__
server.operator_auth.OperatorCredentialRegistry.__init__ = lambda self, path=None: registry_init(self, root/'registry.json')
server.operator_auth.OperatorCredentialRegistry().initialize()
admin_init = local_admin.initialize
local_admin.initialize = lambda: admin_init(root/'admin.token')
watch_wake.WAKE_INTERVAL_S = 0.2
async def stuck_pass(self):
    seat = await self.sessions.open('fixture', 'owner', provider='shell', no_watch=True)
    await self.store.register_watch_wake('wake', seat['stream_id'], seat['session_generation'],
        {'request_id': 'w', 'due_at': time.time() + 1, 'note': '', 'urgent': False}, now=time.time())
    kinds = []
    for _ in range(50):
        await asyncio.sleep(0.1)
        kinds = await self.store.submit(lambda c: [r[0] for r in c.execute('SELECT kind FROM v2_outbound_notices')])
        if kinds:
            break
    (root/'kinds.json').write_text(json.dumps(kinds))
    os._exit(0)
SessionReconciler.reconcile_once = stuck_pass
flags = ['hosts','mirror','ingest','retention','nudges','notification-expiry',
         'remote-presence','event-push-ingest','routing-integrity','outbound-notices',
         'awaiter-resolution','window-schedule','usage-state-publisher']
args = ['--bind','127.0.0.1','--port','0','--local-host','fixture',
        '--tmux-bin',sys.argv[2], '--db',str(root/'sessions.db'),
        '--assets-db',str(root/'assets.db'),'--notifications-db',str(root/'notifications.db'),
        '--blob-root',str(root/'blobs')]
raise SystemExit(main.main(args + ['--disable-'+flag for flag in flags]))
'''
    env = carry_belt({'PATH': os.environ['PATH'],
           'PYTHONPATH': str(Path(__file__).resolve().parents[1]),
           'PENTACLE_MACHINES_JSON': json.dumps([{'name': 'fixture', 'cwd': str(tmp_path)}]),
           'PENTACLE_MEMORY_ROOT': str(tmp_path/'memory'),
           'PENTACLE_ASSISTANT_COMPOSITE_ENABLED': '0',
           'PENTACLE_ASSISTANT_DAFF_COMPOSITE_ENABLED': '0'})
    proc = subprocess.run([sys.executable, '-c', script, str(tmp_path), isolated_tmux_env],
                          env=env, capture_output=True, text=True, timeout=60)
    kinds = tmp_path/'kinds.json'
    assert kinds.exists(), proc.stderr[-4000:]
    assert json.loads(kinds.read_text()) == ["wake"]
