"""Run the instructions printed by the daemon, including recovery after silence."""
import asyncio
from datetime import datetime
import json
import os
import shlex
import sys
from unittest.mock import AsyncMock

import pytest

from assistant_lane_rulings import AssistantLaneRulings
from store_routing import _classified_set_digest
from test_assistant_recovery_command import CHAT, OLD
from test_assistant_transfer_route_continuity import admit_landed
from test_thread_lead_moves import auth, move
from test_thread_post_wire import daemon, grant
from test_thread_registry import command, timeline
from test_thread_replies import DELIVERY, ENFORCE, MODE, notices, setting, tick

BODY = "Please check the entire request, including all context after the eightieth character.\nSecond line."


def assert_return_reference(notice, thread, reason):
    body = notice["body"]
    assert notice["notice_id"] == "thread_lead_return:input-first"
    assert f"Thread {thread}" in body.splitlines()
    assert f"Message first returned to you ({reason}). Lead acknowledged: no" in body.splitlines()
    assert "A final answer is still due, even after acknowledgment." in body.splitlines()
    assert all(line not in body for line in BODY.splitlines())


async def setup(h):
    h.desk = OLD, (await h.store.fetch_session(*OLD.split(":")))["session_generation"]
    h.desk_token = await grant(h, h.desk)
    h.service = AssistantLaneRulings(h.server)
    await h.store.put("assistant.strict_publication.enabled", "on")
    for name, value in [("thread.tags.required", "on"), (ENFORCE, "on"), (MODE, "reply")]:
        await setting(h, name, value)
    await setting(h, DELIVERY, "on")
    h.inputs = {"first": {"tags": ["thread:" + h.thread, "issue"]}}
    route = await admit_landed(h.store, h.composite, seat=OLD, generation=h.desk[1], input_id="first",
                               dispatch_id="input-first", text=BODY, principal="operator:" + h.gateway.ceremony.cid)
    h.landed = datetime.fromisoformat(json.loads(route["route_json"])["timings"]["landed_at"]).timestamp()


async def cli(h, printed, *, stdin=None, error=None, lead=False):
    seat, token = (h.source, h.token) if lead else (h.desk, h.desk_token)
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"], "HOME": os.environ["HOME"],
           "AGENT_ORCH_STREAM_ID": seat[0], "AGENT_ORCH_STREAM_TOKEN": token, "AGENT_ORCH_WS_URL": h.url,
           "AGENT_ORCH_HOST_ID": "node-a"}
    args = shlex.split(printed)
    assert args[0] == "agent-orch"
    if lead:
        args.append("--json")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", *args[1:], env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(stdin).encode() if stdin else None), 15)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == (1 if error else 0), (out, err)
    result = json.loads(out)
    assert result.get("error_code") == error, result
    return result


async def delegate(h):
    await setup(h)
    view = await cli(h, f"agent-orch assistant pending-replies --composite-stream-id {CHAT} --dispatch-id input-first")
    result = await cli(h, view["classify_command"], stdin=h.inputs)
    assert result["status"] == "committed" and result["pass"]["members"] == []
    assert result["delegated"][0]["thread_id"] == h.thread
    copy, = await notices(h, "thread_delivery")
    return [line for line in copy["body"].splitlines() if line.startswith("agent-orch thread-ledger thread reply")]


@pytest.mark.asyncio
async def test_acknowledge_retry_and_finish_from_printed_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        ack, final = await delegate(h)
        writer = dict(stream_id=h.source[0], generation=h.source[1])
        h.composite.refresh_activity = AsyncMock(wraps=h.composite.refresh_activity)
        for command_line, state, title in [(ack, "acknowledged", "A"), (final, "final", "acknowledged")]:
            line = command_line.replace("<text>", "My " + state)
            result = await cli(h, line, lead=True)
            key = "publish:input-first" + (":ack" if state == "acknowledged" else "")
            assert result["publication_key"] == key and not result["duplicate"]
            row = await h.store.submit(lambda c: c.execute("""SELECT p.*,e.event_json
                FROM v2_assistant_composite_publications p JOIN session_event_tail e USING(event_id)
                WHERE publication_key=?""", (key,)).fetchone())
            payload, event = json.loads(row["canonical_payload_json"]), json.loads(row["event_json"])
            assert event["raw"]["actor_stream_id"] == h.source[0] and event["raw"]["published_by"] == writer
            assert "actor_generation" not in event["raw"]
            assert event["raw"]["thread"] == dict(id=h.thread, title=title)
            assert payload["published_by"] == writer and payload["response_state"] == state
            if state == "acknowledged":
                assert payload["classified_set"] == _classified_set_digest(h.inputs["first"]["tags"])
            else:
                assert "classified_set" not in payload
            assert h.server.sessions.get(CHAT)["last_text"] == "My " + state
            h.composite.refresh_activity.assert_awaited()
            h.composite.refresh_activity.reset_mock()
            frame = {"type": "chat.event", "event": event | {"daemon_seq": row["event_id"]}}
            h.composite.broadcast.assert_any_await(frame)
            await command(h, "rename", h.thread, title=state)
            await h.composite.publish(dict(request_id="newer-" + state, composite_stream_id=CHAT,
                publish_kind="prose", message="Newer " + state, note_type="result", ref="message:first",
                tags=["management"], _auth_context=auth(h.desk)), actor_stream_id=OLD)
            before = await timeline(h, h.thread)
            h.composite.broadcast.reset_mock()
            replay = await cli(h, line, lead=True)
            assert replay["duplicate"] and replay["event_id"] == result["event_id"]
            h.composite.broadcast.assert_any_await(frame)
            assert h.server.sessions.get(CHAT)["last_text"] == "Newer " + state
            assert await timeline(h, h.thread) == before
            await cli(h, line + "x", lead=True, error="thread_reply_conflict")
            assert h.composite.reply_push.await_count == int(state == "final")
        rows = [entry for entry in await timeline(h, h.thread) if entry["entry_kind"] == "publication"]
        assert len(rows) == 2 and all(r["author"] == h.source[0] for r in rows)
        await tick(h, 400)
        assert not await notices(h, "thread_lead_return")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["reclassify", "ack_first", "direct"])
async def test_return_and_assistant_commands(tmp_path, monkeypatch, path):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        _, final = await delegate(h)
        if path == "direct":
            await setting(h, ENFORCE, "off")
        await tick(h, 299)
        assert not await notices(h, "thread_lead_return")
        await tick(h, 300)
        notice, = await notices(h, "thread_lead_return")
        assert notice["recipient_stream_id"] == OLD and json.loads(notice["metadata"])["root_generation"] == h.desk[1]
        assert_return_reference(notice, h.thread, "lead_silent")
        await cli(h, final, lead=True, error="thread_reply_returned")
        commands = [line for line in notice["body"].splitlines() if line.startswith("agent-orch assistant")]
        if path == "direct":
            assert len(commands) == 2
            for line in commands:
                assert " --tag <" in line
                args = line.split(" --tag <")[0].replace("<none or label>", "none") + " --tag issue"
                await cli(h, args)
        else:
            recover, = commands
            view = await cli(h, recover)
            assert "classify:input-first:returned" in view["classify_command"]
            result = await cli(h, view["classify_command"], stdin=h.inputs)
            assert result["status"] == "committed" and "delegated" not in result
            group, = result["pass"]["reply_sets"]
            if path == "ack_first":
                await cli(h, group["ack_command"])
                await cli(h, group["final_command"], error="assistant_publish_reply_set_unknown")
                opened, = (await cli(h, recover))["finals_open_passes"]
                identity, = opened["remaining_finals"]
                dispatch = opened["dispatches"][identity]
                await cli(h, f"agent-orch assistant publish --composite-stream-id {CHAT} --dispatch-id {dispatch} "
                          f"--request-id publish:{dispatch} --reply-to-message-id {identity} --publish-kind prose "
                          "--response-state final --owes none --message Answered --tag issue")
            else:
                await cli(h, group["final_command"])
        await tick(h, 301)
        notice, = await notices(h, "thread_lead_return")
        assert notice["terminal_reason"] == "reply_received" and notice["delivered_at"] is None
        assert len(await notices(h, "thread_delivery")) == 1
        events = await h.store.fetch_session_event_tail(CHAT, limit=50)
        assert sum(e.get("publish_kind") == "unanswered" for e in events) == 1
        assert sum(e.get("publish_kind") == "prose" for e in events) == 1
        assert sum(e.get("publish_kind") == "status" for e in events) == int(path != "reclassify")


@pytest.mark.asyncio
async def test_handoff_changes_who_can_finish(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        await setup(h)
        await h.composite.classify(dict(dispatch_id="input-first", request_id="init", inputs=h.inputs,
                                        _auth_context=auth(h.desk)), actor_stream_id=OLD)
        args = dict(message_id="first", state="final", message="After handoff")
        target = await move(h, "handoff", with_lane=False)
        with pytest.raises(ValueError, match="thread_lead_unverified"):
            await h.ledger.request("thread.reply", args, auth(h.source))
        assert (await h.ledger.request("thread.reply", args, auth(target)))["event_id"]
        assert not await notices(h, "thread_lead_return")


@pytest.mark.asyncio
async def test_reply_fields_and_earliest_refusal_on_transport(tmp_path, monkeypatch):
    from test_thread_post_wire import connected, snapshot
    from test_thread_registry import BASE, configure

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h, connected(h) as request:
        await setup(h)
        valid = dict(type="thread_ledger.thread.reply", message_id="first", state="final", message="Content")
        await setting(h, MODE, "off")
        await configure(h, BASE)
        assert (await request({"type": valid["type"]}))["error_code"] == "thread_disabled"
        await configure(h)
        for value in ("off", "post"):
            await setting(h, MODE, value)
            assert (await request({"type": valid["type"]}))["error_code"] == "thread_lead_publish_off"
        await setting(h, MODE, "reply")
        before = await h.store.submit(snapshot)
        for field, value in [("message", ""), ("message", 23), ("state", "status"),
                             ("state", ["acknowledged", "final"]), ("message_id", 1), ("key", "new"),
                             ("thread_id", h.thread), ("dispatch_id", "wrong"), ("tag", "issue"),
                             ("attachment_ids", []), ("arbitrary", None), ("tags", [])]:
            result = await request(valid | {field: value})
            assert result["error_code"] == "thread_reply_invalid" and field in result["error"]
        for field in ("message_id", "state", "message"):
            result = await request({k: v for k, v in valid.items() if k != field})
            assert result["error_code"] == "thread_reply_invalid" and field in result["error"]
        for identity in ("first", "missing", ""):
            assert (await request(valid | {"message_id": identity}))["error_code"] == "thread_reply_not_delegated"
        assert await h.store.submit(snapshot) == before
        await h.composite.classify(dict(dispatch_id="input-first", request_id="classify", inputs=h.inputs,
                                        _auth_context=auth(h.desk)), actor_stream_id=OLD)
        await tick(h, 300)
        await h.composite.target_closed(*h.desk)
        await command(h, "lead.clear", h.thread)
        assert (await request(valid))["error_code"] == "thread_lead_unverified"
        await command(h, "lead.set", h.thread, stream=h.source[0])
        assert (await request(valid))["error_code"] == "thread_reply_returned"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["retire", "reopen"])
@pytest.mark.parametrize("mode", ["off", "post", "reply"])
async def test_transport_refuses_stale_token_in_every_mode(tmp_path, monkeypatch, change, mode):
    from test_thread_post_wire import connected
    from test_thread_lead_moves import reopen_source

    async with daemon(tmp_path) as h, connected(h) as request:
        await setting(h, MODE, mode)
        if change == "retire":
            await move(h, "transfer", with_lane=False)
            error = "authority_retired"
        else:
            check = h.store.require_current_actor

            async def replace(stream, generation):
                monkeypatch.setattr(h.store, "require_current_actor", check)
                await reopen_source(h)
                await check(stream, generation)
            monkeypatch.setattr(h.store, "require_current_actor", replace)
            error = "actor_generation_changed"
        assert (await request({"type": "thread_ledger.thread.reply"}))["error_code"] == error


@pytest.mark.asyncio
async def test_retired_writer_with_still_recorded_lead(tmp_path, monkeypatch):
    from test_thread_registry import BASE, configure
    from test_thread_lead_moves import assert_recorded

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        await setup(h)
        await h.composite.classify(dict(dispatch_id="input-first", request_id="init", inputs=h.inputs,
                                        _auth_context=auth(h.desk)), actor_stream_id=OLD)
        write = h.ledger.write

        async def interpose(operation):
            monkeypatch.setattr(h.ledger, "write", write)
            await configure(h, BASE)
            await move(h, "transfer", with_lane=False)
            await configure(h)
            await assert_recorded(h, h.source, False)
            return await write(operation)

        monkeypatch.setattr(h.ledger, "write", interpose)
        with pytest.raises(ValueError, match="thread_lead_unverified"):
            await h.ledger.request("thread.reply", dict(message_id="first", state="final", message="Too late"),
                                   auth(h.source))


@pytest.mark.asyncio
async def test_acknowledged_return_prints_only_the_final(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        ack, _ = await delegate(h)
        await cli(h, ack.replace("<text>", "Checking"), lead=True)
        await setting(h, MODE, "post")
        await tick(h)
        notice, = await notices(h, "thread_lead_return")
        final, = [line for line in notice["body"].splitlines() if line.startswith("agent-orch assistant")]
        assert "--response-state final" in final and " --tag <" in final
        args = final.split(" --tag <")[0].replace("<none or label>", "none")
        await cli(h, args, error="assistant_publish_tags_required")
        await cli(h, args + " --tag issue")
        notice, = await notices(h, "thread_lead_return")
        assert notice["terminal_reason"] == "reply_received"
        assert not (await command(h, "show", h.thread))["returned"]


@pytest.mark.asyncio
async def test_route_failure_precedes_retagging(tmp_path, monkeypatch):
    from test_thread_post_wire import connected, snapshot
    from test_thread_registry import tag

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h, connected(h) as request:
        await setup(h)
        valid = dict(type="thread_ledger.thread.reply", message_id="first", state="final", message="Content")
        await h.composite.classify(dict(dispatch_id="input-first", request_id="init", inputs=h.inputs,
                                        _auth_context=auth(h.desk)), actor_stream_id=OLD)
        await tag(h, "first", h.thread, "remove")
        before = await h.store.submit(snapshot)
        assert (await request(valid))["error_code"] == "thread_reply_retagged"
        assert await h.store.submit(snapshot) == before
        await h.composite.target_closed(*h.desk)
        before = await h.store.submit(snapshot)
        assert (await request(valid))["error_code"] == "thread_reply_route_failed"
        assert await h.store.submit(snapshot) == before
