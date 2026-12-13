"""Conversation can ask standing authority once without changing route ownership."""
import asyncio
import json

import pytest

from outbound_notices import OutboundNoticeQueue
from store import Store
from test_assistant_standing_authority import setup_case
from test_assistant_composite import AUTHORITY_STREAM, COMPOSITE_STREAM, CONVERSATION_STREAM, LEAD_STREAM


def request(**overrides):
    return {"operation": "authority.request", "request_id": "escalation-one",
            "composite_stream_id": COMPOSITE_STREAM, "dispatch_id": "luna-dispatch",
            "payload": {"reason": "Coordinate work across existing owners"}, **overrides}


def test_authority_request_is_atomic_frozen_and_once_per_dispatch():
    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, authority, _, _ = await setup_case(store)
            before = await store.find_assistant_composite_route_by_dispatch("luna-dispatch")
            result = await c.operation(request(), actor_stream_id=CONVERSATION_STREAM)
            assert result["authority_request"]["delivery_status"] == "queued"
            assert not result["authority_request"]["submission_confirmed"]
            assert (await c.operation(request(), actor_stream_id=CONVERSATION_STREAM))["duplicate"]
            with pytest.raises(ValueError, match="authority_request_exists"):
                await c.operation(request(request_id="another-key"), actor_stream_id=CONVERSATION_STREAM)
            with pytest.raises(ValueError, match="idempotency_conflict"):
                await c.operation(request(payload={"reason": "changed"}), actor_stream_id=CONVERSATION_STREAM)
            rows = await store.submit(lambda conn: [dict(r) for r in conn.execute("SELECT * FROM v2_outbound_notices")])
            assert len(rows) == 1 and rows[0]["recipient_stream_id"] == AUTHORITY_STREAM
            metadata = json.loads(rows[0]["metadata"])
            assert metadata["authority_generation"] == authority["session_generation"]
            context = metadata["authority_context"]
            assert context["original_message_id"] == "operator-input"
            assert context["dispatch_id"] == "luna-dispatch"
            assert context["message"] == before["body"]
            assert (await store.find_assistant_composite_route_by_dispatch("luna-dispatch")) == before
        finally: store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("change", [None, "generation", "closed", "configuration", "redirect"])
def test_real_outbox_and_comms_policy_deliver_once_to_bound_authority(change):
    from dataclasses import replace
    from types import SimpleNamespace
    from comms import Comms
    from sessions import Sessions
    from main import assemble_sessions

    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, _, _, _ = await setup_case(store)
            await c.operation(request(), actor_stream_id=CONVERSATION_STREAM)
            if change in {"generation", "closed"}:
                def alter(conn):
                    host, name = AUTHORITY_STREAM.split(":")
                    if change == "generation":
                        conn.execute("UPDATE v2_session_generations SET generation='replacement' WHERE host=? AND session_name=?", (host, name))
                    else:
                        conn.execute("UPDATE sessions SET status='closed' WHERE host=? AND session_name=?", (host, name))
                    conn.commit()
                await store.submit(alter)
            elif change == "configuration":
                c.config = replace(c.config, astra_stream_id=LEAD_STREAM)
            sessions = assemble_sessions(store, tmux=None, local_host=AUTHORITY_STREAM.split(":")[0])
            await sessions.refresh()
            comms = Comms(store, sessions, SimpleNamespace(tmux=None))
            comms.assistant_ingress_policy = c.suppress_routine_backend_ingress
            calls = []
            # Only host routing and actual provider injection are substituted.
            # Queue, both Comms policy calls, marker, generation fences and locks run.
            async def route(msg):
                target = LEAD_STREAM if change == "redirect" else msg["stream_id"]
                return {"final_target": target, "original_target": msg["stream_id"],
                        "forwarded": change == "redirect", "hops": [target]}, msg["message"]
            async def inject(msg, tell_id, routed, body, digest):
                calls.append(body)
                return {"delivery_status": "delivered", "submission_confirmed": True}
            comms._route = route
            comms._deliver_tell = inject
            queue = OutboundNoticeQueue(store, comms)
            await queue.drain_once(limit=5, force=True)
            await queue.drain_once(limit=5, force=True)
            row = await store.submit(lambda conn: dict(conn.execute("SELECT * FROM v2_outbound_notices").fetchone()))
            outcomes = await store.submit(lambda conn: [dict(r) for r in conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE kind='delivery_outcome'")])
            if change:
                # The original never reaches a stale target; its requester gets one outcome notice.
                original = [body for body in calls if not body.startswith("[pentacle-notice:outcome:")]
                assert not original and row["terminal_at"] and not row["delivered_at"]
                assert [o["dedupe_key"] for o in outcomes] == ["outcome:" + row["notice_id"]]
                assert outcomes[0]["recipient_stream_id"] == row["source_stream_id"] != AUTHORITY_STREAM
            else:
                assert len(calls) == 1 and row["delivered_at"] and not row["terminal_at"]
                assert "[pentacle-notice:" in calls[0] and "authority_context=" in calls[0]
                replay = await c.operation(request(), actor_stream_id=CONVERSATION_STREAM)
                assert replay["authority_request"]["delivery_status"] == "delivered"
        finally: store.stop()
    asyncio.run(go())


def test_lane_ruling_notice_wakes_non_astra_target_while_composite_authority_stays_pinned():
    from outbound_notices import ASSISTANT_AUTHORITY_REQUEST_TOKEN
    from sessions import VerbError

    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, _, _, _ = await setup_case(store)
            non_astra = LEAD_STREAM
            assert non_astra != c.config.astra_stream_id and not c.is_backend_stream(non_astra)
            # A lane-ruling request OR result notice wakes its own bound target,
            # which is validated against the durable ruling row in comms rather
            # than pinned to the astra backend seat.
            for extra in ({"_assistant_lane_ruling": True, "_assistant_lane_ruling_request_id": "ruling-x"},
                          {"_assistant_lane_ruling": True}):
                assert await c.suppress_routine_backend_ingress(
                    target_stream_id=non_astra, body="[Assistant lane ruling] x",
                    msg={"tell_id": "t", "_assistant_authority_request_token": ASSISTANT_AUTHORITY_REQUEST_TOKEN,
                         "_assistant_authority_request_generation": "g", **extra},
                    verb="notice") is None
            # The composite's OWN decision-authority request (no lane-ruling
            # marker) is still rejected for a non-astra target...
            with pytest.raises(VerbError, match="configured assistant authority changed"):
                await c.suppress_routine_backend_ingress(
                    target_stream_id=non_astra, body="[assistant composite authority request]\nx",
                    msg={"tell_id": "t2", "_assistant_authority_request_token": ASSISTANT_AUTHORITY_REQUEST_TOKEN,
                         "_assistant_authority_request_generation": "g"}, verb="notice")
            # ...and delivered when it targets the astra backend seat.
            assert await c.suppress_routine_backend_ingress(
                target_stream_id=c.config.astra_stream_id, body="[assistant composite authority request]\nx",
                msg={"tell_id": "t3", "_assistant_authority_request_token": ASSISTANT_AUTHORITY_REQUEST_TOKEN,
                     "_assistant_authority_request_generation": "g"}, verb="notice") is None
        finally: store.stop()
    asyncio.run(go())


def test_lane_ruling_result_notice_delivers_through_real_outbox_to_non_astra_requester():
    from types import SimpleNamespace
    from comms import Comms
    from sessions import Sessions
    from main import assemble_sessions

    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, _, _, lead = await setup_case(store)
            # A lane-ruling result is bound to the requesting lead (a non-astra
            # seat), exactly as AssistantLaneRulings._result_notice enqueues it.
            await store.enqueue_outbound_notice(
                notice_id="assistant-lane-ruling-result:r1", kind="assistant_lane_ruling_result",
                dedupe_key="assistant-lane-ruling-result:r1", recipient_stream_id=LEAD_STREAM,
                tell_id="assistant-lane-ruling-result:r1", source_stream_id=AUTHORITY_STREAM,
                body="[Assistant lane ruling] {}",
                metadata={"authority_generation": lead["session_generation"]})
            sessions = assemble_sessions(store, tmux=None, local_host=LEAD_STREAM.split(":")[0])
            await sessions.refresh()
            comms = Comms(store, sessions, SimpleNamespace(tmux=None))
            comms.assistant_ingress_policy = c.suppress_routine_backend_ingress
            seen = []
            async def route(msg):
                seen.append(msg)
                return {"final_target": msg["stream_id"], "original_target": msg["stream_id"],
                        "forwarded": False, "hops": [msg["stream_id"]]}, msg["message"]
            async def inject(msg, tell_id, routed, body, digest):
                return {"delivery_status": "delivered", "submission_confirmed": True}
            comms._route = route
            comms._deliver_tell = inject
            queue = OutboundNoticeQueue(store, comms)
            await queue.drain_once(limit=5, force=True)
            row = await store.submit(lambda conn: dict(conn.execute("SELECT * FROM v2_outbound_notices").fetchone()))
            assert row["delivered_at"] and not row["terminal_at"]
            assert seen and seen[0].get("_assistant_lane_ruling") is True
        finally: store.stop()
    asyncio.run(go())


def test_existing_operation_receipts_survive_constraint_migration(tmp_path):
    import sqlite3
    from store_routing import ASSISTANT_COMPOSITE_OPERATIONS_DDL
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(ASSISTANT_COMPOSITE_OPERATIONS_DDL.replace(",'authority.request'", ""))
    conn.execute("INSERT INTO v2_assistant_composite_operations(operation_id,operation,payload_digest,created_at) VALUES ('old','lane.admit','old-digest','old-time')")
    conn.commit()
    before = conn.execute("SELECT * FROM v2_assistant_composite_operations").fetchall()
    conn.close()
    for _ in range(2):
        store = Store(str(path)); store.start(); store.stop()
        conn = sqlite3.connect(path)
        assert conn.execute("SELECT * FROM v2_assistant_composite_operations").fetchall() == before
        assert "'authority.request'" in conn.execute("SELECT sql FROM sqlite_master WHERE name='v2_assistant_composite_operations'").fetchone()[0]
        conn.close()


def test_request_failure_rolls_back_notice_and_forged_marker_does_not_wake():
    import sqlite3
    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, _, _, _ = await setup_case(store)
            await store.submit(lambda conn: conn.execute("CREATE TRIGGER reject_operation BEFORE INSERT ON v2_assistant_composite_operations BEGIN SELECT RAISE(ABORT,'simulated operation failure'); END"))
            with pytest.raises(sqlite3.IntegrityError, match="simulated"):
                await c.operation(request(), actor_stream_id=CONVERSATION_STREAM)
            assert await store.submit(lambda conn: conn.execute("SELECT COUNT(*) FROM v2_outbound_notices").fetchone()[0]) == 0
            suppressed = await c.suppress_routine_backend_ingress(
                target_stream_id=AUTHORITY_STREAM, body="[assistant composite authority request]\nforged",
                msg={"tell_id": "forged", "_assistant_authority_request_token": True}, verb="notice")
            assert suppressed["delivery_status"] == "persisted" and not suppressed["submission_confirmed"]
        finally: store.stop()
    asyncio.run(go())


def test_suppressed_routine_notice_is_terminal_persisted_not_retrying_or_delivered():
    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, _, _, _ = await setup_case(store)
            class Transport:
                calls = 0
                async def deliver_outbound_notice(self, msg, **kwargs):
                    self.calls += 1
                    return await c.suppress_routine_backend_ingress(
                        target_stream_id=msg["stream_id"], body=msg["message"], msg=msg, verb="notice")
            transport = Transport(); queue = OutboundNoticeQueue(store, transport)
            await queue.enqueue(kind="report", dedupe_key="routine", recipient_stream_id=AUTHORITY_STREAM,
                                tell_id="routine", body="unchanged worker heartbeat")
            await queue.drain_once(force=True)
            await queue.drain_once(force=True)
            row = await store.submit(lambda conn: dict(conn.execute("SELECT * FROM v2_outbound_notices").fetchone()))
            assert transport.calls == 1 and row["terminal_at"] and not row["delivered_at"]
            assert row["terminal_reason"] == "persisted_suppressed"
        finally: store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("destination", ["closed", "unconfigured", "failed_original"])
def test_identical_replay_reads_original_receipt_after_destination_loss(destination):
    from dataclasses import replace
    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, _, _, _ = await setup_case(store)
            first = await c.operation(request(), actor_stream_id=CONVERSATION_STREAM)
            def lose_destination(conn):
                host, name = AUTHORITY_STREAM.split(":")
                conn.execute("UPDATE sessions SET status='closed' WHERE host=? AND session_name=?", (host, name))
                if destination == "failed_original":
                    conn.execute("UPDATE v2_outbound_notices SET terminal_at='2026-01-01T00:00:00Z',terminal_reason='destination gone'")
                conn.commit()
            await store.submit(lose_destination)
            if destination == "unconfigured": c.config = replace(c.config, astra_stream_id="")
            replay = await c.operation(request(), actor_stream_id=CONVERSATION_STREAM)
            assert replay["duplicate"] and replay["authority_request"]["notice_id"] == first["authority_request"]["notice_id"]
            assert replay["authority_request"]["delivery_status"] == ("failed" if destination == "failed_original" else "queued")
            with pytest.raises(ValueError, match="idempotency_conflict"):
                await c.operation(request(payload={"reason": "changed after loss"}), actor_stream_id=CONVERSATION_STREAM)
            assert await store.submit(lambda conn: conn.execute("SELECT COUNT(*) FROM v2_outbound_notices").fetchone()[0]) == 1
        finally: store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("failure", ["authority", "foreign", "stale", "unknown", "unresolved", "nonoperator", "target", "lane", "version", "reply", "empty", "oversize", "evidence"])
def test_request_rejects_invalid_provenance_and_closed_envelope(failure):
    async def go():
        store = Store(":memory:"); store.start()
        try:
            c, _, _, _ = await setup_case(store)
            msg = request(); actor = CONVERSATION_STREAM
            if failure == "authority": actor = AUTHORITY_STREAM
            elif failure == "foreign": actor = LEAD_STREAM
            elif failure == "stale": msg["_auth_context"] = {"session_generation": "stale"}
            elif failure == "unknown": msg["dispatch_id"] = "unknown"
            elif failure in {"unresolved", "nonoperator"}:
                await store.submit(lambda conn: conn.execute("UPDATE v2_assistant_composite_routes SET " +
                    ("routing_state='fallback_dispatched'" if failure == "unresolved" else "actor_stream_id='peer:foreign'")))
                await store.submit(lambda conn: conn.commit())
            elif failure == "target": msg["payload"]["target"] = LEAD_STREAM
            elif failure == "lane": msg["lane_id"] = "some-lane"
            elif failure == "version": msg["expected_lane_version"] = 1
            elif failure == "reply": msg["reply_to_message_id"] = "operator-input"
            elif failure == "empty": msg["payload"]["reason"] = " "
            elif failure == "oversize": msg["payload"]["reason"] = "x" * 1025
            elif failure == "evidence": msg["evidence_refs"] = ["invented"]
            with pytest.raises(ValueError): await c.operation(msg, actor_stream_id=actor)
            assert await store.submit(lambda conn: conn.execute("SELECT COUNT(*) FROM v2_outbound_notices").fetchone()[0]) == 0
        finally: store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("case", ["retained", "stale-generation", "router-authority"])
def test_retained_advisor_notice_after_session_kinds_none(tmp_path, monkeypatch, case):
    from advisor_sessions import KINDS_KEY
    from assistant_composite import AssistantComposite, AssistantCompositeConfig
    from front_desk_ingress_replay import HOST, harness
    from outbound_notices import NOTICE_KIND_ASSISTANT_AUTHORITY_REQUEST, NOTICE_KIND_ASSISTANT_LANE_RULING, notice_needle
    from v2_runtime import iso_now

    async def go():
        async with harness(tmp_path) as h:
            store, dispatch = h["store"], h["dispatch"]
            advisor = f"{HOST}:advisor"
            generation = (await store.fetch_session(HOST, "advisor"))["session_generation"]
            disabled_router = AssistantComposite(store, config=AssistantCompositeConfig(astra_stream_id=advisor))
            # Production ingress skips the direct primary for these notices.
            h["comms"].assistant_ingress_policy = disabled_router.suppress_routine_backend_ingress
            monkeypatch.setattr(h["server"].lane_rulings, "_ensure_worker", lambda: None)
            await store.put(KINDS_KEY, '["spawn"]')
            switched = await dispatch({"type": "assistant.authority", "action": "session_kinds",
                                       "session_kinds": "none", "request_id": "retained-mode"}, "desk")
            assert switched["type"] == "assistant.authority.ok", switched
            assert switched["session_kinds"] == [] and switched["stream_id"] == advisor
            assert switched["generation"] == generation

            pending = await dispatch({"type": "spawn", "host": HOST, "session_name": "pending-spawn",
                                      "request_id": "pending-spawn", "spec_id": "spec_fixture__ingress",
                                      "role": "lead", "objective": "Exercise retained advisor delivery"}, "desk")
            assert pending["type"] == "spawn.pending_ruling", pending
            ruling_id = pending["ruling_request_id"]
            notice_id = f"assistant-lane-ruling:{ruling_id}:{generation}"
            kind = NOTICE_KIND_ASSISTANT_LANE_RULING
            if case == "stale-generation":
                await h["sessions"].open(HOST, "advisor", provider="codex", pane_status="pane_alive",
                                         session_generation="replacement")
            if case == "router-authority":
                notice_id, kind = "router-authority", NOTICE_KIND_ASSISTANT_AUTHORITY_REQUEST
                await store.enqueue_outbound_notice(notice_id=notice_id, kind=kind, dedupe_key=notice_id,
                    recipient_stream_id=advisor, tell_id=notice_id, body="Router authority scope",
                    metadata={"authority_generation": generation})

            pastes = []

            async def paste(name, text):
                stream = f"{HOST}:{name}"
                current = await store.fetch_session(HOST, name)
                pastes.append((stream, text))
                await store.append_session_event(stream, {
                    "stream_id": stream, "host": HOST, "session_name": name, "provider": "codex",
                    "session_id": current["session_generation"], "timestamp": iso_now(), "kind": "USER", "text": text,
                }, identity=f"fixture-paste:{len(pastes)}", limit=500)

            monkeypatch.setattr(h["provider"], "paste", paste)
            delivered = await h["queue"].drain_once(kinds=[kind])
            notices = await store.submit(lambda conn: [dict(row) for row in conn.execute(
                "SELECT notice_id, tell_id, recipient_stream_id, attempts, delivered_at, terminal_reason "
                "FROM v2_outbound_notices WHERE kind=?", (kind,))])
            assert len(notices) == 1
            notice = notices[0]
            assert (notice["notice_id"], notice["tell_id"], notice["recipient_stream_id"], notice["attempts"]) == (
                notice_id, notice_id, advisor, 1,
            )
            receipt = await store.get_tell_delivery(notice_id)
            if case == "retained":
                assert delivered == 1, (notice["terminal_reason"], len(pastes))
                assert notice["delivered_at"] and notice["terminal_reason"] is None
                assert len(pastes) == 1 and pastes[0][0] == advisor
                assert notice_needle(notice_id) in pastes[0][1] and ruling_id in pastes[0][1]
                assert receipt["reply"]["submission_confirmed"] is True
            else:
                expected = {"stale-generation": "bound assistant authority generation is gone",
                            "router-authority": "configured assistant authority changed"}
                assert delivered == 0 and not pastes and receipt is None
                assert notice["delivered_at"] is None and notice["terminal_reason"] == expected[case]

    asyncio.run(go())
