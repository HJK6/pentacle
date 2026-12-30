"""Status claims and service turns during an ongoing Home discussion."""
import json
import time

import pytest

import thread_status_reminders as reminders
from test_home_continuation import begin, checks, mark, notices, pump, queue, replies
from test_home_idea_chat import planner
from test_thread_direct import native_event
from test_thread_home_route import SEAT_B, classify, journey_of, rpc, say
from test_thread_status_enforcement import notice_rows
from thread_filing import ThreadLedgerFiling


pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def ended(h, stream, generation):
    await h.ledger.proven_turn_ended(stream, generation, time.time() - 60, time.time() + 1)


@pytest.mark.parametrize("new", [False, True])
@pytest.mark.parametrize("first_check", [True, False])
def test_default_status_yields_to_continuation(tmp_path, monkeypatch, new, first_check):
    async def body(h, client):
        if new:
            from types import SimpleNamespace
            import machines
            monkeypatch.setattr(machines, "load_machines", lambda: [SimpleNamespace(
                is_local=True, codex_bin="/absent", claude_bin="/bin/echo")])
            h.planner_provider = "claude"
            planner(h, tmp_path, monkeypatch)
            row, own = await say(h, client, "build", text="Plan an outing")
            await classify(h, row, own, {"places": [{"new": "Outing"}], "ongoing": True})
            await pump(h)
        else:
            await begin(h, client, monkeypatch)
        _, (part,) = await mark(h, "build")
        binding = part["binding"]
        target, generation = binding["stream_id"], binding["generation"]
        assert await h.store.submit(reminders.coverage.activation)
        await native_event(h, target, "Started", "assistant", "first")
        await ThreadLedgerFiling(h.ledger).tick()
        if first_check:
            await ended(h, target, generation)
        await pump(h)
        if not first_check:
            await ended(h, target, generation)
        assert not await notice_rows(h)
        await queue(h, monkeypatch).drain_once(force=True)
        assert h.inputs_at(target) == 2
        await native_event(h, target, "Ready", "assistant", "result")
        await ended(h, target, generation)
        await pump(h)
        assert [x["text"] for x in await replies(client)] == ["Started", "Ready"]
        assert not await notices(h) and not await notice_rows(h)
        await native_event(h, target, "Another question", "user", "later")
        await native_event(h, target, "Another answer", "assistant", "answer")
        await ended(h, target, generation)
        notice, = await notice_rows(h)
        assert "no saved objective" in notice["body"]
        assert await h.store.submit(lambda c: reminders.notice_current(c, h.ledger, notice, target, generation))
    journey_of(tmp_path, monkeypatch, body)


def test_status_already_waiting_before_handover(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        await native_event(h, SEAT_B, "Initial question", "user", "earlier")
        await native_event(h, SEAT_B, "Earlier answer", "assistant", "earlier-answer")
        await ended(h, SEAT_B, h.gen[SEAT_B])
        notice, = await notice_rows(h)
        async def current():
            return await h.store.submit(lambda c: reminders.notice_current(c, h.ledger, notice, SEAT_B, h.gen[SEAT_B]))
        assert await current()
        row, own = await say(h, client, "build", text="Plan an outing")
        await classify(h, row, own, {"places": [h.thread], "ongoing": True})
        assert not await current()
    journey_of(tmp_path, monkeypatch, body)


async def deliver(h, worker, kind, monkeypatch):
    from test_thread_home_route import query

    generation = h.gen[SEAT_B]
    if kind == "wake":
        now = time.time()
        await h.store.register_watch_wake("wake", SEAT_B, generation,
            dict(request_id="later", note="Check the schedule", delay_seconds=60), now=now)
        await h.store.evaluate_watch_wake({}, now=now + 60, wakes_only=True)
        row, = await query(h, "SELECT notice_id FROM v2_outbound_notices WHERE kind='wake'")
        key = row["notice_id"]
        assert await worker.deliver_now(key)
    elif kind == "context":
        key = "context-nudge:" + "7" * 64
        text = "Review the transcript size"
        birth = h.sessions.get(SEAT_B)["created_at"]
        address = json.dumps([SEAT_B, birth], separators=(",", ":"))
        await h.store.record_nudge(SEAT_B, "context_advisory", now := time.time(), json.dumps(dict(
            generation=birth, deliveries={address: dict(tell_id=key, message=text, last_attempt=now)})))
        response = await h.comms.tell(dict(stream_id=SEAT_B, tell_id=key, message=text,
            _notice_source=dict(detail="context_advisory", subject_stream=SEAT_B, subject_generation=generation)))
        assert response["delivery_status"] == "delivered"
    else:
        if kind == "help":
            import thread_staffing
            import thread_work_notice
            key = thread_work_notice.ASSIGNMENT + "test"
            decision = (key, (SEAT_B, generation), "Check the assignment")
            monkeypatch.setattr(thread_staffing.Scan, "notice", lambda self, thread: decision)

            def enqueue(conn):
                with conn:
                    event = conn.execute("SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?", (h.thread,)).fetchone()
                    thread_work_notice._schedule(conn, decision, ("thread_event", "", str(event[0])))
            await h.store.submit(enqueue)
            assert await worker.deliver_now(key)
        else:
            key = "title:test"
            async def due(row):
                return None
            worker.register_kind("title_nudge", guard=due)
            await worker.enqueue(kind="title_nudge", dedupe_key=key, recipient_stream_id=SEAT_B,
                tell_id=key, body="Choose a title", metadata=dict(recipient_generation=generation))
            assert await worker.deliver_now(key)
    return key


@pytest.mark.parametrize("kind", ["wake", "context", "help", "title"])
@pytest.mark.parametrize("when", ["queued", "stale", "delay", "mixed"])
def test_only_separate_service_turns_may_pass(tmp_path, monkeypatch, kind, when):
    from types import SimpleNamespace
    from test_home_result import first
    import home_continuation
    import home_handover

    async def body(h, client):
        await begin(h, client, monkeypatch)
        await first(h)
        worker = queue(h, monkeypatch)
        if when not in ("queued", "stale"):
            await worker.drain_once(force=True)
        if when == "delay":
            await native_event(h, SEAT_B, "Next update in 5 minutes.", "assistant", "later")
            await pump(h)
        _, (part,) = await mark(h, "build")
        state = part["follow"]
        paste = h.tmux.paste

        async def entered(name, text, *, on_enter=None, **options):
            if on_enter:
                on_enter(time.monotonic())
            await paste(name, text, **options)

        monkeypatch.setattr(h.tmux, "paste", entered)
        await deliver(h, worker, kind, monkeypatch)
        if when == "stale":
            # A worker races ahead of the next ledger tick. No body may be pasted.
            assert not await worker.deliver_now(state["notice"])
            assert h.inputs_at(SEAT_B) == 2
        # A drain can see the service input before it sees its final.
        await pump(h)
        await native_event(h, SEAT_B, "Internal response", "assistant", "service")
        await pump(h)
        await pump(h)
        assert [r["text"] for r in await replies(client)] == ["Started"]
        if when == "mixed":
            assert len(await notices(h)) == 1
            return
        assert not await notices(h)
        _, (current,) = await mark(h, "build")
        for clock in ("due", "deadline"):
            assert current["follow"][clock] == state[clock]
        due = max(time.time(), state["due"])
        await home_handover.drain(h.ledger, now=due)
        monkeypatch.setattr(home_continuation, "time", SimpleNamespace(time=lambda: due))
        await worker.drain_once(force=True)
        await native_event(h, SEAT_B, "Final result", "assistant", "result")
        await pump(h)
        assert [r["text"] for r in await replies(client)] == ["Started", "Final result"]
        assert not await notices(h)
    journey_of(tmp_path, monkeypatch, body)


def test_turn_ends_before_opening_is_copied_to_part(tmp_path, monkeypatch):
    import home_discussion
    from test_home_idea_chat import CODEX
    from test_thread_home_route import query, thread_tags

    async def body(h, client):
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=thread_tags.PLANNER, value=CODEX)
        planner(h, tmp_path, monkeypatch)
        opening = home_discussion.open_auto

        async def registered(ledger, stream, key):
            result = await opening(ledger, stream, key)
            chat, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id=?", key)
            _, (part,) = await mark(h, key)
            assert chat["thread_id"] and not part["thread_id"]
            await native_event(h, chat["target"], "Starting", "assistant", "early")
            await ThreadLedgerFiling(ledger).tick()
            await ended(h, chat["target"], chat["target_generation"])
            return result

        monkeypatch.setattr(home_discussion, "open_auto", registered)
        row, own = await say(h, client, "build")
        await classify(h, row, own, {"places": [{"new": "Travel"}], "ongoing": True})
        await pump(h)
        assert len(await checks(h)) == 1
        assert not await notice_rows(h)
        assert [r["text"] for r in await replies(client)] == ["Starting"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("change", ["sender_peer", "sender_operator", "generation", "missing", "mixed", "repeat"])
def test_notice_cannot_hide_other_inputs(tmp_path, monkeypatch, change):
    from test_home_result import first
    from test_thread_home_route import query

    async def body(h, client):
        await begin(h, client, monkeypatch)
        await first(h)
        worker = queue(h, monkeypatch)
        key = await deliver(h, worker, "wake", monkeypatch)
        row, = await query(h, "SELECT body FROM v2_outbound_notices WHERE notice_id=?", key)
        if change.startswith("sender_"):
            def sender(conn):
                with conn:
                    conn.execute("UPDATE v2_tell_deliveries SET reply=json_set(reply,'$.delivery.sender_kind',?) "
                                 "WHERE tell_id=?", (change.split("_")[1], key))
            await h.store.submit(sender)
        if change in ("generation", "missing"):
            def invalidate(conn):
                with conn:
                    if change == "missing":
                        conn.execute("DELETE FROM v2_watch_facts WHERE notice_id=?", (key,))
                    else:
                        conn.execute("UPDATE v2_watch_facts SET owner_generation='old' WHERE notice_id=?", (key,))
            await h.store.submit(invalidate)
        if change == "mixed":
            await native_event(h, SEAT_B, "Unrelated question", "user", "other")
        await native_event(h, SEAT_B, "Private", "assistant", "reply")
        if change == "repeat":
            await native_event(h, SEAT_B, row["body"], "user", "copy")
            await native_event(h, SEAT_B, "Also private", "assistant", "copy-final")
        for _ in range(3):
            await pump(h)
        assert len(await notices(h)) == 1
        assert len(await checks(h)) == 1
        assert [r["text"] for r in await replies(client)] == ["Started"]
    journey_of(tmp_path, monkeypatch, body)
