"""An isolated primary daemon, including direct dispatch and provider USER proof."""
import asyncio
import json
from types import SimpleNamespace

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from codex_rollout_norm import normalize_codex_rollout_record
from main import assemble_server
from notification_answer_fixture import fixture
from test_assistant_batched_replies import COMPOSITE, SEAT
from test_front_desk_digest import _production_dispatcher
from test_thread_brief import OPERATOR
from test_thread_lead_delivery import copies, latest, mode, records
from test_thread_registry import command, configure, opened
from thread_filing import ThreadLedgerFiling
import thread_tags

HOST = "fixture-host"
LEAD = HOST + ":lead"
TEXT = "Question about the schedule\n\n" + "A longer passage. " * 20 + "\nLast line."


async def exercise(root, *, reuse=False):
    async with fixture(root, host=HOST, reuse_session=reuse) as (_, queue, comms, provider, sessions, store):
        await store.update_session(HOST, "v2-test", pane_pid="4242")
        await sessions.open(HOST, "lead", provider="codex", pane_status="pane_alive", pane_pid="4243")
        generation = sessions.get(SEAT)["session_generation"]
        config = AssistantCompositeConfig(enabled=True, name="assistant", stream_id=COMPOSITE,
            direct_primary_stream_id=SEAT, direct_primary_generation=generation, strict_publication_default=True)
        composite = AssistantComposite(store, config=config, dispatch=_production_dispatcher(comms))
        server = assemble_server(store=store, sessions=sessions, comms=comms, local_host=HOST)
        server.assistant_composite = composite
        h = SimpleNamespace(store=store, ledger=server.thread_ledger)
        composite.thread_ledger = h.ledger
        inputs = []

        async def paste(name, text, *, before_body=None):
            if before_body is not None:
                await before_body()
            inputs.append((name, text))
            identity = f"input-{len(inputs)}"
            event, = normalize_codex_rollout_record({
                "type": "response_item", "timestamp": thread_tags.timestamp(),
                "payload": {"type": "message", "id": identity, "role": "user",
                            "content": [{"type": "input_text", "text": text}]}},
                host=HOST, session_name=name, session_id="synthetic-" + name)
            event = await store.stamp_event_with_send_receipt(event)
            stream = f"{HOST}:{name}"
            lifecycle = await store.fetch_open_session_lifecycle(stream, pane_pid="4242" if name == "v2-test" else "4243")
            await store.append_session_events_lifecycle_cas([
                {"stream_id": stream, "event": event, "identity": identity, "lifecycle": lifecycle}], limit=100)

        provider.paste = paste
        try:
            await composite.ensure_projection()
            await sessions.refresh()
            await h.ledger.initialize()
            assert h.ledger.available, h.ledger.init_error
            # Delivery alone leaves publication with the assistant.
            await store.put(thread_tags.LEAD_PUBLISH_MODE, 'off')
            await configure(h)
            h.thread = await opened(h, "Shipping schedule")
            await command(h, "lead.set", h.thread, stream=LEAD)
            queue.thread_filing = ThreadLedgerFiling(h.ledger)
            caller = {"stream_id": SEAT, "session_generation": generation, "token_verified": True}
            commands = []
            for key, switch in (("before", "off"), ("one", "observe"), ("two", "observe"), ("after", "on")):
                await mode(h, switch)
                await server._on_send({"stream_id": COMPOSITE, "text": TEXT,
                    "request_id": key, "msg_id": key, "_auth_context": OPERATOR})
                async with asyncio.timeout(10):
                    while True:
                        route = await store.get_assistant_composite_route(stream_id=COMPOSITE, input_identity=key)
                        if route and route["delivery_state"] == "landed":
                            break
                        await asyncio.sleep(0.01)
                assert route["route_target"] == SEAT
                assert inputs[-1] == ("v2-test", json.loads(route["route_json"])["direct_envelope"]["wire_body"])
                dispatch = route["dispatch_id"]
                request = {"request_id": key, "dispatch_id": dispatch, "_auth_context": caller,
                           "inputs": {key: {"tags": ["thread:" + h.thread]}}}
                result = await composite.classify(request, actor_stream_id=SEAT)
                group, = result["pass"]["reply_sets"]
                commands.append([group[verb].replace(group["digest"], "set").replace(dispatch, "dispatch")
                                 .replace("message-id " + key, "message-id input")
                                 for verb in ("ack_command", "final_command")])
                if switch == "on":
                    assert (await latest(h))["copy"]["state"] == "queued"
                    async with asyncio.timeout(30):
                        await queue.drain_once()
                    notice, = await copies(h)
                    assert notice["delivered_at"] and notice["attempts"] == 1
                    assert (await latest(h))["copy"]["state"] == "landed"
                    name, text = inputs[-1]
                    assert name == "lead"
                    for part in (TEXT, key, route["created_at"], h.thread, "Shipping schedule",
                                 "0 attachments", "The assistant answers this message."):
                        assert part in text
                else:
                    assert not await copies(h)
                await composite.publish({"request_id": "publish:" + dispatch, "dispatch_id": dispatch,
                    "composite_stream_id": COMPOSITE, "reply_to_message_id": key, "reply_set": group["digest"],
                    "publish_kind": "prose", "response_state": "final", "message": "Answer",
                    "owes": "none", "_auth_context": caller}, actor_stream_id=SEAT)
            await queue.drain_once()
            assert commands == [commands[0]] * 4
            assert [name for name, _ in inputs] == ["v2-test"] * 4 + ["lead"]
            assert [(r["message_id"], r["reason"]) for r in await records(h)] == [
                ("one", "observe_only"), ("two", "observe_only"), ("after", None)]
            await mode(h, "off")
        finally:
            await composite.stop()
            await server.close()


def test_operator_dispatch_and_reply_commands_survive_delivery(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_ASSISTANT_COMPOSITE_TITLE", raising=False)
    asyncio.run(exercise(tmp_path))
