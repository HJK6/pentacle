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
from thread_source_events import NOTICE_KINDS, outbound_subjects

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
        events = {event["subject_id"]: event for event in
                  (await ledger.request("timeline", {"lane": LANE}, OPERATOR))["entries"]}
        assert {key: event["detail"] for key, event in events.items()} == {
            "tracking:fixture": "work_item_tracking", "tracking:fixture:desk": "work_item_tracking_desk",
        }
        assert all(event["entry_kind"] == "notice" and event["pointer"]["notice_id"] == key
                   and event["pointer"]["placement"]["work_item"] == MEMBER for key, event in events.items())
        assert events["tracking:fixture:desk"]["pointer"]["lead_notice_id"] == "tracking:fixture"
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
    *(("assistant_lane_ruling_result", f"authority-restore:{event}:episode:1", {},
       event, f"authority-restore:{event}:episode:1") for event in (
        "authority_restore_exhausted", "authority_restore_inhibited", "authority_restore_ineligible",
        "authority_restore_rate_limited", "authority_restore_unresolved",
    )),
    ("assistant_lane_ruling_result", "authority-restore:authority_restored:episode:1", {},
     "assistant_authority_restored", "authority-restore:authority_restored:episode:1"),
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
    # Append cases so pytest's positional IDs for existing metadata stay stable.
    *(("assistant_lane_ruling_result", f"assistant-lane-ruling-{event}:r1:fixture", {},
       f"assistant_lane_ruling_{event}", f"assistant-lane-ruling-{event}:r1:fixture")
      for event in ("withdrawn", "unruled", "unproven")),
    ("assistant_lane_ruling_result", "advisor-answer:r1:fixture", {}, "advisor_answer", "advisor-answer:r1:fixture"),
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
        assert (await ledger.request("rebuild", {}, OPERATOR))["counts"]["notice"] == 1
        rebuilt, = (await ledger.request("timeline", args, OPERATOR))["entries"]
        assert rebuilt["pointer"] == event["pointer"]

    _run(tmp_path, body, front_desk=True)


def test_outbox_wrappers_reuse_their_canonical_sources(tmp_path):
    import time

    from test_thread_filing import insert_lane_event, ruling_audit, seed_ruling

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
                insert_lane_event(conn, "complete")

        await h.store.submit(verdict)
        queue = OutboundNoticeQueue(h.store, h.comms)
        cases = {
            "report": ({"report_id": "wrapped"}, (("report", SENDER, "wrapped"),)),
            "assistant_composite_authority": ({"completion_report_id": "wrapped"}, (("report", SENDER, "wrapped"),)),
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



@pytest.mark.parametrize("subject", [
    ("answer", "", "question-id"),
    ("delivery", "", "logical-delivery-id"),
    ("direct_message", SEAT_B, "send-request-id"),
    ("direct_reply", SEAT_B, "42"),
    ("heartbeat_failure", SEAT_B, "failure-id"),
    ("heartbeat_run", SEAT_B, "timer-run-id"),
    ("notice", "", "notice-occurrence-id"),
    ("operator_message", "assistant:fixture", "input-id"),
    ("publication", "assistant:fixture", "publication-key"),
    ("question", "", "question-id"),
    ("report", SEAT_B, "report-id"),
    ("request", SEAT_B, "assistant-request-id"),
    ("ruling", "", "ruling-request-id"),
    ("spec_change", "", "spec_example__one@" + "a" * 40),
    ("spec_completion", "", "lane-completion-event-id"),
    ("tell", SEAT_B, "tell:tell-id"),
])
def test_outbox_explicit_source_triple(subject):
    row = {"kind": "thread_delivery", "metadata": {"thread_subject": list(subject)}}
    assert outbound_subjects(None, row) == (subject,)


@pytest.mark.parametrize("kind", sorted(NOTICE_KINDS - {"assistant_lane_ruling_request"}))
def test_outbox_notice_uses_producer_occurrence_key(kind):
    row = {"kind": kind, "metadata": {}, "dedupe_key": "producer-occurrence", "notice_id": "physical-copy"}
    assert outbound_subjects(None, row) == (("notice", "", "producer-occurrence"),)


@pytest.mark.parametrize("case", ["no-event", "no-publication", "two-publications", "wrong-lane", "not-complete"])
def test_outbox_lane_source_requires_exact_unique_publication_or_completion(tmp_path, case):
    import json

    from test_thread_filing import insert_lane_event

    async def body(h):
        def resolve(conn):
            with conn:
                if case == "not-complete":
                    insert_lane_event(conn, "legacy", lane=LANE, status="in_progress")
                elif case != "no-event":
                    insert_lane_event(conn, "legacy", lane=LANE, operation="update",
                                      update_kind="milestone", publication=41)
                for number in range({"two-publications": 2, "wrong-lane": 1}.get(case, 0)):
                    lane = "unrelated-lane" if case == "wrong-lane" else LANE
                    payload = {"lane_update": {"lane_id": lane, "source": {"id": "legacy"},
                                               "summary": "Fixture", "kind": "milestone"}}
                    conn.execute("""INSERT INTO v2_assistant_composite_publications
                        (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,
                         publish_kind,event_id,created_at) VALUES (?,'fixture:assistant','fixture',?,'',
                         'lane_update',41,'2026-01-02T00:00:00Z')""", (f"publication-{number}", json.dumps(payload)))
                row = {"kind": "front_desk_held", "metadata": {"lane_event_id": "legacy"}}
                return outbound_subjects(conn, row)

        assert await h.store.submit(resolve) == ()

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
    import json

    from thread_delivery_events import SourceJoins
    from thread_filing import ThreadLedgerFiling
    from thread_source_events import inline_subject, outbound_subjects

    async def body(h):
        ledger, _ = await setup_filing(h)
        filing = ThreadLedgerFiling(ledger, delivery_sources=SourceJoins(outbound_subjects, inline_subject))
        identity = "restart-notice:fixture"

        def delivery_sources(conn):
            row = conn.execute("SELECT pointer_json FROM v2_thread_entries WHERE subject_kind='delivery' "
                               "AND subject_id=?", ("tell:" + identity,)).fetchone()
            return json.loads(row[0])["sources"]
        assert (await h.comms.tell({"to_stream_id": SEAT_A, "tell_id": identity,
                                    "from_stream_id": "daemon:restart-notice", "text": "Daemon restarted"}
                                   ))["submission_confirmed"]
        assert (await h.tell(to_stream_id=SEAT_A, tell_id="restart-notice:peer-copy",
                             text="GATE Daemon restarted"))["submission_confirmed"]
        await filing.tick()
        result = await ledger.request("tags", {"subject": "notice:daemon_restart:" + identity}, OPERATOR)
        assert result["subject"] == ["notice", "", "daemon_restart:" + identity]
        assert await h.store.read_feature(delivery_sources) == [result["subject"]]
        rebuilt = await ledger.request("rebuild", {}, OPERATOR)
        assert rebuilt["counts"] == {"notice": 1, "tell": 1, "delivery": 2}
        assert not rebuilt["missing"]
        assert await h.store.read_feature(delivery_sources) == [result["subject"]]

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
        audit = await ledger.request("audit", {}, OPERATOR)
        assert {row["recipient_stream_id"]: row["placement_bases"]
                for row in audit["input_source_coverage"]["groups"]} == {
            SEAT_A: {"own_lane": 1}, SEAT_B: {"parent": 1},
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
        assert "retained notice source coverage" in result["text"]
        assert "retained input source coverage" in result["text"]
        assert "delivery coverage" in result["text"]

    _run(tmp_path, body, front_desk=True)


def test_combined_thread_audit_counts_physical_coverage_and_named_gaps(tmp_path, monkeypatch):
    import time

    from thread_delivery_events import SourceJoins
    from thread_filing import ThreadLedgerFiling
    from thread_source_events import inline_subject, outbound_subjects
    import thread_tags as tags

    async def body(h):
        ledger, _ = await setup_filing(h)
        filing = ThreadLedgerFiling(ledger, delivery_sources=SourceJoins(outbound_subjects, inline_subject))
        h.comms.front_desk_digest = h.composite.front_desk_digest
        queue = OutboundNoticeQueue(h.store, h.comms)
        async def paste(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            h.tmux.inputs.append((name, text))
            identity = f"combined-audit-{len(h.tmux.inputs)}"
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        start = tags.timestamp(tags.instant(tags.timestamp()).replace(microsecond=0))
        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
            patch.setattr(h.tmux, "paste", paste)
            for key, kind in (("typed-wake", "wake"), ("unclassified", "fixture_unclassified"), ("old-wake", "wake")):
                await queue.enqueue(kind=kind, dedupe_key=key, tell_id=key, recipient_stream_id=SEAT_A,
                                    body="Wake now", metadata={"lane_id": LANE})
                assert await queue.deliver_now(key)

        def remove_legacy_routing(conn):
            with conn:
                conn.execute("""UPDATE v2_tell_deliveries
                    SET reply=json_remove(reply,'$.delivery.front_desk_delivery','$.delivery.outbound_notice_id')
                    WHERE tell_id='old-wake'""")

        await h.store.submit(remove_legacy_routing)
        assert (await h.server._on_tell({
            "to_stream_id": SEAT_A, "text": "GATE Operator tell", "tell_id": "operator-gap",
            "_auth_context": {"operator_authenticated": True, "operator_principal": "operator:fixture"},
        }))["submission_confirmed"]
        assert (await h.server._on_tell({
            "to_stream_id": SEAT_A, "text": "GATE An untyped service tell", "tell_id": "service-gap",
            "_auth_context": {"service_authenticated": True, "service_actor": "service:fixture"},
        }))["submission_confirmed"]
        await filing.tick()
        result = await ledger.request("audit", {"since": start}, OPERATOR)
        coverage = result["delivery_coverage"]
        groups = {(group["path"], group["sender_kind"], group["notice_kind"]): group for group in coverage["groups"]}
        assert ("outbox", "unknown", "wake") in groups, result["text"]
        filed = groups["outbox", "unknown", "wake"]
        assert (filed["total"], filed["source_filed"], filed["delivery_filed"], filed["both_filed"],
                filed["placed"]) == (1, 1, 1, 1, 1)
        assert groups["outbox", "unknown", "fixture_unclassified"]["delivery_filed"] == 1
        assert groups["unattributed", "unknown", "wake"]["delivery_filed"] == 0
        assert coverage["unattributed_by_notice_kind"] == {"wake": 1}
        assert groups["tell", "service", None]["service_id"] == "service:fixture"
        assert groups["tell", "operator", None]["reasons"]["operator_tell_source_out_of_scope"] == 1
        assert h.inputs_at(SEAT_A) == sum(group["total"] for group in groups.values()) == 5
        assert "unattributed notice kind wake 1" in result["text"]
        assert "source gap operator_tell_source_out_of_scope 1" in result["text"]
        assert "source gap untyped_service_tell_source_out_of_scope 1" in result["text"]
        assert "native startup prompt gap 0" in result["text"]
        assert "heartbeat paste gap confirmed 0, uncertain 0" in result["text"]

    _run(tmp_path, body, front_desk=True)


def test_timed_wakes_file_both_producer_occurrences(tmp_path, monkeypatch):
    import json
    import time

    import thread_tags as tags

    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)

        async def pane_echo(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            h.tmux.inputs.append((name, text))
            identity = f"wake-proof-{len(h.tmux.inputs)}"
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        for urgent in (False, True):
            await h.store.register_watch_wake("wake", SEAT_A, h.gen[SEAT_A], {
                "request_id": f"wake-{urgent}", "due_at": 110 + urgent, "note": "Resume", "urgent": urgent,
            }, now=100)
        assert await h.store.evaluate_watch_wake({}, now=111) == 2
        assert await h.store.evaluate_watch_wake({}, now=113) == 0
        rows = await h.store.submit(lambda conn: dict(conn.execute(
            "SELECT kind,notice_id FROM v2_outbound_notices WHERE kind IN ('wake','wake_urgent')")))
        assert set(rows) == {"wake", "wake_urgent"}
        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
            patch.setattr(h.tmux, "paste", pane_echo)
            for identity in rows.values():
                assert await queue.deliver_now(identity)
        assert h.inputs_at(SEAT_A) == 2
        await filing.tick()
        await ledger.shadow.task
        recorded = await h.store.read_feature(lambda conn: {
            row[0]: json.loads(row[1])["decisions"] for row in conn.execute(
                "SELECT subject_id,observation FROM v2_thread_delivery_shadow WHERE subject_kind='notice'"
            )
        })
        for identity in rows.values():
            [observed] = recorded[identity]
            assert observed["rule"] == "timed_wake"
            assert observed["recipient"] == [SEAT_A, h.gen[SEAT_A]]
            assert observed["delivery_id"] == identity
        audit = await ledger.request("audit", {}, OPERATOR)
        groups = {group["path"]: group for group in audit["notice_coverage"]["groups"]}
        assert groups["wake"]["filed"] == 1
        assert groups["wake_urgent"]["filed"] == 1
        for identity in rows.values():
            result = await ledger.request("tags", {"subject": f"notice:{identity}"}, OPERATOR)
            assert result["subject"] == ["notice", "", identity]
        assert (await ledger.request("rebuild", {}, OPERATOR))["counts"]["notice"] == 2

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("clear_projection", [False, True])
def test_tracking_rebuild_uses_retained_desk_copy(tmp_path, clear_projection):
    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        for identity, target, metadata in (
            ("track-primary", SEAT_B, {"spec_id": MEMBER}),
            ("track-copy", SEAT_A, {"spec_id": MEMBER, "lead_notice_id": "track-primary"}),
        ):
            assert (await queue.enqueue(kind="work_item_tracking", dedupe_key=identity, tell_id=identity,
                                        recipient_stream_id=target, body="Tracking reminder",
                                        metadata=metadata))["created"]
        await filing.tick()
        target = {"lane": LANE, "kind": "notice"}
        before = {entry["subject_id"]: entry for entry in
                  (await ledger.request("timeline", target, OPERATOR))["entries"]}
        assert set(before) == {"track-primary", "track-copy"}
        assert before["track-primary"]["pointer"]["notice_id"] == "track-primary"

        def remove_original(conn):
            with conn:
                conn.execute("DELETE FROM v2_outbound_notices WHERE notice_id='track-primary'")
                if clear_projection:
                    conn.execute("DELETE FROM v2_thread_entries WHERE subject_id='track-primary'")
                assert conn.execute("SELECT count(*) FROM v2_thread_tags WHERE subject_id='track-primary'").fetchone()[0]

        await h.store.submit(remove_original)
        result = await ledger.request("rebuild", {}, OPERATOR)
        after = {entry["subject_id"]: entry for entry in
                 (await ledger.request("timeline", target, OPERATOR))["entries"]}
        assert set(after) == {"track-primary", "track-copy"}
        assert not result["missing"]
        assert after["track-copy"]["detail"] == "work_item_tracking_desk"
        assert after["track-primary"]["pointer"]["notice_id"] == "track-copy"
        assert after["track-primary"]["pointer"]["placement"] == before["track-primary"]["pointer"]["placement"]

    _run(tmp_path, body, front_desk=True)


def test_audit_keeps_legacy_send_separate_from_proved_peer(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        for identity, auth in (("unproved-send", {}), ("proved-send", h.peer())):
            receipt = await h.send(request_id=identity, to_stream_id=SEAT_A, inbox=None, _auth_context=auth)
            assert receipt["submission_confirmed"]
        assert h.inputs_at(SEAT_A) == 2
        await filing.tick()
        result = await ledger.request("audit", {}, OPERATOR)
        assert result["peer_ingress"]["total"] == 2
        groups = {row["sender_kind"]: row for row in result["input_source_coverage"]["groups"]}
        assert (groups["peer"]["filed"], groups["peer"]["total"]) == (1, 1)
        assert groups["legacy"]["filed"] == 0
        assert groups["legacy"]["reasons"] == {"legacy_send_source_unproved": 1}

    _run(tmp_path, body, front_desk=True)


def test_audit_lead_cohort_uses_each_tells_own_recipient_proof(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        assert (await h.tell(tell_id="pre-bind", to_stream_id=SEAT_B, text="GATE Before lead binding"))[
            "submission_confirmed"]
        await _bind_lane_lead(h, SEAT_B)
        assert (await h.tell(tell_id="post-bind", to_stream_id=SEAT_B, text="GATE After lead binding"))[
            "submission_confirmed"]
        assert h.inputs_at(SEAT_B) == 2
        markers = await h.store.submit(lambda conn: dict(conn.execute("""SELECT tell_id,
            json_extract(reply,'$.delivery.lane_lead_binding.generation') FROM v2_tell_deliveries""")))
        assert markers == {"pre-bind": None, "post-bind": h.gen[SEAT_B]}
        await filing.tick()
        rows = (await ledger.request("timeline", {"stream": SEAT_B}, OPERATOR))["entries"]
        assert {row["subject_id"] for row in rows} == {"tell:pre-bind", "tell:post-bind"}
        audit = await ledger.request("audit", {}, OPERATOR)
        groups = {group["cohort"]: group for group in audit["input_source_coverage"]["groups"]}
        assert set(groups) == {"bound_lead", "other"}
        assert all(group["filed"] == group["total"] == 1 for group in groups.values())
        direct = audit["delivery_coverage"]["direct_peer_receipts"]
        assert direct["confirmed"] == direct["both_filed"] == direct["receipt_only"] == 2
        assert direct["missing"] == direct["anchored"] == 0

    _run(tmp_path, body, front_desk=True)


def test_native_startup_audit_counts_explicit_no_prompt_as_its_own_outcome(tmp_path):
    import json
    import time

    async def body(h):
        ledger, _ = await setup_filing(h)

        def settle(conn):
            with conn:
                conn.executemany("""INSERT INTO v2_spawn_outcomes
                    (host, session_name, state, reason, delivery_evidence, delivery_receipt, updated_at)
                    VALUES ('fixture',?,'delivered',?,?,?,?)""", [
                        ("no-prompt", "not_requested", "not_requested", json.dumps({"state": "not_requested"}), time.time()),
                        ("proved", "delivered", "native_argv", json.dumps({"transport": "native_argv"}), time.time()),
                        ("legacy", None, None, None, time.time()),
                    ])

        await h.store.submit(settle)
        audit = (await ledger.request("audit", {}, OPERATOR))["notice_coverage"]
        assert audit["native_gaps"]["startup_prompt"] == 1
        assert audit["native_witnesses"]["startup_prompt"] == {
            "status": "partial", "unavailable": 1, "not_requested": 1,
        }

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("same_generation", [True, False])
def test_reconciler_uses_the_notice_links_to_child_and_episode(tmp_path, same_generation):
    import json
    import time

    from store_watch_wake import lifecycle_watch_conn

    async def body(h):
        _, filing = await setup_filing(h)
        await h.store.submit(lambda conn: conn.execute(
            "UPDATE sessions SET parent_stream_id=? WHERE host || ':' || session_name=?", (SEAT_A, SENDER)))
        await h.store.register_watch_wake("watch", SEAT_A, h.gen[SEAT_A], {
            "request_id": "watch-end", "child_stream_id": SENDER, "triggers": ["end"], "repeat": True,
        }, now=time.time())
        await h.store.submit(lambda conn: conn.execute(
            "UPDATE sessions SET status='closed' WHERE host || ':' || session_name=?", (SENDER,)))

        def notice_fact(conn):
            with conn:
                lifecycle_watch_conn(conn, time.time())
            return dict(conn.execute("""
                SELECT n.notice_id,n.episode_id,f.child_generation FROM v2_outbound_notices n
                JOIN v2_watch_facts f USING(notice_id) WHERE n.kind='reconciler'
            """).fetchone())

        fact = await h.store.submit(notice_fact)
        assert fact["child_generation"] == h.gen[SENDER]

        if not same_generation:
            def replace_child_generation(conn):
                with conn:
                    conn.execute("UPDATE v2_session_generations SET generation='next-generation' "
                                 "WHERE host || ':' || session_name=?", (SENDER,))

            await h.store.submit(replace_child_generation)
        await filing.tick()
        entry = await h.store.submit(lambda conn: conn.execute(
            "SELECT pointer_json FROM v2_thread_entries WHERE subject_kind='notice' AND subject_id=?",
            (fact["notice_id"],)).fetchone())
        pointer = json.loads(entry[0])
        assert pointer["placement"]["work_item"] == (MEMBER if same_generation else None)
        assert pointer["episode_id"] == fact["episode_id"]

    _run(tmp_path, body, front_desk=True)


def test_audit_preserves_partial_placement_and_missing_native_witness(tmp_path, monkeypatch):
    import json
    import time

    from thread_source_audit import audit
    import thread_tags as tags

    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)

        async def pane_echo(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": "partial-source-proof"},
            }, identity="partial-source-proof", limit=100)

        assert (await queue.enqueue(kind="wake", dedupe_key="partial-wake", tell_id="partial-wake",
                                    recipient_stream_id=SEAT_A, body="Wake now",
                                    metadata={"spec_id": "spec_fixture__unobserved"}))["created"]
        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
            patch.setattr(h.tmux, "paste", pane_echo)
            assert await queue.deliver_now("partial-wake")
        await filing.tick()
        _, empty, _ = await h.store.submit(lambda conn: audit(conn, None))
        assert empty["native_gaps"] == {"startup_prompt": 0, "heartbeat_paste": 0}
        assert empty["native_witnesses"]["heartbeat_paste"]["status"] == "unavailable"

        def add_spawn_evidence(conn):
            with conn:
                conn.executemany("""INSERT INTO v2_spawn_outcomes
                    (host,session_name,state,delivery_receipt,updated_at) VALUES ('fixture',?,'delivered',?,?)""",
                    [("known", json.dumps({"transport": "native_argv"}), time.time()),
                     ("legacy", None, time.time())])
                tags.record_heartbeat_run(conn, {"id": "known-beat", "stream": SEAT_A,
                    "outcome": "confirmed", "at": time.time()}, time.time(), live=True)

        await h.store.submit(add_spawn_evidence)
        result = await ledger.request("audit", {}, OPERATOR)
        group, = result["notice_coverage"]["groups"]
        assert group["filed"] == group["placed"] == 1
        assert group["reasons"] == {"work_item_not_observed": 1}
        assert group["placement_bases"] == {"producer": 1}
        assert result["notice_coverage"]["native_gaps"] == {"startup_prompt": 1, "heartbeat_paste": 1}
        assert result["notice_coverage"]["native_witnesses"]["startup_prompt"]["unavailable"] == 1
        assert result["notice_coverage"]["native_witnesses"]["heartbeat_paste"]["status"] == "retained_only"

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("carrier_path", ["genuine_wake", "deadline"])
@pytest.mark.parametrize("second_verb", ["tell", "send"])
def test_held_audit_counts_original_sources_once(tmp_path, monkeypatch, carrier_path, second_verb):
    _check_held_audit_sources(tmp_path, monkeypatch, carrier_path, second_verb)


def test_held_audit_keeps_previous_second_send_receipt(tmp_path, monkeypatch):
    _check_held_audit_sources(tmp_path, monkeypatch, "genuine_wake", "send", previous_second=True)


def _check_held_audit_sources(tmp_path, monkeypatch, carrier_path, second_verb, *, previous_second=False):
    from datetime import timedelta
    import time

    import thread_tags as tags

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_S", "0" if carrier_path == "deadline" else "3600")

    async def body(h):
        ledger, filing = await setup_filing(h)
        digest = h.composite.front_desk_digest
        queue = OutboundNoticeQueue(h.store, h.comms)

        async def pane_echo(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            h.tmux.inputs.append((name, text))
            identity = f"held-proof-{len(h.tmux.inputs)}"
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
        monkeypatch.setattr(h.tmux, "paste", pane_echo)
        first_hold_id = (await h.tell(tell_id="held-one", text="Routine context one"))["front_desk_hold_id"]
        if second_verb == "tell":
            other = (await h.tell(tell_id="held-two", text="Routine context two"))["front_desk_hold_id"]
            assert first_hold_id != other
        else:
            sent = await h.send(request_id="held-two")
            assert sent["delivery"] == "persisted"
        assert len(await h.holds()) == 2 and h.inputs_at(SEAT_A) == 0
        await digest.tick()
        if carrier_path == "genuine_wake":
            assert (await h.tell(tell_id="wake-trigger", text="GATE Wake now"))["submission_confirmed"]
            await digest.tick()
        else:
            carrier = await h.store.submit(lambda conn: conn.execute(
                "SELECT notice_id FROM v2_outbound_notices WHERE kind='lane_digest'").fetchone()[0])
            assert await queue.deliver_now(carrier)
        assert h.inputs_at(SEAT_A) == 1
        settled = await h.store.submit(lambda conn: conn.execute(
            "SELECT count(*) FROM v2_outbound_notices WHERE delivered_at IS NOT NULL").fetchone()[0])
        assert settled == 3
        await filing.tick()
        entries = (await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR))["entries"]
        assert {"tell:held-one", f"{second_verb}:held-two"} <= {entry["subject_id"] for entry in entries}
        if previous_second:
            def set_receipt_boundary(conn):
                first_stamp, = conn.execute("SELECT created_at FROM v2_outbound_notices WHERE notice_id=?",
                                            (first_hold_id,)).fetchone()
                first_second = tags.instant(first_stamp).replace(microsecond=0)
                receipt, = conn.execute("""
                    SELECT rowid, json_extract(meta_json,'$._front_desk_delivery.id') AS hold_id
                    FROM v2_send_receipts WHERE request_id='held-two' AND reason='front_desk_held'
                      AND state='accepted' AND delivery='persisted'
                """).fetchall()
                # A clock tick can stamp the send receipt one second before its own hold.
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET created_at=? WHERE notice_id=?",
                                 (tags.timestamp(first_second + timedelta(seconds=1, microseconds=8)),
                                  receipt["hold_id"]))
                    conn.execute("UPDATE v2_send_receipts SET created_at=? WHERE rowid=?",
                                 (first_second.strftime("%Y-%m-%dT%H:%M:%SZ"), receipt["rowid"]))

            await h.store.submit(set_receipt_boundary)
        audit = await ledger.request("audit", {}, OPERATOR)
        group, = audit["notice_coverage"]["groups"]
        assert (group["path"], group["carrier_path"], group["total"], group["filed"]) == (
            "front_desk_held", carrier_path, 2, 2)
        assert audit["delivery_entries"] == "enabled"

        # The carrier still proves its two members after an original admission ages out.
        def expire_one_receipt(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='held-one'")

        await h.store.submit(expire_one_receipt)
        after = await ledger.request("audit", {}, OPERATOR)
        assert sum(row["total"] for row in after["notice_coverage"]["groups"]) == 2
        assert sum(row["filed"] for row in after["notice_coverage"]["groups"]) == 1
        assert any(row["reasons"] == {"held_source_unattributed": 1} for row in after["notice_coverage"]["groups"])

        def expire_member(conn):
            with conn:
                conn.execute("DELETE FROM v2_outbound_notices WHERE notice_id=?", (first_hold_id,))

        await h.store.submit(expire_member)
        assert (await ledger.request("audit", {}, OPERATOR))["notice_coverage"]["groups"] == after["notice_coverage"]["groups"]

    _run(tmp_path, body, front_desk=True, digest=True)


@pytest.mark.parametrize("mismatch", [None, "reply.front_desk_hold_id", "reply.tell_id",
                                      "delivery.front_desk_delivery.generation"])
def test_held_inline_notice_audit_requires_exact_admission(tmp_path, monkeypatch, mismatch):
    import time

    import thread_tags as tags

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_S", "3600")

    async def body(h):
        ledger, filing = await setup_filing(h)
        digest = h.composite.front_desk_digest
        tell_id = "context-nudge:" + "a" * 64

        async def pane_echo(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            h.tmux.inputs.append((name, text))
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": "held-inline-wake"},
            }, identity="held-inline-wake", limit=100)

        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
        monkeypatch.setattr(h.tmux, "paste", pane_echo)
        held = await h.comms.tell({
            "tell_id": tell_id, "stream_id": SEAT_A, "message": f"context_advisory: {SEAT_A} crossed threshold",
            "_notice_source": {"detail": "context_advisory", "subject_stream": SEAT_A,
                               "subject_generation": h.gen[SEAT_A]},
        })
        assert held["front_desk_hold_id"] and held["delivery_status"] == "persisted" and not h.tmux.inputs
        await filing.tick()
        source = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT detail,source_missing FROM v2_thread_entries WHERE subject_kind='notice' "
            "AND subject_stream='' AND subject_id=?", (f"context_advisory:{tell_id}",)).fetchone())
        assert tuple(source) == ("context_advisory", 0)
        await digest.tick()
        assert (await h.tell(tell_id="wake-trigger", text="GATE Wake now"))["submission_confirmed"]
        await digest.tick()
        assert h.inputs_at(SEAT_A) == 1

        if mismatch:
            def contradict_admission(conn):
                with conn:
                    conn.execute("UPDATE v2_tell_deliveries SET reply=json_set(reply,?,'different') WHERE tell_id=?",
                                 (f"$.{mismatch}", tell_id))
            await h.store.submit(contradict_admission)

        audit = await ledger.request("audit", {}, OPERATOR)
        group, = audit["notice_coverage"]["groups"]
        assert group["carrier_path"] == "genuine_wake" and group["total"] == 1
        if mismatch:
            assert (group["path"], group["filed"]) == ("front_desk_held", 0)
            assert group["reasons"] == {"held_source_unattributed": 1}
        else:
            assert (group["path"], group["filed"], group["sender_kind"]) == ("context_advisory", 1, None)

    _run(tmp_path, body, front_desk=True, digest=True)


def test_input_audit_reports_bound_lead_and_authenticated_tell_gaps(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        for seat in (SEAT_A, SEAT_B):
            assert (await h.tell(tell_id=f"peer:{seat}", to_stream_id=seat, text="GATE Confirmed peer"))[
                "submission_confirmed"]
        assert (await h.send(request_id="lead-send", to_stream_id=SEAT_B, inbox=None))["submission_confirmed"]
        auth_by_sender = {
            "operator": {"operator_authenticated": True, "operator_principal": "operator:fixture"},
            "service": {"service_authenticated": True, "service_actor": "daemon:fixture"},
            "unknown": {},
            "legacy_null": {},
        }
        for kind, auth in auth_by_sender.items():
            result = await h.comms.tell({"to_stream_id": SEAT_A, "tell_id": f"gap:{kind}",
                                        "text": "Direct input", "_auth_context": auth})
            assert result["submission_confirmed"]
        await filing.tick()

        def keep_legacy_null(conn):
            with conn:
                conn.execute("""UPDATE v2_tell_deliveries SET reply=json_remove(reply,'$.delivery.sender_kind')
                    WHERE tell_id='gap:legacy_null'""")

        await h.store.submit(keep_legacy_null)
        result = await ledger.request("audit", {}, OPERATOR)
        groups = {(row["cohort"], row["path"], row["sender_kind"]): row
                  for row in result["input_source_coverage"]["groups"]}
        assert groups["front_desk", "tell", "peer"]["filed"] == 1
        assert groups["bound_lead", "tell", "peer"]["filed"] == 1
        assert groups["bound_lead", "send", "peer"]["filed"] == 1
        # The direct non-peer route retains sender authority and target generation
        # without claiming a desk binding for the receipt.
        assert groups["unattributed", "tell", "operator"]["reasons"] == {"operator_tell_source_out_of_scope": 1}
        service = groups["unattributed", "tell", "service"]
        assert service["service_id"] == "daemon:fixture"
        assert service["reasons"] == {"untyped_service_tell_source_out_of_scope": 1}
        assert groups["front_desk", "tell", None]["reasons"] == {"tell_source_unclassified": 1}
        assert groups["front_desk", "tell", "unknown"]["reasons"] == {"tell_source_unclassified": 1}

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("awareness_copy", [False, True])
def test_typed_error_digest_audits_its_original_alert_source(tmp_path, awareness_copy):
    import time

    from error_alerts import ErrorAlerts

    async def body(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        producer = {"error_alert_v1": True, "notification_id": "error-source", "revision": 3, "lane_id": LANE}
        batch = {"error_alert_v1": True, "typed_digest": True, "front_desk_digest": True,
                 "member_notice_ids": ["held-alert"]}
        for identity, kind, recipient, meta in (
            ("held-alert", "front_desk_held", SEAT_A, producer | {"folded_into_notice_id": "digest-original"}),
            ("digest-original", "error_alert", SEAT_A, batch),
        ):
            assert (await queue.enqueue(kind=kind, dedupe_key=identity, tell_id=identity,
                                        recipient_stream_id=recipient, body="Typed alert", metadata=meta))["created"]
        settled_carrier = "digest-original"
        if awareness_copy:
            settled_carrier = "digest-rebound"
            assert (await queue.enqueue(kind="error_alert", dedupe_key=settled_carrier, tell_id=settled_carrier,
                                        recipient_stream_id=SEAT_B, body="Typed alert awareness",
                                        metadata=batch | {"predecessor_notice_id": "digest-original",
                                                          "awareness": True}))["created"]
        await h.store.submit(lambda conn: ErrorAlerts._mark_proved(conn, settled_carrier, time.time()))
        await filing.tick()
        result = await ledger.request("audit", {}, OPERATOR)
        group, = result["notice_coverage"]["groups"]
        assert (group["recipient_stream_id"], group["total"], group["filed"]) == (
            SEAT_B if awareness_copy else SEAT_A, 1, 1)
        assert group["carrier_path"] == "error_digest"

    _run(tmp_path, body, front_desk=True)
