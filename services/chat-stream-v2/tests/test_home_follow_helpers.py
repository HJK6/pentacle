"""A report can cross a delay only for the exact commissioned helper and reply."""
import pytest

from test_home_continuation import begin, checks, first, mark, notices, queue, replies
from test_home_handover import pump
from test_thread_direct import native_event
from test_thread_home_route import SEAT_B, journey_of, query

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def launch(h, tmp_path, monkeypatch, **extra):
    from commissioner_capacity import CommissionerCapacity
    from start_threads import StartThreads
    from test_spawn_idempotency_key_honoring import _native_message
    from test_thread_spawn import _TokenTmux, _native_machine, SpawnCtl

    host = SEAT_B.split(":")[0]
    child = host + ":helper"
    pane = _TokenTmux()
    ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
    ctl.commissioner_claim = CommissionerCapacity(h.server).prepare_claim
    ctl.start_threads = StartThreads(h.ledger)
    monkeypatch.setattr(h.server, "spawnctl", ctl)

    async def paste(name, text):
        await native_event(h, child, text, "user", "child-prompt")

    async def confirmed(*args, **kwargs):
        return bool(await query(h, "SELECT 1 FROM session_event_tail WHERE stream_id=?", child))

    pane.paste = paste
    monkeypatch.setattr(ctl, "_confirm_brief_delivery", confirmed)
    msg = _native_message(parent_stream_id=SEAT_B, _auth_context=h.lead, role="worker",
                          prompt="Check the opening hours", session_name="helper", **extra)
    reply = await ctl.spawn(msg, host)
    assert reply["type"] == "spawn.ok"
    seat = await h.store.fetch_session(host, "helper")
    return child, seat["session_generation"]


async def report(h, child, generation, msg_id=0):
    from ledger import Ledger
    from uuid import uuid4
    h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
    msg = dict(type="report", from_stream_id=child, report_id=str(uuid4()), msg_id=msg_id,
               status="done", summary="The venue stays open until five", findings=[], no_findings=True, next_action="Review",
               _auth_context=h.peer(stream_id=child, session_generation=generation))
    assert (await h.server._on_report(msg))["durability_ack"]
    return msg


def test_helper_between_delay_and_result(tmp_path, monkeypatch):
    import home_handover
    import home_continuation
    from types import SimpleNamespace

    async def body(h, client):
        await begin(h, client, monkeypatch)
        child, generation = await launch(h, tmp_path, monkeypatch)
        await first(h)
        worker = queue(h, monkeypatch)
        await worker.drain_once(force=True)
        await native_event(h, SEAT_B, "Next update in 5 minutes.", "assistant", "wait")
        await pump(h)
        _, (part,) = await mark(h, "build")
        due = part["follow"]["due"]
        assert len(part["follow"]["rounds"]) == 1
        msg = await report(h, child, generation)
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 3
        await native_event(h, SEAT_B, "I checked the helper report", "assistant", "read-report")
        await pump(h)
        assert not await notices(h)
        assert (await h.server._on_report(msg))["durability_ack"]
        await home_handover.drain(h.ledger, now=due)
        assert len(await checks(h)) == 2
        monkeypatch.setattr(home_continuation, "time", SimpleNamespace(time=lambda: due))
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 4
        await native_event(h, SEAT_B, "It closes at five", "assistant", "result")
        await pump(h)
        assert [e["text"] for e in await replies(client)] == ["Started", "It closes at five"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("cause", ["other_input", "second_assignment", "queued", "not_spawn", "missing_link",
                                    "new_generation", "mixed", "inside_check", "late_launch"])
def test_report_does_not_confer_continuation_rights(tmp_path, monkeypatch, cause):
    import home_handover

    async def body(h, client):
        await begin(h, client, monkeypatch)
        if cause != "late_launch":
            child, generation = await launch(h, tmp_path, monkeypatch,
                **({"home_message_id": "another-task"} if cause == "other_input" else {}))
        await first(h)
        worker = queue(h, monkeypatch)
        await worker.drain_once(force=True)
        if cause != "inside_check":
            await native_event(h, SEAT_B, "Next update in 5 minutes.", "assistant", "delay")
            await pump(h)
        if cause == "late_launch":
            child, generation = await launch(h, tmp_path, monkeypatch)
        if cause == "second_assignment":
            await native_event(h, child, "Work on an unrelated assignment", "user", "incoming-work")
        if cause == "queued":
            await h.store.append_send_receipt(to_stream_id=child, request_id="another", receipt_id="later",
                state="landed", wire_text="New assignment", display_text="New assignment", attachments=[],
                delivery="landed", submission_confirmed=True, reason="provider_queued",
                actor_stream_id=SEAT_B, actor_trusted=True)
        await report(h, child, generation, 55 if cause == "not_spawn" else 0)
        await worker.drain_once(force=True)
        assert h.inputs_at(SEAT_B) == 3
        if cause in ("missing_link", "new_generation"):
            def damage(conn):
                with conn:
                    data = home_handover.read(conn, h.ledger.composite_stream, "build")
                    helpers = data["parts"][0]["helpers"]
                    if cause == "missing_link":
                        helpers.clear()
                    else:
                        helpers[0]["child_generation"] = "another"
                    home_handover._save(conn, h.ledger.composite_stream, "build", data, "result_open")
            await h.store.submit(damage)
        if cause == "mixed":
            await native_event(h, SEAT_B, "An unrelated message", "user", "unrelated")
        await native_event(h, SEAT_B, "Private update", "assistant", "local")
        await pump(h)
        await pump(h)
        assert len(await notices(h)) == 1
        assert len(await checks(h)) == 1
        assert [e["text"] for e in await replies(client)] == ["Started"]
    journey_of(tmp_path, monkeypatch, body)


def test_unresolved_claim_does_not_block_an_ordinary_launch(tmp_path, monkeypatch):
    import thread_native

    async def body(h, client):
        await begin(h, client, monkeypatch)
        monkeypatch.setattr(thread_native, "winning_claim", lambda *_: None)
        await launch(h, tmp_path, monkeypatch)
        _, (part,) = await mark(h, "build")
        assert not part.get("helpers")
    journey_of(tmp_path, monkeypatch, body)
