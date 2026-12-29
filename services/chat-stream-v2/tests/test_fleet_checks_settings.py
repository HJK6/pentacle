"""Fleet check settings: stored with the heartbeat settings, changed through the ledger setting path."""
import json
from types import SimpleNamespace

import pytest

from test_desk_heartbeat import OPERATOR
from test_thread_publish_tags import run


def make(h, clock=None):
    from desk_heartbeat import DeskHeartbeat

    server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                             local_host="fixture")
    return DeskHeartbeat(server, **({"clock": clock} if clock else {}))


async def put(h, name, value):
    return await h.ledger.request("setting.set", {"name": name, "value": value}, OPERATOR)


async def get(h, name):
    return (await h.ledger.request("setting.get", {"name": name}, OPERATOR))["value"]


async def rows(h, sql, *params):
    return await h.store.read_feature(lambda c: [tuple(r) for r in c.execute(sql, params)])


def test_only_fleet_defaults_on_with_the_documented_intervals(tmp_path):
    async def body(h):
        feature = make(h)
        status = await feature.fleet.read(OPERATOR)
        checks = {row["key"]: row for row in status["checks"]}
        assert set(checks) == {"fleet", "guidance"}
        assert (checks["fleet"]["mode"], checks["fleet"]["interval_s"], checks["fleet"]["source"]) == ("on", 300, "default")
        assert (checks["guidance"]["mode"], checks["guidance"]["interval_s"]) == ("off", 86400)
        assert checks["fleet"]["next_eval_at"] is None and checks["fleet"]["last_eval_at"] is None
    run(tmp_path, body)


def test_add_change_inspect_by_key_without_a_restart(tmp_path):
    async def body(h):
        feature = make(h)
        await put(h, "check.fleet.mode", "observe")
        await put(h, "check.fleet.interval_s", "600")
        row = next(r for r in (await feature.fleet.read(OPERATOR))["checks"] if r["key"] == "fleet")
        assert (row["mode"], row["interval_s"], row["source"]) == ("observe", 600, "override")
        await put(h, "check.fleet.mode", "on")
        assert await get(h, "check.fleet.mode") == "on"
        assert await get(h, "check.guidance.mode") == "off"
    run(tmp_path, body)


@pytest.mark.parametrize("name,value", [
    ("check.fleet.mode", "passive"), ("check.fleet.mode", "ON"), ("check.fleet.mode", ""),
    ("check.fleet.mode", None), ("check.fleet.interval_s", "0"), ("check.fleet.interval_s", "59"),
    ("check.fleet.interval_s", "86401"), ("check.fleet.interval_s", "1.5"), ("check.fleet.interval_s", "-60"),
    ("check.fleet.interval_s", "1e3"), ("check.fleet.interval_s", " 300"), ("check.fleet.interval_s", None),
    ("check.nope.mode", "on"), ("check.fleet.extra", "on"), ("check.Fleet.mode", "on"),
    ("check.fleet", "on"), ("check..mode", "on"), ("check.fleet.mode.x", "on"), ("check.__proto__.mode", "on"),
])
def test_malformed_values_and_unknown_keys_are_rejected_atomically(tmp_path, name, value):
    async def body(h):
        await put(h, "check.fleet.mode", "observe")
        await put(h, "check.fleet.interval_s", "900")
        before = await rows(h, "SELECT k,v FROM kv WHERE k LIKE 'check.%' ORDER BY k")
        with pytest.raises(ValueError, match="thread_setting_invalid"):
            await put(h, name, value)
        assert await rows(h, "SELECT k,v FROM kv WHERE k LIKE 'check.%' ORDER BY k") == before
    run(tmp_path, body)


def test_unreadable_mode_disables_the_check(tmp_path):
    async def body(h):
        def corrupt(conn):
            with conn:
                conn.execute("INSERT INTO kv(k,v) VALUES ('check.fleet.mode','banana')")
                conn.execute("INSERT INTO kv(k,v) VALUES ('check.fleet.interval_s','7')")
        await h.store.submit(corrupt)
        row = next(r for r in (await make(h).fleet.read(OPERATOR))["checks"] if r["key"] == "fleet")
        assert (row["mode"], row["interval_s"]) == ("off", 300)
    run(tmp_path, body)


def test_remove_stores_off_and_keeps_evidence_and_cursor(tmp_path):
    async def body(h):
        feature = make(h)
        await put(h, "check.fleet.mode", "on")
        await put(h, "check.fleet.interval_s", "120")

        def seed(conn):
            with conn:
                conn.execute("INSERT INTO v2_fleet_check_state(key,cursor,last_eval_at,next_due_at) "
                             "VALUES ('fleet','cursor-1',1000,1120)")
                conn.execute("INSERT INTO v2_fleet_check_evidence(key,pass_id,at,mode,payload_json) "
                             "VALUES ('fleet','p1',1000,'on','{}')")
        await h.store.submit(seed)
        result = await feature.fleet.remove(OPERATOR, "fleet")
        assert result["key"] == "fleet" and result["mode"] == "off" and result["interval_s"] == 300
        assert await rows(h, "SELECT k,v FROM kv WHERE k LIKE 'check.fleet.%'") == [("check.fleet.mode", "off")]
        assert await rows(h, "SELECT cursor FROM v2_fleet_check_state WHERE key='fleet'") == [("cursor-1",)]
        assert await rows(h, "SELECT pass_id FROM v2_fleet_check_evidence") == [("p1",)]
        row = next(r for r in (await feature.fleet.read(OPERATOR))["checks"] if r["key"] == "fleet")
        assert (row["mode"], row["source"], row["cursor"]) == ("off", "override", "cursor-1")
        # Removing an already stopped check is a clean no-op; an unknown key is refused.
        assert (await feature.fleet.remove(OPERATOR, "fleet"))["removed"] is False
        for bad in ("nope", "", "Fleet", None, "fleet.mode"):
            with pytest.raises(ValueError, match="heartbeat_check_unknown"):
                await feature.fleet.remove(OPERATOR, bad)
    run(tmp_path, body)


def test_settings_survive_a_restart_and_checks_disable_independently(tmp_path):
    async def body(h):
        await put(h, "check.fleet.mode", "observe")
        await put(h, "check.guidance.mode", "on")
        replacement = make(h)
        await replacement.initialize()
        modes = {r["key"]: r["mode"] for r in (await replacement.fleet.read(OPERATOR))["checks"]}
        assert modes == {"fleet": "observe", "guidance": "on"}
        await put(h, "check.fleet.mode", "off")
        modes = {r["key"]: r["mode"] for r in (await replacement.fleet.read(OPERATOR))["checks"]}
        assert modes == {"fleet": "off", "guidance": "on"}
        # The outside timer's own setting is untouched by any check change.
        assert await get(h, "heartbeat.mode") == "off"
    run(tmp_path, body)


def test_only_the_operator_and_desk_may_read_or_remove(tmp_path):
    async def body(h):
        feature = make(h)
        seat = {"token_verified": True, "stream_id": "fixture:other", "session_generation": "g"}
        for call in (lambda: feature.fleet.read(seat), lambda: feature.fleet.remove(seat, "fleet"),
                     lambda: feature.fleet.read({}), lambda: feature.fleet.read({"scoped_principal": "x"})):
            with pytest.raises(ValueError, match="heartbeat_unauthorized"):
                await call()
        desk = {"token_verified": True, "stream_id": h.ROOT if hasattr(h, "ROOT") else None,
                "session_generation": h.generation}
        from test_assistant_owed import ROOT
        desk["stream_id"] = ROOT
        assert (await feature.fleet.read(desk))["checks"]
    run(tmp_path, body)
