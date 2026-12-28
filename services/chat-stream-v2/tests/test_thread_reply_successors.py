"""Operator replies and an independently authorized desk finish across desk changes."""

from contextlib import closing
import uuid

import pytest

import test_send_semantics
import thread_direct
import thread_tags as tags
from _shared.notifications_store import NotificationStore
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_closed_origin_filing import HOME, LANE, lane, transfer
from test_thread_direct import close_lead
from test_thread_finish_notice import settle
from test_thread_labels import app_reply, replies
from test_thread_lane_filing import request
from test_thread_lead_resume import resume
from test_thread_overlap import restart
from test_thread_plus_manual import Pane, assert_closed, seat, show
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_reply_ambiguity import forget_opening
from test_thread_review import cleanup, reviewed, switch
from test_thread_rolling import enable as enable_rolling
from test_thread_spawn import (HOST, SPAWN, SpawnCtl, _native_machine, choice, clients,
                               enable, install_transcript, native_event, operator, prepare)
from v2_runtime import iso_now

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
FINAL = f"{HOST}:seat-final"


def assignments(conn, tid):
    return [tuple(row) for row in conn.execute("""
        SELECT e.sequence,e.actor,e.actor_generation,l.previous_stream_id,l.previous_generation,
               l.lead_stream_id,l.lead_generation
        FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
        WHERE e.thread_id=? AND e.operation='lead_set' ORDER BY e.sequence""", (tid,))]


async def closed_origin(h, client, filing, patch, desk):
    await enable(h)
    await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
    await filing.tick()
    await switch(h, tags.STATUS_ENFORCEMENT, "on")
    opened = await client.rpc(SPAWN, request_id="plus", **choice())
    tid, original = opened["thread_id"], opened["chat"]
    sid = original["stream_id"]
    h.gen[sid] = original["generation"]
    install_transcript(h, patch)
    sent = await client.rpc("send", to_stream_id=sid, request_id="ruling", optimistic_id="ruling",
                            text="Use blue labels. Yes, close this discussion once that decision is filed.")
    assert sent["submission_confirmed"]
    await native_event(h, sid, "Blue labels confirmed.", "assistant", "answer")
    await filing.tick()
    source = dict(subject_kind="direct_message", subject_stream=sid, subject_id="ruling")
    origin = seat(h, sid)
    await rpc(h, "thread.update", origin, thread_id=tid, key="decision", changes=[
        dict(kind="objective", text="Choose the label color.", source=source),
        dict(kind="decision", choice="Blue labels.", source=source)])
    point, = (await rpc(h, "thread.status", origin, thread_id=tid))["open_points"]
    assert point["source"]["subject_id"] == "ruling"
    await h.store.submit(lambda c: lane(c, h.ledger.composite_stream))
    position = (await show(client, tid))["filing"]["sequence"]
    assert (await rpc(h, "thread.file", desk, **request(tid, LANE, position)))["home_lane"] == LANE
    await h.store.mark_closed(*sid.split(":"), closed_at=iso_now(), pane_status="pane_dead",
                              expected_generation=h.gen[sid], close_kind="manager_close",
                              death_evidence="terminated")
    await h.sessions.refresh()
    return tid, original, point


async def first_transfer(h, client, machine, tid, desk):
    # Give the first successor a real native identity. The service records the resume.
    host, name = SEAT_B.split(":")
    await close_lead(h, dict(stream_id=SEAT_B, generation=h.gen[SEAT_B]))
    native = str(uuid.uuid4())
    opened = await h.sessions.open(host, name, provider="claude", pane_status="pane_alive",
                                   claude_session_id=native)
    previous = h.gen[SEAT_B] = opened["session_generation"]
    await command(h, "lead.set", tid, caller=desk, stream=SEAT_B)
    assert (await show(client, tid))["append_protocol"] == "composite_v2"
    await close_lead(h, dict(stream_id=SEAT_B, generation=previous))
    ledger, filing = await restart(h, h.ledger)
    h.composite.thread_ledger = ledger
    h.server.handlers.update(ledger.wire_handlers())
    await resume(client, machine, SEAT_B, native)
    current = await h.store.fetch_session(host, name)
    h.gen[SEAT_B] = current["session_generation"]
    assert h.gen[SEAT_B] != previous
    for _ in range(3):
        await filing.tick()
    after = await show(client, tid)
    assert after["lead"] == dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
    assert after["append_protocol"] == "composite_v2"
    return previous


async def reply(h, client, tid, expected):
    detail = await show(client, tid)
    assert detail["lead_qualifies"] and detail["lead"]["stream_id"] == expected
    assert "chat" not in detail and "chat_resume" not in detail
    assert (await show(client, tid, legacy=True))["append_target"] == detail["lead"]
    assert await replies(h, [tid]) == [True], "desk successor is missing the operator reply route"
    assert app_reply(detail) and detail["append_protocol"] == "composite_v2"
    assert detail["append_target"] is None
    args = dict(thread_id=tid, input="Please check the legend.", request_id="followup")
    saved = await client.rpc("thread_ledger.thread.append.v2", **args)
    assert saved.get("state") == "saved", saved
    again = await client.rpc("thread_ledger.thread.append.v2", **args)
    assert again["dispatch_id"] == saved["dispatch_id"]


async def finish(h, client, tid, point, desk, case):
    with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
        await cleanup(h, desk, key="invalid", identity=tid, ruling_message_id="absent")
    if case == "open-point":
        with pytest.raises(ValueError) as refusal:
            await cleanup(h, desk, key="unsettled", identity=tid)
        assert "thread_close_unsettled" in str(refusal.value) and "not filed " + point["id"] in str(refusal.value)
        assert (await show(client, tid))["state"] == "open"
        return
    await rpc(h, "thread.update", seat(h, FINAL), thread_id=tid, key="file",
              changes=[dict(kind="filing", point=point["point"], home=HOME)])
    assert (await reviewed(h, desk, identity=tid))["placed"]
    if case == "no-reply":
        await close_lead(h, dict(stream_id=FINAL, generation=h.gen[FINAL]))
        assert await replies(h, [tid]) == [True]  # A reply is saved and waits for the desk.
    revision = (await command(h, "show", tid))["revision"]
    for _ in range(2):
        result = await cleanup(h, desk, key="agreed", identity=tid, expected_revision=revision)
        assert result["state"] == "finished"
    await settle()
    assert await replies(h, [tid]) == [False]
    assert await h.store.read_feature(lambda c: c.execute(
        "SELECT count(*) FROM v2_thread_events WHERE thread_id=? AND operation='finished'", (tid,)
    ).fetchone()[0]) == 1


@pytest.mark.parametrize("case", ["second", "visible", "hidden", "operator-middle", "cleared",
                                  "private-seat", "wrong-desk", "open-point", "filed", "no-reply"])
def test_desk_successors(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "successors.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        machine = _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=machine))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            desk = seat(h, SEAT_A)
            tid, original, point = await closed_origin(h, client, filing, monkeypatch, desk)
            first = await first_transfer(h, client, machine, tid, desk)
            h.ledger.questions_path = str(tmp_path / "questions.db")
            with closing(NotificationStore(h.ledger.questions_path)):
                await switch(h, tags.CLOSE_CHECK, "on")
                await switch(h, tags.CLOSE_NOTICE, "on")
                await enable_rolling(h, await command(h, "due", caller=desk, preview=True))
                before = await h.store.read_feature(lambda c: transfer(c, tid))
                rows = await h.store.read_feature(lambda c: assignments(c, tid))
                _, initial, resumed = rows
                assert initial[1:] == (SEAT_A, h.gen[SEAT_A], original["stream_id"], original["generation"],
                                       SEAT_B, first)
                assert resumed[1:] == ("thread-resume", None, SEAT_B, first, SEAT_B, h.gen[SEAT_B])
                assert before[1][0][:2] == (original["stream_id"], initial[0])
                if case == "cleared":
                    await command(h, "lead.clear", tid, caller=desk)
                if case == "operator-middle":
                    await command(h, "lead.set", tid, stream=SENDER)
                else:
                    await command(h, "lead.set", tid, caller=desk, stream=SENDER)
                if case == "second":
                    await reply(h, client, tid, SENDER)
                    return

                final = await h.sessions.open(*FINAL.split(":"), provider="codex", pane_status="pane_alive")
                h.gen[FINAL] = final["session_generation"]
                if case not in ("visible", "operator-middle", "cleared"):
                    await h.store.update_session(*FINAL.split(":"), visibility="hidden")
                    await h.sessions.refresh()
                    assert (await h.store.fetch_session(*FINAL.split(":")))["visibility"] == "hidden"
                if case in ("private-seat", "wrong-desk"):
                    # Neither an agent of a private conversation nor a former desk can change who receives the replies.
                    if case == "private-seat":
                        membership = thread_direct.membership
                        monkeypatch.setattr(thread_direct, "membership",
                                            lambda c, sid: "thr-" + "a" * 32 if sid == FINAL else membership(c, sid))
                    else:
                        binding = h.ledger.composite.owed.binding
                        monkeypatch.setattr(h.ledger.composite.owed, "binding",
                                            lambda c: dict(binding(c), generation="other-generation"))
                    unchanged = await h.store.read_feature(lambda c: assignments(c, tid))
                    with pytest.raises(ValueError, match="thread_lead_seat_ineligible" if case == "private-seat"
                                       else "thread_ledger_unauthorized"):
                        await command(h, "lead.set", tid, caller=desk, stream=FINAL)
                    assert await h.store.read_feature(lambda c: assignments(c, tid)) == unchanged
                    await reply(h, client, tid, SENDER)
                    if case == "private-seat":
                        # A thread whose own opening agent is private belongs to nobody's ordinary replies.
                        monkeypatch.setattr(thread_direct, "membership", lambda c, sid: "thr-" + "a" * 32
                                            if sid == original["stream_id"] else membership(c, sid))
                    else:
                        await h.store.submit(lambda c: forget_opening(c, tid))
                    assert await replies(h, [tid]) == [False]
                    await assert_closed(client, tid)
                    assert h.inputs_at(FINAL) == h.inputs_at(SENDER) == 0
                    return
                await command(h, "lead.set", tid, caller=desk, stream=FINAL)
                assert await h.store.read_feature(lambda c: transfer(c, tid)) == before
                *_, middle, last = await h.store.read_feature(lambda c: assignments(c, tid))
                assert last[1:] == (SEAT_A, h.gen[SEAT_A], SENDER, h.gen[SENDER], FINAL, h.gen[FINAL])
                if case in ("operator-middle", "cleared"):
                    await reply(h, client, tid, FINAL)
                    return
                assert middle[1:] == (SEAT_A, h.gen[SEAT_A], SEAT_B, h.gen[SEAT_B], SENDER, h.gen[SENDER])
                if case in ("visible", "hidden"):
                    await reply(h, client, tid, FINAL)
                else:
                    await finish(h, client, tid, point, desk, case)

    _run(tmp_path, journey, front_desk=True)
