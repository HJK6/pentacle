"""The desk's record, the close check inside every finish, and the list of due threads."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

import thread_review
import thread_tags as tags
from test_thread_brief import LANE
from test_thread_lead_moves import auth, seat
from test_thread_organization import lanes
from test_thread_points import GOAL, OTHER, SPEC, lookup, numbers, ready, spec, untag
from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command
from test_thread_status import input_source, read, update
from test_thread_status_enforcement import desk_input, enable, finish_turn, notice_rows, provider_event
from thread_items import items

UNSETTLED = "thread_close_unsettled"


async def switch(h, name, value):
    return await h.ledger.request("setting.set", {"name": name, "value": value}, OPERATOR)


async def answered(h):
    """Close every reply duty, so only this item's checks can refuse."""
    def write(conn):
        with conn:
            conn.execute(f"""INSERT OR IGNORE INTO v2_assistant_composite_publications
                (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,reply_to_message_id,event_id,created_at)
                SELECT 'reply:'||input_identity,stream_id,'','{{"response_state":"final"}}','',input_identity,0,created_at
                FROM {tags.ROUTE_TABLE}""")
    await h.store.submit(write)


async def reviewed(h, desk, *places, identity=None, **extra):
    identity = identity or h.thread
    seen = await command(h, "status", identity, caller=desk)
    return await command(h, "place", identity, caller=desk, expected_revision=seen["revision"],
                         filing_position=seen["filing_position"], places=list(places), **extra)


async def rotate(h):
    """Replace the desk. Its former seat stays open."""
    from test_assistant_recovery_command import NEW, SPEC as AUTHORIZED

    generation = (await h.store.fetch_session(*NEW.split(":")))["session_generation"]
    await h.store.rebind_assistant(
        env_binding=h.composite._env_binding(), actor_stream_id=NEW, actor_generation=generation,
        target_stream_id=NEW, target_generation=generation, request_id="rotate", expected_revision=0,
        authorized_spec_ids=frozenset({AUTHORIZED}), name=h.composite.config.name)
    return auth((NEW, generation))


def now_at(identity=SPEC, kind="spec"):
    return {"kind": kind, "id": identity, "place": "now", "lead": "node-a:lead"}


def later(identity, kind="spec"):
    return {"kind": kind, "id": identity, "place": "later"}


async def filed_lane(h, desk):
    await h.store.submit(lanes)
    filing = (await command(h, "show", h.thread, include_context=True))["filing"]["sequence"]
    await command(h, "file", h.thread, caller=desk, home_lane=LANE, expected_filing=filing)
    await desk_input(h, "ruling", "Close what is done")


async def cleanup(h, desk, key="close", identity=None, **extra):
    identity = identity or h.thread
    revision = (await command(h, "show", identity))["revision"]
    return await command(h, "finish", identity, caller=desk, **{
        "request_id": key, "expected_revision": revision, "reason": "Points are numbered and filed",
        "ruling_message_id": "ruling", **extra})


async def checked(h):
    desk = await ready(h)
    # The objective's own message is settled by the objective.
    await switch(h, tags.CLOSE_CHECK, h.thread)
    await answered(h)
    return desk


@pytest.mark.asyncio
async def test_placed_follows_the_filing_position_and_needs_every_named_home(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        source = await input_source(h, "ask", "Two things")
        # No point is filed and this lead still needs a home for the thread.
        assert (await read(h, caller=auth(h.source)))["unplaced"] == ["home"]
        first, second = numbers(await update(h, "ask", [
            {"kind": "decision", "choice": "One", "source": source, "home": spec()},
            {"kind": "idea", "text": "Two", "source": source, "home": {"kind": "goal", "id": GOAL}}]))
        status = await read(h, caller=auth(h.source))
        assert status["placed"] is False and status["unplaced"] == [f"goal:{GOAL}", f"spec:{SPEC}"]
        partly = await reviewed(h, desk, now_at())
        assert partly["placed"] is False and partly["unplaced"] == [f"goal:{GOAL}"]
        done = await reviewed(h, desk, now_at(), later(GOAL, "goal"), next_check="2027-01-02T00:00:00Z")
        assert done["placed"] is True and done["review"]["next_check"].startswith("2027-01-02T00:00:00")
        # A lifecycle or chat change moves the revision, never placed.
        await input_source(h, "chat", "Thanks")
        assert (await read(h, caller=auth(h.source)))["placed"] is True
        await update(h, "moved", [{"kind": "filing", "point": first, "home": spec(OTHER)}])
        status = await read(h, caller=auth(h.source))
        assert status["placed"] is False and status["unplaced"] == [f"spec:{OTHER}"]
        assert (await reviewed(h, desk, now_at(OTHER), later(GOAL, "goal")))["placed"] is True
        # A drop names no place but still needs one desk call after it.
        await update(h, "drop", [{"kind": "filing", "point": second, "home": {"kind": "dropped", "source": source}}])
        status = await read(h, caller=auth(h.source))
        assert status["placed"] is False and status["unplaced"] == []
        assert (await reviewed(h, desk, now_at(OTHER)))["placed"] is True


@pytest.mark.asyncio
async def test_only_the_current_desk_places_what_it_has_seen(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        source = await input_source(h, "ask", "One thing")
        point, = numbers(await update(h, "ask", [{"kind": "decision", "choice": "One", "source": source, "home": spec()}]))
        seen = await command(h, "status", h.thread, caller=desk)
        args = dict(expected_revision=seen["revision"], filing_position=seen["filing_position"], places=[now_at()])
        for caller in (auth(h.source), OPERATOR):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await command(h, "place", h.thread, caller=caller, **args)
        for change in ({"places": [{"kind": "spec", "id": SPEC, "place": "now"}]},
                       {"places": [{"kind": "spec", "id": SPEC, "place": "soon"}]},
                       {"places": [now_at(), later(SPEC)]}, {"places": [{"kind": "lane", "id": "x", "place": "next"}]},
                       {"next_check": "tomorrow"}, {"keep_open": False, "keep_open_until": "2027-01-01T00:00:00Z"}):
            with pytest.raises(ValueError, match="thread_place_invalid"):
                await command(h, "place", h.thread, caller=desk, **{**args, **change})
        # Corrected away and back to the same spec between the read and the write.
        await update(h, "away", [{"kind": "filing", "point": point, "home": spec(OTHER)}])
        await update(h, "back", [{"kind": "filing", "point": point, "home": spec()}])
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await command(h, "place", h.thread, caller=desk, **args)
        assert (await reviewed(h, desk, now_at()))["placed"] is True
        await input_source(h, "chat", "More")
        moved = dict(args, filing_position=(await command(h, "status", h.thread, caller=desk))["filing_position"])
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await command(h, "place", h.thread, caller=desk, **moved)

        replacement = await rotate(h)
        seen = await command(h, "status", h.thread, caller=replacement)
        assert seen["placed"] is True and seen["review"]["places"] == [now_at()]
        args = dict(expected_revision=seen["revision"], filing_position=seen["filing_position"], places=[now_at()])
        assert desk["stream_id"] != replacement["stream_id"]
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await command(h, "place", h.thread, caller=desk, **args)
        assert (await command(h, "place", h.thread, caller=replacement, **args))["placed"] is True


async def close(h, desk, path, key="done"):
    revision = (await command(h, "show", h.thread))["revision"]
    if path == "cleanup":
        return await cleanup(h, desk, key=key)
    if path == "retire":
        return await command(h, "retire", h.thread, request_id=key, reason="Dropped", expected_revision=revision)
    return await command(h, "finish", h.thread, request_id=key, reason="Done", evidence="Seen", expected_revision=revision)


@pytest.mark.asyncio
async def test_retiring_is_refused_until_the_thread_is_settled(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await checked(h)

        async def retire():
            await answered(h)
            return await close(h, desk, "retire")

        source = await input_source(h, "ask", "One thing")
        # Answered, and not yet classified between a precheck and the finish.
        with pytest.raises(ValueError, match=UNSETTLED + ".*messages not saved ask"):
            await retire()
        point, = numbers(await update(h, "ask", [{"kind": "decision", "choice": "One", "source": source}]))
        with pytest.raises(ValueError, match=UNSETTLED + f".*not filed P{point}"):
            await retire()
        await update(h, "file", [{"kind": "filing", "point": point, "home": spec()}])
        with pytest.raises(ValueError, match=UNSETTLED + f".*not placed by the desk spec:{SPEC}"):
            await retire()
        await reviewed(h, desk, now_at(), keep_open_until="2099-01-01T00:00:00Z")
        with pytest.raises(ValueError, match=UNSETTLED + ".*kept open until 2099"):
            await retire()
        await reviewed(h, desk, now_at(), keep_open=False)
        assert (await retire())["state"] == "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["operator", "cleanup", "parked"])
async def test_every_finish_gives_the_desk_what_is_not_settled(tmp_path, path):
    async with daemon(tmp_path) as h:
        desk = await checked(h)
        await filed_lane(h, desk)
        source = await input_source(h, "ask", "One thing")
        point, = numbers(await update(h, "ask", [{"kind": "decision", "choice": "One", "source": source}]))
        await input_source(h, "later", "Another thing")
        await answered(h)
        if path == "parked":
            revision = (await command(h, "show", h.thread))["revision"]
            await command(h, "park", h.thread, request_id="park", reason="Wait", due_at="2099-01-01T00:00:00Z",
                          expected_revision=revision)
        assert (await close(h, desk, path))["state"] == "finished"
        left = await items(h)
        assert set(left) == {"file"} and json.loads(left["file"]["source_ids"]) == ["later", f"P{point}"]


@pytest.mark.asyncio
async def test_only_a_checked_thread_leaves_something_to_save(tmp_path):
    async with daemon(tmp_path) as h:
        await checked(h)
        await input_source(h, "ask", "One thing")
        with pytest.raises(ValueError, match="thread_close_check_disable_first"):
            await switch(h, tags.STATUS_ENFORCEMENT, "off")
        # Only the named trial thread is checked, and off checks none.
        await answered(h)
        await switch(h, tags.CLOSE_CHECK, "thr-" + "0" * 32)
        assert (await command(h, "finish", h.thread))["state"] == "finished" and not await items(h)
        revision = (await command(h, "show", h.thread))["revision"]
        from test_thread_registry import desk_reopen
        await desk_reopen(h, h.thread, "again", expected_revision=revision)
        await switch(h, tags.CLOSE_CHECK, h.thread)
        assert (await command(h, "finish", h.thread))["state"] == "finished" and set(await items(h)) == {"file"}


@pytest.mark.asyncio
async def test_pausing_counting_also_pauses_an_unsaved_close_default(tmp_path):
    async with daemon(tmp_path) as h:
        await ready(h)
        await input_source(h, "ask", "Unfiled")
        await answered(h)
        await switch(h, tags.STATUS_ENFORCEMENT, "off")
        assert (await command(h, "finish", h.thread))["state"] == "finished" and not await items(h)
        assert await h.store.get(tags.CLOSE_CHECK) is None


@pytest.mark.asyncio
async def test_with_counting_off_nothing_is_left_to_save(tmp_path):
    async with daemon(tmp_path) as h:
        await checked(h)
        await input_source(h, "ask", "One thing")
        await answered(h)

        def counting_off(conn):
            with conn:
                tags_row = (tags.STATUS_ENFORCEMENT, "off")
                conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", tags_row)
        await h.store.submit(counting_off)
        assert (await command(h, "finish", h.thread))["state"] == "finished" and not await items(h)
        for value in ("on,off", "thr-1", "", "maybe"):
            with pytest.raises(ValueError, match="thread_setting_invalid"):
                await switch(h, tags.CLOSE_CHECK, value)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [tags.CLOSE_CHECK, tags.CLOSE_NOTICE])
async def test_the_desk_switches_off_with_a_reason_alone_and_on_only_with_a_ruling(tmp_path, name):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        await h.store.put(name, "off")
        principal = h.gateway.ceremony.auth["operator_principal"]
        await h.composite.accept_input({"message": "Switch it on", "msg_id": "switch-on", "request_id": "switch-on"},
                                       operator_principal=principal, desk_dispatch=False,
                                       operator_admission=lambda: principal)

        async def change(value, caller=desk, name=name, **extra):
            return await h.ledger.request("setting.set", {"name": name, "value": value, **extra}, caller)

        async def audit():
            return await h.store.read_feature(lambda conn: [tuple(row) for row in conn.execute("""
                SELECT setting,actor,old_value,new_value,ruling_message_id,reason
                FROM v2_thread_status_setting_audit WHERE setting=? ORDER BY audit_id""", (name,))])

        async def refused(*args, error="thread_ledger_unauthorized", **extra):
            with pytest.raises(ValueError, match=error):
                await change(*args, **extra)

        on = dict(ruling_message_id="switch-on", reason="Trial")
        # A supplied ruling must still be valid. Reason-only switches have
        # their own coverage in test_thread_review_default.
        await refused("on", reason="Trial", ruling_message_id="unknown")
        await refused("on", reason="  ")
        await change("on", **on)
        await refused("off")
        await refused("off", reason="  ")
        await refused("off", reason="Trouble", ruling_message_id="unknown")
        await refused("off", auth(h.source), reason="Trouble")
        # Counting keeps its own rule.
        await refused("off", name=tags.STATUS_ENFORCEMENT, reason="Trouble")
        assert len(await audit()) == 1
        for _ in range(2):
            assert (await change("off", reason=" A finish is stuck "))["value"] == "off"
        assert (await h.ledger.request("setting.get", {"name": name}, OPERATOR))["value"] == "off"
        assert await audit() == [(name, desk["stream_id"], "off", "on", "switch-on", "Trial"),
                                 (name, desk["stream_id"], "on", "off", None, "A finish is stuck")]
        # The used ruling does not switch it on again, and serves no other setting.
        for setting in (tags.CLOSE_CHECK, tags.CLOSE_NOTICE):
            await refused("on", name=setting, error="thread_status_setting_conflict", **on)
        if name == tags.CLOSE_CHECK:
            await switch(h, name, h.thread)
            await refused("on", reason="Trial", ruling_message_id="unknown")
            await refused("thr-" + "0" * 32, reason="Trial")
            assert (await change("off", reason="Trouble"))["value"] == "off"
        await switch(h, name, "on")
        replacement = await rotate(h)
        await refused("off", reason="Trouble")
        assert (await change("off", replacement, reason="Trouble"))["value"] == "off"


async def merge(h, desk, source, survivor, key="join"):
    first, second = await command(h, "show", source), await command(h, "show", survivor)
    return await command(h, "merge", source, caller=desk, survivor_id=survivor, request_id=key, reason="Same topic",
                         expected_revision=first["revision"], expected_survivor_revision=second["revision"])


@pytest.mark.asyncio
async def test_merge_waits_for_both_sides_and_keeps_every_origin(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        await answered(h)
        assert await h.store.get(tags.CLOSE_CHECK) is None
        origin, first_lead = h.thread, h.source
        await filed_lane(h, desk)
        one = await input_source(h, "one", "First thread")
        a_point, = numbers(await update(h, "one", [{"kind": "decision", "choice": "A", "source": one, "home": spec()}]))
        await reviewed(h, desk, now_at())

        h.thread = survivor = (await command(h, "open", caller=desk, title="Survivor"))["thread_id"]
        h.source = await seat(h, "second")
        await command(h, "lead.set", survivor, stream=h.source[0])
        two = await input_source(h, "two", "Second thread")
        await answered(h)
        with pytest.raises(ValueError, match=UNSETTLED + f": {survivor} messages not saved two"):
            await merge(h, desk, origin, survivor)
        with pytest.raises(ValueError, match=UNSETTLED + f": {survivor} messages not saved two"):
            await merge(h, desk, survivor, origin, key="reverse")
        b_point, = numbers(await update(h, "two", [{"kind": "objective", "text": "Goal", "source": two},
                                                   {"kind": "decision", "choice": "B", "source": two, "home": spec()}]))
        assert a_point == b_point == 2
        for keep in (True, False):
            await reviewed(h, desk, now_at(), keep_open=keep)
            if keep:
                with pytest.raises(ValueError, match=UNSETTLED + f": {survivor} kept open"):
                    await merge(h, desk, origin, survivor)
        await merge(h, desk, origin, survivor)

        found = await lookup(h, spec=SPEC)
        assert {(item["thread_id"], item["id"], item["text"]) for item in found} == {
            (origin, "P2", "A"), (survivor, "P2", "B")}
        assert await lookup(h, spec=SPEC, caller=auth(first_lead)) == []
        for caller in (auth(first_lead), auth(h.source)):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await command(h, "update", origin, caller=caller, key="cross",
                              changes=[{"kind": "filing", "point": a_point, "home": spec(OTHER)}])

        # What was merged in stays settled, and a new message counts for the survivor.
        assert (await read(h, caller=auth(h.source)))["pending"] == []
        for change in ({"kind": "decision", "choice": "Across", "source": one, "supersedes": b_point},
                       {"kind": "idea", "text": "Across", "source": one}):
            with pytest.raises(ValueError, match="thread_status_source_unavailable"):
                await update(h, "across", [change])
        with pytest.raises(ValueError, match="thread_point_drop_source_invalid"):
            await update(h, "across", [{"kind": "filing", "point": b_point, "home": {"kind": "dropped", "source": one}}])
        assert [item["text"] for item in await lookup(h, source=two)] == ["B"]
        fresh = await input_source(h, "fresh", "After the merge")
        await answered(h)
        assert [item["source"]["subject_id"] for item in (await read(h, caller=auth(h.source)))["pending"]] == ["fresh"]
        await update(h, "fresh", [{"kind": "idea", "text": "C", "source": fresh, "home": spec()}])
        await reviewed(h, desk, now_at())

        first, second = await command(h, "show", origin), await command(h, "show", survivor)
        preview = await command(h, "merge.undo.preview", origin, caller=desk, survivor_id=survivor)
        await command(h, "merge.undo", origin, caller=desk, survivor_id=survivor, request_id="undo", reason="Apart",
                      expected_revision=first["revision"], expected_survivor_revision=second["revision"],
                      work_tags=preview["work_tags"])
        for identity in (origin, survivor):
            status = await command(h, "status", identity, caller=desk)
            assert status["placed"] is True and status["open_points"] == [] and status["pending"] == []
            assert status["revision"] == (await command(h, "show", identity))["revision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, "off", "damaged"])
async def test_unsaved_input_at_finish_respects_the_installation_default(tmp_path, stored):
    async with daemon(tmp_path) as h:
        await ready(h)
        if stored is not None:
            await h.store.put(tags.CLOSE_CHECK, stored)
        await input_source(h, "ask", "A new request")
        await answered(h)
        assert (await command(h, "finish", h.thread))["state"] == "finished"
        assert set(await items(h)) == ({"file"} if stored is None else set())
        assert await h.store.get(tags.CLOSE_CHECK) == stored


@pytest.mark.asyncio
async def test_merge_with_the_check_off_is_unchanged(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        await switch(h, tags.CLOSE_CHECK, "off")
        await input_source(h, "ask", "Not saved")
        await answered(h)
        other = (await command(h, "open", caller=desk, title="Other"))["thread_id"]
        await merge(h, desk, h.thread, other)
        assert (await command(h, "show", h.thread))["merged_into"] == other
        # The merged thread's old item does not turn into an item of the survivor.
        assert (await command(h, "status", other, caller=desk))["pending"] == []


async def missed_items(h, desk):
    return [item["source"]["subject_id"] for item in (await command(h, "due", caller=desk))["missed"]]


async def turn(h, name, kind="USER", delivered=None):
    """One finished lead turn. `delivered` runs once its input is there."""
    h.server.sessions.apply_live(h.source[0], working=True)
    started = await provider_event(h, kind, name)
    if delivered:
        await delivered(started)
    await provider_event(h, "ASSIST_TEXT", name + " final")
    await finish_turn(h)


def reminder(h, notice, **fields):
    """The receipt the delivery writes once the reminder has reached the lead."""
    async def deliver(event_id):
        def write(conn):
            with conn:
                reply = {"delivery": {"to_stream_id": h.source[0], "proof_state": "proven", "proof_event_id": event_id,
                                      "submission_confirmed": True, **fields}, "reply": {"submission_confirmed": True}}
                columns = [r["name"] for r in conn.execute("PRAGMA table_info(v2_tell_deliveries)")]
                values = {"tell_id": notice["tell_id"], "reply": json.dumps(reply), "created_at": 0}
                conn.execute(f"INSERT INTO v2_tell_deliveries({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                             [values.get(name, "") for name in columns])
                conn.execute("UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?",
                             (tags.timestamp(), notice["notice_id"]))
        await h.store.submit(write)
    return deliver


async def rolling_on(h, desk, tmp_path):
    from contextlib import closing
    from _shared.notifications_store import NotificationStore
    from test_thread_rolling import enable

    h.ledger.questions_path = str(tmp_path / "questions.db")
    with closing(NotificationStore(h.ledger.questions_path)):
        pass
    await switch(h, tags.CLOSE_NOTICE, "on")
    await switch(h, tags.CLOSE_CHECK, "on")
    await enable(h, await command(h, "due", caller=desk, preview=True))


async def trim_delivery(h, notice):
    def write(conn):
        with conn:
            assert conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (notice["tell_id"],)).rowcount == 1
    await h.store.submit(write)


@pytest.mark.asyncio
async def test_an_item_left_after_a_delivered_reminder_reaches_the_desk_once(tmp_path):
    await check_delivered_reminder(tmp_path, "retained")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["trimmed", "rolling-trimmed", "rolling-terminal"])
async def test_reminder_after_delivery_cleanup_or_terminal_failure(tmp_path, case):
    await check_delivered_reminder(tmp_path, case)


async def check_delivered_reminder(tmp_path, case):
    import thread_review_events as events
    from test_thread_rolling import review_notices

    async with daemon(tmp_path) as h:
        desk = await ready(h)
        if case.startswith("rolling"):
            await rolling_on(h, desk, tmp_path)
        await input_source(h, "ask", "One thing")
        await turn(h, "first")
        notice, = await notice_rows(h)
        # Claimed and never sent counts for nothing.
        await turn(h, "second")
        assert await missed_items(h, desk) == []
        if case == "rolling-terminal":
            def fail(conn):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET terminal_at=? WHERE notice_id=?",
                                 (tags.timestamp(), notice["notice_id"]))
            await h.store.submit(fail)
            await events.drain(h.ledger)
            await events.drain(h.ledger)
            assert not await missed_items(h, desk)
            failed, = await review_notices(h)
            assert json.loads(failed["metadata"])["review"] == "failed"
            return
        # The turn that the reminder itself started is the lead's chance to act on it.
        await turn(h, "reminder", "TELL", reminder(h, notice))
        if case != "retained":
            await trim_delivery(h, notice)
        assert await missed_items(h, desk) == []
        await turn(h, "later")
        assert await missed_items(h, desk) == ["ask"]
        await turn(h, "last")
        assert await missed_items(h, desk) == ["ask"] and len(await notice_rows(h)) == 1
        if case == "rolling-trimmed":
            await events.drain(h.ledger)
            await events.drain(h.ledger)
            missed, = await review_notices(h)
            assert json.loads(missed["metadata"])["review"] == "missed"
        source = {"subject_kind": "operator_message", "subject_stream": h.composite.config.stream_id, "subject_id": "ask"}
        await update(h, "settle", [{"kind": "mark", "source": source, "classification": "query"}])
        assert await missed_items(h, desk) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["other-recipient", "other-generation", "other-event", "handoff"])
async def test_a_reminder_counts_only_for_the_lead_that_got_it(tmp_path, case):
    await check_reminder_recipient(tmp_path, case, trimmed=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["other-recipient", "other-generation", "other-event", "handoff"])
async def test_trimmed_reminder_counts_only_for_the_lead_that_got_it(tmp_path, case):
    await check_reminder_recipient(tmp_path, case, trimmed=True)


async def check_reminder_recipient(tmp_path, case, *, trimmed):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        await input_source(h, "ask", "One thing")
        await turn(h, "first")
        notice, = await notice_rows(h)
        fields = {}
        if case == "other-recipient":
            fields["to_stream_id"] = "node-a:someone"
        elif case == "other-event":
            fields["proof_event_id"] = await provider_event(h, "TELL", "elsewhere", stream=desk["stream_id"])
        elif case == "other-generation":
            def predecessor(conn):
                with conn:
                    metadata = json.loads(notice["metadata"]) | {"lead_generation": "before"}
                    conn.execute("UPDATE v2_outbound_notices SET metadata=? WHERE notice_id=?",
                                 (json.dumps(metadata), notice["notice_id"]))
            await h.store.submit(predecessor)
        if case == "handoff":
            await reminder(h, notice)(await provider_event(h, "TELL", "reminder"))
            if trimmed:
                await trim_delivery(h, notice)
            h.source = await seat(h, "second")
            await command(h, "lead.set", h.thread, stream=h.source[0])
            await turn(h, "takes over")
        else:
            await turn(h, "reminder", "TELL", reminder(h, notice, **fields))
            if trimmed:
                await trim_delivery(h, notice)
            await turn(h, "later")
        assert await missed_items(h, desk) == []
        assert [item["source"]["subject_id"] for item in (await read(h, caller=auth(h.source)))["pending"]] == ["ask"]


@pytest.mark.asyncio
async def test_every_missed_item_is_listed(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        keys = [f"ask-{number}" for number in range(12)]
        for key in keys:
            await input_source(h, key, "One thing")
        await turn(h, "first")
        notice, = await notice_rows(h)

        def claim_all(conn):
            from thread_status_enforcement import TABLE
            with conn:
                for key in keys:
                    conn.execute(f"""INSERT INTO {TABLE}(thread_id,subject_kind,subject_stream,subject_id,reminder_claim)
                        VALUES (?,'operator_message',?,?,?) ON CONFLICT DO UPDATE SET reminder_claim=excluded.reminder_claim""",
                        (h.thread, h.composite.config.stream_id, key, notice["notice_id"]))
        await h.store.submit(claim_all)
        await turn(h, "reminder", "TELL", reminder(h, notice))
        await turn(h, "later")
        assert sorted(await missed_items(h, desk)) == sorted(keys)


@pytest.mark.asyncio
async def test_evidence_that_cannot_be_read_refuses_and_is_unknown(tmp_path, monkeypatch):
    import thread_status
    from thread_filing import ThreadLedgerFiling

    async with daemon(tmp_path) as h:
        desk = await checked(h)
        source = await input_source(h, "ask", "One thing")
        await update(h, "ask", [{"kind": "decision", "choice": "One", "source": source}])
        await answered(h)
        other = (await command(h, "open", caller=desk, title="Other"))["thread_id"]
        await ThreadLedgerFiling(h.ledger).tick()
        lookup_route = thread_status._operator_route

        def broken(conn, row):
            if row["subject_id"] == "ask":
                raise sqlite3.OperationalError("disk I/O error")
            return lookup_route(conn, row)
        with monkeypatch.context() as patch:
            patch.setattr(thread_status, "_operator_route", broken)
            with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
                await command(h, "finish", h.thread)
            with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
                await merge(h, desk, h.thread, other)
            result = await command(h, "due", caller=desk)
            assert h.thread in {item["thread_id"] for item in result["unknown"]}
        assert (await command(h, "show", h.thread))["state"] == "open"
        assert (await command(h, "finish", h.thread))["state"] == "finished"
        assert json.loads((await items(h))["file"]["source_ids"]) == ["P2"]
        assert h.thread not in {item["thread_id"] for item in (await command(h, "due", caller=desk))["unknown"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["saved", "pending", "untagged", "rebuilt", "rolling-rebuilt"])
async def test_a_current_message_without_its_record_is_unknown(tmp_path, case):
    from thread_filing import ThreadLedgerFiling
    import thread_review_events as events

    async with daemon(tmp_path) as h:
        desk = await checked(h)
        source = await input_source(h, "ask", "One thing")
        if case in {"saved", "rebuilt"}:
            await update(h, "ask", [{"kind": "decision", "choice": "One", "source": source}])
        elif case == "rolling-rebuilt":
            await update(h, "ask", [{"kind": "mark", "classification": "query", "source": source}])
        elif case == "untagged":
            await untag(h, "ask")
        await answered(h)
        other = (await command(h, "open", caller=desk, title="Other"))["thread_id"]
        await ThreadLedgerFiling(h.ledger).tick()
        rolling = case == "rolling-rebuilt"
        if rolling:
            await rolling_on(h, desk, tmp_path)
            await reviewed(h, desk)
            await events.drain(h.ledger)
            due = await command(h, "due", caller=desk)
            assert h.thread not in {item["thread_id"] for item in due["threads"] + due["unknown"]}

        def lose(conn):
            with conn:
                conn.execute("PRAGMA foreign_keys=OFF")
                assert conn.execute("DELETE FROM v2_assistant_composite_routes WHERE input_identity='ask'").rowcount == 1
        await h.store.submit(lose)
        if case in {"rebuilt", "rolling-rebuilt"}:
            for _ in range(2):
                await h.ledger.request("rebuild", {}, OPERATOR)
            if rolling:
                await events.drain(h.ledger)
            assert h.thread in {item["thread_id"] for item in (await command(h, "due", caller=desk))["unknown"]}
        if case == "untagged":
            # A message taken out of the thread is not current.
            assert (await command(h, "finish", h.thread))["state"] == "finished"
            return
        with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
            await command(h, "finish", h.thread, caller=desk)
        with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
            await merge(h, OPERATOR if rolling else desk, h.thread, other)
        if case in {"rebuilt", "rolling-rebuilt"}:
            with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
                await merge(h, OPERATOR if rolling else desk, other, h.thread, key="reverse")
        assert h.thread in {item["thread_id"] for item in (await command(h, "due", caller=desk))["unknown"]}
        assert (await command(h, "show", h.thread))["state"] == "open"
        # A saved pause still lets the desk finish.
        if rolling:
            await switch(h, tags.ROLLING, "off")
        await switch(h, tags.CLOSE_CHECK, "off")
        assert (await command(h, "finish", h.thread, caller=desk))["state"] == "finished"


@pytest.mark.asyncio
async def test_a_thread_filed_in_more_than_a_hundred_places_can_be_placed(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await checked(h)
        names = [f"spec_fixture__home_{number}" for number in range(120)]

        def index(conn):
            with conn:
                conn.executemany("INSERT INTO v2_work_item_observations VALUES (?,?)", [(name, json.dumps(
                    {"member": {"spec_id": name, "observation": {"quality": "fresh"}}})) for name in names])
        await h.store.submit(index)
        source = await input_source(h, "ask", "Many things")
        for part in range(0, 120, 40):
            await update(h, f"part-{part}", [{"kind": "idea", "text": name, "source": source, "home": spec(name)}
                                             for name in names[part:part + 40]])
        await answered(h)
        assert len((await command(h, "status", h.thread, caller=desk))["unplaced"]) == 120
        assert (await reviewed(h, desk, *map(later, names)))["placed"] is True
        assert (await command(h, "finish", h.thread))["state"] == "finished"


@pytest.mark.asyncio
async def test_no_home_of_a_point_that_cannot_be_seen_is_named(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        source = await input_source(h, "ask", "One thing")
        await update(h, "ask", [{"kind": "decision", "choice": "One", "source": source, "home": spec()}])
        assert (await command(h, "status", h.thread, caller=desk))["unplaced"] == [f"spec:{SPEC}"]
        await untag(h, "ask")
        status = await command(h, "status", h.thread, caller=desk)
        assert status["unplaced"] == ["home"] and status["placed"] is False


@pytest.mark.asyncio
async def test_due_threads_are_read_from_the_record_and_message_times(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        from thread_filing import ThreadLedgerFiling
        filing = ThreadLedgerFiling(h.ledger)

        async def due(hours=0, *, filed=True):
            if filed:
                await filing.tick()
            at = datetime.now(timezone.utc) + timedelta(hours=hours)
            def look(conn):
                return thread_review.due(conn, h.ledger, {}, "desk", desk["stream_id"], now=at)
            return await h.store.read_feature(look, slow=True)

        async def reasons(hours):
            return {item["thread_id"]: item["reason"] for item in (await due(hours))["threads"]}

        # The operator wrote here last, so silence alone says nothing.
        await input_source(h, "here", "The last word is here")
        assert h.thread not in await reasons(4)
        await desk_input(h, "elsewhere", "Another topic")
        assert h.thread not in await reasons(2)
        assert (await reasons(4))[h.thread] == "first_review"
        await reviewed(h, desk)
        assert h.thread not in await reasons(4)
        await update(h, "progress", [{"kind": "progress", "outcome": "Seen"}])
        assert h.thread not in await reasons(4)
        source = {"subject_kind": "operator_message", "subject_stream": h.composite.config.stream_id, "subject_id": "here"}
        await update(h, "point", [{"kind": "decision", "choice": "New", "source": source}])
        assert (await reasons(4))[h.thread] == "changed"
        await reviewed(h, desk, next_check=tags.timestamp(datetime.now(timezone.utc) + timedelta(hours=1)))
        assert h.thread not in await reasons(0)
        assert (await reasons(2))[h.thread] == "next_check"
        await reviewed(h, desk, keep_open=True)
        await update(h, "more", [{"kind": "decision", "choice": "Newer", "source": source}])
        assert h.thread not in await reasons(0)
        assert (await reasons(100))[h.thread] == "changed"

        # Without proven coverage the state is unknown, never quiet.
        await reviewed(h, desk, keep_open=False)
        await update(h, "most", [{"kind": "decision", "choice": "Newest", "source": source}])
        await desk_input(h, "unfiled", "Admitted and not filed yet")
        result = await due(4, filed=False)
        assert h.thread not in {item["thread_id"] for item in result["threads"]}
        assert h.thread in {item["thread_id"] for item in result["unknown"]}
        for caller in (auth(h.source), OPERATOR):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await command(h, "due", caller=caller)


@pytest.mark.asyncio
async def test_the_digest_and_the_due_list_say_what_a_thread_is_missing(tmp_path, monkeypatch):
    from message_envelopes import match_message_envelope
    from test_assistant_recovery_command import OLD
    from test_thread_status import public_thread

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        digest = h.composite.front_desk_digest
        digest.thread_ledger, digest.mode = h.ledger, "on"
        title = (await command(h, "show", h.thread))["title"]

        async def said(key):
            """The due threads of the next digest. The desk's own list says the same about them."""
            await digest.ingress(target_stream_id=OLD, body="Routine context", msg={"tell_id": key}, verb="tell")
            await digest.tick()
            first, *named = match_message_envelope([*digest.offers.values()][-1]["body"])["due_threads"].split("\n")
            assert first == thread_review.DUE_COMMAND
            digest.offers.clear()
            listed = (await command(h, "due", caller=desk))["text"].split("\n")
            assert [line for line in listed if line.startswith(title)] == named
            return named

        assert await said("bare") == [
            f"{title} ({h.thread}): no lane, no objective. Set the lane with: agent-orch thread-ledger thread file "
            f"{h.thread} --expected-filing 0 --home-lane LANE_ID"]
        await filed_lane(h, desk)
        assert await said("filed") == [f"{title} ({h.thread}): no objective."]
        goal = await input_source(h, "goal", "Build it")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": goal}])
        assert await said("complete") == []


@pytest.mark.asyncio
async def test_only_the_first_threads_without_a_place_are_named(tmp_path, monkeypatch):
    async with daemon(tmp_path) as h:
        desk = await ready(h)
        monkeypatch.setattr(thread_review, "NAMED", 0)
        more = "1 more without a lane or an objective."
        assert (await command(h, "due", caller=desk))["text"].split("\n")[0] == more
        with monkeypatch.context() as private:
            private.setattr("thread_direct.audience", lambda *_: "operator:private")
            assert more not in (await command(h, "due", caller=desk))["text"]
        await h.store.put(tags.STATUS_ENFORCEMENT, "off")
        assert more not in (await command(h, "due", caller=desk))["text"]
