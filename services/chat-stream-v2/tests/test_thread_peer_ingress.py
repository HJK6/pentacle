"""Exercise the Server verbs, Comms, SQLite custody and the real filing tick.

The portable fixture replaces only pane I/O. The pre-placement daemon
delivers both inputs but leaves their ledger subjects absent. Installed
provider delivery has its own release check.
"""
from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace

import pytest

from claude_jsonl_norm import strip_peer_delivery_envelope
from outbound_notices import OutboundNoticeQueue
import store_lifecycle_authority
import thread_tags as tags
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR, seed_brief
from thread_filing import ThreadLedgerFiling
from thread_subscription import NOTICE_KIND

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def setup_filing(h, *, tick=True):
    h.store.lifecycle_front_desk = store_lifecycle_authority.front_desk_spec(h.composite)
    ledger = h.server.thread_ledger
    await ledger.initialize()
    await h.store.submit(seed_brief)
    def assign(conn):
        with conn:
            conn.execute("UPDATE sessions SET assigned_spec_id=? WHERE host || ':' || session_name=?",
                         (MEMBER, SENDER))
    await h.store.submit(assign)
    filing = ThreadLedgerFiling(ledger)
    if tick:
        await filing.tick()
    return ledger, filing


def test_real_peer_verbs_file_actual_lane_once(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        received = await h.tell(tell_id="same-key", text="GATE Check the assigned lane")
        sent = await h.send(request_id="same-key")
        assert received["submission_confirmed"]
        assert sent["submission_confirmed"] and sent["to_stream_id"] == SEAT_A
        assert h.inputs_at(SEAT_A) == 2

        def source_witness(conn):
            tells = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id='same-key'").fetchall()
            sends = conn.execute("""SELECT DISTINCT request_id FROM v2_send_receipts
                WHERE to_stream_id=? AND state='landed' AND delivery='landed'
                AND submission_confirmed=1""", (SEAT_A,)).fetchall()
            assert len(tells) == 1
            delivery = json.loads(tells[0][0])["delivery"]
            assert delivery["sender_verified"] is True and delivery["to_stream_id"] == SEAT_A
            assert [row[0] for row in sends] == ["same-key"]
        await h.store.submit(source_witness)
        await filing.tick()
        await h.tell(tell_id="same-key", text="GATE Check the assigned lane")
        await h.send(request_id="same-key")
        await filing.tick()

        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        entries = {row["subject_id"]: row for row in result["entries"]}
        assert set(entries) == {"tell:same-key", "send:same-key"}
        assert len(result["entries"]) == 2
        assert h.inputs_at(SEAT_A) == 2
        assert entries["tell:same-key"]["detail"] == "gate"
        assert entries["send:same-key"]["detail"] == "none"
        for key, entry in entries.items():
            assert entry["entry_kind"] == "tell"
            assert entry["author"] == SENDER
            assert entry["pointer"]["placement"] == {
                "work_item": MEMBER, "goal": GOAL, "lane": LANE,
                "basis": "sender_assignment", "unknown": None,
            }
            episodes = await ledger.request("tags", {"subject": "tell:" + key, "stream": SEAT_A}, OPERATOR)
            assert {(row["target_kind"], row["target_id"], row["origin"]) for row in episodes["episodes"]} == {
                ("goal", GOAL, "default"), ("lane", LANE, "default"),
            }
    _run(tmp_path, body, front_desk=True)


def test_prepared_tell_is_rechecked_after_filing_restart(tmp_path, monkeypatch):
    import asyncio

    async def body(h):
        ledger, filing = await setup_filing(h)
        finalizing = asyncio.Event()
        release = asyncio.Event()
        promote = h.store.promote_tell_delivery

        async def pause_finalizing(*args, **kwargs):
            if kwargs.get("prepared_result") is not None:
                finalizing.set()
                await release.wait()
            return await promote(*args, **kwargs)

        monkeypatch.setattr(h.store, "promote_tell_delivery", pause_finalizing)
        task = asyncio.create_task(h.tell(tell_id="late-proof"))
        try:
            await asyncio.wait_for(finalizing.wait(), timeout=3)
            prepared = await h.store.get_tell_delivery("late-proof")
            assert prepared["delivery"]["delivery_status"] == "proof_unavailable"
            await filing.tick()
            assert not (await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR))["entries"]
            pending = await h.store.submit(lambda conn: conn.execute(
                "SELECT subject_id FROM v2_thread_filing_state WHERE source='peer_tell_pending'").fetchall())
            assert [row[0] for row in pending] == ["late-proof"]
        finally:
            release.set()
            assert (await task)["submission_confirmed"]
        confirmed = await h.store.get_tell_delivery("late-proof")
        assert confirmed["ledger_row_id"] == prepared["ledger_row_id"]
        filing = ThreadLedgerFiling(ledger)
        await filing.tick()
        await h.tell(tell_id="late-proof")
        await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        assert [row["subject_id"] for row in result["entries"]] == ["tell:late-proof"]
        assert result["entries"][0]["pointer"]["tell_rowid"] == prepared["ledger_row_id"]
        assert h.inputs_at(SEAT_A) == 1
    _run(tmp_path, body, front_desk=True)


def test_first_landing_and_desk_binding_survive_replay_and_rebind(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await h.tell(tell_id="direct", to_stream_id=SEAT_A)
        first = await h.send(request_id="direct", to_stream_id=SEAT_A, inbox=None,
                             optimistic_id="same-optimistic")
        replay = await h.send(request_id="rotated", to_stream_id=SEAT_A, inbox=None,
                              optimistic_id="same-optimistic")
        assert first["submission_confirmed"] and replay["coalesced"]
        await h.move_to_b()
        await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        entries = {row["subject_id"]: row for row in result["entries"]}
        assert set(entries) == {"tell:direct", "send:direct"}
        assert all(row["pointer"]["recipient_generation"] == h.gen[SEAT_A] for row in entries.values())
        assert all(row["pointer"]["placement"]["lane"] == LANE for row in entries.values())
        assert h.inputs_at(SEAT_A) == 2
    _run(tmp_path, body, front_desk=True)


def test_audit_witness_and_first_stamp_survive_tags_and_source_loss(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        before = tags.timestamp(datetime.now(timezone.utc).replace(microsecond=0))
        await h.tell(tell_id="placed", text="START Assigned work")
        await ledger.request("tag.add", {"subject": "tell:tell:placed", "tag": "lane:wl-manual"}, OPERATOR)
        await filing.tick()
        async def timeline():
            result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
            return {row["subject_id"]: row for row in result["entries"]}
        original = (await timeline())["tell:placed"]
        assert original["pointer"]["placement"]["lane"] == LANE
        async def live_tags(subject):
            result = await ledger.request("tags", {"subject": subject, "stream": SEAT_A}, OPERATOR)
            return {tags.tag_text((row["target_kind"], row["target_id"])) for row in result["episodes"]
                    if row["retired_at"] is None}
        assert await live_tags("tell:tell:placed") == {"lane:wl-manual"}
        async def audit():
            return (await ledger.request("audit", {"since": before}, OPERATOR))["peer_ingress"]

        def remove_membership(conn):
            with conn:
                index = json.loads(conn.execute("SELECT state_json FROM v2_work_index_state").fetchone()[0])
                index["goal_observations"][GOAL]["facts"].pop("lane_id")
                conn.execute("UPDATE v2_work_index_state SET state_json=?", (json.dumps(index),))
        await h.store.submit(remove_membership)
        await h.send(request_id="goal-only")
        await filing.tick()
        assert await live_tags("tell:send:goal-only") == {f"goal:{GOAL}"}
        await ledger.request("tag.add", {"subject": "tell:send:goal-only", "tag": f"lane:{LANE}"}, OPERATOR)
        await h.tell(tell_id="remaining")
        summary = await audit()
        assert (summary["total"], summary["placed"], summary["unfiled"], summary["by_reason"]) == (
            3, 1, 1, {"no_member_lane": 1})
        assert summary["examples"]["no_member_lane"] == [["tell", SEAT_A, "send:goal-only"]]

        await ledger.request("rebuild", {}, OPERATOR)
        rebuilt = (await timeline())["tell:placed"]
        assert rebuilt["pointer"] == original["pointer"]
        assert rebuilt["detail"] == "start"
        def expire_source(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='placed'")
        await h.store.submit(expire_source)
        await ledger.request("rebuild", {}, OPERATOR)
        rebuilt = (await timeline())["tell:placed"]
        assert rebuilt["source_missing"] and rebuilt["pointer"] == original["pointer"]
        assert await audit() == summary
        future = tags.timestamp(datetime.now(timezone.utc) + timedelta(days=1))
        assert (await ledger.request("audit", {"since": future}, OPERATOR))["peer_ingress"]["total"] == 0
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("reason,work,goal", [
    ("recipient_unverified", MEMBER, GOAL),
    ("sender_unauthenticated", None, None),
    ("sender_not_found", None, None),
    ("no_assignment", None, None),
    ("membership_unavailable", MEMBER, GOAL),
    ("work_item_not_observed", MEMBER, None),
    ("no_member_lane", MEMBER, GOAL),
    ("several_lanes", MEMBER, GOAL),
])
def test_unknown_placement_retains_known_targets(tmp_path, reason, work, goal):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await h.tell(tell_id="input")

        def change_evidence(conn):
            with conn:
                if reason in {"recipient_unverified", "sender_unauthenticated"}:
                    path = ("$.delivery.front_desk_binding.generation" if reason == "recipient_unverified"
                            else "$.delivery.sender_generation")
                    conn.execute("UPDATE v2_tell_deliveries SET reply=json_remove(reply,?)", (path,))
                elif reason == "sender_not_found":
                    conn.execute("""UPDATE v2_session_generations SET generation='replacement'
                        WHERE host || ':' || session_name=?""", (SENDER,))
                elif reason == "no_assignment":
                    conn.execute("UPDATE sessions SET assigned_spec_id=NULL WHERE host || ':' || session_name=?",
                                 (SENDER,))
                elif reason == "work_item_not_observed":
                    conn.execute("DELETE FROM v2_work_item_observations WHERE spec_id=?", (MEMBER,))
                else:
                    index = json.loads(conn.execute("SELECT state_json FROM v2_work_index_state").fetchone()[0])
                    if reason == "membership_unavailable":
                        index["available"] = False
                    else:
                        index["goal_observations"][GOAL]["facts"].pop("lane_id")
                    conn.execute("UPDATE v2_work_index_state SET state_json=?", (json.dumps(index),))
                    if reason == "several_lanes":
                        conn.execute("UPDATE v2_assistant_composite_lanes SET members_json=?", (json.dumps([MEMBER]),))
                        conn.execute("""INSERT INTO v2_assistant_composite_lanes
                            (lane_id,stream_id,phase,title,work_state,created_at,updated_at,members_json)
                            SELECT 'wl-other',stream_id,phase,'Second lane',work_state,created_at,updated_at,members_json
                            FROM v2_assistant_composite_lanes WHERE lane_id=?""", (LANE,))
        await h.store.submit(change_evidence)
        await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        assert [row["pointer"]["placement"] for row in result["entries"]] == [{
            "basis": "sender_assignment" if work else "unknown",
            "work_item": work, "goal": goal, "lane": None, "unknown": reason,
        }]
        tags_result = await ledger.request("tags", {"subject": "tell:tell:input", "stream": SEAT_A}, OPERATOR)
        assert [(row["target_kind"], row["target_id"]) for row in tags_result["episodes"]] == (
            [("goal", goal)] if goal else [("none", "")])
    _run(tmp_path, body, front_desk=True)


def test_failed_page_leaves_transport_outcomes_intact(tmp_path, monkeypatch):
    import thread_peer_ingress as peer

    async def body(h):
        ledger, filing = await setup_filing(h)
        for suffix in ("error", "on"):
            assert (await h.tell(tell_id=f"tell-{suffix}"))["submission_confirmed"]
            assert (await h.send(request_id=f"send-{suffix}", text=f"Request while filing is {suffix}"))[
                "submission_confirmed"]
            if suffix == "error":
                def fail(*_args, **_kwargs):
                    raise RuntimeError("fixture write failure")
                with monkeypatch.context() as patch:
                    patch.setattr(peer, "file_messages", fail)
                    await filing.tick()
                result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
                assert result["entries"] == []
            else:
                await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        assert len(result["entries"]) == h.inputs_at(SEAT_A) == 4
        assert (await ledger.request("audit", {}, OPERATOR))["peer_ingress"]["unfiled"] == 0
    _run(tmp_path, body, front_desk=True)


def test_activation_fences_history_and_excludes_non_peer_delivery(tmp_path):
    async def body(h):
        # Peer filing activates at its first tick; input before that is history.
        ledger, filing = await setup_filing(h, tick=False)
        def schema(conn):
            return [tuple(row) for row in conn.execute("SELECT name,sql FROM sqlite_schema ORDER BY name")]
        before_schema = await h.store.submit(schema)
        assert (await h.tell(tell_id="history", text="GATE Before activation"))["submission_confirmed"]
        assert (await h.send(request_id="history", text="GATE Before activation"))["submission_confirmed"]
        await filing.tick()
        held = await h.tell(tell_id="held", text="Routine report")
        assert held["delivery_status"] == "persisted"
        assert (await h.send(request_id="held", text="Routine send"))["delivery"] == "persisted"
        service = await h.tell(tell_id="service", text="GATE Service input",
                               from_stream_id="daemon:worker", _auth_context={"service_authenticated": True})
        assert service["submission_confirmed"]
        wrapped = await h.comms.tell({
            "to_stream_id": SEAT_A, "tell_id": "wrapper", "from_stream_id": SENDER,
            "text": "GATE Typed notice", "_auth_context": h.peer(), "_outbound_notice_kind": "report",
            "_assistant_operator_authenticated": True,
        })
        assert wrapped["submission_confirmed"]
        self_auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        assert (await h.tell(tell_id="self", text="GATE Desk self-input", from_stream_id=SEAT_A,
                             _auth_context=self_auth))["submission_confirmed"]
        assert (await h.send(request_id="self", text="GATE Desk self-input", from_stream_id=SEAT_A,
                             to_stream_id=SEAT_A, inbox=None, _auth_context=self_auth))["submission_confirmed"]
        assert (await h.tell(tell_id="real", text="GATE After activation"))["submission_confirmed"]
        assert (await h.send(request_id="real", text="GATE After activation"))["submission_confirmed"]
        await filing.tick()
        entries = (await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR))["entries"]
        assert {row["subject_id"] for row in entries} == {"tell:real", "send:real", "tell:held", "send:held", "send:self"}
        self_input = next(row for row in entries if row["subject_id"] == "send:self")
        assert self_input["pointer"]["direct_input"] is True
        assert "producer" not in self_input["pointer"]
        admissions = [row for row in entries if row["subject_id"].endswith(":held")]
        assert all(row["pointer"]["admission_timing"] == "next_wake" for row in admissions)
        assert h.inputs_at(SEAT_A) == 8
        summary = (await ledger.request("audit", {}, OPERATOR))["peer_ingress"]
        assert (summary["total"], summary["placed"], summary["unfiled"]) == (2, 2, 0)
        assert before_schema == await h.store.submit(schema)
    _run(tmp_path, body, digest=True, front_desk=True)


def test_genuine_peer_tell_files_without_its_held_context(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(h):
        ledger, filing = await setup_filing(h)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)

        async def paste(name, text, *, on_enter=None):
            assert name == SEAT_A.split(":", 1)[1]
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": "peer-held-context"},
            }, identity="peer-held-context", limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)
        held = await h.tell(tell_id="held-for-peer", text="Quiet context")
        assert held["delivery_status"] == "persisted"
        await h.composite.front_desk_digest.tick()
        received = await h.tell(tell_id="trigger-with-context", text="GATE Keep the trigger")
        assert received["submission_confirmed"]

        def delivery(conn):
            row = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?",
                               ("trigger-with-context",)).fetchone()
            return json.loads(row[0])["delivery"]

        receipt = await h.store.read_feature(delivery)
        assert receipt["front_desk_attachment"]["batch_ids"]
        assert "Quiet context" in receipt["text"]
        await filing.tick()
        entries = (await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR))["entries"]
        entry, = [row for row in entries if row["subject_id"] == "tell:trigger-with-context"]
        assert entry["opening_words"] == "GATE Keep the trigger"
        assert entry["detail"] == "gate"

    _run(tmp_path, body, digest=True, front_desk=True)


def test_proved_tell_to_bound_lead_is_filed(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        old = await h.tell(to_stream_id=SEAT_B, tell_id="unbound-target", text="BLOCKER Unbound peer")
        assert old["submission_confirmed"]
        await _bind_lane_lead(h, SEAT_B)
        receipt = await h.tell(to_stream_id=SEAT_B, tell_id="lead-blocker",
                               text="BLOCKER Dependency is waiting")
        assert receipt["submission_confirmed"]
        assert h.inputs_at(SEAT_B) == 2

        await filing.tick()
        entries = (await ledger.request("timeline", {"lane": LANE, "kind": "tell"}, OPERATOR))["entries"]
        by_id = {entry["subject_id"]: entry for entry in entries}
        assert set(by_id) == {"tell:unbound-target", "tell:lead-blocker"}
        assert all(entry["detail"] == "blocker" for entry in entries)
        proved, unbound = by_id["tell:lead-blocker"]["pointer"], by_id["tell:unbound-target"]["pointer"]
        assert proved["placement"]["lane"] == proved["recipient_lane_id"] == LANE
        assert unbound["placement"]["lane"] == LANE
        assert "recipient_lane_id" not in unbound and "admission_id" not in unbound
        from thread_delivery_shadow import _peer_address

        assert await h.store.read_feature(lambda conn: _peer_address(
            conn, ("tell", SEAT_B, "tell:unbound-target"), unbound)) == (SEAT_B, h.gen[SEAT_B])

    _run(tmp_path, body, front_desk=True)


async def _bind_lane_lead(h, stream):
    def bind(conn):
        with conn:
            conn.execute("UPDATE sessions SET role='lead' WHERE host || ':' || session_name=?", (stream,))
            conn.execute("""UPDATE v2_assistant_composite_lanes
                SET stream_id=?, bound_stream_id=?, bound_generation=? WHERE lane_id=?""",
                (h.composite.config.stream_id, stream, h.gen[stream], LANE))

    await h.store.submit(bind)


def test_blocker_row_delivers_an_original_input_once(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target in {SEAT_A, SEAT_B})
        h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda row: row["session_generation"])
        inputs = []

        async def paste(name, text, *, on_enter=None):
            stream = name_to_stream[name]
            inputs.append((stream, text))
            if on_enter:
                on_enter(time.monotonic())
            identity = f"rows-fixture-input-{len(inputs)}"
            await h.store.append_session_event(stream, {
                "stream_id": stream, "kind": "USER", "provider": "claude",
                "text": strip_peer_delivery_envelope(text), "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        name_to_stream = {stream.split(":", 1)[1]: stream for stream in (SEAT_A, SEAT_B)}
        monkeypatch.setattr(h.tmux, "paste", paste)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_filing = filing
        selector = {"kind": "tell", "detail": "blocker"}
        await ledger.request("subscription.set", {"all_led_lanes": True, **selector,
                                                 "timing": "immediate"}, OPERATOR)
        exact = await ledger.request("subscription.set", {"lane": LANE, **selector, "timing": "next_wake"}, OPERATOR)
        assert exact["effective_timing"] == "next_wake"

        async def communicate(target, tell_id, message):
            reply = await h.tell(to_stream_id=target, tell_id=tell_id, text=message)
            assert reply["submission_confirmed"], reply["delivery_status"]

        await communicate(SEAT_B, "selected", "BLOCKER Upstream dependency")
        await communicate(SEAT_B, "not-selected", "GATE Normal progress")
        await communicate(SEAT_A, "desk-owned", "BLOCKER Already delivered to the desk")
        await queue.drain_once()
        [notice] = await h.store.submit(lambda conn: conn.execute(
            "SELECT notice_id, tell_id, delivered_at FROM v2_outbound_notices WHERE kind='thread_delivery'",
        ).fetchall())
        delivery = await h.store.get_tell_delivery(notice["tell_id"])
        assert notice["delivered_at"] is not None and delivery["delivery"]["proof_event_id"]
        assert [target for target, _ in inputs] == [SEAT_B, SEAT_B, SEAT_A, SEAT_A]
        assert "BLOCKER Upstream dependency" in inputs[-1][1]

        await communicate(SEAT_B, "selected", "BLOCKER Upstream dependency")
        await ledger.request("rebuild", {}, OPERATOR)
        await queue.drain_once()
        assert len(inputs) == 4

        await ledger.request("subscription.remove", {"all_led_lanes": True, **selector}, OPERATOR)
        await ledger.request("subscription.remove", {"lane": LANE, **selector}, OPERATOR)
        await communicate(SEAT_B, "after-removal", "BLOCKER New dependency")
        await queue.drain_once()
        assert [target for target, _ in inputs] == [SEAT_B, SEAT_B, SEAT_A, SEAT_A, SEAT_B]

    _run(tmp_path, body, front_desk=True, digest=True)


def test_subscription_rows_use_filing_cutoffs_and_publication_details(tmp_path):
    from store_work_lanes import _publish_update_conn
    from test_thread_filing import insert_lane_event
    from thread_subscription import _save_desk_row

    async def body(h):
        ledger, filing = await setup_filing(h)

        async def publish(identity, detail):
            def write(conn):
                with conn:
                    row = conn.execute("SELECT * FROM v2_assistant_composite_lanes WHERE lane_id=?", (LANE,)).fetchone()
                    lane = dict(row) | {"stream_id": h.composite.config.stream_id}
                    at = tags.timestamp()
                    _, publication, _ = _publish_update_conn(
                        conn, lane=lane, kind=detail, source_type="update", source_id=identity,
                        summary=f"Fixture {detail}", prior_state=None, actor=SEAT_A, generation=h.gen[SEAT_A],
                        grouped_ids=None, stamp=at)
                    insert_lane_event(conn, identity, lane=LANE, operation="update",
                                      update_kind=detail, publication=publication, happened=at)
            await h.store.submit(write)

        await publish("prior", "milestone")
        selector = {"all_led_lanes": True, "kind": "lane_update"}
        await ledger.request("subscription.set", {**selector, "timing": "immediate"}, OPERATOR)

        # The wildcard row was stored before this lane had a qualifying lead.
        await _bind_lane_lead(h, SEAT_B)
        extra = {"lane": LANE, "kind": "failure", "detail": "report", "timing": "immediate"}
        # No copy of a failure ever reaches the desk, so a new row is refused. One from before can still be seen and removed.
        with pytest.raises(ValueError, match="^thread_subscription_kind_unavailable: "):
            await ledger.request("subscription.set", extra, OPERATOR)

        def saved_before(conn):
            with conn:
                _save_desk_row(conn, {**extra, "after_position": 0}, "operator", tags.timestamp())
        await h.store.submit(saved_before)
        listed = (await ledger.request("subscription.list", {"lane": LANE, "kind": "failure"}, OPERATOR))["rows"]
        assert len(listed) == 1 and listed[0]["detail"] == "report" and listed[0]["effective_timing"] is None
        assert not (await ledger.request("subscription.remove", {**extra, "timing": "next_wake"}, OPERATOR))["removed"]

        admitted = ("lane_blocked", "lane_unblocked", "milestone", "major_decision")
        for detail in (*admitted, "lane_started"):
            await publish(detail, detail)
        await filing.tick()

        async def notice_events():
            from thread_subscription import _delivery_id

            # Each admitted lane event keeps its deterministic member ID on the row carrier.
            def read(conn):
                events = [row[0] for row in conn.execute(
                    "SELECT subject_id FROM v2_thread_filing_state WHERE source=? AND subject_stream=''", (NOTICE_KIND,))]
                return {event for event in events if conn.execute(
                    "SELECT 1 FROM v2_outbound_notices WHERE notice_id=? AND kind='thread_delivery'",
                    (_delivery_id(event),)).fetchone()}

            return await h.store.submit(read)
        assert await notice_events() == set(admitted)

        assert (await ledger.request("subscription.remove", selector, OPERATOR))["removed"]
        await publish("while-removed", "milestone")
        await ledger.request("subscription.set", {**selector, "detail": "milestone", "timing": "immediate"}, OPERATOR)
        await publish("different-detail", "major_decision")
        await publish("new-milestone", "milestone")
        await ledger.request("rebuild", {}, OPERATOR)
        await filing.tick()
        assert await notice_events() == {*admitted, "new-milestone"}

    _run(tmp_path, body, front_desk=True)
