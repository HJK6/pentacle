"""Step 2 retirement journeys: the parent ready notice is decided only by the parent row."""

import json

import pytest

from ledger import Ledger, child_report_ready_tell_id
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_brief import MEMBER, OPERATOR, seed_brief
from test_thread_peer_ingress import _bind_lane_lead, setup_filing
from thread_request import delivery_id
from thread_source_events import outbound_subjects

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
PARENT_REPORT = "thread.delivery.parent_report.enabled"
MISSING_PARENT = "fixture:missing-parent"


def _terminal(identity, status="done"):
    message = {
        "type": "report", "from_stream_id": SENDER, "report_id": identity, "msg_id": 0, "status": status,
        "summary": "A terminal report for the parent row", "findings": [], "no_findings": True,
        "next_action": "Read the recorded result",
    }
    return message | ({"reason": "fixture failure"} if status == "error" else {})


async def _file(h, identity, status="done"):
    return await h.server._on_report({**_terminal(identity, status), "_auth_context": h.peer()})


async def _parent(h, parent):
    host, name = h.sessions.split(SENDER)
    await h.store.update_session(host, name, parent_stream_id=parent)
    await h.sessions.refresh()


async def _carriers(h, identity):
    subject = ("report", SENDER, identity)

    def read(conn):
        return sorted((row["kind"], row["recipient_stream_id"], row["notice_id"])
                      for row in conn.execute("SELECT * FROM v2_outbound_notices")
                      if subject in outbound_subjects(conn, row) or row["notice_id"] == child_report_ready_tell_id(identity))

    return await h.store.read_feature(read)


async def _admissions(h, identity):
    def read(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_thread_filing_state'").fetchone():
            return None
        return {row[0]: json.loads(row[1]) for row in conn.execute(
            """SELECT source,reply_state FROM v2_thread_filing_state
               WHERE source LIKE 'delivery_cutover:%' AND subject_stream=? AND subject_id=?""", (SENDER, identity))}

    return await h.store.read_feature(read)


async def _count(h, table):
    def read(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            return None
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    return await h.store.read_feature(read)


async def _placed_store(h, *, tables):
    """Assign the reporter to a member of the bound lane, with or without the ledger tables."""
    if tables:
        await setup_filing(h, enabled=False)
    else:
        import store_lifecycle_authority

        h.store.lifecycle_front_desk = store_lifecycle_authority.front_desk_spec(h.composite)
        await h.store.submit(seed_brief)

        def assign(conn):
            with conn:
                conn.execute("UPDATE sessions SET assigned_spec_id=? WHERE host || ':' || session_name=?",
                             (MEMBER, SENDER))

        await h.store.submit(assign)
    await _bind_lane_lead(h, SEAT_B)
    frames = []

    async def broadcast(frame):
        frames.append(frame)

    h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms, broadcast=broadcast)
    return frames


@pytest.mark.parametrize("tables", [True, False], ids=["filing-off-tables", "no-tables"])
def test_report_journey_with_filing_off_resolves_through_the_parent_row(tmp_path, tables):
    """Journey: with filing off, a done report, a placed failure and an unbound parent each take the row path."""

    async def journey(h):
        frames = await _placed_store(h, tables=tables)
        assert (await _count(h, "v2_thread_filing_state") is not None) is tables
        entries = await _count(h, "v2_thread_entries")

        await _parent(h, SEAT_A)
        done = await _file(h, "filing-off-done")
        assert done["durability_ack"]
        assert await _carriers(h, "filing-off-done") == [
            ("thread_delivery", SEAT_A, child_report_ready_tell_id("filing-off-done"))]
        assert done["notice_delivery"]["tell_id"] == child_report_ready_tell_id("filing-off-done")
        saved = await _admissions(h, "filing-off-done")
        if tables:
            parent = saved["delivery_cutover:parent:report"]
            assert parent["decision"]["seat"] == [SEAT_A, h.gen[SEAT_A]]
            assert (parent["legacy"], parent["comparison"]) == (None, "retired")
        else:
            assert saved is None and "admission" not in done["notice_delivery"]

        # A placed failure reaches the parent and, through the approved floor row, the lane owner.
        failure = await _file(h, "filing-off-failure", status="error")
        assert failure["durability_ack"]
        subject = ("report", SENDER, "filing-off-failure")
        assert await _carriers(h, "filing-off-failure") == sorted([
            ("thread_delivery", SEAT_A, child_report_ready_tell_id("filing-off-failure")),
            ("thread_delivery", SEAT_B, delivery_id(subject, "lane_owner")),
        ])
        if tables:
            assert set(await _admissions(h, "filing-off-failure")) == {
                "delivery_cutover:parent:report", "delivery_cutover:report_floor:report"}

        # An unbound parent gets no pane notice; the client frame and a failure receipt remain.
        await _parent(h, MISSING_PARENT)
        unbound = await _file(h, "filing-off-unbound")
        assert unbound["durability_ack"]
        assert await _carriers(h, "filing-off-unbound") == []
        expected = "report_parent_binding_unavailable" if tables else "report_notice_not_queued"
        assert unbound["notice_delivery"] == {
            "delivery_status": "failed", "to_stream_id": MISSING_PARENT,
            "tell_id": child_report_ready_tell_id("filing-off-unbound"), "error_code": expected,
        }
        assert [frame["report_id"] for frame in frames] == [
            "filing-off-done", "filing-off-failure", "filing-off-unbound"]
        # With filing off the only thread writes are the saved admissions.
        assert await _count(h, "v2_thread_entries") == entries

    _run(tmp_path, journey, front_desk=True)


def test_stored_off_switch_still_reports_to_the_parent(tmp_path):
    """Journey: a store holding off reads back retired and its next report still takes the parent row."""

    async def journey(h):
        def stored_off(conn):
            with conn:
                conn.execute("INSERT INTO kv(k,v) VALUES (?, 'off')", (PARENT_REPORT,))

        await h.store.submit(stored_off)
        ledger, _ = await setup_filing(h)
        readback = await ledger.request("setting.get", {"name": PARENT_REPORT}, OPERATOR)
        assert (readback["value"], readback.get("retired")) == ("on", True)
        with pytest.raises(ValueError, match="thread_setting_retired"):
            await ledger.request("setting.set", {"name": PARENT_REPORT, "value": "off"}, OPERATOR)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        await _parent(h, SEAT_A)
        response = await _file(h, "stored-off-report")
        assert await _carriers(h, "stored-off-report") == [
            ("thread_delivery", SEAT_A, child_report_ready_tell_id("stored-off-report"))]
        assert (await _admissions(h, "stored-off-report"))["delivery_cutover:parent:report"]["comparison"] == "retired"
        assert response["notice_delivery"]["tell_id"] == child_report_ready_tell_id("stored-off-report")

    _run(tmp_path, journey, front_desk=True)


def test_cutover_write_error_fails_the_report_with_nothing_stored(tmp_path, monkeypatch):
    """Journey: a write error in the parent admission fails the report command and stores nothing."""
    import thread_delivery_cutover

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        await _parent(h, SEAT_A)
        native = thread_delivery_cutover.record

        def record(conn, surface, *args, **kwargs):
            if surface == "parent":
                raise RuntimeError("fixture admission write failed")
            return native(conn, surface, *args, **kwargs)

        monkeypatch.setattr(thread_delivery_cutover, "record", record)
        with pytest.raises(Exception, match="fixture admission write failed"):
            await _file(h, "write-error-report")
        assert await h.store.get_report("write-error-report") is None
        assert await _carriers(h, "write-error-report") == []
        assert await _admissions(h, "write-error-report") == {}

        # The same report succeeds once the write does.
        monkeypatch.setattr(thread_delivery_cutover, "record", native)
        retried = await _file(h, "write-error-report")
        assert retried["durability_ack"] and await h.store.get_report("write-error-report")
        assert await _carriers(h, "write-error-report") == [
            ("thread_delivery", SEAT_A, child_report_ready_tell_id("write-error-report"))]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("lookup", ["readable", "unreadable"])
def test_unreadable_admission_lookup_keeps_the_queued_notice(tmp_path, monkeypatch, lookup):
    """Journey: a failed announcement read never fails the report; the hook's notice stays queued to deliver."""
    import thread_delivery_cutover

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        await _parent(h, MISSING_PARENT)
        reference = (await _file(h, "binding-unavailable"))["notice_delivery"]
        await _parent(h, SEAT_A)
        failing = []
        native_read = h.store.read_feature

        async def read_feature(callback, *args, **kwargs):
            if failing:
                raise RuntimeError("fixture notice lookup failed")
            return await native_read(callback, *args, **kwargs)

        def report_for_announcement(conn, row):
            if lookup == "unreadable":
                failing.append(row["report_id"])
            raise RuntimeError("fixture admission lookup failed")

        monkeypatch.setattr(h.store, "read_feature", read_feature)
        monkeypatch.setattr(thread_delivery_cutover, "report_for_announcement", report_for_announcement)
        response = await _file(h, "unreadable-lookup")
        failing.clear()
        assert response["durability_ack"] and await h.store.get_report("unreadable-lookup")
        receipt = response["notice_delivery"]
        assert receipt["tell_id"] == child_report_ready_tell_id("unreadable-lookup")
        queued, = await h.store.read_feature(lambda conn: [dict(row) for row in conn.execute(
            "SELECT * FROM v2_outbound_notices WHERE notice_id=?", (receipt["tell_id"],))])
        assert queued["kind"] == "thread_delivery" and queued["terminal_at"] is None
        if lookup == "unreadable":
            assert receipt["error_code"] == "report_announcement_unreadable"
            # The new failure receipt keeps the existing failure receipt's markers.
            assert set(receipt) == set(reference) and receipt["delivery_status"] == reference["delivery_status"]
        else:
            assert receipt.get("error_code") not in {"report_announcement_unreadable", "report_notice_not_queued"}

    _run(tmp_path, journey, front_desk=True)


def test_admission_read_error_returns_the_receipt_without_admission(tmp_path, monkeypatch):
    """Journey: a failed admission read after the durable insert only omits the admission."""
    import thread_delivery_cutover

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        await _parent(h, SEAT_A)

        def report_admission(conn, row):
            raise RuntimeError("fixture admission read failed")

        monkeypatch.setattr(thread_delivery_cutover, "report_admission", report_admission)
        response = await _file(h, "admission-read-error")
        assert response["durability_ack"]
        assert response["notice_delivery"]["tell_id"] == child_report_ready_tell_id("admission-read-error")
        assert "admission" not in response["notice_delivery"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("path", ["notice-row-absent", "composite-first"])
def test_replay_no_longer_queues_a_parent_notice(tmp_path, path):
    """Journey: a replay that finds no notice of its own is told so and queues nothing (named behaviour change)."""

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        await _parent(h, SEAT_A)
        identity = f"replay-{path}"
        if path == "notice-row-absent":
            await _file(h, identity)

            def drop(conn):
                # A report with neither an admission nor a notice row: where the old fallback queued one.
                with conn:
                    conn.execute("DELETE FROM v2_outbound_notices WHERE notice_id=?",
                                 (child_report_ready_tell_id(identity),))
                    conn.execute("DELETE FROM v2_thread_filing_state WHERE source LIKE 'delivery_cutover:%'"
                                 " AND subject_id=?", (identity,))

            await h.store.submit(drop)
        else:
            # The composite before_close path files the report without announcing it.
            async def before_close(reply):
                return None

            await h.server.ledger.report({**_terminal(identity), "caller_stream_id": SENDER},
                                         before_close=before_close)
        assert await _carriers(h, identity) == []
        replay = await _file(h, identity)
        assert replay["durability_ack"]
        assert replay["notice_delivery"]["error_code"] == "report_notice_not_queued"
        assert await _carriers(h, identity) == []

    _run(tmp_path, journey, front_desk=True)


def test_replay_reuses_the_existing_notice_whatever_its_kind(tmp_path):
    """Journey: a report admitted before retirement replays onto its own legacy notice and queues nothing."""

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        await _parent(h, SEAT_A)
        identity = "pre-retirement-report"
        await _file(h, identity)
        nid = child_report_ready_tell_id(identity)

        def pre_retirement(conn):
            # The state a report admitted on the legacy path left: a report-kind notice, no admission.
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET kind='report' WHERE notice_id=?", (nid,))
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source LIKE 'delivery_cutover:%'"
                             " AND subject_id=?", (identity,))

        await h.store.submit(pre_retirement)
        replay = await _file(h, identity)
        assert replay["notice_delivery"]["tell_id"] == nid
        assert replay["notice_delivery"].get("error_code") != "report_notice_not_queued"
        assert await _carriers(h, identity) == [("report", SEAT_A, nid)]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("mutation", ["recipient", "source"])
def test_report_admission_fences_ledger_side_mismatches(tmp_path, mutation):
    """Journey: the admission is withheld when the queued notice's recipient or source no longer matches."""
    from thread_delivery_cutover import report_admission

    async def journey(h):
        await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
        await _parent(h, SEAT_A)
        identity = f"fenced-{mutation}"
        await _file(h, identity)
        row = await h.store.get_report(identity)
        assert await h.store.read_feature(lambda conn: report_admission(conn, row))
        nid = child_report_ready_tell_id(identity)

        def mutate(conn):
            with conn:
                if mutation == "recipient":
                    conn.execute("UPDATE v2_outbound_notices SET recipient_stream_id=? WHERE notice_id=?",
                                 (SEAT_B, nid))
                else:
                    metadata = json.loads(conn.execute("SELECT metadata FROM v2_outbound_notices WHERE notice_id=?",
                                                       (nid,)).fetchone()[0])
                    metadata["thread_subject"] = ["report", SENDER, "another-report"]
                    conn.execute("UPDATE v2_outbound_notices SET metadata=? WHERE notice_id=?",
                                 (json.dumps(metadata), nid))

        await h.store.submit(mutate)
        assert await h.store.read_feature(lambda conn: report_admission(conn, row)) is None

    _run(tmp_path, journey, front_desk=True)


def test_audit_since_is_an_inclusive_lower_bound(tmp_path):
    """Journey: the cutover audit counts admissions at or after since, never before it."""
    from thread_delivery_cutover import audit

    async def journey(h):
        await setup_filing(h)

        def seed(conn):
            with conn:
                for identity, at in (("before", "2026-12-12T00:00:00.000000Z"),
                                     ("exact", "2026-12-12T00:00:00.000001Z"),
                                     ("after", "2026-12-12T00:00:01.000000Z")):
                    conn.execute("""INSERT INTO v2_thread_filing_state
                        (source,subject_stream,subject_id,happened_at,reply_state) VALUES (?,?,?,?,?)""",
                        ("delivery_cutover:parent:report", SENDER, identity, at,
                         json.dumps({"decision": None, "legacy": None, "comparison": "retired"})))

        await h.store.submit(seed)
        counted = await h.store.read_feature(lambda conn: audit(conn, since="2026-12-12T00:00:00.000001Z"))
        assert (counted["parent"]["admitted"], counted["parent"]["retired"]) == (2, 2)
        assert sorted(counted["parent"]["by_kind"].items()) == [("report", 2)]

    _run(tmp_path, journey, front_desk=True)
