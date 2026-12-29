"""Only a never-used New Chat may expire at the discussion check."""

from contextlib import closing

import pytest

from _shared.notifications_store import NotificationStore
import thread_chat
import thread_lifecycle
import thread_staffing
import thread_tags as tags
import thread_work_notice
from test_question_contract_d3 import _ask
from test_thread_archive import desk, show, status
from test_thread_spawn import (SPAWN, SpawnCtl, _native_machine, _run, _TokenTmux, choice, enable,
                               install_transcript, native_event, prepare)

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


class Pane(_TokenTmux):
    async def capture(self, name):
        return "❯\n⏵⏵ bypass permissions"


@pytest.mark.parametrize("case", [
    "empty", "input", "answer", "working", "unknown", "sending", "race", "home",
    "question", "queued", "held", "filed", "wait", "after-hour", "changed", "unbound",
])
def test_hourly_new_chat(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        ledger.filing = filing
        ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(ledger.questions_path)):
            pass
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(),
                                                          machine=_native_machine(tmp_path)))
        async with desk(h, tmp_path, monkeypatch) as d:
            await enable(h)
            first = await d.phone.rpc(SPAWN, request_id="empty", **choice())
            assert first["type"] == SPAWN + ".ok", first
            identity, lead = first["thread_id"], first["chat"]
            sid = lead["stream_id"]
            name = sid.split(":", 1)[1]
            install_transcript(h, monkeypatch)
            opened = await ledger.write(lambda c: thread_chat._plus_opening(c, identity)["created_at"])
            start = tags.instant(opened).timestamp()
            monkeypatch.setattr(thread_staffing, "time", lambda: start + 3599)
            await thread_work_notice.tick(ledger)
            assert (await show(d.web, identity))["state"] == "open" and not d.closed

            async def send():
                result = await d.web.rpc("send", to_stream_id=sid, request_id="first",
                                         optimistic_id="first", text="First message")
                assert result.get("submission_confirmed"), result

            if case == "input":
                await send()
            if case == "answer":
                await native_event(h, sid, "A reply", "assistant", "reply")
            if case == "working":
                h.sessions.apply_live(sid, working=True)
            if case == "unknown":
                d.idle = False
            if case == "sending":
                def fence(conn):
                    with conn:
                        conn.execute("INSERT INTO v2_chat_send_fences VALUES ('first',?,?,?,1)",
                                     (identity, sid, lead["generation"]))
                await ledger.write(fence)
            if case in ("home", "queued", "held", "filed"):
                def seed(conn):
                    with conn:
                        if case == "home":
                            conn.execute("INSERT INTO v2_assistant_home_threads(thread_id,stream_id,canonical) VALUES (?,?,0)",
                                         (identity, ledger.composite_stream))
                        elif case == "filed":
                            conn.execute("INSERT INTO v2_thread_work_tags VALUES ('report:fixture',?,?,NULL)",
                                         (identity, identity))
                        else:
                            conn.execute("""INSERT INTO v2_send_receipts(to_stream_id,request_id,receipt_id,state,
                                content_kind,delivery,created_at,reason) VALUES (?, 'q', 'q', 'accepted', 'text', ?, ?, ?)""",
                                (sid, case, tags.timestamp(), "front_desk_held" if case == "held" else "provider_queued"))
                await ledger.write(seed)
            if case == "question":
                with closing(NotificationStore(ledger.questions_path)) as db:
                    db.create_agent_question(origin_thread_id=identity, envelope={
                        **_ask("q", producer=sid)["envelope"], "producer_session_generation": lead["generation"]})
            if case == "unbound":
                def unbound(*args):
                    raise ValueError("thread_review_no_desk")
                monkeypatch.setattr(thread_staffing.thread_review_events, "binding", unbound)
            if case == "wait":
                def not_quiet(*args, **kwargs):
                    raise thread_lifecycle.Wait("thread_pending_reply")
                monkeypatch.setattr(thread_lifecycle, "_require_quiet", not_quiet)
            if case in ("race", "changed"):
                close = thread_lifecycle.close

                async def arriving(*args, **kwargs):
                    if case == "race":
                        await send()
                    else:
                        await native_event(h, sid, "About to finish", "assistant", "last-second")
                    return await close(*args, **kwargs)
                monkeypatch.setattr(thread_lifecycle, "close", arriving)

            monkeypatch.setattr(thread_staffing, "time", lambda: start + (7200 if case == "after-hour" else 3600))
            await thread_work_notice.tick(ledger)
            if case == "home":
                assert not d.closed and await status(h, name) == "open"
                return
            after = await show(d.web, identity)
            if case in ("empty", "after-hour"):
                for view in ({}, {"overview": True, "include_context": True}):
                    for state in ({}, {"state": "finished"}):
                        listing = await d.phone.rpc("thread_ledger.thread.list", **view, **state)
                        assert identity not in {row["thread_id"] for row in listing["threads"]}
                assert after["state"] == "finished"
                await thread_work_notice.tick(ledger)
                assert d.closed == [name] and await status(h, name) == "closed"
                again = await d.phone.rpc("thread_ledger.thread.reopen", thread_id=identity,
                                          request_id="reopen", expected_revision=after["revision"], reason="Continue")
                assert again["type"] == "thread_ledger.thread.reopen.ok", again
                listing = await d.web.rpc("thread_ledger.thread.list", overview=True, include_context=True)
                assert identity in {row["thread_id"] for row in listing["threads"]}
            else:
                assert after["state"] == "open" and not d.closed and await status(h, name) == "open"
                if case in ("input", "race"):
                    assert h.inputs_at(sid) == 1
                assert not await ledger.write(lambda c: thread_lifecycle.waiting(c, identity))
                assert not await ledger.write(lambda c: c.execute(
                    "SELECT 1 FROM v2_thread_archives WHERE thread_id=?", (identity,)).fetchone())

    _run(tmp_path, journey, front_desk=True)
