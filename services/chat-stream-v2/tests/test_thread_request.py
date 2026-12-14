"""Requests through the real ledger verb, the resolver rows and the outbox.

The portable fixture replaces only pane I/O. Delivery entries come from the
existing Part C projection of the outbox rows the request path inserts.
"""
import json
import time

import pytest

from claude_jsonl_norm import strip_peer_delivery_envelope
from outbound_notices import OutboundNoticeQueue
import thread_tags as tags
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_brief import GOAL, LANE, OPERATOR
from test_thread_peer_ingress import _bind_lane_lead, setup_filing

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")

SWITCH = "thread.delivery.request.enabled"
NOTICE_KIND = "thread_delivery"  # The single resolver delivery carrier (owner ruling a6fe42a0).
OTHER_LANE = "wl-request-other"


def _seat(h, stream):
    return {"token_verified": True, "stream_id": stream, "session_generation": h.gen[stream]}


async def _switch_on(ledger):
    await ledger.request("setting.set", {"name": SWITCH, "value": "on"}, OPERATOR)


async def _notices(h):
    rows = await h.store.submit(lambda conn: conn.execute(
        "SELECT notice_id,recipient_stream_id,kind,body,metadata FROM v2_outbound_notices WHERE kind=?",
        (NOTICE_KIND,)).fetchall())
    return [dict(row) | {"metadata": json.loads(row["metadata"])} for row in rows]


async def _entry(ledger, h, identity):
    rows = await h.store.read_feature(lambda conn: conn.execute(
        "SELECT * FROM v2_thread_entries WHERE subject_kind='request' AND subject_id=?",
        (identity,)).fetchall())
    assert len(rows) == 1, rows
    return dict(rows[0]) | {"pointer": json.loads(rows[0]["pointer_json"])}


async def _unassign(h, stream):
    def clear(conn):
        with conn:
            conn.execute("""UPDATE sessions SET assigned_spec_id=NULL, spec_ids=NULL, parent_stream_id=NULL
                WHERE host || ':' || session_name=?""", (stream,))
    await h.store.submit(clear)


def test_parentless_hidden_seat_question_is_filed_as_a_request(tmp_path):
    from notify import Notify
    from test_question_contract_d3 import _FakeSessions, _ask

    async def body(h):
        ledger, _ = await setup_filing(h)
        await _switch_on(ledger)
        await _unassign(h, SENDER)
        sessions = _FakeSessions({SENDER: {"visibility": "hidden", "status": "open",
                                           "session_generation": h.gen[SENDER]}})
        notify = Notify(str(tmp_path / "notifications.db"), sessions=sessions)
        notify.thread_ledger = ledger
        await notify.start()
        try:
            ask = _ask("q-orphan", producer=SENDER, body="Approve the readback?")
            ask["_auth_context"] = h.peer()
            first = await notify.prompt(ask)
            assert first["type"] == "prompt.ask.held" and first["routed_to"] == [SEAT_A], first
            assert (await notify.prompt(ask))["routed_to"] == [SEAT_A]
            assert await notify._db.call("get_agent_question", "q-orphan") is None
            [notice] = await _notices(h)
            assert notice["recipient_stream_id"] == SEAT_A
            assert SENDER in notice["body"] and "Approve the readback?" in notice["body"]
            assert (await _entry(ledger, h, "question:q-orphan"))["author"] == SENDER
        finally:
            await notify.stop()

    _run(tmp_path, body, front_desk=True)


def test_switch_off_refuses_with_the_old_route_and_files_nothing(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        assert (await ledger.request("setting.get", {"name": SWITCH}, OPERATOR))["value"] == "off"
        with pytest.raises(ValueError) as refused:
            await ledger.request("request", {"words": "Need a review", "request_id": "off-1"}, h.peer())
        assert str(refused.value).startswith("thread_request_off")
        assert "lane lead" in str(refused.value)
        count = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT COUNT(*) FROM v2_thread_entries WHERE subject_kind='request'").fetchone()[0])
        assert count == 0 and await _notices(h) == []

    _run(tmp_path, body, front_desk=True)


def test_led_lane_request_reaches_the_lead_only_and_blocked_adds_the_desk(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)

        result = await ledger.request("request", {"words": "Need the gate slot", "request_id": "led-1"}, h.peer())
        entry = await _entry(ledger, h, "led-1")
        assert (entry["entry_kind"], entry["detail"], entry["author"]) == ("request", "none", SENDER)
        assert entry["pointer"]["placement"]["lane"] == LANE
        [notice] = await _notices(h)
        assert notice["recipient_stream_id"] == SEAT_B
        assert notice["metadata"]["root_generation"] == h.gen[SEAT_B]
        assert notice["metadata"]["thread_subject"] == ["request", SENDER, "led-1"]
        assert notice["metadata"]["logical_delivery_id"] == notice["notice_id"]
        assert SENDER in notice["body"] and LANE in notice["body"] and "Need the gate slot" in notice["body"]
        assert [(item["role"], item["timing"]) for item in result["deliveries"]] == [("lane_owner", "immediate")]

        again = await ledger.request("request", {"words": "Need the gate slot", "request_id": "led-1"}, h.peer())
        assert again["request_id"] == "led-1" and len(await _notices(h)) == 1

        await ledger.request("request", {"words": "Blocked on review", "blocked": True,
                                         "request_id": "led-2"}, h.peer())
        assert (await _entry(ledger, h, "led-2"))["detail"] == "blocked"
        blocked = [row for row in await _notices(h) if row["metadata"]["thread_subject"][2] == "led-2"]
        assert sorted(row["recipient_stream_id"] for row in blocked) == sorted([SEAT_A, SEAT_B])

    _run(tmp_path, body, front_desk=True)


def test_unplaced_and_unled_requests_reach_the_desk_with_the_reason(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _switch_on(ledger)
        await _unassign(h, SENDER)
        await ledger.request("request", {"words": "Who owns this?", "request_id": "unplaced-1"}, h.peer())
        entry = await _entry(ledger, h, "unplaced-1")
        assert entry["pointer"]["placement"]["unknown"] == "no_assignment"
        [notice] = await _notices(h)
        assert notice["recipient_stream_id"] == SEAT_A and "no_assignment" in notice["body"]

        await ledger.request("request", {"words": "Unled lane", "lane": LANE, "request_id": "unled-1"}, h.peer())
        assert (await _entry(ledger, h, "unled-1"))["pointer"]["placement"]["basis"] == "override"
        unled = [row for row in await _notices(h) if row["metadata"]["thread_subject"][2] == "unled-1"]
        assert [row["recipient_stream_id"] for row in unled] == [SEAT_A]

        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["request_coverage"]["reasons"] == {"no_assignment": 1}

    _run(tmp_path, body, front_desk=True)


def test_rebind_moves_the_next_request_and_the_delivery_entry_points_at_it(tmp_path, monkeypatch):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target in {SEAT_A, SEAT_B})
        inputs = []
        names = {stream.split(":", 1)[1]: stream for stream in (SEAT_A, SEAT_B)}

        async def paste(name, text, *, on_enter=None):
            inputs.append((names[name], text))
            if on_enter:
                on_enter(time.monotonic())
            identity = f"request-input-{len(inputs)}"
            await h.store.append_session_event(names[name], {
                "stream_id": names[name], "kind": "USER", "provider": "claude",
                "text": strip_peer_delivery_envelope(text), "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": identity},
            }, identity=identity, limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_filing = filing
        await ledger.request("request", {"words": "First need", "request_id": "bind-1"}, h.peer())
        await queue.drain_once()
        assert [target for target, _ in inputs] == [SEAT_B]

        await _bind_lane_lead(h, SEAT_A)
        await ledger.request("request", {"words": "Second need", "request_id": "bind-2"}, h.peer())
        await queue.drain_once()
        assert [target for target, _ in inputs] == [SEAT_B, SEAT_A]

        await filing.tick()
        deliveries = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT pointer_json FROM v2_thread_entries WHERE entry_kind='delivery'").fetchall())
        sources = [json.loads(row[0])["sources"] for row in deliveries]
        assert [["request", SENDER, "bind-1"]] in sources and [["request", SENDER, "bind-2"]] in sources

    _run(tmp_path, body, front_desk=True)


def test_lead_edits_only_its_own_lane_rows_above_the_floor(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        lead = _seat(h, SEAT_B)

        listed = await ledger.request("rows.list", {"lane": LANE}, lead)
        assert {(row["kind"], row["detail"], row["timing"], row["is_default"]) for row in listed["rows"]} >= {
            ("request", "none", "immediate", True), ("request", "blocked", "immediate", True)}
        changed = await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                                    "timing": "record_only"}, lead)
        assert changed["row"]["timing"] == "record_only" and changed["row"]["set_by"] == SEAT_B

        result = await ledger.request("request", {"words": "Quiet need", "request_id": "quiet-1"}, h.peer())
        quiet, = await _notices(h)
        assert quiet["metadata"]["delivery_disposition"] == "record_only"
        assert (await h.store.outbound_notice_for_dedupe(quiet["notice_id"]))["terminal_reason"] == "resolved_without_input"
        assert [(item["role"], item["timing"]) for item in result["deliveries"]] == [("lane_owner", "record_only")]

        for args, code in (
                ({"lane": LANE, "kind": "request", "detail": "blocked", "timing": "record_only"}, "thread_rows_floor"),
                ({"lane": LANE, "kind": "request", "detail": "blocked", "timing": "next_wake"}, "thread_rows_floor"),
                ({"lane": OTHER_LANE, "kind": "request", "detail": "none", "timing": "dropped"},
                 "thread_ledger_unauthorized")):
            with pytest.raises(ValueError) as refused:
                await ledger.request("rows.set", args, lead)
            assert str(refused.value).startswith(code)
        with pytest.raises(ValueError) as refused:
            await ledger.request("rows.remove", {"lane": LANE, "kind": "request", "detail": "blocked"}, lead)
        assert str(refused.value).startswith("thread_rows_floor")
        with pytest.raises(ValueError) as refused:
            await ledger.request("rows.list", {"lane": LANE}, h.peer())
        assert str(refused.value).startswith("thread_ledger_unauthorized")

        removed = await ledger.request("rows.remove", {"lane": LANE, "kind": "request", "detail": "none"}, lead)
        assert removed["removed"]
        await ledger.request("request", {"words": "Loud need", "request_id": "loud-1"}, h.peer())
        assert [row["recipient_stream_id"] for row in await _notices(h)] == [SEAT_B, SEAT_B]
        desk = await ledger.request("subscription.list", {}, OPERATOR)
        assert all(row["role"] == "desk" for row in desk["rows"])

    _run(tmp_path, body, front_desk=True)


def test_a_non_default_row_replaces_its_roles_defaults():
    from thread_delivery_resolver import Event, resolve

    event = Event(("request", "test:seat", "r"), "request", "none", {"lane": "wl-fixture"}, "test:seat", 9)
    rows = [
        dict(id="default", role="lane_owner", selector="any", selector_value="", kind="request",
             detail="none", timing="immediate", after_position=0, is_default=True),
        dict(id="lane", role="lane_owner", selector="lane", selector_value="wl-fixture", kind="request",
             detail="none", timing="record_only", after_position=3, is_default=False),
    ]
    lead = ("test:lead", "generation")
    [decision] = resolve(event, rows, desk=("test:desk", "g"), owner=lead, led=True, parent=None)
    assert (decision.rule, decision.timing) == ("lane", "record_only")
    [fallback] = resolve(event, rows[:1], desk=("test:desk", "g"), owner=lead, led=True, parent=None)
    assert fallback.rule == "default"


def _paste_into(h, monkeypatch, inputs):
    names = {stream.split(":", 1)[1]: stream for stream in (SEAT_A, SEAT_B, SENDER)}
    monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target in names.values())

    async def paste(name, text, *, on_enter=None):
        inputs.append((names[name], text))
        if on_enter:
            on_enter(time.monotonic())
        identity = f"request-input-{len(inputs)}"
        await h.store.append_session_event(names[name], {
            "stream_id": names[name], "kind": "USER", "provider": "claude",
            "text": strip_peer_delivery_envelope(text), "timestamp": tags.timestamp(),
            "raw": {"jsonl_record_uuid": identity},
        }, identity=identity, limit=100)

    monkeypatch.setattr(h.tmux, "paste", paste)


def test_rebind_between_insert_and_claim_keeps_the_resolved_seat(tmp_path, monkeypatch):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        inputs = []
        _paste_into(h, monkeypatch, inputs)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_filing = filing
        await ledger.request("request", {"words": "Filed under the old lead", "request_id": "old-1"}, h.peer())
        await _bind_lane_lead(h, SEAT_A)
        await queue.drain_once()
        # No retarget at claim: the notice reaches the lead and generation it was resolved to.
        assert [target for target, _ in inputs] == [SEAT_B]
        [stale] = await _notices(h)
        assert stale["recipient_stream_id"] == SEAT_B and stale["metadata"]["root_generation"] == h.gen[SEAT_B]
        await ledger.request("request", {"words": "Filed under the new lead", "request_id": "new-1"}, h.peer())
        await queue.drain_once()
        assert [target for target, _ in inputs] == [SEAT_B, SEAT_A] and "new lead" in inputs[1][1]

    _run(tmp_path, body, front_desk=True)


def test_a_seat_never_receives_its_own_request(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        own = await ledger.request("request", {"words": "Lead needs a release", "request_id": "own-1"},
                                   _seat(h, SEAT_B))
        assert own["placement"]["basis"] == "own_lane"
        assert [row["recipient_stream_id"] for row in await _notices(h)] == [SEAT_A]
        desk = await ledger.request("request", {"words": "Desk note", "request_id": "desk-1"}, _seat(h, SEAT_A))
        assert desk["deliveries"] == [] and desk["reason"] == "sender_is_recipient"
        with pytest.raises(ValueError) as refused:
            await ledger.request("request", {"words": "Operator", "request_id": "op-1"}, OPERATOR)
        assert str(refused.value).startswith("thread_request_sender_required")

    _run(tmp_path, body, front_desk=True)


def test_rows_follow_the_lead_that_set_them(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        lead = _seat(h, SEAT_B)
        await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                          "timing": "dropped"}, lead)
        listed = await ledger.request("rows.list", {"lane": LANE}, lead)
        assert "overrides default request:none immediate" in listed["text"]
        for args, code in (
                ({"lane": LANE, "kind": "tell", "detail": "gate", "timing": "dropped"}, "thread_rows_kind_unavailable"),
                ({"lane": LANE, "kind": "request", "detail": "none", "timing": "later"}, "thread_rows_invalid")):
            with pytest.raises(ValueError) as refused:
                await ledger.request("rows.set", args, lead)
            assert str(refused.value).startswith(code)
        assert [row["timing"] for row in (await ledger.request("rows.list", {"lane": LANE}, OPERATOR))["rows"]
                if not row["is_default"]] == ["dropped"]

        await _bind_lane_lead(h, SEAT_A)
        listed = await ledger.request("rows.list", {"lane": LANE}, OPERATOR)
        [row] = [row for row in listed["rows"] if not row["is_default"]]
        assert row["active"] is False and row["set_by"] == SEAT_B and "inactive" in listed["text"]
        result = await ledger.request("request", {"words": "New lead", "request_id": "new-lead-1"}, h.peer())
        assert [(item["recipient"][0], item["default"]) for item in result["deliveries"]] == [(SEAT_A, True)]

        def unbind(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET bound_stream_id=NULL WHERE lane_id=?", (LANE,))
        await h.store.submit(unbind)
        with pytest.raises(ValueError) as refused:
            await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                              "timing": "dropped"}, OPERATOR)
        assert str(refused.value).startswith("thread_rows_unled")

    _run(tmp_path, body, front_desk=True)


def test_request_entries_rebuild_and_join_the_shadow(tmp_path, monkeypatch):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        inputs = []
        _paste_into(h, monkeypatch, inputs)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_filing = filing
        await ledger.request("request", {"words": "Joined need", "request_id": "join-1"}, h.peer())
        await queue.drain_once()
        await filing.tick()
        await ledger.shadow.task
        await ledger.request("rebuild", {}, OPERATOR)
        entry = await _entry(ledger, h, "join-1")
        assert entry["source_missing"] == 0 and entry["pointer"]["placement"]["lane"] == LANE
        shadow = (await ledger.request("audit", {}, OPERATOR))["delivery_shadow"]
        assert shadow["paths"]["outbox"]["agree"] >= 1
        assert not any(item["kind"] == "request" for item in shadow["disagreements"])
        observed = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT observation FROM v2_thread_delivery_shadow WHERE subject_kind='request'").fetchone()[0])
        assert json.loads(observed)["lookup"] == {}

    _run(tmp_path, body, front_desk=True)


def test_a_leads_quiet_rows_never_silence_its_own_request(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        await ledger.request("setting.set", {"name": tags.DELIVERY_SHADOW, "value": "off"}, OPERATOR)
        lead = _seat(h, SEAT_B)
        await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                          "timing": "dropped"}, lead)
        own = await ledger.request("request", {"words": "Lead needs a release", "request_id": "own-2"}, lead)
        assert [(item["recipient"][0], item["default"]) for item in own["deliveries"]] == [(SEAT_A, True)]

    _run(tmp_path, body, front_desk=True)


def test_request_defaults_are_seeded_without_the_shadow_and_share_no_desk_user_kind():
    import sqlite3
    from thread_delivery_resolver import defaults
    import thread_request
    import thread_subscription

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("""CREATE TABLE v2_thread_filing_state (source TEXT, subject_stream TEXT DEFAULT '',
        subject_id TEXT DEFAULT '', position INTEGER, happened_at TEXT, reply_state TEXT)""")
    thread_subscription.initialize(conn)
    thread_request.initialize(conn)
    seeded = {(row["role"], row["kind"], row["detail"], row["timing"])
              for row in thread_subscription.rows(conn, defaults=True)}
    assert seeded == {("lane_owner", "request", "none", "immediate"), ("lane_owner", "request", "blocked", "immediate"),
                      ("desk", "request", "blocked", "immediate")}
    # The override rule changes no production outcome: desk user kinds never meet a desk default.
    desk_defaults = {kind for role, kind, _, _ in defaults() if role == "desk"}
    assert not desk_defaults & set(thread_subscription.DETAILS)


def test_a_rotated_lead_generation_fences_the_queued_notice(tmp_path, monkeypatch):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        inputs = []
        _paste_into(h, monkeypatch, inputs)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_filing = filing
        await ledger.request("request", {"words": "Fenced need", "request_id": "fence-1"}, h.peer())

        def rotate(conn):
            with conn:
                conn.execute("UPDATE v2_session_generations SET generation='rotated-generation' "
                             "WHERE session_name='seat-b'")
        await h.store.submit(rotate)
        assert (await h.store.fetch_session(*SEAT_B.split(":", 1)))["session_generation"] == "rotated-generation"
        await queue.drain_once()
        assert inputs == []
        state = await h.store.submit(lambda conn: dict(conn.execute(
            "SELECT recipient_stream_id,delivered_at,metadata FROM v2_outbound_notices WHERE kind=?",
            (NOTICE_KIND,)).fetchone()))
        assert state["recipient_stream_id"] == SEAT_B and state["delivered_at"] is None
        assert json.loads(state["metadata"])["root_generation"] == h.gen[SEAT_B]

    _run(tmp_path, body, front_desk=True)


def test_the_carrier_names_the_request_as_its_source(tmp_path):
    from thread_source_events import outbound_subjects

    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        await ledger.request("request", {"words": "Source need", "request_id": "source-1"}, h.peer())
        subjects = await h.store.read_feature(lambda conn: outbound_subjects(conn, conn.execute(
            "SELECT * FROM v2_outbound_notices WHERE kind=?", (NOTICE_KIND,)).fetchone()))
        assert subjects == (("request", SENDER, "source-1"),)

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("args,code", [
    ({"words": "   ", "request_id": "bad-1"}, "thread_request_invalid"),
    ({"words": "x" * 2001, "request_id": "bad-2"}, "thread_request_invalid"),
    ({"words": "Need", "request_id": "bad id"}, "thread_request_invalid"),
    ({"words": "Need", "request_id": "bad-3", "blocked": "yes"}, "thread_request_invalid"),
    ({"words": "Need", "request_id": "bad-4", "lane": LANE, "goal": GOAL}, "thread_request_invalid"),
    ({"words": "Need", "request_id": "bad-5", "lane": "wl-missing"}, "thread_request_place_invalid"),
    ({"words": "Need", "request_id": "bad-6", "goal": "epic_missing"}, "thread_request_place_invalid"),
])
def test_invalid_requests_are_refused_and_file_nothing(tmp_path, args, code):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _switch_on(ledger)
        with pytest.raises(ValueError) as refused:
            await ledger.request("request", args, h.peer())
        assert str(refused.value).startswith(code)
        count = await h.store.read_feature(lambda conn: conn.execute(
            "SELECT COUNT(*) FROM v2_thread_requests").fetchone()[0])
        assert count == 0

    _run(tmp_path, body, front_desk=True)


def test_filing_off_scoped_conflict_and_goal_placement(tmp_path, monkeypatch):
    import thread_delivery_resolver

    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        with pytest.raises(ValueError) as refused:
            await ledger.request("request", {"words": "Need", "request_id": "off-2"}, h.peer())
        assert str(refused.value).startswith("thread_request_off")
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        with pytest.raises(ValueError) as refused:
            await ledger.request("request", {"words": "Need", "request_id": "scoped-1"},
                                 h.peer(scoped_principal="scope:fixture"))
        assert str(refused.value).startswith("thread_ledger_unauthorized")

        goal = await ledger.request("request", {"words": "Goal need", "goal": GOAL, "request_id": "goal-1"}, h.peer())
        assert (goal["placement"]["goal"], goal["placement"]["lane"], goal["placement"]["basis"]) == (GOAL, LANE, "override")
        assert [item["recipient"][0] for item in goal["deliveries"]] == [SEAT_B]
        with pytest.raises(ValueError) as refused:
            await ledger.request("request", {"words": "Changed words", "goal": GOAL, "request_id": "goal-1"}, h.peer())
        assert str(refused.value).startswith("thread_request_conflict")

        def drop_goal_lane(conn):
            with conn:
                state = json.loads(conn.execute("SELECT * FROM v2_work_index_state").fetchone()[1])
                del state["goal_observations"][GOAL]["facts"]["lane_id"]
                conn.execute("INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)", (json.dumps(state),))
        await h.store.submit(drop_goal_lane)
        laneless = await ledger.request("request", {"words": "Laneless", "goal": GOAL, "request_id": "goal-2"}, h.peer())
        assert laneless["placement"]["unknown"] == "goal_without_lane"
        assert [item["recipient"][0] for item in laneless["deliveries"]] == [SEAT_A]

        monkeypatch.setattr(thread_delivery_resolver, "desk_binding", lambda conn, composite: None)
        await _unassign(h, SENDER)
        alone = await ledger.request("request", {"words": "Nobody", "request_id": "alone-1"}, h.peer())
        assert alone["deliveries"] == [] and alone["reason"] == "desk_unavailable"

    _run(tmp_path, body, front_desk=True)


def test_notice_wording_names_who_asked_the_place_and_the_words(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        await ledger.request("request", {"words": "Blocked on the gate", "blocked": True, "request_id": "word-1"},
                             h.peer())
        [lead] = [row for row in await _notices(h) if row["recipient_stream_id"] == SEAT_B]
        assert lead["body"].split("\n", 1)[1].startswith(f"Request blocked from {SENDER} in work item ")
        assert f"lane {LANE}" in lead["body"]
        assert "\nBlocked on the gate\nRequest word-1. Answer with agent-orch tell " + SENDER + "." in lead["body"]

    _run(tmp_path, body, front_desk=True)


def test_desk_and_operator_rows_cutoffs_and_default_removal(tmp_path):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        desk = _seat(h, SEAT_A)
        first = (await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                                   "timing": "dropped"}, desk))["row"]
        assert first["set_by"] == SEAT_A
        await ledger.request("request", {"words": "Moves the cutoff", "request_id": "cut-1"}, h.peer())
        cutoff = lambda conn: conn.execute(
            "SELECT after_position FROM v2_thread_subscriptions WHERE role='lane_owner' AND is_default=0").fetchone()[0]
        kept = await h.store.read_feature(cutoff)
        await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                          "timing": "record_only"}, OPERATOR)
        assert await h.store.read_feature(cutoff) == kept
        await ledger.request("rows.remove", {"lane": LANE, "kind": "request", "detail": "none"}, OPERATOR)
        await ledger.request("rows.set", {"lane": LANE, "kind": "request", "detail": "none",
                                          "timing": "record_only"}, OPERATOR)
        assert await h.store.read_feature(cutoff) > kept
        await ledger.request("rows.remove", {"lane": LANE, "kind": "request", "detail": "none"}, OPERATOR)
        with pytest.raises(ValueError) as refused:
            await ledger.request("rows.remove", {"lane": LANE, "kind": "request", "detail": "none"}, OPERATOR)
        assert str(refused.value).startswith("thread_rows_default")
        with pytest.raises(ValueError) as refused:
            await ledger.request("rows.list", {"lane": "wl-missing"}, OPERATOR)
        assert str(refused.value).startswith("thread_rows_invalid")
        for action in ("rows.list", "rows.remove"):
            with pytest.raises(ValueError) as refused:
                await ledger.request(action, {"lane": OTHER_LANE, "kind": "request", "detail": "none"},
                                     _seat(h, SEAT_B))
            assert str(refused.value).startswith("thread_ledger_unauthorized")

    _run(tmp_path, body, front_desk=True)


def test_timeline_pointer_matches_admission_sent_silent_unavailable_before_and_after_rebuild(tmp_path, monkeypatch):
    import thread_delivery_resolver

    async def body(h):
        ledger, _ = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        results = {"ptr-sent": await ledger.request("request", {"words": "Sent need", "request_id": "ptr-sent"},
                                                    h.peer())}
        with monkeypatch.context() as patch:
            # Every row resolves to nothing while the desk stays bound: the silent case.
            patch.setattr(thread_delivery_resolver, "resolve", lambda *args, **kwargs: iter(()))
            results["ptr-silent"] = await ledger.request("request", {"words": "Quiet need",
                                                                     "request_id": "ptr-silent"}, h.peer())
        monkeypatch.setattr(thread_delivery_resolver, "desk_binding", lambda conn, composite: None)
        await _unassign(h, SENDER)
        results["ptr-alone"] = await ledger.request("request", {"words": "Nobody", "request_id": "ptr-alone"},
                                                    h.peer())
        assert results["ptr-sent"]["deliveries"]
        assert (results["ptr-silent"]["deliveries"], results["ptr-silent"]["reason"]) == ([], "rows_silenced")
        assert (results["ptr-alone"]["deliveries"], results["ptr-alone"]["reason"]) == ([], "desk_unavailable")

        async def pointers():
            return {identity: (await _entry(ledger, h, identity))["pointer"]["decisions"] for identity in results}

        expected = {identity: {"deliveries": result["deliveries"], "reason": result["reason"]}
                    for identity, result in results.items()}
        assert await pointers() == expected
        page = await ledger.request("timeline", {"stream": SENDER, "kind": "request"}, OPERATOR)
        assert {row["subject_id"]: row["pointer"]["decisions"] for row in page["entries"]} == expected
        await ledger.request("rebuild", {}, OPERATOR)
        assert await pointers() == expected

    _run(tmp_path, body, front_desk=True)
