"""A failure while reconciling one Home request cannot block the duty queue."""
import asyncio
import json
from datetime import timedelta

import pytest

import home_handover as handover
from retention import RetentionError
from test_assistant_composite_addressing import SENDER
from test_home_handover import pump
from test_thread_direct import install_transcript, native_event
from test_thread_home_route import SEAT_B, classify, journey_of, opened, pending, query, rpc, say
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def mark(h, key):
    row, = await query(h, "SELECT * FROM v2_home_route_marks WHERE message_id=?", key)
    return row, json.loads(row["handover_json"])["parts"]


async def notices(h):
    return await query(h, "SELECT body FROM v2_outbound_notices WHERE kind='thread_lead_return'")


async def destinations(h, monkeypatch):
    install_transcript(h, monkeypatch)
    await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
    other = await opened(h, "Other")
    await rpc(h, "thread.lead.set", h.desk, thread_id=other, stream=SENDER)
    return other


async def pair(h, client, monkeypatch):
    other = await destinations(h, monkeypatch)
    row, own = await say(h, client, "old")
    await say(h, client, "healthy")
    await classify(h, row, own, {"places": [h.thread]},
                   healthy={"places": [other]})
    return row


async def warnings(h):
    return await query(h, "SELECT body,recipient_stream_id FROM v2_outbound_notices WHERE kind='assistant_filing_deferred'")


def unreadable(*args, **kwargs):
    raise RetentionError("private exception detail")


@pytest.mark.parametrize("cancel", [True, False])
def test_confirmed_planner_survives_failed_registration_tick(tmp_path, monkeypatch, cancel):
    from test_home_idea_chat import CODEX, planner

    async def body(h, client):
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=handover.tags.PLANNER, value=CODEX)
        pane = planner(h, tmp_path, monkeypatch)
        row, own = await say(h, client, "opening")
        await classify(h, row, own, {"places": [{"new": "Travel"}]})
        due = handover.deadline((await mark(h, "opening"))[0])

        def interrupt(*args):
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError("registration unavailable")

        with monkeypatch.context() as scope:
            scope.setattr(handover.discussion, "_expose", interrupt)
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await pump(h)
            else:
                await pump(h)
                await handover.drain(h.ledger, now=due + 1)
        assert not await notices(h)
        assert len(await warnings(h)) == (0 if cancel else 1)
        before = await mark(h, "opening")
        with monkeypatch.context() as scope:
            scope.setattr(handover, "_advance", unreadable)
            await handover.drain(h.ledger, now=due + 1)
        assert await mark(h, "opening") == before
        await handover.drain(h.ledger, now=due + 2)
        assert (await pending(h, row))["home_parts"][0]["state"] == "landed"
        item, = await query(h, "SELECT target FROM v2_home_discussions WHERE input_id='opening'")
        await native_event(h, item["target"], "Yes", "assistant", "first")
        await ThreadLedgerFiling(h.ledger).tick()
        await handover.drain(h.ledger, now=due + 3)
        assert (await mark(h, "opening"))[0]["state"] == "answered"
        assert pane.created == h.inputs_at(item["target"]) == 1
        assert not await notices(h)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("end", ["refused", "closed"])
def test_a_planner_that_ended_before_its_thread_gives_the_message_back(tmp_path, monkeypatch, end):
    from test_home_idea_chat import CODEX, planner, planner_ends

    async def body(h, client):
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=handover.tags.PLANNER, value=CODEX)
        pane = planner(h, tmp_path, monkeypatch)
        row, own = await say(h, client, "opening")
        await classify(h, row, own, {"places": [{"new": "Travel"}]})
        due = handover.deadline((await mark(h, "opening"))[0])
        send = h.server.comms.send

        async def then_ends(msg):
            sent = await send(msg)
            target = msg["to_stream_id"]
            await h.store.agents.change(target, h.store.submit(lambda conn: planner_ends(conn, target, end)))
            return sent

        with monkeypatch.context() as scope:
            scope.setattr(h.server.comms, "send", then_ends)
            await pump(h)
        await handover.drain(h.ledger, now=due + 1)
        await handover.drain(h.ledger, now=due + 2)
        reason = "planner_refused" if end == "refused" else "planner_unavailable"
        # The desk has the message back once, and the service starts nobody else for it.
        route, (part,) = await mark(h, "opening")
        assert (route["state"], part["state"], part["reason"]) == ("returned", "returned", reason)
        told, = await notices(h)
        assert reason in told["body"] and ("no other agent" in told["body"]) == (end == "refused")
        assert not await warnings(h)
        opening, = await query(h, "SELECT target,thread_id,stopped FROM v2_home_discussions WHERE input_id='opening'")
        assert opening["thread_id"] is None and opening["stopped"] == reason
        assert pane.created == h.inputs_at(opening["target"]) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_a_message_that_was_refused_goes_to_no_second_destination(tmp_path, monkeypatch):
    from test_home_idea_chat import CODEX, planner, planner_ends

    async def body(h, client):
        await destinations(h, monkeypatch)
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=handover.tags.PLANNER, value=CODEX)
        planner(h, tmp_path, monkeypatch)
        row, own = await say(h, client, "opening")
        await classify(h, row, own, {"places": [{"new": "Travel"}, h.thread]})
        send, sent_to = h.server.comms.send, []

        async def then_ends(msg):
            sent, target = await send(msg), msg["to_stream_id"]
            sent_to.append(target)
            await h.store.agents.change(target, h.store.submit(lambda conn: planner_ends(conn, target, "refused")))
            return sent

        monkeypatch.setattr(h.server.comms, "send", then_ends)
        await pump(h)
        route, parts = await mark(h, "opening")
        assert route["state"] == "returned" and [part["reason"] for part in parts] == ["planner_refused"] * 2
        assert len(sent_to) == 1 and sent_to[0] != SEAT_B
        told, = await notices(h)
        assert told["body"].count("no other agent") == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("change", ["desk_moved", "retired"])
def test_a_desk_change_before_registration_leaves_no_message_waiting(tmp_path, monkeypatch, change):
    from test_home_idea_chat import CODEX, planner

    async def body(h, client):
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=handover.tags.PLANNER, value=CODEX)
        pane = planner(h, tmp_path, monkeypatch)
        row, own = await say(h, client, "opening")
        await classify(h, row, own, {"places": [{"new": "Travel"}]})

        def interrupt(*args):
            raise RuntimeError("registration unavailable")

        with monkeypatch.context() as scope:
            scope.setattr(handover.discussion, "_expose", interrupt)
            await pump(h)
        item, = await query(h, "SELECT target,target_generation FROM v2_home_discussions WHERE input_id='opening'")

        def changed(conn):
            with conn:
                if change == "retired":
                    conn.execute("INSERT INTO v2_host_transfer_retirements VALUES (?,?,'x','now')",
                                 (item["target"], item["target_generation"]))
                else:
                    conn.execute("UPDATE sessions SET parent_stream_id=? WHERE host||':'||session_name=?", (SEAT_B, item["target"]))
        await h.store.submit(changed)
        if change == "desk_moved":
            await h.move_to_b()
        await pump(h)
        _, (part,) = await mark(h, "opening")
        assert (part["state"], part["reason"]) == (("landed", None) if change == "desk_moved" else ("returned", "planner_unavailable"))
        assert pane.created == h.inputs_at(item["target"]) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_transient_proof_outage_after_paste_does_not_return_or_resend(tmp_path, monkeypatch):
    async def body(h, client):
        row = await pair(h, client, monkeypatch)
        saved, (old,) = await mark(h, "old")
        proof = handover.native._proof

        def missing(conn, stream, request, **kwargs):
            if request == old["request_id"]:
                unreadable()
            return proof(conn, stream, request, **kwargs)

        due = handover.deadline(saved)
        with monkeypatch.context() as scope:
            scope.setattr(handover.native, "_proof", missing)
            await pump(h)
            assert h.inputs_at(SENDER) == h.inputs_at(SEAT_B) == 1
            before = await mark(h, "old")
            assert before[1][0]["state"] == "sending"
            await handover.drain(h.ledger, now=due)
            await handover.drain(h.ledger, now=due + 1)
            assert await mark(h, "old") == before
        assert not await notices(h)
        warning, = await warnings(h)
        assert row["dispatch_id"] in warning["body"] and "private exception detail" not in warning["body"]
        await handover.drain(h.ledger, now=due + 2)
        assert (await mark(h, "old"))[1][0]["state"] == "landed"
        await native_event(h, SEAT_B, "Yes", "assistant", "first")
        await ThreadLedgerFiling(h.ledger).tick()
        await handover.drain(h.ledger, now=due + 3)
        assert (await mark(h, "old"))[0]["state"] == "answered"
        assert h.inputs_at(SEAT_B) == h.inputs_at(SENDER) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("bad", [0, 1])
def test_independent_late_tick_publications(tmp_path, monkeypatch, bad):
    async def body(h, client):
        other = await destinations(h, monkeypatch)
        row, own = await say(h, client, "both")
        await classify(h, row, own, {"places": [h.thread, other]})
        await pump(h)
        for stream, key in ((SEAT_B, "first"), (SENDER, "second")):
            await native_event(h, stream, key, "assistant", "final-" + key)
        await ThreadLedgerFiling(h.ledger).tick()
        _, before = await mark(h, "both")
        publish = handover._publish
        refreshes = []

        async def refresh(ids):
            refreshes.append(ids)

        def refuse(conn, ledger, key, data, part, text):
            result = publish(conn, ledger, key, data, part, text)
            if part["thread_id"] == before[bad]["thread_id"]:
                raise ValueError("publication refused")
            return result

        monkeypatch.setattr(h.ledger, "_notify_origins", refresh)
        with monkeypatch.context() as scope:
            scope.setattr(handover, "_publish", refuse)
            await pump(h, expire=True)
            await pump(h, expire=True)
        _, parts = await mark(h, "both")
        assert parts[1 - bad]["state"] == "answered"
        assert parts[bad] == before[bad]
        assert refreshes == [[parts[1 - bad]["event_id"]]]
        assert len(await warnings(h)) == 1 and not await notices(h)
        await pump(h, expire=True)
        await pump(h, expire=True)
        saved, final = await mark(h, "both")
        assert saved["state"] == "answered" and final[1 - bad] == parts[1 - bad]
        assert refreshes[-1] == [final[bad]["event_id"]] and len(refreshes) == 2
        assert h.inputs_at(SEAT_B) == h.inputs_at(SENDER) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_native_filing_clock_on_retry_after_failed_lookup(tmp_path, monkeypatch):
    async def body(h, client):
        install_transcript(h, monkeypatch)
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        row, own = await say(h, client, "timed")
        await classify(h, row, own, {"places": [h.thread]})
        await pump(h)
        await ThreadLedgerFiling(h.ledger).tick()
        before = await mark(h, "timed")
        part, = before[1]
        filed = handover.tags.instant(part["landed_at"]) - timedelta(seconds=60)

        def earlier(conn):
            with conn:
                assert conn.execute("""UPDATE v2_thread_filing_state SET happened_at=?
                    WHERE source='reply' AND subject_id=?""",
                    (handover.tags.timestamp(filed), part["request_id"])).rowcount == 1

        await h.store.submit(earlier)
        with monkeypatch.context() as scope:
            scope.setattr(handover, "_answer", unreadable)
            await handover.drain(h.ledger, now=filed.timestamp() + 86400)
        assert await mark(h, "timed") == before
        assert not await notices(h) and len(await warnings(h)) == 1
        await handover.drain(h.ledger, now=filed.timestamp() + 86400)
        assert (await mark(h, "timed"))[1][0]["state"] == "returned"
        assert len(await notices(h)) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_expire_only_untouched_after_failed_first_advance(tmp_path, monkeypatch, caplog):
    async def body(h, client):
        await pair(h, client, monkeypatch)
        original = handover._advance
        saved, _ = await mark(h, "old")

        def broken(conn, ledger, key, *args, **kwargs):
            if key == "old":
                unreadable()
            return original(conn, ledger, key, *args, **kwargs)

        monkeypatch.setattr(handover, "_advance", broken)
        await pump(h)
        assert "RetentionError" in caplog.text and "private exception detail" not in caplog.text
        assert h.inputs_at(SENDER) == 1 and h.inputs_at(SEAT_B) == 0
        assert (await mark(h, "old"))[0] == saved
        for _ in range(2):
            await handover.drain(h.ledger, now=handover.deadline(saved))
        assert len(await notices(h)) == 1
        assert (await mark(h, "old"))[1][0]["reason"] == "timeout"
        assert (await mark(h, "healthy"))[1][0]["state"] == "landed"
    journey_of(tmp_path, monkeypatch, body)


def test_broken_return_does_not_block_the_next_key(tmp_path, monkeypatch):
    async def body(h, client):
        await pair(h, client, monkeypatch)
        original = handover._return

        def broken(conn, ledger, key, data):
            if key == "old":
                raise RetentionError("missing history")
            return original(conn, ledger, key, data)

        monkeypatch.setattr(handover, "_return", broken)
        await pump(h, expire=True)
        assert (await mark(h, "healthy"))[0]["state"] == "returned"
        monkeypatch.setattr(handover, "_return", original)
        await pump(h, expire=True)
        assert (await mark(h, "old"))[0]["state"] == "returned"
        assert len(await notices(h)) == 2
    journey_of(tmp_path, monkeypatch, body)


def test_cancelled_pass_propagates_without_return(tmp_path, monkeypatch):
    async def body(h, client):
        await pair(h, client, monkeypatch)
        original = handover._advance

        def cancel(*args, **kwargs):
            raise asyncio.CancelledError

        monkeypatch.setattr(handover, "_advance", cancel)
        with pytest.raises(asyncio.CancelledError):
            await pump(h, expire=True)
        assert not await notices(h)
        monkeypatch.setattr(handover, "_advance", original)
        await pump(h)
        assert h.inputs_at(SEAT_B) == h.inputs_at(SENDER) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_fanout_failure_does_not_reopen_committed_answer(tmp_path, monkeypatch):
    async def body(h, client):
        other = await destinations(h, monkeypatch)
        row, own = await say(h, client, "both")
        await classify(h, row, own, {"places": [h.thread, other]})
        await pump(h)
        for stream, key in ((SEAT_B, "old"), (SENDER, "healthy")):
            await native_event(h, stream, key, "assistant", "final-" + key)
        await ThreadLedgerFiling(h.ledger).tick()
        attempted, refreshes = [], []

        async def refreshed(affected):
            refreshes.append(affected)

        async def fail_first(composite, stored):
            attempted.append(stored["event_id"])
            if len(attempted) == 1:
                raise RuntimeError("closed socket")

        monkeypatch.setattr(handover.publish, "fanout", fail_first)
        monkeypatch.setattr(h.ledger, "_notify_origins", refreshed)
        await pump(h, expire=True)
        await pump(h, expire=True)
        assert len(set(attempted)) == len(attempted) == 2
        assert refreshes == [[event] for event in attempted]
        saved, parts = await mark(h, "both")
        assert saved["state"] == "answered"
        assert [part["event_id"] for part in parts] == attempted
        assert not await notices(h)
    journey_of(tmp_path, monkeypatch, body)
