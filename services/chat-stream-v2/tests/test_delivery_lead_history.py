"""One filing tick reads the lane history once, and decides as before."""
from contextlib import contextmanager
from datetime import timedelta
import json
import random
import sqlite3

import pytest

from store_work_lanes import OPEN_WORK_STATES, WORK_LANE_EVENTS_DDL
from test_assistant_composite_addressing import SEAT_B, _run
from test_thread_peer_ingress import _bind_lane_lead, setup_filing
from thread_delivery_events import DIRECT_TELL_BACKFILL, TELL_CURSOR, _object, _when
import thread_tags as tags

LEAD_OPERATIONS = ("adopt", "set_lead", "lead_handoff", "lead_lost")
SCAN = "json_extract(payload_json,'$.prior_lead.stream_id')"


def one_message_at_a_time(conn, stream, generation, at):
    """The lookup as it was when every message read the whole history."""
    if not generation:
        return False
    rows = conn.execute("""SELECT lane_id,operation,payload_json,created_at FROM v2_work_lane_events
        WHERE operation IN ('adopt','set_lead','lead_handoff','lead_lost')
          AND json_valid(payload_json)
          AND ? IN (json_extract(payload_json,'$.lead.stream_id'),
                    json_extract(payload_json,'$.prior_lead.stream_id'),
                    json_extract(payload_json,'$.from.stream_id'),
                    json_extract(payload_json,'$.to.stream_id'))""", (stream,))
    candidates = set()
    for row in rows:
        payload = _object(row["payload_json"])
        incoming = payload.get("to") if row["operation"] == "lead_handoff" else payload.get("lead")
        outgoing = payload.get("from") if row["operation"] == "lead_handoff" else payload.get("prior_lead")
        binding = _object(incoming if _when(row["created_at"]) <= at else outgoing)
        if (binding.get("stream_id"), binding.get("generation")) == (stream, generation):
            candidates.add(row["lane_id"])
    for lane in candidates:
        before = conn.execute("""SELECT operation,payload_json,next_state FROM v2_work_lane_events
            WHERE lane_id=? AND operation IN ('adopt','set_lead','lead_handoff','lead_lost')
              AND julianday(created_at)<=julianday(?) ORDER BY created_at DESC,rowid DESC LIMIT 1""",
                              (lane, tags.timestamp(at))).fetchone()
        if before is None:
            continue
        payload = _object(before["payload_json"])
        binding = _object(payload.get("to") if before["operation"] == "lead_handoff" else payload.get("lead"))
        if (binding.get("stream_id"), binding.get("generation")) != (stream, generation):
            continue
        state = conn.execute("""SELECT next_state FROM v2_work_lane_events WHERE lane_id=?
            AND next_state IS NOT NULL AND julianday(created_at)<=julianday(?)
            ORDER BY created_at DESC,rowid DESC LIMIT 1""", (lane, tags.timestamp(at))).fetchone()
        if state and state[0] in OPEN_WORK_STATES:
            return True
    return False


@pytest.fixture
def conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(WORK_LANE_EVENTS_DDL)
    yield conn
    conn.close()


def at(second, microsecond=0):
    return tags.instant(f"2026-12-20T10:00:{second:02}.{microsecond:06}Z")


def lead(seat, generation="g1"):
    return {"stream_id": f"fixture:{seat}", "generation": generation}


def record(conn, lane, operation, payload, second, state=None):
    number = conn.execute("SELECT count(*) FROM v2_work_lane_events").fetchone()[0]
    conn.execute("""INSERT INTO v2_work_lane_events(event_id,lane_id,stream_id,operation,source_id,next_state,
        payload_json,payload_digest,created_at) VALUES(?,?,'fixture:desk',?,?,?,?,'digest',?)""",
                 (f"event-{number}", lane, operation, f"source-{number}", state,
                  payload if isinstance(payload, str) else json.dumps(payload), tags.timestamp(at(second))))


def same_answers(conn, questions):
    from thread_delivery_events import LeadHistory
    shared, answers = LeadHistory(conn, lambda: {question[0] for question in questions[::2]}), []
    for question in questions:
        expected = one_message_at_a_time(conn, *question)
        assert (shared.bound(*question), LeadHistory(conn).bound(*question)) == (expected, expected), question
        answers.append(expected)
    return answers


def test_each_kind_of_lead_change_answers_as_before(conn):
    record(conn, "moved", "adopt", {"lead": lead("a")}, 10, "active")
    record(conn, "moved", "set_lead", {"prior_lead": lead("a"), "lead": lead("b")}, 20)
    record(conn, "moved", "lead_handoff", {"from": lead("b"), "to": lead("c")}, 30)
    record(conn, "moved", "lead_lost", {"prior_lead": lead("c"), "lead": None}, 40)
    held = [(seat, second) for second in (9, 10, 19, 20, 29, 30, 39, 40, 41) for seat in "abc"]
    answers = same_answers(conn, [(f"fixture:{seat}", "g1", at(second)) for seat, second in held])
    assert [key for key, answer in zip(held, answers) if answer] == [
        ("a", 10), ("a", 19), ("b", 20), ("b", 29), ("c", 30), ("c", 39)]
    # An instant between two events, and one the database rounds to the same millisecond.
    same_answers(conn, [(f"fixture:{seat}", "g1", at(second) + timedelta(microseconds=shift))
                        for seat in "abc" for second in (10, 20, 30, 40) for shift in (-500, -1, 1, 500)])


def test_equal_times_missing_generations_damage_and_closed_lanes_answer_as_before(conn):
    record(conn, "tie", "adopt", {"lead": lead("first")}, 10, "active")
    record(conn, "tie", "set_lead", {"prior_lead": lead("first"), "lead": lead("last")}, 10)
    record(conn, "closed", "adopt", {"lead": lead("closed")}, 10, "active")
    record(conn, "closed", "set_state", {}, 20, "done")
    record(conn, "damaged", "adopt", {"lead": lead("damaged")}, 10, "active")
    record(conn, "damaged", "set_lead", '{"lead": {"stream_id": "fixture:damaged"', 20)
    record(conn, "odd", "adopt", {"lead": lead("odd")}, 10, "active")
    record(conn, "odd", "set_lead", {"lead": "fixture:odd", "prior_lead": lead("odd")}, 20)
    record(conn, "list", "set_lead", [lead("odd")], 10, "active")
    record(conn, "unnamed", "adopt", {"lead": {"stream_id": "fixture:unnamed"}}, 10, "active")
    expected = {
        ("first", "g1", 10): False, ("last", "g1", 10): True, ("last", "g2", 10): False,
        ("closed", "g1", 19): True, ("closed", "g1", 20): False,
        ("damaged", "g1", 19): True, ("damaged", "g1", 20): False,
        ("odd", "g1", 19): True, ("odd", "g1", 20): False,
        ("unnamed", "g1", 10): False, ("unnamed", None, 10): False, ("last", None, 10): False, ("last", "", 10): False,
        ("nobody", "g1", 10): False,
    }
    questions = [(f"fixture:{seat}", generation, at(second)) for seat, generation, second in expected]
    assert same_answers(conn, questions) == list(expected.values())


@pytest.mark.parametrize("seed", range(8))
def test_random_histories_answer_as_before(conn, seed):
    chance = random.Random(seed)
    seats = [lead(seat, generation) for seat in "abcd" for generation in ("g1", "g2")]
    current = {}
    for _ in range(80):
        lane, operation = f"lane-{chance.randrange(8)}", chance.choice((*LEAD_OPERATIONS, "set_state", "update"))
        old, new = current.get(lane), chance.choice(seats)
        payload = {"adopt": {"lead": new}, "set_lead": {"prior_lead": old, "lead": new},
                   "lead_handoff": {"from": old, "to": new},
                   "lead_lost": {"prior_lead": old, "lead": None}}.get(operation, {"text": "note"})
        if operation in LEAD_OPERATIONS:
            current[lane] = payload.get("to") or payload.get("lead")
        # A few seconds only, so that equal times and events out of order are common.
        record(conn, lane, operation, "{" if chance.random() < 0.05 else payload, chance.randrange(12),
               chance.choice((None, None, "active", "paused", "blocked", "done")))
    questions = [(seat["stream_id"], seat["generation"], at(second)) for seat in seats for second in range(13)]
    chance.shuffle(questions)
    assert set(same_answers(conn, questions)) == {True, False}


def test_expected_recipients_share_one_read(conn):
    from thread_delivery_events import LeadHistory
    for number in range(30):
        record(conn, f"lane-{number}", "adopt", {"lead": lead(number % 10)}, 10, "active")
    statements = []
    conn.set_trace_callback(statements.append)
    leads = LeadHistory(conn, lambda: {f"fixture:{number}" for number in range(8)})

    def reads():
        return len([sql for sql in statements if SCAN in sql])
    assert leads.bound("fixture:1", None, at(10)) is False and reads() == 0
    for number, expected in ((3, 1), (7, 1), (0, 1), (8, 2), (9, 3), (8, 3)):
        for second in (9, 10, 11):
            assert leads.bound(f"fixture:{number}", "g1", at(second)) is (second >= 10)
        assert reads() == expected


@contextmanager
def watched(filing, on_write, on_read=None):
    """Run both callbacks of the tick with a hook on their connection."""
    ledger = filing.delivery_filing.ledger
    read_feature, write = ledger.store.read_feature, ledger.write

    def hooked(call, hook):
        def submit(fn, **options):
            def run(conn):
                hook(conn, True)
                try:
                    return fn(conn)
                finally:
                    hook(conn, False)
            return call(run, **options)
        return submit
    ledger.write = hooked(write, on_write)
    if on_read:
        ledger.store.read_feature = hooked(read_feature, on_read)
    try:
        yield
    finally:
        ledger.write, ledger.store.read_feature = write, read_feature


def test_one_tick_reads_the_lane_history_once_and_an_idle_one_not_at_all(tmp_path):
    async def journey(h):
        _, filing = await setup_filing(h)
        for number in range(4):
            told = await h.tell(tell_id=f"told-{number}", to_stream_id=SEAT_B, text=f"GATE Note {number}")
            assert told["submission_confirmed"]
        written, read = [], []

        def tracing(statements):
            return lambda conn, on: conn.set_trace_callback(statements.append if on else None)

        async def tick():
            written.clear(), read.clear()
            with watched(filing, tracing(written), tracing(read)):
                await filing.delivery_filing.tick(filing.delivery_sources)
            return [len([sql for sql in side if SCAN in sql]) for side in (written, read)]
        assert await tick() == [1, 0]
        assert await tick() == [0, 0]
        assert read and not written

    _run(tmp_path, journey, front_desk=True)


def test_a_writing_tick_changes_no_lane(tmp_path):
    from assistant_composite import AssistantComposite, AssistantCompositeConfig
    from thread_peer_ingress import TELL_CURSOR as PEER_TELL_CURSOR

    async def journey(h):
        _, filing = await setup_filing(h)
        for identity in ("retained", "new"):
            told = await h.tell(tell_id=identity, to_stream_id=SEAT_B, text="GATE Direct peer")
            assert told["submission_confirmed"]
        await _bind_lane_lead(h, SEAT_B)
        h.server.assistant_composites["hidden"] = AssistantComposite(h.store, config=AssistantCompositeConfig(
            enabled=True, name="hidden", stream_id="localhost:hidden", astra_stream_id=SEAT_B))
        recorded = await h.send(to_stream_id=SEAT_B, request_id="recorded", text="Routine record")
        assert recorded["delivery"] == "persisted"

        def before_the_backfill(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_filing_state WHERE source=?", (DIRECT_TELL_BACKFILL,))
                for cursor in (PEER_TELL_CURSOR, TELL_CURSOR):
                    conn.execute("""INSERT INTO v2_thread_filing_state(source,position)
                        SELECT ?, rowid FROM v2_tell_deliveries WHERE tell_id='retained'
                        ON CONFLICT(source,subject_stream,subject_id) DO UPDATE SET position=excluded.position""",
                                 (cursor,))
        await h.store.submit(before_the_backfill)
        changed = set()

        def watch_jobs(conn):
            assert tags.setting(conn, tags.ROLLING) == "off"
            for op in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(f"""CREATE TEMP TRIGGER forbid_job_{op} BEFORE {op} ON main.v2_thread_review_jobs
                    BEGIN SELECT RAISE(ABORT, 'review job written with rolling off'); END""")
        await h.store.submit(watch_jobs)

        def authorize(action, table, _column, _database, trigger):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                # SQLite authorizes trigger bodies before evaluating their WHEN clause.
                if (table == "v2_thread_review_jobs" and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE)
                        and trigger in ("v2_rolling_placement", "v2_rolling_correction", "v2_rolling_question")):
                    return sqlite3.SQLITE_OK
                changed.add(table)
            return sqlite3.SQLITE_OK
        with watched(filing, lambda conn, on: conn.set_authorizer(authorize if on else None)):
            await filing.delivery_filing.tick(filing.delivery_sources)
        filed = await h.store.submit(lambda conn: conn.execute(
            "SELECT count(*) FROM v2_thread_entries WHERE subject_kind='delivery'").fetchone()[0])
        assert filed == 3
        assert changed == {"v2_thread_entries", "v2_thread_filing_state", "v2_thread_tags"}

    _run(tmp_path, journey, front_desk=True)
