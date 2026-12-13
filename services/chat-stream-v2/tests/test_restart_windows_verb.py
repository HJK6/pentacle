"""`restart.windows` verb and `agent-orch restart-windows` over fixture window states."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

import pytest

from main import assemble_server
from restart_notice import wire_handlers
from sessions import VerbError
from store import FeatureReadTimeout, Store

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent-orch"))
from agent_orch import cli as orch_cli  # noqa: E402

HOLDS_DDL = ("CREATE TABLE IF NOT EXISTS holds (id TEXT PRIMARY KEY, resource TEXT NOT NULL, "
             "owner_stream TEXT NOT NULL, reason TEXT NOT NULL, acquired_at TEXT NOT NULL, "
             "expires_at TEXT, released_at TEXT, release_cause TEXT)")
LATER = "2099-01-01T00:00:00Z"
EARLIER = "2000-01-01T00:00:00Z"


def _stamp(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _with_store(tmp_path, seed, body):
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            def setup(conn):
                conn.execute(HOLDS_DDL)
                seed(conn, time.time())
                conn.commit()
            await store.submit(setup)
            return await body(store)
        finally:
            store.stop()
    return asyncio.run(run())


async def _verb(store):
    return await wire_handlers(store)["restart.windows"]({"type": "restart.windows"})


def _expired_rows(conn, now):
    conn.execute("INSERT INTO v2_spawn_admission_hold(host, held_until, reason, set_at) VALUES(?,?,?,?)",
                 ("old", now - 60, "expired freeze", now - 900))
    conn.execute("INSERT INTO holds VALUES('h-old','hostx:old','hostx:v2-a','old',?,?,NULL,NULL)", (EARLIER, EARLIER))
    conn.execute("INSERT INTO holds VALUES('h-rel','hostx:rel','hostx:v2-a','released',?,?,?,'released')",
                 (EARLIER, LATER, EARLIER))
    conn.execute("INSERT INTO v2_screen_leases(lease_id, host, holder_stream_id, holder_label, reason, "
                 "acquired_at, expires_at) VALUES('l-old','hostx','hostx:v2-a','lead','old walk',?,?)",
                 (now - 600, now - 1))


def test_empty_exit_0(tmp_path):
    reply = _with_store(tmp_path, _expired_rows, _verb)
    assert reply["type"] == "restart.windows.ok"
    assert reply["live"] == 0 and reply["counts"] == {"admission": 0, "holds": 0, "screen": 0}
    assert reply["admission"] == reply["holds"] == reply["screen"] == []
    assert isinstance(reply["read_at"], float)
    json.dumps(reply)


@pytest.mark.parametrize("kind", ["admission", "holds", "gate_lease", "screen"])
def test_each_window_kind_listed_exit_3(tmp_path, kind):
    def seed(conn, now):
        _expired_rows(conn, now)
        if kind == "admission":
            conn.execute("INSERT INTO v2_spawn_admission_hold(host, held_until, reason, set_at) VALUES(?,?,?,?)",
                         ("hostx", now + 600, "manual freeze", now))
        elif kind in {"holds", "gate_lease"}:
            resource = "hostx:gate" if kind == "gate_lease" else "readback:restart"
            conn.execute("INSERT INTO holds VALUES('h1',?,'hostx:v2-fd','preflight readback',?,?,NULL,NULL)",
                         (resource, _stamp(now), _stamp(now + 600)))
        else:
            conn.execute("INSERT INTO v2_screen_leases(lease_id, host, holder_stream_id, holder_label, reason, "
                         "acquired_at, expires_at) VALUES('l1','hosty','hosty:v2-a','lead','ui walk',?,?)",
                         (now - 60, now + 300))

    reply = _with_store(tmp_path, seed, _verb)
    section = "holds" if kind == "gate_lease" else kind
    assert reply["live"] == 1 and reply["counts"][section] == 1 and len(reply[section]) == 1
    if section == "holds":
        assert reply["holds"][0]["resource"] in {"hostx:gate", "readback:restart"}
        assert reply["holds"][0]["owner_stream"] == "hostx:v2-fd"


def test_expired_screen_lease_excluded(tmp_path):
    def seed(conn, now):
        _expired_rows(conn, now)

    async def body(store):
        from restart_notice import RestartNotice
        reader = RestartNotice(store=store, composite=None, deliver=None, probe=None, instance_id="t")
        # The uncapped restart-notice form filters expired leases too.
        return await reader._windows(time.time()), await _verb(store)

    uncapped, reply = _with_store(tmp_path, seed, body)
    assert uncapped["counts"]["screen"] == 0 and uncapped["screen"] == []
    assert reply["counts"]["screen"] == 0 and reply["screen"] == []


def test_newly_acquired_claim_after_read_not_in_snapshot_documented(tmp_path):
    # The read is a point-in-time snapshot: a claim taken after it is an accepted
    # race (docs/plain_daemon_release.md); the reply carries read_at so the
    # release record makes a late collision diagnosable.
    async def body(store):
        first = await _verb(store)

        def late(conn):
            now = time.time()
            conn.execute("INSERT INTO holds VALUES('late','hostx:gate','hostx:v2-a','late gate',?,?,NULL,NULL)",
                         (_stamp(now), _stamp(now + 600)))
            conn.commit()
        await store.submit(late)
        return first, await _verb(store)

    first, second = _with_store(tmp_path, _expired_rows, body)
    assert first["live"] == 0 and second["live"] == 1
    assert first["read_at"] <= second["read_at"]
    doc = (Path(__file__).resolve().parents[3] / "docs/plain_daemon_release.md").read_text()
    assert "point-in-time" in doc and "read_at" in doc


def test_busy_store_is_a_retryable_precommit_refusal():
    class Busy:
        async def read_feature(self, fn):
            raise FeatureReadTimeout("feature read passed its 5.0 s deadline")

    with pytest.raises(VerbError) as caught:
        asyncio.run(_verb(Busy()))
    assert caught.value.code == "restart_windows_busy"


@pytest.mark.parametrize("reply,expected", [
    ({"type": "restart.windows.ok", "live": 0, "counts": {}, "admission": [], "holds": [], "screen": []}, 0),
    ({"type": "restart.windows.ok", "live": 1, "counts": {"holds": 1}, "admission": [], "screen": [],
      "holds": [{"resource": "hostx:gate", "owner_stream": "o", "reason": "gate", "expires_at": LATER}]}, 3),
    ({"type": "restart.windows.error", "error_code": "unsupported_in_v2"}, 4),
    ({"type": "restart.windows.error", "error_code": "restart_windows_busy", "retryable": True}, 75),
    (OSError("connection refused"), 69),
    (TimeoutError(), 69),
    ({"type": "restart.windows.error", "error_code": "auth_failed"}, 1),
])
def test_cli_exit_codes(monkeypatch, capsys, reply, expected):
    async def fake(config, *, timeout):
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(orch_cli, "restart_windows_once", fake)
    monkeypatch.setattr(orch_cli, "load_config", lambda: None)
    for as_json in (False, True):
        assert orch_cli.restart_windows(argparse.Namespace(json=as_json, timeout=1.0)) == expected
    out = capsys.readouterr().out
    if expected == 3:
        assert "hold hostx:gate owner o" in out


def test_cli_parser_registers_restart_windows():
    args = orch_cli.build_parser().parse_args(["restart-windows", "--json"])
    assert args.func is orch_cli.restart_windows and args.json


@pytest.mark.parametrize("dedup,expected", [
    ("restart_overrode_windows|0123456789ab|2026-12-13T05:00:00Z", True),
    ("restart_overrode_windows|0123456789ab|yesterday", False),
    ("pipeline|unit|2026-12-13", False),
])
def test_override_card_maps_to_one_restart_overrode_windows_fact(tmp_path, dedup, expected):
    from notify import Notify

    facts = []

    class Alerts:
        async def error(self, fact, **kwargs):
            facts.append((fact, kwargs))
            return "nid"

    async def run():
        notify = Notify(str(tmp_path / "notifications.db"))
        await notify.start()
        notify.alerts = Alerts()
        try:
            reply = await notify._notif_create({
                "producer": "restart_preflight", "severity": "warning", "title": "Restart overrode live windows",
                "body": "Reason: urgent fix", "dedup_key": dedup}, "req-1")
            assert reply["type"] == "notification.create.ok"
        finally:
            await notify.stop()

    asyncio.run(run())
    if expected:
        assert len(facts) == 1
        fact, kwargs = facts[0]
        assert (fact.family, fact.code) == ("system_deploy", "restart_overrode_windows")
        assert kwargs["principal"] == "system:restart_preflight"
    else:
        assert facts == []


def test_assembled_daemon_registers_restart_windows(tmp_path):
    async def body(store):
        return await assemble_server(store=store).handlers["restart.windows"]({"type": "restart.windows"})

    reply = _with_store(tmp_path, _expired_rows, body)
    assert reply["type"] == "restart.windows.ok" and reply["live"] == 0
