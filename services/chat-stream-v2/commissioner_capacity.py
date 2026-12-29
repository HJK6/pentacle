"""Atomic commissioner admission and advisory capacity readback."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import time

from _shared.spawn_profiles import SpawnProfileError, max_live_seats_per_commissioner
from account_pool_control import operator
from sessions import VerbError
from store_assistant_binding import _seat_conn

VERB = "spawn.capacity"
LIMIT_CODE = "commissioner_live_seat_limit"
log = logging.getLogger("chat_streamd_v2.commissioner_capacity")


def _stream_id(value):
    if isinstance(value, str):
        host, _, name = value.partition(":")
        if host and name:
            return value
    return ""


def _limit():
    try:
        return max_live_seats_per_commissioner()
    except SpawnProfileError as exc:
        raise VerbError(exc.code, str(exc)) from exc


def _live_count(conn, commissioner, now):
    return conn.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT host, session_name FROM sessions
            WHERE commissioner_stream_id=? AND status='open'
            UNION
            SELECT host, session_name FROM v2_stream_reservations
            WHERE commissioner_stream_id=?
              AND (expires_at>=? OR tmux_created=1 OR payload IS NOT NULL)
        )
        """,
        (commissioner, commissioner, now),
    ).fetchone()[0]


def refusal_readback(row):
    if row.get("state") == "release_blocked" and row.get("outcome_json"):
        outcome = json.loads(row["outcome_json"])
        if outcome.get("error_code") in (LIMIT_CODE, "wip_cap_exceeded", "wip_override_denied", "assistant_ruling_intent_corrupt"):
            return outcome
    return {}


class CommissionerCapacity:
    def __init__(self, server):
        self.server = server

    async def home_launch(self, msg):
        return await self.server.thread_ledger.write(lambda conn: self._check_home_launch(conn, msg))

    def _check_home_launch(self, conn, msg):
        import home_discussion
        return home_discussion.check_launch(conn, self.server, msg)

    def prepare_claim(self, msg, *, target_role, restore_generation):
        auth = msg.get("_auth_context") or {}
        scheduled = auth.get("service_authenticated") and auth.get("service_actor") == "daemon:scheduler"
        verified = auth.get("token_verified") and bool(auth.get("session_generation"))
        actor = _stream_id(auth.get("stream_id"))
        commissioner = actor if verified or (scheduled and actor) else _stream_id(msg.get("parent_stream_id"))
        generation = auth.get("session_generation") if verified else None
        direct_operator = operator(auth)
        limit = _limit()
        predecessor = _stream_id(msg.get("handoff_from_stream_id")) if msg.get("handoff") else ""

        def check(conn, now):
            if auth.get("service_authenticated") and auth.get("service_actor") == "daemon:home-discussion":
                self._check_home_launch(conn, msg)
                # The operator's own idea, one planner each. It is charged to the desk, never refused.
                return commissioner
            starts = getattr(getattr(self.server, "spawnctl", None), "start_threads", None)
            if starts is not None:
                starts.check_claim(conn, msg, msg.get("_commission_binding"))
            runtime = getattr(self.server, "account_runtime", None)
            if restore_generation or (predecessor and self._protected_handoff(
                conn, runtime, predecessor, commissioner, generation, direct_operator, target_role
            )):
                return ""
            if not commissioner or not limit or direct_operator:
                return commissioner
            if generation and runtime and (commissioner, generation) in runtime._cap_exemptions_conn(conn):
                return commissioner
            count = _live_count(conn, commissioner, now)
            if count >= limit:
                fields = {"commissioner_stream_id": commissioner, "live_count": count, "limit": limit}
                raise VerbError(
                    LIMIT_CODE,
                    f"{commissioner} has {count} live seats (limit {limit}). "
                    f"Wait until the count falls below {limit}, then retry.",
                    retryable=True, **fields,
                )
            return commissioner

        return check

    async def pane_collision_before_refusal(self, exc, *, tmux, host, name, request_id):
        if not isinstance(exc, VerbError) or exc.code != LIMIT_CODE:
            return False
        # A full bucket denies the writer claim without proving that tmux has
        # no older pane of this name. Only a confirmed collision takes priority.
        try:
            if await tmux.has_session(name):
                return True
        except VerbError:
            pass
        log.info("%s %s", LIMIT_CODE, json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "code": LIMIT_CODE, "request_id": request_id, "target_host": host,
            "commissioner_stream_id": exc.extra["commissioner_stream_id"],
            "live_count": exc.extra["live_count"], "limit": exc.extra["limit"],
        }, separators=(",", ":")))
        return False

    def _protected_handoff(self, conn, runtime, predecessor, commissioner, generation, direct_operator, role):
        source = _seat_conn(conn, predecessor)
        if not source or source.get("status") != "open":
            return False
        source_generation = source.get("session_generation")
        if not source_generation or not (direct_operator or (predecessor, source_generation) == (commissioner, generation)):
            return False
        policy = getattr(self.server.sessions, "assistant", None)
        return bool(
            (policy and policy.protects(source) and role == source.get("role"))
            or (runtime and (predecessor, source_generation) == runtime._primary_pair_conn(conn))
        )

    async def capacity(self, msg):
        auth = msg.get("_auth_context") or {}
        if "commissioner_stream_id" in msg:
            if not operator(auth):
                raise VerbError("operator_required", "Explicit commissioner inspection requires direct operator authority.")
            commissioner = _stream_id(msg["commissioner_stream_id"])
        else:
            commissioner = _stream_id(auth.get("stream_id")) if (
                auth.get("token_verified") and auth.get("session_generation")
            ) else ""
        if not commissioner:
            raise VerbError("commissioner_required", "Use a verified seat or specify a host-qualified commissioner.")
        if self.server.store is None:
            raise VerbError("store_unavailable", "Commissioner capacity is unavailable.")
        await self.server.spawn_ready.wait()
        limit = _limit()

        def snapshot(conn):
            return {"commissioner_stream_id": commissioner,
                    "live_count": _live_count(conn, commissioner, time.time()), "limit": limit}

        return {"type": f"{VERB}.ok", "ok": True, **await self.server.store.read_feature(snapshot)}
