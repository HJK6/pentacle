"""Filing a public turn must not misattribute a final or stall another thread."""
import asyncio

import pytest

import thread_tags as tags
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_direct import OPERATOR, install_transcript, native_event, prepare
from test_thread_registry import command, timeline

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.fixture(autouse=True)
def isolate_locks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


async def turn(h, stream, key):
    desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
    identity = (await command(h, "open", caller=desk, title=key))["thread_id"]
    lead = (await command(h, "lead.set", identity, stream=stream))["lead"]
    return {"thread_id": identity, "request_id": key, "expected_lead": lead, "input": "Question " + key}


@pytest.mark.parametrize("phase", ["receipts", "deferred", "replies"])
def test_hold_defers_only_the_affected_thread(tmp_path, monkeypatch, phase):
    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        x = await turn(h, SEAT_B, "a-held")
        y = await turn(h, SENDER, "c-free")

        async def send(args):
            return await ledger.request("thread.append", args, OPERATOR)

        assert (await send(x))["state"] == "landed"
        if phase == "replies":
            await filing.tick()
        first = await native_event(h, SEAT_B, "First answer", "assistant", "first-final")
        # A second hold before filing now needs a different native owner. Use
        # an ordinary lead change on X, leaving its original receipt intact.
        host = SEAT_B.partition(":")[0]
        await h.sessions.open(host, "replacement", provider="claude", pane_status="pane_alive")
        replacement = host + ":replacement"
        new_lead = (await command(h, "lead.set", x["thread_id"], stream=replacement))["lead"]
        captured = []

        async def interrupted(name, text, **kwargs):
            await kwargs["before_body"]()
            captured.append(text)
            raise asyncio.CancelledError()

        with monkeypatch.context() as cut:
            cut.setattr(h.tmux, "paste", interrupted)
            with pytest.raises(asyncio.CancelledError):
                await send({**x, "expected_lead": new_lead, "request_id": "b-interrupted", "input": "Another question"})
        assert (await send(y))["state"] == "landed"
        other = await native_event(h, SENDER, "Free answer", "assistant", "other-final")
        if phase == "deferred":
            ledger.public_append_standing_checker = lambda conn, identity: None
            await filing.tick()
            ledger.public_append_standing_checker = None
        await filing.tick()

        async def check(args, final):
            identity = args["thread_id"]
            inputs = await timeline(h, identity, kind="direct_message")
            replies = await timeline(h, identity, kind="direct_reply")
            assert [row["subject_id"] for row in inputs].count(args["request_id"]) == 1
            assert [row["subject_id"] for row in replies] == [str(final)]
            assert (await send(args))["reply"]["event_id"] == final

        await check(y, other)
        assert not await timeline(h, x["thread_id"], kind="direct_reply")
        await native_event(h, replacement, captured[0], "user", "receiver-proof")
        await asyncio.wait_for(ledger._public_fence_recovery_task, 4)
        for _ in range(3):
            await filing.tick()
        await check(x, first)
        await check(y, other)
        assert h.inputs_at(SEAT_B) == h.inputs_at(SENDER) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("boundary", ["error-peer", "error", "abort", "complete", "new-turn", "codex-peer", "claude-peer",
                                      "codex-final", "claude-final"])
def test_only_the_original_native_turn_can_supply_a_final(tmp_path, monkeypatch, boundary):
    from codex_rollout_norm import normalize_codex_rollout_record

    async def journey(h):
        ledger, filing = await prepare(h)
        host, name = SEAT_B.split(":", 1)
        codex = not boundary.startswith("claude")

        async def ingest(role, body, key):
            if not codex:
                return await native_event(h, SEAT_B, body, role, key)
            if role == "control":
                record = {"type": "event_msg", "payload": body}
            else:
                payload = {"type": "message", "role": role, "id": key,
                           "content": [{"type": "input_text" if role == "user" else "output_text", "text": body}]}
                if role == "assistant":
                    payload["phase"] = "final_answer"
                record = {"type": "response_item", "payload": payload}
            event, = normalize_codex_rollout_record({**record, "timestamp": tags.timestamp()},
                                                   host=host, session_name=name, session_id="same-session")
            stamped = await h.store.stamp_event_with_send_receipt(event)
            return await h.store.append_session_event(SEAT_B, stamped, identity=key, limit=100)

        if codex:
            def set_provider(conn):
                with conn:
                    conn.execute("UPDATE sessions SET provider='codex' WHERE host=? AND session_name=?", (host, name))
            await h.store.submit(set_provider)
            await h.sessions.refresh()
        paste = h.tmux.paste

        async def submit(destination, text, **kwargs):
            await paste(destination, text, **kwargs)
            await ingest("user", text, "input")

        monkeypatch.setattr(h.tmux, "paste", submit)
        args = await turn(h, SEAT_B, "first-turn")
        if codex:
            await ingest("control", {"type": "task_started", "turn_id": "first"}, "start")
        assert (await ledger.request("thread.append", args, OPERATOR))["state"] == "landed"
        if boundary == "new-turn":
            await ingest("control", {"type": "task_started", "turn_id": "next"}, "next")
        if boundary in ("error-peer", "error", "abort", "complete"):
            control = {"type": "turn_aborted" if boundary == "abort" else "task_complete", "turn_id": "first"}
            if boundary.startswith("error"):
                control["error"] = {"codex_error_info": "server_overloaded"}
            await ingest("control", control, "end")
        if boundary.endswith("peer"):
            peer = await ingest("user", f"[from {SENDER}] [tell:peer-one]\nAnother input", "peer")
            assert await h.store.read_feature(lambda c: tags.bound_event(c, peer)["event_kind"]) == "TELL"
        final = await ingest("assistant", "Final text", "final")
        await filing.tick()
        for rebuild in (False, True):
            if rebuild:
                await ledger.request("rebuild", {}, OPERATOR)
            replay = await ledger.request("thread.append", args, OPERATOR)
            replies = await timeline(h, args["thread_id"], kind="direct_reply")
            if boundary.endswith("final"):
                assert replay["reply"]["event_id"] == final
                assert [r["subject_id"] for r in replies] == [str(final)]
            else:
                assert "reply" not in replay
                assert not replies
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_merge_cannot_move_a_landed_append_before_first_filing(tmp_path, monkeypatch):
    async def journey(h):
        ledger, filing = await prepare(h)
        install_transcript(h, monkeypatch)
        x = await turn(h, SEAT_B, "original")
        y = await turn(h, SENDER, "survivor")
        identity, survivor = x["thread_id"], y["thread_id"]
        plan = await command(h, "merge.preview", identity, survivor_id=survivor)
        assert (await ledger.request("thread.append", x, OPERATOR))["state"] == "landed"
        final = await native_event(h, SEAT_B, "Only answer", "assistant", "answer")
        rejected = None
        try:
            await command(h, "merge", identity, survivor_id=survivor, request_id="merge-before-filing",
                          reason="Duplicate", expected_revision=plan["expected_revision"],
                          expected_survivor_revision=plan["expected_survivor_revision"])
        except ValueError as exc:
            rejected = str(exc)
        await filing.tick()
        replay = await ledger.request("thread.append", x, OPERATOR)
        assert replay.get("reply", {}).get("event_id") == final
        assert rejected == "thread_pending_reply"
        assert [r["subject_id"] for r in await timeline(h, identity, kind="direct_reply")] == [str(final)]
        assert not await timeline(h, survivor, kind="direct_message")
        assert not await timeline(h, survivor, kind="direct_reply")
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("landed", [False, True])
def test_merge_preview_distinguishes_reservation_from_input(tmp_path, monkeypatch, landed):
    import thread_public_append

    async def journey(h):
        ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        x = await turn(h, SEAT_B, "proposed")
        y = await turn(h, SENDER, "destination")
        identity, survivor = x["thread_id"], y["thread_id"]

        def reserve(conn):
            with conn:
                thread_public_append.reserve(conn, ledger, x, OPERATOR)

        await h.store.submit(reserve)
        if landed:
            assert (await ledger.request("thread.append", x, OPERATOR))["state"] == "landed"
            with pytest.raises(ValueError, match="thread_pending_reply"):
                await command(h, "merge.preview", identity, survivor_id=survivor)
        else:
            plan = await command(h, "merge.preview", identity, survivor_id=survivor)
            await command(h, "merge", identity, survivor_id=survivor, request_id="merge-before-delivery",
                          reason="Duplicate", expected_revision=plan["expected_revision"],
                          expected_survivor_revision=plan["expected_survivor_revision"])
            assert (await command(h, "show", identity))["merged_into"] == survivor
            assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)
