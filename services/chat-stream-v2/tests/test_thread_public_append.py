"""An operator's follow-up belongs to the selected existing public thread."""
import pytest

from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_direct import OPERATOR, prepare
from test_thread_registry import command, opened, timeline

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.fixture(autouse=True)
def isolate_transport_locks(tmp_path, monkeypatch):
    # The harness uses :memory:, so relative lock files otherwise persist in the checkout.
    monkeypatch.chdir(tmp_path)


def test_existing_public_thread_append_is_bound_before_filing(tmp_path, monkeypatch):
    async def journey(h):
        ledger, filing = await prepare(h)
        from test_thread_direct import install_transcript
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        thread_id = (await command(h, "open", caller=desk, title="Existing thread"))["thread_id"]
        other_id = await opened(h, "Control thread")
        view = await command(h, "lead.set", thread_id, stream=SEAT_B)
        args = {"thread_id": thread_id, "request_id": "existing-thread-input-1",
                "expected_lead": view["lead"], "input": "A follow-up in this thread"}
        first = await ledger.request("thread.append", args, OPERATOR)
        await ledger.request("thread.append", args, OPERATOR)
        assert h.inputs_at(SEAT_B) == 1, await h.store.get_send_receipt(SEAT_B, args["request_id"])
        assert first["thread_id"] == thread_id
        await filing.tick()
        selected = await timeline(h, thread_id, kind="direct_message")
        assert [item["subject_id"] for item in selected] == [args["request_id"]]
        assert not await timeline(h, other_id, kind="direct_message")

    _run(tmp_path, journey, front_desk=True)


def test_reservation_is_immutable_and_rejects_stale_lead(tmp_path):
    import thread_public_append

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        thread_id = (await command(h, "open", caller=desk, title="Existing thread"))["thread_id"]
        view = await command(h, "lead.set", thread_id, stream=SEAT_B)
        args = {"thread_id": thread_id, "request_id": "reservation-1",
                "expected_lead": view["lead"], "input": "Follow up"}

        def reserve(conn, value):
            with conn:
                thread_public_append.initialize(conn)
                return thread_public_append.reserve(conn, ledger, value, OPERATOR, is_standing=lambda _c, _i: False)

        original = await h.store.submit(lambda conn: reserve(conn, args))
        assert not original["reconcile_only"]
        replay = await h.store.submit(lambda conn: reserve(conn, args))
        assert replay["request_id"] == original["request_id"] and not replay["reconcile_only"]
        assert replay["state"] == "unresolved"
        with pytest.raises(ValueError, match="thread_public_append_request_conflict"):
            await h.store.submit(lambda conn: reserve(conn, {**args, "input": "Changed"}))
        with pytest.raises(ValueError, match="thread_public_append_request_conflict"):
            await h.store.submit(lambda conn: reserve(conn, {**args, "expected_lead": None}))
        with pytest.raises(ValueError, match="thread_direct_unauthorized"):
            await h.store.submit(lambda conn: thread_public_append.reserve(conn, ledger, args, {}, is_standing=lambda _c, _i: False))
        assert not (await h.store.submit(lambda conn: thread_public_append.reserve(conn, ledger, args, OPERATOR)))["reconcile_only"]
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await h.store.submit(lambda conn: thread_public_append.reserve(
                conn, ledger, args, OPERATOR, is_standing=lambda _c, _i: True))
        with pytest.raises(ValueError, match="thread_public_append_audience_unavailable"):
            await h.store.submit(lambda conn: thread_public_append.reserve(
                conn, ledger, args, OPERATOR, is_standing=lambda _c, _i: None))

        def mark_private(conn):
            with conn:
                conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                             (thread_id, "private-start", "operator:fixture", "digest", "{}"))

        await h.store.submit(mark_private)
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await h.store.submit(lambda conn: reserve(conn, args))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["lead_cleared", "parked", "filing_paused", "lead_restarted", "kind_disabled"])
def test_interrupted_reservation_reconciles_without_resend_after_state_change(tmp_path, change):
    import thread_public_append
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "interrupted", "expected_lead": view["lead"], "input": "Follow up"}

        def reserve(conn, value, auth=OPERATOR):
            with conn:
                return thread_public_append.reserve(conn, ledger, value, auth)

        await h.store.submit(lambda c: reserve(c, args))
        if change == "lead_cleared":
            await command(h, "lead.clear", identity)
        elif change == "parked":
            await command(h, "park", identity, request_id="park", reason="Pause",
                          expected_revision=view["revision"], due_at="2099-01-01T00:00:00Z")
        elif change == "filing_paused":
            await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        elif change == "kind_disabled":
            await ledger.request("setting.set", {"name": tags.KINDS, "value": "goal,lane"}, OPERATOR)
        else:
            def replace_generation(conn):
                with conn:
                    conn.execute("UPDATE v2_session_generations SET generation=? WHERE host || ':' || session_name=?",
                                 ("replacement-generation", SEAT_B))
            await h.store.submit(replace_generation)
        replay = await h.store.submit(lambda c: reserve(c, args))
        assert replay["reconcile_only"] and replay["state"] == "unresolved"
        assert h.inputs_at(SEAT_B) == 0
        with pytest.raises(ValueError):
            await h.store.submit(lambda c: reserve(c, {**args, "request_id": "new-input"}))
        with pytest.raises(ValueError):
            await h.store.submit(lambda c: reserve(c, args, {"operator_authenticated": True, "operator_principal": "operator:other"}))

    _run(tmp_path, journey, front_desk=True)


def test_reserved_key_cannot_be_claimed_by_generic_send(tmp_path):
    import thread_public_append

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "protected-key", "expected_lead": view["lead"], "input": "Follow up"}
        def reserve(conn):
            with conn:
                thread_public_append.reserve(conn, ledger, args, OPERATOR)
        await h.store.submit(reserve)
        with pytest.raises(Exception, match="thread_public_append_request_conflict"):
            await h.server._on_send({"stream_id": SEAT_B, "request_id": args["request_id"],
                                     "text": args["input"], "_auth_context": OPERATOR})
        assert h.inputs_at(SEAT_B) == 0
        assert await h.store.get_send_receipt(SEAT_B, args["request_id"]) is None

    _run(tmp_path, journey, front_desk=True)


def test_overlapping_unrelated_input_does_not_claim_shared_final(tmp_path, monkeypatch):
    from test_thread_direct import install_transcript, native_event

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "thread-first", "expected_lead": view["lead"], "input": "First"}
        await ledger.request("thread.append", args, OPERATOR)
        await h.server._on_send({"stream_id": SEAT_B, "request_id": "other-input",
                                 "text": "Unrelated", "_auth_context": OPERATOR})
        await native_event(h, SEAT_B, "Ambiguous answer", "assistant", "ambiguous-final")
        await filing.tick()
        assert not await timeline(h, identity, kind="direct_reply")

    _run(tmp_path, journey, front_desk=True)


def test_prior_unanswered_input_prevents_claiming_its_final(tmp_path, monkeypatch):
    from test_thread_direct import install_transcript, native_event

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        await h.server._on_send({"stream_id": SEAT_B, "request_id": "older-input", "text": "Older", "_auth_context": OPERATOR})
        args = {"thread_id": identity, "request_id": "thread-later", "expected_lead": view["lead"], "input": "Later"}
        await ledger.request("thread.append", args, OPERATOR)
        await native_event(h, SEAT_B, "Ambiguous answer", "assistant", "ambiguous-older-final")
        await filing.tick()
        assert not await timeline(h, identity, kind="direct_reply")

    _run(tmp_path, journey, front_desk=True)


def test_one_input_and_final_are_filed_in_same_existing_thread(tmp_path, monkeypatch):
    from test_thread_direct import install_transcript, native_event

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        other = (await command(h, "open", caller=desk, title="Control"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "exchange-one", "expected_lead": view["lead"], "input": "First"}
        result = await ledger.request("thread.append", args, OPERATOR)
        assert result["state"] == "landed"
        final_id = await native_event(h, SEAT_B, "One answer", "assistant", "answer-one")
        await filing.tick()
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_message")] == ["exchange-one"]
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_reply")] == [str(final_id)]
        assert not await timeline(h, other, kind="direct_message")
        assert not await timeline(h, other, kind="direct_reply")
        replay = await ledger.request("thread.append", args, OPERATOR)
        assert replay["state"] == "landed"
        assert replay["reply"] == {"event_id": final_id, "stream_id": SEAT_B, "source_missing": False}
        assert h.inputs_at(SEAT_B) == 1
        await ledger.request("rebuild", {}, OPERATOR)
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_message")] == ["exchange-one"]
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_reply")] == [str(final_id)]

    _run(tmp_path, journey, front_desk=True)


def test_final_before_landed_receipt_is_filed_once(tmp_path, monkeypatch):
    from test_thread_direct import install_transcript, native_event

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        reconcile = h.store._reconcile_ingested_tell
        final_ids = []

        async def reconcile_with_early_final(event):
            if event.get("kind") == "USER" and event.get("stream_id") == SEAT_B:
                receipt = await h.store.get_send_receipt(SEAT_B, "early-final")
                assert receipt is None or not receipt["submission_confirmed"]
                final_ids.append(await native_event(h, SEAT_B, "Early answer", "assistant", "early-answer"))
            return await reconcile(event)

        monkeypatch.setattr(h.store, "_reconcile_ingested_tell", reconcile_with_early_final)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "early-final", "expected_lead": view["lead"], "input": "Follow up"}
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
        await filing.tick()
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_reply")] == [str(final_ids[0])]
        await ledger.request("thread.append", args, OPERATOR)
        await filing.tick()
        assert h.inputs_at(SEAT_B) == 1
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_reply")] == [str(final_ids[0])]

    _run(tmp_path, journey, front_desk=True)


def test_changed_input_tags_cannot_redirect_final(tmp_path, monkeypatch):
    from test_thread_direct import install_transcript, native_event

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        other = (await command(h, "open", caller=desk, title="Control"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "mutable-tags", "expected_lead": view["lead"], "input": "Follow up"}
        await ledger.request("thread.append", args, OPERATOR)
        await filing.tick()
        tag = {"subject": "direct_message:mutable-tags", "stream": SEAT_B, "tag": "thread:" + other}
        await ledger.request("tag.add", tag, OPERATOR)
        final = await native_event(h, SEAT_B, "Answer", "assistant", "corrected-answer")
        await filing.tick()
        assert not await timeline(h, identity, kind="direct_reply")
        assert not await timeline(h, other, kind="direct_reply")
        await ledger.request("tag.remove", tag, OPERATOR)
        await filing.tick()
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_reply")] == [str(final)]
        assert not await timeline(h, other, kind="direct_reply")

    _run(tmp_path, journey, front_desk=True)


def test_temporarily_unavailable_audience_retries_filing_without_new_receipt(tmp_path, monkeypatch):
    from test_thread_direct import install_transcript, native_event

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "deferred-filing", "expected_lead": view["lead"], "input": "Follow up"}
        await ledger.request("thread.append", args, OPERATOR)
        final = await native_event(h, SEAT_B, "Answer", "assistant", "deferred-answer")
        ledger.public_append_standing_checker = lambda _c, _i: None
        await filing.tick()
        assert not await timeline(h, identity, kind="direct_message")
        ledger.public_append_standing_checker = lambda _c, _i: False
        await filing.tick()
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_message")] == ["deferred-filing"]
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_reply")] == [str(final)]
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_crash_before_native_claim_can_resume_same_reservation_once(tmp_path, monkeypatch):
    import asyncio
    from test_thread_direct import install_transcript

    async def journey(h):
        ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "crash-before-claim", "expected_lead": view["lead"], "input": "Follow up"}
        send = h.comms.send

        async def fail_before_claim(_msg):
            raise ConnectionError("disconnected before native claim")

        monkeypatch.setattr(h.comms, "send", fail_before_claim)
        with pytest.raises(ConnectionError, match="before native claim"):
            await ledger.request("thread.append", args, OPERATOR)
        assert h.inputs_at(SEAT_B) == 0
        assert await h.store.get_send_receipt(SEAT_B, args["request_id"]) is None
        monkeypatch.setattr(h.comms, "send", send)
        first, second = await asyncio.gather(ledger.request("thread.append", args, OPERATOR),
                                             ledger.request("thread.append", args, OPERATOR))
        assert first["state"] == second["state"] == "landed"
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_filing_pause_between_send_check_and_input_prevents_delivery(tmp_path, monkeypatch):
    import thread_public_append
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "race-pause", "expected_lead": view["lead"], "input": "Follow up"}
        checked = {"value": False, "paused": False}
        allowed = thread_public_append.delivery_allowed
        read = h.store.read_feature

        def note_allowed(conn, instance, claim):
            result = allowed(conn, instance, claim)
            checked["value"] = result
            return result

        async def pause_after_check(fn, *args, **kwargs):
            result = await read(fn, *args, **kwargs)
            if checked["value"] and not checked["paused"]:
                checked["paused"] = True
                await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
            return result

        monkeypatch.setattr(thread_public_append, "delivery_allowed", note_allowed)
        monkeypatch.setattr(h.store, "read_feature", pause_after_check)
        await ledger.request("thread.append", args, OPERATOR)
        assert checked["paused"]
        assert h.inputs_at(SEAT_B) == 0
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        await ledger.request("thread.append", args, OPERATOR)
        assert h.inputs_at(SEAT_B) == 1, await h.store.get_send_receipt(SEAT_B, args["request_id"])

    _run(tmp_path, journey, front_desk=True)


def test_private_tag_added_after_check_prevents_input(tmp_path, monkeypatch):
    import thread_public_append
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "race-private", "expected_lead": view["lead"], "input": "Follow up"}
        checked = {"value": False, "changed": False}
        allowed, read = thread_public_append.delivery_allowed, h.store.read_feature

        def note_allowed(conn, instance, claim):
            result = allowed(conn, instance, claim)
            checked["value"] = result
            return result

        async def add_after_check(fn, *args, **kwargs):
            result = await read(fn, *args, **kwargs)
            if checked["value"] and not checked["changed"]:
                checked["changed"] = True
                def insert(conn):
                    with conn:
                        conn.execute("""INSERT INTO v2_thread_tags(subject_kind,subject_stream,subject_id,
                            target_kind,target_id,origin,set_by,set_at) VALUES ('direct_message',?,?,'thread',?,'fixture','fixture',?)""",
                            ("fixture-host:v2-direct-private", "source", identity, tags.timestamp()))
                await h.store.submit(insert)
            return result

        monkeypatch.setattr(thread_public_append, "delivery_allowed", note_allowed)
        monkeypatch.setattr(h.store, "read_feature", add_after_check)
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await ledger.request("thread.append", args, OPERATOR)
        assert checked["changed"]
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


def test_thread_kind_disabled_after_check_prevents_input(tmp_path, monkeypatch):
    import thread_public_append
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "race-kind", "expected_lead": view["lead"], "input": "Follow up"}
        checked = {"value": False, "changed": False}
        allowed, read = thread_public_append.delivery_allowed, h.store.read_feature
        def note_allowed(conn, instance, claim):
            result = allowed(conn, instance, claim)
            checked["value"] = result
            return result
        async def disable_after_check(fn, *args, **kwargs):
            result = await read(fn, *args, **kwargs)
            if checked["value"] and not checked["changed"]:
                checked["changed"] = True
                await ledger.request("setting.set", {"name": tags.KINDS, "value": "goal,lane"}, OPERATOR)
            return result
        monkeypatch.setattr(thread_public_append, "delivery_allowed", note_allowed)
        monkeypatch.setattr(h.store, "read_feature", disable_after_check)
        await ledger.request("thread.append", args, OPERATOR)
        assert checked["changed"]
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["close", "provider", "generation", "retire", "transfer", "attempt", "attempt_bad", "lead_row"])
def test_live_lead_close_cannot_race_physical_input(tmp_path, monkeypatch, change):
    import sqlite3

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "race-lead-close", "expected_lead": view["lead"], "input": "Follow up"}
        send = h.comms._attempt_send_delivery
        observed = {"committed": False}

        async def close_before_input(plan):
            host, name = SEAT_B.split(":", 1)
            def mutate(conn):
                with conn:
                    if change == "close":
                        conn.execute("UPDATE sessions SET status='closed' WHERE host=? AND session_name=?", (host, name))
                    elif change == "provider":
                        conn.execute("UPDATE sessions SET provider='other' WHERE host=? AND session_name=?", (host, name))
                    elif change == "generation":
                        conn.execute("UPDATE v2_session_generations SET generation='different' WHERE host=? AND session_name=?", (host, name))
                    elif change == "retire":
                        conn.execute("INSERT INTO v2_host_transfer_retirements VALUES (?,?,?,?)", (SEAT_B, h.gen[SEAT_B], 'retire', 1))
                    elif change == "transfer":
                        conn.execute("INSERT INTO v2_host_transfer_seats (command_id,source,source_generation,target) VALUES (?,?,?,?)", ('transfer', SEAT_B, h.gen[SEAT_B], 'other:seat'))
                    elif change in {"attempt", "attempt_bad"}:
                        import json
                        data = ("{" if change == "attempt_bad" else json.dumps({"state": "failed", "seats": [{"target": SEAT_B, "target_generation": h.gen[SEAT_B]}]}))
                        conn.execute("INSERT INTO v2_host_transfer_attempts VALUES (?,?,?,?)", ('transfer', 1, 'attempt', data))
                    else:
                        conn.execute("UPDATE v2_thread_lead_events SET lead_generation='different' WHERE sequence=(SELECT max(sequence) FROM v2_thread_events WHERE thread_id=? AND operation='lead_set')", (identity,))
            try:
                await h.store.submit(mutate)
                observed["committed"] = True
            except sqlite3.IntegrityError:
                pass
            return await send(plan)

        monkeypatch.setattr(h.comms, "_attempt_send_delivery", close_before_input)
        await ledger.request("thread.append", args, OPERATOR)
        assert not observed["committed"] or h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


def test_direct_turn_cannot_complete_hidden_membership_during_input(tmp_path, monkeypatch):
    import sqlite3
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "race-direct-turn", "expected_lead": view["lead"], "input": "Follow up"}
        def setup(conn):
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
            with conn:
                conn.execute("INSERT INTO v2_thread_direct_attempts (turn_id,stream_id,send_key) VALUES (?,?,?)",
                             (987654, "localhost:ordinary-source", "dangling"))
                conn.execute("""INSERT INTO v2_thread_tags(subject_kind,subject_stream,subject_id,
                    target_kind,target_id,origin,set_by,set_at) VALUES ('direct_message',?,?,'thread',?,'fixture','fixture',?)""",
                    ("localhost:ordinary-source", "source", identity, tags.timestamp()))
        await h.store.submit(setup)
        send = h.comms._attempt_send_delivery
        rejections = []
        async def mutate_before_input(plan):
            def mutate(conn):
                with conn:
                    conn.execute("INSERT INTO v2_thread_direct_turns (turn_id,thread_id,request_id,input_digest) VALUES (?,?,?,?)",
                                 (987654, "private-thread", "private-input", "digest"))
            with pytest.raises(sqlite3.IntegrityError, match="thread_public_append_inflight"):
                await h.store.submit(mutate)
            rejections.append(True)
            return await send(plan)
        monkeypatch.setattr(h.comms, "_attempt_send_delivery", mutate_before_input)
        await ledger.request("thread.append", args, OPERATOR)
        assert rejections == [True]
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_send_fence_releases_writers_after_success(tmp_path):
    import sqlite3
    import thread_public_append
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "fence-life", "expected_lead": view["lead"], "input": "Follow up"}
        def reserve(conn):
            with conn:
                thread_public_append.reserve(conn, ledger, args, OPERATOR)
        await h.store.submit(reserve)
        claim = {"thread_id": identity, "request_id": args["request_id"], **view["lead"]}
        async with h.comms.hooks.public_delivery.fence(claim):
            with pytest.raises(sqlite3.IntegrityError, match="thread_public_append_inflight"):
                await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
            with pytest.raises(sqlite3.IntegrityError, match="thread_public_append_inflight"):
                await command(h, "rename", identity, title="Changed")
        await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        assert await ledger.store.read_feature(lambda c: tags.setting(c, tags.FILING)) == "off"
        assert (await command(h, "rename", identity, title="Changed"))["title"] == "Changed"

    _run(tmp_path, journey, front_desk=True)


def test_fence_releases_after_input_before_receipt_polling(tmp_path, monkeypatch):
    import thread_tags as tags
    from test_thread_direct import install_transcript

    async def journey(h):
        ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "release-before-proof", "expected_lead": view["lead"], "input": "Follow up"}
        observed = []

        async def proof(*_args, **_kwargs):
            await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
            observed.append("writer-completed")
            return False

        monkeypatch.setattr(h.comms, "_submission_evidence", proof)
        await ledger.request("thread.append", args, OPERATOR)
        assert observed == ["writer-completed"]
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_crash_holding_fence_recovers_without_stranding_or_double_input(tmp_path, monkeypatch):
    import asyncio
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "crash-in-fence", "expected_lead": view["lead"], "input": "Follow up"}
        async def crash(_plan):
            raise asyncio.CancelledError()

        async def unavailable(*_args, **_kwargs):
            raise OSError("crash before the cancellation receipt was saved")

        # A crash has no durable pre-body refusal. A graceful cancellation
        # with a saved receipt is covered by test_receiver_phase_same_key.
        with monkeypatch.context() as interrupted:
            interrupted.setattr(h.comms, "_attempt_send_delivery", crash)
            interrupted.setattr(h.comms, "_send_result", unavailable)
            with pytest.raises(asyncio.CancelledError):
                await ledger.request("thread.append", args, OPERATOR)
        # Reinitialization models the new daemon owner after the old sender is
        # gone; it must reconcile any possible input before releasing a fence.
        await ledger.initialize()
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        assert h.inputs_at(SEAT_B) == 0
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT count(*) FROM v2_thread_public_send_fences WHERE request_id=?", (args["request_id"],)).fetchone()[0]) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("armed", [False, True])
def test_missing_recovery_witness_keeps_fence_and_blocks_retry(tmp_path, monkeypatch, armed):
    import sqlite3
    import asyncio
    import hashlib
    from pathlib import Path
    import thread_tags as tags
    from test_assistant_composite_addressing import SENDER

    async def journey(h):
        ledger, _ = await prepare(h)
        from test_thread_direct import install_transcript
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "missing-witness", "expected_lead": view["lead"], "input": "Follow up"}
        send = h.comms._attempt_send_delivery

        original_paste = h.tmux.paste

        name = hashlib.sha256((SEAT_B + "\0" + args["request_id"]).encode()).hexdigest()
        lock = Path(h.store.path).absolute().parent / "thread-public-transport-locks" / name
        backup = lock.with_name(lock.name + ".saved")
        from thread_public_transport import dispatch_barrier
        async def crash(*args, **kwargs):
            if armed:
                await kwargs["before_body"]()
            # Lose the witness while the sender still owns it, before
            # asynchronous cancellation settlement can start recovery.
            lock.rename(backup)
            raise asyncio.CancelledError()

        if armed:
            monkeypatch.setattr(h.tmux, "paste", crash)
        else:
            monkeypatch.setattr(h.comms, "_attempt_send_delivery", crash)
        with dispatch_barrier(h.store.path):
            with pytest.raises(asyncio.CancelledError):
                await ledger.request("thread.append", args, OPERATOR)
            monkeypatch.setattr(h.comms, "_attempt_send_delivery", send)
            monkeypatch.setattr(h.tmux, "paste", original_paste)
            await ledger.initialize()
            with pytest.raises(sqlite3.IntegrityError, match="thread_public_append_inflight"):
                await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        await ledger.initialize()
        assert (await command(h, "show", identity, include_context=True))["append_target"] is None
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        assert h.inputs_at(SEAT_B) == 0
        other = (await command(h, "open", caller=desk, title="Other ordinary"))["thread_id"]
        other_view = await command(h, "lead.set", other, stream=SENDER)
        other_args = {"thread_id": other, "request_id": "other-thread", "expected_lead": other_view["lead"], "input": "Separate input"}
        await ledger.request("thread.append", other_args, OPERATOR)
        assert h.inputs_at(SENDER) == 1
        backup.rename(lock)
        await ledger.initialize()
        target = (await command(h, "show", identity, include_context=True))["append_target"]
        assert (target is None) == armed
        await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


def test_cancelled_send_recovers_after_busy_witness_without_restart(tmp_path, monkeypatch):
    import asyncio
    import os
    from test_thread_direct import install_transcript
    from thread_public_transport import ACTIVE_FDS

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "running-recovery", "expected_lead": view["lead"], "input": "Follow up"}
        inherited = []

        async def crash(_plan):
            # Keep the original witness open without a race against recovery.
            inherited.append(os.dup(ACTIVE_FDS.get()[0]))
            raise asyncio.CancelledError()

        try:
            with monkeypatch.context() as interrupted:
                interrupted.setattr(h.comms, "_attempt_send_delivery", crash)
                with pytest.raises(asyncio.CancelledError):
                    await ledger.request("thread.append", args, OPERATOR)
            await asyncio.sleep(1.2)
            count = await h.store.read_feature(lambda c: c.execute(
                "SELECT count(*) FROM v2_thread_public_send_fences WHERE request_id=?", (args["request_id"],)).fetchone()[0])
            assert count == 1
            assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        finally:
            for fd in inherited:
                os.close(fd)
        await asyncio.wait_for(ledger._public_fence_recovery_task, timeout=3)
        count = await h.store.read_feature(lambda c: c.execute(
            "SELECT count(*) FROM v2_thread_public_send_fences WHERE request_id=?", (args["request_id"],)).fetchone()[0])
        assert count == 0 and h.inputs_at(SEAT_B) == 0
        install_transcript(h, monkeypatch)
        for _ in range(2):
            assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_startup_busy_witness_is_retried_after_initialize(tmp_path, monkeypatch):
    import asyncio
    from thread_public_transport import local_barrier

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "startup-recovery", "expected_lead": view["lead"], "input": "Follow up"}
        claim = {"thread_id": identity, "request_id": args["request_id"], **view["lead"]}
        async def crash(_plan):
            raise asyncio.CancelledError()
        monkeypatch.setattr(h.comms, "_attempt_send_delivery", crash)
        with pytest.raises(asyncio.CancelledError):
            await ledger.request("thread.append", args, OPERATOR)
        ledger._public_fence_recovery_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ledger._public_fence_recovery_task
        async with local_barrier(h.store.path, claim, create=False):
            await ledger.initialize()
            assert ledger._public_fence_recovery_task is not None
            assert not ledger._public_fence_recovery_task.done()
        await asyncio.wait_for(ledger._public_fence_recovery_task, timeout=3)
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT count(*) FROM v2_thread_public_send_fences WHERE request_id=?", (args["request_id"],)).fetchone()[0]) == 0
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


def test_origin_is_positive_immutable_and_survives_desk_rebind(tmp_path):
    import sqlite3
    import thread_public_append

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        ordinary = (await command(h, "open", caller=desk, title="Ordinary", request_id="desk-open"))["thread_id"]
        legacy = (await command(h, "open", title="Unproven", request_id="operator-open"))["thread_id"]
        assert await h.store.read_feature(lambda c: thread_public_append.ordinary_sources(c, ledger, ordinary)) == [ordinary]
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await h.store.read_feature(lambda c: thread_public_append.ordinary_sources(c, ledger, legacy))
        # Replaying an old open under desk authority must not bless that old identity.
        assert (await command(h, "open", caller=desk, title="Unproven", request_id="operator-open"))["thread_id"] == legacy
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await h.store.read_feature(lambda c: thread_public_append.ordinary_sources(c, ledger, legacy))
        for statement in ("UPDATE v2_thread_public_origins SET actor='changed' WHERE thread_id=?",
                          "DELETE FROM v2_thread_public_origins WHERE thread_id=?"):
            def attempt(conn):
                with conn:
                    conn.execute(statement, (ordinary,))
            with pytest.raises(sqlite3.IntegrityError, match="immutable thread origin"):
                await h.store.submit(attempt)
        await h.move_to_b()
        assert await h.store.read_feature(lambda c: thread_public_append.ordinary_sources(c, ledger, ordinary)) == [ordinary]

    _run(tmp_path, journey, front_desk=True)


def test_legacy_desk_interval_rejects_intervening_authority_change():
    import json
    import sqlite3
    from datetime import datetime, timezone
    from thread_public_origin_backfill import _binding_interval

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE v2_assistant_rebind_audit(audit_id INTEGER,request_id TEXT,binding_name TEXT,
        old_binding_json TEXT,new_binding_json TEXT,created_at TEXT,outcome TEXT)""")
    conn.execute("""CREATE TABLE v2_lifecycle_authority_audit(created_at REAL,action TEXT,request_id TEXT,
        target_stream_id TEXT,target_generation TEXT,caller_claims TEXT,result TEXT)""")
    pair = {"stream_id": "fixture:desk", "generation": "gen1", "revision": 5}
    later = {"stream_id": "fixture:desk2", "generation": "gen2", "revision": 6}
    conn.execute("INSERT INTO v2_assistant_rebind_audit VALUES (1,'begin','fixture-desk','{}',?,'2026-01-01T00:00:00Z','ok')", (json.dumps(pair),))
    conn.execute("INSERT INTO v2_assistant_rebind_audit VALUES (2,'end','fixture-desk',?,?,'2026-01-03T00:00:00Z','ok')", (json.dumps(pair), json.dumps(later)))
    opening = {"actor": pair["stream_id"], "actor_generation": pair["generation"], "created_at": "2026-01-02T00:00:00Z"}
    timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    conn.execute("INSERT INTO v2_lifecycle_authority_audit VALUES (?,?,?,?,?,?,?)",
                 (timestamp + 0.01, "fd_binding_change", "begin", pair["stream_id"], pair["generation"],
                  json.dumps({"binding_revision": 5}), "applied"))
    assert _binding_interval(conn, "fixture-desk", opening)
    conn.execute("INSERT INTO v2_lifecycle_authority_audit VALUES (?,?,?,?,?,?,?)",
                 (timestamp + 3600, "fd_binding_change", "other", "fixture:other", "gen3", "{}", "applied"))
    assert not _binding_interval(conn, "fixture-desk", opening)
    conn.close()


def test_linked_source_without_positive_origin_denies_survivor(tmp_path):
    import thread_public_append

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        survivor = (await command(h, "open", caller=desk, title="Ordinary survivor"))["thread_id"]
        legacy = await opened(h, "Unproven source")
        plan = await command(h, "merge.preview", legacy, survivor_id=survivor)
        await command(h, "merge", legacy, request_id="merge-legacy", reason="Duplicate",
                      survivor_id=survivor, expected_revision=plan["expected_revision"],
                      expected_survivor_revision=plan["expected_survivor_revision"])
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await h.store.read_feature(lambda c: thread_public_append.ordinary_sources(c, ledger, survivor))

    _run(tmp_path, journey, front_desk=True)


def test_origin_insert_failure_rolls_back_thread_creation(tmp_path):
    import sqlite3

    async def journey(h):
        await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}

        def reject(conn):
            conn.execute("""CREATE TEMP TRIGGER fail_public_origin BEFORE INSERT ON v2_thread_public_origins
                BEGIN SELECT RAISE(ABORT,'injected origin failure'); END""")

        await h.store.submit(reject)
        with pytest.raises(sqlite3.IntegrityError, match="injected origin failure"):
            await command(h, "open", caller=desk, title="Must roll back", request_id="atomic-open")
        assert not (await command(h, "list"))["threads"]
        await h.store.submit(lambda c: c.execute("DROP TRIGGER fail_public_origin"))
        result = await command(h, "open", caller=desk, title="Must roll back", request_id="atomic-open")
        assert result["thread_id"]

    _run(tmp_path, journey, front_desk=True)


def test_legacy_verifier_requires_backed_unshared_public_sources():
    import json
    import sqlite3
    from thread_public_origin_backfill import apply_verified, verify

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE v2_threads(thread_id TEXT,stream_id TEXT);
        CREATE TABLE v2_thread_events(sequence INTEGER,thread_id TEXT,operation TEXT,actor TEXT,actor_generation TEXT,created_at TEXT);
        CREATE TABLE v2_thread_lifecycle_events(sequence INTEGER,survivor_id TEXT);
        CREATE TABLE v2_thread_direct_starts(thread_id TEXT,operator TEXT);
        CREATE TABLE v2_thread_public_origins(thread_id TEXT,stream_id TEXT,actor TEXT,actor_generation TEXT,opening_sequence INTEGER);
        CREATE TABLE v2_thread_tags(subject_kind TEXT,subject_stream TEXT,subject_id TEXT,target_kind TEXT,target_id TEXT);
        CREATE TABLE v2_thread_entries(subject_kind TEXT,subject_stream TEXT,subject_id TEXT,source_missing INTEGER);
        CREATE TABLE v2_assistant_composite_routes(stream_id TEXT,input_identity TEXT,operator_origin TEXT,actor_stream_id TEXT,route_json TEXT);
        CREATE TABLE v2_assistant_composite_publications(stream_id TEXT,publication_key TEXT,publish_kind TEXT,
            reply_to_question_id TEXT,attachment_ids_json TEXT,evidence_refs_json TEXT,merged_into_event_id INTEGER);
        CREATE TABLE v2_assistant_rebind_audit(audit_id INTEGER,request_id TEXT,binding_name TEXT,old_binding_json TEXT,
            new_binding_json TEXT,created_at TEXT,outcome TEXT);
        CREATE TABLE v2_lifecycle_authority_audit(created_at REAL,action TEXT,request_id TEXT,target_stream_id TEXT,
            target_generation TEXT,caller_claims TEXT,result TEXT);
        INSERT INTO v2_threads VALUES ('thr-one','fixture-desk:assistant');
        INSERT INTO v2_thread_events VALUES (1,'thr-one','opened','fixture:desk','gen1','2026-01-02T00:00:00Z');
        INSERT INTO v2_thread_tags VALUES ('operator_message','fixture-desk:assistant','input','thread','thr-one');
        INSERT INTO v2_thread_entries VALUES ('operator_message','fixture-desk:assistant','input',0);
        INSERT INTO v2_assistant_composite_routes VALUES ('fixture-desk:assistant','input','registered_operator_ws_v1','operator:fixture','{}');
    """)
    pair = json.dumps({"stream_id": "fixture:desk", "generation": "gen1", "revision": 5})
    conn.execute("INSERT INTO v2_assistant_rebind_audit VALUES (1,'begin','fixture-desk','{}',?,'2026-01-01T00:00:00Z','ok')", (pair,))
    conn.execute("INSERT INTO v2_assistant_rebind_audit VALUES (2,'end','fixture-desk',?,'{}','2026-01-03T00:00:00Z','ok')", (pair,))
    assert verify(conn, "fixture-desk:assistant", "fixture-desk", "thr-one")["sequence"] == 1
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM v2_thread_tags")
    with pytest.raises(ValueError, match="thread_origin_evidence_invalid"):
        verify(conn, "fixture-desk:assistant", "fixture-desk", "thr-one")
    with pytest.raises(ValueError, match="thread_origin_evidence_invalid"):
        apply_verified(conn, "fixture-desk:assistant", "fixture-desk", ["thr-one"],
                       preimage_verified=lambda _c: True, pre_standing_verified=lambda _c: True)
    assert conn.execute("SELECT count(*) FROM v2_thread_public_origins").fetchone()[0] == 0
    conn.rollback()
    assert verify(conn, "fixture-desk:assistant", "fixture-desk", "thr-one")["sequence"] == 1
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ValueError, match="thread_origin_backfill_unavailable"):
        apply_verified(conn, "fixture-desk:assistant", "fixture-desk", ["thr-one"],
                       preimage_verified=lambda _c: False, pre_standing_verified=lambda _c: True)
    assert apply_verified(conn, "fixture-desk:assistant", "fixture-desk", ["thr-one"],
                          preimage_verified=lambda _c: True, pre_standing_verified=lambda _c: True) == 1
    assert conn.execute("SELECT count(*) FROM v2_thread_public_origins").fetchone()[0] == 1
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM v2_thread_public_origins").fetchone()[0] == 0
    conn.execute("UPDATE v2_assistant_composite_routes SET operator_origin='unknown'")
    with pytest.raises(ValueError, match="thread_origin_evidence_invalid"):
        verify(conn, "fixture-desk:assistant", "fixture-desk", "thr-one")
    conn.execute("UPDATE v2_assistant_composite_routes SET operator_origin='registered_operator_ws_v1'")
    conn.execute("INSERT INTO v2_thread_tags VALUES ('operator_message','fixture-desk:assistant','input','thread','thr-other')")
    with pytest.raises(ValueError, match="thread_origin_evidence_invalid"):
        verify(conn, "fixture-desk:assistant", "fixture-desk", "thr-one")
    conn.close()


def test_operator_can_read_exact_append_target_without_sending(tmp_path, monkeypatch):
    import thread_tags as tags

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]

        async def target(auth=OPERATOR):
            return (await command(h, "show", identity, caller=auth, include_context=True))["append_target"]

        assert await target() is None
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        assert await target() == view["lead"]
        assert "append_target" not in await command(h, "show", identity)
        assert "append_target" not in await command(h, "show", identity, caller=desk, include_context=True)
        assert all("append_target" not in item for item in
                   (await command(h, "list", include_context=True))["threads"])
        assert await target({**OPERATOR, "service_authenticated": True}) is None
        with monkeypatch.context() as patch:
            patch.setattr(ledger.server, "local_host", "another-host")
            assert await target() is None
        for status in (True, None):
            monkeypatch.setattr(ledger, "public_append_standing_checker", lambda c, i: status, raising=False)
            assert await target() is None
        monkeypatch.setattr(ledger, "public_append_standing_checker", lambda c, i: False)
        await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        assert await target() is None
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        assert await target() == view["lead"]
        await command(h, "lead.clear", identity)
        assert await target() is None
        identity = await opened(h, "No verified desk origin")
        await command(h, "lead.set", identity, stream=SEAT_B)
        assert await target() is None
        assert h.inputs_at(SEAT_B) == 0
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT count(*) FROM v2_thread_public_appends").fetchone()[0]) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["missing", "different"])
def test_reconnect_requires_receipt_for_the_reserved_thread(tmp_path, monkeypatch, change):
    from test_thread_direct import install_transcript

    async def journey(h):
        ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "bound-receipt", "expected_lead": view["lead"], "input": "Hello"}
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"

        def substitute(conn):
            with conn:
                conn.execute("""UPDATE v2_send_receipts SET meta_json=CASE WHEN ?='missing'
                    THEN json_remove(meta_json,'$._thread_public_append')
                    ELSE json_set(meta_json,'$._thread_public_append.thread_id','other') END
                    WHERE request_id=?""", (change, args["request_id"]))

        await h.store.submit(substitute)
        replay = await ledger.request("thread.append", args, OPERATOR)
        assert replay["state"] == "unresolved"
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("mismatched", [False, True])
def test_interrupted_message_blocks_next_input_until_receiver_ack(tmp_path, monkeypatch, mismatched):
    import asyncio
    from sessions import VerbError
    from test_thread_direct import native_event
    from test_assistant_composite_addressing import SENDER

    import test_send_semantics
    from store import Store
    from thread_ledger import ThreadLedger

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "receiver.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Interrupted"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "recover-draft", "expected_lead": view["lead"], "input": "abandoned"}
        original = h.tmux.paste
        calls = []

        async def interrupted(name, text, **kwargs):
            await kwargs["before_body"]()
            calls.append((name, text))
            raise asyncio.CancelledError()

        monkeypatch.setattr(h.tmux, "paste", interrupted)
        with pytest.raises(asyncio.CancelledError):
            await ledger.request("thread.append", args, OPERATOR)
        monkeypatch.setattr(h.tmux, "paste", original)
        assert len(calls) == 1
        ledger._public_fence_recovery_task.cancel()
        await asyncio.gather(ledger._public_fence_recovery_task, return_exceptions=True)
        assert h.store.stop()
        h.store.start()
        h.comms._pane_input_locks.clear()
        ledger = h.ledger = h.server.thread_ledger = ThreadLedger(server=h.server)
        await ledger.initialize()
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        assert (await command(h, "show", identity, include_context=True))["append_target"] is None
        with pytest.raises(VerbError, match="receiver"):
            async with h.comms._pane_input_lock(SEAT_B):
                pytest.fail("draft exposed to later input")
        with pytest.raises(VerbError, match="receiver"):
            await h.comms.tell({"to_stream_id": SEAT_B, "from_stream_id": SENDER,
                                "tell_id": "blocked-tell", "text": "next input", "_auth_context": h.peer()})
        import thread_tags as tags
        from test_thread_registry import BASE, ENABLED
        from test_thread_direct import install_transcript
        for name, setting in ((tags.FILING, "off"), (tags.KINDS, BASE), (tags.KINDS, ENABLED), (tags.FILING, "on")):
            await ledger.request("setting.set", {"name": name, "value": setting}, OPERATOR)
        assert (await command(h, "show", identity, include_context=True))["append_target"] is None
        other = (await command(h, "open", caller=desk, title="Independent"))["thread_id"]
        other_lead = (await command(h, "lead.set", other, stream=SENDER))["lead"]
        install_transcript(h, monkeypatch)
        other_send = await ledger.request("thread.append", {"thread_id": other, "request_id": "other",
                                         "expected_lead": other_lead, "input": "Independent input"}, OPERATOR)
        assert other_send["state"] == "landed"
        assert h.inputs_at(SENDER) == 1 and h.inputs_at(SEAT_B) == 0
        if mismatched:
            await native_event(h, SEAT_B, "abandonedcontrol", "user", "wrong-body")
        await ledger.initialize()
        assert (await command(h, "show", identity, include_context=True))["append_target"] is None
        await native_event(h, SEAT_B, calls[0][1], "user", "receiver-ack")
        if mismatched:
            await ledger.initialize()
            assert (await command(h, "show", identity, include_context=True))["append_target"] is None
            return
        await asyncio.wait_for(ledger._public_fence_recovery_task, 4)
        assert (await command(h, "show", identity, include_context=True))["append_target"] == view["lead"]
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
        assert len(calls) == 1 and h.inputs_at(SEAT_B) == 0
        following = {**args, "request_id": "after-recovery", "input": "One new input"}
        with pytest.raises(ValueError, match="thread_receiver_pending"):
            await ledger.request("thread.append", following, OPERATOR)
        assert h.inputs_at(SEAT_B) == 0
        from thread_filing import ThreadLedgerFiling
        await native_event(h, SEAT_B, "Recovered answer", "assistant", "recovered-final")
        await ThreadLedgerFiling(ledger).tick()
        for _ in range(2):
            assert (await ledger.request("thread.append", following, OPERATOR))["state"] == "landed"
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_echo_without_native_confirmation_stays_pending(tmp_path):
    async def journey(h):
        ledger, filing = await prepare(h)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Ordinary"))["thread_id"]
        view = await command(h, "lead.set", identity, stream=SEAT_B)
        args = {"thread_id": identity, "request_id": "unproved-input", "expected_lead": view["lead"], "input": "Hello"}
        result = await ledger.request("thread.append", args, OPERATOR)
        assert result["state"] == "unresolved"
        receipt = await h.store.get_send_receipt(SEAT_B, args["request_id"])
        assert not receipt["submission_confirmed"]
        assert receipt["delivery"] != "landed"
        await filing.tick()
        assert not await timeline(h, identity, kind="direct_message")
        assert (await command(h, "show", identity, include_context=True))["append_target"] is None

    _run(tmp_path, journey, front_desk=True)


async def _receiver_case(h):
    ledger, _ = await prepare(h)
    desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
    identity = (await command(h, "open", caller=desk, title="Receiver"))["thread_id"]
    view = await command(h, "lead.set", identity, stream=SEAT_B)
    return ledger, {"thread_id": identity, "request_id": "receiver-control",
                    "expected_lead": view["lead"], "input": "Await confirmation"}


def test_receiver_does_not_wait_for_feature_reader_under_input_locks(tmp_path, monkeypatch):
    from test_thread_direct import install_transcript

    async def journey(h):
        ledger, args = await _receiver_case(h)
        install_transcript(h, monkeypatch)
        lifecycle = h.sessions._lifecycle_lock(*SEAT_B.split(":", 1))
        pane = h.comms._pane_input_lock(SEAT_B)
        read = h.store.read_feature
        locked_reads = []

        async def observe(fn, *a, **kw):
            if lifecycle.locked() or pane.locked():
                locked_reads.append(fn.__qualname__)
            return await read(fn, *a, **kw)

        monkeypatch.setattr(h.store, "read_feature", observe)
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
        assert h.inputs_at(SEAT_B) == 1
        assert not locked_reads

    _run(tmp_path, journey, front_desk=True)


def test_receiver_rechecks_audience_after_fence_commit(tmp_path):
    async def journey(h):
        ledger, args = await _receiver_case(h)
        observed = []

        def standing(conn, source):
            # This authority is external to the trigger-protected thread rows.
            if conn.execute("SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=?", (source,)).fetchone():
                observed.append(source)
            return bool(observed)

        ledger.public_append_standing_checker = standing
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await ledger.request("thread.append", args, OPERATOR)
        assert args["thread_id"] in observed
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


def test_receiver_blocks_cold_close_before_ledger_startup(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from main import assemble_sessions
    from sessions import VerbError

    async def journey(h):
        ledger, args = await _receiver_case(h)
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        host, name = SEAT_B.split(":", 1)
        cold = assemble_sessions(h.store, tmux=h.tmux, local_host=host)
        killed = AsyncMock(return_value=("ok", None, {"reap_status": "reaped", "survivors": []}))
        monkeypatch.setattr(h.tmux, "has_session", AsyncMock(return_value=True), raising=False)
        monkeypatch.setattr(cold, "_terminate_pane", killed)
        try:
            with pytest.raises(VerbError) as err:
                await cold.close(host, name, expected_generation=h.gen[SEAT_B])
            assert err.value.code == "thread_receiver_pending"
        finally:
            killed.assert_not_awaited()
        assert (await h.store.fetch_session(host, name))["status"] == "open"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("handoff", [False, True])
def test_receiver_close_checks_hold_before_termination(tmp_path, monkeypatch, handoff):
    from unittest.mock import AsyncMock
    from sessions import VerbError
    from test_thread_direct import native_event

    async def journey(h):
        ledger, args = await _receiver_case(h)
        host, name = SEAT_B.split(":", 1)
        killed = AsyncMock(return_value=("ok", None, {"reap_status": "reaped", "survivors": []}))
        monkeypatch.setattr(h.tmux, "has_session", AsyncMock(return_value=True), raising=False)
        monkeypatch.setattr(h.sessions, "_terminate_pane", killed)
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        assert h.inputs_at(SEAT_B) == 1
        try:
            with pytest.raises(VerbError, match="receiver"):
                if handoff:
                    async with h.sessions._lifecycle_lock(host, name):
                        await h.sessions._close_locked(host, name, close_kind="handed_off",
                                                       expected_generation=h.gen[SEAT_B])
                else:
                    await h.sessions.close(host, name, expected_generation=h.gen[SEAT_B])
        finally:
            killed.assert_not_awaited()
        assert (await h.store.fetch_session(host, name))["status"] == "open"
        await native_event(h, SEAT_B, h.tmux.inputs[0][1], "user", "receiver-close")
        await ledger.initialize()
        await h.sessions.close(host, name, expected_generation=h.gen[SEAT_B])
        killed.assert_awaited_once_with(name)
        assert (await h.store.fetch_session(host, name))["status"] == "closed"

    _run(tmp_path, journey, front_desk=True)


def test_receiver_staging_failure_does_not_quarantine(tmp_path, monkeypatch):
    import test_send_semantics
    from store import Store
    from test_thread_direct import install_transcript
    from tmux_transport import Tmux

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "staging.db")))

    async def journey(h):
        ledger, args = await _receiver_case(h)
        transport = Tmux()
        commands = []

        async def fail_load(cmd, *args):
            commands.append(cmd)
            return (1, "staging refused") if cmd == "load-buffer" else (0, "0")

        monkeypatch.setattr(transport, "run", fail_load)
        with monkeypatch.context() as stage:
            stage.setattr(h.tmux, "paste", transport.paste)
            assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        assert commands == ["display-message", "load-buffer"]
        import asyncio
        await asyncio.wait_for(ledger._public_fence_recovery_task, 4)
        assert (await command(h, "show", args["thread_id"], include_context=True))["append_target"] == args["expected_lead"]
        assert h.store.stop()
        h.store.start()
        await ledger.initialize()
        install_transcript(h, monkeypatch)
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_receiver_hold_does_not_abort_queue_scan(tmp_path):
    from queued_send_now import QueuedSendNow
    from test_assistant_composite_addressing import SENDER

    async def journey(h):
        ledger, args = await _receiver_case(h)
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        queue = QueuedSendNow(h.store, h.sessions, h.comms, h.tmux)
        for key, sid in (("a", SEAT_B), ("b", SENDER)):
            await queue._record(key, create={"key": key, "stream_id": sid, "generation": h.gen[sid],
                "original_request_id": key, "state": "dispatch_claimed", "owner": "previous"})
        for _ in range(2):
            await queue.tick()
        assert (await queue._record("b"))[0]["reason"] == "key_dispatch_crash"
        assert (await queue._record("a"))[0]["state"] == "dispatch_claimed"
        assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(SENDER) == 0

    _run(tmp_path, journey, front_desk=True)


def test_receiver_close_serializes_append_until_durable_close(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    async def journey(h):
        ledger, args = await _receiver_case(h)
        host, name = SEAT_B.split(":", 1)
        entered, proceed = asyncio.Event(), asyncio.Event()

        async def terminate(_name):
            entered.set()
            await proceed.wait()
            return "ok", None, {"reap_status": "reaped", "survivors": []}

        monkeypatch.setattr(h.tmux, "has_session", AsyncMock(return_value=True), raising=False)
        monkeypatch.setattr(h.sessions, "_terminate_pane", terminate)
        closing = asyncio.create_task(h.sessions.close(host, name, expected_generation=h.gen[SEAT_B]))
        await asyncio.wait_for(entered.wait(), 4)
        sending = asyncio.create_task(ledger.request("thread.append", args, OPERATOR))
        try:
            await asyncio.sleep(0)
            assert h.sessions._lifecycle_lock(host, name).locked()
            assert not sending.done() and h.inputs_at(SEAT_B) == 0
        finally:
            proceed.set()
        await closing
        assert (await h.store.fetch_session(host, name))["status"] == "closed"
        with pytest.raises(ValueError, match="stale_lead"):
            await sending
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("failure", ["tmux_timeout", "tmux_failed", "io", "cancel", "wrong_phase"])
@pytest.mark.parametrize("armed", [False, True], ids=["staging", "body"])
def test_receiver_phase_same_key(tmp_path, monkeypatch, failure, armed):
    """A raised staging error and an ambiguous write must have opposite retry semantics."""
    import asyncio
    import test_send_semantics
    from sessions import VerbError
    from store import Store
    from test_thread_direct import install_transcript
    from tmux_transport import Tmux

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "phase.db")))

    async def journey(h):
        ledger, args = await _receiver_case(h)
        transport = Tmux()
        commands = []

        async def fail(cmd, *options):
            commands.append(cmd)
            if cmd == ("paste-buffer" if armed else "load-buffer"):
                if failure == "cancel":
                    raise asyncio.CancelledError("phase probe")
                if failure == "io":
                    raise OSError("fixture I/O error")
                if failure == "wrong_phase":
                    raise VerbError("paste_failed", "fixture", phase="not_started" if armed else "body_maybe_pasted")
                raise VerbError(failure, "fixture")
            return 0, "0"

        monkeypatch.setattr(transport, "run", fail)
        with monkeypatch.context() as stage:
            stage.setattr(h.tmux, "paste", transport.paste)
            if failure == "cancel":
                with pytest.raises(asyncio.CancelledError, match="phase probe"):
                    await ledger.request("thread.append", args, OPERATOR)
            else:
                assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        assert commands.count("paste-buffer") == int(armed)
        assert "send-keys" not in commands
        if not armed:
            await asyncio.wait_for(ledger._public_fence_recovery_task, 4)
        await ledger.initialize()
        receipt = await h.store.get_send_receipt(SEAT_B, args["request_id"])
        assert (receipt["delivery"] == "not_landed") == (not armed)
        target = (await command(h, "show", args["thread_id"], include_context=True))["append_target"]
        assert target == (None if armed else args["expected_lead"])
        install_transcript(h, monkeypatch)
        for restart in (False, True):
            if restart:
                task = ledger._public_fence_recovery_task
                if task and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                assert h.store.stop()
                h.store.start()
                await ledger.initialize()
            reply = await ledger.request("thread.append", args, OPERATOR)
            assert reply["state"] == ("unresolved" if armed else "landed")
            assert h.inputs_at(SEAT_B) == (0 if armed else 1)
            if armed:
                assert (await command(h, "show", args["thread_id"], include_context=True))["append_target"] is None

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("cleanup", ["buffer", "file"])
def test_receiver_arm_cancellation_survives_cleanup_error(tmp_path, monkeypatch, committed, cleanup):
    import asyncio
    from sessions import VerbError
    from test_thread_direct import install_transcript
    from tmux_transport import Tmux

    async def journey(h):
        ledger, args = await _receiver_case(h)
        transport = Tmux()
        commands = []

        async def run(cmd, *options):
            commands.append(cmd)
            if cmd == "delete-buffer" and cleanup == "buffer":
                raise VerbError("tmux_failed", "cleanup failed")
            return 0, "0"

        async def interrupted(name, text, *, before_body, **options):
            async def cancel():
                if committed:
                    await before_body()
                raise asyncio.CancelledError("arm cancelled")
            await transport.paste(name, text, before_body=cancel, **options)

        monkeypatch.setattr(transport, "run", run)
        with monkeypatch.context() as stage:
            stage.setattr(h.tmux, "paste", interrupted)
            if cleanup == "file":
                import tmux_transport
                from pathlib import Path
                path = tmp_path / "fixture-stage"
                path.touch()
                stage.setattr(tmux_transport, "_write_local_paste_file", lambda _: str(path))
                unlink = Path.unlink

                def fail_cleanup(self, **options):
                    unlink(self, **options)
                    if self == path:
                        raise OSError("fixture cleanup failed")

                stage.setattr(Path, "unlink", fail_cleanup)
            with pytest.raises(asyncio.CancelledError, match="arm cancelled"):
                await ledger.request("thread.append", args, OPERATOR)
        assert commands == ["display-message", "load-buffer", "delete-buffer"]
        await ledger.initialize()
        install_transcript(h, monkeypatch)
        result = await ledger.request("thread.append", args, OPERATOR)
        assert result["state"] == ("unresolved" if committed else "landed")
        assert h.inputs_at(SEAT_B) == (0 if committed else 1)

    _run(tmp_path, journey, front_desk=True)


def test_receiver_staging_then_armed_failure_on_one_request(tmp_path, monkeypatch):
    """The first safe retry must never authorize a second, ambiguous retry."""
    import asyncio
    from sessions import VerbError
    from tmux_transport import Tmux

    async def journey(h):
        ledger, args = await _receiver_case(h)
        transport = Tmux()
        commands = []

        async def run(cmd, *options):
            commands.append(cmd)
            if cmd == "load-buffer" and commands.count(cmd) == 1:
                raise VerbError("tmux_timeout", "before arm")
            if cmd == "paste-buffer":
                raise VerbError("tmux_timeout", "after arm")
            return 0, "0"

        monkeypatch.setattr(transport, "run", run)
        monkeypatch.setattr(h.tmux, "paste", transport.paste)
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        await asyncio.wait_for(ledger._public_fence_recovery_task, 4)
        assert commands.count("load-buffer") == 1 and "paste-buffer" not in commands
        first = await h.store.get_send_receipt(SEAT_B, args["request_id"])
        assert first["delivery"] == "not_landed"
        for _ in range(3):
            assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
            await ledger.initialize()
            assert (await command(h, "show", args["thread_id"], include_context=True))["append_target"] is None
        assert commands.count("load-buffer") == 2 and commands.count("paste-buffer") == 1
        assert "send-keys" not in commands
        second = await h.store.get_send_receipt(SEAT_B, args["request_id"])
        assert second["receipt_id"] != first["receipt_id"]
        assert second["delivery"] == "committed_pending_proof"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("commit", [False, True])
def test_receiver_cancel_during_writer_settlement(tmp_path, monkeypatch, commit):
    """Cancel the waiting task while the writer is deciding the arm transaction."""
    import asyncio
    import thread_public_append
    from test_thread_direct import install_transcript

    async def journey(h):
        ledger, args = await _receiver_case(h)
        loop = asyncio.get_running_loop()
        arm = thread_public_append.arm_receiver

        def cancel_at_commit(conn, claim, receipt_id):
            arm(conn, claim, receipt_id)
            loop.call_soon_threadsafe(task.cancel)
            if not commit:
                raise RuntimeError("rollback before arm commit")

        with monkeypatch.context() as stage:
            stage.setattr(thread_public_append, "arm_receiver", cancel_at_commit)
            task = asyncio.create_task(ledger.request("thread.append", args, OPERATOR))
            with pytest.raises(asyncio.CancelledError):
                await task
        assert h.inputs_at(SEAT_B) == 0
        await ledger.initialize()
        receipt = await h.store.get_send_receipt(SEAT_B, args["request_id"])
        assert receipt["delivery"] == ("committed_pending_proof" if commit else "not_landed")
        install_transcript(h, monkeypatch)
        result = await ledger.request("thread.append", args, OPERATOR)
        assert result["state"] == ("unresolved" if commit else "landed")
        assert h.inputs_at(SEAT_B) == (0 if commit else 1)

    _run(tmp_path, journey, front_desk=True)


def test_full_public_exchange_after_reconnect(tmp_path, monkeypatch):
    import asyncio
    import json

    import test_send_semantics
    from sessions import VerbError
    from store import Store
    from test_thread_direct import install_transcript, native_event
    from thread_ledger import ThreadLedger

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "reconnect.db")))
    question = "Public question\n\n" + "many   words " * 20 + "\nEND-QUESTION"
    answer = "Native answer\n" + "more  words " * 20 + "\nEND-ANSWER"

    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        identity = (await command(h, "open", caller=desk, title="Resume"))["thread_id"]
        other = (await command(h, "open", caller=desk, title="Control"))["thread_id"]
        lead = (await command(h, "lead.set", identity, stream=SEAT_B))["lead"]

        async def wire(action, auth, **fields):
            name = "thread_ledger." + action
            return await ledger.wire_handlers()[name]({"type": name, "_auth_context": dict(auth), **fields})

        args = {"thread_id": identity, "request_id": "long-append", "expected_lead": lead, "input": question}
        assert (await wire("thread.append", OPERATOR, **args))["state"] == "landed"
        event = await native_event(h, SEAT_B, answer, "assistant", "long-answer")
        await filing.tick()
        task = ledger._public_fence_recovery_task
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert h.store.stop()
        h.store.start()
        h.comms._pane_input_locks.clear()
        ledger = h.ledger = h.server.thread_ledger = ThreadLedger(server=h.server)
        await ledger.initialize()

        # The reconnecting client has the thread ID, not the original request or transcript.
        page = await wire("timeline", OPERATOR, thread=identity, full=True)
        rows = {row["subject_kind"]: row for row in page["entries"]}
        assert rows["direct_message"]["subject_id"] == args["request_id"]
        assert rows["direct_reply"]["subject_id"] == str(event)
        for denied in (h.peer(), {**OPERATOR, "scoped_principal": True}):
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await wire("timeline", denied, thread=identity, full=True)

        def compact(control):
            encoded = json.dumps(control)
            assert "END-QUESTION" not in encoded and "END-ANSWER" not in encoded

        separate = await wire("timeline", OPERATOR, thread=other, full=True)
        assert not {"direct_message", "direct_reply"} & {row["subject_kind"] for row in separate["entries"]}
        compact(separate)
        compact(await wire("timeline", OPERATOR, thread=identity))
        for caller in (desk, {**OPERATOR, **h.peer()}):
            compact(await wire("timeline", caller, thread=identity, full=True))
        # The operator's other devices have their own credentials.
        device = {**OPERATOR, "operator_principal": "operator:other"}
        assert (await wire("timeline", device, thread=identity, full=True))["entries"] == page["entries"]
        for standing in (True, None):
            ledger.public_append_standing_checker = lambda conn, source: standing
            compact(await wire("timeline", OPERATOR, thread=identity, full=True))
        ledger.public_append_standing_checker = None
        assert h.inputs_at(SEAT_B) == 1
        for kind, body in (("direct_message", question), ("direct_reply", answer)):
            row = rows[kind]
            assert row["opening_words"] == " ".join(body.split())[:160]
            assert row.get("full_text") is True and row["text"] == body
            assert body in page["text"]

        # A tag correction can move the index entry, never the reservation's audience.
        for kind in ("direct_message", "direct_reply"):
            subject = kind + ":" + rows[kind]["subject_id"]
            await wire("tag.remove", OPERATOR, subject=subject, stream=SEAT_B, tag="thread:" + identity)
            await wire("tag.add", OPERATOR, subject=subject, stream=SEAT_B, tag="thread:" + other)
        moved = await wire("timeline", OPERATOR, thread=other, full=True)
        assert {"direct_message", "direct_reply"} <= {row["subject_kind"] for row in moved["entries"]}
        compact(moved)

    _run(tmp_path, journey, front_desk=True)


def test_pending_distinguishes_initial_outage_from_broken_schema():
    import sqlite3
    from contextlib import closing

    from thread_public_append import input_pending

    with closing(sqlite3.connect(":memory:")) as conn:
        assert input_pending(conn, SEAT_B)  # No authoritative fence read is possible.
        conn.execute("CREATE TABLE v2_thread_public_send_fences(request_id TEXT)")
        assert input_pending(conn, SEAT_B)  # Incomplete definitions are rejected before the join.


def test_failed_reinitialization_keeps_existing_receiver_hold(tmp_path, monkeypatch):
    import thread_tags
    from sessions import VerbError
    from thread_ledger import ThreadLedger

    def unavailable(conn):
        raise RuntimeError("ledger unavailable")

    async def journey(h):
        ledger, args = await _receiver_case(h)
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "unresolved"
        monkeypatch.setattr(thread_tags, "initialize", unavailable)
        restarted = ThreadLedger(server=h.server)
        await restarted.initialize()
        assert not restarted.available
        with pytest.raises(VerbError, match="receiver"):
            async with h.comms._pane_input_lock(SEAT_B):
                pytest.fail("unavailable ledger released a pending receiver")

    _run(tmp_path, journey, front_desk=True)


def test_first_boot_outage_requires_fence_read_and_recovers_once(tmp_path):
    import asyncio
    from smoke.test_assistant_owed_socket import operator_send
    from test_assistant_batched_replies import daemon, land, query

    key = "boot-recovery"
    with daemon(tmp_path, ledger_fail=True) as (state, _):
        assert not query(tmp_path, "SELECT 1 FROM sqlite_master WHERE name='v2_thread_tags'")
        assert not query(tmp_path, "SELECT * FROM v2_thread_public_send_fences")
        land(state, tmp_path, key)
    with daemon(tmp_path) as (state, _):
        reply = asyncio.run(operator_send(state["port"], state["credential"], key))
        assert reply["type"] == "send.result"
    events = query(tmp_path, """SELECT event_id FROM session_event_tail
        WHERE json_extract(event_json,'$.kind')='USER'
        AND instr(json_extract(event_json,'$.text'),?)""", ("reply_to_message_id: " + key + "\n",))
    assert len(events) == 1


def test_receiver_bootstrap_is_atomic_and_never_replaces_lost_state(tmp_path):
    import sqlite3
    from contextlib import closing
    from retention import HISTORY_SEQUENCE_DDL
    from thread_public_append import input_pending, prepare_receiver

    def interrupt(action, table, *unused):
        if action == sqlite3.SQLITE_CREATE_TABLE and table == "v2_thread_public_send_fences":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(tmp_path / "bootstrap.db", isolation_level=None)) as conn:
        conn.execute(HISTORY_SEQUENCE_DDL)
        conn.execute("INSERT INTO v2_send_receipt_sequence VALUES (1,0,'fixture','',1)")
        conn.execute("CREATE TABLE v2_send_receipts(request_id TEXT)")
        conn.set_authorizer(interrupt)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            prepare_receiver(conn)
        conn.set_authorizer(None)
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'v2_thread_public_*'").fetchone()
        assert input_pending(conn, SEAT_B)
        conn.execute("UPDATE v2_send_receipt_sequence SET high_water=1")
        prepare_receiver(conn)
        assert input_pending(conn, SEAT_B)
        conn.execute("CREATE TABLE v2_thread_public_appends(request_id TEXT)")
        with pytest.raises(ValueError, match="thread_receiver_state_unavailable"):
            prepare_receiver(conn)
        assert input_pending(conn, SEAT_B)
