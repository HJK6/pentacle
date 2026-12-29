import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from websockets.asyncio.client import connect

from test_assistant_owed import ROOT
from test_thread_publish_tags import run


OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:fixture"}


def sample(at, outcome="not_due", reason="off", **fields):
    return {"id": str(uuid4()), "at": at, "stream": ROOT, "outcome": outcome, "reason": reason, **fields}


def test_ping_round_trip_projection_replay_and_rebuild(tmp_path):
    async def body(h):
        from main import assemble_server

        server = assemble_server(host="127.0.0.1", port=0, store=h.store, sessions=None,
                                 local_host="fixture", dot_tls_port=0)
        server.assistant_composite = h.composite
        await server.thread_ledger.initialize()
        feature = server.desk_heartbeat
        await feature.initialize()
        port = await server.bind()
        now = feature.clock()

        def seed_observer(conn):
            host, name = ROOT.split(":", 1)
            observer = {"generation": h.generation, "pane_pid": "4242", "pane_started_at": "fixture",
                        "transcript": {"path": "/fixture", "provider": "claude",
                                       "session_id": "fixture", "file_id": [1, 2]},
                        "extra": "private fixture"}
            with conn:
                conn.execute("UPDATE sessions SET observer_binding=?,jsonl_path=? WHERE host=? AND session_name=?",
                             (json.dumps(observer), "/fixture", host, name))
        await h.store.submit(seed_observer)
        server.local_host = ROOT.split(":", 1)[0]
        beat = sample(now - 100, "confirmed", "landed")
        uncertain = sample(now - 50, "uncertain", "readback_unknown")
        incident = {"id": str(uuid4()), "first_at": now - 20, "reason": "target_invalid",
                    "version": 1, "mail": "intent", "stream": ROOT}
        failure = sample(now - 10, "refused", "target_invalid", failure=incident)
        current = sample(now, failure=incident | {"version": 2, "mail": "sent"})

        async def call(conn, payload):
            identity = str(uuid4())
            await conn.send(json.dumps(dict(payload, request_id=identity)))
            async with asyncio.timeout(3):
                while True:
                    reply = json.loads(await conn.recv())
                    if reply.get("request_id") == identity:
                        return reply

        frame = {"type": "heartbeat.ping", "current": current, "pending": [beat, uncertain, failure],
                 "outage": {"count": 3, "since": now - 200}}
        try:
            url = f"ws://127.0.0.1:{port}"
            async with connect(url, origin="https://browser.invalid") as browser:
                assert (await call(browser, frame))["type"] == "heartbeat.ping.error"
            async with connect(url) as socket:
                assert (await call(socket, {"type": "heartbeat.status"}))["type"] == "heartbeat.status.error"
                for _ in range(2):
                    reply = await call(socket, frame)
                    assert reply["type"] == "heartbeat.ping.ok", reply
                    assert set(reply["desk"]) == {
                        "status", "stream_id", "host", "session_name", "session_generation", "jsonl_path",
                        "observer_binding",
                    }
                    assert set(reply["desk"]["observer_binding"]) == {"generation", "pane_pid", "pane_started_at"}
                    assert set(reply["accepted"]) == {row["id"] for row in (*frame["pending"], current)}
                conflict = frame | {"current": current | {"reason": "busy"}}
                assert (await call(socket, conflict))["error_code"] == "heartbeat_run_conflict"

            status = await feature.status(OPERATOR)
            assert len(status["recent"]) == 4
            assert status["unknown_placement"] == 3
            assert status["last_ping"]["outage"] == frame["outage"]

            def projected(conn):
                return [tuple(row) for row in conn.execute(
                    "SELECT subject_id,entry_kind,detail,json_extract(pointer_json,'$.mail') "
                    "FROM v2_thread_entries ORDER BY detail")]
            expected = [(incident["id"], "failure", "heartbeat", "sent"),
                        (beat["id"], "delivery", "immediate", None),
                        (uncertain["id"], "delivery", "record_only", None)]
            assert await h.store.read_feature(projected) == expected

            def delete_projection(conn):
                with conn:
                    conn.execute("DELETE FROM v2_thread_entries")
            await h.store.submit(delete_projection)
            await server.thread_ledger.request("rebuild", {}, OPERATOR)
            assert await h.store.read_feature(projected) == expected
        finally:
            await server.close()
    run(tmp_path, body)


def test_silence_dedup_is_durable_and_independent_of_pane_liveness(tmp_path):
    async def body(h):
        from desk_heartbeat import DeskHeartbeat

        now = [10_000]
        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite, local_host="fixture")
        feature = DeskHeartbeat(server, clock=lambda: now[0])
        await feature.initialize()
        assert not await feature.tick()
        await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "on"}, OPERATOR)
        now[0] += 899
        assert not await feature.tick()
        now[0] += 1
        assert await feature.tick()
        assert not await feature.tick()
        replacement = DeskHeartbeat(server, clock=lambda: now[0])
        await replacement.initialize()
        now[0] += 900
        assert not await replacement.tick()
        await replacement.ping(sample(now[0]), [], None)
        now[0] += 900
        assert await replacement.tick()
        await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "off"}, OPERATOR)
        assert not await replacement.tick()
        rows = await h.store.read_feature(lambda c: [
            tuple(row) for row in c.execute("SELECT recipient_stream_id,terminal_reason FROM v2_outbound_notices "
                                             "WHERE kind='heartbeat_silence'")])
        assert rows == [(ROOT, "heartbeat_off"), (ROOT, "heartbeat_off")]
    run(tmp_path, body)


def test_reply_settings_always_carry_a_supported_mode_and_integer_threshold(tmp_path):
    async def body(h):
        from desk_heartbeat import DeskHeartbeat

        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger,
                                 assistant_composite=h.composite, local_host="fixture")
        feature = DeskHeartbeat(server)
        for value in ("0", "1441", "1.5", "on", "", None):
            with pytest.raises(ValueError, match="thread_setting_invalid"):
                await h.ledger.request("setting.set", {"name": "heartbeat.idle_minutes", "value": value}, OPERATOR)
        reply = await feature.ping(sample(feature.clock()), [], None)
        assert reply["mode"] == "off" and type(reply["idle_minutes"]) is int and reply["idle_minutes"] == 60
        await h.ledger.request("setting.set", {"name": "heartbeat.idle_minutes", "value": "1440"}, OPERATOR)
        await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "on"}, OPERATOR)
        reply = await feature.ping(sample(feature.clock()), [], None)
        assert reply["mode"] == "on" and type(reply["idle_minutes"]) is int and reply["idle_minutes"] == 1440
    run(tmp_path, body)


@pytest.mark.asyncio
async def test_wait_ready_value_error_does_not_end_loop(monkeypatch):
    import desk_heartbeat

    calls = []

    class Ledger:
        async def wait_ready(self):
            calls.append("wait")
            if len(calls) == 1:
                raise ValueError("thread_ledger_unavailable")
            return True

    heartbeat = desk_heartbeat.DeskHeartbeat(SimpleNamespace(store=None, thread_ledger=Ledger()))
    ticked = asyncio.Event()

    async def tick():
        ticked.set()

    async def no_wait(idle_s):
        await asyncio.sleep(0)

    monkeypatch.setattr(heartbeat, "tick", tick)
    monkeypatch.setattr(heartbeat.wake, "wait", no_wait)
    loop = asyncio.create_task(heartbeat.run_forever())
    try:
        await asyncio.wait_for(ticked.wait(), 2)
        assert calls == ["wait", "wait"] and not loop.done()
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


TIMER = {"version": 2, "modes": ["on", "off", "passive"]}


def test_installed_observer_defaults_only_for_a_local_desk_and_preserves_off(tmp_path):
    from desk_heartbeat import DeskHeartbeat

    async def body(h):
        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                                 local_host="remote")
        feature = DeskHeartbeat(server)
        await feature.initialize()
        observer = {"version": 2, "modes": ["off", "passive"]}

        async def mode(timer=observer):
            return (await feature.ping(sample(feature.clock()), [], None, timer))["mode"]

        assert await mode() == "off"
        server.local_host = ROOT.split(":", 1)[0]
        server.assistant_composite = None
        assert await mode() == "off"
        server.assistant_composite = h.composite
        assert await mode(None) == "off"
        assert await mode(dict(observer, version=1)) == "off"
        assert await mode(TIMER) == "off"  # A mail-capable manual timer still requires consent.
        assert await mode() == "passive"
        assert (await feature.status(OPERATOR))["mode"] == "passive"
        assert await h.store.get("heartbeat.mode") is None
        server.local_host = "remote"
        assert (await feature.status(OPERATOR))["mode"] == "off"
        server.local_host = ROOT.split(":", 1)[0]
        stamp = feature.clock()
        for at in (stamp - 901, stamp + 901):
            await h.store.put("heartbeat.timer", json.dumps(dict(observer, at=at)))
            assert (await feature.status(OPERATOR))["mode"] == "off"
        assert await mode() == "passive"
        await h.store.put("heartbeat.mode", "damaged")
        assert await mode() == "off"
        assert await h.store.get("heartbeat.mode") == "damaged"
        await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "off"}, OPERATOR)
        assert await mode() == "off"
        assert (await feature.status(OPERATOR))["mode"] == "off"
        await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "on"}, OPERATOR)
        assert await mode() == "on"
        assert await h.store.get("heartbeat.mode") == "on"

    run(tmp_path, body)


def test_observer_command_checks_local_desk_without_waking_or_mailing(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys

    from main import assemble_server

    async def body(h):
        host, name = ROOT.split(":", 1)
        server = assemble_server(host="127.0.0.1", port=0, store=h.store, sessions=None,
                                 local_host=host, dot_tls_port=0)
        server.assistant_composite = h.composite
        await server.thread_ledger.initialize()
        feature = server.desk_heartbeat
        await feature.initialize()
        port = await server.bind()
        transcript = tmp_path / "example.jsonl"
        transcript.write_text("{}\n")
        start = subprocess.check_output(["ps", "-p", str(os.getpid()), "-o", "lstart="],
                                        text=True, env={**os.environ, "LC_ALL": "C"}).strip()

        def seed(conn):
            observer = {"generation": h.generation, "pane_pid": str(os.getpid()), "pane_started_at": start,
                        "transcript": {"path": str(transcript)}}
            with conn:
                conn.execute("UPDATE sessions SET observer_binding=?,jsonl_path=? WHERE host=? AND session_name=?",
                             (json.dumps(observer), str(transcript), host, name))

        async def tick():
            script = Path(__file__).resolve().parents[1] / "tools" / "desk_heartbeat.py"
            result = await asyncio.to_thread(subprocess.run,
                [sys.executable, "-B", str(script), "--observe-port", str(port)],
                env={"HOME": str(tmp_path), "PATH": os.defpath}, capture_output=True, timeout=20)
            assert result.returncode == 0, result.stderr
            return await feature.status(OPERATOR)

        try:
            await h.store.submit(seed)
            status = await tick()
            assert status["timer"]["modes"] == ["off", "passive"]
            assert status["mode"] == "passive" and status["coverage"] == "local"
            assert status["recent"][0]["reason"] == "healthy"
            assert status["recent"][0]["stream"] == ROOT

            async def read_mode():
                result = await server.thread_ledger.request("setting.get", {"name": "heartbeat.mode"}, OPERATOR)
                return result["value"]

            assert await read_mode() == "passive"
            server.local_host = "remote"
            assert await read_mode() == "off"
            server.local_host = host
            transcript.unlink()
            status = await tick()
            assert status["recent"][0]["reason"] == "target_invalid"
            await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "off"}, OPERATOR)
            after = await tick()
            assert after["mode"] == "off" and len(after["recent"]) == len(status["recent"]) + 1
            assert all(r["outcome"] in {"not_due", "refused"} and "failure" not in r for r in after["recent"])
            assert after["unknown_placement"] == 0
        finally:
            await server.close()

    run(tmp_path, body)


def test_passive_needs_a_recent_ping_from_a_passive_capable_timer(tmp_path):
    async def body(h):
        from desk_heartbeat import DeskHeartbeat

        now = [10_000]
        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                                 local_host="fixture")
        feature = DeskHeartbeat(server, clock=lambda: now[0])
        await feature.initialize()

        async def passive():
            return await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "passive"}, OPERATOR)

        with pytest.raises(ValueError, match="heartbeat_timer_upgrade_required"):
            await passive()
        await feature.ping(sample(now[0]), [], None)
        with pytest.raises(ValueError, match="heartbeat_timer_upgrade_required"):
            await passive()
        await feature.ping(sample(now[0]), [], None, {"version": 1, "modes": ["on", "off"]})
        with pytest.raises(ValueError, match="heartbeat_timer_upgrade_required"):
            await passive()
        for invalid in ({"version": 2}, {"version": 0, "modes": ["on"]}, {"version": 2, "modes": ["later"]},
                        {"version": 2, "modes": []}, {"version": True, "modes": ["on"]}):
            with pytest.raises(ValueError, match="heartbeat_timer_invalid"):
                await feature.ping(sample(now[0]), [], None, invalid)

        import time as clock
        stale = clock.time() - 901

        def age(conn):
            with conn:
                conn.execute("UPDATE kv SET v=? WHERE k='heartbeat.timer'",
                             (json.dumps(TIMER | {"at": stale}),))
        await feature.ping(sample(now[0]), [], None, TIMER)
        await h.store.submit(age)
        with pytest.raises(ValueError, match="heartbeat_timer_upgrade_required"):
            await passive()
        now[0] = clock.time()
        await feature.ping(sample(now[0]), [], None, TIMER | {"version": 3})
        assert (await passive())["value"] == "passive"
        status = await feature.status(OPERATOR)
        assert status["mode"] == "passive" and status["timer"]["version"] == 3
        assert status["timer"]["modes"] == TIMER["modes"]
        reply = await feature.ping(sample(now[0]), [], None, TIMER)
        assert reply["mode"] == "passive"
        with pytest.raises(ValueError, match="thread_setting_invalid"):
            await h.ledger.request("setting.set", {"name": "thread.filing.enabled", "value": "passive"}, OPERATOR)

        # Passive keeps the daemon's own timer-silence notice.
        now[0] += 900
        assert await feature.tick()
        assert not await feature.tick()
        await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "on"}, OPERATOR)
        assert (await feature.ping(sample(now[0]), [], None))["mode"] == "on"
    run(tmp_path, body)


def test_old_daemon_reads_a_stored_passive_as_off(tmp_path):
    async def body(h):
        import thread_tags as tags

        def store_passive(conn):
            with conn:
                conn.execute("INSERT INTO kv(k,v) VALUES ('heartbeat.mode','passive') "
                             "ON CONFLICT(k) DO UPDATE SET v=excluded.v")
        await h.store.submit(store_passive)
        original = tags.setting_value

        def old_reader(name, value):
            if name == tags.HEARTBEAT_MODE and value == "passive":
                raise ValueError("thread_setting_invalid")
            return original(name, value)
        tags.setting_value = old_reader
        try:
            assert await h.store.read_feature(lambda conn: tags.setting(conn, tags.HEARTBEAT_MODE)) == "off"
        finally:
            tags.setting_value = original
        assert await h.store.read_feature(lambda conn: tags.setting(conn, tags.HEARTBEAT_MODE)) == "passive"
    run(tmp_path, body)


def test_reply_reports_coverage_and_only_a_silent_unanswered_operator_dispatch(tmp_path):
    async def body(h):
        from desk_heartbeat import DeskHeartbeat
        from test_assistant_owed import UNFILED, reply as publication

        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                                 local_host="elsewhere")
        feature = DeskHeartbeat(server)
        await feature.initialize()

        async def ping():
            return await feature.ping(sample(feature.clock()), [], None, TIMER)

        assert (await ping())["coverage"] == "remote"
        server.local_host = ROOT.split(":", 1)[0]
        assert (await ping())["coverage"] == "unverified"

        def seed_observer(conn):
            host, name = ROOT.split(":", 1)
            observer = {"generation": h.generation, "pane_pid": "4242", "pane_started_at": "fixture",
                        "transcript": {"path": "/fixture"}}
            with conn:
                conn.execute("UPDATE sessions SET observer_binding=?,jsonl_path=? WHERE host=? AND session_name=?",
                             (json.dumps(observer), "/fixture", host, name))
        await h.store.submit(seed_observer)
        first = await ping()
        assert first["coverage"] == "local" and first["dispatch"] is None

        route = await h.route("operator-1")
        marker = (await ping())["dispatch"]
        assert set(marker) == {"id", "delivered_at"} and marker["id"] == route["dispatch_id"]
        assert abs(marker["delivered_at"] - feature.clock()) < 60
        # The delivered user turn alone is not desk work.
        await h.dispatch_user(route, "user-1")
        assert (await ping())["dispatch"]["id"] == route["dispatch_id"]
        await h.ingest("ASSIST_TEXT", "Working on it", "assistant-1")
        assert (await ping())["dispatch"] is None

        second = await h.route("operator-2")
        assert (await ping())["dispatch"]["id"] == second["dispatch_id"]
        await h.composite.publish(publication(h, second, owes="none", **UNFILED), actor_stream_id=ROOT)
        assert (await ping())["dispatch"] is None

        third = await h.route("operator-3")

        def as_peer(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET actor_stream_id='peer:other' "
                             "WHERE dispatch_id=?", (third["dispatch_id"],))
        await h.store.submit(as_peer)
        assert (await ping())["dispatch"] is None
    run(tmp_path, body)


def test_outside_incidents_record_their_own_failure_titles(tmp_path):
    async def body(h):
        from desk_heartbeat import DeskHeartbeat

        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                                 local_host="fixture")
        feature = DeskHeartbeat(server)
        await feature.initialize()
        now = feature.clock()
        carriers = []
        for reason in ("daemon_unreachable", "dispatch_unanswered", "choice_wait"):
            incident = {"id": str(uuid4()), "first_at": now - 30, "reason": reason,
                        "version": 1, "mail": "sent", "stream": ROOT}
            carriers.append(sample(now - 10, reason="incident", failure=incident))
        await feature.ping(sample(now, reason="healthy"), carriers, None, TIMER)
        rows = await h.store.read_feature(lambda conn: sorted(tuple(row) for row in conn.execute(
            "SELECT opening_words,json_extract(pointer_json,'$.reason') FROM v2_thread_entries "
            "WHERE subject_kind='heartbeat_failure'")))
        assert rows == [("A choice is holding an operator message", "choice_wait"),
                        ("Heartbeat could not reach the daemon", "daemon_unreachable"),
                        ("Operator dispatch is unanswered", "dispatch_unanswered")]
        with pytest.raises(ValueError, match="heartbeat_run_invalid"):
            await feature.ping(sample(now, "refused", "daemon_unreachable"), [], None)
    run(tmp_path, body)


def test_a_silent_dispatch_behind_many_worked_ones_is_still_reported(tmp_path):
    async def body(h):
        from desk_heartbeat import DeskHeartbeat

        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                                 local_host="fixture")
        feature = DeskHeartbeat(server)
        await feature.initialize()
        for index in range(25):
            await h.route(f"worked-{index}")
            await h.ingest("ASSIST_TEXT", f"Working on {index}", f"assistant-{index}")
        fresh = await h.route("silent")
        marker = (await feature.ping(sample(feature.clock()), [], None, TIMER))["dispatch"]
        assert marker is not None and marker["id"] == fresh["dispatch_id"]
    run(tmp_path, body)


def test_a_legacy_or_wrong_version_ping_withdraws_the_passive_proof(tmp_path):
    async def body(h):
        from desk_heartbeat import DeskHeartbeat

        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                                 local_host="fixture")
        feature = DeskHeartbeat(server)
        await feature.initialize()

        async def passive():
            return await h.ledger.request("setting.set", {"name": "heartbeat.mode", "value": "passive"}, OPERATOR)

        await feature.ping(sample(feature.clock()), [], None, TIMER)
        # The loaded timer was rolled back: its next ping carries no report.
        await feature.ping(sample(feature.clock()), [], None)
        assert (await feature.status(OPERATOR))["timer"] is None
        with pytest.raises(ValueError, match="heartbeat_timer_upgrade_required"):
            await passive()
        await feature.ping(sample(feature.clock()), [], None, {"version": 1, "modes": ["on", "off", "passive"]})
        with pytest.raises(ValueError, match="heartbeat_timer_upgrade_required"):
            await passive()
        await feature.ping(sample(feature.clock()), [], None, TIMER)
        assert (await passive())["value"] == "passive"
    run(tmp_path, body)


def test_an_aged_dispatch_is_judged_by_desk_work_not_by_age(tmp_path):
    async def body(h):
        from datetime import datetime, timedelta, timezone

        from desk_heartbeat import DeskHeartbeat

        server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                                 local_host="fixture")
        feature = DeskHeartbeat(server)
        await feature.initialize()
        aged = await h.route("aged")
        landed = datetime.now(timezone.utc) - timedelta(hours=25)

        def age(conn):
            route = json.loads(conn.execute("SELECT route_json FROM v2_assistant_composite_routes "
                                            "WHERE dispatch_id=?", (aged["dispatch_id"],)).fetchone()[0])
            route["timings"]["landed_at"] = landed.isoformat().replace("+00:00", "Z")
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET route_json=? WHERE dispatch_id=?",
                             (json.dumps(route), aged["dispatch_id"]))
        await h.store.submit(age)
        newer = await h.route("newer")

        async def marker():
            return (await feature.ping(sample(feature.clock()), [], None, TIMER))["dispatch"]

        # A desk silent since the aged dispatch is one silent period; its oldest message stands for it.
        assert (await marker())["id"] == aged["dispatch_id"]
        assert abs((await marker())["delivered_at"] - landed.timestamp()) < 1
        # Desk work after both clears them, however old; a later silent message is then reported.
        await h.ingest("ASSIST_TEXT", "Working", "assistant-aged")
        assert await marker() is None
        latest = await h.route("latest")
        assert (await marker())["id"] == latest["dispatch_id"] != newer["dispatch_id"]
    run(tmp_path, body)
