"""Ordered operator feed. Writers run inside the transaction that owns the change."""
from __future__ import annotations

import re

from _shared.summary_prose import plain
from _shared.work_goals import goal_id

ITEM_KINDS = ("item_done", "item_blocked", "item_unblocked", "item_waiting")


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_work_lane_updates (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, update_id TEXT UNIQUE NOT NULL,
        lane_id TEXT NOT NULL, goal_id TEXT, spec_id TEXT, kind TEXT NOT NULL,
        text TEXT NOT NULL, ts TEXT NOT NULL, until TEXT, seen_mark INTEGER,
        superseded INTEGER NOT NULL DEFAULT 0)""")
    if not any(row[1] == "thread_id" for row in conn.execute("PRAGMA table_info(v2_work_lane_updates)")):
        conn.execute("ALTER TABLE v2_work_lane_updates ADD COLUMN thread_id TEXT")
    for name, keys in (("lane", "lane_id,seq"), ("goal", "lane_id,goal_id,seq"), ("item", "spec_id,seq")):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_lane_updates_{name} ON v2_work_lane_updates({keys})")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_lane_updates_new ON v2_work_lane_updates(lane_id,seq) "
                 "WHERE seen_mark IS NULL AND superseded=0")


def append(conn, key, lane, goal, kind, text, stamp, *, spec=None, until=None, thread=None):
    if spec and len(text) > 160:
        space = text.rfind(" ", 0, 160)
        text = text[:space if space > 0 else 159].rstrip() + "…"
    conn.execute("""INSERT INTO v2_work_lane_updates(update_id,lane_id,goal_id,kind,text,ts,spec_id,until,thread_id)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (key, lane, goal, kind, text, stamp, spec, until, thread))


def item_change(conn, key, lane, transition, record, stamp):
    prior, after = transition["prior"]["status"], transition["next"]
    stage = after["status"]
    if not prior or prior == stage or stage == "deprecated":
        return
    spec = transition["spec_id"]
    title = record.get("title") or spec
    if stage == "completed":
        kind, text = "item_done", after.get("status_line") or title
    elif stage == "blocked":
        kind, text = "item_blocked", after.get("blocked_line") or f"{title} is blocked"
    elif prior == "blocked":
        kind, text = "item_unblocked", f"{title} is no longer blocked"
    else:
        return
    append(conn, key, lane, goal_id(record["_epic"]), kind, text, stamp, spec=spec)


def wait_change(conn, spec, member, lane, reason, until, stamp, renew):
    date = until[:10]
    if renew:
        conn.execute("""UPDATE v2_work_lane_updates SET until=? WHERE seq=(
            SELECT max(seq) FROM v2_work_lane_updates WHERE spec_id=? AND kind='item_waiting')""", (date, spec))
    elif lane:
        # Clear and re-register can share a millisecond. The preceding item key distinguishes spells.
        prior = conn.execute("SELECT max(seq) FROM v2_work_lane_updates WHERE spec_id=?", (spec,)).fetchone()[0]
        conn.execute("UPDATE v2_work_lane_updates SET superseded=1 WHERE kind='item_blocked' AND seq=?", (prior,))
        text = reason if not plain(reason) else f"{member.get('title') or spec} is waiting"
        append(conn, f"wait:{spec}:{stamp}:{prior or 0}", lane, member["goal_id"], "item_waiting", text, stamp,
               spec=spec, until=date)


def goals(conn, *, state=None):
    if state is None:
        from store_work_index import _state_conn
        state = _state_conn(conn)
    return {goal_id(identity): record["facts"]
            for identity, record in state.get("goal_observations", {}).items()
            if record.get("facts") and record.get("quality") != "missing"}


def _invalid():
    from sessions import VerbError
    raise VerbError("work_lanes_invalid", "invalid lane update selector")


def _lane(conn, lane):
    if not isinstance(lane, str) or not conn.execute(
            "SELECT 1 FROM v2_assistant_composite_lanes WHERE lane_id=? AND work_state IS NOT NULL",
            (lane,)).fetchone():
        _invalid()


def _seq(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def mark(conn, msg):
    if "update_ids" in msg:
        ids = msg["update_ids"]
        if ("scope" in msg or "through" in msg or not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or not all(isinstance(key, str) and key.strip() for key in ids)):
            _invalid()
        where, values = "update_id IN (" + ",".join("?" for _ in ids) + ")", ids
    else:
        scope, through = msg.get("scope"), msg.get("through")
        if not _seq(through):
            _invalid()
        where, values = "seq<=?", [through]
        if scope != "all":
            _lane(conn, scope)
            where += " AND lane_id=?"
            values.append(scope)
    counter = conn.execute("""INSERT INTO kv(k,v) VALUES('work_lane_updates.mark',1)
        ON CONFLICT(k) DO UPDATE SET v=v+1 RETURNING v""").fetchone()[0]
    changed = conn.execute(f"UPDATE v2_work_lane_updates SET seen_mark=? WHERE superseded=0 "
                           f"AND seen_mark IS NULL AND {where}", (int(counter), *values)).rowcount
    return {"type": "work_lanes.updates.seen.ok", "mark": int(counter), "marked": changed}


_SELECT = """SELECT u.seq,u.update_id,u.lane_id,l.title AS lane_title,u.goal_id,u.spec_id,u.kind,
                    u.text,u.ts,u.until,u.seen_mark,u.thread_id FROM v2_work_lane_updates u
             JOIN v2_assistant_composite_lanes l ON l.lane_id=u.lane_id WHERE u.superseded=0"""


def _wire(row, titles):
    result = dict(row, goal_title=titles.get(row["goal_id"], {}).get("title"))
    if result["thread_id"] is None:
        del result["thread_id"]
    return result


def _count(conn, lane):
    return conn.execute("SELECT count(*) FROM v2_work_lane_updates WHERE superseded=0 AND seen_mark IS NULL"
                        + (" AND lane_id=?" if lane else ""), (lane,) if lane else ()).fetchone()[0]


def page(conn, msg):
    from store_work_lanes import UPDATE_KINDS
    limit = msg.get("limit", 30)
    lane, goal, kinds = msg.get("lane_id"), msg.get("goal_id"), msg.get("kinds", [])
    if (type(limit) is not int or not 1 <= limit <= 50
            or not isinstance(kinds, list) or len(kinds) > 10 or any(k not in UPDATE_KINDS + ITEM_KINDS for k in kinds)
            or "before" in msg and (not _seq(msg["before"]) or not msg["before"])):
        _invalid()
    where, values = "", []
    if "lane_id" in msg:
        _lane(conn, lane)
        where, values = " AND u.lane_id=?", [lane]
    head = conn.execute("SELECT max(u.seq) FROM v2_work_lane_updates u WHERE u.superseded=0" + where, values).fetchone()[0]
    if "goal_id" in msg:
        if not lane or not isinstance(goal, str) or not re.fullmatch("g_[0-9a-f]{24}", goal):
            _invalid()
        where += " AND u.goal_id=?"
        values.append(goal)
    if kinds:
        where += " AND u.kind IN (" + ",".join("?" for _ in kinds) + ")"
        values.extend(kinds)
    if "before" in msg:
        where += " AND u.seq<?"
        values.append(msg["before"])
    titles = goals(conn)
    rows = [_wire(row, titles) for row in conn.execute(_SELECT + where + " ORDER BY u.seq DESC LIMIT ?",
                                                      (*values, limit + 1))]
    return {"type": "work_lanes.updates.ok", "rows": rows[:limit], "head": head or 0,
            "new_total": _count(conn, lane), "next": rows[limit - 1]["seq"] if len(rows) > limit else None}


def screens(conn, lanes, *, detail=False, state=None):
    """Use indexed latest-row seeks. Global counts and latest include lanes outside the preview."""
    titles = goals(conn, state=state)

    def latest(*ids):
        where = ("", " AND u.lane_id=?", " AND u.lane_id=? AND u.goal_id=?")[len(ids)]
        row = conn.execute(_SELECT + where + " ORDER BY u.seq DESC LIMIT 1", ids).fetchone()
        return _wire(row, titles) if row else None

    for lane in lanes:
        lid = lane["lane_id"]
        lane["_updates"] = {"updates_new": _count(conn, lid), "latest_update": latest(lid)}
        if detail:
            lane["_goal_updates"] = {gid: latest(lid, gid) for gid in map(goal_id, lane["_goals"])}
    return {"updates_new": _count(conn, None), "latest_update": latest()}
