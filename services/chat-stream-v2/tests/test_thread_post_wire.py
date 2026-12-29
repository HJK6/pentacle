"""Exercise the narrow lead post through the CLI, transport and live seat moves."""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
import sys
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.client import connect

from store import STREAM_TOKEN_HASH_VERSION
from test_assistant_recovery_command import CHAT, OLD
import test_thread_lead_moves as moves
from test_thread_registry import OPERATOR, command, timeline

VERB = "thread_ledger.thread.post"
MODE = "thread.lead.publish.mode"


async def mode(h, value):
    await h.ledger.request("setting.set", {"name": MODE, "value": value}, OPERATOR)


async def grant(h, seat):
    token = "fixture-post-" + seat[1]
    assert await h.store.grant_stream_token(
        *seat[0].split(":"), hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION) == "ok"
    return token


@asynccontextmanager
async def daemon(tmp_path, *, front_desk=False):
    async with moves.journey(tmp_path, front_desk=front_desk) as h:
        h.ledger = h.composite.thread_ledger = h.server.thread_ledger
        await h.ledger.initialize()
        h.composite.sessions = h.server.sessions
        h.composite.broadcast = AsyncMock()
        h.composite.reply_push = AsyncMock()
        await moves.set_lead(h)
        h.url = f"ws://127.0.0.1:{h.gateway.port}"
        h.token = await grant(h, h.source)
        yield h


async def cli(h, seat, token, key, *, status=False, error=None, extra=()):
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": seat[0], "AGENT_ORCH_STREAM_TOKEN": token,
           "AGENT_ORCH_WS_URL": h.url, "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", "thread-ledger", "thread", "post", h.thread,
        "--key", key, "--message", "Update " + key, "--json", *extra, *(["--status"] if status else []),
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 15)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == (1 if error else 0), (out, err)
    result = json.loads(out)
    assert result["type"] == VERB + (".error" if error else ".ok")
    assert result.get("error_code") == error
    return result


def snapshot(conn):
    return {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table)]
            for table in ("session_event_tail", "v2_assistant_composite_publications", "v2_thread_entries",
                          "v2_thread_tags", "v2_assistant_composite_routes", "v2_outbound_notices")}


@pytest.mark.asyncio
async def test_lead_posts_then_replacement_takes_over(tmp_path):
    async with daemon(tmp_path) as h:
        await mode(h, "post")
        before = await h.store.submit(snapshot)
        physical = "thread:" + h.thread
        preview = h.server.sessions.get(CHAT).get("last_text")
        for key, kind in [("first", "prose"), ("second", "status")]:
            previous = await timeline(h, h.thread)
            result = await cli(h, h.source, h.token, key, status=kind == "status")
            publication = f"thread-post:{h.thread}:{key}"
            assert result["duplicate"] is False and result["publication_key"] == publication
            row = await h.store.submit(lambda c: dict(c.execute("""
                SELECT p.*, e.event_json FROM v2_assistant_composite_publications p
                JOIN session_event_tail e USING(event_id) WHERE publication_key=?""", (publication,)).fetchone()))
            assert row["dispatch_id"] == "" and row["reply_to_message_id"] is None
            assert row["publish_kind"] == kind and row["event_id"] == result["event_id"]
            writer = {"stream_id": h.source[0], "generation": h.source[1]}
            assert json.loads(row["canonical_payload_json"]) == {
                "composite_stream_id": physical, "message": "Update " + key, "publish_kind": kind,
                "thread_id": h.thread, "published_by": writer}
            event = json.loads(row["event_json"])
            assert event["kind"] == "ASSIST_TEXT" and event["stream_id"] == row["stream_id"] == physical
            assert event["text"] == "Update " + key and event["publish_kind"] == kind
            assert event["reply_to_message_id"] is None and not event["raw"]["dispatch_id"]
            raw = event["raw"]
            assert raw["thread"] == {"id": h.thread, "title": "A"}
            assert raw["actor_stream_id"] == h.source[0] and raw["published_by"] == writer
            assert "actor_generation" not in raw
            h.composite.broadcast.assert_not_awaited()
            assert h.server.sessions.get(CHAT).get("last_text") == preview
            assert not await h.store.fetch_session_event_tail(CHAT, limit=10)
            added, = [item for item in await timeline(h, h.thread) if item not in previous]
            assert added["subject_id"] == publication and added["author"] == h.source[0]
            assert added["entry_kind"] == "publication"
        after = await h.store.submit(snapshot)
        for table in ("session_event_tail", "v2_assistant_composite_publications", "v2_thread_entries",
                      "v2_thread_tags"):
            assert len(after[table]) == len(before[table]) + 2
        for table in ("v2_assistant_composite_routes", "v2_outbound_notices"):
            assert after[table] == before[table]
        assert not await h.store.fetch_session_event_tail(OLD, limit=10)
        replacement = await moves.seat(h, "replacement")
        token = await grant(h, replacement)
        await command(h, "lead.set", h.thread, stream=replacement[0])
        before = await h.store.submit(snapshot)
        await cli(h, h.source, h.token, "third", error="thread_lead_unverified")
        assert await h.store.submit(snapshot) == before
        assert not (await cli(h, replacement, token, "third"))["duplicate"]
        h.composite.reply_push.assert_not_awaited()


@asynccontextmanager
async def connected(h):
    async with connect(h.url) as ws, asyncio.timeout(15):
        await ws.recv()
        await ws.send(json.dumps({"type": "hello", "client": "fixture-ledger", "from_stream_id": h.source[0],
                                  "stream_token": h.token, "subscribe": {"mode": "rpc", "snapshot": False}}))
        while json.loads(await ws.recv())["type"] != "ready":
            continue

        async def request(fields):
            await ws.send(json.dumps({"type": VERB, "request_id": "check", **fields}))
            while True:
                response = json.loads(await ws.recv())
                if response.get("request_id") == "check":
                    return response

        yield request


@pytest.mark.asyncio
async def test_request_fields_and_first_refusal(tmp_path):
    async with daemon(tmp_path) as h, connected(h) as request:
        settings = await h.ledger.request("setting.get", {"name": MODE}, OPERATOR)
        assert settings["value"] == "reply"
        await mode(h, "off")
        for invalid in ["on", "", 1]:
            with pytest.raises(ValueError, match="^thread_setting_invalid$"):
                await mode(h, invalid)
        valid = {"thread_id": h.thread, "key": "post", "message": "Hello"}
        before = await h.store.submit(snapshot)
        assert (await request({}))["error_code"] == "thread_lead_publish_off"
        await mode(h, "post")
        for field, value in [
            ("key", ""), ("key", "two words"), ("key", "a\tb"), ("key", "x" * 121), ("key", 123),
            ("message", ""), ("message", 123), ("thread_id", 1), ("status", 1), ("status", None),
            ("dispatch_id", "x"), ("reply_to_message_id", "x"), ("attachment_ids", []), ("arbitrary", None),
            ("actor_stream_id", h.source[0]), ("published_by", {}), ("tags", []),
        ]:
            result = await request(valid | {field: value})
            assert result["error_code"] == "thread_post_invalid" and field in result["error"], result
        for missing in valid:
            result = await request({k: v for k, v in valid.items() if k != missing})
            assert result["error_code"] == "thread_post_invalid" and missing in result["error"]
        unknown = valid | {"thread_id": "thr-" + "0" * 32}
        assert (await request(unknown | {"key": 1}))["error_code"] == "thread_post_invalid"
        assert (await request(unknown))["error_code"] == "thread_unregistered"
        assert await h.store.submit(snapshot) == before
        h.composite.broadcast.assert_not_awaited()
        # Transport strips client-injected internal fields, then supplies real auth.
        result = await request(valid | {"key": "x" * 120, "_auth_context": {"stream_id": OLD}})
        assert result["type"] == VERB + ".ok", result


@pytest.mark.asyncio
async def test_current_open_lead_required(tmp_path):
    async with daemon(tmp_path) as h:
        await mode(h, "post")
        other = (await command(h, "open", title="Other"))["thread_id"]

        async def refused(error, identity=h.thread, caller=None):
            before = await h.store.submit(snapshot)
            with pytest.raises(ValueError, match=f"^{error}$"):
                await command(h, "post", identity, key="key", message="Text",
                              caller=moves.auth(h.source) if caller is None else caller)
            assert await h.store.submit(snapshot) == before

        for caller in [OPERATOR, {}, moves.auth(h.source) | {"token_verified": False},
                       moves.auth(h.source) | {"dot_principal": True},
                       moves.auth(h.source) | {"scoped_principal": True}]:
            await refused("thread_lead_unverified", caller=caller)
        await refused("thread_lead_unverified", identity=other)
        await command(h, "lead.clear", h.thread)
        await refused("thread_lead_unverified")
        await moves.set_lead(h)
        await moves.reopen_source(h)
        token = await grant(h, h.source)
        before = await h.store.submit(snapshot)
        await cli(h, h.source, token, "fresh", error="thread_lead_unverified")
        assert await h.store.submit(snapshot) == before
        for action in ("park", "finish"):
            await command(h, action, h.thread)
            await refused("thread_not_open")
        h.composite.broadcast.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["off", "post"])
@pytest.mark.parametrize("change", ["retire", "reopen"])
async def test_transport_refusal_precedes_mode(tmp_path, monkeypatch, setting, change):
    async with daemon(tmp_path) as h, connected(h) as request:
        await mode(h, setting)
        if change == "retire":
            await moves.move(h, "transfer", with_lane=False)
            expected = "authority_retired"
        else:
            # Change generation after the token was resolved but before the
            # transport checked it. A new token would test a different case.
            check = h.store.require_current_actor

            async def reopen(stream, generation):
                assert (stream, generation) == h.source
                monkeypatch.setattr(h.store, "require_current_actor", check)
                await moves.reopen_source(h)
                before.update(await h.store.submit(snapshot))  # Includes the close notice.
                await check(stream, generation)

            monkeypatch.setattr(h.store, "require_current_actor", reopen)
            expected = "actor_generation_changed"
        before = await h.store.submit(snapshot)
        result = await request({"thread_id": h.thread, "message": "Test", "key": "k"})
        assert result["error_code"] == expected, result
        assert await h.store.submit(snapshot) == before
        h.composite.broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_handoff_follows_seat(tmp_path):
    async with daemon(tmp_path) as h:
        await mode(h, "post")
        successor = await moves.move(h, "handoff", with_lane=False)
        before = await h.store.submit(snapshot)
        with pytest.raises(ValueError, match="^thread_lead_unverified$"):
            await command(h, "post", h.thread, caller=moves.auth(h.source), key="move", message="Done")
        assert await h.store.submit(snapshot) == before
        await cli(h, successor, await grant(h, successor), "move")
        entry, = await timeline(h, h.thread, kind="publication")
        assert entry["author"] == successor[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("change,error", [
    ("replace", "thread_lead_unverified"), ("clear", "thread_lead_unverified"),
    ("park", "thread_not_open"), ("disable", "thread_lead_publish_off"),
    ("close", "thread_lead_unverified"), ("control", None),
])
async def test_recheck_at_writer_admission(tmp_path, monkeypatch, change, error):
    async with daemon(tmp_path) as h:
        await mode(h, "post")
        write = h.ledger.write
        before = {}

        async def interpose(mutate):
            monkeypatch.setattr(h.ledger, "write", write)
            if change == "replace":
                other = await moves.seat(h, "other")
                await command(h, "lead.set", h.thread, stream=other[0])
            elif change == "clear":
                await command(h, "lead.clear", h.thread)
            elif change == "park":
                await command(h, "park", h.thread)
            elif change == "disable":
                await mode(h, "off")
            elif change == "close":
                await h.server.sessions.close("node-a", "source", operator_confirm=True)
                await moves.assert_recorded(h, h.source, False)
            before.update(await h.store.submit(snapshot))
            return await write(mutate)

        monkeypatch.setattr(h.ledger, "write", interpose)
        attempt = command(h, "post", h.thread, key="key", message="At write", caller=moves.auth(h.source))
        if error:
            with pytest.raises(ValueError, match=f"^{error}$"):
                await attempt
            assert await h.store.submit(snapshot) == before
            h.composite.broadcast.assert_not_awaited()
        else:
            assert not (await attempt)["duplicate"]
            assert before and await h.store.submit(snapshot) != before


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_one_transaction_through_publication_and_filing(tmp_path, monkeypatch, fail):
    import thread_lead_publish as publish
    import thread_leads
    import thread_tags as tags

    async with daemon(tmp_path) as h:
        await mode(h, "post")
        before = await h.store.submit(snapshot)
        preview = h.server.sessions.get(CHAT).get("last_text")
        write = h.ledger.write
        statements = []
        connections = []

        async def trace_write(fn):
            def traced(conn):
                conn.set_trace_callback(statements.append)
                try:
                    return fn(conn)
                finally:
                    conn.set_trace_callback(None)
            return await write(traced)

        def observe(module, name):
            original = getattr(module, name)

            def observed(conn, *args, **kwargs):
                assert conn.in_transaction
                connections.append((name, conn))
                if name == "_record_publication_conn":
                    assert "actor_stream_id" not in kwargs and "actor_generation" not in kwargs
                result = original(conn, *args, **kwargs)
                if name == "apply_tag":
                    assert result["origin"] == "publish" and result["target_id"] == h.thread
                    current = snapshot(conn)
                    for table in ("session_event_tail", "v2_assistant_composite_publications",
                                  "v2_thread_entries", "v2_thread_tags"):
                        assert len(current[table]) == len(before[table]) + 1
                    if fail:
                        raise RuntimeError("forced tag failure")
                return result

            monkeypatch.setattr(module, name, observed)

        monkeypatch.setattr(h.ledger, "write", trace_write)
        observe(thread_leads, "current_lead")
        observe(thread_leads, "seat_active")
        observe(publish, "_record_publication_conn")
        observe(tags, "apply_tag")
        attempt = command(h, "post", h.thread, caller=moves.auth(h.source), key="txn", message="Committed")
        if fail:
            with pytest.raises(RuntimeError, match="forced tag failure"):
                await attempt
            assert await h.store.submit(snapshot) == before
            assert h.server.sessions.get(CHAT).get("last_text") == preview
            h.composite.broadcast.assert_not_awaited()
        else:
            assert not (await attempt)["duplicate"]
            assert h.server.sessions.get(CHAT).get("last_text") == preview
            h.composite.broadcast.assert_not_awaited()
            saved, = await timeline(h, h.thread, kind="publication", full=True)
            assert saved["text"] == "Committed"
        # Resolving the advertised destination also verifies the current lead.
        names = [name for name, _ in connections]
        assert names[:2] == ["current_lead", "seat_active"]
        assert set(names[2:-2]) <= {"current_lead", "seat_active"}
        assert names[-2:] == ["_record_publication_conn", "apply_tag"]
        assert len({conn for _, conn in connections}) == 1
        assert [sql for sql in statements if sql.startswith(("BEGIN", "COMMIT", "ROLLBACK"))] == [
            "BEGIN IMMEDIATE", "ROLLBACK" if fail else "COMMIT"]
        assert statements[0] == "BEGIN IMMEDIATE"
        for fact in (MODE, "FROM v2_threads", "FROM v2_host_transfer_retirements"):
            assert any(fact in sql for sql in statements[1:-1])
