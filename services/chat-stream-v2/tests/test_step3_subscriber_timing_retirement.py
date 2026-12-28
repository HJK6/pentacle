"""Step 3 retirement journeys: subscriber timing always comes from the rows while filing is on."""

import json

import pytest

from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_brief import LANE, OPERATOR
from test_thread_peer_ingress import _bind_lane_lead, setup_filing

SUBSCRIBER_TIMING = "thread.delivery.subscriber_timing.enabled"
REQUESTS = "thread.delivery.request.enabled"


async def _store_off(h):
    def stored_off(conn):
        with conn:
            conn.execute("INSERT INTO kv(k,v) VALUES (?, 'off') ON CONFLICT(k) DO UPDATE SET v='off'",
                         (SUBSCRIBER_TIMING,))

    await h.store.submit(stored_off)


def _lead(h):
    return {"token_verified": True, "stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]}


async def _rows(h, source):
    def read(conn):
        return [(row[0], json.loads(row[1])) for row in conn.execute(
            "SELECT subject_id,reply_state FROM v2_thread_filing_state WHERE source LIKE ?", (source,))]

    return await h.store.read_feature(read)


def test_stored_off_reads_back_retired_and_cannot_be_set(tmp_path):
    """Journey: a store holding off reads back on (retired), and setting off is refused."""

    async def journey(h):
        await _store_off(h)
        ledger, _ = await setup_filing(h)
        readback = await ledger.request("setting.get", {"name": SUBSCRIBER_TIMING}, OPERATOR)
        assert (readback["value"], readback.get("retired")) == ("on", True)
        with pytest.raises(ValueError, match="thread_setting_retired"):
            await ledger.request("setting.set", {"name": SUBSCRIBER_TIMING, "value": "off"}, OPERATOR)

    _run(tmp_path, journey, front_desk=True)


def test_stored_off_at_start_still_takes_the_desk_row(tmp_path, monkeypatch):
    """Journey: a ledger started on a store holding filing on and timing off still row-times a desk notice."""
    from outbound_notices import OutboundNoticeQueue

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _store_off(h)
        # A restart reads the stored values: filing on and the retired key off.
        await ledger.initialize()
        assert ledger.subscriber_timing is True

        digest = h.composite.front_desk_digest
        digest.thread_ledger = ledger
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.front_desk_digest = digest
        queue.thread_ledger = ledger
        identity = "gate:gate-stored-off-fixture:quiet_window"
        await queue.enqueue(kind="gate_queue", dedupe_key=identity, tell_id=identity,
                            body=f"[pentacle-notice:{identity}]\nGate waiting for its window.",
                            recipient_stream_id=SEAT_A, metadata={})
        await queue.deliver_now(identity)
        (subject, admission), = await _rows(h, "delivery_cutover:desk_timing:%")
        assert admission["decision"]["timing"] == "immediate"
        assert admission["legacy"] == [[SEAT_A, h.gen[SEAT_A]], "immediate"]
        assert "comparison" not in admission

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_stored_off_keeps_a_lane_owner_next_wake_request(tmp_path, monkeypatch):
    """Journey: with off stored, a lead's next-wake request row holds instead of falling back to immediate."""
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("setting.set", {"name": REQUESTS, "value": "on"}, OPERATOR)
        await _store_off(h)
        await ledger.request("rows.set", {
            "lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake"}, _lead(h))
        response = await ledger.request("request", {"words": "Held need", "request_id": "held"}, h.peer())
        decision, = response["deliveries"]
        assert (decision["recipient"], decision["timing"]) == ([SEAT_B, h.gen[SEAT_B]], "next_wake")
        assert "timing_reason" not in decision
        notice = await h.store.outbound_notice_for_dedupe(decision["delivery_id"])
        assert json.loads(notice["metadata"])["delivery_disposition"] == "next_wake"

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_stored_off_files_the_lane_blocked_floor_copy(tmp_path, monkeypatch):
    """Journey: with off stored, a lane_blocked publication reaches the lane owner once, immediately."""
    from test_thread_brief import MEMBER  # noqa: F401  (seeded lane membership)
    from test_thread_filing import insert_lane_event
    from thread_delivery_cutover import recorded
    from thread_tags import timestamp

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _store_off(h)
        identity = "stored-off-blocked"
        stream = h.composite.config.stream_id

        def seed(conn):
            with conn:
                update = {"lane_id": LANE, "summary": "Fixture lane blocked", "kind": "lane_blocked",
                          "source": {"id": identity}, "update_id": identity}
                conn.execute("""INSERT INTO v2_assistant_composite_publications
                    (publication_key,stream_id,payload_digest,canonical_payload_json,
                     dispatch_id,publish_kind,event_id,created_at)
                    VALUES (?,?,'fixture',?,'','lane_update',41,?)""",
                             (identity, stream, json.dumps({"lane_update": update}), timestamp()))
                insert_lane_event(conn, identity, lane=LANE, operation="update",
                                  update_kind="lane_blocked", publication=41, happened=timestamp())
                conn.execute("UPDATE v2_work_lane_events SET stream_id=? WHERE event_id=?", (stream, identity))

        await h.store.submit(seed)
        await filing.tick()
        floor = await h.store.read_feature(
            lambda conn: recorded(conn, "lane_floor", ("publication", stream, identity)))
        assert floor is not None and floor["decision"]["seat"] == [SEAT_B, h.gen[SEAT_B]]

        def copies(conn):
            return conn.execute("""SELECT recipient_stream_id FROM v2_outbound_notices
                WHERE kind='thread_delivery' AND json_extract(metadata,'$.thread_event_detail')='lane_blocked'""").fetchall()

        assert [row[0] for row in await h.store.read_feature(copies)] == [SEAT_B]

    _run(tmp_path, journey, front_desk=True)


def test_store_without_ledger_tables_refuses_the_c3_entries(tmp_path, monkeypatch):
    """Control: with no ledger tables the C3 entries are refused as unavailable and nothing is created."""
    import thread_tags

    def no_tables(conn):
        raise RuntimeError("fixture: ledger tables unavailable")

    monkeypatch.setattr(thread_tags, "initialize", no_tables)

    async def journey(h):
        ledger = h.server.thread_ledger
        await ledger.initialize()
        await _bind_lane_lead(h, SEAT_B)
        for action, args, auth in (
                ("rows.set", {"lane": LANE, "kind": "request", "detail": "none", "timing": "next_wake"}, _lead(h)),
                ("subscription.set", {"lane": LANE, "kind": "notice", "detail": "reconciler",
                                      "timing": "record_only"}, OPERATOR),
                ("brief", {"lane": LANE}, OPERATOR)):
            with pytest.raises(ValueError, match="thread_ledger_unavailable"):
                await ledger.request(action, args, auth)
        assert ledger.subscriber_timing is False
        assert not await h.store.read_feature(lambda conn: conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='v2_thread_filing_state'").fetchone())

    _run(tmp_path, journey, front_desk=True)


def test_wake_paths_still_count_carriers_by_subscriber(tmp_path):
    """Control: the audit still counts genuine-wake and deadline carriers by subscriber."""
    from thread_delivery_cutover import wake_paths

    async def journey(h):
        ledger, _ = await setup_filing(h)

        def seed_carriers(conn):
            with conn:
                for index, (lane, path) in enumerate(((None, "genuine_wake"), (LANE, "deadline"))):
                    metadata = {"front_desk_digest": 1, "subscriber_lane": lane, "delivery_path": path,
                                "proof_event_id": index + 1, "member_notice_ids": ["m1", "m2"]}
                    conn.execute("""INSERT INTO v2_outbound_notices
                        (notice_id,kind,dedupe_key,recipient_stream_id,tell_id,body,payload_digest,metadata,
                         created_at,delivered_at)
                        VALUES (?,?,?,?,?,?,'fixture',?,?,?)""",
                                 (f"carrier-{index}", "lane_digest", f"carrier-{index}", SEAT_A, f"carrier-{index}",
                                  "fixture", json.dumps(metadata), "2026-12-12T00:00:00Z", "2026-12-12T00:00:01Z"))

        await h.store.submit(seed_carriers)
        paths = await h.store.read_feature(wake_paths)
        assert [(row["role"], row["lane"], row["path"], row["batches"], row["members"]) for row in paths] == [
            ("desk", None, "genuine_wake", 1, 2), ("lane_owner", LANE, "deadline", 1, 2)]

    _run(tmp_path, journey, front_desk=True)
