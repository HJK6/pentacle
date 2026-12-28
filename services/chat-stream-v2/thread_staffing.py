"""One desk alert for an unstaffed open discussion, even without pending work."""

from functools import cached_property
from time import time

from account_store import AccountStore
from store_assistant_binding import _seat_conn
import store_work_lanes
import thread_leads
import thread_public_append
import thread_registry
import thread_replace
import thread_review_events
import thread_subscription
import thread_tags
import work_lane_vacancy


class Scan:
    """Share account evidence only within one read, write or delivery transaction."""

    def __init__(self, conn, ledger):
        self.conn, self.ledger = conn, ledger

    @cached_property
    def pools(self):
        runtime = getattr(self.ledger.server, "account_runtime", None)
        store = AccountStore(self.conn, getattr(runtime, "policy", {}), initialize=False)
        return {(p["provider"], p["pool_id"]): p for p in store.readback(now=time())["quota_pools"]}

    def problem(self, lead):
        """A reason confirms loss, False confirms recovery, None proves neither."""
        if not lead:
            return "No lead is assigned."
        target = lead["stream_id"], lead["generation"]
        seat = _seat_conn(self.conn, target[0]) if thread_leads.seat_active(self.conn, *target) else None
        if not seat or seat["pane_status"] == "pane_dead" or seat.get("presumed_dead_at") or seat.get("offline_since_ts"):
            return "The assigned seat is unavailable."
        if seat["pane_status"] != "pane_alive":
            return None
        account = self.conn.execute("""SELECT b.active,b.host,b.provider,b.pool_id,b.health
            FROM v2_account_session_bindings s LEFT JOIN v2_account_bindings b USING(binding_key)
            WHERE s.stream_id=? AND s.generation=?""", target).fetchone()
        if not account:
            return False  # A live legacy seat has no account attribution.
        if not account["active"] or account["provider"] != seat["provider"] or account["host"] != seat["host"]:
            return None
        if account["health"] == "auth_unhealthy":
            return "The provider refused the lead's account."
        if account["health"] != "healthy":
            return None
        pool = self.pools.get((account["provider"], account["pool_id"]))
        if not pool or not pool["fresh"]:
            return None
        reading = pool["observation"]
        if reading.get("ordinary_usage_allowed") is False:
            return "The provider refused ordinary usage."
        # Model-specific limits and extra billing buckets don't establish
        # that the lead has lost access to ordinary turns.
        if reading.get("ordinary_usage_allowed") is True:
            return False
        limits = [w["pct"] for key, w in reading["windows"].items()
                  if key in {"weekly", "five_hour", "seven_day"} or key.startswith("codex:")]
        if not limits:
            return None
        if 100 in limits:
            return "The lead's account is out of usage."
        return False

    @cached_property
    def enabled(self):
        return "thread" in thread_tags.routing_kinds(self.conn)

    def incident(self, thread):
        conn, ledger = self.conn, self.ledger
        if not self.enabled:
            return
        if thread_replace.pending(conn, thread):
            return  # The replacement finds the next lead or asks the desk itself.
        try:
            if not thread_review_events.visible(conn, ledger, thread):
                return
            lead = thread_leads.current_assignment(conn, thread)
        except thread_leads.ThreadLeadError:
            return
        if not lead and store_work_lanes.open_accountable_lane_conn(conn, thread):
            return  # The lane vacancy worker already owns this loss.
        reason = self.problem(lead)
        if reason is None:
            return
        episode = lead["assignment_sequence"] if lead else conn.execute("""SELECT max(sequence)
            FROM v2_thread_events WHERE thread_id=? AND operation IN
            ('opened','lead_cleared','reopened','merge_undo_open')""", (thread,)).fetchone()[0]
        base = f"{work_lane_vacancy.ASSIGNMENT}{thread}:{episode}"
        identity = work_lane_vacancy.incident_id(conn, base)
        if not reason:
            return base, identity, episode, None
        try:
            thread_public_append.desk_cleanup_sources(conn, ledger, thread)
        except ValueError:
            return
        desk = thread_subscription._desk_recipient(conn, ledger.composite, filing_required=False)
        body = (f"Thread {thread} needs an assignee. {reason} Check the assignment and arrange a successor. "
                "The successor must read pending requests and verify prior results before continuing.\n"
                f"agent-orch thread-ledger thread show {thread} --json")
        return base, identity, episode, (identity, desk, body)

    def changes(self):
        if not self.enabled:
            return
        rows = self.conn.execute(thread_registry.CURRENT, (self.ledger.composite_stream,))
        for row in rows:
            if row["state"] != "open":
                continue
            incident = self.incident(row["thread_id"])
            if incident:
                base, identity, episode, decision = incident
                sent = self.conn.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (identity,)).fetchone()
                if (sent and not decision) or (not sent and decision and decision[1]):
                    yield base, episode, decision
