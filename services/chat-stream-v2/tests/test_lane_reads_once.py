"""Lane reads decode each item once per pass, group membership once and show a bounded event tail.

The oracles are the earlier functions, copied: random changes from fixed seeds
must give the same answers, field by field and in the same order.
"""
from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest

import store_work_index
import store_work_lanes
import work_item_tracking
import work_unattended
from _shared.work_goals import detail_revision, goal_id
from _shared.work_observations import unresolved_member
from store_work_index import effective_member_ids, member_ids
from store_work_lanes import work_lane_rows_conn
from test_store_latency_round3 import _CountingJson
from test_work_lane_episodes import NOW, OLD, member, seed_observations
from test_work_lanes import run

LANES, GOALS, ITEMS = 4, 6, 40
LATER = "2030-01-01T00:00:00Z"
STATUSES = ("backlog", "ready", "analysis", "in_progress", "blocked", "needs_qa", "completed", "deprecated")


def _oracle_ids(conn):
    state = store_work_index._state_conn(conn)
    lanes = [dict(row) for row in conn.execute(
        "SELECT lane_id,members_json FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL")]
    known_lanes = {lane["lane_id"] for lane in lanes}
    scoped, assigned = {}, {}
    for identity, record in state.get("goal_observations", {}).items():
        if (record.get("facts") or {}).get("lane_id") in known_lanes:
            scoped[identity] = record
    if scoped:
        for identity, epic in conn.execute(
                "SELECT spec_id,json_extract(record_json,'$.last_good._epic') FROM v2_work_item_observations "
                "WHERE json_type(record_json,'$.last_good._epic')='text'"):
            if epic in scoped:
                assigned[identity] = scoped[epic]["facts"]["lane_id"]
    membership = {}
    for lane in lanes:
        identity = lane["lane_id"]
        legacy_order = [spec for spec in member_ids(lane) if spec not in assigned or assigned[spec] == identity]
        derived = sorted(spec for spec, target in assigned.items() if target == identity)
        membership[identity] = list(dict.fromkeys([*legacy_order, *derived]))
    return {"state": state, "goals": scoped, "assigned": assigned, "membership": membership}


def _oracle_enrich_goals(conn, lane, snapshot=None):
    lane_id = lane["lane_id"]
    goals = {identity: record for identity, record in snapshot["goals"].items()
             if record["facts"]["lane_id"] == lane_id}
    members = []
    for identity in effective_member_ids(conn, lane, snapshot):
        record = snapshot["records"].get(identity) or {}
        item = snapshot["members"].get(identity) or unresolved_member(identity)
        observation = item.get("observation") or {}
        enriched = next((m for m in lane.get("_members", []) if m["spec_id"] == identity), {})
        wait, event = enriched.get("_wait"), enriched.get("_latest_event") or {}
        members.append((identity, (record.get("last_good") or {}).get("_epic"), item.get("goal_id"),
                        record.get("source_hash"), observation.get("quality"), observation.get("error"),
                        item.get("checkpoint_revision"), item.get("checkpoint_policy_revision"),
                        (event.get("kind"), event.get("at"), enriched.get("_latest_report_id")))
                       + (((wait["until_at"], wait["reason"], wait["ended_at"]),) if wait else ()))
    lane["_goals"] = goals
    lane["_detail_revision"] = detail_revision(
        members, [(identity, record.get("source_hash"), record["quality"], record.get("error"))
                  for identity, record in goals.items()], snapshot["state"])


def _oracle_lifecycle_rows(conn, external_config=None):
    """The earlier read: every product lane, the done ones too."""
    snapshot = _oracle_ids(conn)
    lanes = [dict(row) for row in conn.execute(
        "SELECT * FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL")]
    named = [identity for lane in lanes for identity in effective_member_ids(conn, lane, snapshot)]
    snapshot = store_work_index.effective_membership_conn(conn, spec_ids=named, snapshot=snapshot)
    external, known = store_work_lanes._activity_packets_conn(conn, external_config)
    for lane in lanes:
        lane.pop("hue_open_order", None)
        lane["_members"] = store_work_index.members_conn(conn, lane, snapshot)
        lane["_external_packets"], lane["_activity_external_known"] = external, known
        store_work_lanes.enrich_latest_reports_conn(conn, lane["_members"])
        _oracle_enrich_goals(conn, lane, snapshot)
        lane["_work_index_available"] = bool(snapshot["state"]["available"])
    return lanes


def _oracle_event_facts(conn, lane_id):
    state = conn.execute(
        "SELECT created_at FROM v2_work_lane_events WHERE lane_id=? AND next_state IS NOT NULL "
        "AND prior_state IS NOT next_state ORDER BY created_at DESC, rowid DESC LIMIT 1", (lane_id,)).fetchone()
    last = conn.execute(
        "SELECT update_id,update_kind,publication_event_id,created_at FROM v2_work_lane_events "
        "WHERE lane_id=? AND update_id IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT 1", (lane_id,)).fetchone()
    updates = [tuple(row) for row in conn.execute(
        "SELECT update_id,update_kind,publication_event_id,created_at,source_id FROM v2_work_lane_events "
        "WHERE lane_id=? AND update_kind IS NOT NULL ORDER BY created_at, rowid", (lane_id,))]
    return (state[0][:19] + "Z" if state else None,
            dict(zip(("update_id", "kind", "event_id", "ts"), last)) if last else None, updates)


def _record(r, spec_id):
    status, quality = r.choice(STATUSES), r.choice(("fresh", "fresh", "fresh", "stale", "missing"))
    item = {**member(status, quality), "spec_id": spec_id, "title": f"Item {r.randrange(9)}",
            "next_action_text": r.choice((None, "Inspect.", "When ready, Fixture Lead will check"))}
    last_good = {"status": status, **({"_epic": f"epic_g{r.randrange(GOALS + 1)}"} if r.random() < .7 else {})}
    return {"member": item, "last_good": r.choice((last_good, last_good, None)), "source_hash": str(r.randrange(99)),
            "path": f"/fixture/{spec_id}", "progress_at": r.choice((None, OLD, NOW))}


def _change(conn, r, lanes):
    """One random change to one input of the lane reads."""
    spec = f"spec_demo__n{r.randrange(ITEMS):02}"
    kind = r.randrange(9)
    if kind <= 1:
        conn.execute("INSERT OR REPLACE INTO v2_work_item_observations VALUES (?,?)",
                     (spec, json.dumps(_record(r, spec))))
    elif kind == 2:
        conn.execute("DELETE FROM v2_work_item_observations WHERE spec_id=?", (spec,))
    elif kind == 3:
        conn.execute("UPDATE v2_assistant_composite_lanes SET members_json=? WHERE lane_id=?", (json.dumps(
            [f"spec_demo__n{r.randrange(ITEMS + 3):02}" for _ in range(r.randrange(9))]), r.choice(lanes)))
    elif kind == 4:
        state = store_work_index._state_conn(conn)
        state.update(available=r.random() < .9, snapshot_at=r.choice((OLD, NOW)), goal_observations={
            f"epic_g{i}": {"facts": {"epic_id": f"epic_g{i}", "title": "Goal", "lane_id": r.choice([*lanes, None]), "rank": i},
                           "quality": r.choice(("fresh", "stale")), "source_hash": str(r.randrange(9))}
            for i in r.sample(range(GOALS), r.randrange(1, GOALS + 1))})
        conn.execute("INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)", (json.dumps(state),))
    elif kind == 5:
        conn.execute("UPDATE sessions SET assigned_spec_id=?,pane_status=? WHERE session_name=?",
                     (r.choice((None, spec)), r.choice(("pane_alive", "pane_dead")), f"seat{r.randrange(3)}"))
    elif kind == 6:
        conn.execute("INSERT OR REPLACE INTO v2_work_item_latest_report VALUES (?,?,?,?)",
                     (spec, r.choice(("review_passed", "reported_done")), OLD, f"report-{r.randrange(99)}"))
    elif kind == 8:
        conn.execute("UPDATE v2_assistant_composite_lanes SET work_state=? WHERE lane_id=?",
                     (r.choice(("paused", "blocked", "done")), r.choice(lanes)))
    else:
        conn.execute("INSERT OR REPLACE INTO v2_work_item_deferrals(spec_id,until_at,deferred_by,reason) "
                     "VALUES (?,?,'the operator','Fixture.')", (spec, r.choice((OLD, "2026-02-01T00:00:00Z"))))


def _collected(conn, snapshot=None, decoded=None):
    rows = work_lane_rows_conn(conn, include_done=True, activity_inputs=True, ids_snapshot=snapshot, decoded=decoded)
    causes, uncertain, available = work_item_tracking.collect(
        conn, rows, NOW, question_specs=frozenset(), snapshot=snapshot, decoded=decoded)
    return ({spec: value for spec, value in causes.items() if value},
            {spec: value for spec, value in uncertain.items() if value}, available)


async def _fixture_lanes(env):
    lanes = [(await env.adopt(key=f"request:n{i}", state="paused", owner="operator"))["lane"]["lane_id"]
             for i in range(LANES)]
    for i in range(3):
        await env.seat(f"seat{i}", role="lead")
    return lanes


@pytest.mark.parametrize("seed", range(6))
def test_random_changes_give_the_same_answers_as_the_earlier_reads(seed):
    async def body(env):
        lanes = await _fixture_lanes(env)
        r = random.Random(seed)
        specs = [f"spec_demo__n{i:02}" for i in range(ITEMS)]
        await env.store.submit(lambda conn: (conn.executemany(
            "INSERT INTO v2_work_item_observations VALUES (?,?)",
            [(spec, json.dumps(_record(r, spec))) for spec in specs]), conn.commit()))

        def step(conn):
            conn.execute("BEGIN IMMEDIATE")
            for _ in range(r.randrange(1, 6)):
                _change(conn, r, lanes)
            conn.commit()
            reads = (lambda: work_lane_rows_conn(conn, include_done=True, attendance_inputs=True),
                     lambda: work_lane_rows_conn(conn, include_done=True, lane_id=r_lane, attendance_inputs=True))
            r_lane = r.choice(lanes)
            assert (json.dumps(store_work_lanes._lifecycle_lane_rows_conn(conn)) == json.dumps(
                [lane for lane in _oracle_lifecycle_rows(conn) if lane["work_state"] != "done"]))
            new = [read() for read in reads]
            kept = store_work_lanes.effective_membership_ids_conn, store_work_lanes.enrich_goals_conn
            store_work_lanes.effective_membership_ids_conn = _oracle_ids
            store_work_lanes.enrich_goals_conn = _oracle_enrich_goals
            try:
                old = [read() for read in reads]
            finally:
                store_work_lanes.effective_membership_ids_conn, store_work_lanes.enrich_goals_conn = kept
            # Text, not dicts: the order of members, goals and fields counts too.
            assert [json.dumps(value) for value in new] == [json.dumps(value) for value in old]
            snapshot = store_work_lanes.effective_membership_ids_conn(conn)
            shared = _collected(conn, snapshot, {})
            assert shared == _collected(conn)
            return bool(shared[0]), bool(shared[1])
        seen = [await env.store.submit(step) for _ in range(40)]
        assert any(causes for causes, _ in seen) and any(uncertain for _, uncertain in seen)
    run(body)


def _count_decodes(monkeypatch):
    counting = _CountingJson()
    for module in (store_work_index, work_unattended, work_item_tracking):
        monkeypatch.setattr(module, "json", counting)
    return counting


def test_the_episode_pass_decodes_each_item_once(monkeypatch):
    monkeypatch.setenv("PENTACLE_ITEM_TRACKING_RELEASE", "1")

    async def body(env):
        named = [f"spec_demo__n{i:02}" for i in range(12)]
        await env.adopt(key="request:named", state="paused", owner="operator", members=named)
        items = [{**member("in_progress"), "spec_id": spec} for spec in [*named, *(f"spec_demo__u{i:02}" for i in range(9))]]
        await seed_observations(env.store, items)
        await env.store.reconcile_work_lane_episodes(None, now_iso=LATER)  # also starts item tracking
        for changed in (False, True):
            if changed:  # A changed item is read again by the next pass: nothing is kept between passes.
                items[0]["title"] = "Changed"
                await seed_observations(env.store, items)
            counting = _count_decodes(monkeypatch)
            await env.store.reconcile_work_lane_episodes(None, now_iso=LATER)
            assert counting.record_parses == len(items)
    run(body)


def test_lifecycle_decisions_match_with_a_lane_that_finishes_and_one_that_reopens(tmp_path, monkeypatch):
    from test_work_lane_completion import build_lane, reconcile, scanner, write_item

    async def body(env):
        root = tmp_path / "memory"
        env.store.lane_presence_reader = lambda: []
        finishing = await build_lane(env, root, key="stream:finishing", goal="f", items=[("f1", "completed")])
        working = await build_lane(env, root, key="stream:working", goal="w", items=[("w1", "in_progress")])

        def decisions(conn):
            conn.execute("BEGIN")
            try:
                activity = store_work_lanes._LaneActivitySnapshot(conn, lambda: [])
                new, old = [{lane["lane_id"]: change for lane in rows
                             if (change := store_work_lanes._lifecycle_change(lane, activity))}
                            for rows in (store_work_lanes._lifecycle_lane_rows_conn(conn), _oracle_lifecycle_rows(conn))]
            finally:
                conn.rollback()
            assert new == old
            return new

        async def state(lane):
            return (await env.store.get_work_lane(lane["lane_id"]))["lane"]

        async def step(expected):
            assert await env.store.submit(decisions) == expected
            result = await env.store.reconcile_lane_lifecycle()
            assert result["completed"] == [lane for lane, change in expected.items() if change == "complete"]
        await step({finishing["lane_id"]: "complete"})
        done = await state(finishing)
        assert done["work_state"] == "done"

        def open_episodes(conn):
            return [tuple(row) for row in conn.execute(
                "SELECT lane_id,kind FROM v2_work_lane_episodes WHERE cleared_at IS NULL AND kind='completed'")]
        assert await env.store.submit(open_episodes) == [(finishing["lane_id"], "completed")]
        await step({})  # done: nothing to decide, and its open episode stays for the episode pass
        assert await env.store.submit(open_episodes) == [(finishing["lane_id"], "completed")]
        await env.store.reconcile_work_lane_episodes(None, now_iso=NOW)
        assert await env.store.submit(open_episodes) == []
        assert (await state(finishing))["version"] == done["version"]
        # New work arrives and the lane is reopened: the next pass reads its items again.
        write_item(root, "f2", status="in_progress", epic="epic_f")
        await reconcile(env.store, scanner(root))
        await step({})
        reopened = (await env.op("set_state", {"to": "paused", "reason": "New work", "next_action": "Continue"},
                                 lane=finishing["lane_id"], version=done["version"]))["lane"]
        await step({})
        write_item(root, "f3", status="completed", epic="epic_f")
        import shutil
        shutil.rmtree(root / "work" / "in_progress" / "demo__f2")
        write_item(root, "f2", status="completed", epic="epic_f")
        await reconcile(env.store, scanner(root))
        assert (await state(finishing))["version"] == reopened["version"]
        await step({finishing["lane_id"]: "complete"})
        assert (await state(finishing))["work_state"] == "done" and (await state(working))["work_state"] == "paused"
        # A done lane's items are not decoded by the pass.
        counting = _count_decodes(monkeypatch)
        await env.store.reconcile_lane_lifecycle()
        assert counting.record_parses == 1
    run(body, str(tmp_path / "lifecycle.db"))


@pytest.mark.parametrize("seed", range(4))
def test_last_state_and_last_update_leave_out_item_changes_through_the_index(seed):
    async def body(env):
        lane = (await env.adopt(key="request:facts", state="paused", owner="operator"))["lane"]["lane_id"]
        r = random.Random(seed)

        def step(conn):
            for _ in range(r.randrange(1, 12)):
                key, stamp = f"fact:{r.getrandbits(60)}", f"2030-01-01T00:00:{r.randrange(20):02}.000Z"
                operation = r.choice(("item_change", "item_change", "item_change", "set_state", "update", "set_text", "adopt"))
                prior = r.choice(("active", "paused", None))
                following = prior if operation == "item_change" else r.choice(("active", "paused", "blocked", None))
                update = key if operation == "update" else None
                conn.execute(
                    "INSERT INTO v2_work_lane_events(event_id,lane_id,stream_id,operation,source_id,prior_state,next_state,"
                    "payload_json,payload_digest,update_kind,update_id,created_at) VALUES (?,?,'fixture:assistant',?,?,?,?,'{}','d',?,?,?)",
                    (key, lane, operation, key, prior, following, update and "milestone", update, stamp))
            conn.commit()
            statements = []
            conn.set_trace_callback(statements.append)
            row, = work_lane_rows_conn(conn, include_done=True, lane_id=lane)
            conn.set_trace_callback(None)
            state, last, updates = _oracle_event_facts(conn, lane)
            assert (row["_state_at"], row["_last_update"]) == (state, last)
            lookups = [sql for sql in statements if "LIMIT 1" in sql and "v2_work_lane_events" in sql]
            assert len(lookups) == 2
            for sql in lookups:
                plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
                assert plan.count("idx_v2_work_lane_events_trail") == 2, plan
            return updates
        for _ in range(25):
            updates = await env.store.submit(step)
            shown = await env.store.get_work_lane(lane)
            assert [tuple(update[key] for key in ("update_id", "kind", "event_id", "ts", "source_id"))
                    for update in shown["updates"]] == updates
    run(body)


EVENTS = 260


async def _long_lane(env):
    lane = (await env.adopt(key="request:long", state="paused", owner="operator"))["lane"]["lane_id"]

    def write(conn):
        conn.executemany(
            "INSERT INTO v2_work_lane_events(event_id,lane_id,stream_id,operation,source_id,payload_json,payload_digest,"
            "created_at) VALUES (?,?,'fixture:assistant','item_change',?,?,'d',?)",
            # Equal times inside a second, so the row number decides the order.
            [(f"item:{i:05}", lane, f"src-{i}", json.dumps({"spec_id": "spec_fixture", "n": i}),
              f"2030-01-01T00:{i // 180:02}:{i // 3 % 60:02}.000Z") for i in range(EVENTS)])
        conn.commit()
    await env.store.submit(write)
    return lane


def test_the_tail_read_is_the_end_of_the_whole_history_with_an_exact_count(monkeypatch):
    async def body(env):
        lane = await _long_lane(env)
        full = await env.store.get_work_lane(lane)
        total = full["events_total"]
        assert len(full["events"]) == total > EVENTS
        for after, size in ((None, 100), ("unknown", 100), ("item:00250", 100), ("item:00020", EVENTS - 20)):
            decoded, out = [], store_work_lanes._event_out
            monkeypatch.setattr(store_work_lanes, "_event_out", lambda row: decoded.append(1) or out(row))
            read = await env.store.get_work_lane(lane, events_after=after, events_tail=True)
            monkeypatch.setattr(store_work_lanes, "_event_out", out)
            assert len(decoded) == size, "only the events of the answer are decoded"
            assert read == {**full, "events": full["events"][-size:]}
    run(body)


def test_show_replies_are_the_same_as_from_the_whole_history(monkeypatch):
    import work_lanes_projection
    from server import Server
    monkeypatch.setattr(work_lanes_projection, "_iso_now", lambda: NOW)

    async def body(env):
        lane = await _long_lane(env)
        sizes = []

        def server(whole):
            async def get_work_lane(lane_id, **options):
                if whole:
                    options = {key: value for key, value in options.items() if not key.startswith("events_")}
                shown = await env.store.get_work_lane(lane_id, **options)
                if not whole:
                    sizes.append(len(shown["events"]))
                return shown
            return SimpleNamespace(_work_lanes_reader=lambda msg: None, _lane_updates_enabled=lambda msg: False,
                                   store=SimpleNamespace(get_work_lane=get_work_lane), _lane_detail_history={},
                                   sessions=SimpleNamespace(list_open=lambda: []), work_lanes=None)
        old, new = server(True), server(False)

        async def ask(**msg):
            want, got = [await Server._on_work_lanes_show(target, {"lane_id": lane, **msg}) for target in (old, new)]
            assert json.dumps(got) == json.dumps(want)
            return got
        first = await ask()
        assert len(first["events"]) == 100 and first["events_total"] > EVENTS
        cursor = (await ask(changed_after=""))["cursor"]
        assert sizes == [100, 100]
        for after, kind in ((None, "delta"), ("item:00255", "delta"), ("item:00020", "delta"), ("unknown", "ok")):
            reply = await ask(changed_after=cursor, **({"events_after": after} if after else {}))
            assert reply["type"] == "work_lanes.show." + kind
        # Another reply can record the cursor while this one reads: the older events must be there.
        for target in (old, new):
            history, target._lane_detail_history = target._lane_detail_history, {}
            earlier = target.store.get_work_lane

            async def racing(*args, target=target, history=history, earlier=earlier, **options):
                shown = await earlier(*args, **options)
                target._lane_detail_history.update(history)
                return shown
            target.store.get_work_lane = racing
        raced = await ask(changed_after=cursor, events_after="item:00020")
        assert raced["type"] == "work_lanes.show.delta" and len(raced["events"]) == EVENTS - 21
    run(body)
