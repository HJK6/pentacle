"""Exercise the production notice queue and interleave decisions with buffer staging."""
import pytest

from comms import Comms
from main import assemble_sessions
from spawnctl import SpawnCtl
from test_assistant_composite_addressing import _NamedTmux, _run, SEAT_B, SENDER
from test_outbound_notices import _DelayedUserProof
import test_thread_replies as duty
import test_thread_work_notice as work

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def transport(h):
    tmux = _NamedTmux()
    sessions = assemble_sessions(h.store, tmux=tmux, local_host=duty.ROOT.split(":")[0])
    await sessions.refresh()
    h.comms = Comms(h.store, sessions, SpawnCtl(h.store, sessions, tmux=tmux))
    h.comms.submission_proof = _DelayedUserProof()
    return tmux


async def returned_ack(h):
    view = await duty.pending(h)
    key = view["classify_command"].split("--request-id ")[1].split()[0]
    result = await duty.classify(h, request_id=key, inputs={"a": {"tags": ["issue"]}})
    await duty.assistant(h, ack=True, reply_set=result["pass"]["reply_sets"][0]["digest"])


@pytest.mark.parametrize("case", ["ack", "final", "uncertain", "delivered", "return-stage", "dispatch-stage", "dispatch"])
def test_existing_desk_notices(tmp_path, monkeypatch, case):
    async def body(h):
        dispatch = case.startswith("dispatch")
        await duty.prepare(h, commit=not dispatch)
        tmux = await transport(h)
        queue = work.queue(h)
        if dispatch:
            await h.dispatch_user(h.route_a, "received")
            await h.ingest("ASSIST_TEXT", "done", "turn-end", final=True)
            kind = "dispatch_no_reply"
        else:
            await duty.tick(h, 301)
            kind = "thread_lead_return"
        row, = await duty.notices(h, kind)
        identity = row["notice_id"]
        if case in ("uncertain", "delivered"):
            assert not await queue.deliver_now(identity)
            assert len(tmux.inputs) == 1
            if case == "delivered":
                h.comms.submission_proof.landed = True
                assert await queue.deliver_now(identity)
        if not dispatch:
            await returned_ack(h)
        if case == "final":
            await duty.assistant(h, tags=["issue"])
        if case.endswith("-stage"):
            paste = tmux.paste
            cuts = []

            async def stage(*args, **kwargs):
                if dispatch:
                    await duty.setting(h, duty.ENFORCE, "off")
                await duty.assistant(h, tags=["issue"])
                cuts.append(case)
                await paste(*args, **kwargs)
            monkeypatch.setattr(tmux, "paste", stage)
        if case == "final" or case.endswith("-stage"):
            await queue.deliver_now(identity)
            if case.endswith("-stage"):
                assert cuts == [case]
            assert not tmux.inputs
            assert not await h.store.get_tell_delivery(identity)
            ended, = await duty.notices(h, kind)
            assert ended["terminal_reason"] == "reply_received"
            return
        await queue.deliver_now(identity)
        assert len(tmux.inputs) == 1
        h.comms.submission_proof.landed = True
        await queue.deliver_now(identity)
        await queue.drain_once(kinds=[kind], force=True)
        delivered, = await duty.notices(h, kind)
        assert delivered["delivered_at"] and not delivered["terminal_at"], delivered
        assert len(tmux.inputs) == 1
    duty.run(tmp_path, body)


def test_saved_work_moves_during_staging(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await work.setup(h)
        await work.return_due(h.composite)
        first, = await work.notices(h)
        paste = h.tmux.paste

        async def stage(*args, **kwargs):
            await work.bind(h, SENDER)
            await paste(*args, **kwargs)

        with monkeypatch.context() as staging:
            staging.setattr(h.tmux, "paste", stage)
            await work.drain(h)
        assert not h.inputs_at(SEAT_B)
        assert not await h.store.get_tell_delivery(first["tell_id"])
        proof = h.comms.submission_proof = _DelayedUserProof()
        for _ in range(2):
            await work.return_due(h.composite)
            await work.drain(h)
            proof.landed = True
        assert h.inputs_at(SENDER) == 1 and not h.inputs_at(SEAT_B)
        assert (await work.notices(h))[-1]["delivered_at"]
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["deliver", "final", "replace", "retagged"])
def test_lead_copy_at_staging(tmp_path, monkeypatch, case):
    async def body(h):
        await duty.prepare(h)
        tmux = await transport(h)
        notice, = await duty.notices(h, "thread_delivery")
        queue = work.queue(h)
        paste = tmux.paste
        cuts = []

        async def stage(*args, **kwargs):
            cuts.append(case)
            if case == "final":
                await duty.answer(h)
            elif case != "deliver":
                await duty.mutate(h, case)
            await paste(*args, **kwargs)

        monkeypatch.setattr(tmux, "paste", stage)
        await queue.deliver_now(notice["notice_id"])
        assert cuts == [case]
        assert len(tmux.inputs) == int(case == "deliver")
        if case == "deliver":
            h.comms.submission_proof.landed = True
            assert await queue.deliver_now(notice["notice_id"])
        else:
            assert not await h.store.get_tell_delivery(notice["tell_id"])
        assert len(tmux.inputs) == int(case == "deliver")
    duty.run(tmp_path, body)


def test_released_status_check_rejects_visibility_loss_at_staging(tmp_path, monkeypatch):
    from test_thread_answer import ANSWER, answer, save, seat, rpc
    from test_thread_status_enforcement import assigned_thread, notice_rows

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity, sequence = await assigned_thread(h)
        first = await save(h, identity, "first")
        await rpc(h, ANSWER, seat(h), request_id="reply", **answer(first, sequence))
        row, = await notice_rows(h)
        paste = h.tmux.paste
        cuts = []

        async def stage(*args, **kwargs):
            await rpc(h, "thread.lead.set", thread_id=identity, stream=SENDER)
            cuts.append(identity)
            await paste(*args, **kwargs)

        monkeypatch.setattr(h.tmux, "paste", stage)
        assert not await work.queue(h).deliver_now(row["notice_id"])
        assert cuts == [identity]
        assert not h.tmux.inputs and not await h.store.get_tell_delivery(row["tell_id"])
    _run(tmp_path, journey, front_desk=True)


def test_return_waits_for_carried_route_to_land(tmp_path, monkeypatch):
    import store_host_transfer as transfer
    from test_thread_leads import NEXT, seat

    async def body(h):
        await duty.prepare(h)
        await duty.tick(h, 301)
        await returned_ack(h)
        notice, = await duty.notices(h, "thread_lead_return")
        target = await seat(h, NEXT)
        tmux = await transport(h)
        monkeypatch.setattr(transfer, "load", lambda *_: {"composite": duty.ASSISTANT})
        monkeypatch.setattr(transfer, "audit", lambda *args, **kwargs: None)

        def carry(conn):
            with conn:
                transfer._carry_routes(conn, "move", duty.ROOT, h.generation, NEXT, target["session_generation"])

        await h.store.submit(carry)
        queue = work.queue(h)
        assert not await queue.deliver_now(notice["notice_id"])
        pending, = await duty.notices(h, "thread_lead_return")
        assert pending["recipient_stream_id"] == NEXT
        assert not pending["terminal_at"] and pending["attempts"] == 0
        assert not tmux.inputs and not await h.store.get_tell_delivery(notice["tell_id"])

        def land(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET delivery_state='landed' WHERE dispatch_id=?",
                             (h.dispatch,))

        await h.store.submit(land)
        h.comms.submission_proof.landed = True
        assert await queue.deliver_now(notice["notice_id"])
        assert [seat for seat, _ in tmux.inputs] == [NEXT.split(":")[1]]
    duty.run(tmp_path, body)


@pytest.mark.parametrize("settled", [False, True])
def test_rejected_context_restages_after_rechecking_the_return(tmp_path, monkeypatch, settled):
    from unittest.mock import Mock

    async def body(h):
        await duty.prepare(h)
        await duty.tick(h, 301)
        await returned_ack(h)
        row, = await duty.notices(h, "thread_lead_return")
        tmux = await transport(h)
        queue = work.queue(h)
        digest = Mock()
        digest.delivery.return_value = None
        h.comms.front_desk_digest = digest
        context = {"batch_ids": ["withdrawn"]}
        monkeypatch.setattr(h.comms, "_take_front_desk_context", lambda *args: ("obsolete context", context))
        monkeypatch.setattr(h.store, "attachment_intent_check", lambda *_: False, raising=False)
        staged = []
        paste = tmux.paste

        async def stage(name, text, **kwargs):
            staged.append(text)
            if settled and len(staged) == 2:
                await duty.assistant(h, tags=["issue"])
            await paste(name, text, **kwargs)

        monkeypatch.setattr(tmux, "paste", stage)
        h.comms.submission_proof.landed = True
        await queue.deliver_now(row["notice_id"])
        assert staged == ["obsolete context", row["body"]]
        assert [text for _, text in tmux.inputs] == ([] if settled else [row["body"]])
        assert bool(await h.store.get_tell_delivery(row["tell_id"])) != settled
        digest.finish_context.assert_called_once_with(context)
    duty.run(tmp_path, body)
