"""Only the operator can drop a stopped request. Ordinary closure remains independent."""
from contextlib import closing
from time import time

import pytest

import test_send_semantics
import thread_tags as tags
from _shared.notifications_store import NotificationStore
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_answer import ANSWER, status
from test_thread_closed_origin_filing import HOME
from test_thread_finish_notice import settle
from test_thread_labels import replies
from test_thread_plus_manual import Pane, seat, show
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_reply_successors import FINAL, closed_origin, first_transfer
from test_thread_review import cleanup, reviewed, switch
from test_thread_rolling import enable as enable_rolling
from test_thread_spawn import SpawnCtl, _native_machine, clients, operator, prepare
from test_thread_work_notice import drain, pending
from thread_record import lookup
from thread_reply_duty import return_due
from thread_work_notice import SECURITY

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
REQUEST = "Are the labels blue?"


async def route(h):
    return await h.store.read_feature(lambda c: dict(lookup(c, "followup")))


async def stop(h, patch, fields):
    with pytest.raises(VerbError, match="thread_work_not_stopped"):
        await rpc(h, ANSWER, **fields)
    await return_due(h.composite)
    with patch.context() as denied:
        denied.setattr(h.ledger, "public_append_standing_checker", lambda conn, source: True, raising=False)
        await drain(h)
        with pytest.raises(VerbError, match="thread_public_append_unauthorized"):
            await rpc(h, ANSWER, **fields)
    assert (await route(h))["error_code"] == SECURITY


async def drop(h, saved, fields):
    await return_due(h.composite)
    await drain(h)
    before = await route(h)
    assert before["error_code"] == SECURITY and before["answered_by_event_id"] is None
    assert before["dispatch_id"] == saved["dispatch_id"] and await pending(h) == ["followup"]
    with pytest.raises(VerbError, match="thread_direct_unauthorized"):
        await rpc(h, ANSWER, seat(h, FINAL), **fields)
    assert h.inputs_at(FINAL) == 0
    with pytest.raises(ValueError, match="thread_pending_reply"):
        await cleanup(h, seat(h, SEAT_A), key="blocked", identity=h.thread, ruling_message_id="ruling")
    result = await rpc(h, ANSWER, **fields)
    assert result["state"] == "dropped" and not result["duplicate"]
    assert (await status(h, saved))["state"] == "dropped" and not await pending(h)
    assert await rpc(h, ANSWER, **fields) == dict(result, duplicate=True)
    with pytest.raises(VerbError, match="thread_reply_invalid"):
        await rpc(h, ANSWER, **dict(fields, dispatch_id="invalid"))
    with pytest.raises(VerbError, match="thread_request_conflict"):
        await rpc(h, ANSWER, **dict(fields, reason="Different decision"))
    after = await route(h)
    assert after["answered_by_event_id"] is None
    for field in ("event_id", "dispatch_id", "body", "actor_stream_id"):
        assert after[field] == before[field]


async def finish(h, client, desk, tid, point, case):
    await rpc(h, "thread.update", seat(h, FINAL), thread_id=tid, key="file",
              changes=[dict(kind="filing", point=point["point"], home=HOME)])
    assert (await reviewed(h, desk, identity=tid))["placed"]
    if case == "offline":
        since = int(time())
        row = await h.store.fetch_session(*FINAL.split(":"))
        assert row["session_generation"] == h.gen[FINAL] and row["status"] == "open"
        changed = await h.store.update_session(*FINAL.split(":"), expected_generation=row["created_at"],
                                               offline_since_ts=since)
        assert changed and changed["session_generation"] == h.gen[FINAL] and changed["offline_since_ts"] == since
        assert (await show(client, tid))["lead"] == dict(stream_id=FINAL, generation=h.gen[FINAL])
        await h.sessions.refresh()
        row = await h.store.fetch_session(*FINAL.split(":"))
        assert row["offline_since_ts"] == since and row["closed_at"] is None and row["pane_status"] == "pane_alive"
        assert (await show(client, tid))["lead"] == dict(stream_id=FINAL, generation=h.gen[FINAL])
        assert await replies(h, [tid]) == [False]
    elif case == "reassigned":
        await command(h, "lead.set", tid, caller=desk, stream=SENDER)
        assert (await show(client, tid))["lead"] == dict(stream_id=SENDER, generation=h.gen[SENDER])
    elif case == "cleared":
        await command(h, "lead.clear", tid, caller=desk)
        assert not (await show(client, tid)).get("lead")
        assert await replies(h, [tid]) == [False]
    with pytest.raises(ValueError, match="thread_cleanup_unauthorized"):
        await cleanup(h, desk, key="invalid", identity=tid, ruling_message_id="absent")
    revision = (await command(h, "show", tid))["revision"]
    for _ in range(2):
        result = await cleanup(h, desk, key="agreed", identity=tid,
                               expected_revision=revision, ruling_message_id="ruling")
        assert result["state"] == "finished"
    await settle()
    assert await replies(h, [tid]) == [False]
    assert await h.store.read_feature(lambda c: c.execute(
        "SELECT count(*) FROM v2_thread_events WHERE thread_id=? AND operation='finished'", (tid,)
    ).fetchone()[0]) == 1


def test_operator_drop_then_finish(tmp_path, monkeypatch):
    journey_case(tmp_path, monkeypatch, "drop")


@pytest.mark.parametrize("case", ["offline", "reassigned", "cleared"])
def test_ordinary_finish_without_answering_lead(tmp_path, monkeypatch, case):
    journey_case(tmp_path, monkeypatch, case)


def journey_case(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "operator-drop.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        machine = _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=machine))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            desk = seat(h, SEAT_A)
            tid, _, point = await closed_origin(h, client, filing, monkeypatch, desk)
            await first_transfer(h, client, machine, tid, desk)
            h.thread = tid
            h.ledger.questions_path = str(tmp_path / "questions.db")
            with closing(NotificationStore(h.ledger.questions_path)):
                await switch(h, tags.CLOSE_CHECK, "on")
                await switch(h, tags.CLOSE_NOTICE, "on")
                await enable_rolling(h, await command(h, "due", caller=desk, preview=True))
                if case == "drop":
                    saved = await client.rpc("thread_ledger.thread.append.v2", thread_id=tid,
                                             request_id="followup", input=REQUEST)
                    assert saved["state"] == "saved"
                    # Only the resumed lead can classify the question before the later assignments.
                    source = dict(subject_kind="operator_message", subject_stream="thread:" + tid,
                                  subject_id="followup")
                    await rpc(h, "thread.update", seat(h, SEAT_B), thread_id=tid, key="classify",
                              changes=[dict(kind="mark", source=source, classification="query")])
                    fields = dict(thread_id=tid, request_id="drop", original_request_id="followup",
                                  dispatch_id=saved["dispatch_id"], state="dropped", reason="Operator stopped work")
                    await stop(h, monkeypatch, fields)
                await command(h, "lead.set", tid, caller=desk, stream=SENDER)
                opened = await h.sessions.open(*FINAL.split(":"), provider="codex", pane_status="pane_alive")
                h.gen[FINAL] = opened["session_generation"]
                await h.store.update_session(*FINAL.split(":"), visibility="hidden")
                await h.sessions.refresh()
                await command(h, "lead.set", tid, caller=desk, stream=FINAL)
                assert await replies(h, [tid]) == [True]
                if case == "drop":
                    await drop(h, saved, fields)
                await finish(h, client, desk, tid, point, case)

    _run(tmp_path, journey, front_desk=True)
