"""A standing desk reference supplies authority, never a waiver of placement or consent."""
import pytest

import thread_tags as tags
from test_thread_points import spec
from test_thread_registry import command
from test_thread_rolling import FINISH, answered, live, reviewed, settle, show, updates
from test_thread_status import input_source, update
from test_thread_status_enforcement import desk_input

RULING = "fixture-review-consent"


async def add_promise(h):
    # The promise is linked to the thread, independent of any remaining reply duty.
    def save(conn):
        with conn:
            now = tags.timestamp()
            conn.execute("""INSERT INTO v2_assistant_owed
                (owed_id,stream_id,label,source_kind,source_id,source_ids,actor_stream_id,actor_generation,
                 created_at,source_at) VALUES ('pledge',?,'Send result','message','goal','["goal"]',?,?,?,?)""",
                         (h.ledger.composite_stream, *h.source, now, now))
            conn.execute("""INSERT INTO v2_promise_threads
                (owed_id,thread_id,home,revision,opening_event,current_key) VALUES ('pledge',?,0,1,1,'proof')""",
                         (h.thread,))
    await h.store.submit(save)


async def add_reply_duty(h):
    from thread_subscription import notify

    # A landed desk input without a lead duty is not evidence that the lead owes a reply.
    source = await input_source(h, "reply", "Please confirm")
    await update(h, "seen", [{"kind": "mark", "classification": "query", "source": source}])

    def delegate(conn):
        with conn:
            conn.execute("""INSERT INTO v2_thread_lead_deliveries
                (stream_id,message_id,thread_id,decided_at,lead_stream_id,lead_generation,notice_id,duty)
                VALUES (?,'reply',?,?,?,?,'fixture-notice','lead')
                ON CONFLICT(stream_id,message_id) DO UPDATE SET duty='lead',reason=NULL,
                lead_stream_id=excluded.lead_stream_id,lead_generation=excluded.lead_generation,
                notice_id=excluded.notice_id""", (h.ledger.composite_stream, h.thread, tags.timestamp(), *h.source))
            notify(conn, "fixture-notice", ("operator_message", h.ledger.composite_stream, "reply"),
                   h.source, "Please confirm", kind="thread_delivery", event=("operator_message", ""),
                   path="thread_lead")
    await h.store.submit(delegate)
    assert any(row["message_id"] == "reply" for row in (await show(h))["held"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["stale_position", "stale_revision"])
async def test_a_changed_thread_is_not_finished(tmp_path, case):
    await check_guard(tmp_path, case)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,code", [("keep_open", "thread_kept_open"), ("until", "thread_kept_open"),
                                       ("preview", "thread_show_first")])
async def test_the_operators_own_hold_is_waited_for(tmp_path, case, code):
    await check_guard(tmp_path, case, waits=code)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["open_point", "unplaced", "no_lane", "no_reference", "question", "promise", "reply"])
async def test_nothing_else_keeps_the_thread_open(tmp_path, case):
    await check_guard(tmp_path, case, closed=True)


async def check_guard(tmp_path, case, *, waits=None, closed=False):
    async with live(tmp_path, preview=case == "preview") as h:
        await desk_input(h, RULING, "Yes. Send a summary and update the lane.")
        await answered(h)
        if case in {"open_point", "unplaced", "stale_position"}:
            source = await input_source(h, "choice", "Go ahead")
            await answered(h)
            before = await command(h, "status", h.thread, caller=h.desk)
            point = dict(kind="decision", choice="Go ahead", source=source)
            if case != "open_point":
                point["home"] = spec()
            await update(h, "choice", [point])
        elif case == "reply":
            await add_reply_duty(h)
        elif case == "question":
            h.db.create_agent_question(origin_thread_id=h.thread, envelope={
                "question_id": "one", "dedup_key": "one", "producer_stream_id": h.source[0],
                "producer_session_generation": h.source[1], "title": "Which?", "body": "Choose",
                "response_mode": "free_text"})
        elif case == "promise":
            await add_promise(h)
        elif case == "keep_open":
            await reviewed(h, h.desk, keep_open=True)
        elif case == "until":
            await reviewed(h, h.desk, keep_open_until="2099-01-01T00:00:00Z")
        elif case == "preview":
            await reviewed(h, h.desk, show_first_message_id="preview")
        elif case == "no_lane":
            seq = (await show(h))["filing"]["sequence"]
            await command(h, "file", h.thread, caller=h.desk, expected_filing=seq,
                          filing_mode="home_lane_v1", home_lane=None)

        seen = await command(h, "status", h.thread, caller=h.desk)
        position = seen["filing_position"]
        if case == "stale_position":
            position = before["filing_position"]
            assert position != seen["filing_position"]
        revision = "obsolete" if case == "stale_revision" else seen["revision"]
        review = {key: value for key, value in FINISH.items() if case != "no_reference" or key != "ruling_message_id"}
        placing = command(h, "place", h.thread, caller=h.desk, expected_revision=revision,
                          filing_position=position, places=[], review=review)
        if waits or closed:
            result = await placing
            assert (result["outcome"], result.get("wait_code")) == ("closed" if closed else "waiting", waits)
        else:
            with pytest.raises(ValueError, match="thread_revision_conflict"):
                await placing
        await settle()
        assert (await show(h))["state"] == ("finished" if closed else "open")
        assert bool(h.phones.sent) == closed
        if not closed:
            assert not [row for row in await updates(h) if row["kind"] == "milestone"]


@pytest.mark.usefixtures("virtual_submission_clock")
def test_reassigned_lead_files_within_thread_access(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_lane_filing import request
    from test_thread_plus_manual import Pane, seat
    from test_thread_record import rpc
    from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare

    async def journey(h):
        ledger, _ = await prepare(h)
        h.composite.thread_ledger = ledger
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(),
                                                         machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            opened = await client.rpc(SPAWN, request_id="fences", **choice())
            tid, chat = opened["thread_id"], opened["chat"]
            prior = dict(token_verified=True, stream_id=chat["stream_id"], session_generation=chat["generation"])
            lead = seat(h, SEAT_B)
            await command(h, "lead.set", tid, caller=seat(h, SEAT_A), stream=SEAT_B)

            async def refused(actor, code):
                with pytest.raises(VerbError, match=code):
                    await rpc(h, "thread.file", actor, **request(tid, None, 0))

            for actor in (prior, dict(lead, session_generation="stale")):
                await refused(actor, "thread_ledger_unauthorized")
            ledger.public_append_standing_checker = lambda c, s: True
            await refused(lead, "thread_public_append_unauthorized")
            ledger.public_append_standing_checker = lambda c, s: None
            await refused(lead, "thread_public_append_audience_unavailable")
            ledger.public_append_standing_checker = lambda c, s: False
            await h.store.update_session(*chat["stream_id"].split(":"), visibility="hidden")
            # What becomes of the first agent does not change the thread the operator opened.
            filed = await rpc(h, "thread.file", lead, **request(tid, None, 0))
            assert filed["type"] == "thread_ledger.thread.file.ok"
            assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)
