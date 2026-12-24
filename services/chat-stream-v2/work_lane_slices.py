"""Optional lane-scoped goal groups. All writes share the lane or index transaction."""
import unicodedata
import uuid

from _shared.work_goals import goal_id


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_work_slices (
        slice_id TEXT PRIMARY KEY, lane_id TEXT NOT NULL, name TEXT NOT NULL, folded TEXT NOT NULL,
        UNIQUE(lane_id, folded), UNIQUE(lane_id, slice_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_work_slice_links (
        lane_id TEXT NOT NULL, goal_id TEXT NOT NULL, slice_id TEXT NOT NULL,
        verified INTEGER NOT NULL CHECK(verified IN (0,1)), PRIMARY KEY(lane_id, goal_id),
        FOREIGN KEY(lane_id, slice_id) REFERENCES v2_work_slices(lane_id, slice_id))""")
    # Keep audit/replay out of the activity stream and its front desk freshness clock.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_work_slice_events (
        event_id TEXT PRIMARY KEY, lane_id TEXT NOT NULL, actor_stream_id TEXT NOT NULL,
        actor_generation TEXT NOT NULL, expected_lane_version INTEGER NOT NULL,
        payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL, created_at TEXT NOT NULL)""")
    # A legacy daemon still runs the database triggers. Only an index writer
    # maintaining links holds this marker, entirely inside its write transaction.
    conn.execute("CREATE TABLE IF NOT EXISTS v2_work_slice_writer (singleton INTEGER PRIMARY KEY)")
    for verb in ("INSERT", "UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS v2_work_slice_guard_{verb}
            AFTER {verb} ON v2_work_index_state WHEN NOT EXISTS (SELECT 1 FROM v2_work_slice_writer)
            BEGIN UPDATE v2_work_slice_links SET verified=0 WHERE verified=1; END""")


def reconcile(conn, state):
    """Detach confirmed departures. Never promote an unverified link during recovery."""
    if not state.get("available"):
        return
    links = conn.execute("SELECT lane_id, goal_id FROM v2_work_slice_links WHERE verified=1").fetchall()
    if not links:
        return
    current = {goal_id(epic): record for epic, record in state["goal_observations"].items()}
    for lane, wire in links:
        record = current.get(wire, {})
        quality = record.get("quality")
        # Pending facts also come from a fresh unique charter. Only the
        # destination lane's adoption is outstanding, not the source move.
        placement = record if quality == "fresh" else record.get("pending")
        moved = placement and placement["facts"].get("lane_id") != lane
        missing = quality == "missing" and not state.get("goal_source_errors")
        if moved or missing:
            conn.execute("DELETE FROM v2_work_slice_links WHERE lane_id=? AND goal_id=?", (lane, wire))


def detail(conn, lane_id):
    # Creation order, which the apps draw as is: a rename keeps the row, a new slice gets the next rowid.
    records = [dict(row) for row in conn.execute(
        "SELECT lane_id,slice_id,name FROM v2_work_slices WHERE lane_id=? ORDER BY rowid", (lane_id,))]
    links = dict(conn.execute("SELECT goal_id,slice_id FROM v2_work_slice_links WHERE lane_id=? AND verified=1",
                              (lane_id,)))
    return {"slices": records, "slice_links": links}


def _name(raw, limit):
    if (not isinstance(raw, str) or not 1 <= len(raw.strip()) <= limit
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in raw)):
        raise ValueError("work_lane_slice_name_invalid")
    return raw.strip()


def _place(conn, lane_id, wire, sid):
    from store_work_index import _state_conn
    state = _state_conn(conn)
    matches = [record for epic, record in state.get("goal_observations", {}).items() if goal_id(epic) == wire]
    if (not state.get("available") or state.get("goal_source_errors") or len(matches) != 1
            or matches[0].get("quality") != "fresh" or matches[0]["facts"].get("lane_id") != lane_id):
        raise ValueError("work_lane_slice_goal_unresolved")
    if sid is None:
        conn.execute("DELETE FROM v2_work_slice_links WHERE lane_id=? AND goal_id=?", (lane_id, wire))
    else:
        conn.execute("INSERT INTO v2_work_slice_links(lane_id,goal_id,slice_id,verified) VALUES (?,?,?,1) "
                     "ON CONFLICT(lane_id,goal_id) DO UPDATE SET slice_id=excluded.slice_id,verified=1",
                     (lane_id, wire, sid))


_FIELDS = {"create": {"name"}, "rename": {"slice_id", "name"}, "remove": {"slice_id"},
           "set": {"goal_id", "slice_id"}}


def apply(conn, lane_id, payload, limit):
    action = payload.get("action")
    if not isinstance(action, str) or action not in _FIELDS or set(payload) != _FIELDS[action] | {"action"}:
        raise ValueError("work_lane_payload_invalid")
    sid = payload.get("slice_id")
    if action == "create":
        sid = "sl-" + uuid.uuid4().hex
    elif not (action == "set" and sid is None):
        if not isinstance(sid, str) or not conn.execute(
                "SELECT 1 FROM v2_work_slices WHERE lane_id=? AND slice_id=?", (lane_id, sid)).fetchone():
            raise ValueError("work_lane_slice_not_found")
    if action == "set":
        _place(conn, lane_id, payload["goal_id"], sid)
    elif action == "remove":
        conn.execute("DELETE FROM v2_work_slice_links WHERE lane_id=? AND slice_id=?", (lane_id, sid))
        conn.execute("DELETE FROM v2_work_slices WHERE lane_id=? AND slice_id=?", (lane_id, sid))
    else:
        name = _name(payload["name"], limit)
        if conn.execute("SELECT 1 FROM v2_work_slices WHERE lane_id=? AND folded=? AND slice_id<>?",
                        (lane_id, name.casefold(), sid)).fetchone():
            raise ValueError("work_lane_slice_name_conflict")
        if action == "create":
            conn.execute("INSERT INTO v2_work_slices(slice_id,lane_id,name,folded) VALUES (?,?,?,?)",
                         (sid, lane_id, name, name.casefold()))
        else:
            conn.execute("UPDATE v2_work_slices SET name=?,folded=? WHERE lane_id=? AND slice_id=?",
                         (name, name.casefold(), lane_id, sid))
        payload = dict(payload, name=name)
    return dict(payload, slice_id=sid)
