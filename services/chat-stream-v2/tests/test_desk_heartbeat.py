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
