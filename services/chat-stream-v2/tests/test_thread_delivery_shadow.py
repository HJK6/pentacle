"""SQLite daemon acceptance through the real filing and audit handlers.

The provider submission counterpart is the suite's fake tmux with virtual
proof time. The existing source and delivery projections are controls.
"""
import json
import time

import pytest

from outbound_notices import OutboundNoticeQueue
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_operator_wait_blocked_idle import tracking_clock  # noqa: F401 - fixture
from test_thread_brief import OPERATOR
from test_work_item_tracking import isolated_config  # noqa: F401 - fixture
from test_thread_peer_ingress import setup_filing
from thread_delivery_events import SourceJoins
from thread_filing import ThreadLedgerFiling
from thread_source_events import inline_subject, outbound_subjects
from thread_tags import timestamp

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_shadow_compares_real_direct_and_queued_delivery(tmp_path, monkeypatch):
    async def journey(h):
        ledger, _ = await setup_filing(h)
        filing = ThreadLedgerFiling(ledger, delivery_sources=SourceJoins(outbound_subjects, inline_subject))
        told = await h.tell(tell_id="shadow-tell", text="GATE Shadow fixture")
        assert told["submission_confirmed"]
        other = await h.tell(tell_id="shadow-other-tell", to_stream_id=SEAT_B, text="BLOCKER Direct")
        assert other["submission_confirmed"]

        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)

        async def paste(name, text, *, on_enter=None):
            if on_enter:
                on_enter(time.monotonic())
            h.tmux.inputs.append((name, text))
            identity = "shadow-due-provider-proof"
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queued = await queue.enqueue(
            kind="external_work_due", dedupe_key="shadow-due", recipient_stream_id=SEAT_A,
            body="External work is due", tell_id="shadow-due",
        )
        assert queued["created"]
        assert await queue.deliver_now("shadow-due"), await h.store.outbound_notice_for_dedupe("shadow-due")
        await filing.tick()
        assert h.inputs_at(SEAT_A) == 2 and h.inputs_at(SEAT_B) == 1

        direct = ["tell", SEAT_A, "tell:shadow-tell"]
        notice = ["notice", "", "shadow-due"]
        entries = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT subject_id,entry_kind,detail,pointer_json FROM v2_thread_entries"
        ).fetchall())
        actual = {row["subject_id"]: json.loads(row["pointer_json"])
                  for row in entries if row["entry_kind"] == "delivery"}
        assert actual["tell:shadow-tell"]["sources"] == [direct]
        assert actual["tell:shadow-other-tell"]["sources"] == [["tell", SEAT_B, "tell:shadow-other-tell"]]
        assert actual["tell:shadow-other-tell"]["cohort"] == "other"
        assert actual["shadow-due"]["sources"] == [notice]
        assert {item["disposition"] for item in actual.values()} == {"immediate"}

        observer = getattr(ledger, "shadow", None)
        if observer is not None:
            await observer.task
        result = await ledger.request("audit", {}, OPERATOR)
        assert "delivery_shadow" in result, "audit omitted the shadow comparison"
        shadow = result["delivery_shadow"]
        assert shadow["paths"]["tell"]["agree"] == 2
        assert not shadow["reasons"].get("address_unproved")
        assert shadow["paths"]["outbox"]["agree"] == 1
        assert shadow["coverage"]["missing"] == 0

    _run(tmp_path, journey, front_desk=True)


def test_addressed_blocker_requires_eligible_desk_copy():
    from dataclasses import replace
    from thread_delivery_resolver import Delivery, Event, resolve
    from thread_placement import ASSIGNMENT

    lead = ("fixture:lead", "lead-generation")
    desk = ("fixture:desk", "desk-generation")
    lane = "wl-fixture"
    event = Event(("tell", lead[0], "tell:fixture"), "tell", "blocker",
                  {"lane": lane, "basis": ASSIGNMENT}, "fixture:sender", 6,
                  "addressed_tell", lead, recipient_lane_id=lane)
    row = dict(id="desk-copy", role="desk", selector="all_led_lanes", selector_value="",
               kind="tell", detail="blocker", timing="immediate", after_position=5, is_default=False)
    direct = (Delivery("direct", lead, "immediate", "addressed_tell"),)
    options = dict(desk=desk, owner=lead, led=True, parent=None)

    assert resolve(replace(event, position=5), [row], **options) == direct
    assert resolve(replace(event, recipient_lane_id="wl-other"), [row], **options) == direct
    assert resolve(replace(event, recipient_lane_id=None), [row], **options) == direct
    assert resolve(replace(event, recipient_lane_id=None, place={"lane": None}), [row], **options) == direct
    assert resolve(replace(event, place={"lane": lane}), [row], **options) == direct
    assert resolve(event, [row | {"is_default": True, "selector": "any"}], **options) == direct
    assert resolve(event, [row], **(options | {"desk": lead})) == direct


@pytest.mark.parametrize("selector,value", [("goal", "epic_fixture"), ("work_item", "spec_fixture")])
def test_exact_place_selector_survives_missing_lane(selector, value):
    from dataclasses import replace
    from thread_delivery_resolver import Event, resolve

    event = Event(("publication", "test:reporter", "event"), "ruling", "spawn:approve",
                  {selector: value, "lane": None}, "test:reporter", 3)
    rule = dict(id="test-row", role="desk", selector=selector, selector_value=value,
                kind="ruling", detail="spawn:approve", timing="next_wake", after_position=2, is_default=False)
    binding = dict(desk=("test:desk", "generation"), owner=None, led=False, parent=None)
    assert resolve(event, [rule], **binding)[0].rule == "test-row"
    assert not resolve(replace(event, place={selector: value + "-other"}), [rule], **binding)
    assert not resolve(replace(event, position=2), [rule], **binding)
    assert not resolve(replace(event, detail="spawn:approve:more"), [rule], **binding)


def test_timing_overlap_uses_one_delivery_per_role_and_seat():
    from thread_delivery_resolver import Event, resolve

    event = Event(("notice", "", "event"), "notice", "fixture", {"lane": "wl-fixture"}, "test:sender", 8)
    desk = ("test:desk", "generation")
    role_rows = [
        dict(id="desk-hold", role="desk", selector="any", selector_value="", kind="notice",
             detail="fixture", timing="next_wake", after_position=0, is_default=True),
        dict(id="desk-drop", role="desk", selector="lane", selector_value="wl-fixture", kind="notice",
             detail="fixture", timing="dropped", after_position=6, is_default=False),
        dict(id="lead-wake", role="lane_owner", selector="any", selector_value="", kind="notice",
             detail="fixture", timing="immediate", after_position=0, is_default=True),
    ]
    lead = ("test:lead", "lead-generation")
    separate = resolve(event, role_rows, desk=desk, owner=lead, led=True, parent=None)
    # The desk's user-set lane row replaces the desk default for this event (owner ruling 30c4360c).
    assert [(row.role, row.seat, row.timing) for row in separate] == [
        ("lane_owner", lead, "immediate"), ("desk", desk, "dropped"),
    ]
    [fallback] = resolve(event, role_rows, desk=desk, owner=desk, led=False, parent=None)
    assert (fallback.rule, fallback.seat) == ("lead-wake", desk)


def test_peer_address_rejects_a_changed_or_missing_generation(tmp_path):
    from thread_delivery_shadow import _peer_address

    async def journey(h):
        ledger, filing = await setup_filing(h)
        result = await h.tell(tell_id="address-evidence", text="GATE Proved address")
        assert result["submission_confirmed"]
        await filing.tick()
        await ledger.shadow.task
        subject = ("tell", SEAT_A, "tell:address-evidence")

        def addresses(conn):
            stored = conn.execute("SELECT pointer_json FROM v2_thread_entries WHERE subject_id=?", (subject[2],))
            pointer = json.loads(stored.fetchone()[0])
            return (
                _peer_address(conn, subject, pointer),
                _peer_address(conn, subject, dict(pointer, recipient_generation="spoofed")),
                _peer_address(conn, subject, dict(pointer, sender_generation=None)),
                _peer_address(conn, ("tell", "test:forged", subject[2]), pointer),
            )

        assert await h.store.read_feature(addresses) == ((SEAT_A, h.gen[SEAT_A]), None, None, None)
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("preference", ["rows", "single"])
def test_atomic_migration_preserves_preimage_and_is_retry_safe(preference):
    import sqlite3
    from thread_subscription import LEGACY_KEY, MIGRATION, ROWS_KEY, initialize, rows
    from thread_tags import DDL

    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY,v TEXT)")
        conn.execute(next(statement for statement in DDL
                          if statement.startswith("CREATE TABLE IF NOT EXISTS v2_thread_filing_state")))
        old = {LEGACY_KEY: json.dumps(dict(lane_id="wl-single", timing="next_wake", after_position=12))}
        if preference == "rows":
            old[ROWS_KEY] = json.dumps([{"lane": None, "kind": "tell", "detail": "blocker", "timing": "immediate",
                                        "after_position": 15}])
        conn.executemany("INSERT INTO kv VALUES (?,?)", old.items())
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        initialize(conn)
        conn.rollback()
        assert dict(conn.execute("SELECT k,v FROM kv").fetchall()) == old

        with conn:
            conn.execute("BEGIN IMMEDIATE")
            initialize(conn)
        [migrated] = rows(conn)
        assert migrated["role"] == "desk"
        assert migrated["set_by"] == "migration"
        assert migrated["set_at"]
        assert (migrated["selector"], migrated["after_position"]) == (
            ("all_led_lanes", 15) if preference == "rows" else ("lane", 12)
        )
        assert conn.execute("SELECT count(*) FROM kv").fetchone()[0] == 0
        preimage = conn.execute("SELECT reply_state FROM v2_thread_filing_state WHERE source=?", (MIGRATION,)).fetchone()
        assert json.loads(preimage[0]) == {LEGACY_KEY: old[LEGACY_KEY], ROWS_KEY: old.get(ROWS_KEY)}
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            initialize(conn)
        assert rows(conn) == [migrated]


def test_audit_uses_both_exact_keys_and_counts_multisource_and_missing_keys(tmp_path):
    import thread_shadow_audit
    import thread_tags as tags
    from thread_delivery_shadow import TABLE

    async def journey(h):
        _, filing = await setup_filing(h)
        await filing.ledger.shadow.task
        source = ("notice", "", "one")
        second = ("notice", "", "two")
        synthetic = ("notice", "", "wrong")

        def seed(conn):
            with conn:
                stamp = timestamp()
                for subject, key in ((source, "batch"), (second, "batch"), (synthetic, "unrelated")):
                    tags.ensure_entry(conn, tags.Entry(subject, "notice", stamp, "daemon", "", {}, "fleet_snapshot"))
                    observation = {"kind": "notice", "detail": "fleet_snapshot", "lookup": {}, "reason": None,
                                   "decisions": [{"path": "outbox", "delivery_id": key, "timing": "immediate",
                                                  "recipient": [SEAT_A, h.gen[SEAT_A]], "rule": "test",
                                                  "default": False}]}
                    conn.execute(f"INSERT INTO {TABLE} VALUES (?,?,?,?,?,?)",
                                 (*subject, stamp, stamp, json.dumps(observation)))
                for key, links in (("batch", [source, source, second]), ("unrelated", [source]), ("empty", [])):
                    pointer = {"sources": links, "recipient_stream_id": "test:other", "recipient_generation": "old",
                               "path": "batch_path", "disposition": "next_wake"}
                    tags.ensure_entry(conn, tags.Entry(("delivery", "", key), "delivery", stamp, "daemon", "", pointer))
        await h.store.submit(seed)
        result = await h.store.read_feature(thread_shadow_audit.audit)
        path = result["paths"]["batch_path"]
        assert (path["compared"], path["recipient"], path["timing"], path["actual_only"]) == (2, 2, 2, 2)
        assert {item["delivery_id"] for item in path["examples"]["actual_only"]} == {"empty", "unrelated"}
        assert result["paths"]["outbox"]["shadow_only"] == 1

    _run(tmp_path, journey, front_desk=True)


def test_held_direct_tell_is_one_exact_timing_difference(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def journey(h):
        ledger, filing = await setup_filing(h)
        reply = await h.tell(tell_id="shadow-held", text="Routine progress for later")
        assert reply["delivery_status"] == "persisted"
        assert h.inputs_at(SEAT_A) == 0
        await filing.tick()
        await ledger.shadow.task
        output = (await ledger.request("audit", {}, OPERATOR))["delivery_shadow"]
        held = [row for row in output["disagreements"] if row["class"] == "timing"]
        assert len(held) == 1, output["paths"]
        [example] = held[0]["examples"]
        assert tuple(example["source"]) == ("tell", SEAT_A, "tell:shadow-held")
        assert example["shadow"]["timing"] == "immediate"
        assert example["actual"]["disposition"] == "next_wake"

    _run(tmp_path, journey, front_desk=True, digest=True)


def test_shadow_failure_preserves_transport_and_next_pass_recovers(tmp_path, monkeypatch):
    async def journey(h):
        ledger, filing = await setup_filing(h)
        await ledger.shadow.task

        async def unavailable(_ledger):
            raise OSError("fixture shadow read failure")

        with monkeypatch.context() as patch:
            patch.setattr(ledger.shadow, "tick", unavailable)
            assert (await h.tell(tell_id="shadow-recovery", text="GATE Proof across shadow failure"))[
                "submission_confirmed"
            ]
            await filing.tick()
            await ledger.shadow.task
            first = (await ledger.request("audit", {}, OPERATOR))["delivery_shadow"]
            assert first["coverage"]["missing"] >= 1
            assert h.inputs_at(SEAT_A) == 1

        await filing.tick()
        await ledger.shadow.task
        recovered = (await ledger.request("audit", {}, OPERATOR))["delivery_shadow"]
        assert recovered["coverage"]["missing"] == 0
        assert recovered["paths"]["tell"]["agree"] == 1
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True)


def test_lane_owner_uses_current_qualified_generation_and_desk_fallback(tmp_path):
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_brief import LANE
    from test_thread_peer_ingress import _bind_lane_lead
    from thread_delivery_resolver import lane_owner

    async def journey(h):
        await setup_filing(h)
        desk = SEAT_A, h.gen[SEAT_A]
        await _bind_lane_lead(h, SEAT_B)
        assert await h.store.read_feature(lambda conn: lane_owner(conn, LANE, desk)) == (
            (SEAT_B, h.gen[SEAT_B]), True,
        )

        def stale_binding(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET bound_generation='older' WHERE lane_id=?", (LANE,))
        await h.store.submit(stale_binding)
        assert await h.store.read_feature(lambda conn: lane_owner(conn, LANE, desk)) == (desk, False)

    _run(tmp_path, journey, front_desk=True)


def test_progress_and_terminal_report_have_distinct_shadow_results(tmp_path):
    from ledger import Ledger
    from test_assistant_composite_addressing import SENDER
    from thread_delivery_shadow import TABLE

    async def journey(h):
        ledger, filing = await setup_filing(h)
        h.server.ledger = Ledger(h.store, sessions=h.sessions)

        def parent(conn):
            with conn:
                conn.execute("UPDATE sessions SET parent_stream_id=? WHERE host || ':' || session_name=?",
                             (SEAT_A, SENDER))
        await h.store.submit(parent)
        await h.sessions.refresh()
        for state in ("progress", "done"):
            reply = await h.server._on_report({
                "type": "report", "from_stream_id": SENDER, "report_id": "shadow-" + state,
                "msg_id": 0, "status": state, "summary": "Fixture report for the parent route",
                "findings": [], "no_findings": True, "next_action": "Continue the fixture", "_auth_context": h.peer(),
            })
            assert reply["durability_ack"]
        await filing.tick()
        await ledger.shadow.task
        observed = await h.store.read_feature(lambda conn: {
            key: json.loads(observation)["decisions"] for key, observation in conn.execute(
                f"SELECT subject_id,observation FROM {TABLE} WHERE subject_kind='report'"
            )
        })
        assert observed["shadow-progress"] == []
        [terminal] = observed["shadow-done"]
        assert (terminal["role"], terminal["recipient"], terminal["timing"]) == (
            "parent", [SEAT_A, h.gen[SEAT_A]], "immediate",
        )

    _run(tmp_path, journey, front_desk=True)


def test_answer_needs_a_question_owner_generation(tmp_path):
    from thread_delivery_resolver import Event
    from thread_delivery_shadow import _answer
    from thread_tags import answer_entry

    async def journey(h):
        answer = {"question_id": "fixture-question", "notification_id": "fixture-answer",
                  "state": "answered", "answered_at": timestamp(),
                  "answer": json.dumps({"text": "Fixture answer", "actor_class": "direct_operator"}),
                  "envelope": "{}", "producer_stream_id": SEAT_A,
                  "producer_session_generation": h.gen[SEAT_A]}
        entry = answer_entry(answer)
        event = Event(entry.subject, entry.kind, entry.detail, {}, entry.author, 1)
        good, missing = await h.store.read_feature(lambda conn: (
            _answer(conn, event, entry.pointer),
            _answer(conn, event, dict(entry.pointer, asker_generation=None)),
        ))
        assert (good.address_rule, good.address) == ("question_answer", (SEAT_A, h.gen[SEAT_A]))
        assert missing.address is None and missing.reason == "address_unproved"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_position,lane_position,selected", [(40, 60, False), (60, 40, True)])
async def test_lane_update_cutoff_uses_publication_position(tmp_path, publication_position, lane_position, selected):
    from dataclasses import replace
    from retention import initialize_history_pair
    from store import Store
    from test_thread_filing import insert_lane_event
    from thread_delivery_resolver import Event, resolve
    from thread_delivery_shadow import _source_witness

    stream, identity = "fixture:assistant", "cutoff-publication"
    event = Event(("publication", stream, identity), "lane_update", "milestone",
                  {"lane": "wl-cutoff"}, "daemon", 0)

    def seed(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            initialize_history_pair(conn)
            assert conn.history_archive_path.is_file()
            insert_lane_event(conn, "cutoff-lane-event")
            conn.execute("UPDATE v2_work_lane_events SET rowid=? WHERE event_id='cutoff-lane-event'",
                         (lane_position,))
            conn.execute("""INSERT INTO v2_assistant_composite_publications
                (rowid,publication_key,stream_id,payload_digest,canonical_payload_json,
                 dispatch_id,publish_kind,event_id,created_at)
                VALUES (?,?,?,'fixture','{}','','lane_update',2,?)""",
                (publication_position, identity, stream, timestamp()))
            return _source_witness(conn, event, {"lane_event_id": "cutoff-lane-event"}, None)

    store = Store(str(tmp_path / "sessions.db"))
    store.start()
    try:
        witness = await store.submit(seed)
    finally:
        store.stop()
    assert witness.position == publication_position
    rule = dict(id="cutoff-rule", role="desk", selector="lane", selector_value="wl-cutoff",
                kind="lane_update", detail="milestone", timing="immediate", after_position=50, is_default=False)
    predicted = resolve(replace(event, position=witness.position), [rule],
                        desk=(SEAT_A, "generation"), owner=None, led=False, parent=None)
    assert bool(predicted) is selected


def test_rebuild_does_not_pull_old_history_into_shadow_or_replace_observers(tmp_path):
    from datetime import timedelta
    import thread_tags as tags
    from thread_delivery_shadow import TABLE, _activation

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await ledger.shadow.task

        def seed(conn):
            old = timestamp(tags.instant(_activation(conn)) - timedelta(seconds=3))
            old_subject = ("notice", "", "before-shadow")
            notice = tags.Entry(old_subject, "notice", old, "daemon", "", {}, detail="fleet_snapshot")
            delivered = tags.Entry(("delivery", "", "before-shadow-delivery"), "delivery", old, "daemon", "",
                                   {"path": "history", "sources": [old_subject], "disposition": "immediate"},
                                   detail="immediate")
            with conn:
                for entry in (notice, delivered):
                    conn.execute(tags.INSERT_ENTRY, entry.values(old))
        await h.store.submit(seed)
        assert (await h.tell(tell_id="after-shadow", text="GATE Current history fixture"))["submission_confirmed"]
        await filing.tick()
        await ledger.shadow.task

        def read(conn):
            return {row["subject_id"]: (row["observed_at"], row["observation"])
                    for row in conn.execute(f"SELECT * FROM {TABLE}")}
        before = await h.store.read_feature(read)
        assert "tell:after-shadow" in before
        assert "before-shadow" not in before
        await ledger.request("rebuild", {}, OPERATOR)
        await filing.tick()
        await ledger.shadow.task
        assert await h.store.read_feature(read) == before
        comparison = (await ledger.request("audit", {}, OPERATOR))["delivery_shadow"]
        assert "history" not in comparison["paths"]
        assert comparison["coverage"]["missing"] == 0

    _run(tmp_path, journey, front_desk=True)


def test_shadow_records_nothing_while_filing_is_disabled(tmp_path):
    from thread_delivery_shadow import TABLE

    async def journey(h):
        ledger, filing = await setup_filing(h, enabled=False)
        assert (await h.tell(tell_id="filing-off", text="GATE Filing paused"))["submission_confirmed"]
        assert await filing.tick() == {}
        assert ledger.shadow.task is None
        assert await h.store.read_feature(lambda conn: conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0]) == 0
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind,detail,role,timing", [
    ("notice", "guidelines", "desk", "immediate"),
    ("notice", "fleet_snapshot", "desk", "immediate"),
    ("notice", "external_work_due", "desk", "immediate"),
    ("notice", "assistant_lane_ruling_overdue", "desk", "immediate"),
    ("notice", "watch", "desk", "next_wake"),
    ("notice", "tree_idle", "desk", "dropped"),
    ("notice", "work_item_tracking", "lane_owner", "immediate"),
    ("notice", "work_item_tracking_desk", "desk", "immediate"),
    ("report", "done", "parent", "immediate"),
    ("failure", "report", "parent", "immediate"),
])
def test_default_classes_have_exact_kind_and_detail(kind, detail, role, timing):
    from thread_delivery_resolver import defaults
    rules = list(defaults())
    assert [(subscriber, selected) for subscriber, event_kind, event_detail, selected in rules
            if (event_kind, event_detail, subscriber) == (kind, detail, role)] == [(role, timing)]


def test_live_shadow_switch_leaves_filing_and_desk_subscription_active(tmp_path, monkeypatch):
    import thread_delivery_shadow as observer
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_peer_ingress import _bind_lane_lead
    from thread_subscription import NOTICE_KIND

    setting = {"name": "thread.delivery.shadow.enabled"}
    calls = []
    observe = observer._observe

    def watched(conn, row, *args):
        calls.append(row["subject_id"])
        return observe(conn, row, *args)

    monkeypatch.setattr(observer, "_observe", watched)

    async def journey(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await ledger.request("subscription.set", {"all_led_lanes": True, "kind": "tell", "detail": "blocker",
                                                  "timing": "immediate"}, OPERATOR)
        before_rows = (await ledger.request("subscription.list", {}, OPERATOR))["rows"]

        async def file_blocker(identity):
            reply = await h.tell(to_stream_id=SEAT_B, tell_id=identity, text="BLOCKER Fixture upstream work")
            assert reply["submission_confirmed"]
            await filing.tick()
            if ledger.shadow.task is not None:
                await ledger.shadow.task

            subject = ("tell", SEAT_B, "tell:" + identity)

            def records(conn):
                source = conn.execute("""SELECT 1 FROM v2_thread_entries
                    WHERE subject_kind=? AND subject_stream=? AND subject_id=?""", subject).fetchone()
                notices = conn.execute("""SELECT metadata FROM v2_outbound_notices
                    WHERE kind=? AND recipient_stream_id=?""", (NOTICE_KIND, SEAT_A)).fetchall()
                shadow = conn.execute(f"SELECT 1 FROM {observer.TABLE} WHERE subject_id=?", (subject[2],)).fetchone()
                copies = sum(tuple(json.loads(row[0]).get("thread_subject", ())) == subject for row in notices)
                return source is not None, copies, shadow is not None

            return await h.store.read_feature(records)

        assert await file_blocker("switch-before") == (True, 1, True)
        assert (await ledger.request("setting.get", setting, OPERATOR))["value"] == "on"
        assert (await ledger.request("setting.set", {**setting, "value": "off"}, OPERATOR))["value"] == "off"
        calls.clear()
        assert await file_blocker("switch-off") == (True, 1, False)
        assert calls == []
        assert (await ledger.request("setting.get", {"name": "thread.filing.enabled"}, OPERATOR))["value"] == "on"
        assert (await ledger.request("subscription.list", {}, OPERATOR))["rows"] == before_rows

        assert (await ledger.request("setting.set", {**setting, "value": "on"}, OPERATOR))["value"] == "on"
        assert await file_blocker("switch-after") == (True, 1, True)
        assert h.inputs_at(SEAT_B) == 3

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize(("kind", "detail", "timing", "switched"), [
    pytest.param(kind, detail, timing, switched,
                 id=f"{kind}-{detail}-{timing}" + ("-switched" if switched else ""))
    for kind, detail, timing in (
        ("tell", "blocker", "immediate"),
        ("lane_update", "lane_blocked", "immediate"),
        ("lane_update", "lane_unblocked", "next_wake"),
        ("lane_update", "milestone", "next_wake"),
        ("lane_update", "major_decision", "next_wake"),
        ("spec_completion", None, "next_wake"),
    )
    for switched in (False, True)
])
def test_stored_desk_row_matches_filed_delivery(tmp_path, monkeypatch, kind, detail, timing, switched):
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_brief import LANE
    from test_thread_filing import insert_lane_event
    from test_thread_peer_ingress import _bind_lane_lead
    from thread_delivery_shadow import TABLE

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_ENABLED", "1")
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_S", "3600")

    async def journey(h):
        ledger, _ = await setup_filing(h)
        if switched:
            await ledger.request("setting.set", {"name": "thread.delivery.subscriptions.enabled", "value": "on"},
                                 OPERATOR)
        filing = ThreadLedgerFiling(ledger, delivery_sources=SourceJoins(outbound_subjects, inline_subject))
        await _bind_lane_lead(h, SEAT_B)
        row = await ledger.request("subscription.set", {
            "all_led_lanes": True, "kind": kind, "detail": detail, "timing": timing,
        }, OPERATOR)
        assert row["effective_timing"] == timing
        identity = "stored-row-fixture"
        stream = h.composite.config.stream_id

        def seed_source(conn):
            with conn:
                if kind == "spec_completion":
                    insert_lane_event(conn, identity, lane=LANE, happened=timestamp())
                    return "spec_completion", "", identity
                update = {"lane_id": LANE, "summary": "Fixture lane publication", "kind": detail,
                          "source": {"id": identity}, "update_id": identity}
                conn.execute("""INSERT INTO v2_assistant_composite_publications
                    (publication_key,stream_id,payload_digest,canonical_payload_json,
                     dispatch_id,publish_kind,event_id,created_at)
                    VALUES (?,?,'fixture',?,'','lane_update',41,?)""",
                             (identity, stream, json.dumps({"lane_update": update}), timestamp()))
                insert_lane_event(conn, identity, lane=LANE, operation="update",
                                  update_kind=detail, publication=41, happened=timestamp())
                conn.execute("UPDATE v2_work_lane_events SET stream_id=? WHERE event_id=?", (stream, identity))
                return "publication", stream, identity

        if kind == "tell":
            original = await h.tell(to_stream_id=SEAT_B, tell_id=identity, text="BLOCKER Row fixture")
            assert original["submission_confirmed"]
            subject = ("tell", SEAT_B, "tell:" + identity)
        else:
            subject = await h.store.submit(seed_source)

        await filing.tick()
        await ledger.shadow.task

        def readback(conn):
            expected_kind = ("front_desk_held" if timing == "next_wake"
                             else "thread_delivery" if switched else "spec_completion_subscription")
            notice, = conn.execute("""SELECT * FROM v2_outbound_notices
                WHERE recipient_stream_id=? AND kind=?""", (SEAT_A, expected_kind)).fetchall()
            assert outbound_subjects(conn, notice) == (subject,)
            notice_id = notice["notice_id"]
            row = conn.execute("""SELECT pointer_json FROM v2_thread_entries
                WHERE subject_kind='delivery' AND subject_stream='' AND subject_id=?""", (notice_id,)).fetchone()
            assert row is not None
            actual = json.loads(row[0])
            assert actual["sources"] == [list(subject)]
            assert actual["disposition"] == timing
            shadow = conn.execute(f"""SELECT observation FROM {TABLE}
                WHERE subject_kind=? AND subject_stream=? AND subject_id=?""", subject).fetchone()
            assert shadow is not None
            return notice_id, actual["path"], json.loads(shadow[0])["decisions"]

        notice_id, path, decisions = await h.store.read_feature(readback)
        expected = [("desk", [SEAT_A, h.gen[SEAT_A]], timing, notice_id)]
        if kind == "tell":
            expected.insert(0, ("direct", [SEAT_B, h.gen[SEAT_B]], "immediate", subject[2]))
        if detail == "lane_blocked":
            from thread_request import delivery_id
            expected.append(("lane_owner", [SEAT_B, h.gen[SEAT_B]], "immediate", delivery_id(subject, "lane_owner")))
        assert [(d["role"], d["recipient"], d["timing"], d["delivery_id"]) for d in decisions] == expected
        audit = await ledger.request("audit", {}, OPERATOR)
        if switched:
            assert audit["delivery_cutover"]["subscription"]["agree"] == 1
        comparison = audit["delivery_shadow"]["paths"][path]
        assert (comparison["agree"], comparison["actual_only"], comparison["shadow_only"]) == (
            1, 0, int(detail == "lane_blocked"),
        )

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_active_tracking_observation_keeps_reason_and_audits(tmp_path, monkeypatch, tracking_clock):
    from test_operator_wait_blocked_idle import seed_blocked
    from test_work_item_reminder_routing import record_recipient_input, sweep
    from test_work_item_tracking import instance
    from test_work_lane_alert_sink import adopt
    from thread_delivery_shadow import TABLE, DeliveryShadow
    from thread_filing import ThreadLedgerFiling
    from thread_ledger import ThreadLedger

    async with instance(tmp_path) as harness:
        await adopt(harness, kind="stale")
        ledger = ThreadLedger(harness.store, harness.composite, shadow=DeliveryShadow())
        await ledger.initialize()
        for switch in ("thread.filing.enabled", "thread.delivery.subscriptions.enabled"):
            await ledger.request("setting.set", {"name": switch, "value": "on"}, OPERATOR)
        record_recipient_input(harness, monkeypatch)
        await seed_blocked(harness, tracking_clock[0])
        await sweep(harness, tracking_clock)
        await ThreadLedgerFiling(ledger).tick()
        await ledger.shadow.start(ledger)
        await ledger.shadow.tick(ledger)

        def active(conn):
            return [json.loads(row[0]) for row in conn.execute(f"SELECT observation FROM {TABLE}")
                    if json.loads(row[0]).get("mode") == "active"]

        observations = await harness.store.read_feature(active)
        assert observations
        assert all("reason" in item and item["reason"] is None for item in observations)
        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["delivery_shadow"]["available"]


def test_audit_counts_a_missing_reason_once_beside_null_and_real_reasons(tmp_path):
    import hashlib

    import thread_shadow_audit
    import thread_tags as tags
    from thread_delivery_shadow import TABLE

    async def journey(h):
        _, filing = await setup_filing(h)
        await filing.ledger.shadow.task
        missing, null, real, different = (("notice", "", name) for name in ("missing", "null", "real", "different"))
        stored = {}

        def seed(conn):
            with conn:
                stamp = timestamp()
                for subject, recipient in ((missing, SEAT_A), (null, SEAT_A), (real, SEAT_A), (different, SEAT_B)):
                    tags.ensure_entry(conn, tags.Entry(subject, "notice", stamp, "daemon", "", {}, "fleet_snapshot"))
                    observation = {"kind": "notice", "detail": "fleet_snapshot", "lookup": {}, "mode": "active",
                                   "decisions": [{"path": "outbox", "delivery_id": subject[2], "timing": "immediate",
                                                  "recipient": [recipient, h.gen[recipient]], "rule": "test",
                                                  "default": False}]}
                    if subject is not missing and subject is not different:
                        observation["reason"] = None if subject is null else "work_item_unavailable"
                    stored[subject] = json.dumps(observation)
                    conn.execute(f"INSERT INTO {TABLE} VALUES (?,?,?,?,?,?)", (*subject, stamp, stamp, stored[subject]))
                    pointer = {"sources": [list(subject)], "recipient_stream_id": SEAT_A,
                               "recipient_generation": h.gen[SEAT_A], "path": "outbox", "disposition": "immediate"}
                    tags.ensure_entry(conn, tags.Entry(("delivery", "", subject[2]), "delivery", stamp, "daemon", "",
                                                       pointer))
        await h.store.submit(seed)
        result = await h.store.read_feature(thread_shadow_audit.audit)
        outbox = result["paths"]["outbox"]
        assert (outbox["agree"], outbox["recipient"]) == (3, 1)
        assert result["reasons"] == {"work_item_unavailable": 1}
        compatibility = result["compatibility"]["missing_reason"]
        assert compatibility["count"] == 2
        assert {tuple(item["source"]): item["fingerprint"] for item in compatibility["examples"]} == {
            subject: hashlib.sha256(stored[subject].encode()).hexdigest() for subject in (missing, different)
        }
        assert any("missing reason 2" in line for line in thread_shadow_audit.lines(result))
        assert await h.store.read_feature(thread_shadow_audit.audit) == result

    _run(tmp_path, journey, front_desk=True)
