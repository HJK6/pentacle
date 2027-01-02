"""Where each open agent belongs: its lane, roles, lead and hold, worked out for all at once and looked up per row."""
import asyncio
import json
import time

import pytest
from websockets.sync.client import connect

import account_pool_control
from account_store import AccountStore
from agent_placement import AgentPlacement
from inventory import InventoryEmitter
from server import Server
from store import Store
from test_account_pool_control import control
from test_account_rotation import NOW, binding, observation
from test_assistant_composite_addressing import COMPOSITE_CHAT, HOST, SEAT_A, SEAT_B, SENDER, _run
from test_boot_marker_readiness import daemon
from test_thread_direct import prepare
from test_thread_record import enable, opened, rpc
from work_lanes_projection import WorkLanesInventory

DESK, FREE = SEAT_A, {"lane_id": None, "roles": ["helper"], "lead_stream_id": SEAT_A, "hold": None}


class Accounts:
    policy, now = {"enabled": False}, 1000.0

    def clock(self):
        return self.now


class Rulings:
    def __init__(self):
        self.bound = {"state": "unconfigured", "stream_id": "", "generation": ""}

    def binding_conn(self, conn):
        return self.bound


class World:
    def __init__(self, h):
        self.h, self.store, self.sessions, self.gen = h, h.store, h.sessions, h.gen
        self.questions, self.rulings, self.sent = [], Rulings(), []

        async def asked():
            return self.questions

        async def broadcast(frame):
            self.sent.append(frame["sessions"])
        self.sessions.placement = AgentPlacement(h.store, h.sessions, desk=lambda: (DESK, h.gen[DESK]), questions=asked,
                                                 rulings=self.rulings, accounts=Accounts())
        self.emitter = InventoryEmitter(h.sessions, broadcast, min_interval_s=0)
        self.sessions.set_inventory_emitter(self.emitter)

    async def sql(self, statement, *values):
        def change(conn):
            with conn:
                conn.execute(statement, values)
        await self.store.submit(change)

    async def seat(self, name, **fields):
        row = await self.sessions.open(HOST, name, **{"provider": "claude", "pane_status": "pane_alive",
                                                      "parent_stream_id": DESK, **fields})
        self.gen[f"{HOST}:{name}"] = row["session_generation"]
        return f"{HOST}:{name}"

    async def lane(self, key, *items, lead=None, state="active"):
        await self.sql("""INSERT INTO v2_assistant_composite_lanes (lane_id,stream_id,phase,title,work_state,members_json,
            bound_stream_id,bound_generation,created_at,updated_at) VALUES (?,?,'execution','Example',?,?,?,?,'2027-01-01','2027-01-01')""",
                       key, COMPOSITE_CHAT, state, json.dumps(items), lead, self.gen.get(lead))

    async def thread(self, lead, home=None):
        if not hasattr(self.h, "ledger"):
            await prepare(self.h)
            await enable(self.h)
        key, desk = await opened(self.h), {"token_verified": True, "stream_id": DESK, "session_generation": self.gen[DESK]}
        if home:
            await rpc(self.h, "thread.file", desk, thread_id=key, filing_mode="home_lane_v1", expected_filing=0, home_lane=home)
        await rpc(self.h, "thread.lead.set", desk, thread_id=key, stream=lead)

    async def order(self, reader):
        await self.sql("""INSERT INTO v2_qa_commissions (reviewer,generation,msg_id,coordinator,coordinator_generation,spec_id,surface,
            cycle,payload_hash,created_at) VALUES (?,?,1,?,?,'spec_demo__own','code',1,'hash',1)""",
                       reader, self.gen[reader], DESK, self.gen[DESK])

    async def block_account(self, seat):
        await self.sql("UPDATE sessions SET account_binding=? WHERE session_name=?",
                       json.dumps({"provider": "claude", "pool_id": "shared"}), seat.partition(":")[2])
        await self.sql("INSERT INTO kv VALUES (?,?)", account_pool_control.pool_key("claude", "shared"),
                       json.dumps({"blocked": True, "stop_pct": None}))

    def rows(self):
        return {row["stream_id"]: row for row in self.sessions.list_open()}

    async def placed(self, stream):
        await self.sessions.placement.refresh()
        return self.rows()[stream]["atrium"]


def placing(tmp_path, scenario):
    async def body(h):
        await scenario(World(h))
    _run(tmp_path, body, front_desk=True)


# -- lane --------------------------------------------------------------------

def test_the_lane_goes_from_the_led_one_to_the_parents(tmp_path):
    async def scenario(world):
        seat = await world.seat("one", assigned_spec_id="spec_demo__own")
        below = await world.seat("two", parent_stream_id=seat)
        last = await world.seat("three", parent_stream_id=below)
        assert (await world.placed(seat))["lane_id"] is None
        await world.lane("wl-home")
        await world.thread(seat, "wl-home")
        assert (await world.placed(seat))["lane_id"] == "wl-home"
        await world.sql("UPDATE v2_assistant_composite_lanes SET work_state='done' WHERE lane_id='wl-home'")
        assert (await world.placed(seat))["lane_id"] is None
        await world.sql("UPDATE v2_assistant_composite_lanes SET work_state='active' WHERE lane_id='wl-home'")
        await world.lane("wl-item", "spec_demo__own")
        assert (await world.placed(seat))["lane_id"] == "wl-item"
        await world.lane("wl-led", lead=seat)
        assert [(await world.placed(stream))["lane_id"] for stream in (seat, below, last)] == ["wl-led"] * 3
        assert (await world.placed(DESK))["lane_id"] is None
    placing(tmp_path, scenario)


@pytest.mark.parametrize("parents, lane", [("wl-c", "wl-c"), ("wl-z", "wl-b"), (None, "wl-b")])
def test_an_item_in_several_lanes_follows_the_parent_or_takes_the_smallest(tmp_path, parents, lane):
    async def scenario(world):
        for key in ("wl-c", "wl-b"):
            await world.lane(key, "spec_demo__shared")
        parent = await world.seat("lead")
        if parents == "wl-c":
            await world.sql("UPDATE v2_assistant_composite_lanes SET bound_stream_id=?,bound_generation=? WHERE lane_id=?",
                            parent, world.gen[parent], parents)
        elif parents:
            await world.lane(parents, lead=parent)
        seat = await world.seat("one", assigned_spec_id="spec_demo__shared", parent_stream_id=parent)
        assert (await world.placed(seat))["lane_id"] == lane
    placing(tmp_path, scenario)


@pytest.mark.parametrize("state, lane", [("active", "wl-item"), ("paused", "wl-item"), ("blocked", "wl-item"),
                                         ("done", "wl-up")])
def test_a_lane_that_is_done_takes_nobody(tmp_path, state, lane):
    async def scenario(world):
        parent = await world.seat("lead")
        await world.lane("wl-up", lead=parent)
        seat = await world.seat("one", assigned_spec_id="spec_demo__own", parent_stream_id=parent)
        await world.lane("wl-item", "spec_demo__own", state=state)
        assert (await world.placed(seat))["lane_id"] == lane
    placing(tmp_path, scenario)


# -- roles and lead ----------------------------------------------------------

def test_every_role_has_one_source_and_one_place_in_the_order(tmp_path):
    async def scenario(world):
        seat = await world.seat("one", role="planner", phase="qa")
        assert (await world.placed(seat))["roles"] == ["reader", "planner", "helper"]
        await world.lane("wl-led", lead=seat)
        await world.thread(seat)
        world.rulings.bound = {"state": "unavailable", "stream_id": seat, "generation": world.gen[seat]}
        assert await world.placed(seat) == {"lane_id": "wl-led", "lead_stream_id": DESK, "hold": None, "roles": [
            "advisor", "lane_lead", "thread_lead", "reader", "planner", "helper"]}
        assert await world.placed(DESK) == {"lane_id": None, "roles": ["desk"], "lead_stream_id": None, "hold": None}
    placing(tmp_path, scenario)


@pytest.mark.parametrize("words", ["advisor", "desk", "lead", "nexus", "assistant", "dev"])
def test_the_free_role_makes_nobody_a_lead_an_advisor_or_the_desk(tmp_path, words):
    async def scenario(world):
        assert (await world.placed(await world.seat("one", role=words, parent_stream_id=None, title=words)))["roles"] == ["worker"]
    placing(tmp_path, scenario)


def test_an_advisor_has_an_open_record_of_this_run(tmp_path):
    async def scenario(world):
        from advisor_sessions import DDL
        seat = await world.seat("one")
        await world.sql(DDL)
        for attempt, generation in enumerate(("earlier", world.gen[seat])):
            await world.sql("""INSERT INTO v2_advisor_sessions (ruling_request_id,attempt,stream_id,generation,guidelines_identity,
                started_at,payload) VALUES ('ruling',?,?,?,'v1',1,'{}')""", attempt, seat, generation)
            assert ("advisor" in (await world.placed(seat))["roles"]) == (generation != "earlier")
        await world.sql("UPDATE v2_advisor_sessions SET ended_at=2")
        assert await world.placed(seat) == FREE
        world.rulings.bound = {"state": "same_primary", "stream_id": DESK, "generation": world.gen[DESK]}
        assert (await world.placed(DESK))["roles"] == ["desk"]
    placing(tmp_path, scenario)


def test_the_desk_has_no_lead_and_parents_in_a_ring_have_no_lane(tmp_path):
    async def scenario(world):
        seat = await world.seat("one")
        await world.sql("UPDATE sessions SET parent_stream_id=? WHERE session_name=?", seat, DESK.partition(":")[2])
        assert await world.placed(DESK) == {"lane_id": None, "roles": ["desk"], "lead_stream_id": None, "hold": None}
        assert await world.placed(seat) == FREE
    placing(tmp_path, scenario)


def test_a_reader_has_the_role_the_phase_or_an_open_order(tmp_path):
    async def scenario(world):
        for name, fields in (("role", {"role": "qa"}), ("phase", {"phase": "qa"})):
            assert (await world.placed(await world.seat(name, **fields)))["roles"] == ["reader", "helper"]
        seat = await world.seat("one")
        await world.order(seat)
        assert (await world.placed(seat))["roles"] == ["reader", "helper"]
        await world.sql("UPDATE v2_qa_commissions SET report_id='report'")
        assert await world.placed(seat) == FREE
    placing(tmp_path, scenario)


def test_only_an_open_parent_is_named(tmp_path):
    async def scenario(world):
        parent = await world.seat("lead")
        seat = await world.seat("one", parent_stream_id=parent)
        assert await world.placed(seat) == FREE | {"lead_stream_id": parent}
        await world.sql("UPDATE sessions SET status='closed' WHERE session_name='lead'")
        assert await world.placed(seat) == FREE | {"roles": ["worker"], "lead_stream_id": None}
    placing(tmp_path, scenario)


# -- hold --------------------------------------------------------------------

def test_a_stop_comes_before_a_limit_and_a_limit_before_a_question(tmp_path):
    async def scenario(world):
        seat, other = await world.seat("one"), await world.seat("two")
        world.questions = [dict(producer_stream_id=seat, producer_session_generation=world.gen[seat],
                                snoozed_until="2099-01-01T00:00:00+00:00"),
                           dict(producer_stream_id=other, producer_session_generation="earlier", snoozed_until=None)]
        assert (await world.placed(seat))["hold"] == "waiting" and (await world.placed(other))["hold"] is None
        world.sessions.apply_durable(seat, capacity_retry={"state": "waiting", "next_retry_at": 5})
        assert (await world.placed(seat))["hold"] == "limited"
        world.store.agents.set(seat, {"stop_cause": "model"})
        assert (await world.placed(seat))["hold"] == "stopped"
        world.sessions.apply_durable(other, routing_integrity="mismatch")
        assert (await world.placed(other))["hold"] is None
    placing(tmp_path, scenario)


@pytest.mark.parametrize("state, hold", [("waiting", "limited"), ("submitted", "limited"), ("exhausted", "limited"), ("held", None)])
def test_a_capacity_episode_limits_and_an_order_not_to_retry_does_not(tmp_path, state, hold):
    async def scenario(world):
        seat = await world.seat("one")
        world.sessions.apply_durable(seat, capacity_retry={"state": state, "next_retry_at": None})
        assert (await world.placed(seat))["hold"] == hold
    placing(tmp_path, scenario)


@pytest.mark.parametrize("code, hold", [("account_pool_blocked", "limited"), ("account_pool_cap_reached", "limited"),
                                       ("account_pool_meter_unavailable", None), (None, None)])
def test_a_blocked_or_capped_account_limits_its_seats(tmp_path, monkeypatch, code, hold):
    async def scenario(world):
        asked = []

        def eligibility(accounts, provider, pool, *, now, measured=None):
            asked.append((provider, pool))
            return {"eligible": code is None, "code": code}
        monkeypatch.setattr(account_pool_control, "eligibility", eligibility)
        seats = [await world.seat(name) for name in ("one", "two", "three")]
        for stream in (*seats, DESK):
            await world.sql("UPDATE sessions SET account_binding=? WHERE session_name=?",
                            json.dumps({"provider": "claude", "pool_id": "shared"}), stream.partition(":")[2])
        assert (await world.placed(seats[0]))["hold"] is None and asked == []  # Nothing is set for this pool.
        await world.sql("INSERT INTO kv VALUES (?,?)", account_pool_control.pool_key("claude", "shared"),
                        json.dumps({"blocked": True, "stop_pct": None}))
        await world.sql("INSERT INTO kv VALUES (?,?)", account_pool_control.seat_key(seats[2], world.gen[seats[2]]),
                        json.dumps({"enabled": True}))
        world.rulings.bound = {"state": "ready", "stream_id": seats[1], "generation": world.gen[seats[1]]}
        assert [(await world.placed(stream))["hold"] for stream in (*seats, DESK)] == [hold, None, None, None]
        assert asked == [("claude", "shared")] * 4  # Once per pass.
    placing(tmp_path, scenario)


@pytest.mark.parametrize("pct, hold", [(20, None), (21, "limited")])
def test_a_cap_is_held_against_the_last_reading(tmp_path, monkeypatch, pct, hold):
    async def scenario(world):
        monkeypatch.setattr(Accounts, "now", NOW)
        seat, account = await world.seat("one"), binding()
        reading = observation(account)
        reading["windows"]["weekly"]["pct"] = pct

        def measure(conn):
            accounts = AccountStore(conn, {"enabled": True})
            accounts.register(account)
            accounts.observe(account.key, reading, now=NOW)
        await world.store.submit(measure)
        await world.sql("INSERT INTO kv VALUES (?,?)", account_pool_control.pool_key(account.provider, account.pool_id), json.dumps(control()))
        await world.sql("UPDATE sessions SET account_binding=? WHERE session_name='one'", json.dumps(account.public()))
        assert (await world.placed(seat))["hold"] == hold
    placing(tmp_path, scenario)


# -- rows --------------------------------------------------------------------

def test_a_row_has_no_block_before_the_first_pass_and_after_a_new_run(tmp_path):
    async def scenario(world):
        seat = await world.seat("one")
        await world.lane("wl-led", lead=seat)
        assert "atrium" not in world.rows()[seat]
        assert (await world.placed(seat))["lane_id"] == "wl-led"
        world.sessions.apply_durable(seat, session_generation="another run")
        assert "atrium" not in world.rows()[seat] and "atrium" in world.rows()[DESK]
    placing(tmp_path, scenario)


def test_the_assistants_own_row_has_no_block(tmp_path):
    async def scenario(world):
        await world.sessions.placement.refresh()
        rows = world.rows()
        assert [stream for stream, row in rows.items() if "atrium" not in row] == [COMPOSITE_CHAT]
    placing(tmp_path, scenario)


def test_only_a_change_sends_the_list(tmp_path, monkeypatch):
    async def scenario(world):
        seat = await world.seat("one")
        await world.emitter.emit_if_changed()
        world.sent.clear()
        emit, asked = world.sessions.emit_inventory, []

        async def counted():
            asked.append(1)
            await emit()
        monkeypatch.setattr(world.sessions, "emit_inventory", counted)
        for _ in range(3):
            await world.sessions.placement.refresh()
        assert len(world.sent) == len(asked) == 1
        await world.lane("wl-led", lead=seat)
        for _ in range(3):
            await world.sessions.placement.refresh()
        assert len(world.sent) == len(asked) == 2
        assert {row["stream_id"]: row["atrium"]["lane_id"] for row in world.sent[-1] if "atrium" in row}[seat] == "wl-led"
    placing(tmp_path, scenario)


def test_a_failed_read_keeps_the_last_blocks_and_the_pass(tmp_path, monkeypatch):
    async def scenario(world):
        seat = await world.seat("one")
        await world.lane("wl-led", lead=seat)
        before, frames = await world.placed(seat), []

        async def broadcast(frame):
            frames.append(frame)

        async def unreadable(*args, **options):
            raise OSError("no store")
        lanes = WorkLanesInventory(world.store, world.sessions, broadcast)
        with monkeypatch.context() as fault:
            fault.setattr(world.sessions.placement, "questions", unreadable)
            assert await lanes.emit_if_changed() and frames
        assert world.rows()[seat]["atrium"] == before
    placing(tmp_path, scenario)


def test_the_lanes_pass_works_it_out(tmp_path):
    async def scenario(world):
        async def broadcast(frame):
            pass
        seat = await world.seat("one")
        lanes = WorkLanesInventory(world.store, world.sessions, broadcast, refresh_min_s=0)
        lanes.request_emit()
        await lanes._task
        assert world.rows()[seat]["atrium"] == FREE
    placing(tmp_path, scenario)


@pytest.mark.parametrize("change, field, value", [
    (lambda world, seat: world.thread(seat, "wl-home"), "roles", ["thread_lead", "helper"]),
    (lambda world, seat: world.thread(seat, "wl-home"), "lane_id", "wl-home"),
    (lambda world, seat: world.order(seat), "roles", ["reader", "helper"]),
    (lambda world, seat: asyncio.to_thread(world.store.agents.set, seat, {"stop_cause": "model"}), "hold", "stopped"),
    (lambda world, seat: world.block_account(seat), "hold", "limited"),
], ids=["thread_lead", "filed_lane", "review_order", "stop", "account"])
def test_what_starts_no_pass_arrives_with_the_periodic_one(tmp_path, change, field, value):
    async def scenario(world):
        async def broadcast(frame):
            pass

        async def until(done):
            async with asyncio.timeout(10):
                while not done():
                    await asyncio.sleep(0.01)
        seat = await world.seat("one")
        await world.lane("wl-home", "spec_demo__open")  # Without an item the pass would finish it.
        lanes = WorkLanesInventory(world.store, world.sessions, broadcast, refresh_min_s=0, sweep_interval_s=0.05)
        lanes.start()
        try:
            await until(lambda: world.rows()[seat].get("atrium") == FREE)
            await change(world, seat)
            await until(lambda: world.rows()[seat]["atrium"][field] == value)
        finally:
            await lanes.stop()
    placing(tmp_path, scenario)


def test_the_web_gets_the_block_whole_and_a_phone_does_not(tmp_path):
    async def scenario(world):
        seat = await world.seat("one", parent_stream_id=None)
        block = await world.placed(seat)
        assert block == {"lane_id": None, "roles": ["worker"], "lead_stream_id": None, "hold": None}
        rows = list(world.rows().values())
        web, phone = ({row["stream_id"]: row for row in Server._summary_snapshot_sessions(rows, mobile=mobile)}
                      for mobile in (False, True))
        assert web[seat]["atrium"] == block and not [row for row in phone.values() if "atrium" in row]
    placing(tmp_path, scenario)


def test_the_running_service_sends_it(tmp_path, isolated_tmux_env):
    async def seats():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            await store.open_session("fixture", "lead", provider="claude", pane_status="pane_alive")
            await store.open_session("fixture", "one", provider="claude", pane_status="pane_alive", parent_stream_id="fixture:lead")
        finally:
            store.stop()
    asyncio.run(seats())
    with daemon(tmp_path, isolated_tmux_env, "") as (_, port, _), connect(f"ws://127.0.0.1:{port}", open_timeout=5) as peer:
        peer.send(json.dumps({"type": "hello", "protocol": "chat_stream_v2", "subscribe": {"include_subagents": True}}))
        until, rows = time.monotonic() + 20, {}
        while "atrium" not in rows.get("fixture:one", {}) and time.monotonic() < until:
            frame = json.loads(peer.recv(timeout=20))
            rows = {row["stream_id"]: row for row in frame.get("sessions") or []} or rows
    assert rows["fixture:one"]["atrium"] == {"lane_id": None, "roles": ["helper"], "lead_stream_id": "fixture:lead", "hold": None}
