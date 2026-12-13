"""Seed lanes, seats and observations for fleet check journeys on the real store."""
import json
import time
from types import SimpleNamespace

from test_assistant_owed import ROOT
from test_desk_heartbeat import OPERATOR

HOST = "fixture-root"
OLD = "2026-12-01T00:00:00Z"


def make(h, clock):
    from desk_heartbeat import DeskHeartbeat

    h.store.lifecycle_front_desk = {"name": h.composite.config.name, "env_binding": h.composite._env_binding()}
    server = SimpleNamespace(store=h.store, thread_ledger=h.ledger, assistant_composite=h.composite,
                             local_host=HOST)
    return DeskHeartbeat(server, clock=clock)


async def put(h, name, value):
    return await h.ledger.request("setting.set", {"name": name, "value": value}, OPERATOR)


async def rows(h, sql, *params):
    return await h.store.read_feature(lambda c: [tuple(r) for r in c.execute(sql, params)])


async def seat(h, name, *, role="lead", specs=(), pane="pane_alive", card=None, status="open", dead=False,
               provider="claude"):
    """Open one seat; the returned dict carries its stream and generation."""
    row = await h.store.open_session(HOST, name, provider=provider, role=role, pane_pid="1",
                                      effective_model="model-a", effective_effort="high")
    stream, generation = f"{HOST}:{name}", row["session_generation"]

    def set_fields(conn):
        with conn:
            conn.execute("""UPDATE sessions SET pane_status=?,status_card=?,spec_ids=?,assigned_spec_id=?,
                            spec_binding_provenance=? WHERE host=? AND session_name=?""",
                         (pane, json.dumps(card) if card else None, json.dumps(list(specs)) or None,
                          specs[0] if specs else None,
                          json.dumps([{"spec_id": s, "provenance": "operator_v2"} for s in specs]),
                          HOST, name))
            if dead:
                conn.execute("UPDATE sessions SET presumed_dead_at=? WHERE host=? AND session_name=?",
                             (time.time(), HOST, name))
            if status != "open":
                conn.execute("UPDATE sessions SET status=?,closed_at=? WHERE host=? AND session_name=?",
                             (status, OLD, HOST, name))
    await h.store.submit(set_fields)
    return {"stream": stream, "generation": generation, "name": name}


async def lane(h, lane_id, specs, *, bound=None, state="active", title=None):
    def write(conn):
        with conn:
            conn.execute("""INSERT OR REPLACE INTO v2_assistant_composite_lanes(lane_id,stream_id,phase,bound_stream_id,
                            bound_generation,created_at,updated_at,work_state,members_json,title)
                            VALUES (?,?,'execution',?,?,?,?,?,?,?)""",
                         (lane_id, "fixture-chat:assistant", bound["stream"] if bound else None,
                          bound["generation"] if bound else None, OLD, OLD, state, json.dumps(list(specs)),
                          title or lane_id))
    await h.store.submit(write)


async def observe(h, statuses, *, quality="fresh", available=True):
    """statuses maps spec id to its source status."""
    def write(conn):
        from store_work_index import _state_conn
        with conn:
            for spec, status in statuses.items():
                member = {"spec_id": spec, "status": status,
                          "terminal": status if status in ("completed", "deprecated") else None,
                          "source_changed_at": OLD, "observation": {"quality": quality}, "obs_rev": 1}
                conn.execute("INSERT OR REPLACE INTO v2_work_item_observations VALUES (?,?)",
                             (spec, json.dumps({"member": member})))
            state = _state_conn(conn)
            state.update(available=available, root_configured=True, snapshot_at=OLD, last_sweep_at=OLD, error=None)
            conn.execute("INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)", (json.dumps(state),))
    await h.store.submit(write)


async def notices(h, kind="fleet_gap"):
    return await h.store.read_feature(lambda c: [dict(r) | {"meta": json.loads(r["metadata"])} for r in c.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind=? ORDER BY rowid", (kind,))])


async def episodes(h):
    return await h.store.read_feature(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM v2_fleet_gap ORDER BY lane_id,occurrence")])


class Clock:
    def __init__(self, at=None):
        self.at = at or time.time()

    def __call__(self):
        return self.at

    def advance(self, seconds):
        self.at += seconds
        return self.at
