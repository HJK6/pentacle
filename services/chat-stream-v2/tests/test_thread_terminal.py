import pytest
import test_send_semantics
import thread_tags as tags
from codex_rollout_norm import normalize_codex_rollout_record
from store import Store
from test_assistant_composite_addressing import SEAT_B, _run
from test_thread_direct import OPERATOR, prepare
from test_thread_public_filing import turn
from test_thread_registry import timeline
from test_thread_overlap import restart

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize(
    "boundary",
    [
        "landed-final",
        "error",
        "aborted",
        "foreign-error",
        "unbound-error",
        "start-only",
        "peer",
        "new-start",
        "no-start",
        "other-transcript",
        "two-terminals",
        "late-terminal",
    ],
)
@pytest.mark.parametrize("composite", [False, True])
def test_followup_after_native_boundary(tmp_path, monkeypatch, boundary, composite):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "pair.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        host, name = SEAT_B.split(":", 1)

        def set_provider(conn):
            with conn:
                conn.execute("UPDATE sessions SET provider='codex' WHERE host=? AND session_name=?", (host, name))

        await h.store.submit(set_provider)
        await h.sessions.refresh()

        async def ingest(record, key):
            (event,) = normalize_codex_rollout_record(
                {**record, "timestamp": tags.timestamp()},
                host=host,
                session_name=name,
                session_id="unrelated-session"
                if key == "first-failure" and boundary == "other-transcript"
                else "same-session",
            )
            event = await h.store.stamp_event_with_send_receipt(event)
            return await h.store.append_session_event(SEAT_B, event, identity=key, limit=100)

        async def message(role, body, key):
            payload = {
                "type": "message",
                "role": role,
                "id": key,
                "content": [{"type": "input_text" if role == "user" else "output_text", "text": body}],
            }
            if role == "assistant":
                payload["phase"] = "final_answer"
            return await ingest({"type": "response_item", "payload": payload}, key)

        async def control(kind, key, **extra):
            return await ingest({"type": "event_msg", "payload": {"type": kind, **extra}}, key)

        paste = h.tmux.paste

        async def submit(destination, text, **kwargs):
            await paste(destination, text, **kwargs)
            key = "one" if h.inputs_at(SEAT_B) == 1 else "two"
            if key != "one" or boundary != "no-start":
                await control("task_started", "start-" + key, turn_id="native-" + key)
            await message("user", text, "input-" + key)

        monkeypatch.setattr(h.tmux, "paste", submit)
        a = await turn(h, SEAT_B, "client-request-a")
        b = {**a, "request_id": "client-request-b", "input": "Question two"}

        async def send(args):
            return await ledger.request("thread.append.v1" if composite else "thread.append", args, OPERATOR)

        if composite:
            assert (await send(a))["state"] == "admitted"
            assert (await send(b))["state"] == "admitted"
            await filing.tick()
            assert (await send(a))["state"] == "delivered"
        else:
            assert (await send(a))["state"] == "landed"
        first = None
        if boundary == "landed-final":
            first = await message("assistant", "First answer", "first-final")
            await control("task_complete", "first-complete", turn_id="native-one")
        elif boundary == "aborted":
            await control("turn_aborted", "first-abort", turn_id="native-one")
        elif boundary != "start-only":
            if boundary == "peer":
                await message("user", "[from synthetic:peer] [tell:peer-test]\nAnother input", "peer")
            if boundary == "new-start":
                await control("task_started", "interruption", turn_id="native-unrelated")
            if boundary == "two-terminals":
                await control("turn_aborted", "first-abort", turn_id="native-one")
            ids = (
                {}
                if boundary == "unbound-error"
                else {"turn_id": "foreign" if boundary == "foreign-error" else "native-one"}
            )
            await control("task_complete", "first-failure", error={"codex_error_info": "server_overloaded"}, **ids)
        if boundary == "late-terminal":
            import thread_composite

            async def offline(_ledger):
                pass

            with monkeypatch.context() as patch:
                patch.setattr(thread_composite, "dispatch", offline)
                await filing.tick()
            await control("turn_aborted", "late-abort", turn_id="native-one")
        else:
            await filing.tick()
        ledger, filing = await restart(h, ledger)
        if boundary in (
            "foreign-error",
            "unbound-error",
            "start-only",
            "peer",
            "new-start",
            "no-start",
            "other-transcript",
            "two-terminals",
            "late-terminal",
        ):
            if composite:
                await filing.tick()
                assert (await send(b))["state"] == "admitted"
            else:
                with pytest.raises(ValueError, match="pending"):
                    await send(b)
            assert h.inputs_at(SEAT_B) == 1
            assert "reply" not in await send(a)
            return
        if composite:
            await filing.tick()
            assert (await send(b))["state"] == "delivered"
        else:
            assert (await send(b))["state"] == "landed"
        final = await message("assistant", "Second answer", "second-final")
        await filing.tick()
        for action in ("reconnect", "rebuild"):
            if action == "rebuild":
                await ledger.request("rebuild", {}, OPERATOR)
            previous = await send(a)
            current = await send(b)
            if composite:
                assert previous["state"] == ("answered" if first else "failed_after_delivery")
                assert current["state"] == "answered"
                replies = await timeline(h, a["thread_id"], kind="publication")
                assert [r["request_id"] for r in replies] == [b["request_id"]] + (
                    [a["request_id"]] if first else []
                )
                assert h.inputs_at(SEAT_B) == 2
                continue
            assert previous.get("reply", {}).get("event_id") == first
            assert current.get("reply", {}).get("event_id") == final
            replies = await timeline(h, a["thread_id"], kind="direct_reply")
            assert sorted(r["subject_id"] for r in replies) == sorted(str(i) for i in (first, final) if i)
            assert h.inputs_at(SEAT_B) == 2

    _run(tmp_path, journey, front_desk=True)
