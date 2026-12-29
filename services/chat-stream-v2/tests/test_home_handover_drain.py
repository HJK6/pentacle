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
                   healthy={"tags": ["thread:" + own], "places": [other]})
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


@pytest.mark.parametrize("sibling", [False, True])
def test_proven_opening_loses_planner_before_registration(tmp_path, monkeypatch, sibling):
    from test_home_idea_chat import CODEX, planner

    async def body(h, client):
        h.planner_provider = "codex"
        await rpc(h, "setting.set", name=handover.tags.PLANNER, value=CODEX)
        pane = planner(h, tmp_path, monkeypatch)
        places = [{"new": "Travel"}]
        if sibling:
            await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
            places.append(h.thread)
        row, own = await say(h, client, "opening")
        await classify(h, row, own, {"places": places})

        def interrupt(*args):
            raise RuntimeError("registration unavailable")

        with monkeypatch.context() as scope:
            scope.setattr(handover.discussion, "_expose", interrupt)
            await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id='opening'")
        assert item["claimed_at"] and not item["receipt_id"] and not item["thread_id"]
        target = item["target"]
        assert h.inputs_at(target) == pane.created == 1
        host, name = target.split(":", 1)
        await h.store.update_session(host, name, status="closed", closed_at=handover.tags.timestamp(),
                                     pane_status="pane_dead")
        before, parts = await mark(h, "opening")
        due = handover.deadline(before)
        await handover.drain(h.ledger, now=due - 1)
        assert not await notices(h)
        assert (await mark(h, "opening"))[1] == parts
        with monkeypatch.context() as scope:
            seat = handover.discussion._seat_conn
            scope.setattr(handover.discussion, "_seat_conn",
                          lambda c, name: None if name == target else seat(c, name))
            await handover.drain(h.ledger, now=due)
            assert (await mark(h, "opening"))[1] == parts
            assert not await notices(h)
        await handover.drain(h.ledger, now=due)
        saved, after = await mark(h, "opening")
        assert (after[0]["state"], after[0]["reason"]) == ("returned", "lead_unreachable")
        if sibling:
            assert saved["state"] == "forwarding" and after[1] == parts[1]
            assert after[1]["state"] == "landed" and not await notices(h)
            await native_event(h, SEAT_B, "Yes", "assistant", "first")
            await ThreadLedgerFiling(h.ledger).tick()
        for offset in (1, 2):
            await handover.drain(h.ledger, now=due + offset)
        saved, final = await mark(h, "opening")
        assert saved["state"] == "returned" and final[0] == after[0]
        if sibling:
            assert final[1]["state"] == "answered" and h.inputs_at(SEAT_B) == 1
        assert pane.created == h.inputs_at(target) == 1
        notice, = await notices(h)
        assert "lead_unreachable" in notice["body"]
        warning, = await warnings(h)
        command = "agent-orch thread-ledger thread take-back opening --reason lead_unreachable"
        assert (command in warning["body"].splitlines()) == (not sibling)
    journey_of(tmp_path, monkeypatch, body)
