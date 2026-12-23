"""Move the route and fence its one wake at the actual input boundary."""
import json

import pytest

from comms import Comms
from main import assemble_sessions
from outbound_notices import OutboundNoticeQueue
from test_assistant_owed import ROOT, auth
from test_assistant_recovery_command import CHAT, OLD
from test_assistant_transfer_route_continuity import (
    admit_landed, carries_of, claim_from, committed_transfer, prepare_bundle, route_of, wire_production_close_hook,
)
from test_outbound_notices import _CodexNoticeSpawn, _CodexNoticeTmux, _DelayedUserProof
from test_thread_lead_moves import auth as seat_auth
from test_thread_leads import close
from test_thread_post_wire import daemon, grant
from test_thread_publish_tags import run
from test_thread_registry import command
from test_thread_replies import MODE, notices, prepare, setting, tick
from test_thread_reply_wire import assert_return_reference, cli, setup

RETURN = "thread_lead_return"


async def deliver(h, *, reopen=False, claim_first=False):
    notice, = await notices(h, RETURN)
    host, name = notice["recipient_stream_id"].split(":")
    tmux = _CodexNoticeTmux()
    sessions = assemble_sessions(h.store, tmux=tmux, local_host=host)
    await sessions.refresh()
    proof = _DelayedUserProof()
    proof.landed = True
    queue = OutboundNoticeQueue(h.store, Comms(h.store, sessions, _CodexNoticeSpawn(tmux), submission_proof=proof))
    if claim_first:
        captured = await h.store.claim_outbound_notice(notice["notice_id"], owner=queue.owner, lease_s=30)
        assert captured and captured["body"] == notice["body"]
    if reopen:
        await close(h, auth(h))
        new = await sessions.open(host, name, provider="claude")
        assert new["session_generation"] != h.generation
    if claim_first:
        await queue._deliver_claimed(captured)
    else:
        await queue.deliver_now(notice["notice_id"])
    assert len(tmux.pastes) == (0 if reopen else 1)
    if tmux.pastes:
        assert "returned to you" in tmux.pastes[0]
    row, = await notices(h, RETURN)
    if reopen:
        assert row["terminal_at"] and row["terminal_reason"] == "asking generation is gone" and not row["delivered_at"]
        assert json.loads(row["metadata"])["terminal_transport_code"] == "unknown_session"
        assert not await h.store.submit(lambda c: c.execute(
            "SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", ("outcome:" + row["notice_id"],)).fetchone())
    else:
        assert row["delivered_at"]


@pytest.mark.parametrize("reopen,claim_first", [(True, False), (True, True), (False, True)])
def test_notice_cannot_reach_reopened_recipient(tmp_path, reopen, claim_first):
    async def body(h):
        await prepare(h)
        await setting(h, MODE, "post")
        await tick(h)
        await deliver(h, reopen=reopen, claim_first=claim_first)
    run(tmp_path, body)


def test_turn_end_and_route_failure_do_not_leave_a_wake(tmp_path):
    async def body(h):
        await prepare(h)
        await h.dispatch_user(h.route_a, "received")
        await setting(h, MODE, "off")
        await tick(h)
        await h.ingest("ASSIST_TEXT", "done", "end", final=True)
        assert not await notices(h, "dispatch_no_reply")
        await h.composite.target_closed(ROOT, h.generation)
        notice, = await notices(h, RETURN)
        assert notice["terminal_reason"] == "route_failed" and not notice["delivered_at"]
        await tick(h, 400)
        assert not (await command(h, "show", h.thread))["returned"]
    run(tmp_path, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "after", "second_transfer"])
async def test_return_follows_route_across_transfer(tmp_path, monkeypatch, when):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        await setup(h)
        wire_production_close_hook(h.server, h.composite)
        await admit_landed(h.store, h.composite, seat=OLD, generation=h.desk[1], input_id="second",
                           dispatch_id="input-second", text="Other", principal="operator:" + h.gateway.ceremony.cid)
        inputs = h.inputs | {"second": h.inputs["first"]}
        result = await h.composite.classify(dict(dispatch_id="input-first", request_id="classify:input-first",
            inputs=inputs, _auth_context=seat_auth(h.desk)), actor_stream_id=OLD)
        assert len(result["delegated"]) == 2
        await h.ledger.request("thread.reply", dict(message_id="second", state="acknowledged", message="On it"),
                               seat_auth(h.source))
        delivered = []

        async def dispatch(route):
            delivered.append(route["input_identity"])
            return {"delivery": "landed"}
        h.composite.dispatch = dispatch
        if when == "before":
            await tick(h, 300)
            notice, = await notices(h, RETURN)
            assert notice["recipient_stream_id"] == OLD
        row, _, fd, _ = await committed_transfer(h.store, h.server, h.gateway, h.composite)
        h.desk = fd["target"], fd["target_generation"]
        for identity in inputs:
            route = await route_of(h.store, identity)
            assert (route["route_target"], route["route_target_generation"]) == h.desk
            assert len(carries_of(route)) == 1
            assert route["delivery_state"] == ("intent" if when == "before" and identity == "first" else "landed")
        await h.server.host_transfer.project_and_cleanup(row)
        assert sorted(delivered) == (["first", "operator-move"] if when == "before" else ["operator-move"])
        for identity in inputs:
            assert (await route_of(h.store, identity))["delivery_state"] == "landed"
        await h.ledger.request("thread.reply", dict(message_id="second", state="final", message="Finished"),
                               seat_auth(h.source))
        await command(h, "lead.clear", h.thread)
        await tick(h)
        notice, = await notices(h, RETURN)
        assert_return_reference(notice, h.thread, "lead_silent" if when == "before" else "no_lead")
        assert (notice["recipient_stream_id"], json.loads(notice["metadata"])["root_generation"]) == h.desk
        if when == "second_transfer":
            actor, generation = h.desk
            next_row = await claim_from(h.store, h.server, h.gateway, h.composite, actor=actor,
                actor_generation=generation, cid="bundle-2", dispatch_id="move-again", input_id="move-again")
            parts = await prepare_bundle(h.store, h.server, next_row)
            await h.server.host_transfer.commit(next_row)
            again = await route_of(h.store, "first")
            assert len(carries_of(again)) == 2 and again["delivery_state"] == "intent"
            new = next(p for p in parts if p["source"] == actor)
            assert again["route_target"] == new["target"]
            return
        if when == "before":
            await deliver(h)
        h.desk_token = await grant(h, h.desk)
        recovery, = (line for line in notice["body"].splitlines() if "agent-orch assistant pending-replies" in line)
        view = await cli(h, recovery)
        choices = h.inputs | {"operator-move": {"tags": ["management"]}}
        classified = await cli(h, view["classify_command"], stdin=choices)
        group, = [s for s in classified["pass"]["reply_sets"] if "first" in s["members"]]
        assert (await cli(h, group["final_command"]))["event_id"]


@pytest.mark.parametrize("change", ["failed", "unproved", "final", "retagged", "replace", "mode_off"])
def test_copy_custody_does_not_decide_reply_custody(tmp_path, change):
    from test_thread_replies import answer, mutate

    async def body(h):
        await prepare(h)
        notice, = await notices(h, "thread_delivery")
        identity = notice["notice_id"]
        tmux = _CodexNoticeTmux()
        host = h.lead["stream_id"].split(":")[0]
        sessions = assemble_sessions(h.store, tmux=tmux, local_host=host)
        await sessions.refresh()
        proof = _DelayedUserProof()
        proof.landed = change != "unproved"
        queue = OutboundNoticeQueue(h.store, Comms(h.store, sessions, _CodexNoticeSpawn(tmux), submission_proof=proof))
        suppressed = change in {"final", "retagged", "replace"}
        if change == "failed":
            assert await h.store.claim_outbound_notice(identity, owner=queue.owner, lease_s=30)
            assert await h.store.terminal_outbound_notice(identity, owner=queue.owner, reason="failed",
                                                         next_action="inspect")
        else:
            if change == "final":
                await answer(h)
            elif change != "unproved":
                await mutate(h, change)
            landed = await queue.deliver_now(identity)
            if change == "unproved":
                assert not landed
                queue._past_settle_deadline = lambda _: True
                assert not await queue.deliver_now(identity)
            elif suppressed:
                assert not landed
                assert not await h.store.get_tell_delivery(notice["tell_id"])
            else:
                # Changing the mode leaves the original duty held until the return tick.
                assert change == "mode_off" and landed
            assert len(tmux.pastes) == (0 if suppressed else 1)
        view = await command(h, "show", h.thread)
        copy = view["delivery"]["copy"]
        if suppressed:
            assert copy["state"] == "failed" and copy["reason"] == "thread_reply_superseded"
        else:
            assert copy["state"] == ("landed" if change == "mode_off" else change)
        assert view["delivery"]["copy"]["stream_id"] == h.lead["stream_id"]
        if change == "replace":
            with pytest.raises(ValueError, match="thread_lead_unverified"):
                await answer(h)
            await answer(h, caller=h.next)
        await tick(h, 300)
        expected = {"unproved": "lead_silent", "failed": "lead_silent", "mode_off": "mode_off",
                    "retagged": "retagged"}.get(change)
        assert [r["reason"] for r in (await command(h, "show", h.thread))["returned"]] == (
            [expected] if expected else [])
        assert len(await notices(h, "thread_delivery")) == 1
    run(tmp_path, body)


def test_rebind_does_not_move_return_then_restart_after_assistant_answers(tmp_path):
    import asyncio
    from test_assistant_batch_rebind import desk
    from test_assistant_hot_rebind import A, B, _request, record_handoff_proof
    from test_thread_leads import seat
    from test_thread_registry import configure, opened
    from test_thread_replies import DELIVERY
    from types import SimpleNamespace
    from assistant_lane_rulings import AssistantLaneRulings

    async def exercise():
        path = tmp_path / "sessions.db"
        async with desk(path) as (h, a, _):
            h.ledger = h.composite.thread_ledger
            await configure(h)
            await setting(h, MODE, "reply")
            await setting(h, DELIVERY, "on")
            thread = await opened(h, "Mail")
            await command(h, "lead.set", thread, stream=(await seat(h))["stream_id"])
            first = await h.route("one")
            dispatch = first["dispatch_id"]
            args = dict(dispatch_id=dispatch, _auth_context=a)
            inputs = {"one": {"tags": ["thread:" + thread]}}
            result = await h.composite.classify(dict(args, inputs=inputs, request_id="classify:" + dispatch),
                                                actor_stream_id=A)
            assert result["delegated"]
            await record_handoff_proof(h.store, B, A)
            await h.composite.rebind(_request("move", 0, B), actor_stream_id=B)
            await setting(h, MODE, "post")
            await AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite)).tick(periodic=True)
            notice, = await notices(h, RETURN)
            assert notice["recipient_stream_id"] == A
            pending = await h.composite.pending_replies(args, actor_stream_id=A)
            key = pending["classify_command"].split("--request-id ")[1].split()[0]
            result = await h.composite.classify(dict(args, inputs=inputs, request_id=key), actor_stream_id=A)
            await h.composite.publish(dict(args, request_id="publish:" + dispatch, composite_stream_id=CHAT,
                reply_to_message_id="one", reply_set=result["pass"]["reply_sets"][0]["digest"], publish_kind="prose",
                response_state="final", message="Answered", owes="none"), actor_stream_id=A)
        async with desk(path) as (h, *_):
            await AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite)).tick(periodic=True)
            notice, = await notices(h, RETURN)
            assert notice["terminal_reason"] == "reply_received" and not notice["attempts"]
            assert len(await h.publications(dispatch)) == 1
    asyncio.run(exercise())


@pytest.mark.parametrize("ack", [False, True])
def test_close_fails_delegated_and_handoff_never_readdresses_return(tmp_path, ack):
    from test_thread_replies import answer
    from test_thread_leads import seat, NEXT
    from store_host_transfer import handoff_custody_move_conn

    async def body(h):
        await prepare(h)
        if ack:
            await answer(h, "acknowledged")
        b = await h.route("b")
        await h.composite.classify(dict(dispatch_id=b["dispatch_id"], request_id="second", _auth_context=auth(h),
            inputs={"b": {"tags": ["thread:" + h.thread]}}), actor_stream_id=ROOT)
        # Only b loses its thread. Its return stays with the route through a handoff.
        await h.ledger.request("tag.remove", {"subject": "operator_message:b", "tag": "thread:" + h.thread,
                                             "none_reason": "Wrong place"}, auth(h))
        await tick(h)
        new = await seat(h, NEXT)
        moved = await h.store.submit(lambda c: handoff_custody_move_conn(
            c, ROOT, h.generation, NEXT, new["session_generation"]))
        notice, = await notices(h, RETURN)
        assert notice["recipient_stream_id"] == ROOT and notice["notice_id"] not in moved["notice_ids"]
        await close(h, auth(h))
        await h.composite.target_closed(ROOT, h.generation)
        with pytest.raises(ValueError, match="thread_reply_route_failed"):
            await answer(h)
        await command(h, "lead.clear", h.thread)
        await tick(h, 400)
        notice, = await notices(h, RETURN)
        assert notice["terminal_reason"] == "route_failed"
        view = await command(h, "show", h.thread)
        assert not view["held"] and not view["returned"]
    run(tmp_path, body)


def test_restart_after_copy_submission_only_checks_proof(tmp_path):
    tmux = _CodexNoticeTmux()
    proof = _DelayedUserProof()

    async def exercise(h):
        if not proof.landed:
            await prepare(h)
        notice, = await notices(h, "thread_delivery")
        host = notice["recipient_stream_id"].split(":")[0]
        sessions = assemble_sessions(h.store, tmux=tmux, local_host=host)
        await sessions.refresh()
        queue = OutboundNoticeQueue(h.store, Comms(h.store, sessions, _CodexNoticeSpawn(tmux), submission_proof=proof))
        assert bool(await queue.deliver_now(notice["notice_id"])) == proof.landed
        assert len(tmux.pastes) == 1
        row, = await notices(h, "thread_delivery")
        assert bool(row["delivered_at"]) == proof.landed
        assert not await notices(h, RETURN)
        assert await h.store.submit(lambda c: [r[0] for r in c.execute(
            "SELECT duty FROM v2_thread_lead_deliveries")]) == ["lead"]

    run(tmp_path, exercise)
    proof.landed = True
    run(tmp_path, exercise)


@pytest.mark.parametrize("ordinary", [True, False])
def test_full_outbox_after_lead_reopens(tmp_path, ordinary):
    from test_thread_leads import seat

    async def body(h):
        await prepare(h)
        sid = h.lead["stream_id"]
        if ordinary:
            await h.store.enqueue_outbound_notice(notice_id="ordinary", kind="thread_delivery",
                recipient_stream_id=sid, dedupe_key="ordinary", tell_id="ordinary", body="other",
                metadata={"root_generation": h.lead["session_generation"]})
        await close(h, h.lead)
        reopened = await seat(h)
        assert reopened["session_generation"] != h.lead["session_generation"]
        tmux = _CodexNoticeTmux()
        sessions = assemble_sessions(h.store, tmux=tmux, local_host=sid.split(":")[0])
        await sessions.refresh()
        proof = _DelayedUserProof()
        proof.landed = True
        queue = OutboundNoticeQueue(h.store, Comms(h.store, sessions, _CodexNoticeSpawn(tmux), submission_proof=proof))
        for _ in range(3):
            await queue.drain_once(force=True)
        assert len(tmux.pastes) == int(ordinary)
        outcomes = await notices(h, "delivery_outcome")
        if ordinary:
            assert "notice ordinary" in tmux.pastes[0] and len(outcomes) == 1
        else:
            assert not outcomes
        shown = await command(h, "show", h.thread)
        assert shown["delivery"]["copy"]["reason"] == "unknown_session"
    run(tmp_path, body)


@pytest.mark.parametrize("settled", [False, True])
def test_offline_downgrade_waits_for_return_after_copy_lands(tmp_path, settled):
    from deploy.packet.release_pin import Refusal
    from deploy.packet.subscription_rows import downgrade
    from test_thread_replies import DELIVERY

    async def body(h):
        await prepare(h)
        tmux = _CodexNoticeTmux()
        sessions = assemble_sessions(h.store, tmux=tmux, local_host=h.lead["stream_id"].split(":")[0])
        await sessions.refresh()
        proof = _DelayedUserProof()
        proof.landed = True
        queue = OutboundNoticeQueue(h.store, Comms(h.store, sessions, _CodexNoticeSpawn(tmux), submission_proof=proof))
        copy, = await notices(h, "thread_delivery")
        assert await queue.deliver_now(copy["notice_id"])
        await setting(h, MODE, "off")
        await setting(h, DELIVERY, "off")
        await tick(h)
        wake, = await notices(h, RETURN)
        assert not wake["attempts"]
        if settled:
            await deliver(h)

    run(tmp_path, body)
    export = tmp_path / "saved.json"
    if settled:
        downgrade(tmp_path / "store.db", export)
        assert export.exists()
    else:
        with pytest.raises(Refusal, match="outstanding"):
            downgrade(tmp_path / "store.db", export)
        assert not export.exists()
