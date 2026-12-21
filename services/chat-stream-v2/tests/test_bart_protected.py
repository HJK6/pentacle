"""The primary assistant stays on its direct route across the writer switch."""
from contextlib import asynccontextmanager
import hashlib
import json

import pytest

import test_send_semantics
from store import Store, STREAM_TOKEN_HASH_VERSION
from smoke.test_connection_logging_socket import _connection
from store_routing import _open_direct_dispatches_conn
import thread_home
import thread_tags
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_thread_cutover import cutoff
from test_thread_direct import prepare
from test_thread_overlap import restart
from test_thread_record import enable, rpc
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@asynccontextmanager
async def seat(h, stream):
    token = "fixture-" + stream
    await h.store.grant_stream_token(*stream.split(":", 1), hashlib.sha256(token.encode()).hexdigest(),
                                     STREAM_TOKEN_HASH_VERSION)
    async with _connection(h.server) as client:
        ready = await client.hello(client="agent-orch", subscribe={"snapshot": False, "mode": "rpc"},
                                   from_stream_id=stream, stream_token=token)
        assert ready[0]["type"] == "ready"
        yield client.rpc


@pytest.mark.parametrize("mobile_first", [False, True])
@pytest.mark.parametrize("enforce", ["on", "off"])
def test_bart_protected_home(tmp_path, monkeypatch, mobile_first, enforce):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        activated = await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        assert activated.get("value") == "on", activated
        assert h.composite.project_session({})["capabilities"][thread_home.CAPABILITY]
        await rpc(h, "setting.set", name="thread.first_reply_enforcement", value=enforce)
        calls = []

        async def deliver(route):
            calls.append((route["route_target"], route["input_identity"]))
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        key = "home-input"
        frame = dict(stream_id=COMPOSITE_CHAT, msg_id=key, message="Bart, what is next?")
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[int(mobile_first)][1]) as writer:
                legacy = await writer.rpc("send", request_id="stale", **frame)
                assert legacy.get("error_code") == "thread_writer_upgrade_required", legacy
                frame["thread_home_v2"] = True
                saved = await writer.rpc("send", request_id="first", **frame)
                assert saved.get("receipt_id"), saved
                assert saved["assistant_composite"]["message_id"] == key
                retry = await writer.rpc("send", request_id="retry", **frame)
                assert retry["assistant_composite"]["duplicate"]
                assert retry["assistant_composite"]["event_id"] == saved["assistant_composite"]["event_id"]
            await h.composite._run_worker()
            assert calls == [(SEAT_A, key)]
            route = await input_row(h, key)
            dispatch = route["dispatch_id"]
            identity = json.loads(route["route_json"])["home_thread_id"]
            assert identity

            async def pending():
                return await h.store.submit(lambda conn: [row["input_identity"]
                    for row in _open_direct_dispatches_conn(conn, COMPOSITE_CHAT)])

            answer = dict(request_id="publish:" + dispatch, composite_stream_id=COMPOSITE_CHAT,
                          dispatch_id=dispatch, reply_to_message_id=key, response_state="final",
                          publish_kind="prose", message="The next step is ready.", owes="none")
            async with seat(h, SEAT_B) as other:
                assert (await other("assistant.publish", **answer)).get("error_code")
            async with seat(h, SEAT_A) as desk:
                wrong = await desk("assistant.publish", **dict(answer, reply_to_message_id="first"))
                assert wrong.get("error_code") == "assistant_publish_reply_unverified", wrong
                note = await desk("assistant.publish", request_id="unrelated", composite_stream_id=COMPOSITE_CHAT,
                                  publish_kind="prose", message="Separate update", tags=["thread:" + identity],
                                  note_type="result", ref="message:" + key)
                assert note.get("event_id"), note
                assert await pending() == [key]
                if enforce == "on":
                    lookup = await desk("assistant.pending-replies", dispatch_id=dispatch)
                    assert lookup.get("pending_inputs") == [key], lookup
                    assert lookup["required_thread_tags"] == {key: "thread:" + identity}
                    decision = dict(dispatch_id=dispatch, request_id="classify:" + dispatch)
                    refused = await desk("assistant.classify", **decision, inputs={key: {"tags": ["idea"]}})
                    assert refused.get("error_code") == "assistant_classify_tags_invalid", refused
                    receipt = await desk("assistant.classify", **decision,
                                         inputs={key: {"tags": ["thread:" + identity, "idea"]}})
                    assert receipt.get("status") == "committed", receipt
                ack = dict(answer, request_id=answer["request_id"] + ":ack", publish_kind="status",
                           response_state="acknowledged", message="Checking")
                del ack["owes"]
                assert (await desk("assistant.publish", **ack)).get("event_id")
                assert await pending() == [key]
                await enable(h, "off")
                if mobile_first:
                    await cutoff(h, "off")
                misplaced = await desk("assistant.publish", **answer, tags=["idea"])
                assert misplaced.get("error_code") == "thread_writer_upgrade_required", misplaced
                final = await desk("assistant.publish", **answer)
                assert final.get("event_id"), final
                assert (await desk("assistant.publish", **answer))["duplicate"]
                assert not await pending()
            h.composite.thread_ledger, _ = await restart(h, h.ledger)
            h.server.handlers.update(h.ledger.wire_handlers())
            async with operator(h, devices[int(not mobile_first)][1]) as peer:
                history = await peer.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
                events = history["events"]
                original, = [e for e in events if e.get("message_id") == key]
                assert original["raw"]["assistant_activity"]["response_state"] == "answered"
                reply, = [e for e in events if e.get("reply_to_message_id") == key and e["publish_kind"] == "prose"]
                assert reply["text"] == answer["message"]
                assert not await pending()
                assert (await peer.rpc("send", **frame, request_id="first"))["receipt_id"] == saved["receipt_id"]
                assert calls == [(SEAT_A, key)]
                await cutoff(h)
                follow_up = dict(frame, message="And after that?", msg_id="another", request_id="next")
                assert (await peer.rpc("send", **follow_up))["error_code"] == "thread_append_v2_disabled"
                await enable(h)
                assert (await peer.rpc("send", **follow_up)).get("receipt_id")
                fresh = await input_row(h, "another")
                assert json.loads(fresh["route_json"])["home_thread_id"] == identity
                await h.composite._run_worker()
                assert await pending() == ["another"]
                ordinary = await peer.rpc("thread_ledger.thread.open", title="Bart", request_id="ordinary")
                ordinary_id = ordinary["thread_id"]
                for options in ({}, {"overview": True, "include_context": True}):
                    groups = (await peer.rpc("thread_ledger.thread.list", **options))["threads"]
                    assert identity not in {group["thread_id"] for group in groups}
                    assert ordinary_id in {group["thread_id"] for group in groups}
                for action, args in (
                    ("thread.show", {"thread_id": identity, "include_context": True, "append_protocol": "composite_v2"}),
                    ("timeline", {"thread": identity, "full": True}),
                    ("thread.append.v2", {"thread_id": identity, "request_id": "ordinary-input", "input": "Example"}),
                    ("thread.rename", {"thread_id": identity, "title": "Renamed"}),
                    ("thread.merge", {"thread_id": ordinary_id, "survivor_id": identity}),
                ):
                    result = await peer.rpc("thread_ledger." + action, **args)
                    assert result.get("error_code") == "thread_not_found", (action, result)
                assert await pending() == ["another"]

    _run(tmp_path, journey, front_desk=True)
