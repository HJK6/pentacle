"""Observable cutover journeys using the existing temporary daemon harness."""

import hashlib
import json

import pytest

from ledger import Ledger
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_operator_wait_blocked_idle import tracking_clock
from test_thread_brief import LANE, OPERATOR
from test_thread_peer_ingress import _bind_lane_lead, setup_filing
from test_work_item_tracking import isolated_config
from thread_source_events import outbound_subjects

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
SUBSCRIPTIONS = "thread.delivery.subscriptions.enabled"
PARENT_REPORT = "thread.delivery.parent_report.enabled"
SUBSCRIBER_TIMING = "thread.delivery.subscriber_timing.enabled"


async def _baseline_switch(h, switch):
    # Exercise the product journey on both revisions. The pinned base does not
    # recognize the switch through its command, so seed its persisted value.
    def set_setting(conn):
        with conn:
            conn.execute("INSERT INTO kv(k,v) VALUES (?,'on')", (switch,))

    await h.store.submit(set_setting)


async def _carriers(h, subject):
    def read(conn):
        return [
            (row["kind"], row["recipient_stream_id"], json.loads(row["metadata"]))
            for row in conn.execute("SELECT * FROM v2_outbound_notices")
            if subject in outbound_subjects(conn, row)
        ]

    return await h.store.read_feature(read)


def test_managed_blocker_copy_has_a_row_carrier(tmp_path):
    async def journey(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("subscription.set", {
            "all_led_lanes": True, "kind": "tell", "detail": "blocker", "timing": "immediate",
        }, OPERATOR)

        async def blocker(identity):
            receipt = await h.tell(to_stream_id=SEAT_B, tell_id=identity, text="BLOCKER Fixture")
            assert receipt["submission_confirmed"]
            await filing.tick()
            return await _carriers(h, ("tell", SEAT_B, "tell:" + identity))

        # The legacy selector is retired: every managed copy is the resolver's row carrier.
        first = await blocker("first-blocker")
        current = await blocker("second-blocker")
        assert h.inputs_at(SEAT_B) == 2
        assert [(kind, seat) for kind, seat, _ in first] == [("thread_delivery", SEAT_A)]
        assert [(kind, seat) for kind, seat, _ in current] == [("thread_delivery", SEAT_A)]

    _run(tmp_path, journey, front_desk=True)


def test_terminal_report_uses_parent_row_carrier(tmp_path, monkeypatch):
    """Journey: a terminal report reaches its parent by the row carrier, and after a handoff the successor."""
    import asyncio
    import time
    from types import SimpleNamespace

    from agent_orch import cli
    from agent_orch.config import Config
    import thread_tags as tags
    from ledger import child_report_ready_tell_id

    async def journey(h):
        _, filing = await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target in {SEAT_A, SEAT_B})
        receipts = []
        inputs = []
        loop = asyncio.get_running_loop()

        async def paste(name, text, *, on_enter=None):
            target = f"{h.sessions.split(SEAT_B)[0]}:{name}"
            inputs.append(target)
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(target, {
                "stream_id": target, "kind": "USER", "provider": "claude",
                "text": text, "timestamp": tags.timestamp(),
            }, identity=f"report-ready-{len(inputs)}", limit=100)

        async def report_once(config, request, *, timeout):
            call = h.server._on_report({**request, "_auth_context": h.peer()})
            response = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call, loop))
            receipts.append(response)
            return response

        monkeypatch.setattr(h.tmux, "paste", paste)
        monkeypatch.setattr(cli, "load_config", lambda: Config("ws://fixture", "fixture", "localhost", tmp_path))
        monkeypatch.setattr(cli, "env_stream_id", lambda: SENDER)
        monkeypatch.setattr(cli, "report_once", report_once)
        host, name = h.sessions.split(SENDER)
        await h.store.update_session(host, name, parent_stream_id=SEAT_B)
        await h.sessions.refresh()

        async def terminal(identity, parent=SEAT_B):
            payload = json.dumps({
                "summary": "I filed a terminal report", "findings": [],
                "no_findings": True, "next_action": "Read the report",
            })
            args = cli.build_parser().parse_args([
                "report", "--from-stream-id", SENDER, "--report-id", identity,
                "--msg-id", "0", "--status", "done", "--result", payload,
            ])
            assert await asyncio.to_thread(cli.report, args) == 0
            response = receipts[-1]
            assert response["durability_ack"]
            receipt = response["notice_delivery"]
            assert receipt["tell_id"] == child_report_ready_tell_id(identity)
            assert receipt["to_stream_id"] == parent
            assert isinstance(receipt["ledger_row_id"], int)
            assert receipt["delivery_status"] == "delivered"
            await filing.tick()
            return await _carriers(h, ("report", SENDER, identity))

        current = await terminal("switched-report")
        assert [(kind, seat) for kind, seat, _ in current] == [("thread_delivery", SEAT_B)]
        assert await terminal("switched-report") == current
        await h.sessions.reparent(host, name, SEAT_A, auth_context={
            "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B], "token_verified": True,
        }, expected_generation=h.gen[SENDER])
        successor = await terminal("after-parent-handoff", SEAT_A)
        assert [(kind, seat, metadata["root_generation"]) for kind, seat, metadata in successor] == [
            ("thread_delivery", SEAT_A, h.gen[SEAT_A]),
        ]
        assert inputs == [SEAT_B, SEAT_A]

    _run(tmp_path, journey, front_desk=True)


def test_report_with_late_parent_proof_succeeds_on_exact_admission(tmp_path, monkeypatch):
    """Journey: a report to a busy parent exits 0 on its exact admission and never claims an inexact one."""
    import asyncio
    import time
    from types import SimpleNamespace

    from agent_orch import cli
    from agent_orch.config import Config
    import thread_tags as tags
    from ledger import child_report_ready_tell_id

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target in {SEAT_A, SEAT_B})
        inputs, withheld, receipts = [], [], []
        loop = asyncio.get_running_loop()

        async def paste(name, text, *, on_enter=None):
            # The parent is busy: the input leaves the composer but its USER
            # event lands only after the report command has returned.
            inputs.append(name)
            if on_enter:
                on_enter(time.monotonic())
            withheld.append(text)

        async def report_once(config, request, *, timeout):
            call = h.server._on_report({**request, "_auth_context": h.peer()})
            receipts.append(await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call, loop)))
            return receipts[-1]

        monkeypatch.setattr(h.tmux, "paste", paste)
        monkeypatch.setattr(cli, "load_config", lambda: Config("ws://fixture", "fixture", "localhost", tmp_path))
        monkeypatch.setattr(cli, "env_stream_id", lambda: SENDER)
        monkeypatch.setattr(cli, "report_once", report_once)
        host, name = h.sessions.split(SENDER)
        await h.store.update_session(host, name, parent_stream_id=SEAT_B)
        await h.sessions.refresh()
        identity = "late-proof-report"
        payload = json.dumps({"summary": "A terminal report to a busy parent", "findings": [],
                              "no_findings": True, "next_action": "Read the report"})
        args = cli.build_parser().parse_args([
            "report", "--from-stream-id", SENDER, "--report-id", identity,
            "--msg-id", "0", "--status", "done", "--result", payload,
        ])
        code = await asyncio.to_thread(cli.report, args)
        receipt = receipts[-1]["notice_delivery"]
        assert receipts[-1]["durability_ack"]
        assert receipt["delivery_status"] != "delivered"
        assert code == 0
        notice = child_report_ready_tell_id(identity)
        assert receipt["admission"] == {
            "state": "admitted", "report_id": identity, "notice_id": receipt["admission"]["notice_id"],
            "recipient_stream_id": SEAT_B, "recipient_generation": h.gen[SEAT_B],
            "source": ["report", SENDER, identity],
        }
        assert receipt["admission"]["notice_id"] == receipt["tell_id"]
        # The same report ID replays the durable admission without a second input.
        assert await asyncio.to_thread(cli.report, args) == 0
        assert receipts[-1]["notice_delivery"]["admission"] == receipt["admission"]
        assert len(inputs) == 1
        carriers = await _carriers(h, ("report", SENDER, identity))
        assert [(kind, seat) for kind, seat, _ in carriers] == [("thread_delivery", SEAT_B)]

        async def mutate(sql, *values):
            def write(conn):
                with conn:
                    conn.execute(sql, (*values, receipt["tell_id"]))
            await h.store.submit(write)

        # A row admitted for another generation, or one that can no longer be
        # delivered, earns no acknowledgment and keeps the existing exit.
        await mutate("UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.root_generation',?) "
                     "WHERE notice_id=?", "other-generation")
        assert await asyncio.to_thread(cli.report, args) == 7
        assert "admission" not in receipts[-1]["notice_delivery"]
        await mutate("UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.root_generation',?) "
                     "WHERE notice_id=?", h.gen[SEAT_B])
        await mutate("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='stale_report_generation' "
                     "WHERE notice_id=?", "2026-12-11T00:00:00Z")
        assert await asyncio.to_thread(cli.report, args) == 7
        assert "admission" not in receipts[-1]["notice_delivery"]
        assert len(inputs) == 1

    _run(tmp_path, journey, front_desk=True)


def test_report_without_parent_binding_keeps_client_ready_event(tmp_path):
    """Journey: a report whose parent has no binding keeps the client frame, a failure receipt and its admission."""
    from ledger import child_report_ready_tell_id
    from thread_delivery_cutover import audit, recorded

    async def journey(h):
        await setup_filing(h)
        parent = "fixture:missing-parent"
        frames = []

        async def broadcast(frame):
            frames.append(frame)

        h.server.ledger = Ledger(h.store, sessions=h.sessions, broadcast=broadcast)
        host, name = h.sessions.split(SENDER)
        await h.store.update_session(host, name, parent_stream_id=parent)
        await h.sessions.refresh()

        async def terminal(identity):
            return await h.server._on_report({
                "type": "report", "from_stream_id": SENDER, "report_id": identity,
                "msg_id": 0, "status": "done", "summary": "Durable report for a missing parent binding",
                "findings": [], "no_findings": True, "next_action": "Read the result", "_auth_context": h.peer(),
            })

        identity = "resolved-parent-unavailable"
        result = await terminal(identity)
        assert result["durability_ack"]
        assert result["notice_delivery"]["error_code"] == "report_parent_binding_unavailable"
        await terminal(identity)
        assert [(frame["report_id"], frame["parent_stream_id"]) for frame in frames] == [(identity, parent)]
        comparison = (await h.store.read_feature(audit))["parent"]
        assert (comparison["admitted"], comparison["retired"], comparison["different"]) == (1, 1, 0)
        saved = await h.store.read_feature(lambda conn: recorded(conn, "parent", ("report", SENDER, identity)))
        assert (saved["decision"], saved["legacy"], saved["reason"]) == (None, None, "report_parent_binding_unavailable")
        assert await h.store.get_tell_delivery(child_report_ready_tell_id(identity)) is None

    _run(tmp_path, journey, front_desk=True)


def test_unattempted_desk_report_claim_keeps_retained_alias_parity(tmp_path):
    """Journey: an unattempted parent notice queued before a desk move is claimed by the retained alias."""
    from ledger import child_report_ready_tell_id

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions)
        host, name = h.sessions.split(SENDER)
        await h.store.update_session(host, name, parent_stream_id=SEAT_A)
        await h.sessions.refresh()
        identity = "before-desk-rebind"
        reply = await h.server._on_report({
            "type": "report", "from_stream_id": SENDER, "report_id": identity,
            "msg_id": 0, "status": "done", "summary": "Report queued before the desk moves",
            "findings": [], "no_findings": True, "next_action": "Read the result", "_auth_context": h.peer(),
        })
        assert reply["durability_ack"]
        notice_id = child_report_ready_tell_id(identity)
        assert await h.store.get_tell_delivery(notice_id) is None
        await h.move_to_b()
        assert SEAT_A in await h.store.front_desk_aliases()
        notice = await h.store.claim_outbound_notice(notice_id, owner="fixture", lease_s=30, force=True)
        assert notice["tell_id"] == notice_id
        assert notice["recipient_stream_id"] == SEAT_B
        assert json.loads(notice["metadata"])["root_generation"] == h.gen[SEAT_B]

    _run(tmp_path, journey, front_desk=True)


def test_lane_owner_can_move_next_request_to_next_wake(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("setting.set", {"name": "thread.delivery.request.enabled", "value": "on"}, OPERATOR)
        first = await ledger.request("request", {"words": "First need", "request_id": "immediate"}, h.peer())
        assert first["deliveries"][0]["timing"] == "immediate"

        # A qualifying lead edits its own lane through the normal command.
        await _baseline_switch(h, SUBSCRIBER_TIMING)
        lead = {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]}
        saved = await ledger.request("rows.set", {
            "lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake",
        }, lead)
        assert saved["row"]["timing"] == "next_wake"
        repeat = await ledger.request("request", {"words": "Second need", "request_id": "held"}, h.peer())
        assert repeat["deliveries"][0]["timing"] == "next_wake"
        assert repeat["deliveries"][0]["recipient"] == [SEAT_B, h.gen[SEAT_B]]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize(("mode", "reason"), [("off", "digest_off"), ("observe", "digest_observe")])
def test_unavailable_lane_wake_records_immediate_fallback(tmp_path, monkeypatch, mode, reason):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", mode)

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        for switch in ("thread.delivery.request.enabled", SUBSCRIBER_TIMING):
            await ledger.request("setting.set", {"name": switch, "value": "on"}, OPERATOR)
        lead = {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]}
        await ledger.request("rows.set", {
            "lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake",
        }, lead)
        response = await ledger.request("request", {"words": "Fallback request", "request_id": reason}, h.peer())
        decision, = response["deliveries"]
        assert decision["recipient"] == [SEAT_B, h.gen[SEAT_B]]
        assert decision["timing"] == "immediate" and decision["requested_timing"] == "next_wake"
        assert decision["timing_reason"] == reason
        assert decision["delivery_id"] in await h.store.list_outbound_notice_ids(force=True)
        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["request_coverage"]["timing_fallbacks"] == {reason: 1}

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_existing_wake_cannot_attach_a_role_batch_after_rebind_in_same_tick(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    import thread_tags as tags

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        for switch in ("thread.delivery.request.enabled", SUBSCRIBER_TIMING):
            await ledger.request("setting.set", {"name": switch, "value": "on"}, OPERATOR)
        await ledger.request("rows.set", {
            "lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake",
        }, {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]})
        await ledger.request("request", {"words": "Wait for the next role wake", "request_id": "wait"}, h.peer())
        digest = h.composite.front_desk_digest
        await digest.tick()
        original_id, = digest.offers
        original = digest.offers[original_id]
        assert (original["target"], original["generation"]) == (SEAT_B, h.gen[SEAT_B])

        await _bind_lane_lead(h, SEAT_A)
        assert digest.offers[original_id]["target"] == SEAT_B  # No digest tick between rebind and input.
        appended = []

        async def paste(name, text, *, on_enter=None, **kwargs):
            target = SEAT_A if name == SEAT_A.split(":")[1] else SEAT_B
            appended.append((target, text))
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(target, {
                "stream_id": target, "kind": "USER", "provider": "claude",
                "text": text, "timestamp": tags.timestamp(),
            }, identity=f"role-rebind-input-{len(appended)}", limit=100)

        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target in {SEAT_A, SEAT_B})
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        monkeypatch.setattr(h.tmux, "paste", paste)
        trigger = await h.tell(to_stream_id=SEAT_B, tell_id="addressed-rebind-trigger", text="Direct input")
        (target, wire), = appended
        assert target == SEAT_B
        assert "Direct input" in wire
        assert "Wait for the next role wake" not in wire
        assert trigger["submission_confirmed"]
        await digest.tick()
        replacement = digest.offers[original_id]
        assert (replacement["target"], replacement["generation"]) == (SEAT_A, h.gen[SEAT_A])
        assert replacement["deadline"] == original["deadline"]
        assert replacement["metadata"]["member_notice_ids"] == original["metadata"]["member_notice_ids"]
        successor = await h.tell(to_stream_id=SEAT_A, tell_id="successor-trigger", text="GATE Direct input to successor")
        assert successor["submission_confirmed"]
        assert len(appended) == 2 and appended[1][0] == SEAT_A
        assert "Wait for the next role wake" in appended[1][1]
        await digest.tick()
        coverage = await ledger.request("audit", {}, OPERATOR)
        assert coverage["delivery_wake_paths"] == [
            {"lane": LANE, "path": "genuine_wake", "batches": 1, "members": 1, "role": "lane_owner"},
        ]

    _run(tmp_path, journey, front_desk=True, digest=True)


async def _reserved_role_wake(h):
    ledger, _ = await setup_filing(h)
    await _bind_lane_lead(h, SEAT_B)
    for switch in ("thread.delivery.request.enabled", SUBSCRIBER_TIMING):
        await ledger.request("setting.set", {"name": switch, "value": "on"}, OPERATOR)
    await ledger.request("rows.set", {
        "lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake",
    }, {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]})
    await ledger.request("request", {"words": "Hold this exact lane member", "request_id": "held-member"}, h.peer())
    digest = h.composite.front_desk_digest
    await digest.tick()
    notice_id, = digest.offers
    offer = digest.offers[notice_id]
    assert (offer["target"], offer["generation"]) == (SEAT_B, h.gen[SEAT_B])
    return digest, notice_id, offer


@pytest.mark.parametrize("trigger", ["answer", "send"])
def test_rejected_lane_attachment_keeps_one_bare_trigger_receipt(tmp_path, monkeypatch, trigger):
    import time
    from types import SimpleNamespace

    from message_envelopes import build_message_envelope
    from outbound_notices import NOTICE_KIND_NOTIFICATION_ANSWER, OutboundNoticeQueue
    import thread_tags as tags

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        digest, batch_id, offer = await _reserved_role_wake(h)
        await _bind_lane_lead(h, SEAT_A)
        assert digest.offers[batch_id] == offer  # Rebind precedes the next digest tick.
        original_check = h.store.attachment_intent_check
        checks = []

        def check(conn, target, generation, attachment):
            allowed = original_check(conn, target, generation, attachment)
            checks.append((target, generation, attachment["batch_ids"], allowed))
            return allowed

        monkeypatch.setattr(h.store, "attachment_intent_check", check)
        request_id = f"bare-{trigger}-trigger"
        body = "Proceed with the original trigger"
        if trigger == "answer":
            queue = OutboundNoticeQueue(h.store, h.comms)
            queue.front_desk_digest = digest
            notice = await queue.enqueue(
                kind=NOTICE_KIND_NOTIFICATION_ANSWER, dedupe_key=request_id, recipient_stream_id=SEAT_B,
                body=body, tell_id=request_id, metadata={"producer_session_generation": h.gen[SEAT_B]},
            )
            bare_wire = notice["body"]
        else:
            bare_wire = build_message_envelope(
                "peer_delivery", from_stream_id=SENDER, anchor="send", anchor_id=request_id, payload=body,
            )
        wire_sha256 = hashlib.sha256(bare_wire.encode()).hexdigest()
        inputs = []
        admitted = []

        async def paste(name, text, *, on_enter=None, **kwargs):
            inputs.append((name, text))
            if trigger == "answer":
                admitted.append((await h.tell_records(), await h.store.get_tell_delivery(request_id)))
            else:
                admitted.extend(await h.store.read_feature(lambda conn: conn.execute(
                    "SELECT receipt_id, meta_json FROM v2_send_receipts WHERE request_id=? AND state='accepted' "
                    "AND delivery='accepted' AND json_extract(meta_json,'$._input_proof') IS NOT NULL",
                    (request_id,),
                ).fetchall()))
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(SEAT_B, {
                "stream_id": SEAT_B, "kind": "USER", "provider": "claude",
                "text": text, "timestamp": tags.timestamp(),
            }, identity=request_id, limit=100)

        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_B)
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        monkeypatch.setattr(h.tmux, "paste", paste)
        if trigger == "answer":
            assert await queue.deliver_now(notice["notice_id"])
            (receipt_count, envelope), = admitted
            assert receipt_count == 1
            receipt = envelope["delivery"]
            assert receipt["submission_attempts"] == 0
            assert hashlib.sha256(receipt["text"].encode()).hexdigest() == wire_sha256
            assert "front_desk_attachment" not in receipt
            assert await h.tell_records() == 1
            receipt = (await h.store.get_tell_delivery(request_id))["delivery"]
            assert hashlib.sha256(receipt["text"].encode()).hexdigest() == wire_sha256
        else:
            result = await h.send(to_stream_id=SEAT_B, text=body, request_id=request_id, inbox={
                "schema_version": "v1", "msg_id": 101, "from": SENDER, "to": SEAT_B,
                "phase": None, "role_hint": None, "task": body, "inputs": {}, "extras": {},
            })
            receipt, = admitted
            assert receipt["receipt_id"] == result["receipt_id"]
            proof = json.loads(receipt["meta_json"])["_input_proof"]
            assert proof["wire_sha256"] == wire_sha256
            assert proof["wire_text"] == bare_wire
            assert "front_desk_attachment" not in proof
            assert (await h.receipts(SEAT_B))[0] == 1
        assert checks == [(SEAT_B, h.gen[SEAT_B], [batch_id], False)]
        assert inputs == [(SEAT_B.split(":")[1], bare_wire)]
        await digest.tick()
        replacement = digest.offers[batch_id]
        assert (replacement["target"], replacement["generation"]) == (SEAT_A, h.gen[SEAT_A])
        assert replacement["deadline"] == offer["deadline"]
        assert replacement["metadata"]["member_notice_ids"] == offer["metadata"]["member_notice_ids"]

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("wired", [False, True], ids=["unset", "wired"])
def test_lane_deadline_claim_only_retargets_with_binding_hook(tmp_path, monkeypatch, wired):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        digest, notice_id, offer = await _reserved_role_wake(h)
        await digest.tick(now=offer["deadline"] + 1)
        await _bind_lane_lead(h, SEAT_A)
        if not wired:
            monkeypatch.setattr(h.store, "subscriber_role_binding", None)
        claimed = await h.store.claim_outbound_notice(notice_id, owner="claim-probe", lease_s=1, force=True)
        expected = SEAT_A if wired else SEAT_B
        assert claimed["recipient_stream_id"] == expected
        assert json.loads(claimed["metadata"])["root_generation"] == h.gen[expected]

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_desk_can_record_typed_notice_then_restore_its_default(tmp_path, monkeypatch):
    from outbound_notices import OutboundNoticeQueue

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "on"}, OPERATOR)
        digest = h.composite.front_desk_digest
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.front_desk_digest = digest
        queue.thread_ledger = ledger

        def no_legacy(*args):
            pytest.fail("a row-covered notice must not reach direct timing")

        monkeypatch.setattr(digest, "_disposition", no_legacy)
        wanted = {"lane": LANE, "kind": "notice", "detail": "gate_queue"}
        await ledger.request("subscription.set", wanted | {"timing": "record_only"}, OPERATOR)

        async def enqueue(identity, target=SEAT_A):
            await queue.enqueue(kind="gate_queue", dedupe_key=identity, tell_id=identity,
                                body="Gate update", recipient_stream_id=target,
                                metadata={"lane_id": LANE, "root_generation": h.gen[target]})
            return await queue.deliver_now(identity)

        assert not await enqueue("gate:record:quiet_window")
        assert h.inputs_at(SEAT_A) == 0
        await filing.tick()
        first = await h.store.outbound_notice_for_dedupe("gate:record:quiet_window")
        assert json.loads(first["metadata"])["delivery_disposition"] == "record_only"
        await enqueue("gate:explicit-lead:quiet_window", target=SEAT_B)
        assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(SEAT_A) == 0

        assert (await ledger.request("subscription.remove", wanted, OPERATOR))["removed"]
        await enqueue("gate:default:quiet_window")
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("stored", ["off", "on"], ids=["stored-off", "switched"])
@pytest.mark.parametrize("producer", ["gate_queue", "guidelines"])
def test_desk_timing_commits_before_native_input(tmp_path, monkeypatch, stored, producer):
    """Journey: a desk notice or inline tell takes its timing from the rows, committed before native input.

    A stored off from before the traffic is not in effect: the rows still decide."""
    from assistant_guidelines import AssistantGuidelines, DELIVERY_TOKEN
    from capacity_retry import CapacityRetry
    from front_desk_digest import WAKE_TOKEN
    from outbound_notices import OutboundNoticeQueue

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        digest = h.composite.front_desk_digest
        digest.thread_ledger = ledger
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.front_desk_digest = digest
        queue.thread_ledger = ledger
        CapacityRetry(h.store, h.sessions, h.comms, h.comms.hosts)
        h.comms.guidelines = AssistantGuidelines(h.store, h.composite, None, h.comms)
        paste = h.tmux.paste

        async def native_input(name, text):
            assert not await h.store.submit(lambda conn: conn.in_transaction)
            await paste(name, text)
            await h.store.append_session_event(SEAT_A, {
                "stream_id": SEAT_A, "session_id": h.gen[SEAT_A], "provider": "claude",
                "kind": "USER", "text": text,
            }, identity="desk-timing-fixture-input", limit=500)

        monkeypatch.setattr(h.tmux, "paste", native_input)

        if stored == "on":
            await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "on"}, OPERATOR)
        else:
            def store_off(conn):
                with conn:
                    conn.execute("INSERT INTO kv(k,v) VALUES (?,'off') ON CONFLICT(k) DO UPDATE SET v='off'",
                                 (SUBSCRIBER_TIMING,))
            await h.store.submit(store_off)

        watermark = await h.comms.submission_proof.watermark(SEAT_A)
        if producer == "gate_queue":
            identity = "gate:gate-desk-proof-fixture:quiet_window"
            body = f"[pentacle-notice:{identity}]\nGate gate-desk-proof-fixture is waiting for its window."
            await queue.enqueue(kind=producer, dedupe_key=identity, tell_id=identity, body=body,
                                recipient_stream_id=SEAT_A, metadata={})
            ok = await queue.deliver_now(identity)
            notice = await h.store.outbound_notice_for_dedupe(identity)
            assert ok, notice["last_error"]
        else:
            identity = "guidelines:desk-proof-fixture"
            await h.comms.tell({
                "to_stream_id": SEAT_A, "from_stream_id": "daemon:guidelines",
                "text": "[role baseline: assistant]\nFixture guideline update.", "tell_id": identity,
                "sanitize": True, "_front_desk_wake_token": WAKE_TOKEN,
                "_guidelines_token": DELIVERY_TOKEN, "_guidelines_role": "front_desk",
                "_guidelines_generation": h.gen[SEAT_A],
            })

        receipt = await h.store.get_tell_delivery(identity)
        assert receipt["reply"]["submission_confirmed"]
        assert not await h.store.submit(lambda conn: conn.in_transaction)
        assert h.inputs_at(SEAT_A) == 1
        _, wire = h.tmux.inputs[0]
        proof = await h.comms.submission_proof.lookup(SEAT_A, expected_text=wire, watermark=watermark)
        assert proof.proven
        if producer == "gate_queue":
            assert receipt["delivery"]["proof_event_id"] == proof.event_id

        def timing_rows(conn):
            return conn.execute("SELECT reply_state FROM v2_thread_filing_state "
                                "WHERE source LIKE 'delivery_cutover:%timing:notice'").fetchall()

        rows = await h.store.read_feature(timing_rows)
        choice, = [json.loads(row["reply_state"]) for row in rows]
        assert choice["decision"]["timing"] == "immediate"
        assert [choice["decision"]["seat"], "immediate"] == choice["legacy"]
        assert "comparison" not in choice

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_desk_named_wakes_use_typed_immediate_defaults(tmp_path, monkeypatch):
    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_cutover import recorded

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "on"}, OPERATOR)
        digest = h.composite.front_desk_digest
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.front_desk_digest = digest
        queue.thread_ledger = ledger

        def no_legacy(*args):
            pytest.fail("a typed wake must not reach direct tell timing")

        monkeypatch.setattr(digest, "_disposition", no_legacy)
        for kind in ("wake", "wake_urgent"):
            identity = f"wake-test:{kind}"
            await queue.enqueue(kind=kind, dedupe_key=identity, tell_id=identity,
                                body="Timed directive", recipient_stream_id=SEAT_A,
                                metadata={"owner_generation": h.gen[SEAT_A]})
            await queue.deliver_now(identity)
            subject = ("notice", "", identity)
            saved = await h.store.read_feature(lambda conn: recorded(conn, "desk_timing", subject))
            assert saved["decision"]["timing"] == "immediate"
            assert saved["decision"]["seat"] == [SEAT_A, h.gen[SEAT_A]]
        assert h.inputs_at(SEAT_A) == 2

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("matching_requester", [True, False])
def test_desk_ruling_timing_requires_exact_recorded_requester(tmp_path, matching_requester):
    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_cutover import audit, desk_notice_timing, recorded

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "on"}, OPERATOR)
        requester = SEAT_A if matching_requester else SEAT_B
        rid = "exact-desk-ruling"

        def persist(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_lane_rulings (
                    ruling_request_id,request_key,action,intent_digest,intent_json,
                    requester_stream_id,requester_generation,authority_stream_id,authority_generation,
                    created_at,deadline,state,ruling
                ) VALUES (?,?,'session_close','fixture','{}',?,?,?,?,100,200,'done','approve')""",
                    (rid, rid, requester, h.gen[requester], SENDER, h.gen[SENDER]))
                conn.execute("""INSERT INTO v2_assistant_lane_ruling_audit (
                    ruling_request_id,event,actor_stream_id,actor_generation,detail,created_at
                ) VALUES (?,'ruling',?,?,'{}',101)""", (rid, SENDER, h.gen[SENDER]))

        await h.store.submit(persist)
        identity = f"assistant-lane-ruling-result:{rid}"
        metadata = {"authority_generation": h.gen[requester]}
        queue = OutboundNoticeQueue(h.store, h.comms)
        row = await queue.enqueue(kind="assistant_lane_ruling_result", dedupe_key=identity, tell_id=identity,
                                  body="Result body is not used for policy", recipient_stream_id=SEAT_A,
                                  metadata=metadata)
        subject = ("ruling", "", rid)
        seat = SEAT_A, h.gen[SEAT_A]
        decision = await ledger.write(lambda conn: desk_notice_timing(conn, row, metadata, seat, "immediate"))
        assert not await h.store.submit(lambda conn: conn.in_transaction)
        if matching_requester:
            assert decision == ("immediate", subject)
            saved = await h.store.read_feature(lambda conn: recorded(conn, "desk_timing", subject))
            assert json.loads(saved["decision"]["rule"])[3:5] == ["ruling", "session_close:approve"]
        else:
            assert decision is None
            assert (await h.store.read_feature(audit))["desk_timing"]["abstentions"] == [
                {"delivery_id": identity, "reason": "ruling_requester_mismatch"},
            ]

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_keyless_peer_tells_keep_the_legacy_held_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "on"}, OPERATOR)
        h.composite.front_desk_digest.thread_ledger = ledger
        message = {"to_stream_id": SEAT_A, "from_stream_id": SENDER, "_auth_context": h.peer(),
                   "text": "Routine fixture progress"}
        first = await h.comms.tell(dict(message))
        second = await h.comms.tell(dict(message))
        assert first["tell_id"] != second["tell_id"]
        assert first["front_desk_hold_id"] == second["front_desk_hold_id"]
        assert len(await h.holds()) == 1
        assert h.inputs_at(SEAT_A) == 0

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("same_target", [False, True])
def test_failed_report_reaches_parent_and_lane_owner_once(tmp_path, same_target):
    from ledger import child_report_ready_tell_id
    from thread_request import delivery_id

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("setting.set", {"name": PARENT_REPORT, "value": "on"}, OPERATOR)
        h.server.ledger = Ledger(h.store, sessions=h.sessions)
        parent = SEAT_B if same_target else SEAT_A

        def bind_parent(conn):
            with conn:
                conn.execute("UPDATE sessions SET parent_stream_id=? WHERE host || ':' || session_name=?",
                             (parent, SENDER))

        await h.store.submit(bind_parent)
        await h.sessions.refresh()
        identity = "placed-failure-report"
        response = await h.server._on_report({
            "type": "report", "from_stream_id": SENDER, "report_id": identity,
            "msg_id": 0, "status": "error", "reason": "fixture failure",
            "summary": "A placed failure for the current lane owner",
            "findings": [], "no_findings": True,
            "next_action": "Read the recorded result", "_auth_context": h.peer(),
        })
        assert response["durability_ack"]
        subject = ("report", SENDER, identity)
        current = await _carriers(h, subject)
        expected = {parent: child_report_ready_tell_id(identity)}
        if not same_target:
            expected[SEAT_B] = delivery_id(subject, "lane_owner")
        assert len(current) == len(expected)
        assert {seat: meta.get("logical_delivery_id") or child_report_ready_tell_id(identity)
                for kind, seat, meta in current if kind == "thread_delivery"} == expected

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_resolved_reminder_uses_existing_input_fence(tmp_path, monkeypatch, tracking_clock):
    from test_operator_wait_blocked_idle import FD, seed_blocked
    from test_work_item_reminder_routing import LEAD, record_recipient_input, sweep
    from test_work_item_tracking import instance
    from test_work_lane_alert_sink import adopt
    from thread_delivery_shadow import DeliveryShadow
    from thread_ledger import ThreadLedger

    async with instance(tmp_path) as harness:
        lane = await adopt(harness, kind="stale")
        ledger = ThreadLedger(harness.store, harness.composite, shadow=DeliveryShadow())
        await ledger.initialize()
        for switch in ("thread.filing.enabled", SUBSCRIPTIONS):
            await ledger.request("setting.set", {"name": switch, "value": "on"}, OPERATOR)
        inputs = record_recipient_input(harness, monkeypatch)
        await seed_blocked(harness, tracking_clock[0])
        await sweep(harness, tracking_clock)

        def read(conn):
            return [dict(row) for row in conn.execute("""SELECT * FROM v2_outbound_notices
                WHERE kind='thread_delivery' AND json_extract(metadata,'$.tracking_resolved')=1""")]

        pending, = await harness.store.read_feature(read)
        assert pending["recipient_stream_id"] == LEAD
        claimed = await harness.store.claim_outbound_notice(
            pending["notice_id"], owner=harness.queue.owner, lease_s=harness.queue.config.lease_s, force=True)
        await harness.store.apply_work_lane_operation(
            stream_id="fixture:assistant", request_id="retire-current-lead", operation="set_lead", lane_id=lane["lane_id"],
            expected_lane_version=lane["version"], payload={"lead": None}, actor_stream_id=FD,
            actor_generation=harness.origin["session_generation"], binding_name=harness.composite.config.name,
            env_binding=harness.composite._env_binding(),
        )
        assert await harness.queue._deliver_claimed(claimed) == "retry"
        assert inputs == []
        assert await harness.queue.deliver_now(pending["notice_id"])
        assert [recipient for recipient, _ in inputs] == [FD]
        current, = await harness.store.read_feature(read)
        assert current["notice_id"] == pending["notice_id"] and current["delivered_at"]


@pytest.mark.parametrize("condition", ["working_lead", "callback_error"])
def test_held_role_members_keep_the_existing_deadline(tmp_path, monkeypatch, condition):
    import time
    from types import SimpleNamespace

    from outbound_notices import OutboundNoticeQueue
    import thread_tags as tags

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        for switch in ("thread.delivery.request.enabled", SUBSCRIBER_TIMING):
            await ledger.request("setting.set", {"name": switch, "value": "on"}, OPERATOR)
        await ledger.request("rows.set", {
            "lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake",
        }, {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]})
        await ledger.request("request", {"words": "Held role probe", "request_id": "held"}, h.peer())
        digest = h.composite.front_desk_digest
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.front_desk_digest = digest
        await digest.tick()
        identity, = digest.offers
        offer = digest.offers[identity]
        assert (offer["target"], offer["generation"]) == (SEAT_B, h.gen[SEAT_B])
        if condition == "working_lead":
            h.sessions.apply_live(SEAT_B, working=True)
        else:
            def failed_check(*args):
                raise RuntimeError("attachment add-on unavailable")

            monkeypatch.setattr(h.store, "attachment_intent_check", failed_check)
        inputs = []

        async def paste(name, text, *, on_enter=None, **kwargs):
            inputs.append(text)
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(SEAT_B, {
                "stream_id": SEAT_B, "kind": "USER", "provider": "claude",
                "text": text, "timestamp": tags.timestamp(),
            }, identity=f"working-role-input-{len(inputs)}", limit=100)

        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_B)
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        monkeypatch.setattr(h.tmux, "paste", paste)
        receipt = await h.tell(to_stream_id=SEAT_B, tell_id="lead-trigger", text="Direct input control")
        direct, = inputs
        assert "Direct input control" in direct and "Held role probe" not in direct
        assert receipt["submission_attempts"] == 1

        await digest.tick(now=offer["deadline"] - 1)
        assert identity not in await h.store.list_outbound_notice_ids(force=True)
        await digest.tick(now=offer["deadline"] + 1)
        assert await queue.deliver_now(identity)
        assert len(inputs) == 2 and "Held role probe" in inputs[-1]
        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["delivery_wake_paths"] == [
            {"lane": LANE, "path": "deadline", "batches": 1, "members": 1, "role": "lane_owner"},
        ]

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("notice", ["context_advisory", "screen_monitor", "wmi_daily_brief", "wmi_replay"])
def test_desk_inline_producer_uses_its_exact_timing_row(tmp_path, monkeypatch, notice):
    from screen_monitor_principal import ACTOR
    from thread_source_events import resolve

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "on"}, OPERATOR)
        digest = h.composite.front_desk_digest
        digest.thread_ledger = ledger
        message = {"to_stream_id": SEAT_A, "text": "Fixture typed notice"}
        if notice == "context_advisory":
            message["_notice_source"] = {"detail": notice, "subject_stream": SEAT_B}
        elif notice == "screen_monitor":
            message.update({"from_stream_id": ACTOR, "_auth_context": {
                "service_actor": ACTOR, "service_authenticated": True,
            }})
        else:
            actor = "fixture:wmi-daily-brief"
            message["from_stream_id"] = actor
            if notice == "wmi_replay":
                message["_service_ingress_actor"] = actor
                message["_wmi_brief_ingress_body"] = "GATE Retained authenticated brief"
            else:
                message["_auth_context"] = {"service_actor": actor, "service_authenticated": True}

        def no_legacy(*args):
            pytest.fail("typed notice reached the direct tell classifier")

        monkeypatch.setattr(digest, "_disposition", no_legacy)
        receipt = await h.comms.tell(message)
        if notice == "context_advisory":
            assert receipt["front_desk_disposition"] == "drop"
            assert not await h.holds() and h.inputs_at(SEAT_A) == 0
        else:
            assert h.inputs_at(SEAT_A) == 1
        await filing.tick()
        detail = "wmi_daily_brief" if notice == "wmi_replay" else notice
        identity = f"{detail}:{receipt['tell_id']}"
        source = await h.store.read_feature(lambda conn: resolve(conn, "notice", identity, ""))
        assert source.subject == ("notice", "", identity)
        audit = await ledger.request("audit", {}, OPERATOR)
        timing = audit["delivery_cutover"]["inline_timing"]
        assert timing["admitted"] == 1

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_switched_restart_notice_wakes_the_desk_like_its_blocker_header(tmp_path, monkeypatch):
    """Journey: the daemon restart notice reaches the bound desk with subscriber timing on."""
    import restart_notice

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "on"}, OPERATOR)
        h.composite.front_desk_digest.thread_ledger = ledger
        receipt = await h.comms.tell({
            "to_stream_id": SEAT_A, "tell_id": "restart-notice:fixture:47239:boot",
            "from_stream_id": restart_notice.FROM_STREAM_ID,
            "text": restart_notice.HEADER_PREFIX + "daemon_restart — fixture",
        })
        assert receipt.get("front_desk_disposition") != "hold"
        assert not await h.holds() and h.inputs_at(SEAT_A) == 1
        await filing.tick()
        audit = await ledger.request("audit", {}, OPERATOR)
        timing = audit["delivery_cutover"]["inline_timing"]
        assert (timing["admitted"], timing["agree"], timing["different"]) == (1, 1, 0)

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("edited", ["daemon_restart", "gate_queue", "screen_monitor", "wmi_daily_brief"])
def test_setting_seed_updates_only_the_old_exact_desk_defaults(tmp_path, edited):
    """Journey: the boot upgrade moves only the seeded next-wake defaults, including daemon_restart, and keeps an edited one."""
    import thread_subscription as subscriptions

    async def journey(h):
        ledger, _ = await setup_filing(h)
        old = {"daemon_restart", "gate_queue", "screen_monitor", "wmi_daily_brief"}
        ids = {detail: subscriptions._row_id("desk", "any", "", "notice", detail, True) for detail in old}

        def seed_legacy(conn):
            with conn:
                subscriptions.add_defaults(conn, [("desk", "notice", detail, "next_wake") for detail in old])
                conn.executemany(f"UPDATE {subscriptions.TABLE} SET timing=? WHERE id=?",
                                 [("record_only" if detail == edited else "next_wake", identity)
                                  for detail, identity in ids.items()])
                subscriptions.add_defaults(conn, [("desk", "notice", "watch", "next_wake")])

        await h.store.submit(seed_legacy)
        await ledger.initialize()
        rows = await h.store.read_feature(lambda conn: subscriptions.rows(conn, defaults=True))
        current = {row["detail"]: row["timing"] for row in rows
                   if row["role"] == "desk" and row["kind"] == "notice"}
        assert current["watch"] == "next_wake"
        assert {detail: current[detail] for detail in ids} == {
            detail: "record_only" if detail == edited else "immediate" for detail in ids
        }

    _run(tmp_path, journey, front_desk=True)


def test_restart_default_upgrade_leaves_the_desk_restart_row_alone(tmp_path):
    """Journey: the boot upgrade makes the seeded daemon_restart default immediate and leaves the desk's own row alone."""
    import thread_subscription as subscriptions

    async def journey(h):
        ledger, _ = await setup_filing(h)
        default = subscriptions._row_id("desk", "any", "", "notice", "daemon_restart", True)
        desk = subscriptions._row_id("desk", "all_led_lanes", "", "notice", "daemon_restart")

        def seed_legacy(conn):
            with conn:
                conn.execute(f"UPDATE {subscriptions.TABLE} SET timing='next_wake' WHERE id=?", (default,))
                subscriptions._save_desk_row(conn, {"lane": None, "kind": "notice", "detail": "daemon_restart",
                                                    "timing": "next_wake", "after_position": 0}, "desk", "fixture")

        await h.store.submit(seed_legacy)
        await ledger.initialize()
        rows = await h.store.read_feature(lambda conn: {row["id"]: dict(row) for row in conn.execute(
            f"SELECT * FROM {subscriptions.TABLE} WHERE id IN (?,?)", (default, desk))})
        assert rows[default]["timing"] == "immediate"
        assert (rows[desk]["timing"], rows[desk]["set_by"], rows[desk]["set_at"]) == ("next_wake", "desk", "fixture")

    _run(tmp_path, journey, front_desk=True)


def test_retained_resolved_tracking_escalation_can_rebuild_its_missing_primary_source(tmp_path):
    from outbound_notices import OutboundNoticeQueue
    from thread_source_events import resolve

    async def journey(h):
        await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        primary = "tracking:primary-pruned"
        desk_copy = primary + ":desk"
        row = await queue.enqueue(kind="thread_delivery", dedupe_key=desk_copy, tell_id=desk_copy,
                                  body="Desk escalation", recipient_stream_id=SEAT_A, metadata={
                                      "thread_subject": ["notice", "", desk_copy], "tracking_resolved": True,
                                      "lead_notice_id": primary, "occurrence": 1, "spec_id": "spec_fixture",
                                  })
        assert await h.store.read_feature(lambda conn: outbound_subjects(conn, row)) == (("notice", "", desk_copy),)
        filed = await h.store.read_feature(lambda conn: resolve(conn, "notice", primary, ""))
        assert filed is not None
        assert filed.subject == ("notice", "", primary) and filed.detail == "work_item_tracking"
        assert filed.pointer["notice_id"] == desk_copy and filed.pointer["lead_notice_id"] == primary

    _run(tmp_path, journey, front_desk=True)
