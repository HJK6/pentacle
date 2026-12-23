"""Coverage labels use the real thread CLI and existing Bart classification call."""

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


async def bart_input(h, key, words="Question"):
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
async def test_bart_labels_inside_existing_classification_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        other = (await command(h, "open", caller=desk, title="Other thread"))["thread_id"]
        route = await bart_input(h, "input")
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
async def test_invalid_bart_hints_are_atomic_and_non_desk_cannot_set_them(tmp_path, monkeypatch):
    from test_thread_registry import timeline

    monkeypatch.setenv("PENTACLE_ASSISTANT_PRIMARY_NAME", "fixture")
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        await enable(h)
        route = await bart_input(h, "message")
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


def test_verified_approved_design_and_done_report_share_pending_list(tmp_path, monkeypatch):
    from contextlib import closing
    from notify import NotificationStore
    from ledger import Ledger
    from test_assistant_composite_addressing import SEAT_B, SENDER, _run
    from test_thread_direct import prepare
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
            changes = [{"kind": "mark", "classification": "query", "source": {
                field: item["source"][field] for field in ("subject_kind", "subject_stream", "subject_id")
            }} for item in state["pending"]]
            result = await command(h, "update", identity, caller=lead, key="reviewed-work", changes=changes)
            assert result["changed"] == 0
            assert (await command(h, "status", identity, caller=lead))["pending"] == []

    _run(tmp_path, journey, front_desk=True)
