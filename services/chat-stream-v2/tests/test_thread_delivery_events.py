"""Server tell/send -> Comms -> retained receipt -> real filing tick on portable Store.

Missing filing is the deliberately broken subject on the commissioned base.
Confirmed inputs, one pane effect per input, and the existing source projections
are the controls. The pane is a fake. Live provider acceptance is separate.
"""

import json

import pytest

from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_peer_ingress import setup_filing

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_confirmed_peer_inputs_file_one_delivery_each(tmp_path):
    async def journey(h):
        _, filing = await setup_filing(h)
        for _ in range(2):
            told = await h.tell(tell_id="proof", text="GATE Confirmed delivery")
            sent = await h.send(request_id="proof")
            assert told["submission_confirmed"] and sent["submission_confirmed"]
            assert h.inputs_at(SEAT_A) == 2
            await filing.tick()

        rows = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT entry_kind,subject_id,detail,pointer_json FROM v2_thread_entries"
        ).fetchall())
        assert {row["subject_id"] for row in rows if row["entry_kind"] == "tell"} == {
            "tell:proof", "send:proof",
        }
        decisions = [row for row in rows if row["entry_kind"] == "delivery"]
        assert len(decisions) == 2, [tuple(row) for row in decisions]
        assert {row["detail"] for row in decisions} == {"immediate"}
        assert {json.loads(row["pointer_json"])["outcome"] for row in decisions} == {"delivered"}
        assert {json.loads(row["pointer_json"])["recipient_stream_id"] for row in decisions} == {SEAT_A}

    _run(tmp_path, journey, front_desk=True)


async def _decisions(h):
    def read(conn):
        return {
            row["subject_id"]: (row["entry_kind"], json.loads(row["pointer_json"]))
            for row in conn.execute("SELECT * FROM v2_thread_entries WHERE subject_kind='delivery'")
        }
    return await h.store.read_feature(read)


def test_direct_tell_census_keeps_confirmed_keys_the_projector_rejects(tmp_path):
    from test_thread_brief import OPERATOR

    async def journey(h):
        ledger, filing = await setup_filing(h)
        for identity in ("valid-unbound", "missing-birth"):
            receipt = await h.tell(tell_id=identity, to_stream_id=SEAT_B)
            assert receipt["submission_confirmed"]

        def erase_birth(conn):
            with conn:
                conn.execute("""UPDATE v2_tell_deliveries
                    SET reply=json_remove(reply, '$.delivery.proof_session_created_at')
                    WHERE tell_id='missing-birth'""")

        await h.store.submit(erase_birth)
        await filing.tick()
        audit = await ledger.request("audit", {}, OPERATOR)
        raw = audit["delivery_coverage"]["direct_peer_receipts"]
        assert raw["confirmed"] == raw["receipt_only"] == 2
        assert raw["anchored"] == 0
        assert raw["both_filed"] == raw["missing"] == 1
        assert raw["reasons"] == {"recipient_unverified": 1}
        assert set(await _decisions(h)) == {"tell:valid-unbound"}
        assert h.inputs_at(SEAT_B) == 2

    _run(tmp_path, journey, front_desk=True)


def test_direct_tell_audit_distinguishes_retained_event_anchors(tmp_path):
    from test_thread_brief import OPERATOR
    from thread_tags import timestamp

    async def journey(h):
        ledger, filing = await setup_filing(h)
        for kind in ("USER", "TELL", None):
            identity = "retained-" + (kind or "receipt-only")
            receipt = await h.tell(tell_id=identity, to_stream_id=SEAT_B)
            assert receipt["submission_confirmed"]
            if kind is None:
                continue
            wire = (await h.store.get_tell_delivery(identity))["delivery"]["text"]
            await h.store.append_session_event(SEAT_B, {
                "kind": kind, "provider": "claude", "text": wire, "timestamp": timestamp(),
                "raw": {"peer_wire_text": wire},
            }, identity=identity, limit=100)

            def bind_anchor(conn):
                with conn:
                    event = conn.execute("SELECT event_id FROM session_event_tail WHERE stream_id=? AND identity=?",
                                         (SEAT_B, identity)).fetchone()
                    conn.execute("""UPDATE v2_tell_deliveries
                        SET reply=json_set(reply, '$.delivery.proof_event_id', ?)
                        WHERE tell_id=?""", (event[0], identity))

            await h.store.submit(bind_anchor)
        await filing.tick()
        audit = await ledger.request("audit", {}, OPERATOR)
        direct = audit["delivery_coverage"]["direct_peer_receipts"]
        assert direct["confirmed"] == direct["both_filed"] == 3 and direct["missing"] == 0
        assert direct["anchored"] == 2 and direct["receipt_only"] == 1
        assert h.inputs_at(SEAT_B) == 3

    _run(tmp_path, journey, front_desk=True)


def test_direct_tell_backfill_replays_only_bounded_keys_without_subscription(tmp_path, monkeypatch):
    from test_thread_brief import OPERATOR
    from thread_delivery_events import DIRECT_TELL_BACKFILL, OUTBOX_ROLLOUT_AT, TELL_CURSOR
    from thread_peer_ingress import TELL_CURSOR as PEER_TELL_CURSOR
    import thread_delivery_cutover

    async def journey(h):
        ledger, filing = await setup_filing(h)
        for identity in ("too-old", "retained-unbound"):
            receipt = await h.tell(tell_id=identity, to_stream_id=SEAT_B, text="BLOCKER Direct peer")
            assert receipt["submission_confirmed"]

        def prior_release(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=?", (DIRECT_TELL_BACKFILL,))
                for cursor in (PEER_TELL_CURSOR, TELL_CURSOR):
                    conn.execute("""INSERT INTO v2_thread_filing_state(source,position)
                        SELECT ?, MAX(rowid) FROM v2_tell_deliveries WHERE 1
                        ON CONFLICT(source,subject_stream,subject_id) DO UPDATE SET position=excluded.position""",
                                 (cursor,))
                conn.execute("UPDATE v2_tell_deliveries SET created_at=? WHERE tell_id='too-old'",
                             (OUTBOX_ROLLOUT_AT.timestamp() - 1,))

        await h.store.submit(prior_release)
        def unexpected_admission(*args, **kwargs):
            pytest.fail("an unattested direct recipient entered subscription admission")

        monkeypatch.setattr(thread_delivery_cutover, "subscription", unexpected_admission)
        await filing.tick()
        await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_B}, OPERATOR)
        assert [row["subject_id"] for row in result["entries"]] == ["tell:retained-unbound"]
        assert set(await _decisions(h)) == {"tell:retained-unbound"}
        pointer = result["entries"][0]["pointer"]
        assert "recipient_lane_id" not in pointer and "admission_id" not in pointer
        audit = await ledger.request("audit", {}, OPERATOR)
        backfill = audit["delivery_coverage"]["direct_tell_backfill"]
        assert backfill["counts"] == {"filed": 1}
        assert backfill["position"] == backfill["ceiling"]
        await ledger.request("rebuild", {}, OPERATOR)
        assert set(await _decisions(h)) == {"tell:retained-unbound"}
        assert h.inputs_at(SEAT_B) == 2

    _run(tmp_path, journey, front_desk=True)



def test_archived_direct_tells_share_filing_and_rebuild_without_hot_rows(tmp_path, monkeypatch):
    from hashlib import sha256

    from store import Store
    from test_thread_brief import OPERATOR
    import test_send_semantics

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(tmp_path / "sessions.db"))

    async def journey(h):
        ledger, filing = await setup_filing(h)
        names = ("archived-only", "hot-and-archived")
        for name in names:
            result = await h.tell(tell_id=name, to_stream_id=SEAT_B)
            assert result["submission_confirmed"]

        def archive_rows(conn):
            with conn:
                rows = conn.execute("SELECT rowid AS filing_rowid,* FROM v2_tell_deliveries ORDER BY rowid").fetchall()
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='archived-only'")
            return [dict(row) for row in rows]

        rows = await h.store.submit(archive_rows)
        content = json.dumps({"rows": rows}).encode()
        digest = sha256(content).hexdigest()
        directory = tmp_path / "direct-tell-receipt-sources"
        directory.mkdir()
        (directory / (digest + ".json")).write_bytes(content)
        await filing.tick()
        await filing.tick()

        async def verify():
            timeline = await ledger.request("timeline", {"stream": SEAT_B}, OPERATOR)
            sources = {row["subject_id"]: row["pointer"] for row in timeline["entries"]}
            deliveries = await _decisions(h)
            assert set(sources) == set(deliveries) == {"tell:" + name for name in names}
            for row in rows:
                subject = "tell:" + row["tell_id"]
                proof = {"sha256": digest, "rowid": row["filing_rowid"], "tell_id": row["tell_id"]}
                assert sources[subject]["receipt_source"] == deliveries[subject][1]["receipt_source"] == proof
                assert deliveries[subject][1]["outcome"] == "delivered"

        await verify()
        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["delivery_coverage"]["direct_tell_backfill"]["archive_counts"] == {"filed": 1, "linked": 1}
        def expire(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='hot-and-archived'")

        await h.store.submit(expire)
        rebuilt = await ledger.request("rebuild", {}, OPERATOR)
        assert not rebuilt["missing"]
        await verify()
        assert h.inputs_at(SEAT_B) == 2

    _run(tmp_path, journey, front_desk=True)


def test_verified_self_tell_has_a_named_source_exception(tmp_path):
    from test_thread_brief import OPERATOR

    async def journey(h):
        ledger, filing = await setup_filing(h)
        receipt = await h.tell(
            tell_id="self-tell", from_stream_id=SEAT_A, to_stream_id=SEAT_A,
            _auth_context=h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A]),
        )
        assert receipt["submission_confirmed"]
        await filing.tick()
        _, pointer = (await _decisions(h))["tell:self-tell"]
        assert pointer["sources"] == []
        assert pointer["source_gap"] == "verified_self_tell_source_out_of_scope"
        audit = await ledger.request("audit", {}, OPERATOR)
        raw = audit["delivery_coverage"]["direct_peer_receipts"]
        assert raw["confirmed"] == raw["missing"] == 0
        assert raw["excluded"]["verified_self_tell_source_out_of_scope"] == 1
        assert "source gap verified_self_tell_source_out_of_scope 1" in audit["text"]

    _run(tmp_path, journey, front_desk=True)


def test_replaced_recipient_cannot_finalize_the_prepared_direct_tell(tmp_path, monkeypatch):
    from test_thread_brief import OPERATOR

    async def journey(h):
        ledger, filing = await setup_filing(h)
        promote = h.store.promote_tell_delivery

        async def replace_generation(*args, **kwargs):
            if kwargs.get("prepared_result") is not None:
                def swap(conn):
                    host, name = SEAT_B.split(":", 1)
                    with conn:
                        conn.execute("""UPDATE v2_session_generations SET generation='replacement'
                            WHERE host=? AND session_name=?""", (host, name))

                await h.store.submit(swap)
            return await promote(*args, **kwargs)

        monkeypatch.setattr(h.store, "promote_tell_delivery", replace_generation)
        result = await h.tell(tell_id="generation-race", to_stream_id=SEAT_B)
        assert result["submission_confirmed"] is False
        assert h.inputs_at(SEAT_B) == 1
        await filing.tick()
        _, pointer = (await _decisions(h))["tell:generation-race"]
        assert pointer["outcome"] == "pending"
        audit = await ledger.request("audit", {}, OPERATOR)
        raw = audit["delivery_coverage"]["direct_peer_receipts"]
        assert raw["confirmed"] == 0
        assert raw["excluded"]["pending"] == 1

    _run(tmp_path, journey, front_desk=True)


def test_operator_and_untyped_service_tells_keep_delivery_coverage(tmp_path):
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        for identity, auth in (
            ("operator", {"operator_authenticated": True, "operator_principal": "operator:fixture"}),
            ("service", {"service_authenticated": True, "service_actor": "service:fixture"}),
        ):
            reply = await h.server._on_tell({
                "to_stream_id": SEAT_A, "text": "GATE Delivery with no source entry", "tell_id": identity,
                "_auth_context": auth,
            })
            assert reply["submission_confirmed"]
        await filing.tick()
        rows = await _decisions(h)
        assert "source_gap" not in rows["tell:operator"][1]
        assert rows["tell:operator"][1]["sources"] == [["direct_message", SEAT_A, "tell:operator"]]
        assert rows["tell:service"][1]["source_gap"] == "untyped_service_tell_source_out_of_scope"
        measured = await h.store.read_feature(audit)
        by_sender = {row["sender_kind"]: row for row in measured["groups"]}
        for sender in ("operator", "service"):
            row = by_sender[sender]
            assert row["source_filed"] == int(sender == "operator")
            assert row["delivery_filed"] == row["total"] == 1
            assert row["unit"] == "physical"
        assert by_sender["service"]["service_id"] == "service:fixture"
        assert h.inputs_at(SEAT_A) == 2

    _run(tmp_path, journey, front_desk=True)


def test_deadline_and_terminal_failure_keep_the_same_batch_and_members(tmp_path, monkeypatch):
    import time

    from outbound_notices import OutboundNoticeConfig, OutboundNoticeQueue
    from test_thread_brief import OPERATOR
    from thread_delivery_events import audit

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "off")

    async def journey(h):
        ledger, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms, config=OutboundNoticeConfig(max_attempts=1))
        digest = queue.front_desk_digest = h.composite.front_desk_digest
        held = await h.tell(tell_id="quiet-held", text="Context for the deadline batch")
        member = held["front_desk_hold_id"]
        await filing.tick()
        assert (await _decisions(h))[member][1]["outcome"] == "held"
        assert h.inputs_at(SEAT_A) == 0

        await digest.tick(now=time.time() + 3605)
        batch_id, = await h.store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
        await filing.tick()
        batch, value = (await _decisions(h))[batch_id]
        assert (batch, value["disposition"], value["outcome"]) == ("delivery", "next_wake", "pending")
        assert value["member_notice_ids"] == [member]

        claimed = await h.store.claim_outbound_notice(batch_id, owner=queue.owner, lease_s=queue.config.lease_s, force=True)
        assert await queue._retry(claimed, "fixture transport failure", "inspect original attempt") == "terminal"
        await filing.tick()
        records = await _decisions(h)
        assert set(records) == {member, batch_id}
        for key in records:
            kind, value = records[key]
            assert (kind, value["disposition"], value["outcome"]) == ("failure", "next_wake", "undeliverable")
            assert value["source_delivery"] == key
        assert records[member][1]["carrier_notice_id"] == batch_id
        scanned = await h.store.read_feature(audit)
        assert scanned["decision_outcomes"] == {"next_wake": {"undeliverable": 2}}
        await ledger.request("rebuild", {}, OPERATOR)
        assert await _decisions(h) == records
        assert h.inputs_at(SEAT_A) == 0

    _run(tmp_path, journey, digest=True, front_desk=True)


def test_drop_is_not_a_failed_or_confirmed_paste(tmp_path):
    from outbound_notices import OutboundNoticeQueue

    async def journey(h):
        _, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await queue.enqueue(kind="tree_idle", dedupe_key="quiet-tree", recipient_stream_id=SEAT_A,
                            body="Idle tree", tell_id="quiet-tree")
        assert not await queue.deliver_now("quiet-tree")
        await filing.tick()
        kind, pointer = (await _decisions(h))["quiet-tree"]
        assert (kind, pointer["disposition"], pointer["outcome"]) == ("delivery", "dropped", "discarded")
        assert h.inputs_at(SEAT_A) == 0

    _run(tmp_path, journey, digest=True, front_desk=True)


def test_canonical_dispatch_and_ordinary_operator_send_file_distinct_sources(tmp_path):
    import asyncio

    from test_thread_brief import OPERATOR
    from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead
    from thread_delivery_events import audit

    async def journey(h):
        ledger, filing = await setup_filing(h)
        completed = asyncio.Event()
        physical = {}

        async def dispatch(route):
            physical["id"] = route["dispatch_id"]
            result = await h.comms.send_assistant_backend({
                "stream_id": route["route_target"], "from_stream_id": route["stream_id"],
                "text": json.loads(route["route_json"])["direct_envelope"]["wire_body"],
                "request_id": route["dispatch_id"], "_assistant_expected_generation": route["route_target_generation"],
            })
            physical["confirmed"] = result["submission_confirmed"]
            completed.set()
            return result

        h.composite.dispatch = dispatch
        auth = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        try:
            accepted = await h.server._on_send({
                "stream_id": COMPOSITE_CHAT, "text": "Canonical chat input",
                "request_id": "canonical", "optimistic_id": "canonical", "_auth_context": auth,
            })
            assert accepted["submission_confirmed"]
            await asyncio.wait_for(completed.wait(), timeout=3)
            assert physical["confirmed"]
            await _bind_lane_lead(h, SEAT_B)
            ordinary = await h.server._on_send({
                "stream_id": SEAT_B, "text": "Ordinary direct message",
                "request_id": "ordinary", "_auth_context": auth,
            })
            assert ordinary["submission_confirmed"]
            await filing.tick()
            await ledger.shadow.task
            shadow = (await ledger.request("audit", {}, OPERATOR))["delivery_shadow"]
            assert shadow["paths"]["operator_dispatch"]["agree"] == 1
            assert shadow["paths"]["send"]["agree"] == 1

            rows = await _decisions(h)
            assert len(rows) == 2
            canonical = rows["dispatch:" + physical["id"]][1]
            assert canonical["sources"] == [["operator_message", COMPOSITE_CHAT, "canonical"]]
            assert canonical["recipient_stream_id"] == SEAT_A
            assert any(value[1]["sources"] == [["direct_message", SEAT_B, "ordinary"]] for value in rows.values())
            assert h.inputs_at(SEAT_A) == h.inputs_at(SEAT_B) == 1

            def canonical_source_rows(conn):
                return [tuple(row) for row in conn.execute("""SELECT entry_kind,subject_id FROM v2_thread_entries
                    WHERE entry_kind NOT IN ('delivery','failure') ORDER BY 1,2""")]
            expected = [("direct_message", "ordinary"), ("operator_message", "canonical")]
            assert await h.store.read_feature(canonical_source_rows) == expected
            measured = await h.store.read_feature(audit)
            assert sum(group["both_filed"] for group in measured["groups"]) == 2
            await ledger.request("rebuild", {}, OPERATOR)
            assert await h.store.read_feature(canonical_source_rows) == expected
            assert await _decisions(h) == rows
        finally:
            await h.composite.stop()

    _run(tmp_path, journey, digest=True, front_desk=True)


def test_record_only_send_keeps_backend_transcript_without_a_wake(tmp_path):
    from assistant_composite import AssistantComposite, AssistantCompositeConfig
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead

    async def journey(h):
        _, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        backend = AssistantComposite(h.store, config=AssistantCompositeConfig(
            enabled=True, name="hidden", stream_id="localhost:hidden", astra_stream_id=SEAT_B,
        ))
        h.server.assistant_composites["hidden"] = backend
        for _ in range(2):
            sent = await h.send(to_stream_id=SEAT_B, request_id="recorded", text="Routine record")
            assert sent["delivery"] == "persisted" and not sent["submission_confirmed"]
        await filing.tick()
        [record] = (await _decisions(h)).values()
        entry_kind, pointer = record
        assert (entry_kind, pointer["disposition"], pointer["outcome"]) == ("delivery", "record_only", "persisted")
        assert pointer["event_identity"] == "assistant-ingress:send:recorded"
        assert pointer["recipient_stream_id"] == SEAT_B
        assert await h.receipts(SEAT_B) == (0, 0)
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


def test_attachment_keeps_one_exact_wire_and_files_its_decisions(tmp_path, monkeypatch):
    import time

    import thread_tags as tags
    from test_thread_brief import OPERATOR
    from thread_delivery_events import audit

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, filing = await setup_filing(h)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)
        inputs = []

        async def paste(name, text, *, on_enter=None):
            assert name == SEAT_A.split(":", 1)[1]
            inputs.append(text)
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": "delivery-trigger"},
            }, identity="delivery-trigger", limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)
        digest = h.composite.front_desk_digest
        held = await h.tell(tell_id="context", text="Quiet context")
        member_id = held["front_desk_hold_id"]
        assert inputs == []
        await digest.tick()
        batch_id, = digest.offers
        await filing.tick()
        wake = await h.tell(tell_id="wake-trigger", text="GATE Immediate action")
        assert wake["submission_confirmed"]
        await digest.tick()
        await filing.tick()

        wire, = inputs
        assert "GATE Immediate action" in wire and "Quiet context" in wire
        decisions = await _decisions(h)
        assert set(decisions) == {member_id, batch_id, "tell:wake-trigger"}
        trigger = decisions["tell:wake-trigger"][1]
        batch = decisions[batch_id][1]
        member = decisions[member_id][1]
        assert (trigger["disposition"], trigger["outcome"]) == ("immediate", "delivered")
        assert (batch["disposition"], batch["outcome"], batch["path"]) == ("next_wake", "delivered", "genuine_wake")
        assert batch["member_notice_ids"] == [member_id]
        assert batch["trigger_receipt_id"] == "wake-trigger"
        assert batch["proof"]["proof_event_id"] == trigger["proof"]["proof_event_id"]
        assert (member["disposition"], member["outcome"], member["carrier_notice_id"]) == (
            "next_wake", "delivered", batch_id,
        )
        coverage = await h.store.read_feature(audit)
        assert sum(group["total"] for group in coverage["groups"] if group["unit"] == "physical") == 1
        assert sum(group["total"] for group in coverage["groups"] if group["unit"] == "logical") == 2
        await ledger.request("rebuild", {}, OPERATOR)
        assert await _decisions(h) == decisions

    _run(tmp_path, journey, digest=True, front_desk=True)


def test_tell_late_proof_replaces_pending_outcome_after_restart(tmp_path, monkeypatch):
    import asyncio

    from thread_filing import ThreadLedgerFiling

    async def journey(h):
        ledger, filing = await setup_filing(h)
        held_before_finalizing = asyncio.Event()
        resume = asyncio.Event()
        promote = h.store.promote_tell_delivery

        async def pause(*args, **kwargs):
            if kwargs.get("prepared_result") is not None:
                held_before_finalizing.set()
                await resume.wait()
            return await promote(*args, **kwargs)

        monkeypatch.setattr(h.store, "promote_tell_delivery", pause)
        attempted = asyncio.create_task(h.tell(tell_id="late-tell", text="GATE Verify late proof"))
        try:
            await asyncio.wait_for(held_before_finalizing.wait(), timeout=3)
            await filing.tick()
            [pending] = (await _decisions(h)).values()
            assert (pending[1]["disposition"], pending[1]["outcome"]) == ("immediate", "pending")
        finally:
            resume.set()
            assert (await attempted)["submission_confirmed"]
        await ThreadLedgerFiling(ledger).tick()
        rows = await _decisions(h)
        assert set(rows) == {"tell:late-tell"}
        assert rows["tell:late-tell"][1]["outcome"] == "delivered"
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True)


def test_outbox_tell_stamp_is_a_dimension_of_one_physical_input(tmp_path, monkeypatch):
    import time

    import thread_tags as tags
    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)

        async def paste(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            h.tmux.inputs.append((name, text))
            identity = f"notice-event-{len(h.tmux.inputs)}"
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)
        for key in ("notice-with-stamp", "notice-with-null"):
            await queue.enqueue(kind="wake", dedupe_key=key, recipient_stream_id=SEAT_A,
                                body="Wake now.", tell_id=key)
            assert await queue.deliver_now(key), await h.store.outbound_notice_for_dedupe(key)
        # Simulate a retained receipt that predates sender stamps, keeping the
        # confirmed response and every transport identity as originally written.
        def legacy(conn):
            with conn:
                conn.execute("""UPDATE v2_tell_deliveries
                    SET reply=json_remove(reply,'$.delivery.sender_kind') WHERE tell_id='notice-with-null'""")
        await h.store.submit(legacy)
        await filing.tick()
        records = await _decisions(h)
        assert set(records) == {"notice-with-stamp", "notice-with-null"}
        measured = await h.store.read_feature(audit)
        assert h.inputs_at(SEAT_A) == 2
        assert {(row["path"], row["sender_kind"], row["tell_receipt"], row["total"]) for row in measured["groups"]} == {
            ("outbox", "unknown", True, 1), ("outbox", None, True, 1),
        }

    _run(tmp_path, journey, digest=True, front_desk=True)


def test_rebuild_preserves_the_typed_inline_source(tmp_path):
    from test_thread_brief import OPERATOR
    from thread_delivery_events import SourceJoins

    async def journey(h):
        ledger, filing = await setup_filing(h)
        # The sibling source module identifies this exact inline advisory as a
        # notice. The original receipt otherwise resembles an unattributed tell.
        canonical = ("notice", "", "fixture-context")
        filing.delivery_sources = SourceJoins(inline=lambda conn, row: canonical)
        confirmed = await h.comms.tell({
            "stream_id": SEAT_A, "message": "Synthetic typed advisory", "tell_id": "source-roundtrip",
        })
        assert confirmed["submission_confirmed"] and h.inputs_at(SEAT_A) == 1
        await filing.tick()
        before = (await _decisions(h))["tell:source-roundtrip"][1]
        assert before["sources"] == [list(canonical)]
        await ledger.request("rebuild", {}, OPERATOR)
        after = (await _decisions(h))["tell:source-roundtrip"][1]
        assert after["sources"] == before["sources"]
        assert after == before

    _run(tmp_path, journey, front_desk=True)


def _capture_notice_proof(h, monkeypatch, target=SEAT_A):
    import time

    import thread_tags as tags

    monkeypatch.setattr(h.comms, "_ingest_reads", lambda stream: stream == target)

    async def paste(name, text, *, on_enter=None):
        if on_enter:
            on_enter(time.monotonic())
        h.tmux.inputs.append((name, text))
        identity = f"notice-proof-{len(h.tmux.inputs)}"
        await h.store.append_session_event(target, {
            "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
            "raw": {"jsonl_record_uuid": identity},
        }, identity=identity, limit=100)

    monkeypatch.setattr(h.tmux, "paste", paste)


@pytest.mark.parametrize("kind", ["report", "watch", "wake"])
def test_ordinary_queue_receipt_keeps_exact_origin(tmp_path, monkeypatch, kind):
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        _capture_notice_proof(h, monkeypatch, SEAT_B)
        queue = OutboundNoticeQueue(h.store, h.comms)
        paste = h.tmux.paste
        before_input = []

        async def capture_prepared(name, text, **kwargs):
            prepared = await h.store.get_tell_delivery("queued-tell")
            before_input.append(prepared["delivery"])
            await paste(name, text, **kwargs)

        monkeypatch.setattr(h.tmux, "paste", capture_prepared)
        await h.store.enqueue_outbound_notice(notice_id="physical-notice", kind=kind,
                                             dedupe_key="physical-notice", tell_id="queued-tell",
                                             recipient_stream_id=SEAT_B, body="Queued input to the lead")
        assert await queue.deliver_now("physical-notice")
        receipt = (await h.store.get_tell_delivery("queued-tell"))["delivery"]
        assert receipt["submission_confirmed"] and receipt["proof_state"] == "proven"
        assert receipt.get("notification_answer_generation") is None
        assert h.inputs_at(SEAT_B) == 1
        [prepared] = before_input
        assert prepared["submission_confirmed"] is False
        assert prepared.get("outbound_notice_id") == "physical-notice"
        assert receipt.get("outbound_notice_id") == "physical-notice"

        await filing.tick()
        observed = await h.store.read_feature(audit)
        [group] = observed["groups"]
        assert (group["path"], group["total"], group["delivery_filed"]) == ("outbox", 1, 1)
        assert observed["unattributed_by_notice_kind"] == {}
        assert not await queue.deliver_now("physical-notice") and h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("kind", ["owed_due", "heartbeat_silence", "error_alert", "thread_delivery"])
def test_generation_fenced_queue_receipt_keeps_exact_origin(tmp_path, monkeypatch, kind):
    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        _capture_notice_proof(h, monkeypatch, SEAT_B)
        queue = OutboundNoticeQueue(h.store, h.comms)
        generation = h.gen[SEAT_B]
        paste = h.tmux.paste

        async def verify_prepared(name, text, **kwargs):
            prepared = (await h.store.get_tell_delivery("fenced"))["delivery"]
            assert prepared["outbound_notice_id"] == "fenced"
            assert prepared["submission_confirmed"] is False
            await paste(name, text, **kwargs)

        monkeypatch.setattr(h.tmux, "paste", verify_prepared)
        if kind == "thread_delivery":
            # Slice 4 is off here. Supply its approved generation fence at
            # the same queue-to-Comms seam without changing the producer.
            deliver = h.comms.deliver_outbound_notice

            async def carrier(message, **kwargs):
                assert message["_outbound_notice_kind"] == "thread_delivery"
                return await deliver({**message, "_notification_answer_generation": generation}, **kwargs)

            monkeypatch.setattr(h.comms, "deliver_outbound_notice", carrier)
        await queue.enqueue(kind=kind, dedupe_key="fenced", recipient_stream_id=SEAT_B,
                            body="One generation-fenced input", tell_id="fenced",
                            metadata={"generation": generation, "recipient_generation": generation,
                                      "root_generation": generation})
        assert await queue.deliver_now("fenced")
        notice = await h.store.outbound_notice_for_dedupe("fenced")
        receipt = (await h.store.get_tell_delivery("fenced"))["delivery"]
        assert notice["delivered_at"] and receipt["submission_confirmed"] and h.inputs_at(SEAT_B) == 1
        assert receipt["notification_answer_generation"] == generation and receipt["proof_state"] == "proven"
        assert receipt.get("outbound_notice_id") == notice["notice_id"]

        await filing.tick()
        observed = await h.store.read_feature(audit)
        [group] = observed["groups"]
        assert (group["path"], group["total"], group["delivery_filed"]) == ("outbox", 1, 1)
        assert observed["unattributed_by_notice_kind"] == {}
        assert not await queue.deliver_now("fenced") and h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_delivery_outbox_resumes_at_rollout_without_filing_history(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    import thread_delivery_events as delivery
    import thread_tags as tags

    async def journey(h):
        ledger, filing = await setup_filing(h)
        cutoff = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
        monkeypatch.setattr(delivery, "OUTBOX_ROLLOUT_AT", cutoff)
        before = tags.timestamp(cutoff - timedelta(microseconds=1))

        def retained_history(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=?", (delivery.OUTBOX_ROLLOUT_STATE,))
                rows = [(f"older-{index}", before) for index in range(delivery.PAGE + 1)]
                rows += [("first-eligible", tags.timestamp(cutoff)), ("late-backdated", before)]
                conn.executemany("""INSERT INTO v2_outbound_notices
                    (notice_id,tell_id,dedupe_key,kind,recipient_stream_id,body,payload_digest,created_at)
                    VALUES (?,?,?,'wake',?,'Fixture','digest',?)""",
                    [(identity, identity, identity, SEAT_A, at) for identity, at in rows])
                return conn.execute("SELECT rowid FROM v2_outbound_notices WHERE notice_id='first-eligible'").fetchone()[0]

        first = await h.store.submit(retained_history)
        await ledger.initialize()

        def cursor_and_stamp(conn):
            cursor = delivery._state(conn, delivery.OUTBOX_CURSOR)["position"]
            stamp = delivery._state(conn, delivery.OUTBOX_ROLLOUT_STATE)["happened_at"]
            return cursor, stamp

        position, stamp = await h.store.read_feature(cursor_and_stamp)
        assert position == first - 1
        await filing.tick()
        assert set(await _decisions(h)) == {"first-eligible"}
        after, _ = await h.store.read_feature(cursor_and_stamp)
        await ledger.initialize()
        assert await h.store.read_feature(cursor_and_stamp) == (after, stamp)

    _run(tmp_path, journey, front_desk=True)


def test_pre_fix_unstamped_queue_receipts_use_exact_bounded_cohort(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead
    import thread_delivery_events as delivery
    import thread_tags as tags

    async def journey(h):
        _, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        _capture_notice_proof(h, monkeypatch, SEAT_B)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await queue.enqueue(kind="error_alert", dedupe_key="old-queue", recipient_stream_id=SEAT_B,
                            body="A confirmed queued input", tell_id="old-queue",
                            metadata={"root_generation": h.gen[SEAT_B]})
        assert await queue.deliver_now("old-queue") and h.inputs_at(SEAT_B) == 1
        await filing.tick()
        fixed_at = datetime.now(timezone.utc) - timedelta(seconds=4)
        rollout = fixed_at - timedelta(seconds=30)
        monkeypatch.setattr(delivery, "OUTBOX_ROLLOUT_AT", rollout)

        def retained_receipt(conn, created, key):
            with conn:
                conn.execute("UPDATE v2_thread_filing_state SET happened_at=? WHERE source=?",
                             (tags.timestamp(fixed_at), delivery.OUTBOX_ROLLOUT_STATE))
                conn.execute("""UPDATE v2_tell_deliveries
                    SET created_at=?,reply=json_set(reply,'$.delivery.outbound_notice_id',?,
                        '$.delivery.front_desk_delivery',json(?)) WHERE tell_id='old-queue'""",
                             (created.timestamp(), key, json.dumps(
                                 {"id": "old-queue", "source_kind": "notice"} if key == "wrong-notice" else None)))

        for created, key, expected in (
            (rollout - timedelta(microseconds=1), None, "unattributed"),
            (rollout, None, "pre_fix_unstamped"),
            (fixed_at - timedelta(microseconds=1), "wrong-notice", "unattributed"),
            (fixed_at, None, "unattributed"),
            (rollout, "old-queue", "outbox"),
        ):
            await h.store.submit(lambda conn: retained_receipt(conn, created, key))
            observed = await h.store.read_feature(delivery.audit)
            [group] = observed["groups"]
            assert (group["path"], group["total"], group["delivery_filed"]) == (expected, 1, int(expected == "outbox"))
            assert observed["pre_fix_unstamped_by_notice_kind"] == (
                {"error_alert": 1} if expected == "pre_fix_unstamped" else {})

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_pre_fix_ordinary_queue_receipts_have_a_separate_bounded_count(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from outbound_notices import OutboundNoticeQueue
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead
    import thread_delivery_events as delivery
    import thread_tags as tags
    from thread_ledger import _delivery_audit_lines

    async def journey(h):
        _, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        _capture_notice_proof(h, monkeypatch, SEAT_B)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await queue.enqueue(kind="watch", dedupe_key="legacy-watch", recipient_stream_id=SEAT_B,
                            body="Before the ordinary receipt fix", tell_id="legacy-watch")
        assert await queue.deliver_now("legacy-watch") and h.inputs_at(SEAT_B) == 1
        await filing.tick()
        repaired_at = datetime.now(timezone.utc) - timedelta(seconds=4)
        rollout = repaired_at - timedelta(seconds=30)
        monkeypatch.setattr(delivery, "OUTBOX_ROLLOUT_AT", rollout)

        def retained_receipt(conn, created, stamp, marker):
            with conn:
                conn.execute("""INSERT OR REPLACE INTO v2_thread_filing_state(source,happened_at)
                    VALUES (?,?)""", ("delivery_ordinary_receipt_rollout", tags.timestamp(repaired_at)))
                conn.execute("""UPDATE v2_tell_deliveries
                    SET created_at=?,reply=json_set(reply,
                        '$.delivery.outbound_notice_id',?,
                        '$.delivery.outbound_notice',json(?))
                    WHERE tell_id='legacy-watch'""",
                             (created.timestamp(), stamp, json.dumps(marker)))

        for created, stamp, marker, expected in (
            (rollout - timedelta(microseconds=1), None, True, "unattributed"),
            (rollout, None, True, "pre_fix_ordinary_unstamped"),
            (repaired_at - timedelta(microseconds=1), None, True, "pre_fix_ordinary_unstamped"),
            (repaired_at, None, True, "unattributed"),
            (rollout, None, None, "unattributed"),
            (rollout, "wrong-notice", True, "unattributed"),
            (rollout, "legacy-watch", True, "outbox"),
        ):
            await h.store.submit(lambda conn: retained_receipt(conn, created, stamp, marker))
            observed = await h.store.read_feature(delivery.audit)
            [group] = observed["groups"]
            assert (group["path"], group["total"], group["delivery_filed"]) == (
                expected, 1, int(expected == "outbox"))
            assert observed.get("pre_fix_ordinary_unstamped_by_notice_kind", {}) == (
                {"watch": 1} if expected == "pre_fix_ordinary_unstamped" else {})
            assert observed["pre_fix_unstamped_by_notice_kind"] == {}
            assert ("  pre-fix unstamped ordinary notice kind watch 1" in _delivery_audit_lines(observed)) == (
                expected == "pre_fix_ordinary_unstamped")

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_deliveries_before_the_first_filing_tick_are_filed(tmp_path):
    async def journey(h):
        ledger, filing = await setup_filing(h, tick=False)
        confirmed = await h.tell(tell_id="first-confirmed", text="GATE Before first tick")
        held = await h.tell(tell_id="first-held", text="Quiet admission before first tick")
        assert confirmed["submission_confirmed"] and h.inputs_at(SEAT_A) == 1
        member = held["front_desk_hold_id"]
        await filing.tick()
        await filing.tick()
        decisions = await _decisions(h)
        assert set(decisions) == {"tell:first-confirmed", member}
        assert decisions["tell:first-confirmed"][1]["outcome"] == "delivered"
        held_pointer = decisions[member][1]
        assert held_pointer["admission_receipt"]["tell_id"] == "first-held"
        assert held_pointer["sources"] == [["tell", SEAT_A, "tell:first-held"]]

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_outbox_census_counts_confirmation_before_wrapper_settlement(tmp_path, monkeypatch):
    import asyncio

    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        _capture_notice_proof(h, monkeypatch)
        queue = OutboundNoticeQueue(h.store, h.comms)
        at_settlement = asyncio.Event()
        proceed = asyncio.Event()
        complete = h.store.complete_outbound_notice

        async def pause(*args, **kwargs):
            at_settlement.set()
            await proceed.wait()
            return await complete(*args, **kwargs)

        monkeypatch.setattr(h.store, "complete_outbound_notice", pause)
        await queue.enqueue(kind="wake", dedupe_key="confirmed-notice", recipient_stream_id=SEAT_A,
                            body="Wake now.", tell_id="confirmed-notice")
        task = asyncio.create_task(queue.deliver_now("confirmed-notice"))
        try:
            await asyncio.wait_for(at_settlement.wait(), timeout=3)
            received = await h.store.get_tell_delivery("confirmed-notice")
            assert received["delivery"]["submission_confirmed"] and h.inputs_at(SEAT_A) == 1
            assert received["delivery"]["front_desk_delivery"]["id"] == "confirmed-notice"
            await filing.tick()
            [group] = (await h.store.read_feature(audit))["groups"]
            assert (group["unit"], group["total"], group["outcomes"]) == ("physical", 1, {"delivered": 1})
            assert (await _decisions(h))["confirmed-notice"][1]["outcome"] == "pending"
            assert group["delivery_filed"] == 0
            assert group["reasons"]["delivery_outcome_mismatch"] == 1
        finally:
            proceed.set()
            assert await task
        await filing.tick()
        [group] = (await h.store.read_feature(audit))["groups"]
        assert (group["total"], group["delivery_filed"]) == (1, 1)
        assert group["notice_kind"] == "wake"
        assert group["dispositions"] == {"immediate": 1}
        assert group["outcomes"] == {"delivered": 1}

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_typed_member_uses_its_carrier_settlement_for_the_audit_cutoff(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from outbound_notices import OutboundNoticeQueue
    import thread_tags as tags
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        _capture_notice_proof(h, monkeypatch)
        queue = OutboundNoticeQueue(h.store, h.comms)
        now = datetime.now(timezone.utc)
        member_at = tags.timestamp(now - timedelta(seconds=40))
        cutoff = tags.timestamp(now - timedelta(seconds=20))
        await h.store.enqueue_outbound_notice(
            notice_id="typed-member", kind="front_desk_held", dedupe_key="typed-member", tell_id="typed-member",
            recipient_stream_id=SEAT_A, body="One typed member", created_at=member_at,
            metadata={"root_generation": h.gen[SEAT_A]},
        )
        await queue.enqueue(
            kind="error_alert", dedupe_key="typed-carrier", recipient_stream_id=SEAT_A,
            body="A typed carrier", tell_id="typed-carrier",
            metadata={"root_generation": h.gen[SEAT_A], "front_desk_digest": True,
                      "typed_digest": True, "member_notice_ids": ["typed-member"]},
            created_at=member_at,
        )

        def fold(conn):
            with conn:
                conn.execute("""UPDATE v2_outbound_notices
                    SET terminal_at=?,terminal_reason='folded_into_digest',
                        metadata=json_set(metadata,'$.folded_into_notice_id','typed-carrier')
                    WHERE notice_id='typed-member'""", (member_at,))

        await h.store.submit(fold)
        assert await queue.deliver_now("typed-carrier")
        await filing.tick()
        measured = await h.store.read_feature(lambda conn: audit(conn, cutoff))
        assert {(group["unit"], group["path"], group["total"]) for group in measured["groups"]} == {
            ("physical", "typed_digest", 1), ("logical", "held_member", 1),
        }
        assert measured["decision_outcomes"] == {"next_wake": {"delivered": 2}}
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_null_sender_audit_reuses_filed_source_and_honors_none_correction(tmp_path):
    from test_thread_brief import OPERATOR
    from thread_delivery_events import audit

    async def journey(h):
        ledger, filing = await setup_filing(h)
        confirmed = await h.tell(tell_id="older-null", text="GATE Genuine peer source")
        assert confirmed["submission_confirmed"]
        await filing.tick()

        def legacy(conn):
            with conn:
                conn.execute("""UPDATE v2_tell_deliveries
                    SET reply=json_remove(reply,'$.delivery.sender_kind') WHERE tell_id='older-null'""")
        await h.store.submit(legacy)
        [before] = (await h.store.read_feature(audit))["groups"]
        assert before["sender_kind"] is None
        assert (before["total"], before["both_filed"], before["placed"]) == (1, 1, 1)

        await ledger.request("tag.add", {
            "subject": "delivery:tell:older-null", "tag": "none", "none_reason": "Intentional placement correction",
        }, OPERATOR)
        [after] = (await h.store.read_feature(audit))["groups"]
        assert (after["both_filed"], after["placed"]) == (1, 0)
        assert after["reasons"]["delivery_placement_marked_none"] == 1

    _run(tmp_path, journey, front_desk=True)


def test_legacy_suppression_has_a_counted_nonphysical_gap(tmp_path):
    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await queue.enqueue(kind="tree_idle", dedupe_key="legacy-hidden", recipient_stream_id=SEAT_A,
                            body="An older idle tree", tell_id="legacy-hidden")
        claim = await h.store.claim_outbound_notice("legacy-hidden", owner=queue.owner,
                                                   lease_s=queue.config.lease_s, force=True)
        assert claim is not None and await h.store.terminal_outbound_notice(
            "legacy-hidden", owner=queue.owner, reason="persisted_suppressed", next_action="inspect",
        )
        await filing.tick()
        [group] = (await h.store.read_feature(audit))["groups"]
        assert (group["unit"], group["total"]) == ("decision", 1)
        assert group["reasons"] == {"legacy_suppression_evidence_unavailable": 1}
        assert group["outcomes"] == {"unverified": 1}
        assert h.inputs_at(SEAT_A) == 0

    _run(tmp_path, journey, front_desk=True)


def test_successor_startup_is_counted_across_rebind(tmp_path):
    from datetime import datetime, timedelta, timezone

    import thread_tags as tags
    from test_assistant_composite_addressing import SEAT_B
    from thread_delivery_events import audit

    async def journey(h):
        await setup_filing(h)
        before = datetime.now(timezone.utc)
        cutoff = tags.timestamp(before - timedelta(seconds=5))
        host, seat = SEAT_B.split(":", maxsplit=1)
        assert await h.store.set_spawn_outcome(host, seat, "delivered", request_id="argv-fixture",
                                              delivery_receipt={"transport": "native_argv",
                                                                "proof_generation": h.gen[SEAT_B],
                                                                "delivery_ack_at": tags.timestamp(before)})
        await h.move_to_b()
        def record_rebind(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_rebind_audit
                    (request_id,payload_digest,actor_stream_id,actor_generation,old_binding_json,new_binding_json,
                     outcome,created_at,binding_name) VALUES ('fixture-rebind','fixture','daemon','g',?,?,'ok',?,?)""",
                             (json.dumps({"stream_id": SEAT_A, "generation": h.gen[SEAT_A]}),
                              json.dumps({"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}),
                              tags.timestamp(before + timedelta(seconds=1)), h.composite.config.name))
        await h.store.submit(record_rebind)
        seen = await h.store.read_feature(lambda conn: audit(conn, cutoff))
        assert seen["native_gaps"]["native_startup_prompt"]["retained"] == 1
        assert seen["groups"] == []

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("archived", [False, True], ids=["hot", "retained"])
def test_file_backed_record_only_rebuild_uses_hot_and_archived_events(tmp_path, archived):
    import sqlite3

    from assistant_composite import AssistantComposite, AssistantCompositeConfig
    from retention import EventSchema, ensure_archive_table, initialize_history_pair
    from store_lifecycle_authority import front_desk_spec
    from test_assistant_owed import ROOT
    from test_thread_brief import OPERATOR
    from test_thread_publish_tags import run
    from thread_filing import ThreadLedgerFiling
    import thread_tags as tags

    async def journey(h):
        h.store.lifecycle_front_desk = front_desk_spec(h.composite)
        backend = AssistantComposite(h.store, config=AssistantCompositeConfig(
            enabled=True, name="hidden", stream_id="fixture:hidden", astra_stream_id=ROOT,
        ))
        observed = await backend.suppress_routine_backend_ingress(
            target_stream_id=ROOT, body="Record without waking", msg={"request_id": "stored"}, verb="send",
        )
        assert observed["delivery_status"] == "persisted" and not observed["submission_confirmed"]
        await ThreadLedgerFiling(h.ledger).tick()
        original = await _decisions(h)
        [(_, witness)] = original.values()
        event_id = witness["event_id"]
        def move(conn):
            initialize_history_pair(conn)
            conn.commit()
            event_table = EventSchema(conn)
            ensure_archive_table(conn.history_archive_path, event_table.create_sql, event_table.table)
            event = conn.execute("SELECT * FROM session_event_tail WHERE event_id=?", (event_id,)).fetchone()
            columns = ",".join(event.keys())
            marks = ",".join("?" for _ in event)
            with sqlite3.connect(conn.history_archive_path) as archive:
                archive.execute(f"INSERT INTO session_event_tail ({columns}) VALUES ({marks})", tuple(event))
            with conn:
                conn.execute("DELETE FROM session_event_tail WHERE event_id=?", (event_id,))
        if archived:
            await h.store.submit(move)
        assert await h.store.read_feature(lambda conn: tags.bound_event(conn, event_id), slow=True) is not None
        await h.ledger.request("rebuild", {}, OPERATOR)
        assert await _decisions(h) == original

    run(tmp_path, journey)


def test_conflicting_notice_never_owns_the_confirmed_direct_tell(tmp_path):
    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        receipt = await h.tell(tell_id="reused-tell-id", text="GATE Original direct input")
        assert receipt["submission_confirmed"] and h.inputs_at(SEAT_A) == 1
        await filing.tick()
        await h.store.enqueue_outbound_notice(notice_id="conflicting-wrapper", kind="wake",
                                             dedupe_key="conflicting-wrapper", tell_id="reused-tell-id",
                                             recipient_stream_id=SEAT_A, body="Different notice input")
        queue = OutboundNoticeQueue(h.store, h.comms)
        assert not await queue.deliver_now("conflicting-wrapper")
        wrapper = await h.store.outbound_notice_for_dedupe("conflicting-wrapper")
        assert wrapper["delivered_at"] is None
        assert json.loads(wrapper["metadata"])["terminal_transport_code"] == "tell_id_conflict"
        receipt = await h.store.get_tell_delivery("reused-tell-id")
        assert "outbound_notice_id" not in receipt["delivery"]
        await filing.tick()
        groups = (await h.store.read_feature(audit))["groups"]
        assert {(g["unit"], g["path"], g["total"], tuple(g["outcomes"])) for g in groups} == {
            ("physical", "tell", 1, ("delivered",)), ("decision", "outbox", 1, ("cancelled",)),
        }
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True)


def test_exact_retained_hold_alias_resolves_legacy_suppression(tmp_path):
    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await queue.enqueue(kind="watch", dedupe_key="quiet-wrapper", recipient_stream_id=SEAT_A,
                            body="Quiet watcher context", tell_id="quiet-wrapper")
        assert not await queue.deliver_now("quiet-wrapper")

        def legacy(conn):
            with conn:
                row = conn.execute("""SELECT notice_id FROM v2_outbound_notices WHERE kind='front_desk_held'
                    AND json_extract(metadata,'$.logical_delivery_id')='quiet-wrapper'""").fetchone()
                assert row is not None
                conn.execute("""UPDATE v2_outbound_notices
                    SET metadata=json_remove(metadata,'$.delivery_disposition') WHERE notice_id='quiet-wrapper'""")
        await h.store.submit(legacy)
        await filing.tick()
        decision = (await _decisions(h))["quiet-wrapper"][1]
        assert (decision["disposition"], decision["outcome"]) == ("next_wake", "held")
        assert h.inputs_at(SEAT_A) == 0
        measured = await h.store.read_feature(audit)
        assert all(g["path"] != "legacy_suppression" for g in measured["groups"])
        assert measured["decision_outcomes"] == {"next_wake": {"held": 1}}

    _run(tmp_path, journey, front_desk=True, digest=True)


@pytest.mark.parametrize("direct_marker", [False, None], ids=["direct-stamp", "legacy-null"])
def test_audit_counts_receipt_without_exact_notice_binding_as_unattributed(tmp_path, monkeypatch, direct_marker):
    from outbound_notices import OutboundNoticeQueue
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        _capture_notice_proof(h, monkeypatch)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await queue.enqueue(kind="wake", dedupe_key="old-notice", recipient_stream_id=SEAT_A,
                            body="One definitive input", tell_id="old-notice")
        assert await queue.deliver_now("old-notice")

        def legacy(conn):
            with conn:
                conn.execute("""UPDATE v2_tell_deliveries SET reply=json_remove(reply, '$.delivery.front_desk_delivery',
                    '$.delivery.outbound_notice', '$.delivery.outbound_notice_id') WHERE tell_id='old-notice'""")
                if direct_marker is False:
                    conn.execute("""UPDATE v2_tell_deliveries SET reply=json_set(
                        reply,'$.delivery.outbound_notice',json('false')) WHERE tell_id='old-notice'""")
        await h.store.submit(legacy)
        await filing.tick()
        observed = await h.store.read_feature(audit)
        groups = observed["groups"]
        assert [(g["unit"], g["path"], g["total"]) for g in groups] == [("physical", "unattributed", 1)]
        assert groups[0]["reasons"] == {"receipt_ownership_unattributed": 1}
        assert groups[0]["notice_kind"] == "wake"
        assert observed["unattributed_by_notice_kind"] == {"wake": 1}
        assert groups[0]["delivery_filed"] == 0 and h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_audit_uses_trusted_status_notice_event_binding(tmp_path, monkeypatch):
    from outbound_notices import NOTICE_KIND_STATUS_CARD, OutboundNoticeQueue
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        _capture_notice_proof(h, monkeypatch)
        queue = OutboundNoticeQueue(h.store, h.comms)
        identity = "trusted-audit-status"
        await queue.enqueue(kind=NOTICE_KIND_STATUS_CARD, dedupe_key=identity, recipient_stream_id=SEAT_A,
                            body="Status check", tell_id=identity)
        assert await queue.deliver_now(identity)
        notice = await h.store.outbound_notice_for_dedupe(identity)
        proof = json.loads(notice["proof_binding"])
        assert proof["notice_id"] == identity and h.inputs_at(SEAT_A) == 1

        def legacy(conn):
            with conn:
                conn.execute("""UPDATE v2_tell_deliveries
                    SET reply=json_remove(reply,'$.delivery.front_desk_delivery',
                        '$.delivery.outbound_notice', '$.delivery.outbound_notice_id') WHERE tell_id=?""", (identity,))

        await h.store.submit(legacy)
        await filing.tick()
        observed = await h.store.read_feature(audit)
        [group] = observed["groups"]
        assert (group["path"], group["total"], group["delivery_filed"]) == ("outbox", 1, 1)
        assert observed["unattributed_by_notice_kind"] == {}

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("same_recipient", [True, False], ids=["same-recipient", "different-recipient"])
def test_matching_notice_text_cannot_reassign_an_independent_tell(tmp_path, same_recipient):
    from outbound_notices import ensure_notice_marker
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead
    from thread_delivery_events import audit

    async def journey(h):
        _, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        identity = "independent-with-notice-marker"
        body = ensure_notice_marker(identity, "GATE Identical notice body")
        confirmed = await h.comms.tell({"stream_id": SEAT_A, "tell_id": identity, "message": body})
        assert confirmed["submission_confirmed"] and h.inputs_at(SEAT_A) == 1
        await filing.tick()
        direct = await h.store.get_tell_delivery(identity)
        assert direct["delivery"]["outbound_notice"] is False
        assert "outbound_notice_id" not in direct["delivery"]
        target = SEAT_A if same_recipient else SEAT_B
        wrapper = await h.store.enqueue_outbound_notice(
            notice_id="new-claim", kind="wake", dedupe_key="new-claim", tell_id=identity,
            recipient_stream_id=target, body=body,
        )
        assert wrapper["delivered_at"] is None and wrapper["attempts"] == 0
        observed = await h.store.read_feature(audit)
        assert [(g["path"], g["recipient_stream_id"], g["total"]) for g in observed["groups"]] == [
            ("tell", SEAT_A, 1),
        ]
        assert observed["unattributed_by_notice_kind"] == {}
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("resolved", [False, True], ids=["legacy", "switched"])
@pytest.mark.parametrize("lost_receipt", [False, True], ids=["retained", "lost"])
def test_attempted_desk_failure_follows_authenticated_source_lane(
        tmp_path, monkeypatch, resolved, lost_receipt):
    import time
    from types import SimpleNamespace

    import digest_delivery_proof
    from outbound_notices import OutboundNoticeConfig, OutboundNoticeQueue
    from store import TELL_RETENTION
    from submission_events import EventWatermark, PROOF_TERMINAL_BOUND_S
    from test_assistant_composite_addressing import ALIAS, HOST, SENDER
    from test_thread_brief import LANE, OPERATOR
    from thread_filing import ThreadLedgerFiling
    from thread_subscription import NOTICE_KIND, _delivery_id, queue_copy
    from v2_runtime import iso_now

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await h.tell(tell_id="source-blocker", text="BLOCKER Synthetic original source")
        await filing.tick()
        subject = ("tell", SEAT_A, "tell:source-blocker")
        notice_id = _delivery_id(subject[2], json.dumps(list(subject[:2])))

        def admit(conn):
            with conn:
                entry = SimpleNamespace(subject=subject, kind="tell", detail="blocker", text="Synthetic copy")
                rowid = conn.execute("SELECT rowid FROM v2_tell_deliveries WHERE tell_id='source-blocker'").fetchone()[0]
                queue_copy(conn, entry, (SEAT_A, h.gen[SEAT_A]), "immediate", lane_id=LANE,
                           position=rowid, event_id=None, resolved=resolved)

        await h.store.submit(admit)
        await h.move_to_b()
        config = OutboundNoticeConfig(lease_s=60, max_attempts=2)
        queue = OutboundNoticeQueue(h.store, h.comms, config=config)
        claim = await h.store.claim_outbound_notice(notice_id, owner=queue.owner, lease_s=60)
        assert claim["kind"] == ("thread_delivery" if resolved else NOTICE_KIND)
        assert (claim["recipient_stream_id"], json.loads(claim["metadata"])["root_generation"]) == (
            SEAT_B, h.gen[SEAT_B],
        )
        route, wire = await h.comms._route({"stream_id": SEAT_B, "message": claim["body"]})
        await h.comms._prepare_answer_input({
            "tell_id": notice_id, "_outbound_notice_kind": NOTICE_KIND, "_outbound_notice_id": notice_id,
            "_notification_answer_generation": h.gen[SEAT_B],
        }, route, wire, EventWatermark(SEAT_B, 0, "reachable"))
        assert await h.store.fail_outbound_notice(
            notice_id, owner=queue.owner, error="submission_proof_pending", next_attempt_at=0, next_action="retry",
        )
        desk_c = f"{HOST}:seat-c"
        new_seat = await h.sessions.open(HOST, "seat-c", provider="claude", pane_status="pane_alive")
        generation_c = new_seat["session_generation"]
        await h.store.recover_assistant_binding(name=ALIAS, target_stream_id=desk_c, target_generation=generation_c)
        await h.composite.load_binding()
        await h.store.mark_closed(HOST, "seat-b", closed_at=iso_now(), pane_status="pane_dead",
                                  expected_generation=h.gen[SEAT_B])
        await filing.tick()

        if lost_receipt:
            def remove_native(conn):
                with conn:
                    conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (notice_id,))

            await h.store.submit(remove_native)
            await queue.drain_once(force=True)
            waiting = await h.store.outbound_notice_for_dedupe(notice_id)
            observed_at = json.loads(waiting["metadata"])["submission_uncertainty_observed_at"]
            assert waiting["last_error"] == "submission_proof_pending" and not waiting["terminal_at"]
            assert waiting["recipient_stream_id"] == SEAT_B
            queue = OutboundNoticeQueue(h.store, h.comms, config=config)
            await queue.drain_once(force=True)
            waiting = await h.store.outbound_notice_for_dedupe(notice_id)
            assert not waiting["terminal_at"]
            assert json.loads(waiting["metadata"])["submission_uncertainty_observed_at"] == observed_at
            monkeypatch.setattr(digest_delivery_proof, "time", SimpleNamespace(
                time=lambda: time.time() + PROOF_TERMINAL_BOUND_S + 1, monotonic=time.monotonic,
            ))

        await queue.drain_once(force=True)
        stored = await h.store.outbound_notice_for_dedupe(notice_id)
        assert stored["terminal_reason"] == "submission_proof_unavailable" and not stored["delivered_at"]
        assert len(h.tmux.inputs) == 1
        assert await h.store.list_outbound_notice_ids(kinds={claim["kind"]}, force=True) == []

        desk = {"token_verified": True, "stream_id": desk_c, "session_generation": generation_c}

        async def inspect_timeline():
            result = await ledger.request("timeline", {"lane": LANE, "kind": "failure"}, desk)
            [failure] = result["entries"]
            witness = failure["pointer"]
            assert (failure["subject_id"], failure["entry_kind"], failure["detail"]) == (
                notice_id, "failure", "delivery",
            )
            assert witness["sources"] == [list(subject)]
            assert witness["source_id"] == subject[2]
            assert witness["sender_stream_id"] == SENDER
            assert witness["lane_id"] == LANE and witness["admitted_at"] == claim["created_at"]
            assert (witness["recipient_stream_id"], witness["recipient_generation"]) == (SEAT_B, h.gen[SEAT_B])
            assert witness["cohort"] == "front_desk"
            assert witness["terminal_reason"] == "submission_proof_unavailable"
            assert "Delivery proof unavailable" in result["text"]
            assert "Synthetic copy" not in result["text"]
            return witness

        await filing.tick()
        original = await inspect_timeline()

        if not lost_receipt and not resolved:
            # A late matching USER occurrence cannot re-open the terminal copy.
            late = {"stream_id": SEAT_B, "provider": "claude", "kind": "USER", "text": wire,
                    "timestamp": iso_now(), "raw": {"jsonl_record_uuid": "late-original"}}
            await h.store.append_session_event(SEAT_B, late, identity="late-original", limit=20)
            assert (await h.store.get_tell_delivery(notice_id))["reply"]["submission_confirmed"] is False
            assert await h.store.reconcile_prior_boot_tells() == 0
            for index in range(TELL_RETENTION + 1):
                await h.store.put_tell_delivery(f"retention-{index}", {"reply": {"delivery_status": "delivered"}})
            assert await h.store.get_tell_delivery(notice_id) is None

        await ledger.request("rebuild", {}, OPERATOR)
        await ThreadLedgerFiling(ledger).tick()
        assert await inspect_timeline() == original
        assert await h.store.outbound_notice_for_dedupe(notice_id) == stored
        assert len(h.tmux.inputs) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("thread_owned", [False, True])
def test_handoff_files_successor_on_first_tick(tmp_path, monkeypatch, thread_owned):
    from datetime import datetime, timedelta, timezone

    from outbound_notices import OutboundNoticeQueue
    from test_thread_brief import LANE, OPERATOR
    from test_thread_leads import seat
    from test_thread_registry import command, configure, opened
    from thread_delivery_events import LeadHistory, _when
    from thread_tags import timestamp

    async def journey(h):
        h.ledger, filing = await setup_filing(h)
        h.composite.thread_ledger = h.ledger
        old = await seat(h, "fixture-root:former", role="lead")
        if thread_owned:
            await configure(h)
            thread = await opened(h, "Project updates")
            await command(h, "lead.set", thread, stream=old["stream_id"])

        def staff(conn):
            with conn:
                conn.execute("UPDATE sessions SET role='lead' WHERE host || ':' || session_name=?", (SEAT_B,))
                conn.execute("""UPDATE v2_assistant_composite_lanes SET stream_id=?,bound_stream_id=?,
                    bound_generation=?,accountable_thread_id=? WHERE lane_id=?""",
                    (h.composite.config.stream_id, old["stream_id"], old["session_generation"],
                     thread if thread_owned else None, LANE))

        await h.store.submit(staff)

        # Lane timestamps have milliseconds, queued notices can have whole seconds.
        async def handoff(source, target, offset):
            stamp = timestamp(datetime.now(timezone.utc) + timedelta(seconds=offset))
            with monkeypatch.context() as patch:
                patch.setattr("store_work_lanes._now", lambda: stamp)
                moved, = await h.store.work_lane_handoff(source, target)
                assert moved["lane_id"] == LANE

        await handoff(old["stream_id"], SEAT_B, -2)
        receipt = await h.tell(to_stream_id=SEAT_B, tell_id="after-handoff", text="GATE Work received")
        assert receipt["submission_confirmed"]

        # A queued delivery needs the lead at settlement, even after a second handoff.
        _capture_notice_proof(h, monkeypatch, SEAT_B)
        queue = OutboundNoticeQueue(h.store, h.comms)
        await h.store.enqueue_outbound_notice(notice_id="handoff-report", kind="report",
            dedupe_key="handoff-report", tell_id="lead-report", recipient_stream_id=SEAT_B, body="Progress")
        assert await queue.deliver_now("handoff-report")
        next_lead = await seat(h, "fixture-root:later", role="lead")
        await handoff(SEAT_B, next_lead["stream_id"], 2)
        await filing.tick()
        decisions = await _decisions(h)
        entry, pointer = decisions["tell:after-handoff"]
        assert entry == "delivery" and pointer["cohort"] == "bound_lead"
        entries = (await h.ledger.request("timeline", {"lane": LANE, "kind": "tell"}, OPERATOR))["entries"]
        assert [e["subject_id"] for e in entries] == ["tell:after-handoff"]

        assert "handoff-report" in decisions, list(decisions)
        assert decisions["handoff-report"][1]["cohort"] == "bound_lead"

        def check(conn):
            change, later = conn.execute("""SELECT created_at FROM v2_work_lane_events
                                       WHERE lane_id=? AND operation='lead_handoff' ORDER BY rowid""", (LANE,))
            at = _when(change[0])
            history = LeadHistory(conn)
            assert history.bound(SEAT_B, h.gen[SEAT_B], at)
            outgoing, = (prior for lane, when, _, prior in history._changes(SEAT_B)
                         if lane == LANE and when == _when(later[0]))
            assert outgoing == {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
            assert not history.bound(SEAT_B, h.gen[SEAT_B], _when(later[0]))
            assert not history.bound(SEAT_B, "another-generation", at)
            assert not history.bound(old["stream_id"], old["session_generation"], at)

        await h.store.read_feature(check)

    _run(tmp_path, journey, front_desk=True, digest=True)
