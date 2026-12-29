"""Direct promise admission rejects combined writes and keeps answer duty intact."""

import pytest

from store_routing import _open_direct_dispatches_conn
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, _run
from test_assistant_owed import ASSISTANT, ROOT, UNFILED, auth, note, owed, reply
from test_thread_cutover import cutoff
from test_thread_direct import prepare
from test_thread_direct_home import seat
from test_thread_publish_tags import run
from test_thread_record import enable, rpc
from test_thread_registry import command
from test_thread_leads import NEXT, seat as lead_seat
from test_thread_replies import prepare as delegated

SWITCH = "PENTACLE_THREAD_PROMISES_ENABLED"
REFUSAL = "thread_promise_refusal"


async def private_refusals(h):
    return await h.store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind=?", (REFUSAL,))])


async def new_home_input(h, clients, key):
    async with operator(h, clients[0][1]) as writer:
        stored = await writer.rpc("send", request_id=key, stream_id=COMPOSITE_CHAT,
                                  msg_id=key, message="What is next?", thread_home_v2=True)
        assert stored.get("receipt_id"), stored
    await h.composite._run_worker()
    return (await input_row(h, key))["dispatch_id"]


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("state", ["final", "acknowledged"])
def test_home_rpc_refuses_combined_answer(tmp_path, monkeypatch, state):
    from test_thread_start import clients

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(SWITCH, "1")

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await h.store.put("thread.home.route.mode", "on")

        async def deliver(_):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            key = "protected-input"
            dispatch = await new_home_input(h, devices, key)
            answer = dict(request_id="publish:" + dispatch + (":ack" if state == "acknowledged" else ""),
                          composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                          reply_to_message_id=key, response_state=state,
                          publish_kind="status" if state == "acknowledged" else "prose",
                          message="Private reply body")
            async with seat(h, SEAT_A) as desk:
                for _ in range(2):
                    refused = await desk("assistant.publish", **answer, owes="Send the result", owes_due="+2h")
                    assert refused.get("error_code") == "thread_promise_direct_required", refused
                pending = await h.store.submit(lambda conn: _open_direct_dispatches_conn(conn, COMPOSITE_CHAT))
                assert [row["input_identity"] for row in pending] == [key]
                denied, = await private_refusals(h)
                assert "Private reply body" not in str(denied)
                assert denied["recipient_stream_id"] == SEAT_A
                lookup = await desk("assistant.pending-replies", dispatch_id=dispatch)
                mark = {"tags": [lookup["required_thread_tags"][key]], "places": []}
                classified = await desk("assistant.classify", dispatch_id=dispatch, request_id="classify:" + dispatch,
                                        inputs={key: mark})
                assert classified.get("status") == "committed", classified
                assert (await desk("assistant.publish", **answer)).get("event_id")

    _run(tmp_path, journey, front_desk=True)


def test_delegated_final_refuses_promise_fields_and_can_still_answer(tmp_path, monkeypatch):
    monkeypatch.setenv(SWITCH, "1")

    async def journey(h):
        await delegated(h)
        answer = dict(message_id="a", state="final", message="Delegated answer")
        for _ in range(2):
            with pytest.raises(ValueError, match="^thread_promise_direct_required"):
                await command(h, "reply", caller=h.lead, **answer, owes="Send the result", owes_due="+2h")
        assert not await h.publications(h.dispatch)
        denial, = await private_refusals(h)
        assert "Delegated answer" not in str(denial)
        assert (await command(h, "reply", caller=h.lead, **answer)).get("event_id")

    run(tmp_path, journey)


@pytest.mark.parametrize("linked", [False, True])
def test_historical_result_never_settles_existing_promise(tmp_path, monkeypatch, linked):
    from test_assistant_owed_links import GUIDE, index, observe

    async def journey(h):
        source = await h.route("promise-source")
        if linked:
            monkeypatch.setenv("PENTACLE_ASSISTANT_WORK_LINKS_ENABLED", "1")
            await index(h)
            await observe(h, GUIDE, "completed")
        fields = ({"owes_spec": GUIDE} if linked else {}) | UNFILED
        first = await h.composite.publish(reply(h, source, owes="Send the result", **fields), actor_stream_id=ROOT)
        oid = first["owed_id"]
        publication = await h.composite.publish(note(h, "past-result", ref="owed:" + oid, **UNFILED), actor_stream_id=ROOT)
        assert publication["event_id"]

        monkeypatch.setenv(SWITCH, "1")
        for _ in range(2):
            with pytest.raises(ValueError, match="^thread_promise_direct_required"):
                await owed(h, "close", owed_id=oid, delivered_by="past-result")
        assert (await owed(h, "show", owed_id=oid))["item"]["state"] == "open"
        refusal, = await private_refusals(h)
        assert oid in str(refusal)
        assert refusal["source_stream_id"] == ASSISTANT

    run(tmp_path, journey)


@pytest.mark.parametrize("actor", ["hidden", "stale", "unrelated"])
def test_only_current_visible_assignment_can_post(tmp_path, monkeypatch, actor):
    monkeypatch.setenv(SWITCH, "1")

    async def journey(h):
        await delegated(h)
        caller = h.lead
        if actor == "hidden":
            def hide(conn):
                with conn:
                    conn.execute("UPDATE sessions SET visibility='hidden' WHERE host=? AND session_name=?",
                                 caller["stream_id"].split(":", 1))
            await h.store.submit(hide)
        elif actor == "stale":
            caller = dict(h.lead, session_generation="previous-generation")
        else:
            caller = await lead_seat(h, NEXT)
        snapshot = await h.answers()
        for _ in range(2):
            with pytest.raises(ValueError, match="^thread_promise_unavailable"):
                await command(h, "post", h.thread, caller=caller, key="refused-owner",
                              message="Never visible", owes="Send the result", owes_due="+1h")
        assert await h.answers() == snapshot
        denial, = await private_refusals(h)
        assert "Never visible" not in str(denial)

    run(tmp_path, journey)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_automated_household_publication_cannot_open_promise(tmp_path, monkeypatch):
    from test_thread_start import clients

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(SWITCH, "1")

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)

        async def deliver(_):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            await new_home_input(h, devices, "household-source")
            home, = (await rpc(h, "thread.list"))["threads"]
            note = dict(request_id="household-due:fixture", composite_stream_id=COMPOSITE_CHAT,
                        publish_kind="prose", response_state="final", note_type="reminder",
                        ref="message:household-source", tags=["thread:" + home["thread_id"]], message="Due today")
            async with seat(h, SEAT_A) as desk:
                for _ in range(2):
                    refused = await desk("assistant.publish", **note, owes="Follow up", owes_due="+1h")
                    assert refused.get("error_code") == "thread_promise_direct_required", refused
                refusal, = await private_refusals(h)
                assert "Due today" not in str(refusal)
                assert (await desk("assistant.publish", **note)).get("event_id")

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_record_answer_refuses_combined_request(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_answer import ANSWER, answer, bind, save, status
    from test_thread_record import opened
    from test_thread_start import clients

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(SWITCH, "1")

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        identity = await opened(h)
        await enable(h)
        saved = await save(h, identity)
        sequence = await bind(h, identity)
        async with clients(h, tmp_path):
            async with seat(h, SEAT_B) as owner:
                fields = answer(saved, sequence)
                for _ in range(2):
                    refused = await owner("thread_ledger." + ANSWER, request_id="same-answer",
                                          **fields, owes="Send the build", owes_due="+1h")
                    assert refused.get("error_code") == "thread_promise_direct_required", refused
                assert (await status(h, saved))["state"] != "answered"
                assert len(await private_refusals(h)) == 1
                assert (await owner("thread_ledger." + ANSWER, request_id="same-answer", **fields))["state"] == "answered"

    _run(tmp_path, journey, front_desk=True)


def test_batch_refusal_is_atomic_and_plain_batch_still_answers(tmp_path):
    from test_assistant_batched_replies import (
        COMPOSITE, GOAL, ack_args, classify_args, daemon, enable_strict_tags, land, publication_count, query,
    )

    with daemon(tmp_path, extra_env={SWITCH: "1"}) as (state, cli):
        enable_strict_tags(cli)
        d1 = land(state, tmp_path, "first")
        d2 = land(state, tmp_path, "second")
        base = ack_args(d1, "first", "first", "second")
        final = [("prose" if item == "status" else "final" if item == "acknowledged" else
                  "publish:" + d1 if item == "publish:" + d1 + ":ack" else item) for item in base]
        count = publication_count(tmp_path)
        for _ in range(2):
            result = cli(*final, "--owes", "Send an update", "--owes-due", "+2h", expected=1)
            assert result["error_code"] == "thread_promise_direct_required"
        assert publication_count(tmp_path) == count
        assert not query(tmp_path, "SELECT 1 FROM v2_assistant_composite_routes WHERE answered_by_event_id IS NOT NULL")
        assert len(query(tmp_path, "SELECT 1 FROM v2_outbound_notices WHERE kind=?", (REFUSAL,))) == 1
        inputs = {key: {"tags": [GOAL, "issue"]} for key in ("first", "second")}
        assert cli(*classify_args(d1, "plain-pair", inputs))["status"] == "committed"
        plain = cli(*final)
        assert plain["type"] == "assistant.publish.ok"
        assert plain["owed_id"] is None
        assert plain["closed_dispatch_ids"] == [d2]
        rows = query(tmp_path, """SELECT reply_to_message_id FROM v2_assistant_composite_publications
            WHERE stream_id=? AND event_id=? ORDER BY reply_to_message_id""", (COMPOSITE, plain["event_id"]))
        assert rows == [{"reply_to_message_id": "first"}, {"reply_to_message_id": "second"}]


@pytest.mark.parametrize("rebind", ["queued", "staged"])
def test_private_refusal_is_delivered_once_to_current_desk(tmp_path, monkeypatch, rebind):
    import asyncio

    from comms import Comms
    from main import assemble_sessions
    from store_lifecycle_authority import front_desk_spec
    from test_assistant_hot_rebind import _seat
    from test_outbound_notices import _CodexNoticeSpawn, _DelayedUserProof
    from test_owed_followup import setup
    from test_promise_custody import Pane

    monkeypatch.setenv(SWITCH, "1")

    async def journey(h):
        setup(h)
        h.store.lifecycle_front_desk = front_desk_spec(h.composite)
        host, _ = ROOT.split(":", 1)
        new = host + ":new-desk"
        replacement = await _seat(h.store, new)
        pane = Pane()
        sessions = assemble_sessions(h.store, tmux=pane, local_host=host)
        proof = _DelayedUserProof()
        proof.landed = True
        h.queue.comms = Comms(h.store, sessions, _CodexNoticeSpawn(pane), submission_proof=proof)

        async def move():
            await h.store.recover_assistant_binding(name=h.composite.config.name, target_stream_id=new,
                                                     target_generation=replacement["session_generation"])

        source = await h.route("question")
        combined = reply(h, source, owes="Follow up", owes_due="+2h")

        async def refuse():
            with pytest.raises(ValueError, match="thread_promise_direct_required"):
                await h.composite.publish(combined, actor_stream_id=ROOT)

        await asyncio.gather(refuse(), refuse())
        notice, = await private_refusals(h)
        if rebind == "staged":
            pane.wait_at = "load-buffer"
            delivery = asyncio.create_task(h.queue.deliver_now(notice["notice_id"]))
            await asyncio.wait_for(pane.reached.wait(), 5)
            try:
                await move()
            finally:
                pane.release.set()
            assert not await delivery
            assert pane.inputs == []
        else:
            await move()

        await refuse()
        # Replace the queue after the handoff. The saved outbox key survives.
        from outbound_notices import OutboundNoticeQueue
        successor_queue = OutboundNoticeQueue(h.store, h.queue.comms)
        successor_queue.owed.append(h.composite.owed)
        assert await successor_queue.deliver_now(notice["notice_id"]), await private_refusals(h)
        assert not await successor_queue.deliver_now(notice["notice_id"])
        await refuse()
        row, = await private_refusals(h)
        assert row["delivered_at"] and row["recipient_stream_id"] == new
        assert pane.inputs == [("paste-buffer", "=new-desk:.%1"), ("send-keys", "=new-desk:.%1")]
        assert not await h.publications(source["dispatch_id"])

    run(tmp_path, journey)


def test_primary_switch_preserves_the_other_composite_legacy_writer(tmp_path, monkeypatch):
    monkeypatch.setenv(SWITCH, "1")

    async def journey(h):
        source = await h.route("legacy-answer")
        monkeypatch.setattr("assistant_composite.primary_assistant_name", lambda *args: "primary-elsewhere")
        combined = reply(h, source, owes="Send the result", owes_due="+3h")
        publication = await h.composite.publish(combined, actor_stream_id=ROOT)
        oid = publication["owed_id"]
        completed = await h.composite.publish(note(h, "legacy-complete", ref="owed:" + oid, closes=[oid]),
                                               actor_stream_id=ROOT)
        assert completed["closed_owed_ids"] == [oid]
        assert not await private_refusals(h)

    run(tmp_path, journey)
