"""Work-lanes projection: frozen fixture parity, counts vs sessions, server read surface (V8, V10, V11)."""
import asyncio
import json
import random
from pathlib import Path

import pytest

from assistant_composite import AssistantComposite
from server import Server
from main import assemble_server
from sessions import Sessions, VerbError
from main import assemble_sessions
from work_lanes_projection import WorkLanesInventory, build_frame, project_lanes

from test_work_lanes import FD, Env, run
from test_assistant_prose_mirror import ASSISTANT

FIXTURE = Path(__file__).resolve().parents[3] / "pentacle-chat-core" / "tests" / "fixtures" / "work-lanes-inventory.json"


def _stored_rows(fixture):
    """Invert the fixture's wire lanes into stored rows + presence (the projection's inputs)."""
    rows, presence = [], {}
    for lane in fixture["list_reply"]["lanes"]:
        # An unqualified active lane presents active/lead_lost; its stored reason is the activation's.
        unreconciled = lane["state"] == "active" and lane["state_reason"] == "lead_lost"
        lead = lane["lead"]
        row = {
            "lane_id": lane["lane_id"], "stream_id": ASSISTANT, "title": lane["title"], "summary": lane["summary"],
            "work_state": "active" if unreconciled else lane["state"],
            "work_state_reason": "fd" if unreconciled else lane["state_reason"],
            "blocker": lane["blocker"], "owner_kind": lane["owner_kind"], "version": lane["version"],
            "updated_at": lane["updated_at"], "first_admitted_at": lane["first_admitted_at"],
            "done_at": lane["done_at"],
            "bound_stream_id": lead["stream_id"] if lead else None,
            "bound_generation": lead["generation"] if lead else None,
            "visible_chat_stream_id": lane["visible_chat"]["stream_id"],
            "visible_chat_generation": lane["visible_chat"]["generation"],
            "_qualifies": bool(lead and lead["qualifies"]),
            "_lead_row": ({"status": lead["status"], "visibility": lead["visibility"]} if lead else None),
            "_chat_kind": lane["visible_chat"]["kind"], "_chat_available": lane["visible_chat"]["available"],
            "_last_update": lane["last_update"],
        }
        rows.append(row)
        if lead and lead["presence"]["online"]:
            card = lead["status_card"]
            presence[lead["stream_id"]] = {
                **lead["presence"],
                "status_card": {"goal": card["goal"], "update": card["update"], "eta_at": card["eta_at"],
                                "eta_set_at": card["eta_set_at"], "updated_at": card["updated_at"],
                                "plan": ([{"text": card["active_step"], "status": "in_progress"}]
                                         if card["active_step"] else [])}}
    return rows, presence


def _offline_card(fixture):
    """Offline leads read their status card from the stored session row."""
    out = {}
    for lane in fixture["list_reply"]["lanes"]:
        lead = lane["lead"]
        if lead and not lead["presence"]["online"]:
            card = lead["status_card"]
            out[lane["lane_id"]] = {"goal": card["goal"], "eta_at": card["eta_at"], "eta_set_at": card["eta_set_at"],
                                    "updated_at": card["updated_at"], "update": card["update"], "plan": []}
    return out


def test_projection_matches_frozen_fixture_v10():
    fixture = json.loads(FIXTURE.read_text())
    rows, presence = _stored_rows(fixture)
    for lane_id, card in _offline_card(fixture).items():
        row = next(r for r in rows if r["lane_id"] == lane_id)
        row["_lead_row"]["status_card"] = card
    now = fixture["inventory_frame"]["generated_at"]
    for snapshot in (fixture["inventory_frame"], fixture["hello_field"]["work_lanes"]):
        for lane in snapshot["lanes"]:
            if lane["state_reason"] == "lead_lost":
                lane["state_reason"] = "fd"
    for seed in range(5):
        shuffled = list(rows)
        random.Random(seed).shuffle(shuffled)
        frame = build_frame([r for r in shuffled if r["work_state"] != "done"], presence, now_iso=now)
        # Additive facts must preserve every shipped v1 field and ordering.
        legacy = {key: frame[key] for key in fixture["inventory_frame"]}
        legacy["lanes"] = [{key: lane[key] for key in old}
                           for lane, old in zip(frame["lanes"], fixture["inventory_frame"]["lanes"])]
        assert legacy == fixture["inventory_frame"]
        assert legacy == fixture["hello_field"]["work_lanes"]
    assert [l["lane_id"] for l in fixture["inventory_frame"]["lanes"]] == fixture["expected"]["order"]
    assert fixture["inventory_frame"]["counts"]["open"] == fixture["expected"]["header_count"]
    listed = project_lanes(rows, presence, now)
    assert [l["lane_id"] for l in listed] == [l["lane_id"] for l in fixture["list_reply"]["lanes"]]
    for lane in fixture["inventory_frame"]["lanes"]:
        assert lane["lead"]["eta_stale"] == fixture["expected"]["eta_stale"][lane["lane_id"]]
        tap = fixture["expected"]["tap"][lane["lane_id"]]
        available = lane["visible_chat"]["available"]
        assert tap["action"] == {"open": "open_chat", "history": "history", "unavailable": "unavailable"}[available]


def test_fixture_update_events_match_store_shape():
    fixture = json.loads(FIXTURE.read_text())
    kinds = {e["event"]["raw"]["lane_update"]["kind"] for e in fixture["lane_update_events"]}
    assert kinds == set(fixture["enums"]["update_kind"])

    async def body(env):
        lid = (await env.adopt(key="stream:shape"))["lane"]["lane_id"]
        out = await env.op("update", {"kind": "milestone", "source_id": "m", "summary": "S",
                                      "grouped_source_ids": ["a"]}, lane=lid, version=1)
        published = next(f["event"] for f in env.broadcasts if f.get("type") == "chat.event")
        sample = fixture["lane_update_events"][-1]["event"]
        assert set(published) - {"daemon_seq"} == set(sample) - {"daemon_seq"}
        assert set(published["raw"]) == set(sample["raw"])
        assert set(published["raw"]["lane_update"]) == set(sample["raw"]["lane_update"])
        assert published["message_id"] == "publication:" + out["update"]["update_id"]
    run(body)


def test_lane_count_is_not_session_count_v11():
    async def body(env):
        lead = await env.seat("count-lead", role="lead", parent_stream_id=FD)
        for i in range(3):
            await env.seat(f"worker-{i}", parent_stream_id=lead[0], visibility="hidden")
        await env.seat("unrelated-1")
        await env.seat("unrelated-2")
        await env.adopt(key="stream:count", lead=lead)
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        frames = []

        async def broadcast(frame):
            frames.append(frame)
        inv = WorkLanesInventory(env.store, sessions, broadcast)
        frame = await inv.current()
        assert frame["counts"] == {"open": 1, "active": 1, "paused": 0, "blocked": 0}
        assert len([s for s in sessions.list_open() if s["stream_id"].startswith("host-a:")]) == 6
        assert await inv.emit_if_changed() is True
        assert await inv.emit_if_changed() is False  # signature dedupe
        assert frames[0]["type"] == "work_lanes.inventory"
    run(body)


def test_presented_paused_before_reconcile_and_server_reads_v4_v8():
    async def body(env):
        lead = await env.seat("hist-lead", role="lead", parent_stream_id=FD, pane_pid="5151")
        lid = (await env.adopt(key="stream:hist", lead=lead,
                               chat={"stream_id": lead[0], "generation": lead[1]}))["lane"]["lane_id"]
        await env.store.append_session_events_lifecycle_cas([
            {"stream_id": lead[0], "event": {"stream_id": lead[0], "provider": "claude", "kind": "ASSIST_TEXT",
                                             "text": "history line", "raw": {}},
             "identity": "h1",
             "lifecycle": await env.store.fetch_open_session_lifecycle(lead[0], pane_pid="5151")}], limit=100)
        await env.store.mark_closed("host-a", "hist-lead", closed_at="2026-10-07T20:00:00Z",
                                    pane_status="pane_dead", close_kind="operator_close")
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.assistant_composite = env.composite
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        frame = await server.work_lanes.current()
        lane = frame["lanes"][0]
        assert (lane["state"], lane["state_reason"]) == ("active", "fd")
        assert lane["visible_chat"]["available"] == "history"
        operator = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        msg = {"stream_id": lead[0], "generation": lead[1], "_auth_context": operator}
        assert sessions.get(lead[0]) is None, sessions.get(lead[0])
        events = await server._on_request_stream_events(msg)
        assert events is not None
        # Scoped clients stay confined to their scope stream.
        with pytest.raises(VerbError):
            await server._on_request_stream_events({"stream_id": lead[0], "generation": lead[1],
                                                    "_auth_context": {"scoped_principal": True,
                                                                      "scope_stream": "host-a:other"}})
        # The lane exception itself admits only the exact operator pointer.
        assert await server._work_lane_history_readable(msg, lead[0], operator) is True
        for auth, generation in (({"token_verified": True, "stream_id": FD}, lead[1]),
                                 ({"operator_authenticated": True, "scoped_principal": True}, lead[1]),
                                 (operator, "other-generation")):
            probe = {"stream_id": lead[0], "generation": generation, "_auth_context": auth}
            assert await server._work_lane_history_readable(probe, lead[0], auth) is False
        listed = await server._on_work_lanes_list({"include_done": True, "_auth_context": operator})
        assert [l["lane_id"] for l in listed["lanes"]] == [lid]
        shown = await server._on_work_lanes_show({"lane_id": lid, "_auth_context": operator})
        assert shown["projection"]["lane_id"] == lid and shown["events"]
        with pytest.raises(VerbError):
            await server._on_work_lanes_list({"_auth_context": {"scoped_principal": True}})
        reply = await server._on_list_sessions({"capabilities": {"work_lanes_v1": True}, "_auth_context": operator})
        assert reply["work_lanes"]["counts"]["open"] == 1
        plain = await server._on_list_sessions({"_auth_context": operator})
        assert "work_lanes" not in plain
    run(body)


def test_unavailable_when_tail_missing_or_generation_changed_v8():
    async def body(env):
        chat = await env.seat("empty-chat")
        lid = (await env.adopt(key="stream:empty", state="paused", lead=False, owner="operator",
                               chat={"stream_id": chat[0], "generation": chat[1]}))["lane"]["lane_id"]
        await env.store.mark_closed("host-a", "empty-chat", closed_at="2026-10-07T20:00:00Z",
                                    pane_status="pane_dead")
        rows = await env.store.work_lane_rows()
        assert rows[0]["_chat_available"] == "unavailable"
        await env.store.open_session("host-a", "empty-chat", provider="claude")  # new generation
        rows = await env.store.work_lane_rows()
        assert rows[0]["lane_id"] == lid and rows[0]["_chat_available"] == "unavailable"
    run(body)

# Full-input presentation: the display slices are deliberately not the oracle.
def _working_lane(count=1, owner="fd", state="paused", reason="fd"):
    return {"lane_id": "wl-test", "work_state": state, "work_state_reason": reason,
            "owner_kind": owner, "version": 1, "bound_stream_id": "host:old",
            "bound_generation": "old", "_qualifies": False, "_lead_row": {"status": "closed"},
            "_members": [{"spec_id": f"spec_demo__item{i}", "status": "in_progress"} for i in range(count)]}


def _working_seat(spec="spec_demo__item0", **overrides):
    return {"stream_id": "host:seat", "status": "open", "role": "lead", "visibility": "hidden",
            "parent_stream_id": "host:parent", "assigned_spec_id": spec, "online": True, "working": True, **overrides}


def _frame(lane, seats):
    return build_frame([lane], {s["stream_id"]: s for s in seats}, now_iso="2026-11-02T00:00:00Z")


def _assert_working(lane):
    assert lane["lead"]["presence"]["working"] is True


@pytest.mark.parametrize("role", ["lead", "nexus", "planner"])
def test_members_working_red_hidden(role):
    frame = _frame(_working_lane(), [_working_seat(role=role)])
    _assert_working(frame["lanes"][0])
    assert frame["counts"]["paused"] == 1


def test_members_working_red_operator_parentless():
    assert _frame(_working_lane(owner="operator"),
                  [_working_seat(role="worker", visibility="default", parent_stream_id=None)])["lanes"][0]["state"] == "paused"


@pytest.mark.parametrize("beyond", ["member", "seat"])
def test_members_working_red_caps_and_surfaces(beyond):
    async def body(env):
        specs = [f"spec_demo__item{i}" for i in range(10 if beyond == "member" else 1)]
        lead = await env.seat("old-lead", role="lead", parent_stream_id=FD)
        lid = (await env.adopt(key="stream:caps", state="paused", lead=lead, members=specs))["lane"]["lane_id"]
        await env.store.mark_closed("host-a", "old-lead", closed_at="2026-11-02T00:00:00Z", pane_status="pane_dead")
        if beyond == "seat":
            for i in range(8):
                await env.seat(f"a{i}", role="lead", visibility="hidden", parent_stream_id=FD,
                               provider="claude", assigned_spec_id=specs[0])
        await env.seat("z-eligible", role="lead", visibility="hidden", parent_stream_id=FD,
                       assigned_spec_id=specs[-1])
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        import time
        from test_work_lanes import seed_lane_work
        await seed_lane_work(env.store, lid, "in_progress")
        generation = sessions.get("host-a:z-eligible")["session_generation"]
        sessions.apply_live("host-a:z-eligible", online=True, working=True, capture_liveness="idle",
                            capture_generation=generation, capture_observed_at=time.time())
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.assistant_composite = env.composite
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        auth = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        inventory = await server.work_lanes.current()
        listed = await server._on_work_lanes_list({"_auth_context": auth})
        shown = await server._on_work_lanes_show({"lane_id": lid, "_auth_context": auth})
        if beyond == "member":
            assert len(inventory["lanes"][0]["members"]) == 8
            assert specs[-1] not in [m["spec_id"] for m in inventory["lanes"][0]["members"]]
        else:
            member = inventory["lanes"][0]["members"][0]
            assert member["seats_total"] == 9 and len(member["seats"]) == 8
            assert member["seats"][0]["stream_id"] == "host-a:z-eligible"
            assert member["seats"][0]["activity"] == "working"
        for projection in (inventory["lanes"][0], listed["lanes"][0], shown["projection"]):
            _assert_working(projection)
    run(body)


def test_members_working_red_last_seat_closes():
    lane = _working_lane()
    seat = _working_seat()
    before = _frame(lane, [seat])
    _assert_working(before["lanes"][0])
    after = _frame(lane, [{**seat, "status": "closed"}])
    assert after["lanes"][0]["state"] == "paused"


def test_members_working_red_signature_flip():
    from work_lanes_projection import frame_signature
    lane, seat = _working_lane(), _working_seat()
    before = _frame(lane, [seat])
    _assert_working(before["lanes"][0])
    after = _frame(lane, [{**seat, "status": "closed"}])
    assert after["lanes"][0]["state"] == "paused"
    assert frame_signature(before) != frame_signature(after)


@pytest.mark.parametrize("seat", [
    _working_seat(role="qa"), _working_seat(provider="composite"),
    _working_seat(status="closed"), _working_seat(assigned_spec_id=""),
    _working_seat(assigned_spec_id=None, spec_ids=["spec_demo__item0", "spec_demo__other"]),
    _working_seat(role="worker", visibility="default"),
])
def test_members_working_control_ineligible(seat):
    assert _frame(_working_lane(), [seat])["lanes"][0]["state"] == "paused"


def test_members_working_control_hidden_operator_and_assignment():
    from store_specs import effective_assignment
    _assert_working(_frame(_working_lane(owner="operator"), [_working_seat()])["lanes"][0])
    assert effective_assignment(_working_seat(assigned_spec_id=None, spec_ids=["spec_demo__item0"])) == "spec_demo__item0"


def test_members_working_control_precedence_and_signature():
    from work_lanes_projection import frame_signature
    seat = _working_seat()
    assert _frame(_working_lane(state="blocked"), [seat])["lanes"][0]["state"] == "blocked"
    assert _frame(_working_lane(state="done"), [seat])["lanes"] == []
    lost = _frame(_working_lane(reason="lead_lost"), [seat])["lanes"][0]
    _assert_working(lost)
    assert frame_signature(_frame(_working_lane(), [{**seat, "last_activity": "a"}])) == frame_signature(
        _frame(_working_lane(), [{**seat, "last_activity": "b"}]))


def test_members_working_red_single_tag_legacy():
    _assert_working(_frame(_working_lane(), [_working_seat(
        assigned_spec_id=None, spec_ids=["spec_demo__item0"])])["lanes"][0])


def test_members_working_control_protected(monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "lead")
    assert _frame(_working_lane(), [_working_seat()])["lanes"][0]["state"] == "paused"


@pytest.mark.parametrize("stored", ["active", "paused"])
@pytest.mark.parametrize("quality,status,working", [
    ("fresh", "completed", False), ("fresh", "deprecated", False),
    ("fresh", "in_progress", True), ("stale", "completed", True),
    ("missing", "missing", True), ("ambiguous", "ambiguous", True),
])
def test_member_owner_precedes_history_but_fresh_terminal_does_not_activate(stored, quality, status, working):
    lane = _working_lane(state=stored)
    lane["_members"][0].update(status=status, observation={"quality": quality},
                              source_changed_at="2026-10-01T00:00:00Z")
    lane["_work_index_available"] = True
    result = _frame(lane, [_working_seat(role="planner")])["lanes"][0]
    _assert_working(result)  # residual terminal/unresolved activity remains observable
    assert result["state"] == stored
    assert result["stale"] is False


def test_parked_lane_wire_keeps_paused_state_and_whole_reason():
    from work_lanes_projection import project_lane
    row = {"lane_id": "parked", "version": 1, "work_state": "paused", "parked_at": "2026-01-02T03:04:05.123Z",
           "parked_reason": "🌱" * 160}
    wire = project_lane(row, None, "2026-01-03T00:00:00Z")
    assert wire["state"] == "paused"
    assert wire["parked"] == {"at": "2026-01-02T03:04:05Z", "reason": "🌱" * 160}
    assert "parked" not in project_lane({**row, "parked_at": None}, None, "2026-01-03T00:00:00Z")


def test_parked_frame_list_and_show_share_projection():
    from work_lanes_projection import project_lane
    async def body(env):
        lane = (await env.adopt(state="paused", owner="operator"))["lane"]
        lid = lane["lane_id"]
        before = (await env.store.get_work_lane(lid))["_projection_row"]["_state_at"]
        await env.op("set_state", {"to": "paused", "parked": True, "reason": "Later"}, lane=lid, version=1)
        rows = await env.store.work_lane_rows()
        shown = await env.store.get_work_lane(lid)
        now = "2030-01-01T00:00:00Z"
        frame = build_frame(rows, {}, now_iso=now)
        listed = project_lanes(rows, {}, now)
        detail = project_lane(shown["_projection_row"], None, now, all_members=True)
        assert frame["counts"] == {"open": 1, "paused": 1, "active": 0, "blocked": 0}
        assert frame["lanes"][0]["parked"] == listed[0]["parked"] == detail["parked"]
        assert detail["state_at"] == before
        assert detail["parked"]["at"] == shown["lane"]["parked_at"][:19] + "Z"
    run(body)


def test_parked_shared_fixture_and_order():
    fixture = json.loads(FIXTURE.read_text())["parked_v1"]
    parked = fixture["row"]
    frame = build_frame([parked], {}, now_iso=fixture["inventory_frame"]["generated_at"])
    assert frame.pop("question_places") is None  # Added later than this shared cell.
    assert frame == fixture["inventory_frame"]
    rows = [{**parked, "lane_id": state, "work_state": state, "_qualifies": True,
             "updated_at": "2026-01-01T00:00:00Z", "parked_at": None} for state in ["paused", "active", "blocked"]]
    rows.append({**parked, "updated_at": "2026-01-02T00:00:00Z"})
    projected = project_lanes(rows, {}, "2026-01-03T00:00:00Z")
    assert [row["lane_id"] for row in projected] == ["blocked", "active", parked["lane_id"], "paused"]


def test_reader_routes_show_and_emission(tmp_path, monkeypatch, caplog):
    from test_store_reader import record_calls, rendezvous, queue_read
    import logging, work_lanes_projection as projection
    import store_host_transfer as transfer
    from store import StoreReadBusy
    monkeypatch.setattr(projection, "BUSY_RETRY_BACKOFF_S", 0.01)
    caplog.set_level(logging.WARNING, logger="work_lanes_projection")
    seen = record_calls(monkeypatch)
    async def body(env):
        lid = (await env.adopt(key="stream:reader", state="paused", owner="operator"))["lane"]["lane_id"]
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.work_lanes = WorkLanesInventory(env.store, sessions, env._broadcast, refresh_min_s=0)
        auth = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        initial = await server._on_work_lanes_show({"lane_id": lid, "_auth_context": auth, "changed_after": ""})
        await server.work_lanes.emit_if_changed()
        assert any("get_work_lane" in name for name in seen[env.store.read_diag])
        assert any("work_lane_snapshot" in name for name in seen[env.store.read_diag])
        guard = transfer.require_active
        checked = []
        monkeypatch.setattr(transfer, "require_active", lambda conn, *actor: (checked.append(actor), guard(conn, *actor))[1])
        token = transfer.actor_context.set((FD, env.gen))
        reads, writes = len(seen[env.store.read_diag]), len(seen[env.store.call_diag])
        try:
            await server._on_work_lanes_show({"lane_id": lid, "_auth_context": auth})
        finally:
            transfer.actor_context.reset(token)
        await env.store.submit(lambda conn: None)  # the writer records a call name after releasing its caller
        # An actor's lane read stays on the reader and checks the actor there.
        assert checked and any("get_work_lane" in name for name in seen[env.store.read_diag][reads:])
        assert not any("get_work_lane" in name for name in seen[env.store.call_diag][writes:])
        await env.store.submit(lambda conn: (conn.execute("UPDATE v2_assistant_composite_lanes SET title='New title' WHERE lane_id=?", (lid,)), conn.commit()))
        entered, release, pause = rendezvous()
        held = asyncio.create_task(env.store.read(lambda conn: pause()))
        waiting = []; resume = asyncio.Event()
        try:
            await asyncio.wait_for(entered.wait(), 10)
            for _ in range(4):
                waiting.append(await queue_read(env.store, lambda conn: None))
            with pytest.raises(VerbError, match="Lane details are busy; retry") as exc:
                await server._on_work_lanes_show({"lane_id": lid, "_auth_context": auth, "changed_after": initial["cursor"]})
            assert exc.value.code == "work_lanes_busy"
            assert exc.value.extra == {"retryable": True, "action_committed": False}
            assert await env.store.get_work_lane(lid) and await server.work_lanes.current()
            with pytest.raises(VerbError, match="Lanes are busy; retry"):
                await server._on_work_lanes_list({"_auth_context": auth})
            count = len(env.broadcasts)
            busy, again, order = asyncio.Event(), asyncio.Event(), []
            emit = server.work_lanes.emit_if_changed
            async def observed_emit():
                try: return await emit()
                except StoreReadBusy:
                    if busy.is_set(): order.append("second"); again.set()
                    else: busy.set()
                    raise
            monkeypatch.setattr(server.work_lanes, "emit_if_changed", observed_emit)
            progress = asyncio.Event()
            async def sentinel():
                await busy.wait()
                order.append("sentinel")
                progress.set()
            witness = asyncio.create_task(sentinel())
            sleeping = asyncio.Event(); real_sleep = asyncio.sleep
            async def gated_sleep(delay):
                sleeping.set()
                await resume.wait()
                await real_sleep(delay)
            monkeypatch.setattr(asyncio, "sleep", gated_sleep)
            waiter = asyncio.create_task(server.work_lanes.refresh_for_close())
            await asyncio.wait_for(progress.wait(), 10); await asyncio.wait_for(sleeping.wait(), 10)
            await asyncio.wait_for(waiter, 10); resume.set()
            await witness
            await asyncio.wait_for(again.wait(), 10)
            assert order == ["sentinel", "second"] and len(env.broadcasts) == count
        finally:
            resume.set()
            release.set()
            await held
            await asyncio.gather(*waiting)
        await asyncio.wait_for(server.work_lanes._task, 10)
        assert len(env.broadcasts) == count + 1
        busy_logs = [r for r in caplog.records if "work lanes refresh" in r.message]
        assert len(busy_logs) >= 2 and all(r.levelno == logging.WARNING and not r.exc_info for r in busy_logs)
        await env.store.submit(lambda c: (c.execute("INSERT INTO v2_host_transfer_retirements VALUES (?,?,?,?)", (FD, env.gen, "fixture", 1.0)), c.execute("UPDATE v2_assistant_composite_lanes SET title='Retired actor' WHERE lane_id=?", (lid,)), c.commit()))
        with pytest.raises(transfer.TransferError): await env.store.submit(lambda c: transfer.require_active(c, FD, env.gen))
        seen[env.store.read_diag].clear()
        count = len(env.broadcasts)
        token = transfer.actor_context.set((FD, env.gen))
        try:
            server.work_lanes.request_emit()
            await server.work_lanes._task
        finally:
            transfer.actor_context.reset(token)
        assert any("work_lane_snapshot" in name for name in seen[env.store.read_diag])
        assert len(env.broadcasts) == count + 1 and env.broadcasts[-1]["type"] == "work_lanes.inventory"
        attempts = []
        async def interrupted_reconcile():
            attempts.append(1)
            if len(attempts) == 1: raise StoreReadBusy("busy")
        monkeypatch.setattr(server.work_lanes, "reconcile_index", interrupted_reconcile)
        server.work_lanes.refresh()
        await asyncio.wait_for(server.work_lanes._task, 10)
        assert len(attempts) == 2
        async def broken_emit(): raise RuntimeError("non-busy fixture")
        monkeypatch.setattr(server.work_lanes, "emit_if_changed", broken_emit)
        server.work_lanes.request_emit()
        await asyncio.wait_for(server.work_lanes._task, 10)
        assert any(r.levelno == logging.ERROR and r.exc_info for r in caplog.records if "work lanes refresh failed" in r.message)
    run(body, path=str(tmp_path / "routing.db"))


def test_reader_front_desk_projection_matches_writer(tmp_path):
    from store_work_lanes import work_lane_rows_conn
    async def body(env):
        lead = await env.seat("reader-fd", role="lead", parent_stream_id=FD)
        await env.adopt(key="stream:reader-fd", state="paused", owner="operator", lead=lead)
        def projected(conn):
            return project_lanes(work_lane_rows_conn(conn), {})[0]["lead"]
        assert (await env.store.submit(projected))["qualifies"] is True
        env.store.lifecycle_front_desk = {"name": env.composite.config.name,
                                          "env_binding": {"stream_id": lead[0], "generation": lead[1]}}
        writer = await env.store.submit(projected)
        reader = await env.store.read(projected)
        assert writer["qualifies"] is False
        assert (reader["qualifies"], reader["eta_stale"]) == (writer["qualifies"], writer["eta_stale"])
    run(body, path=str(tmp_path / "parity.db"))


def test_conditional_show_after_pure_member_reorder():
    async def body(env):
        members = ["spec_demo__first", "spec_demo__second"]
        lane = (await env.adopt(key="stream:delta-reorder", members=members))["lane"]
        lid = lane["lane_id"]
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        auth = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        msg = {"lane_id": lid, "_auth_context": auth}
        await server.work_lanes.emit_if_changed()
        before = await server._on_work_lanes_show({**msg, "changed_after": ""})
        changed = await env.op("set_members", {"members": list(reversed(members))},
                               lane=lid, version=lane["version"])
        assert changed["lane"]["version"] == lane["version"] + 1
        await server.work_lanes.emit_if_changed()
        full = await server._on_work_lanes_show(msg)
        assert full["detail_revision"] == before["detail_revision"]
        delta = await server._on_work_lanes_show({**msg, "changed_after": before["cursor"],
                                                  "events_after": before["events"][-1]["event_id"]})
        assert delta["type"] == "work_lanes.show.delta"
        assert delta["base_cursor"] == before["cursor"]
        assert delta["members"] == []
        assert delta["explicit_member_positions"] == full["explicit_member_positions"]
        assert delta["events"] == full["events"][len(before["events"]):]
    run(body)


def test_conditional_show_equivalence_and_shared_fixture(tmp_path):
    import os
    import shutil
    from ledger import Ledger
    from _shared.work_goals import goal_id
    from test_work_lane_goals import write_goal, write_item, scanner, reconcile
    from work_lanes_projection import detail_member_keys
    from test_report_disposition_context import payload

    async def body(env):
        root = tmp_path / "memory"
        legacy = ["spec_demo__x", "spec_demo__y"]
        lane = (await env.adopt(key="stream:delta-equivalence", members=legacy))["lane"]
        lid = lane["lane_id"]
        write_goal(root, lid)
        item = write_item(root, "a")
        write_item(root, "b")
        source = scanner(root)
        await reconcile(env.store, source)
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        auth = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        base = {"lane_id": lid, "_auth_context": auth}
        goals = [None, goal_id("epic_fixture")]
        fixture = {"detail_member_keys": sorted(detail_member_keys()), "steps": []}
        states, cursors, last_events = {}, {}, {}

        async def pages(goal):
            request = {**base, "goal_id": goal, "members_limit": 2}
            pages = []
            while True:
                page = await server._on_work_lanes_show(request)
                pages.append(page)
                if page["members_next"] is None:
                    return pages
                request = {**request, "members_after": page["members_next"]}

        def joined(pages):
            first = pages[0]
            return {"lane": {**{k: v for k, v in first["lane"].items() if k != "members"},
                             "members": [i for p in pages for i in p["lane"]["members"]]},
                    "projection": {**{k: v for k, v in first["projection"].items()
                                       if k not in {"members", "members_total", "members_next"}},
                                   "members": [m for p in pages for m in p["projection"]["members"]]},
                    "members": [m for p in pages for m in p["members"]],
                    "explicit_member_positions": {k: v for p in pages for k, v in p["explicit_member_positions"].items()},
                    **{k: first[k] for k in ("updates", "work_index", "events", "events_total", "detail_revision")}}

        def apply(previous, delta):
            rows = {m["spec_id"]: m for m in previous["members"]}
            rows.update({m["spec_id"]: m for m in delta["members"]})
            members = [{**rows[i], **delta["live"][i]} for i in delta["member_ids"]]
            return {"lane": {**delta["lane"], "members": delta["member_ids"]},
                    "projection": {**delta["projection"], "members": [
                        {k: v for k, v in m.items() if k not in detail_member_keys()} for m in members]},
                    "members": members, "explicit_member_positions": delta["explicit_member_positions"],
                    "events": (previous["events"] + delta["events"])[-100:],
                    **{k: delta[k] for k in ("updates", "work_index", "events_total", "detail_revision")}}

        async def capture(label):
            for goal in goals:
                full_pages = await pages(goal)
                full = joined(full_pages)
                request = {"changed_after": cursors.get(goal, ""), "goal_id": goal,
                           "events_after": last_events.get(goal), "members_limit": 2,
                           "request_id": f"{label}-{'goal' if goal else 'all'}"}
                reply = await server._on_work_lanes_show({**base, **request})
                reply["request_id"] = request["request_id"]  # dispatcher correlation
                if goal in states:
                    assert reply["type"] == "work_lanes.show.delta"
                    assert reply["base_cursor"] == cursors[goal]
                    assert apply(states[goal], reply) == full
                else:
                    assert reply["type"] == "work_lanes.show.ok"
                fixture["steps"].append({"step": label, "request": request, "reply": reply, "full_ok_pages": full_pages})
                states[goal], cursors[goal] = full, reply["cursor"]
                last_events[goal] = full["events"][-1]["event_id"] if full["events"] else None

        await capture("initial")
        (item / "summary.md").write_text((item / "summary.md").read_text() + "\n**Next:** A changed member.\n")
        await reconcile(env.store, source)
        await capture("member-edit")
        destination = root / "work" / "in_progress" / "demo__a"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item), str(destination))
        await reconcile(env.store, source)
        await capture("status-change")
        old_revision = states[None]["detail_revision"]
        await sessions.open("host-a", "delta-reporter", provider="shell", role="worker", no_watch=True,
                            parent_stream_id=FD, assigned_spec_id="spec_demo__a", spec_ids=["spec_demo__a"])
        await sessions.refresh()
        await capture("seat-change")
        assert states[None]["detail_revision"] == old_revision
        assert fixture["steps"][-2]["reply"]["members"]
        routing = await Ledger(env.store, sessions=sessions)._report_routing_snapshot("host-a:delta-reporter")
        report = {**payload("delta-report", qa_verdict="accept"), "from_stream_id": "host-a:delta-reporter",
                  "to_stream_id": FD}
        await env.store.put_report(report, routing_snapshot=routing, announce=False)
        await capture("report")
        version = (await env.store.get_work_lane(lid))["lane"]["version"]
        await env.op("set_members", {"members": ["spec_demo__y", "spec_demo__x", "spec_demo__a", "spec_demo__b"]},
                     lane=lid, version=version)
        await capture("reorder")
        version = (await env.store.get_work_lane(lid))["lane"]["version"]
        await env.op("set_members", {"members": ["spec_demo__y", "spec_demo__x", "spec_demo__z", "spec_demo__a", "spec_demo__b"]},
                     lane=lid, version=version)
        await capture("add")
        version = (await env.store.get_work_lane(lid))["lane"]["version"]
        await env.op("set_members", {"members": ["spec_demo__y", "spec_demo__z", "spec_demo__a", "spec_demo__b"]},
                     lane=lid, version=version)
        await capture("remove")
        version = (await env.store.get_work_lane(lid))["lane"]["version"]
        await env.op("update", {"kind": "milestone", "source_id": "delta-event", "summary": "A new event"},
                     lane=lid, version=version)
        await capture("new-event")
        assert fixture["detail_member_keys"] == sorted(detail_member_keys())
        evidence = os.environ.get("PENTACLE_GATE_EVIDENCE_DIR")
        if evidence:
            (Path(evidence) / "delta-frames.json").write_text(json.dumps(fixture, indent=2, sort_keys=True) + "\n")
    run(body)


def test_conditional_show_fallbacks_and_validation(monkeypatch):
    import server as server_module
    async def body(env):
        lane = (await env.adopt(key="stream:delta-fallback", members=["spec_demo__a", "spec_demo__b"]))["lane"]
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        msg = {"lane_id": lane["lane_id"], "_auth_context": {"operator_authenticated": True,
                                                               "operator_principal": "operator:fixture"}}
        old = await server._on_work_lanes_show(msg)
        assert "cursor" not in old
        initial = await server._on_work_lanes_show({**msg, "changed_after": ""})
        assert {k: v for k, v in initial.items() if k != "cursor"} == old
        assert (await server._on_work_lanes_show({**msg, "changed_after": "f" * 64}))["type"] == "work_lanes.show.ok"
        paged = await server._on_work_lanes_show({**msg, "changed_after": initial["cursor"],
                                                   "members_after": "spec_demo__a"})
        assert paged["type"] == "work_lanes.show.ok" and paged["members"][0]["spec_id"] == "spec_demo__b"
        again = await server._on_work_lanes_show({**msg, "changed_after": initial["cursor"]})
        assert again["type"] == "work_lanes.show.delta" and again["members"] == []
        assert (await server._on_work_lanes_show({**msg, "changed_after": initial["cursor"],
                                                   "events_after": "unknown"}))["type"] == "work_lanes.show.ok"
        monkeypatch.setattr(server_module, "WS_MAX_SIZE", 1)
        assert (await server._on_work_lanes_show({**msg, "changed_after": initial["cursor"]}))["type"] == "work_lanes.show.ok"
        assert await server._on_work_lanes_show({**msg, "changed_after": initial["cursor"],
                                                 "events_after": initial["events"][-1]["event_id"]}) == initial
        for invalid in ({"changed_after": "bad"}, {"changed_after": 5}, {"events_after": ""}, {"events_after": 5}):
            with pytest.raises(VerbError):
                await server._on_work_lanes_show({**msg, **invalid})
        monkeypatch.undo()
        for i in range(9):
            version = (await env.store.get_work_lane(lane["lane_id"]))["lane"]["version"]
            await env.op("set_text", {"title": f"Changed {i}"}, lane=lane["lane_id"], version=version)
            await server._on_work_lanes_show({**msg, "changed_after": ""})
        assert (await server._on_work_lanes_show({**msg, "changed_after": initial["cursor"]}))["type"] == "work_lanes.show.ok"
        restarted = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        restarted.work_lanes = WorkLanesInventory(env.store, sessions, restarted.broadcast)
        assert (await restarted._on_work_lanes_show({**msg, "changed_after": initial["cursor"]}))["type"] == "work_lanes.show.ok"
    run(body)


def test_removed_lane_history_is_purged():
    async def body(env):
        lanes = [(await env.adopt(key=f"stream:delta-purge-{i}", members=[f"spec_demo__purge{i}"]))["lane"]["lane_id"]
                 for i in range(2)]
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        auth = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
        for lane_id in lanes:
            await server._on_work_lanes_show({"lane_id": lane_id, "changed_after": "", "_auth_context": auth})
        assert set(server._lane_detail_history) == set(lanes)

        def remove(conn):
            conn.execute("DELETE FROM v2_assistant_composite_lanes WHERE lane_id=?", (lanes[0],))
            conn.commit()
        await env.store.submit(remove)
        with pytest.raises(VerbError):
            await server._on_work_lanes_show({"lane_id": lanes[0], "changed_after": "", "_auth_context": auth})
        assert set(server._lane_detail_history) == {lanes[1]}
    run(body)


def test_conditional_show_350_member_size_sample():
    import os
    async def body(env):
        members = [f"spec_demo__item{i:03}" for i in range(350)]
        lane = (await env.adopt(key="stream:delta-size", members=members))["lane"]
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        msg = {"lane_id": lane["lane_id"], "_auth_context": {"operator_authenticated": True,
                                                               "operator_principal": "operator:fixture"}}
        initial = await server._on_work_lanes_show({**msg, "changed_after": ""})
        await sessions.open("host-a", "delta-size-worker", provider="shell", role="worker", no_watch=True,
                            parent_stream_id=FD, assigned_spec_id=members[-1], spec_ids=[members[-1]])
        await sessions.refresh()
        delta = await server._on_work_lanes_show({**msg, "changed_after": initial["cursor"]})
        assert delta["type"] == "work_lanes.show.delta" and len(delta["member_ids"]) == 350
        assert [m["spec_id"] for m in delta["members"]] == [members[-1]]
        request, pages = msg, []
        while True:
            page = await server._on_work_lanes_show(request)
            pages.append(page)
            if page["members_next"] is None:
                break
            request = {**msg, "members_after": page["members_next"]}
        assert len(pages) == 11
        sample = {"members": 350, "pages": 11, "delta_bytes": len(json.dumps(delta).encode()),
                  "full_pages_bytes": sum(len(json.dumps(p).encode()) for p in pages), "delta": delta}
        assert sample["delta_bytes"] < sample["full_pages_bytes"]
        if os.environ.get("PENTACLE_GATE_EVIDENCE_DIR"):
            (Path(os.environ["PENTACLE_GATE_EVIDENCE_DIR"]) / "size-sample.json").write_text(json.dumps(sample, indent=2) + "\n")
    run(body)


def test_conditional_show_ignores_scan_clock(tmp_path):
    import os
    import time
    from test_work_lane_goals import write_goal, write_item, scanner

    async def body(env):
        root = tmp_path / "memory"
        lane = (await env.adopt(key="stream:delta-clock", members=["spec_demo__x"]))["lane"]
        write_goal(root, lane["lane_id"])
        items = [write_item(root, name) for name in ("a", "b", "c")]
        source = scanner(root)
        clock = [time.time()]

        async def scan():  # The scan clock is the time seam; each pass is 10 minutes later.
            clock[0] += 600
            await env.store.reconcile_work_observations(source.scan_work_observations(now=clock[0]),
                                                        settle_s=0, sweep=True)
        await scan()
        sessions = assemble_sessions(env.store, tmux=None, local_host="host-a")
        await sessions.refresh()
        server = assemble_server(store=env.store, sessions=sessions, comms=None, local_host="host-a")
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        msg = {"lane_id": lane["lane_id"], "_auth_context": {"operator_authenticated": True,
                                                               "operator_principal": "operator:fixture"}}
        first = await server._on_work_lanes_show({**msg, "changed_after": ""})
        old = await server._on_work_lanes_show(msg)
        assert json.dumps(old) == json.dumps({k: v for k, v in first.items() if k != "cursor"})
        rows = {member["spec_id"]: member for member in first["members"]}
        await scan()
        delta = await server._on_work_lanes_show({**msg, "changed_after": first["cursor"]})
        assert delta["type"] == "work_lanes.show.delta" and delta["base_cursor"] == first["cursor"]
        assert delta["detail_revision"] == first["detail_revision"] and delta["cursor"] != first["cursor"]
        assert delta["member_ids"] == sorted(rows)
        drift = sorted({key for m in delta["members"] for key, value in m.items() if rows[m["spec_id"]].get(key) != value})
        assert delta["members"] == [], drift
        for item in items[:2]:
            (item / "summary.md").write_text((item / "summary.md").read_text() + "\n**Next:** A changed member.\n")
        await scan()
        changed = await server._on_work_lanes_show({**msg, "changed_after": delta["cursor"]})
        assert [m["spec_id"] for m in changed["members"]] == ["spec_demo__a", "spec_demo__b"]
        if os.environ.get("PENTACLE_GATE_EVIDENCE_DIR"):
            sizes = {name: len(json.dumps(reply).encode()) for name, reply in
                     (("unchanged_delta", delta), ("two_changed_delta", changed))}
            (Path(os.environ["PENTACLE_GATE_EVIDENCE_DIR"]) / "b14-sizes.json").write_text(json.dumps(sizes) + "\n")
    run(body)


def test_projects_v1_fixture_projection():
    fixture = json.loads(FIXTURE.read_text())
    rows, presence = _stored_rows(fixture)
    contract = fixture['projects_v1']
    for row in rows:
        row['_projects'] = contract['projects']
        if row['lane_id'] in contract['lane_projects']:
            row['project_id'] = contract['lane_projects'][row['lane_id']]
    frame = build_frame(rows, presence, now_iso=fixture['inventory_frame']['generated_at'])
    assert frame['projects'] == contract['projects']
    assert {lane['lane_id']: lane['project_id'] for lane in frame['lanes'] if lane.get('project_id')} == contract['lane_projects']
    assert not next(lane for lane in frame['lanes'] if lane['lane_id'] == contract['ungrouped_lane_id']).get('project_id')
