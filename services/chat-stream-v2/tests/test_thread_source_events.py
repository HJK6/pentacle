"""Report RPC, durable notice enqueue and peer receipt filing on the SQLite daemon.

The shared harness replaces pane I/O and provider proof time, on the supported
Python daemon runners. The control confirms the input was accepted or delivered
before checking the missing projection. The installed provider is outside this
fixture's boundary; its restart acceptance is recorded separately.
"""
import pytest

from ledger import Ledger
from outbound_notices import OutboundNoticeQueue
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR
from test_thread_peer_ingress import _bind_lane_lead, setup_filing

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize("status,kind,detail", [
    ("done", "report", "done"),
    ("progress", "report", "progress"),
    ("error", "failure", "report"),
    ("aborted", "failure", "report"),
])
def test_report_rpc_files_at_ingest_even_without_parent(tmp_path, status, kind, detail):
    async def body(h):
        ledger, _ = await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        report = dict(type="report", from_stream_id=SENDER, report_id="fixture-report",
                      msg_id=0, status=status, summary="Report source event fixture",
                      findings=[], no_findings=True, reason="fixture", next_action="continue",
                      _auth_context=h.peer())
        for _ in range(2):
            assert (await h.server._on_report(report))["durability_ack"]
        reports = await h.store.submit(lambda conn: conn.execute(
            "SELECT status,to_stream_id FROM v2_reports WHERE report_id='fixture-report'").fetchall())
        assert [tuple(row) for row in reports] == [(status, None)]
        assert not h.tmux.inputs
        event, = (await ledger.request("timeline", {"stream": SENDER}, OPERATOR))["entries"]
        assert (event["subject_kind"], event["subject_id"], event["entry_kind"], event["detail"]) == (
            "report", "fixture-report", kind, detail,
        )
        assert event["pointer"]["placement"]["work_item"] == MEMBER
        assert event["pointer"]["placement"]["lane"] == LANE

    _run(tmp_path, body, front_desk=True)


def test_tracking_escalation_files_the_original_notice_once(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        primary = dict(kind="work_item_tracking", dedupe_key="tracking:fixture",
                       recipient_stream_id=SEAT_B, body="Tracking reminder", tell_id="tracking:fixture",
                       metadata={"spec_id": MEMBER, "occurrence": "fixture"})
        assert (await queue.enqueue(**primary))["created"]
        assert not (await queue.enqueue(**primary))["created"]
        desk = primary | dict(dedupe_key="tracking:fixture:desk", tell_id="tracking:fixture:desk",
                              recipient_stream_id=SEAT_A, metadata={**primary["metadata"],
                                                                   "lead_notice_id": "tracking:fixture"})
        assert (await queue.enqueue(**desk))["created"]
        await filing.tick()
        event, = (await ledger.request("timeline", {"lane": LANE}, OPERATOR))["entries"]
        assert (event["entry_kind"], event["detail"]) == ("notice", "work_item_tracking")
        assert event["pointer"]["notice_id"] == "tracking:fixture"
        assert event["pointer"]["placement"]["work_item"] == MEMBER
        assert not h.tmux.inputs

    _run(tmp_path, body, front_desk=True)


def test_send_to_proved_bound_lead_with_parent_placement(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)

        def assign(conn):
            with conn:
                conn.execute("UPDATE sessions SET assigned_spec_id=NULL,parent_stream_id=? "
                             "WHERE host || ':' || session_name=?", (SEAT_A, SENDER))
                conn.execute("UPDATE sessions SET assigned_spec_id=? WHERE host || ':' || session_name=?",
                             (MEMBER, SEAT_A))

        await h.store.submit(assign)
        before = await h.send(request_id="before-bind", to_stream_id=SEAT_B, inbox=None)
        assert before["submission_confirmed"]
        await _bind_lane_lead(h, SEAT_B)
        after = await h.send(request_id="after-bind", to_stream_id=SEAT_B, inbox=None)
        assert after["submission_confirmed"] and h.inputs_at(SEAT_B) == 2
        await filing.tick()
        event, = (await ledger.request("timeline", {"stream": SEAT_B}, OPERATOR))["entries"]
        assert event["subject_id"] == "send:after-bind"
        assert event["pointer"]["recipient_generation"] == h.gen[SEAT_B]
        assert event["pointer"]["placement"] == {
            "work_item": MEMBER, "goal": GOAL, "lane": LANE, "basis": "parent", "unknown": None,
        }

    _run(tmp_path, body, front_desk=True)


def test_report_projection_failure_rolls_back_only_the_filing(tmp_path, monkeypatch):
    import thread_source_events as source_events

    async def body(h):
        ledger, filing = await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        report = dict(type="report", from_stream_id=SENDER, report_id="fallback-report",
                      msg_id=0, status="progress", summary="Report remains accepted when filing fails",
                      findings=[], no_findings=True, next_action="continue", _auth_context=h.peer())
        write = source_events._write_entry

        def fail_after_write(conn, entry):
            write(conn, entry)
            raise OSError("injected projection fault")

        with monkeypatch.context() as patch:
            patch.setattr(source_events, "_write_entry", fail_after_write)
            assert (await h.server._on_report(report))["durability_ack"]
        assert (await ledger.request("timeline", {"stream": SENDER}, OPERATOR))["entries"] == []
        audit = (await ledger.request("audit", {}, OPERATOR))["report_coverage"]
        assert (audit["ingested"], audit["filed"]) == (1, 0)
        await filing.tick()
        audit = (await ledger.request("audit", {}, OPERATOR))["report_coverage"]
        assert (audit["ingested"], audit["filed"], audit["placed"]) == (1, 1, 1)
        assert audit["by_status"] == {"progress": 1}

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("raw_kind,producer_id,metadata,detail,expected_id", [
    ("lane_digest", "fleet:fixture", {}, "fleet_snapshot", "fleet:fixture"),
    ("tree_idle", "idle:fixture", {}, "tree_idle", "idle:fixture"),
    ("work_item_tracking", "goal-tracking:fixture", {"goal_tracking": True, "epic_id": GOAL},
     "work_item_tracking", "goal-tracking:fixture"),
    ("front_desk_held", "error-alert:physical", {"error_alert_v1": True, "notification_id": "incident", "revision": 2},
     "error_alert", "error_alert:incident:2:0"),
    ("assistant_lane_ruling_result", "assistant-lane-ruling-overdue:r1:recipient", {"ruling_request_id": "r1"},
     "assistant_lane_ruling_overdue", "assistant-lane-ruling-overdue:r1"),
    ("assistant_lane_ruling_result", "assistant-lane-ruling:r1:overdue:g1", {"ruling_request_id": "r1"},
     "assistant_lane_ruling_overdue", "assistant-lane-ruling:r1:overdue"),
    ("assistant_lane_ruling_result", "advisor-session-failed:r1:target:g1", {},
     "advisor_session_failed", "advisor-session-failed:r1"),
    ("assistant_lane_ruling_result", "assistant-authority-lost:authority:g1:1", {},
     "assistant_authority_lost", "assistant-authority-lost:authority:g1:1"),
    ("assistant_lane_ruling_request", "assistant-lane-ruling:r1:g1", {"ruling_request_id": "r1"},
     "assistant_lane_ruling_request", "assistant_lane_ruling_request:r1"),
    ("assistant_composite_authority", "legacy-operation:fixture", {},
     "assistant_composite_authority", "legacy-operation:fixture"),
    ("assistant_composite_authority_request", "authority-request:fixture", {},
     "assistant_composite_authority_request", "authority-request:fixture"),
    ("wake", "wake:fixture", {}, "wake", "wake:fixture"),
    ("watch", "watch:fixture", {}, "watch", "watch:fixture"),
    ("wake_missed", "missed:fixture", {"wake_id": "wake"}, "wake_missed", "missed:fixture"),
    ("reconciler", "reconcile:fixture", {}, "reconciler", "reconcile:fixture"),
    ("owed_due", "owed:occurrence", {"owed_id": "owed"}, "owed_due", "owed:occurrence"),
    ("external_work_due", "xw:fixture", {"watch_id": "external", "episode": 3},
     "external_work_due", "xw:fixture"),
    ("account_pool_cap_warning", "account:pool:fixture", {}, "account_pool_cap_warning", "account:pool:fixture"),
    ("account_control_parent", "account:parent:fixture", {}, "account_control_parent", "account:parent:fixture"),
    ("account_cap_blocker", "account:blocker:fixture", {}, "account_cap_blocker", "account:blocker:fixture"),
    ("screen_lease_contended", "screen:contended", {}, "screen_lease_contended", "screen:contended"),
    ("screen_lease_revoked", "screen:revoked", {}, "screen_lease_revoked", "screen:revoked"),
    ("spawn_delivery_failed", "spawn:fixture", {}, "spawn_delivery_failed", "spawn:fixture"),
    ("send_swept", "sweep:fixture", {}, "send_swept", "sweep:fixture"),
    ("codex_capacity_exhausted", "capacity:fixture", {}, "codex_capacity_exhausted", "capacity:fixture"),
    ("heartbeat_silence", "heartbeat:fixture", {}, "heartbeat_silence", "heartbeat:fixture"),
    ("gate_queue", "gate:fixture:overrun", {}, "gate_queue", "gate:fixture:overrun"),
    ("dispatch_no_reply", "unanswered:fixture", {}, "dispatch_no_reply", "unanswered:fixture"),
    ("operator_close_children", "close-children-fixture", {}, "operator_close_children", "close-children-fixture"),
    ("status_card", "card:fixture", {}, "status_card", "card:fixture"),
    ("status_card_combined", "card-combined:fixture", {}, "status_card_combined", "card-combined:fixture"),
])
def test_typed_outbox_source_rebuild(tmp_path, raw_kind, producer_id, metadata, detail, expected_id):
    from thread_source_events import outbound_subjects

    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        fields = dict(kind=raw_kind, dedupe_key=producer_id, tell_id=producer_id,
                      recipient_stream_id=SEAT_A, body="Typed producer occurrence", metadata={**metadata, "lane_id": LANE})
        assert (await queue.enqueue(**fields))["created"]
        assert not (await queue.enqueue(**fields))["created"]
        await filing.tick()
        args = {"lane": LANE, "kind": "notice"}
        event, = (await ledger.request("timeline", args, OPERATOR))["entries"]
        assert (event["subject_id"], event["detail"], event["pointer"]["notice_id"]) == (expected_id, detail, producer_id)
        assert event["pointer"]["placement"]["lane"] == LANE

        def retarget_and_clear_projection(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET recipient_stream_id=? WHERE notice_id=?", (SEAT_B, producer_id))
                outbox = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (producer_id,)).fetchone()
                assert outbound_subjects(conn, outbox) == (("notice", "", expected_id),)
                conn.execute("DELETE FROM v2_thread_entries WHERE subject_kind='notice'")

        await h.store.submit(retarget_and_clear_projection)
        assert (await ledger.request("rebuild", {}, OPERATOR))["counts"] == {"notice": 1}
        rebuilt, = (await ledger.request("timeline", args, OPERATOR))["entries"]
        assert rebuilt["pointer"] == event["pointer"]

    _run(tmp_path, body, front_desk=True)


def test_outbox_wrappers_reuse_their_canonical_sources(tmp_path):
    import time

    from test_thread_filing import ruling_audit, seed_ruling
    from thread_source_events import outbound_subjects

    async def body(h):
        ledger, filing = await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        report = dict(type="report", from_stream_id=SENDER, report_id="wrapped", msg_id=0, status="error",
                      summary="A report wrapped for the next wake", findings=[], no_findings=True,
                      reason="fixture", next_action="continue", _auth_context=h.peer())
        assert (await h.server._on_report(report))["durability_ack"]
        def verdict(conn):
            with conn:
                seed_ruling(conn, "ruling-fixture", spec=MEMBER, requester=SENDER)
                audit_id = ruling_audit(conn, "ruling-fixture", verdict="approve")
                conn.execute("UPDATE v2_assistant_lane_ruling_audit SET created_at=? WHERE id=?",
                             (time.time(), audit_id))

        await h.store.submit(verdict)
        queue = OutboundNoticeQueue(h.store, h.comms)
        cases = {
            "report": ({"report_id": "wrapped"}, (("report", SENDER, "wrapped"),)),
            "notification_answer": ({"question_id": "q1"}, (("answer", "", "q1"),)),
            "spec_completion_subscription": ({"lane_event_id": "complete"}, (("spec_completion", "", "complete"),)),
            "front_desk_held": ({"thread_subject": ["tell", SEAT_B, "tell:blocker"]}, (("tell", SEAT_B, "tell:blocker"),)),
            "lane_digest": ({"front_desk_digest": True, "member_notice_ids": ["held"]}, ()),
            "assistant_lane_ruling_result": ({}, (("ruling", "", "ruling-fixture"),)),
        }
        for kind, (meta, _) in cases.items():
            identity = "assistant-lane-ruling-result:ruling-fixture" if kind == "assistant_lane_ruling_result" else kind
            assert (await queue.enqueue(kind=kind, tell_id=identity, dedupe_key=identity, recipient_stream_id=SEAT_A,
                                        body="Wrapper", metadata=meta))["created"]
        await filing.tick()

        def subjects(conn):
            rows = conn.execute("SELECT * FROM v2_outbound_notices").fetchall()
            return {row["kind"]: outbound_subjects(conn, row) for row in rows}

        assert await h.store.submit(subjects) == {kind: expected for kind, (_, expected) in cases.items()}
        entries = (await ledger.request("timeline", {"lane": LANE}, OPERATOR))["entries"]
        assert {(entry["entry_kind"], entry["detail"]) for entry in entries if entry["entry_kind"] != "delivery"} == {
            ("failure", "report"), ("ruling", "spawn:approve"),
        }

    _run(tmp_path, body, front_desk=True)



def test_error_alert_rebind_preserves_occurrence_not_recipient_key(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        cases = (
            ("first-physical-notice", SEAT_A, 1, False),
            ("rebound-physical-notice", SEAT_B, 1, False),
            ("awareness-notice", SEAT_B, 1, True),
            ("recovery-notice", SEAT_B, 2, False),
        )
        for identity, recipient, revision, awareness in cases:
            assert (await queue.enqueue(
                kind="error_alert", tell_id=identity, dedupe_key=identity, recipient_stream_id=recipient,
                body="Typed error alert", metadata={"error_alert_v1": True, "notification_id": "alert",
                    "revision": revision, "awareness": awareness, "spec_id": MEMBER},
            ))["created"]
        await filing.tick()
        args = {"lane": LANE, "kind": "notice"}
        entries = (await ledger.request("timeline", args, OPERATOR))["entries"]
        pointers = {entry["subject_id"]: entry["pointer"]["notice_id"] for entry in entries}
        assert pointers == {
            "error_alert:alert:1:0": "first-physical-notice",
            "error_alert:alert:1:1": "awareness-notice",
            "error_alert:alert:2:0": "recovery-notice",
        }
        assert (await ledger.request("rebuild", {}, OPERATOR))["counts"]["notice"] == 3

    _run(tmp_path, body, front_desk=True)

def test_inline_typed_notice_rebuilds_from_tell_receipt(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        identity = "restart-notice:fixture"
        assert (await h.comms.tell({"to_stream_id": SEAT_A, "tell_id": identity,
                                    "from_stream_id": "daemon:restart-notice", "text": "Daemon restarted"}
                                   ))["submission_confirmed"]
        assert (await h.tell(to_stream_id=SEAT_A, tell_id="restart-notice:peer-copy",
                             text="GATE Daemon restarted"))["submission_confirmed"]
        await filing.tick()
        result = await ledger.request("tags", {"subject": "notice:daemon_restart:" + identity}, OPERATOR)
        assert result["subject"] == ["notice", "", "daemon_restart:" + identity]
        rebuilt = await ledger.request("rebuild", {}, OPERATOR)
        assert rebuilt["counts"] == {"notice": 1, "tell": 1} and not rebuilt["missing"]

    _run(tmp_path, body, front_desk=True)


def test_own_lane_and_parent_are_first_filing_defaults_without_new_subscription(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)

        def unset_assignment(conn):
            with conn:
                conn.execute("UPDATE sessions SET assigned_spec_id=NULL,parent_stream_id=? "
                             "WHERE host || ':' || session_name=?", (SEAT_B, SENDER))

        await h.store.submit(unset_assignment)
        await ledger.request("subscription.set", {"all_led_lanes": True, "kind": "tell", "detail": "blocker",
                                                   "timing": "immediate"}, OPERATOR)
        assert (await h.tell(tell_id="fallback-blocker", to_stream_id=SEAT_B,
                             text="BLOCKER Parent lane places this source"))["submission_confirmed"]
        assert (await h.tell(tell_id="lead-tell", to_stream_id=SEAT_A, from_stream_id=SEAT_B,
                             _auth_context=h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B]),
                             text="GATE This lead uses its lane"))["submission_confirmed"]
        await filing.tick()
        entries = (await ledger.request("timeline", {"lane": LANE, "kind": "tell"}, OPERATOR))["entries"]
        assert {entry["subject_id"]: entry["pointer"]["placement"]["basis"] for entry in entries} == {
            "tell:fallback-blocker": "parent", "tell:lead-tell": "own_lane",
        }
        assert not await h.store.list_outbound_notice_ids(limit=10, force=True)

    _run(tmp_path, body, front_desk=True)


def test_source_only_audit_reconciles_retained_notices(tmp_path, monkeypatch):
    import time

    import thread_tags as tags

    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)

        async def paste(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            h.tmux.inputs.append((name, text))
            identity = f"source-audit-{len(h.tmux.inputs)}"
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        start = tags.timestamp(tags.instant(tags.timestamp()).replace(microsecond=0))
        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
            patch.setattr(h.tmux, "paste", paste)
            for key, kind in (("typed-wake", "wake"), ("unclassified", "fixture_unclassified")):
                await queue.enqueue(kind=kind, dedupe_key=key, tell_id=key, recipient_stream_id=SEAT_A,
                                    body="Wake now", metadata={"lane_id": LANE})
                assert await queue.deliver_now(key)
        assert (await h.comms.tell({"to_stream_id": SEAT_A, "tell_id": "restart-notice:audit",
                                    "from_stream_id": "daemon:restart-notice", "text": "Daemon restarted"}
                                   ))["submission_confirmed"]
        await filing.tick()
        result = await ledger.request("audit", {"since": start}, OPERATOR)
        coverage = result["notice_coverage"]
        groups = {group["path"]: group for group in coverage["groups"]}
        assert h.inputs_at(SEAT_A) == sum(group["total"] for group in groups.values()) == 3
        assert groups["wake"]["filed"] == groups["wake"]["placed"] == 1
        assert groups["daemon_restart"]["filed"] == 1
        assert groups["fixture_unclassified"]["filed"] == 0
        assert groups["fixture_unclassified"]["reasons"] == {"notice_source_unclassified": 1}
        assert coverage["native_gaps"] == {"startup_prompt": 0, "heartbeat_paste": 0}

    _run(tmp_path, body, front_desk=True)
