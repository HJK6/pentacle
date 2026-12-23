"""Coverage labels use the real thread CLI and existing desk classification call."""

import asyncio
import json
import os
import sys

import pytest

from test_assistant_recovery_command import CHAT, OLD
from test_thread_post_wire import daemon, grant
from test_thread_registry import OPERATOR, command
from test_thread_status import input_source, public_thread, status_cli


async def desk_classify(h, desk, key, dispatch, inputs, *, error=None, extra=()):
    if not hasattr(h, "desk_token"):
        h.desk_token = await grant(h, (desk["stream_id"], desk["session_generation"]))
    token = h.desk_token
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": OLD,
           "AGENT_ORCH_STREAM_TOKEN": token, "AGENT_ORCH_WS_URL": h.url,
           "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", "assistant", "classify",
        "--request-id", key, "--composite-stream-id", CHAT, "--dispatch-id", dispatch,
        "--inputs-json", json.dumps(inputs), *extra, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 15)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == (1 if error else 0), (out, err)
    result = json.loads(out)
    assert result.get("error_code") == error
    return result


async def desk_input(h, key, words="Question"):
    await h.composite.accept_input({"message": words, "msg_id": key, "request_id": key},
                                   operator_principal="operator:fixture", desk_dispatch=False,
                                   operator_admission=lambda: "operator:fixture")
    async with asyncio.timeout(3):
        while True:
            route = await h.store.get_assistant_composite_route(stream_id=CHAT, input_identity=key)
            if route and route["routing_state"] == "resolved" and route["delivery_state"] == "landed":
                return route
            await asyncio.sleep(0.01)


async def enable(h):
    from store_lifecycle_authority import front_desk_spec
    from thread_filing import ThreadLedgerFiling

    h.store.lifecycle_front_desk = front_desk_spec(h.composite)
    await h.ledger.request("setting.set", {"name": "thread.filing.enabled", "value": "on"}, OPERATOR)
    filing = ThreadLedgerFiling(h.ledger)
    await filing.tick()
    await h.ledger.request("setting.set", {"name": "thread.status.enforcement.enabled", "value": "on"}, OPERATOR)
    return filing


@pytest.mark.asyncio
async def test_mark_only_query_never_creates_status_fact(tmp_path):
    async with daemon(tmp_path) as h:
        await public_thread(h)
        await enable(h)
        source = await input_source(h, "question", "How does it work?")
        before = await status_cli(h, "status")
        assert len(before["pending"]) == 1 and before["pending"][0]["missing_action"] == "classify"
        saved = await status_cli(h, "update", "--key", "question-mark",
                                 changes=[{"kind": "mark", "source": source, "classification": "query"}])
        assert saved["changed"] == 0 and saved["first_sequence"] is None
        after = await status_cli(h, "status")
        assert after["events"] == before["events"] == []
        assert after["freshness"] == before["freshness"]
        assert after["pending"] == []
        replay = await status_cli(h, "update", "--key", "question-mark",
                                  changes=[{"kind": "mark", "source": source, "classification": "query"}])
        assert replay["changed"] == 0
        assert (await command(h, "status", h.thread)).get("pending") is None


@pytest.mark.asyncio
async def test_desk_labels_inside_existing_classification_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        other = (await command(h, "open", caller=desk, title="Other thread"))["thread_id"]
        route = await desk_input(h, "input")
        inputs = {"input": {"tags": ["thread:" + h.thread, "thread:" + other],
                            "status_by_thread": {h.thread: "decision", other: "query"}}}
        result = await desk_classify(h, desk, "classify-input", route["dispatch_id"], inputs)
        assert result["type"] == "assistant.classify.ok"
        mine = await status_cli(h, "status")
        item, = mine["pending"]
        assert item["classification"] == "decision" and item["missing_action"] == "save_decision"
        assert item["source"]["subject_id"] == "input"
        theirs = await command(h, "status", other, caller=desk)
        assert theirs["pending"] == []
        assert "pending" not in await command(h, "status", h.thread)
        source = {key: item["source"][key] for key in ("subject_kind", "subject_stream", "subject_id")}
        await status_cli(h, "update", "--key", "correct-query",
                         changes=[{"kind": "mark", "source": source, "classification": "query"}])
        assert (await status_cli(h, "status"))["pending"] == []
        replay = await desk_classify(h, desk, "classify-input", route["dispatch_id"], inputs)
        assert replay["status"] == "replayed"
        assert (await status_cli(h, "status"))["pending"] == []


@pytest.mark.asyncio
async def test_fact_labels_activation_boundary_and_mark_conflict(tmp_path):
    from test_thread_status import update, read
    from test_thread_lead_moves import auth
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        await public_thread(h)
        old = await input_source(h, "old", "Before activation")
        await enable(h)
        assert (await read(h, caller=auth(h.source)))["pending"] == []
        with pytest.raises(ValueError, match="thread_status_source_unavailable"):
            await update(h, "old-mark", [{"kind": "mark", "source": old, "classification": "query"}])
        current = await input_source(h, "mixed")
        await update(h, "start", [
            {"kind": "objective", "text": "Goal", "source": current},
            {"kind": "decision", "choice": "Choice", "source": current},
        ])
        state = await read(h, caller=auth(h.source))
        assert state["pending"] == []
        assert state["current"]["objective"]["text"] == "Goal"
        assert state["current"]["decisions"][0]["choice"] == "Choice"
        with pytest.raises(ValueError, match="thread_status_mark_conflict"):
            await update(h, "erase", [{"kind": "mark", "source": current, "classification": "query"}])
        later = await input_source(h, "informational")
        await update(h, "progress", [{"kind": "progress", "outcome": "Reviewed", "source": later}])
        item, = (await read(h, caller=auth(h.source)))["pending"]
        assert item["source"]["subject_id"] == "informational" and item["classification"] is None
        await update(h, "query", [{"kind": "mark", "source": later, "classification": "query"}])
        assert (await read(h, caller=auth(h.source)))["pending"] == []
        await tag(h, "mixed", h.thread, "remove")
        assert (await read(h, caller=auth(h.source)))["pending"] == []
        await tag(h, "mixed", h.thread)
        assert (await read(h, caller=auth(h.source)))["pending"] == []
        await h.ledger.request("setting.set", {"name": "thread.status.enforcement.enabled", "value": "off"}, OPERATOR)
        another = await input_source(h, "disabled")
        with pytest.raises(ValueError, match="thread_status_enforcement_disabled"):
            await update(h, "disabled-mark", [{"kind": "mark", "source": another, "classification": "query"}])
        assert "pending" not in await read(h, caller=auth(h.source))
        await enable(h)
        assert (await read(h, caller=auth(h.source)))["pending"] == []


@pytest.mark.asyncio
async def test_invalid_desk_hints_are_atomic_and_non_desk_cannot_set_them(tmp_path, monkeypatch):
    from test_thread_registry import timeline

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        route = await desk_input(h, "message")
        for hints in ({"thr-" + "0" * 32: "query"}, {h.thread: "unknown"}, {h.thread: []}):
            result = await desk_classify(h, desk, "key", route["dispatch_id"], {
                "message": {"tags": ["thread:" + h.thread], "status_by_thread": hints}
            }, error="assistant_classify_tags_invalid")
            assert result["type"] == "assistant.classify.error"
            assert not [row for row in await timeline(h, h.thread) if row["subject_id"] == "message"]
        inputs = {"message": {"tags": ["thread:" + h.thread], "status_by_thread": {h.thread: "query"}}}
        with pytest.raises(ValueError, match="assistant_classify_provenance_unverified"):
            await h.ledger.record_assistant_classification(
                stream_id=CHAT, dispatch_id=route["dispatch_id"], request_id="key",
                inputs=inputs, actor_stream_id=h.source[0], actor_generation=h.source[1])
        accepted = await desk_classify(h, desk, "key", route["dispatch_id"], inputs)
        assert accepted["type"] == "assistant.classify.ok"
        assert (await status_cli(h, "status"))["pending"] == []
        changed = {"message": {"tags": ["thread:" + h.thread], "status_by_thread": {h.thread: "objective"}}}
        await desk_classify(h, desk, "key", route["dispatch_id"], changed, error="assistant_classify_conflict")
        correction = await desk_classify(h, desk, "key", route["dispatch_id"], changed,
                                           extra=("--correct", "--expected-revision", "1"))
        assert correction["status"] == "corrected"
        item, = (await status_cli(h, "status"))["pending"]
        assert item["classification"] == "objective" and item["missing_action"] == "save_objective"


@pytest.mark.usefixtures("virtual_submission_clock")
def test_verified_approved_design_and_done_report_share_pending_list(tmp_path, monkeypatch):
    from contextlib import closing
    from notify import NotificationStore
    from ledger import Ledger
    from test_assistant_composite_addressing import SEAT_B, SENDER, _run
    from test_thread_direct import install_transcript, native_event, prepare
    from test_thread_record import enable as append_enabled, opened
    import test_thread_milestones as milestone
    import thread_tags

    async def journey(h):
        await prepare(h)
        identity = await opened(h, "Design work")
        await append_enabled(h)
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        await command(h, "lead.set", identity, stream=SEAT_B)
        await enable(h)
        lead = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            monkeypatch.setattr(milestone, "STAMP", thread_tags.timestamp())
            await milestone.seed_design(h, db, identity, qid="approved",
                                        answer={**milestone.DIRECT, "selections": ["approve"]})
            await milestone.seed_design(h, db, identity, qid="feedback",
                                        answer={**milestone.DIRECT, "custom_text": "Revise"})
            h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
            report = dict(type="report", from_stream_id=SENDER, report_id="finished-work",
                          msg_id=0, status="done", summary="Fixture work finished", findings=[],
                          no_findings=True, reason="fixture", next_action="continue", _auth_context=h.peer())
            assert (await h.server._on_report(report))["durability_ack"]
            await h.ledger.request("tag.add", {"subject": "report:finished-work", "stream": SENDER,
                                               "tag": "thread:" + identity}, OPERATOR)
            state = await command(h, "status", identity, caller=lead)
            assert {item["source"]["subject_id"] for item in state["pending"]} == {"approved", "finished-work"}
            h.source = SEAT_B, h.gen[SEAT_B]
            install_transcript(h, monkeypatch)
            h.sessions.apply_live(SEAT_B, working=True)
            peer = await h.server._on_tell({"to_stream_id": SEAT_B, "tell_id": "peer-followup", "text": "Please continue the work", "_auth_context": h.peer()})
            assert peer["submission_confirmed"]
            await native_event(h, SEAT_B, "Finished review", "assistant", "work-event-final")
            await finish_turn(h)
            notice, = await notice_rows(h)
            assert {item["source"]["subject_id"] for item in json.loads(notice["metadata"])["items"]} == {"approved", "finished-work"}
            changes = [{"kind": "mark", "classification": "query", "source": {
                field: item["source"][field] for field in ("subject_kind", "subject_stream", "subject_id")
            }} for item in state["pending"]]
            result = await command(h, "update", identity, caller=lead, key="reviewed-work", changes=changes)
            assert result["changed"] == 0
            assert (await command(h, "status", identity, caller=lead))["pending"] == []

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_eligible_lead_retires_queued_legacy_card_but_preserves_title(tmp_path):
    from ledger import NUDGE_CARD_TEXT, NUDGE_TITLE_TEXT, NudgeJob
    from outbound_notices import OutboundNoticeQueue
    from unittest.mock import AsyncMock

    async with daemon(tmp_path) as h:
        await public_thread(h)
        queue = OutboundNoticeQueue(h.store, h.server.comms)
        queue.thread_ledger = h.ledger
        job = NudgeJob(h.server.sessions, h.server.comms, h.store, outbound=queue)
        seat = {"stream_id": h.source[0], "session_generation": h.source[1],
                "status": "open", "pane_status": "pane_alive", "online": True,
                "provider": "claude", "working": False, "title": ""}
        job.sessions = type("SessionFixture", (), {"get": lambda self, sid: seat})()
        job._known_capture = lambda row: True
        job._has_activity_floor = lambda row, now: True
        job._passes_user_turn_grace = AsyncMock(return_value=True)
        for kind, body in (("status_card", NUDGE_CARD_TEXT), ("status_card_combined", NUDGE_TITLE_TEXT + "\n" + NUDGE_CARD_TEXT)):
            await queue.enqueue(kind=kind, dedupe_key=kind, tell_id=kind, recipient_stream_id=h.source[0], body=body)
        await enable(h)
        for kind in ("status_card", "status_card_combined"):
            assert not await queue.deliver_now(kind)
        rows = await h.store.submit(lambda conn: [dict(row) for row in conn.execute(
            "SELECT kind,body,terminal_at FROM v2_outbound_notices WHERE recipient_stream_id=?", (h.source[0],))])
        assert all(row["terminal_at"] for row in rows if row["kind"].startswith("status_card"))
        title, = [row for row in rows if NUDGE_TITLE_TEXT in row["body"] and NUDGE_CARD_TEXT not in row["body"]]
        assert not title["terminal_at"]


async def notice_rows(h):
    return await h.store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind='thread_status_reminder' ORDER BY created_at")])


async def provider_event(h, kind, key, *, provider="codex", stream=None, subtype=None, transcript="transcript-fixture", timestamp=None, **extra):
    import thread_tags as tags
    stream = stream or h.source[0]
    raw = {"source_session_identity": transcript,
           "transport": "codex-rollout" if provider == "codex" else "claude-jsonl"}
    if kind == "ASSIST_TEXT":
        raw.update({"phase": "final_answer"} if provider == "codex" else {"stop_reason": "end_turn"})
    if subtype:
        raw["subtype"] = subtype
    raw.update(extra)
    return await h.store.append_session_event(stream, {"stream_id": stream, "provider": provider,
        "kind": kind, "timestamp": timestamp or tags.timestamp(), "raw": raw, "text": key}, identity=key, limit=500)


async def finish_turn(h):
    stream = h.source[0]
    h.server.sessions.apply_live(stream, working=False)
    tasks = getattr(h.server, "_thread_status_turns", {})
    if stream in tasks:
        await tasks[stream]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex", "claude", "codex-typed"])
async def test_real_final_claims_two_misses_once_and_resolution_stops_delivery(tmp_path, provider):
    from test_thread_status import update
    from outbound_notices import OutboundNoticeQueue

    async with daemon(tmp_path) as h:
        await public_thread(h)
        await enable(h)
        first = await input_source(h, "miss-one")
        second = await input_source(h, "miss-two")
        h.server.sessions.apply_live(h.source[0], working=True)
        if provider == "codex-typed":
            await provider_event(h, "SYSTEM", "turn started", subtype="provider-turn-control", native_turn_state="task_started", turn_id="typed")
        actual_provider = "codex" if provider == "codex-typed" else provider
        await provider_event(h, "USER", "real human turn", provider=actual_provider)
        await provider_event(h, "ASSIST_TEXT", "final text", provider=actual_provider)
        if provider == "codex-typed":
            await provider_event(h, "SYSTEM", "turn completed", subtype="provider-turn-control", native_turn_state="task_complete", turn_id="typed")
        await finish_turn(h)
        row, = await notice_rows(h)
        assert row["recipient_stream_id"] == h.source[0]
        assert {item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]} == {"miss-one", "miss-two"}
        h.server.sessions.apply_live(h.source[0], working=True)
        await finish_turn(h)
        assert await notice_rows(h) == [row]
        await update(h, "resolved", [{"kind": "mark", "source": first, "classification": "query"},
                                     {"kind": "mark", "source": second, "classification": "query"}])
        queue = OutboundNoticeQueue(h.store, h.server.comms)
        queue.thread_ledger = h.ledger
        assert not await queue.deliver_now(row["notice_id"])
        settled, = await notice_rows(h)
        assert settled["terminal_reason"] == "thread_status_reminder_stale"
        assert not await h.store.get_tell_delivery(row["tell_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["overlap", "interrupt", "wrong-transcript", "idle", "reminder"])
async def test_ambiguous_turn_and_internal_notice_do_not_claim_coverage(tmp_path, boundary):
    async with daemon(tmp_path) as h:
        await public_thread(h)
        await enable(h)
        await input_source(h, "miss")
        h.server.sessions.apply_live(h.source[0], working=True)
        if boundary != "idle":
            await provider_event(h, "USER", "[pentacle-notice:thread_status_reminder:old]\nPlease mark" if boundary == "reminder" else "actual input")
        if boundary == "overlap":
            await provider_event(h, "USER", "another input")
        if boundary == "interrupt":
            await provider_event(h, "SYSTEM", "interrupted", subtype="provider-turn-control")
        if boundary != "idle":
            await provider_event(h, "ASSIST_TEXT", "final", transcript="different" if boundary == "wrong-transcript" else "transcript-fixture")
        await finish_turn(h)
        assert await notice_rows(h) == []


@pytest.mark.asyncio
async def test_delegated_ack_is_not_final_and_final_replay_does_not_claim_twice(tmp_path, monkeypatch):
    from test_thread_reply_wire import cli
    from test_thread_replies import DELIVERY, ENFORCE, MODE, notices, setting

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        h.desk = desk["stream_id"], desk["session_generation"]
        h.desk_token = await grant(h, h.desk)
        await h.store.put("assistant.strict_publication.enabled", "on")
        for name, value in [("thread.tags.required", "on"), (ENFORCE, "on"), (MODE, "reply"), (DELIVERY, "on")]:
            await setting(h, name, value)
        route = await desk_input(h, "first")
        view = await cli(h, f"agent-orch assistant pending-replies --composite-stream-id {CHAT} --dispatch-id {route['dispatch_id']}")
        result = await cli(h, view["classify_command"], stdin={"first": {"tags": ["thread:" + h.thread]}})
        assert result["delegated"]
        copy, = await notices(h, "thread_delivery")
        ack, final = [line for line in copy["body"].splitlines() if line.startswith("agent-orch thread-ledger thread reply")]
        await cli(h, ack.replace("<text>", "Working"), lead=True)
        assert await notice_rows(h) == []
        await cli(h, final.replace("<text>", "Answer"), lead=True)
        row, = await notice_rows(h)
        assert [item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]] == ["first"]
        await cli(h, final.replace("<text>", "Answer"), lead=True)
        assert await notice_rows(h) == [row]


@pytest.mark.usefixtures("virtual_submission_clock")
def test_assigned_final_claim_and_uncertain_delivery_recovery(tmp_path, monkeypatch):
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_B, _run
    from test_thread_answer import ANSWER, answer, bind, rpc, save, seat
    from test_thread_direct import prepare
    from test_thread_record import enable as append_enabled, opened
    from test_outbound_notices import _DelayedUserProof

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await append_enabled(h)
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        sequence = await bind(h, identity)
        await enable(h)
        saved = await save(h, identity, "voice-fixture", "Exact assigned question")
        result = await rpc(h, ANSWER, seat(h), request_id="final", **answer(saved, sequence))
        assert result["state"] == "answered"
        row, = await notice_rows(h)
        assert row["recipient_stream_id"] == SEAT_B
        assert json.loads(row["metadata"])["items"][0]["source"]["subject_id"] == "voice-fixture"
        assert (await rpc(h, ANSWER, seat(h), request_id="replay", **answer(saved, sequence)))["duplicate"]
        assert await notice_rows(h) == [row]
        proof = h.comms.submission_proof = _DelayedUserProof()
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_ledger = h.ledger
        assert not await queue.deliver_now(row["notice_id"])
        assert h.inputs_at(SEAT_B) == 1
        assert await h.store.get_tell_delivery(row["tell_id"])
        # A new queue owner after a crash reads the old proof, even if the switch
        # has subsequently been disabled. It cannot paste a second time.
        await h.ledger.request("setting.set", {"name": "thread.status.enforcement.enabled", "value": "off"}, OPERATOR)
        proof.landed = True
        restarted = OutboundNoticeQueue(h.store, h.comms)
        restarted.thread_ledger = h.ledger
        assert await restarted.deliver_now(row["notice_id"])
        assert h.inputs_at(SEAT_B) == 1
        assert (await notice_rows(h))[0]["delivered_at"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_registered_native_chat_uses_distinct_receipts_and_proven_current_final(tmp_path, monkeypatch):
    from pathlib import Path
    from spawnctl import SpawnCtl
    import launch
    from smoke.test_connection_logging_socket import _connection
    from test_advisor_rule_forward import operator
    from test_assistant_composite_addressing import _run
    from test_spawn_idempotency_key_honoring import _native_machine
    from test_thread_direct import install_transcript, native_event, prepare
    from test_thread_plus_manual import Pane
    from test_thread_record import enable as append_enabled
    from test_thread_spawn import SPAWN, choice
    from test_thread_start import clients

    async def journey(h):
        ledger, filing = await prepare(h)
        machine = _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=machine))
        async with clients(h, tmp_path) as ((_, desktop), (_, phone)), operator(h, phone) as client:
            await append_enabled(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            filing = await enable(h)
            opened = await client.rpc(SPAWN, request_id="enforcement-plus", **choice())
            assert opened["type"] == SPAWN + ".ok", opened
            identity, binding = opened["thread_id"], opened["chat"]
            sid = binding["stream_id"]
            h.source = sid, binding["generation"]
            install_transcript(h, monkeypatch)
            token = Path(launch.stream_token_file_for(machine, sid.split(":", 1)[1])).read_text()
            lead_auth = {"from_stream_id": sid, "stream_token": token}
            async with _connection(h.server) as lead:
                await lead.hello(client="agent-orch", subscribe={"snapshot": False, "mode": "rpc"}, **lead_auth)
                for key, marked in (("first", True), ("second", False)):
                    h.sessions.apply_live(sid, working=True)
                    result = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key, text="Identical question")
                    assert result["submission_confirmed"]
                    if marked:
                        alias = await client.rpc("send", to_stream_id=sid, request_id="first-alias", optimistic_id=key, text="Identical question")
                        assert alias["submission_confirmed"] and alias["coalesced"]
                    await filing.tick()
                    state = await lead.rpc("thread_ledger.thread.status", thread_id=identity, **lead_auth)
                    item, = state["pending"]
                    assert item["source"]["subject_id"] == key
                    if marked:
                        source = {field: item["source"][field] for field in ("subject_kind", "subject_stream", "subject_id")}
                        reply = await lead.rpc("thread_ledger.thread.update", thread_id=identity, key="mark-query",
                            changes=[{"kind": "mark", "source": source, "classification": "query"}], **lead_auth)
                        assert reply["changed"] == 0
                    await native_event(h, sid, "Final response", "assistant", "final-" + key)
                    await finish_turn(h)
                    # A native final can only claim its filed, proven members.
                    await filing.tick()
                    assert len(await notice_rows(h)) == int(not marked)
                row, = await notice_rows(h)
                item, = json.loads(row["metadata"])["items"]
                assert item["source"]["subject_id"] == "second"
                assert item["source"]["subject_stream"] == sid
                assert h.inputs_at(sid) == 2

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_unowned_pending_appears_only_in_an_existing_desk_digest(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        await input_source(h, "unowned-message", "Do not copy these words into the digest")
        await command(h, "lead.clear", h.thread)
        digest = h.composite.front_desk_digest
        digest.thread_ledger = h.ledger
        digest.mode = "on"
        await digest.tick(now=time.time()+3601)
        assert not await h.store.submit(lambda conn: conn.execute("SELECT 1 FROM v2_outbound_notices WHERE kind='lane_digest'").fetchone())
        result = await digest.ingress(target_stream_id=OLD, body="Existing routine report",
                                       msg={"tell_id": "routine-context"}, verb="tell")
        assert result["delivery_status"] == "persisted"
        await digest.tick(now=time.time()+3601)
        body, = await h.store.submit(lambda conn: [row[0] for row in conn.execute("SELECT body FROM v2_outbound_notices WHERE kind='lane_digest'")])
        assert "Existing routine report" in body and "unowned-message" in body and h.thread in body
        assert "Do not copy these words into the digest" not in body


@pytest.mark.asyncio
async def test_late_filing_waits_and_claim_survives_lead_replacement(tmp_path):
    from test_thread_lead_moves import seat, auth
    from outbound_notices import OutboundNoticeQueue
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        await public_thread(h)
        # An admitted message before the activation cannot enter through late tagging.
        await desk_input(h, "old-admission")
        await enable(h)
        await tag(h, "old-admission", h.thread)
        h.server.sessions.apply_live(h.source[0], working=True)
        await provider_event(h, "USER", "first genuine input")
        await input_source(h, "late-filing")
        await provider_event(h, "ASSIST_TEXT", "first genuine final")
        await finish_turn(h)
        assert await notice_rows(h) == []
        h.server.sessions.apply_live(h.source[0], working=True)
        await provider_event(h, "USER", "next actual input")
        await provider_event(h, "ASSIST_TEXT", "next actual final")
        await finish_turn(h)
        row, = await notice_rows(h)
        assert [item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]] == ["late-filing"]
        old = h.source
        h.source = await seat(h, "replacement")
        await command(h, "lead.set", h.thread, stream=h.source[0])
        for stream, generation in (old,):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await command(h, "status", h.thread, caller=auth((stream, generation)))
        queue = OutboundNoticeQueue(h.store, h.server.comms)
        queue.thread_ledger = h.ledger
        assert not await queue.deliver_now(row["notice_id"])
        moved, = await notice_rows(h)
        assert moved["notice_id"] == row["notice_id"]
        assert moved["recipient_stream_id"] == h.source[0]
        assert json.loads(moved["metadata"])["lead_generation"] == h.source[1]
        h.server.sessions.apply_live(h.source[0], working=True)
        await provider_event(h, "USER", "successor turn")
        await provider_event(h, "ASSIST_TEXT", "successor final")
        await finish_turn(h)
        assert len(await notice_rows(h)) == 1
        assert [(item["source"]["subject_id"]) for item in
                (await command(h, "status", h.thread, caller=auth(h.source)))["pending"]] == ["late-filing"]


@pytest.mark.asyncio
async def test_switch_off_suppresses_unsent_claim_and_idle_glitch_does_not_wake(tmp_path):
    from outbound_notices import OutboundNoticeQueue

    async with daemon(tmp_path) as h:
        await public_thread(h)
        await enable(h)
        await input_source(h, "pending-input")
        await provider_event(h, "USER", "old input")
        await provider_event(h, "ASSIST_TEXT", "old final")
        h.server.sessions.apply_live(h.source[0], working=True)
        await finish_turn(h)
        assert await notice_rows(h) == []
        h.server.sessions.apply_live(h.source[0], working=True)
        await provider_event(h, "USER", "new input")
        await provider_event(h, "ASSIST_TEXT", "new final")
        await finish_turn(h)
        row, = await notice_rows(h)
        await h.ledger.request("setting.set", {"name": "thread.status.enforcement.enabled", "value": "off"}, OPERATOR)
        queue = OutboundNoticeQueue(h.store, h.server.comms)
        queue.thread_ledger = h.ledger
        assert not await queue.deliver_now(row["notice_id"])
        assert (await notice_rows(h))[0]["terminal_reason"] == "thread_status_reminder_disabled"
        assert not await h.store.get_tell_delivery(row["tell_id"])


@pytest.mark.asyncio
async def test_status_card_exemption_applies_before_combining_and_cap(tmp_path):
    from ledger import NUDGE_CARD_TEXT, NUDGE_TITLE_TEXT, NudgeConfig, NudgeJob
    from outbound_notices import OutboundNoticeQueue
    from unittest.mock import AsyncMock
    import time

    async with daemon(tmp_path) as h:
        await public_thread(h)
        await enable(h)
        queue = OutboundNoticeQueue(h.store, h.server.comms)
        queue.thread_ledger = h.ledger
        comms = type("CommsFixture", (), {"tell": AsyncMock(return_value={})})()
        job = NudgeJob(h.server.sessions, comms, h.store, NudgeConfig(max_per_pass=1, compact_enabled=False), outbound=queue)
        stamp = time.time() - 1
        common = {"status": "open", "pane_status": "pane_alive", "provider": "codex", "working": False,
                  "operator_activity_at": stamp, "genuine_activity_at": stamp, "local_mirror": True, "title": "Titled"}
        lead = common | {"stream_id": h.source[0], "session_generation": h.source[1],
                         "operator_activity_generation": h.source[1], "mirror_generation": h.source[1]}
        ordinary = common | {"stream_id": "zz:ordinary", "session_generation": "ordinary-generation",
                             "operator_activity_generation": "ordinary-generation", "mirror_generation": "ordinary-generation"}
        job.sessions = type("SessionFixture", (), {"get": lambda self, sid: lead if sid == lead["stream_id"] else ordinary,
                                                     "list_open": lambda self: [lead, ordinary]})()
        job._passes_user_turn_grace = AsyncMock(return_value=True)
        queue.deliver_now = AsyncMock(return_value=True)
        result = await job.run_pass()
        assert result.attempted == 1
        rows = await h.store.submit(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM v2_outbound_notices WHERE kind='status_card'")])
        assert len(rows) == 1 and rows[0]["recipient_stream_id"] == ordinary["stream_id"] and NUDGE_CARD_TEXT in rows[0]["body"]
        lead["title"] = ""
        await job.run_pass()
        comms.tell.assert_awaited_once()
        assert comms.tell.call_args.args[0]["message"] == NUDGE_TITLE_TEXT


@pytest.mark.usefixtures("virtual_submission_clock")
def test_copy_requires_exact_delivery_proof_before_native_final(tmp_path, monkeypatch):
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_direct import install_transcript, native_event, prepare
    from test_thread_record import enable as append_enabled, opened
    from test_thread_registry import tag
    from unittest.mock import AsyncMock

    async def journey(h):
        ledger, _ = await prepare(h)
        h.composite.thread_ledger = ledger
        h.composite.sessions = h.sessions
        h.composite.dispatch = AsyncMock(return_value={"delivery": "landed"})
        identity = await opened(h)
        await append_enabled(h)
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        await command(h, "lead.set", identity, stream=SEAT_B)
        await enable(h)
        h.source = SEAT_B, h.gen[SEAT_B]
        await h.ledger.request("setting.set", {"name": "thread.delivery.lead.mode", "value": "on"}, OPERATOR)
        await h.composite.accept_input({"message": "Original message through the desk", "msg_id": "copy-input", "request_id": "copy-input"},
                                      operator_principal="operator:fixture", desk_dispatch=False, operator_admission=lambda: "operator:fixture")
        async with asyncio.timeout(3):
            while True:
                route = await h.store.get_assistant_composite_route(stream_id=h.composite.config.stream_id, input_identity="copy-input")
                if route and route["delivery_state"] == "landed":
                    break
                await asyncio.sleep(.01)
        await tag(h, "copy-input", identity)
        copy, = await h.store.submit(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM v2_outbound_notices WHERE kind='thread_delivery'")])
        await h.composite.publish({"request_id": "publish:" + route["dispatch_id"], "composite_stream_id": h.composite.config.stream_id,
            "dispatch_id": route["dispatch_id"], "reply_to_message_id": "copy-input", "publish_kind": "prose",
            "response_state": "final", "message": "Desk answered", "tags": ["thread:" + identity],
            "_auth_context": h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])}, actor_stream_id=SEAT_A)
        h.sessions.apply_live(SEAT_B, working=True)
        await native_event(h, SEAT_B, copy["body"], "user", "forged-copy-without-receipt")
        await native_event(h, SEAT_B, "Final", "assistant", "unproved-final")
        await finish_turn(h)
        assert await notice_rows(h) == []
        install_transcript(h, monkeypatch)
        h.sessions.apply_live(SEAT_B, working=True)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_ledger = ledger
        assert await queue.deliver_now(copy["notice_id"])
        await native_event(h, SEAT_B, "Real final", "assistant", "proved-final")
        await finish_turn(h)
        row, = await notice_rows(h)
        assert json.loads(row["metadata"])["items"][0]["source"]["subject_id"] == "copy-input"
        assert row["recipient_stream_id"] == SEAT_B

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_quiet_week_correct_query_never_wakes_with_an_old_pending_source(tmp_path):
    from datetime import datetime, timedelta, timezone
    from test_thread_lead_moves import seat, auth
    import thread_tags as tags

    async with daemon(tmp_path) as h:
        await public_thread(h)
        now = datetime.now(timezone.utc)
        old = tags.timestamp(now - timedelta(days=7))
        h.source = await seat(h, "quiet-seat", created_at=tags.timestamp(now - timedelta(days=8)))
        await command(h, "lead.set", h.thread, stream=h.source[0])
        await provider_event(h, "USER", "week-old input", timestamp=old)
        await provider_event(h, "ASSIST_TEXT", "week-old final", timestamp=old)
        await enable(h)
        await input_source(h, "older-unresolved")
        current = await input_source(h, "correct-query")
        await command(h, "update", h.thread, caller=auth(h.source), key="query", changes=[
            {"kind": "mark", "classification": "query", "source": current}])
        h.server.sessions.apply_live(h.source[0], working=True)
        await provider_event(h, "USER", "first genuine input after gap")
        await provider_event(h, "ASSIST_TEXT", "correct answer")
        await finish_turn(h)
        assert not await notice_rows(h)
        state = await command(h, "status", h.thread, caller=auth(h.source))
        assert [item["source"]["subject_id"] for item in state["pending"]] == ["older-unresolved"]


@pytest.mark.usefixtures("virtual_submission_clock")
def test_two_assigned_finals_in_same_native_turn_combine_before_dispatch(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SEAT_B, _run
    from test_thread_answer import ANSWER, answer, bind, rpc, save, seat
    from test_thread_direct import prepare
    from test_thread_record import enable as append_enabled, opened
    from outbound_notices import OutboundNoticeQueue

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await append_enabled(h)
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        sequence = await bind(h, identity)
        await enable(h)
        first = await save(h, identity, "one")
        second = await save(h, identity, "two")
        h.source = SEAT_B, h.gen[SEAT_B]
        h.sessions.apply_live(SEAT_B, working=True)
        await provider_event(h, "USER", "real turn")
        await rpc(h, ANSWER, seat(h), request_id="final-one", **answer(first, sequence))
        initial, = await notice_rows(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_ledger = h.ledger
        assert not await queue.deliver_now(initial["notice_id"])
        assert not h.inputs_at(SEAT_B)
        await rpc(h, ANSWER, seat(h), request_id="final-two", **answer(second, sequence))
        await provider_event(h, "ASSIST_TEXT", "real final")
        await finish_turn(h)
        row, = await notice_rows(h)
        assert row["notice_id"] == initial["notice_id"]
        assert {item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]} == {"one", "two"}

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_queued_combined_card_rechecks_custody_at_input_reservation(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from ledger import NUDGE_CARD_TEXT, NUDGE_TITLE_TEXT, NudgeJob
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_B, _run
    from test_thread_direct import prepare
    from test_thread_record import enable as append_enabled, opened

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await append_enabled(h)
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        await enable(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_ledger = h.ledger
        job = NudgeJob(h.sessions, h.comms, h.store, outbound=queue)
        job._known_capture = lambda row: True
        job._has_activity_floor = lambda row, now: True
        job._passes_user_turn_grace = AsyncMock(return_value=True)
        await queue.enqueue(kind="status_card_combined", dedupe_key="old-card", tell_id="old-card",
                            recipient_stream_id=SEAT_B, body=NUDGE_TITLE_TEXT + "\n" + NUDGE_CARD_TEXT)
        original = h.comms._prepare_answer_input

        async def move_then_prepare(*args):
            await command(h, "lead.set", identity, stream=SEAT_B)
            await original(*args)

        monkeypatch.setattr(h.comms, "_prepare_answer_input", move_then_prepare)
        assert not await queue.deliver_now("old-card")
        assert not h.inputs_at(SEAT_B)
        assert not await h.store.get_tell_delivery("old-card")
        rows = await h.store.submit(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM v2_outbound_notices ORDER BY created_at")])
        assert len(rows) == 2 and rows[0]["terminal_reason"] == "thread_status_card_exempt"
        assert NUDGE_TITLE_TEXT in rows[1]["body"] and NUDGE_CARD_TEXT not in rows[1]["body"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_deferred_classification_preserves_verified_hint_and_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        route = await desk_input(h, "deferred")
        inputs = {"deferred": {"tags": ["thread:" + h.thread], "status_by_thread": {h.thread: "objective"}}}
        h.ledger.available = False
        result = await desk_classify(h, desk, "deferred-pass", route["dispatch_id"], inputs)
        assert result["status"] == "committed"
        h.ledger.available = True
        await h.ledger.reconcile_deferred_tag_filing(stream_id=CHAT)
        pending, = (await status_cli(h, "status"))["pending"]
        assert pending["classification"] == "objective" and pending["source"]["subject_id"] == "deferred"
        replay = await desk_classify(h, desk, "deferred-pass", route["dispatch_id"], inputs)
        assert replay["status"] == "replayed"
        assert (await status_cli(h, "status"))["pending"] == [pending]


@pytest.mark.asyncio
async def test_pending_is_bounded_and_first_page_only(tmp_path):
    from test_thread_lead_moves import auth
    from test_thread_status import update

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        for index in range(12):
            await input_source(h, f"pending-{index:02}")
        first = await command(h, "status", h.thread, caller=auth(h.source))
        assert len(first["pending"]) == 10
        assert [item["source"]["subject_id"] for item in first["pending"]] == [f"pending-{n:02}" for n in reversed(range(2, 12))]
        desk_read = await command(h, "status", h.thread, caller=desk)
        assert desk_read["pending"] == first["pending"]
        assert "pending" not in await command(h, "status", h.thread)
        assert "pending" not in await command(h, "status", h.thread, caller=auth(h.source), before=1)
        await update(h, "settle-newest", [{"kind": "mark", "classification": "query", "source": {
            field: item["source"][field] for field in ("subject_kind", "subject_stream", "subject_id")}}
            for item in first["pending"]])
        remaining = await command(h, "status", h.thread, caller=auth(h.source))
        assert [item["source"]["subject_id"] for item in remaining["pending"]] == ["pending-01", "pending-00"]


# Regression journeys for reminder custody, dispatch freshness and downgrade.

async def disable_enforcement(h):
    await h.ledger.request("setting.set", {"name": "thread.status.enforcement.enabled", "value": "off"}, OPERATOR)


async def assigned_thread(h):
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_answer import bind
    from test_thread_direct import prepare
    from test_thread_record import enable as append_enabled, opened

    await prepare(h)
    identity = await opened(h)
    await append_enabled(h)
    await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
    sequence = await bind(h, identity)
    await enable(h)
    h.source = SEAT_B, h.gen[SEAT_B]
    return identity, sequence


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("case", [
    "answered", "week-restart", "new-append", "new-save", "resolved", "rollback",
    "unanswered", "unanswered-after-other-final", "failed", "explicit-failed",
    "preinput-new-append", "preinput-new-save", "preinput-resolved", "preinput-rollback",
])
def test_assigned_final_dispatch_boundaries(tmp_path, monkeypatch, case):
    from datetime import datetime, timezone, timedelta
    import time
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_B, _run
    from test_thread_answer import ANSWER, answer, rpc, save, seat
    from test_thread_direct import native_event
    import thread_tags as tags

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity, sequence = await assigned_thread(h)
        if case in ("new-save", "preinput-new-save"):
            await save(h, identity, "goal")
            await command(h, "update", identity, caller=seat(h), key="goal", changes=[
                {"kind": "objective", "text": "Original objective", "source": {
                    "subject_kind": "operator_message", "subject_stream": "thread:" + identity,
                    "subject_id": "goal"}}])
        first = await save(h, identity, "first")
        if case in ("unanswered", "unanswered-after-other-final", "failed", "explicit-failed"):
            h.sessions.apply_live(SEAT_B, working=True)
            await native_event(h, SEAT_B, "Another question", "user", "other")
            if case == "unanswered-after-other-final":
                second = await save(h, identity, "second")
                await rpc(h, ANSWER, seat(h), request_id="reply2", **answer(second, sequence))
            if case == "explicit-failed":
                await rpc(h, ANSWER, seat(h), request_id="reply1", **answer(first, sequence))
            await native_event(h, SEAT_B, "Answer to another question", "assistant", "other-final")
            if case in ("failed", "explicit-failed"):
                await provider_event(h, "SYSTEM", "error", subtype="provider-turn-error")
            await finish_turn(h)
            actual = [item["source"]["subject_id"] for row in await notice_rows(h)
                      for item in json.loads(row["metadata"])["items"]]
            expected = ["second"] if case == "unanswered-after-other-final" else ["first"] if case == "explicit-failed" else []
            assert actual == expected
            return

        await rpc(h, ANSWER, seat(h), request_id="reply1", **answer(first, sequence))
        row, = await notice_rows(h)
        assert row["attempts"] == 0

        async def change(boundary):
            if boundary == "new-append":
                await save(h, identity, "new-message")
            if boundary == "new-save":
                await command(h, "update", identity, caller=seat(h), key="later-save",
                              changes=[{"kind": "progress", "outcome": "Updated progress"}])
            if boundary == "resolved":
                await command(h, "update", identity, caller=seat(h), key="later-mark", changes=[
                    {"kind": "mark", "classification": "query", "source": {
                        "subject_kind": "operator_message", "subject_stream": "thread:" + identity,
                        "subject_id": "first"}}])
            if boundary == "week-restart":
                clock = time.time
                monkeypatch.setattr(time, "time", lambda: clock() + 604800)
                stamp = tags.timestamp
                monkeypatch.setattr(tags, "timestamp", lambda value=None:
                                    stamp(value or datetime.now(timezone.utc) + timedelta(days=7)))
            if boundary == "rollback":
                await disable_enforcement(h)
                retired, = await notice_rows(h)
                assert retired["terminal_at"]

        if case.startswith("preinput-"):
            original = h.comms._prepare_answer_input

            async def change_before_reservation(*args):
                await change(case.removeprefix("preinput-"))
                await original(*args)

            monkeypatch.setattr(h.comms, "_prepare_answer_input", change_before_reservation)
        else:
            await change(case)
        if case == "rollback":
            assert (await notice_rows(h))[0]["attempts"] == 0
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_ledger = h.ledger
        await queue.deliver_now(row["notice_id"])
        assert h.inputs_at(SEAT_B) == int(case == "answered")
        if case != "answered":
            assert not await h.store.get_tell_delivery(row["tell_id"])

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["off", "unknown", "deferred-unknown", "digest", "coverage-write-failure", "off-replay"])
async def test_desk_hint_admission_and_projection_failure(tmp_path, monkeypatch, case):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        if case != "off":
            await enable(h)
        route = await desk_input(h, "input")
        target = "thr-" + "a" * 32 if "unknown" in case else h.thread
        plain = {"input": {"tags": ["thread:" + target]}}
        inputs = {"input": {**plain["input"], "status_by_thread": {target: "query"}}}
        if case == "deferred-unknown":
            h.ledger.available = False
        if case == "coverage-write-failure":
            await h.store.submit(lambda conn: conn.execute(
                """CREATE TRIGGER fail_coverage BEFORE INSERT ON v2_thread_status_coverage
                   BEGIN SELECT RAISE(ABORT,'isolated coverage failure'); END""").fetchall())
        refused = case in ("off", "unknown", "deferred-unknown")
        result = await desk_classify(h, desk, "pass", route["dispatch_id"], plain if case == "digest" else inputs,
                                     error="assistant_classify_tags_invalid" if refused else None)
        rows = await h.store.submit(lambda conn: [tuple(row) for row in conn.execute(
            "SELECT payload_digest,classification_json FROM v2_assistant_classification_passes")])
        if refused:
            assert not rows
        if case == "digest":
            assert rows[0][1] == json.dumps(plain, sort_keys=True, separators=(",", ":"))
        if case == "coverage-write-failure":
            assert result["status"] == "committed"
            item, = (await status_cli(h, "status"))["pending"]
            assert item["classification"] is None
        if case == "off-replay":
            await disable_enforcement(h)
            replay = await desk_classify(h, desk, "pass", route["dispatch_id"], inputs)
            assert replay["status"] == "replayed"
            assert replay["receipt"] == result["receipt"]


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("state", ["acknowledged", "final"])
def test_delegated_native_final_requires_committed_reply(tmp_path, monkeypatch, state):
    from unittest.mock import AsyncMock
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_answer import seat
    from test_thread_direct import install_transcript, native_event
    from test_thread_replies import DELIVERY, ENFORCE, MODE, notices, setting

    async def journey(h):
        identity, _ = await assigned_thread(h)
        h.composite.thread_ledger = h.ledger
        h.composite.sessions = h.sessions
        h.composite.dispatch = AsyncMock(return_value={"delivery": "landed"})
        await h.store.put("assistant.strict_publication.enabled", "on")
        for key, value in [("thread.tags.required", "on"), (ENFORCE, "on"), (MODE, "reply"), (DELIVERY, "on")]:
            await setting(h, key, value)
        stream = h.composite.config.stream_id
        await h.composite.accept_input({"message": "Exact delegated question", "msg_id": "ask", "request_id": "ask"},
                                       operator_principal="operator:fixture", desk_dispatch=False,
                                       operator_admission=lambda: "operator:fixture")
        async with asyncio.timeout(3):
            while True:
                route = await h.store.get_assistant_composite_route(stream_id=stream, input_identity="ask")
                if route and route["delivery_state"] == "landed":
                    break
                await asyncio.sleep(.01)
        result = await h.ledger.record_assistant_classification(
            stream_id=stream, dispatch_id=route["dispatch_id"], request_id="pass",
            inputs={"ask": {"tags": ["thread:" + identity]}},
            actor_stream_id=SEAT_A, actor_generation=h.gen[SEAT_A])
        assert result["delegated"]
        copy, = await notices(h, "thread_delivery")
        install_transcript(h, monkeypatch)
        h.sessions.apply_live(SEAT_B, working=True)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_ledger = h.ledger
        assert await queue.deliver_now(copy["notice_id"])
        await command(h, "reply", caller=seat(h), message_id="ask", state=state,
                      message="Working" if state == "acknowledged" else "Done")
        assert len(await notice_rows(h)) == int(state == "final")
        await native_event(h, SEAT_B, "I sent the " + state + " reply", "assistant", "turn-end")
        await finish_turn(h)
        claims = [item["source"]["subject_id"] for row in await notice_rows(h)
                  for item in json.loads(row["metadata"])["items"]]
        assert claims == (["ask"] if state == "final" else [])

        import answer_notices
        import thread_reply_duty
        from unittest.mock import patch
        from test_assistant_composite_addressing import SENDER
        from test_thread_answer import bind

        landed = thread_reply_duty.landed_at(json.loads(route["route_json"]))
        with patch("thread_reply_duty.time.time", return_value=landed + 301):
            await thread_reply_duty.return_due(h.composite)
        if state == "final":
            assert not await notices(h, answer_notices.DUE)
            return
        due, = await notices(h, answer_notices.DUE)
        assert due["recipient_stream_id"] == SEAT_B
        await bind(h, identity, SENDER)
        assert await queue.deliver_now(due["notice_id"])
        with patch("thread_reply_duty.time.time", return_value=landed + 302):
            await thread_reply_duty.return_due(h.composite)
        await queue.drain_once(kinds=[answer_notices.DUE], force=True)
        delivered, = await notices(h, answer_notices.DUE)
        assert delivered["delivered_at"] and delivered["recipient_stream_id"] == SENDER
        assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(SENDER) == 1
        assert "Exact delegated question" not in delivered["body"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("fits", [True, False])
async def test_digest_contract(tmp_path, monkeypatch, fits):
    import front_desk_digest
    from message_envelopes import match_message_envelope

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        await public_thread(h)
        await enable(h)
        await input_source(h, "unowned")
        await command(h, "lead.clear", h.thread)
        digest = h.composite.front_desk_digest
        digest.thread_ledger = h.ledger
        digest.mode = "on"
        if not fits:
            monkeypatch.setattr(front_desk_digest, "CONTEXT_BYTES", 300)
        await digest.ingress(target_stream_id=OLD, body="Routine context", msg={"tell_id": "routine"}, verb="tell")
        await digest.tick()
        offer, = digest.offers.values()
        body = match_message_envelope(offer["body"])
        assert body and body["kind"] == "lane_digest"
        assert [row["text"] for row in body["lanes"]] == ["Routine context"]
        if fits:
            assert body["pending_thread_status"][0]["source"]["subject_id"] == "unowned"
        else:
            assert "pending_thread_status" not in body


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("case", [
    "normal", "append-before-idle", "append-after-idle", "save-before-idle",
    "save-after-idle", "quiet-before-idle", "quiet-after-idle",
])
def test_final_to_idle_freshness(tmp_path, monkeypatch, case):
    from datetime import datetime, timezone, timedelta
    import time
    import thread_tags as tags
    from test_thread_answer import save, seat
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_direct import install_transcript, native_event, prepare
    from test_thread_record import enable as append_enabled, opened
    from test_thread_registry import tag
    from unittest.mock import AsyncMock

    async def journey(h):
        ledger, _ = await prepare(h)
        h.composite.thread_ledger = ledger
        h.composite.sessions = h.sessions
        h.composite.dispatch = AsyncMock(return_value={"delivery": "landed"})
        identity = await opened(h)
        await append_enabled(h)
        await h.ledger.request("setting.set", {"name": "thread.evolution.writes", "value": "off"}, OPERATOR)
        await command(h, "lead.set", identity, stream=SEAT_B)
        await enable(h)
        if case.startswith("save"):
            await save(h, identity, "goal")
            await command(h, "update", identity, caller=seat(h), key="goal", changes=[
                {"kind": "objective", "text": "Original objective", "source": {
                    "subject_kind": "operator_message", "subject_stream": "thread:" + identity,
                    "subject_id": "goal"}}])
        h.source = SEAT_B, h.gen[SEAT_B]
        await h.ledger.request("setting.set", {"name": "thread.delivery.lead.mode", "value": "on"}, OPERATOR)
        await h.composite.accept_input({"message": "Original message through the desk", "msg_id": "copy-input", "request_id": "copy-input"},
                                      operator_principal="operator:fixture", desk_dispatch=False, operator_admission=lambda: "operator:fixture")
        async with asyncio.timeout(3):
            while True:
                route = await h.store.get_assistant_composite_route(stream_id=h.composite.config.stream_id, input_identity="copy-input")
                if route and route["delivery_state"] == "landed":
                    break
                await asyncio.sleep(.01)
        await tag(h, "copy-input", identity)
        copy, = await h.store.submit(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM v2_outbound_notices WHERE kind='thread_delivery'")])
        await h.composite.publish({"request_id": "publish:" + route["dispatch_id"], "composite_stream_id": h.composite.config.stream_id,
            "dispatch_id": route["dispatch_id"], "reply_to_message_id": "copy-input", "publish_kind": "prose",
            "response_state": "final", "message": "Desk answered", "tags": ["thread:" + identity],
            "_auth_context": h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])}, actor_stream_id=SEAT_A)
        h.sessions.apply_live(SEAT_B, working=True)
        await native_event(h, SEAT_B, copy["body"], "user", "forged-copy-without-receipt")
        await native_event(h, SEAT_B, "Final", "assistant", "unproved-final")
        await finish_turn(h)
        assert await notice_rows(h) == []
        install_transcript(h, monkeypatch)
        h.sessions.apply_live(SEAT_B, working=True)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_ledger = ledger
        assert await queue.deliver_now(copy["notice_id"])
        await native_event(h, SEAT_B, "Real final", "assistant", "proved-final")

        async def intervene():
            if case.startswith("append"):
                newer = await save(h, identity, "new-message")
                assert newer["request_id"] == "new-message"
            elif case.startswith("save"):
                result = await command(h, "update", identity, caller=seat(h), key="other-save",
                                       changes=[{"kind": "progress", "outcome": "Updated progress"}])
                assert result["changed"] == 1
            elif case.startswith("quiet"):
                clock = time.time
                monkeypatch.setattr(time, "time", lambda: clock() + 604800)
                stamp = tags.timestamp
                monkeypatch.setattr(tags, "timestamp", lambda value=None:
                                    stamp(value or datetime.now(timezone.utc) + timedelta(days=7)))
        if "before" in case:
            await intervene()
        await finish_turn(h)
        rows = await notice_rows(h)
        if "before" in case:
            assert rows == []
            pending = (await command(h, "status", identity, caller=seat(h)))["pending"]
            assert "copy-input" in [item["source"]["subject_id"] for item in pending]
            assert not await h.store.submit(lambda conn: conn.execute(
                """SELECT 1 FROM v2_thread_status_coverage WHERE thread_id=? AND subject_id='copy-input'
                   AND reminder_claim IS NOT NULL""", (identity,)).fetchone())
        if "after" in case:
            assert len(rows) == 1
            await intervene()
        before = h.inputs_at(SEAT_B)
        for row in rows:
            assert [item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]] == ["copy-input"]
            await queue.deliver_now(row["notice_id"])
        assert h.inputs_at(SEAT_B) - before == int(case == "normal")

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("tags", ["thread", "none"])
@pytest.mark.parametrize("disabled", ["default", "toggled"])
async def test_off_hint_refusal_matches_base(tmp_path, monkeypatch, tags, disabled):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        if disabled == "toggled":
            await enable(h)
            await disable_enforcement(h)
        route = await desk_input(h, "input")
        inputs = {"input": {"tags": ["thread:" + h.thread] if tags == "thread" else ["none"],
                            "status_by_thread": {h.thread: "query"}}}
        await desk_classify(h, desk, "pass", route["dispatch_id"], inputs,
                            error="assistant_classify_tags_invalid")
        assert not await h.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_assistant_classification_passes").fetchone())


@pytest.mark.asyncio
async def test_desk_setting_requires_operator_ruling_and_audits_both_directions(tmp_path, monkeypatch):
    from test_assistant_recovery_command import NEW, SPEC
    from test_thread_lead_moves import seat
    from websockets.asyncio.client import connect
    import thread_tags as tags

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        from thread_filing import ThreadLedgerFiling
        from store_lifecycle_authority import front_desk_spec
        h.store.lifecycle_front_desk = front_desk_spec(h.composite)
        await h.ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        await ThreadLedgerFiling(h.ledger).tick()
        registry = h.server.operator_credential_registry
        principal = h.gateway.ceremony.auth["operator_principal"]
        async def ruling(key, *, author=principal, registered=True):
            await h.composite.accept_input({"message": "Operator ruling", "msg_id": key, "request_id": key},
                operator_principal=author, desk_dispatch=False,
                operator_admission=(lambda: author) if registered else None)

        await ruling("operator-switch-ruling")
        await ruling("unknown-operator", author="operator:other")
        await ruling("unverified-origin", registered=False)
        scoped, _ = registry.issue("pentacle-mobile", scope={"stream": CHAT})
        await ruling("scoped-operator", author="operator:" + scoped)
        revoked, _ = registry.issue("pentacle-mobile")
        await ruling("revoked-operator", author="operator:" + revoked)
        registry.revoke(revoked)
        await h.composite.accept_input({"message": "Enable", "msg_id": "desk-dispatch"},
                                       operator_principal="operator:fixture", desk_dispatch=True)
        desk_token = await grant(h, (desk["stream_id"], desk["session_generation"]))
        other = await seat(h, "not-desk")
        other_token = await grant(h, other)
        name = tags.STATUS_ENFORCEMENT
        fields = {"name": name, "value": "on", "ruling_message_id": "operator-switch-ruling",
                  "reason": "Operator requested enforcement"}

        async def raw(actor, token, **args):
            async with connect(h.url) as ws, asyncio.timeout(15):
                await ws.recv()
                await ws.send(json.dumps({"type": "hello", "client": "fixture-ledger",
                    "from_stream_id": actor, "stream_token": token,
                    "subscribe": {"mode": "rpc", "snapshot": False}}))
                while json.loads(await ws.recv())["type"] != "ready":
                    pass
                await ws.send(json.dumps({"type": "thread_ledger.setting.set", "request_id": "check", **args}))
                while True:
                    response = json.loads(await ws.recv())
                    if response.get("request_id") == "check":
                        return response

        for args in ({"name": name, "value": "on"}, fields | {"ruling_message_id": "missing"},
                     *(fields | {"ruling_message_id": key} for key in ("desk-dispatch", "unknown-operator",
                         "unverified-origin", "scoped-operator", "revoked-operator")), fields | {"reason": "  "},
                     fields | {"name": tags.EVOLUTION},
                     fields | {"name": tags.APPEND_V2}):
            response = await raw(OLD, desk_token, **args)
            assert response["error_code"] == "thread_ledger_unauthorized", response
        for actor, token in [(other[0], other_token), (h.source[0], h.token)]:
            response = await raw(actor, token, **fields)
            assert response["error_code"] == "thread_ledger_unauthorized", response
        assert (await h.ledger.request("setting.get", {"name": name}, OPERATOR))["value"] == "off"
        response = await raw(OLD, desk_token, **fields)
        assert response["type"] == "thread_ledger.setting.set.ok", response
        assert response["value"] == "on"
        assert (await raw(OLD, desk_token, **fields))["value"] == "on"
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT count(*) FROM v2_thread_status_setting_audit").fetchone()[0]) == 1
        assert (await raw(OLD, desk_token, **(fields | {"reason": "Different reason"})))["error_code"] == "thread_status_setting_conflict"
        assert (await raw(OLD, desk_token, **(fields | {"value": "off"})))["error_code"] == "thread_status_setting_conflict"
        await ruling("operator-switch-off")
        env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
               "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": OLD,
               "AGENT_ORCH_STREAM_TOKEN": desk_token, "AGENT_ORCH_WS_URL": h.url,
               "AGENT_ORCH_HOST_ID": "node-a"}
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agent_orch.cli", "thread-ledger", "setting", "set", name, "off",
            "--ruling-message-id", "operator-switch-off", "--reason", "Operator requested pause", "--json",
            env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 15)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        assert proc.returncode == 0, (out, err)
        assert json.loads(out)["value"] == "off"
        rows = await h.store.read_feature(lambda c: [tuple(row) for row in c.execute("""
            SELECT actor,actor_generation,old_value,new_value,ruling_message_id,reason
            FROM v2_thread_status_setting_audit ORDER BY audit_id""")])
        assert rows == [(OLD, desk["session_generation"], "off", "on", "operator-switch-ruling", fields["reason"]),
                        (OLD, desk["session_generation"], "on", "off", "operator-switch-off", "Operator requested pause")]
        # A superseded ruling cannot reactivate the switch.
        assert (await raw(OLD, desk_token, **fields))["error_code"] == "thread_status_setting_conflict"
        assert (await h.ledger.request("setting.get", {"name": name}, OPERATOR))["value"] == "off"
        # A failing activation rolls back the setting and its prospective audit.
        await ruling("new-rollback-ruling")
        import thread_status
        with monkeypatch.context() as patch:
            patch.setattr(thread_status, "_frontier", lambda conn: None)
            refused = await raw(OLD, desk_token, **(fields | {"ruling_message_id": "new-rollback-ruling"}))
            assert refused["error_code"] == "thread_status_enforcement_source_unavailable"
        assert (await h.ledger.request("setting.get", {"name": name}, OPERATOR))["value"] == "off"
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT count(*) FROM v2_thread_status_setting_audit").fetchone()[0]) == 2
        # The original operator path still works without an approval reference.
        assert (await h.ledger.request("setting.set", {"name": name, "value": "on"}, OPERATOR))["value"] == "on"
        assert (await h.ledger.request("setting.get", {"name": tags.EVOLUTION}, OPERATOR))["value"] == "off"
        # A live former desk must lose the grant when the binding changes.
        replacement = await h.store.fetch_session(*NEW.split(":"))
        generation = replacement["session_generation"]
        new_token = h.gateway.token
        await h.store.rebind_assistant(env_binding=h.composite._env_binding(), actor_stream_id=NEW,
            actor_generation=generation, target_stream_id=NEW, target_generation=generation,
            request_id="setting-rotate", expected_revision=0, authorized_spec_ids=frozenset({SPEC}),
            name=h.composite.config.name)
        old_off = fields | {"value": "off", "ruling_message_id": "operator-switch-off", "reason": "Operator requested pause"}
        assert (await raw(NEW, new_token, **old_off))["error_code"] == "thread_status_setting_conflict"
        await ruling("new-desk-off")
        off = old_off | {"ruling_message_id": "new-desk-off"}
        assert (await raw(OLD, desk_token, **off))["error_code"] == "thread_ledger_unauthorized"
        assert (await raw(NEW, new_token, **off))["type"] == "thread_ledger.setting.set.ok"
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT count(*) FROM v2_thread_status_setting_audit").fetchone()[0]) == 4


@pytest.mark.usefixtures("virtual_submission_clock")
def test_desk_setting_accepts_only_registered_native_receipt_ruling(tmp_path, monkeypatch):
    from test_advisor_rule_forward import operator
    from test_assistant_composite_addressing import _run, SEAT_A, SEAT_B
    from test_thread_answer import seat
    from test_thread_brief import LANE
    from test_thread_direct import install_transcript, prepare
    from test_thread_record import enable as enable_append, opened, rpc
    from test_thread_start import clients
    from sessions import VerbError
    import thread_tags as tags

    async def journey(h):
        _, filing = await prepare(h)
        await enable_append(h)
        await rpc(h, "setting.set", name=tags.EVOLUTION, value="off")
        def place_lane(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (h.ledger.composite_stream, LANE))
        await h.store.submit(place_lane)
        desk = seat(h, SEAT_A)
        identity = await opened(h)
        await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)
        await rpc(h, "thread.file", desk, thread_id=identity, home_lane=LANE, expected_filing=0,
                  register_chat=dict(stream_id=SEAT_B, generation=h.gen[SEAT_B]))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            install_transcript(h, monkeypatch)
            result = await client.rpc("send", to_stream_id=SEAT_B, request_id="native-ruling",
                                      optimistic_id="native-ruling", text="Enable enforcement")
            assert result["submission_confirmed"]
            await filing.tick()
            fields = dict(name=tags.STATUS_ENFORCEMENT, value="on", ruling_message_id="native-ruling",
                          reason="Operator approved")
            def proof(conn):
                entry = tags.resolve(conn, "direct_message", "native-ruling", SEAT_B)
                row = conn.execute("SELECT rowid,meta_json FROM v2_send_receipts WHERE rowid=?",
                                   (entry.pointer["receipt_rowid"],)).fetchone()
                return tuple(row)
            rowid, original = await h.store.read_feature(proof)
            invalid = json.loads(original)
            invalid["_input_proof"]["sender_verified"] = False
            async def change(meta):
                def write(conn):
                    with conn:
                        conn.execute("UPDATE v2_send_receipts SET meta_json=? WHERE rowid=?", (meta, rowid))
                await h.store.submit(write)
            await change(json.dumps(invalid))
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await rpc(h, "setting.set", desk, **fields)
            await change(original)
            assert (await rpc(h, "setting.set", desk, **fields))["value"] == "on"
            assert await h.store.read_feature(lambda c: c.execute(
                "SELECT count(*) FROM v2_thread_status_setting_audit").fetchone()[0]) == 1

    _run(tmp_path, journey, front_desk=True)
