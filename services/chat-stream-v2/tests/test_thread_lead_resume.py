"""Operator sends after a change of lifecycle. The provider boundary is synthetic."""
import uuid

import pytest

import test_send_semantics
from store import Store
from store_usage import history_bind_identity_conn
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_spawn_resume import _write_transcript
from test_thread_direct import close_lead, install_transcript, native_event, prepare
from test_thread_overlap import restart
from test_thread_plus_manual import Pane, die, seat, send_and_answer, show
from test_thread_registry import command
from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def resume(client, machine, sid, native, key="resume-test"):
    _write_transcript(machine, session_id=native)
    result = await client.rpc("spawn", schema="SpawnRequestV2", request_id=key,
                              idempotency_key=key, resume_session_id=native,
                              spawn_profile="desktop_manual", **choice())
    assert result["type"] == "spawn.ok", result
    if result["state"] in ("starting", "queued"):
        result = await client.rpc("await_spawn", spawn_request_id=key)
    assert result["state"] == "ready" and result["stream_id"] == sid


@pytest.mark.parametrize("case", ["original", "successor", "same-name", "detached", "codex",
                                  "intervening", "wrong-receipt", "not-delivered",
                                  "matched-id", "conflicting-id"])
def test_resume_after_restart(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "resume.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        pane, machine = Pane(), _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane, machine=machine))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            first = await client.rpc(SPAWN, request_id="plus", **choice())
            tid, original = first["thread_id"], first["chat"]
            sid = original["stream_id"]
            assert "chat_resume" not in await show(client, tid)
            desk = seat(h, SEAT_A)
            install_transcript(h, monkeypatch)
            sent = await client.rpc("send", to_stream_id=sid, request_id="first",
                                    optimistic_id="first", text="Before restart")
            assert sent["submission_confirmed"] and h.inputs_at(sid) == 1
            await native_event(h, sid, "Prior answer", "assistant", "prior")
            await filing.tick()
            transferred = case not in {"original", "same-name", "detached"}
            codex = transferred and case != "successor"
            target = SEAT_B if transferred else sid
            host, name = target.split(":")
            if transferred:
                await close_lead(h, dict(stream_id=target, generation=h.gen[target]))
                new = await h.sessions.open(host, name, pane_status="pane_alive",
                                            provider="codex" if codex else "claude",
                                            claude_session_id=str(uuid.uuid4()))
                h.gen[target] = new["session_generation"]
                await command(h, "lead.set", tid, stream=target, caller=desk)
            if case == "detached":
                await command(h, "lead.clear", tid, caller=desk)
            await die(h, pane, original)
            if transferred:
                await close_lead(h, dict(stream_id=target, generation=h.gen[target]))
            prior = await h.store.fetch_session(host, name)
            previous = prior["session_generation"]
            ledger, filing = await restart(h, ledger)
            h.composite.thread_ledger = ledger
            h.server.handlers.update(ledger.wire_handlers())
            if codex:
                # Retained pre-upgrade Codex receipts name only the verified resume's new generation.
                if case == "intervening":
                    middle = await h.sessions.open(host, name, provider="codex", pane_status="pane_alive")
                    await close_lead(h, dict(stream_id=target, generation=middle["session_generation"]))
                generation = uuid.uuid4().hex
                opened = await h.sessions.open(host, name, provider="codex", pane_status="pane_alive",
                                               session_generation=generation)
                observed = str(uuid.uuid4())
                if case in {"matched-id", "conflicting-id"}:
                    retained = observed if case == "matched-id" else str(uuid.uuid4())

                    def remember(conn):
                        with conn:
                            history_bind_identity_conn(conn, host, name, previous,
                                                       native_session_id=retained, digest="test")
                            assert conn.execute("""SELECT native_session_id FROM v2_session_generation_history
                                WHERE host=? AND session_name=? AND generation=?""",
                                (host, name, previous)).fetchone()[0] == retained
                    await h.store.submit(remember)
                binding = {"generation": generation, "transcript": {"session_id": observed}}
                # Store.update_session fences the write with the exact session birth.
                bound = await h.store.update_session(host, name, expected_generation=opened["created_at"],
                                                     observer_binding=binding)
                assert bound and bound["observer_binding"] == binding
                await h.store.set_spawn_outcome(host, name, "failed" if case == "not-delivered" else "delivered",
                    request_id="prior-upgrade", delivery_receipt={
                        "resume_generation": previous if case == "wrong-receipt" else generation})
            elif case == "same-name":
                await h.sessions.open(host, name, provider="claude", pane_status="pane_alive",
                                      claude_session_id=str(uuid.uuid4()))
            else:
                await resume(client, machine, target, prior["claude_session_id"])
            current = await h.store.fetch_session(host, name)
            generation = current["session_generation"]
            assert generation != previous and current["status"] == "open"
            h.gen[target] = generation
            for _ in range(3):
                await filing.tick()
            after = await show(client, tid)
            if case != "original":
                assert "chat_resume" not in after
            if case == "conflicting-id":
                assert after["lead"] == dict(stream_id=target, generation=previous), "conflicting transcript inherited lead"
            if case not in {"original", "successor", "codex", "matched-id"}:
                assert not after.get("lead_qualifies") and not after.get("chat")
                # The operator keeps the thread, but nothing is typed into an unverified seat.
                assert not after.get("append_target") and after.get("append_protocol") == "composite_v2"
                assert h.inputs_at(target) == (0 if transferred else 1)
                return
            live = dict(stream_id=target, generation=generation)
            assert after["lead"] == live and after["lead_qualifies"], "resumed lead not current"
            if not transferred:
                assert after["chat"] == live
                assert after.get("chat_resume") == dict(
                    thread_id=tid, stream_id=sid, previous_generation=previous, generation=generation
                ), "missing verified chat resume"
                stale = await client.rpc("send", to_stream_id=sid, request_id="old-draft", optimistic_id="old-draft",
                                         text="Old draft", expected_chat=dict(thread_id=tid, generation=previous))
                assert stale.get("error_code") == "thread_chat_stale" and h.inputs_at(sid) == 1, stale
                args = dict(to_stream_id=sid, request_id="later", optimistic_id="later", text="After restart")
                for _ in range(2):
                    assert (await client.rpc("send", **args))["submission_confirmed"]
                assert h.inputs_at(sid) == 2
            else:
                assert "chat" not in after and after.get("append_protocol") == "composite_v2"
                assert (await show(client, tid, legacy=True))["append_target"] == live
                if case == "successor":
                    await send_and_answer(h, client, tid, live, filing,
                                          dict(thread_id=tid, request_id="followup", input="Next question"))
                assert h.inputs_at(sid) == 1
            await filing.tick()
            page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
            # Live Chat owns its bodies. Only a proven transfer exposes full text in this timeline.
            field = "text" if transferred else "opening_words"
            for kind, text in (("direct_message", "Before restart"), ("direct_reply", "Prior answer")):
                row, = [r for r in page["entries"] if r["subject_stream"] == sid
                        and r["subject_kind"] == kind and r.get(field) == text]
                assert not row["source_missing"]

    _run(tmp_path, journey, front_desk=True)
