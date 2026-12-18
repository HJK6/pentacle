"""Lane feed journeys through real observation, dispatch and publication boundaries."""
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from _shared.operator_auth import ConnectionTrust
from _shared.work_goals import goal_id
from main import assemble_server, assemble_sessions
from server import _encode_frame
from store import STREAM_TOKEN_HASH_VERSION
from test_work_item_deferral import LocalPeer
from test_work_lane_goals import adopt_with_goal, write_goal, write_item, scanner, reconcile
from test_work_lane_progress_socket import cli_call
from test_work_lanes import FD, lane_updates, run
from work_lanes_projection import WorkLanesInventory

GOAL = goal_id("epic_fixture")
FEED = "work_lanes.updates"
SEEN = FEED + ".seen"


def move(path, stage, text="The bridge carries traffic.", reason="The bridge needs steel."):
    target = path.parents[1] / stage / path.name
    target.parent.mkdir(exist_ok=True)
    path.rename(target)
    summary = target / "summary.md"
    summary.write_text(summary.read_text().split("**Status**")[0] + f"**Status** — {text}\n"
                       f"**Next action** — Check the delivery.\n**Blockers** — {reason}\n")
    return target


async def daemon(env):
    sessions = assemble_sessions(env.store, tmux=None, local_host="fixture-root")
    await sessions.refresh()
    server = assemble_server(port=0, store=env.store, sessions=sessions, local_host="fixture-root")
    server.assistant_composite = env.composite
    server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
    return server


async def rpc(server, peer, verb, **fields):
    reply, = await server._dispatch(json.dumps({"type": verb, "request_id": "read", **fields}), websocket=peer)
    return reply


async def connect(server, *, updates=True, operator=True, **fields):
    peer = LocalPeer()
    caps = {"work_lanes_v1": True}
    if updates:
        caps["work_lane_updates_v1"] = True
    frames = await server._dispatch(json.dumps({"type": "hello", "capabilities": caps, **fields}), websocket=peer)
    snapshot = next(f for f in frames if f["type"] == "snapshot")
    if operator:
        server._connection_trust[peer] = ConnectionTrust("v2", "fixture-operator", "pentacle")
    server._clients.add(peer)
    return peer, snapshot


def test_mixed_clients(tmp_path, monkeypatch):
    """One sweep, wait, decision and visit. Detect legacy field or push leaks beside an opted-in peer."""
    import time
    import uuid
    import itertools
    counter = itertools.count(1)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(counter)))
    clock = [1800000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    async def body(env):
        lane = await adopt_with_goal(env)
        lid = lane["lane_id"]
        charter = write_goal(tmp_path, lid)
        charter.write_text(charter.read_text() + "\nDone when traffic flows.\n\nBoth ways.\n## Notes\nOther.\n")
        a, b = [write_item(tmp_path, name) for name in ("a", "b")]
        source = scanner(tmp_path)
        await reconcile(env.store, source)
        server = await daemon(env)
        old, first = await connect(server, updates=False)
        new, second = await connect(server)
        pushes = {old: [], new: []}
        def record(peer, kind, encoded):
            if kind == "work_lanes.inventory":
                pushes[peer].append(json.loads(encoded))
        monkeypatch.setattr(server, "_enqueue", record)
        async def show(peer, cursor=""):
            return await rpc(server, peer, "work_lanes.show", lane_id=lid, changed_after=cursor)
        initial = [await show(peer) for peer in (old, new)]
        clock[0] += 1
        move(a, "completed")
        move(b, "blocked")
        await reconcile(env.store, source)
        await server.work_lanes.emit_if_changed()
        wait = await rpc(server, new, "work.defer", spec_id="spec_demo__b", expected_wait=True,
                         until="2027-01-18T00:00:00Z", reason="The steel arrives on Monday.")
        assert wait["type"] == "work.defer.ok", wait
        await server.work_lanes._task
        assert pushes[new][-1]["latest_update"]["kind"] == "item_waiting"
        await server.work_lanes.emit_if_changed()
        await env.op("update", {"kind": "major_decision", "source_id": "decision", "summary": "Use steel."},
                     lane=lid, version=1)
        await server.work_lanes.emit_if_changed()
        marked = await rpc(server, new, SEEN, scope="all", through=100)
        replay = await rpc(server, new, SEEN, scope="all", through=100)
        assert replay["marked"] == 0
        for peer, start, snap in zip((old, new), initial, (first, second)):
            listed = await rpc(server, peer, "work_lanes.list")
            delta = await show(peer, start["cursor"])
            assert delta["type"] == "work_lanes.show.delta"
            _, again = await connect(server, updates=peer is new)
            frames = [snap["work_lanes"], start, *pushes[peer], listed, delta, again["work_lanes"]]
            if peer is old:
                assert "work_lane_updates_v1" not in snap["capabilities"]
                assert "work_lane_updates_v1" not in again["capabilities"]
                assert all("updates_new" not in _encode_frame(f) for f in frames)
                assert len(pushes[peer]) == 3
                assert all("latest_update" not in _encode_frame(f) for f in frames)
                continue
            assert snap["capabilities"]["work_lane_updates_v1"]
            assert marked["marked"] == 3
            assert [f["updates_new"] for f in pushes[new]] == [2, 2, 3, 0]
            assert pushes[new][1]["latest_update"]["kind"] == "item_waiting"
            for frame in frames:
                projected = frame["projection"] if "projection" in frame else frame["lanes"][0]
                assert "updates_new" in projected and "latest_update" in projected
                goal = projected["goals"][0]
                assert {"left_h", "moving", "blocked", "waiting", "eta_at"} <= goal.keys()
                assert ("latest_update" in goal) == ("projection" in frame)
                assert "parked_at" not in goal and goal["left_h"] is None
                if "projection" in frame:
                    assert goal["done_when"] == "Done when traffic flows. Both ways."
        assert delta["projection"]["goals"][0]["latest_update"]["kind"] == "item_waiting"
        assert [u["text"] for u in await lane_updates(env.store)] == ["Use steel."]
    run(body, str(tmp_path / "db"))


def test_upgrade_transitions_waits_and_restart(tmp_path):
    """A retained observation crosses upgrade. Catch lost, synthetic or duplicate rows and chat cards."""
    db = str(tmp_path / "db")
    source = scanner(tmp_path)
    paths = {}
    async def seed(env):
        lane = await adopt_with_goal(env)
        write_goal(tmp_path, lane["lane_id"])
        for name in ("a", "b", "c", "d", "e", "f", "same", "drop", "outside", "word", "words"):
            paths[name] = write_item(tmp_path, name, status="blocked" if name in "cef" else "backlog",
                                     epic=None if name == "outside" else "epic_fixture")
        await reconcile(env.store, source)
    run(seed, db)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE IF EXISTS v2_work_lane_updates")
    async def check(env):
        server = await daemon(env)
        peer, _ = await connect(server)
        async def feed(**options):
            return await rpc(server, peer, FEED, **options)
        assert (await feed())["rows"] == []
        for name, stage in zip(("a", "b", "c", "d", "e", "f", "drop", "outside", "word", "words"),
                               ("completed", "blocked", "completed", "blocked", "in_progress",
                                "deprecated", "deprecated", "completed", "completed", "completed")):
            if name in ("word", "words"):
                spec = paths[name] / "spec.md"
                spec.write_text(spec.read_text().replace("Item " + name, ("A " if name == "words" else "") + "z" * 200))
            paths[name] = move(paths[name], stage, text="Completed" if name in ("c", "word", "words") else "It works.",
                               reason="spec_demo__private" if name == "d" else "We need steel.")
        write_item(tmp_path, "first", status="completed")
        (paths["same"] / "spec.md").write_text((paths["same"] / "spec.md").read_text().replace("[ ]", "[x]"))
        await reconcile(env.store, source)
        await reconcile(env.store, source)
        rows = (await feed())["rows"]
        assert [(r["kind"], r["text"]) for r in reversed(rows)] == [
            ("item_done", "It works."), ("item_blocked", "We need steel."), ("item_done", "Item c"),
            ("item_blocked", "Item d is blocked"), ("item_unblocked", "Item e is no longer blocked"),
            ("item_done", "z" * 159 + "…"), ("item_done", "A…")]
        assert len({r["ts"] for r in rows}) == 1 and len({r["seq"] for r in rows}) == 7
        assert not await lane_updates(env.store)
        until = datetime.now().astimezone() + timedelta(days=2)
        async def wait(ident, **kw):
            reply = await rpc(server, peer, "work.defer", spec_id="spec_demo__" + ident,
                              **({"expected_wait": True, "reason": "spec_demo__private", "until": until.isoformat()}
                                 if "clear" not in kw else {}), **kw)
            assert reply["type"] == "work.defer.ok", reply
        await wait("b")
        result = await feed()
        row = result["rows"][0]
        assert result["new_total"] == 7 and rows[-2] not in result["rows"]
        assert row["kind"] == "item_waiting" and row["text"] == "Item b is waiting"
        until += timedelta(days=1)
        await wait("b", renew=True)
        assert (await feed())["rows"][0] == dict(row, until=until.astimezone(timezone.utc).date().isoformat())
        await wait("b", clear=True)
        assert (await feed())["head"] == row["seq"]
        await wait("b")
        assert (await feed())["new_total"] == 8
        path = move(paths["b"], "in_progress")
        await reconcile(env.store, source)
        move(path, "blocked")
        await reconcile(env.store, source)
        assert (await feed())["rows"][0]["kind"] == "item_blocked"
        await server.work_lanes.stop()
    run(check, db)


def test_paged_visits_and_permissions(tmp_path):
    """Dispatch over a file store. Page two retains visit dots while later arrivals stay new."""
    db = str(tmp_path / "db")
    async def body(env):
        lane = await adopt_with_goal(env)
        lid = lane["lane_id"]
        write_goal(tmp_path, lid)
        items = [write_item(tmp_path, f"row{i:02}") for i in range(32)]
        source = scanner(tmp_path)
        await reconcile(env.store, source)
        for item in items:
            move(item, "completed")
        await reconcile(env.store, source)
        server = await daemon(env)
        one, _ = await connect(server)
        two, _ = await connect(server)
        first = await rpc(server, one, FEED)
        assert first["new_total"] == 32 and len(first["rows"]) == 30
        assert first["next"] == first["rows"][-1]["seq"]
        assert await env.store.grant_stream_token("fixture-root", "visible",
            hashlib.sha256(b"fixture-lane-token").hexdigest(), STREAM_TOKEN_HASH_VERSION) == "ok"
        denied = [await connect(server, operator=False), await connect(server, updates=False)]
        for operator in (False, True):
            denied.append(await connect(server, operator=operator, from_stream_id=FD, stream_token="fixture-lane-token"))
        for group in (server._client_scoped_connections, server._client_dot_connections):
            peer, _ = await connect(server)
            group.add(peer)
            denied.append((peer, None))
        for peer, _ in denied:
            reply = await rpc(server, peer, SEEN, scope="all", through=100)
            assert reply["error_code"] == "work_lanes_unauthorized", reply
        for verb, invalid in ((FEED, [{"limit": 0}, {"limit": 51}, {"before": True}, {"goal_id": GOAL},
                                      {"kinds": ["bad"]}, {"kinds": ["milestone"] * 11}, {"lane_id": "bad"}]),
                              (SEEN, [{}, {"update_ids": []}, {"update_ids": ["x"] * 101},
                                      {"scope": "all", "through": 1, "update_ids": ["x"]},
                                      {"scope": "wl-unknown", "through": 3}, {"scope": "all", "through": -1}])):
            for fields in invalid:
                assert (await rpc(server, one, verb, **fields))["error_code"] == "work_lanes_invalid"
        assert await rpc(server, one, FEED) == first
        ids = [first["rows"][0]["update_id"], "unknown"]
        before = await rpc(server, two, SEEN, update_ids=ids)
        assert before["marked"] == 1
        await env.op("update", {"kind": "milestone", "source_id": "later", "summary": "Traffic flows."},
                     lane=lid, version=1)
        visit = await rpc(server, one, SEEN, scope=lid, through=first["head"])
        assert visit["marked"] == 31 and visit["mark"] > before["mark"]
        for peer in (one, two):
            page = await rpc(server, peer, FEED, lane_id=lid, before=first["next"], kinds=["item_done"], goal_id=GOAL)
            assert page["head"] > first["head"] and page["new_total"] == 1 and page["next"] is None
            assert [r["seen_mark"] for r in page["rows"]] == [visit["mark"]] * 2
        top = await rpc(server, two, FEED, limit=2)
        assert [r["seen_mark"] for r in top["rows"]] == [None, before["mark"]]
        final = await rpc(server, two, SEEN, scope="all", through=1000)
        assert final["marked"] == 1
        replay = await rpc(server, one, SEEN, update_ids=ids)
        assert replay["marked"] == 0 and replay["mark"] > final["mark"]
    run(body, db)

    async def restart(env):
        await reconcile(env.store, scanner(tmp_path))
        server = await daemon(env)
        peer, _ = await connect(server)
        page = await rpc(server, peer, FEED, limit=50)
        assert page["new_total"] == 0 and len(page["rows"]) == 33
        assert (await rpc(server, peer, SEEN, update_ids=["unknown"]))["mark"] > max(r["seen_mark"] for r in page["rows"])
    run(restart, db)


def test_cli_goal_and_read(tmp_path):
    """Real CLI and socket reject a foreign goal without consuming the version. Reads keep dots."""
    async def body(env):
        assert await env.store.grant_stream_token("fixture-root", "visible",
            hashlib.sha256(b"fixture-lane-token").hexdigest(), STREAM_TOKEN_HASH_VERSION) == "ok"
        lid = (await adopt_with_goal(env))["lane_id"]
        await adopt_with_goal(env, key="request:other", name="other", state="paused", owner="operator")
        server = await daemon(env)
        try:
            port = await server.bind()
            command = ("update", lid, "--kind", "major_decision", "--source-id", "fixture-choice",
                       "--summary", "Use steel.", "--expected-version", "1", "--request-id", "decision", "--goal-id")
            bad = await cli_call(port, tmp_path, *command, goal_id("epic_other"), expected_status=1)
            assert bad["error_code"] == "work_lanes_invalid"
            await cli_call(port, tmp_path, *command, GOAL)
            for args in ((), (lid, "--goal-id", GOAL, "--limit", "1", "--before", "100")):
                result = await cli_call(port, tmp_path, "updates", *args, "--json")
                assert result["new_total"] == 1 and result["rows"][0]["goal_id"] == GOAL
        finally:
            await server.close()
    run(body, str(tmp_path / "db"))


def test_goal_facts_beyond_preview(tmp_path):
    """Projection uses the off-page lead and full estimate population. Legacy previews stay unchanged."""
    from test_work_lane_goals import _goal_row, _working
    from _shared.work_goals import parse_goal_facts
    from work_lanes_projection import project_lane

    now = "2027-01-01T00:00:00Z"
    source = _goal_row({"fixture": [("in_progress", {}) for _ in range(36)]})
    source["_updates"] = {}
    source["_goal_updates"] = {GOAL: None}
    source["_members"][0]["estimate"] = {"median": 4, "p25": 2, "p75": 8}
    sessions = {}

    def goal(detail=False):
        return project_lane(source, None, now, sessions_by_stream=sessions, all_members=detail)["goals"][0]

    base = goal()
    assert base["eta_at"] is None and "parked_at" not in base and base["left_h"] is None
    assert goal(True)["done_when"] is None
    facts = source["_goals"]["epic_fixture"]["facts"]
    facts["parked_at"] = "2027-01-02"
    assert goal() == dict(base, parked_at="2027-01-02")
    legacy = dict(source)
    legacy.pop("_updates")
    assert "parked_at" not in project_lane(legacy, None, now, sessions_by_stream={})["goals"][0]
    for i in (0, 35):
        spec = source["_members"][i]["spec_id"]
        sessions[f"host-a:lead{i}"] = _working(spec)["host-a:lead"]
    sessions["host-a:lead0"]["status_card"] = {"eta_at": "2027-01-03T00:00:00Z"}
    assert goal()["eta_at"] is None
    final = sessions["host-a:lead35"]
    final["status_card"] = {"eta_at": "2026-12-31T00:00:00Z"}
    assert goal()["eta_at"] is None
    final["status_card"] = {"eta_at": "2027-01-03T04:00:00-06:00"}
    assert goal()["eta_at"] == goal(True)["eta_at"] == "2027-01-03T10:00:00Z"
    path = write_goal(tmp_path, "wl-fixture")
    text = path.read_text() + "\nDone when " + "x" * 300
    assert parse_goal_facts(text)["_done_when"] == "Done when " + "x" * 270


def test_active_wait_at_upgrade(tmp_path):
    """No backfill on renewal. A new wait after clear needs no preceding blocked feed entry."""
    db = str(tmp_path / "db")
    async def phase(env, upgrade):
        if not upgrade:
            lane = await adopt_with_goal(env)
            write_goal(tmp_path, lane["lane_id"])
            path = write_item(tmp_path, "held", status="blocked")
            summary = path / "summary.md"
            summary.write_text(summary.read_text() + "**Next action** — Check the delivery.\n")
            await reconcile(env.store, scanner(tmp_path))
        server = await daemon(env)
        peer, _ = await connect(server)
        msg = {"spec_id": "spec_demo__held", "reason": "The steel arrives soon.", "expected_wait": True,
               "until": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()}
        reply = await rpc(server, peer, "work.defer", renew=upgrade, **msg)
        assert reply["type"] == "work.defer.ok", reply
        if upgrade:
            assert (await rpc(server, peer, FEED))["rows"] == []
            assert (await rpc(server, peer, "work.defer", spec_id=msg["spec_id"], clear=True))["cleared"]
            assert (await rpc(server, peer, "work.defer", **msg))["expected_wait"]
            only, = (await rpc(server, peer, FEED))["rows"]
            assert only["text"] == msg["reason"]
        await server.work_lanes.stop()
    run(lambda env: phase(env, False), db)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE v2_work_lane_updates")
    run(lambda env: phase(env, True), db)


def test_feed_outlives_preview_membership(tmp_path):
    """Cap the real inventory at one. A parked lane and a completed lane both keep their goal history."""
    from test_work_lanes import seed_lane_work
    from work_lanes_projection import build_frame
    async def body(env):
        opened = await adopt_with_goal(env)
        parked = await adopt_with_goal(env, key="request:park", name="park", state="paused", owner="operator")
        closed = (await env.adopt("request:finish"))["lane"]
        await seed_lane_work(env.store, closed["lane_id"])
        await env.op("set_state", {"to": "done", "outcome": "Shipped it", "reason": "Verified delivery"},
                     lane=closed["lane_id"], version=1)
        lid = parked["lane_id"]
        await env.op("set_state", {"to": "paused", "parked": True, "reason": "Await a new season"},
                     lane=lid, version=1)
        await env.op("update", {"kind": "milestone", "summary": "Steel arrived.", "source_id": "delivery",
                                "goal_id": goal_id("epic_park")}, lane=lid, version=2)
        assert build_frame(await env.store.work_lane_rows(), {}, cap=1)["lanes"][0]["lane_id"] == opened["lane_id"]
        server = await daemon(env)
        peer, snap = await connect(server)
        assert snap["work_lanes"]["updates_new"] == 2
        rows = (await rpc(server, peer, FEED))["rows"]
        assert [row["lane_id"] for row in rows] == [lid, closed["lane_id"]]
        assert (await rpc(server, peer, FEED, lane_id=lid))["new_total"] == 1
        assert (await rpc(server, peer, FEED, kinds=["lane_completed"]))["rows"] == rows[1:]
        write_item(tmp_path, "first")
        write_goal(tmp_path, opened["lane_id"])
        charter = write_goal(tmp_path, opened["lane_id"], name="park", title="Cross the bridge")
        source = scanner(tmp_path)
        await reconcile(env.store, source)
        updated = (await rpc(server, peer, FEED, lane_id=lid))["rows"][0]
        assert updated == dict(rows[0], goal_title="Cross the bridge")
        charter.unlink()
        await reconcile(env.store, source)
        assert (await rpc(server, peer, FEED, lane_id=lid))["rows"] == [dict(rows[0], goal_title=None)]
    run(body, str(tmp_path / "db"))
