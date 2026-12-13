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
# Named columns: the live table also has owner_generation.
HOLD_INSERT = ("INSERT INTO holds(id, resource, owner_stream, reason, acquired_at, expires_at, "
               "released_at, release_cause) VALUES")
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
    conn.execute(HOLD_INSERT + "('h-old','hostx:old','hostx:v2-a','old',?,?,NULL,NULL)", (EARLIER, EARLIER))
    conn.execute(HOLD_INSERT + "('h-rel','hostx:rel','hostx:v2-a','released',?,?,?,'released')",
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
            conn.execute(HOLD_INSERT + "('h1',?,'hostx:v2-fd','preflight readback',?,?,NULL,NULL)",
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


def test_provider_scoped_freeze_keeps_its_provider(tmp_path):
    def seed(conn, now):
        conn.execute("INSERT INTO v2_spawn_admission_hold(host, held_until, reason, set_at, provider) "
                     "VALUES(?,?,?,?,?)", ("hostx", now + 600, "cli upgrade", now, "codex"))

    reply = _with_store(tmp_path, seed, _verb)
    assert reply["admission"][0]["provider"] == "codex"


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
            conn.execute(HOLD_INSERT + "('late','hostx:gate','hostx:v2-a','late gate',?,?,NULL,NULL)",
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


def test_counts_and_rows_come_from_one_snapshot(tmp_path):
    # A hold committed between two reads must never yield rows without a count
    # (or a count without rows): every kind is read in one statement.
    class Racing:
        def __init__(self, store):
            self.store, self.calls = store, 0

        async def read_feature(self, fn):
            result = await self.store.read_feature(fn)
            self.calls += 1

            def insert(conn):
                now = time.time()
                for part in "ab":
                    conn.execute(HOLD_INSERT + "(?,?,'hostx:v2-a','race',?,?,NULL,NULL)",
                                 (f"race-{self.calls}{part}", f"hostx:race-{self.calls}{part}",
                                  _stamp(now), _stamp(now + 600)))
                conn.commit()
            await self.store.submit(insert)
            return result

    async def body(store):
        from restart_notice import RestartNotice
        racing = Racing(store)
        reply = await _verb(racing)
        reader = RestartNotice(store=store, composite=None, deliver=None, probe=None, instance_id="t")

        async def rows(sql, args=()):
            return await racing.read_feature(lambda conn: [dict(r) for r in conn.execute(sql, args)])
        reader._rows = rows
        return reply, await reader._windows(time.time(), limit=1)

    reply, capped = _with_store(tmp_path, _expired_rows, body)
    for name in ("admission", "holds", "screen"):
        assert reply["counts"][name] == len(reply[name])
    assert reply["live"] == sum(reply["counts"].values()) == sum(len(reply[k]) for k in ("admission", "holds", "screen"))
    # The cap never changes the count, which still matches one snapshot.
    assert len(capped["holds"]) == 1 and capped["counts"]["holds"] == reply["counts"]["holds"] + 2


@pytest.mark.parametrize("dedup", [
    "restart_overrode_windows|0123456789ab|2026-12-13T05:00:00Z", "restart_overrode_windows|0123456789ab|bad"])
def test_preflight_labelled_card_is_an_ordinary_warning_never_a_deploy_fact(tmp_path, dedup):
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
    assert [(f.family, f.code) for f, _ in facts] == [("operator_notification.v1", "warning")]


class _Sink:
    def __init__(self, nid="nid-1"):
        self.nid, self.facts = nid, []

    async def emit(self, fact, **kwargs):
        self.facts.append((fact, kwargs))
        return self.nid


OVERRIDE = {"type": "restart.override_fact", "target": "a" * 40, "preflight": "2026-12-13T05:00:00Z",
            "reason": "urgent fix"}


@pytest.mark.parametrize("auth", [{}, {"peer_loopback": True}, {"local_admin_verified": True},
                                  {"token_verified": True, "stream_id": "hostx:v2-a"},
                                  {"operator_authenticated": True}])
def test_override_fact_requires_local_admin_proof_over_loopback(auth):
    sink = _Sink()
    handler = wire_handlers(None, lambda: sink)["restart.override_fact"]
    with pytest.raises(VerbError) as caught:
        asyncio.run(handler({**OVERRIDE, "_auth_context": auth}))
    assert caught.value.code == "restart_override_unauthorized" and sink.facts == []


def test_override_fact_raised_under_the_daemon_principal_once_per_release():
    sink = _Sink()
    handler = wire_handlers(None, lambda: sink)["restart.override_fact"]
    auth = {"peer_loopback": True, "local_admin_verified": True}
    first = asyncio.run(handler({**OVERRIDE, "_auth_context": auth}))
    again = asyncio.run(handler({**OVERRIDE, "_auth_context": auth}))
    assert first["type"] == "restart.override_fact.ok" and first["notification_id"] == "nid-1"
    (fact, kwargs), (fact2, _) = sink.facts
    assert (fact.family, fact.code) == ("system_deploy", "restart_overrode_windows")
    assert kwargs == {} and fact.episode_id == fact2.episode_id == first["episode_id"] == again["episode_id"]


@pytest.mark.parametrize("change,code", [
    ({"target": "abc"}, "restart_override_invalid"), ({"preflight": "yesterday"}, "restart_override_invalid"),
    ({"reason": " "}, "restart_override_invalid"), ({}, "restart_override_sink_unavailable"),
])
def test_override_fact_refusals_and_hidden_sink_failure(change, code):
    handler = wire_handlers(None, lambda: _Sink(nid=None))["restart.override_fact"]
    with pytest.raises(VerbError) as caught:
        asyncio.run(handler({**OVERRIDE, **change, "_auth_context": {"peer_loopback": True, "local_admin_verified": True}}))
    assert caught.value.code == code
    assert wire_handlers(None)["restart.override_fact"] is not None


@pytest.mark.parametrize("reply,expected", [
    ({"type": "restart.override_fact.ok", "notification_id": "n"}, 0),
    ({"type": "restart.override_fact.error", "error_code": "unsupported_in_v2"}, 4),
    ({"type": "restart.override_fact.error", "error_code": "restart_override_sink_unavailable"}, 1),
])
def test_cli_record_override_uses_the_local_admin_transport(monkeypatch, reply, expected):
    sent = []

    async def consent(config, verb, fields, *, timeout, local_admin=False):
        sent.append((verb, fields, local_admin))
        return reply

    monkeypatch.setattr(orch_cli, "consent_once", consent)
    monkeypatch.setattr(orch_cli, "load_config", lambda: None)
    monkeypatch.setattr(orch_cli, "_local_admin_token", lambda config: "L" * 64)
    args = orch_cli.build_parser().parse_args([
        "restart-windows", "--record-override", "--target", "a" * 40, "--preflight", "2026-12-13T05:00:00Z",
        "--reason", "urgent fix"])
    assert orch_cli.restart_windows(args) == expected
    assert sent == [("restart.override_fact", {"target": "a" * 40, "preflight": "2026-12-13T05:00:00Z",
                                               "reason": "urgent fix", "local_admin_token": "L" * 64}, True)]
    bad = orch_cli.build_parser().parse_args(["restart-windows", "--record-override", "--target", "a" * 40])
    assert orch_cli.restart_windows(bad) == 2


def test_assembled_daemon_registers_restart_windows(tmp_path):
    async def body(store):
        return await assemble_server(store=store).handlers["restart.windows"]({"type": "restart.windows"})

    reply = _with_store(tmp_path, _expired_rows, body)
    assert reply["type"] == "restart.windows.ok" and reply["live"] == 0


@pytest.mark.parametrize("missing", ["holds", "v2_screen_leases"])
def test_missing_window_table_is_unreadable_not_clear(tmp_path, missing):
    # A live freeze with another window table absent must never read as clear:
    # the verb refuses, so the CLI exits 1 and the release refuses.
    def seed(conn, now):
        conn.execute("INSERT INTO v2_spawn_admission_hold(host, held_until, reason, set_at) VALUES(?,?,?,?)",
                     ("hostx", now + 600, "live freeze", now))
        conn.execute(f"DROP TABLE {missing}")

    async def body(store):
        from sessions import VerbError
        with pytest.raises(VerbError) as refused:
            await _verb(store)
        return refused.value

    refused = _with_store(tmp_path, seed, body)
    assert refused.code == "restart_windows_unreadable"
