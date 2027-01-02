"""Where each open agent belongs, for a page that shows them all: its lane, its roles, its lead and what holds it.

The lanes pass works it out for all open agents at once. A row only looks it up, and a block never outlives its run."""
import json
import logging

from _shared.notifications_store import NotificationStoreNotStarted
import account_pool_control
from account_store import AccountStore
from store_specs import effective_assignment
from store_work_index import effective_membership_ids_conn
from store_work_lanes import OPEN_WORK_STATES
from thread_leads import _CURRENT as CURRENT_LEADS

LIMITED = {"account_pool_blocked", "account_pool_cap_reached"}
SEATS = """SELECT s.host || ':' || s.session_name AS stream_id, g.generation, s.provider, s.role, s.phase, s.parent_stream_id,
        s.spec_id, s.spec_ids, s.assigned_spec_id, s.account_binding
    FROM sessions s JOIN v2_session_generations g USING(host,session_name) WHERE s.status='open'"""
LANES = f"""SELECT lane_id,bound_stream_id,bound_generation FROM v2_assistant_composite_lanes
    WHERE work_state IN ({','.join('?' * len(OPEN_WORK_STATES))}) ORDER BY lane_id DESC"""
#: Each current thread lead with the lane its thread is filed in last.
THREADS = f"""SELECT c.lead_stream_id, c.lead_generation, (SELECT g.target_id FROM v2_thread_tags g
        WHERE g.subject_kind='thread_event' AND g.subject_stream='' AND g.subject_id=CAST((SELECT max(f.sequence)
            FROM v2_thread_events f WHERE f.thread_id=c.thread_id AND f.operation='filed') AS TEXT)
        AND g.target_kind='lane' AND g.retired_at IS NULL ORDER BY g.id LIMIT 1)
    FROM ({CURRENT_LEADS}) c ORDER BY c.thread_id"""
REVIEWS = """SELECT q.reviewer, q.generation FROM v2_qa_commissions q WHERE q.report_id IS NULL AND NOT EXISTS (
    SELECT 1 FROM v2_reports r WHERE r.from_stream_id=q.reviewer AND r.msg_id=q.msg_id
        AND r.session_generation=q.generation AND r.status!='progress')"""
log = logging.getLogger(__name__)


class AgentPlacement:
    def __init__(self, store, sessions, *, desk, questions, rulings=None, accounts=None):
        self.store, self.sessions, self.desk, self.questions = store, sessions, desk, questions
        self.rulings, self.accounts = rulings, accounts
        self._blocks = {}

    def show(self, rows):
        """Memory only: rows are built far more often than a list is sent."""
        for row in rows:
            generation, block = self._blocks.get(row["stream_id"], (None, None))
            if block and generation == row.get("session_generation"):
                row["atrium"] = block
        return rows

    async def refresh(self):
        """Called from the lanes pass, which never fails because of this. What cannot be read keeps its last blocks."""
        try:
            waiting = {(q["producer_stream_id"], q["producer_session_generation"]) for q in await self.questions()}
            desk, capacity = self.desk(), {row["stream_id"] for row in self.sessions.lane_presence()
                                           if (row.get("capacity_retry") or {}).get("state") not in (None, "held")}
            blocks = await self.store.read_feature(lambda conn: self._read(conn, desk, capacity, waiting))
            if blocks != self._blocks:
                self._blocks = blocks
                await self.sessions.emit_inventory()
        except NotificationStoreNotStarted:  # The service is still starting. The next pass asks again.
            return
        except Exception:  # noqa: BLE001 - the next pass repeats it
            log.warning("agent placement not refreshed", exc_info=True)

    def _read(self, conn, desk, capacity, waiting):
        seats = {row["stream_id"]: dict(row) for row in conn.execute(SEATS)}
        open_lanes = conn.execute(LANES, OPEN_WORK_STATES).fetchall()
        led = {(stream, generation): lane for lane, stream, generation in open_lanes}  # The smallest lane ID comes last and stays.
        membership, of_item, threads = effective_membership_ids_conn(conn)["membership"], {}, {}
        for lane, *_ in open_lanes:
            for item in membership[lane]:
                of_item.setdefault(item, set()).add(lane)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_threads'").fetchone():
            for stream, generation, home in conn.execute(THREADS):
                threads[stream, generation] = threads.get((stream, generation)) or home
        advisors, readers = self._advisors(conn) - {desk}, {tuple(row) for row in conn.execute(REVIEWS)}
        limited, names, lanes = self._limited(conn, seats), {lane for lane, *_ in open_lanes}, {}

        def lane_of(stream):
            if stream not in seats:
                return None
            if stream not in lanes:
                lanes[stream] = None  # Parents that form a ring end here.
                key, up = (stream, seats[stream]["generation"]), lane_of(seats[stream]["parent_stream_id"])
                own, home = of_item.get(effective_assignment(seats[stream]), ()), threads.get(key)
                lanes[stream] = led.get(key) or (up if up in own else min(own, default=None)) or (home if home in names else up)
            return lanes[stream]

        blocks = {}
        for stream, seat in seats.items():
            if seat["provider"] == "composite":  # The assistant's own row. The agent bound to it carries its place.
                continue
            key = stream, seat["generation"]
            lead = seat["parent_stream_id"] if key != desk and seat["parent_stream_id"] in seats else None
            roles = [role for role, holds in (
                ("desk", key == desk), ("advisor", key in advisors), ("lane_lead", key in led), ("thread_lead", key in threads),
                ("reader", "qa" in (seat["role"], seat["phase"]) or key in readers), ("planner", seat["role"] == "planner"),
                ("helper", lead)) if holds]
            hold = ("stopped" if self.store.agents.stop(stream) else
                    "limited" if stream in capacity or stream in limited and key != desk and key not in advisors else
                    "waiting" if key in waiting else None)
            blocks[stream] = seat["generation"], {"lane_id": lane_of(stream), "roles": roles or ["worker"],
                                                  "lead_stream_id": lead, "hold": hold}
        return blocks

    def _advisors(self, conn):
        if self.rulings is None:
            return set()
        bound = self.rulings.binding_conn(conn)
        return {(bound["stream_id"], bound["generation"]),
                *map(tuple, conn.execute("SELECT stream_id,generation FROM v2_advisor_sessions WHERE ended_at IS NULL"))}

    def _limited(self, conn, seats):
        """Seats whose account is blocked or at its cap. An account that cannot be read limits nobody."""
        if self.accounts is None:
            return set()
        prefix, exception = account_pool_control.pool_key("", "")[:-1], account_pool_control.seat_key("", "")[:-1]
        pools = {tuple(key.removeprefix(prefix).split(":", 1)) for key, in conn.execute("SELECT k FROM kv WHERE k GLOB ?", (prefix + "*",))}
        if not pools:
            return set()
        accounts, now = AccountStore(conn, self.accounts.policy, initialize=False), self.accounts.clock()
        measured = {(pool["provider"], pool["pool_id"]): pool for pool in accounts.readback(now=now)["quota_pools"]}
        full = {pool for pool in pools if account_pool_control.eligibility(
            accounts, *pool, now=now, measured=measured.get(pool, {}))["code"] in LIMITED}
        exempt = {key for key, value in conn.execute("SELECT k,v FROM kv WHERE k GLOB ?", (exception + "*",))
                  if (json.loads(value) or {}).get("enabled")}
        bound = {stream: json.loads(seat["account_binding"] or "null") or {} for stream, seat in seats.items()}
        return {stream for stream, seat in seats.items() if (bound[stream].get("provider"), bound[stream].get("pool_id")) in full
                and account_pool_control.seat_key(stream, seat["generation"]) not in exempt}
