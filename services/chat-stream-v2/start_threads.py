"""Every agent the front desk starts names its thread, or no thread with a reason.

The start path asks through ``SpawnCtl.start_threads`` and the Store counts through
``Store.on_spawn_delivered``; main wires both.
"""
import json
import logging
import sqlite3

from retention import RetentionError
from sessions import VerbError
from store import FeatureReadTimeout
import thread_direct
import thread_home
import thread_lifecycle
import thread_tags as tags

REASON_MAX = 1024
FIELDS = ("thread_id", "no_thread_reason")
FORMS = '--thread <thread-id> or --no-thread "<reason>"'
log = logging.getLogger("pentacle.start_threads")


def initialize(conn):
    # One row per launched seat whose start gave a choice. A resume rewrites the seat's spawn outcome.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_start_threads (
        host TEXT NOT NULL, session_name TEXT NOT NULL, request_id TEXT NOT NULL,
        front_desk INTEGER NOT NULL, thread_id TEXT, no_thread_reason TEXT, launched_at TEXT NOT NULL,
        PRIMARY KEY(host, session_name, request_id),
        CHECK((thread_id IS NULL) != (no_thread_reason IS NULL)))""")


def choice(values):
    """The given fields. A blank one is given, and then refused."""
    return {key: values[key] for key in FIELDS if values.get(key) is not None}


def ordinary(conn, stream, thread_id):
    return (conn.execute("SELECT 1 FROM v2_threads WHERE thread_id=? AND stream_id=?", (thread_id, stream)).fetchone()
            is not None and not thread_home.protected(conn, thread_id) and thread_direct.audience(conn, thread_id) is None)


def asked_back(conn, stream, key, thread_id):
    """A closed thread gets its next agent before it reopens. Only an operator's Home message sent after the closing asks for it."""
    import assistant_owed
    try:
        asked = assistant_owed.operator_route(conn, stream, key) and assistant_owed.route(conn, stream, key)["created_at"]
    except RetentionError:
        return False
    if not asked or not ordinary(conn, stream, thread_id):
        return False
    last = conn.execute(f"""SELECT operation,created_at FROM v2_thread_events WHERE thread_id=?
        AND operation IN ({thread_lifecycle.STATE_EVENTS}) ORDER BY sequence DESC LIMIT 1""", (thread_id,)).fetchone()
    return last["operation"] in ("finished", "parked", "merge_undo_finished") and asked > last["created_at"]


def project(row):
    """Show a schedule's stored choice under the names the caller gave it."""
    row.update(choice(json.loads(row.pop("start_thread_json", None) or "{}")))


def origin_error():
    return VerbError("home_work_requires_thread",
                     "Give an active work item or the original Home message and its open discussion.")


def _work(msg):
    from spawnctl import SpawnCtl
    from store import normalize_spec_ids
    # The service gives an otherwise empty provision a default roster title.
    empty = msg.get("objective_source") == "derived" and msg.get("objective") == "New session"
    # A visible roleless standby chat may have a roster label. With no
    # task, prompt or command its first work send still needs an origin.
    empty = empty or (not msg.get("role") and msg.get("visibility") == "default")
    # A schedule without an explicit item would acquire the owner's portfolio.
    return (msg.get("type") in ("schedule.insert", "schedule.recurring.create", "schedule.recurring.update")
            or bool(msg.get("objective") and not empty) or bool(str(msg.get("command") or "").strip())
            or SpawnCtl._prompt_requested(msg) or bool(normalize_spec_ids(msg.get("spec_ids"), msg.get("spec_id"))))


def _started(binding, scheduled=False):
    from work_attendance import WORKING_STATUSES
    assigned = binding.get("assigned_spec_id")
    if not assigned or not any(row.get("spec_id") == assigned and row.get("provenance") == "spawn_explicit"
                               for row in binding.get("spec_binding_provenance", ())):
        return False
    if scheduled:
        return True  # The schedule was accepted with this item. It runs until it is paused or removed, wherever the item stands.
    try:
        return binding.spec_view.read_spec_status(assigned) in WORKING_STATUSES
    except (AttributeError, ValueError):
        return False


class StartThreads:
    def __init__(self, ledger):
        self.ledger = ledger

    def _commission(self, msg):
        from spawnctl import front_desk_commission
        # A predecessor name alone does not engage the successor launch path.
        if msg.get("handoff_from_stream_id") and not msg.get("handoff"):
            msg = {**msg, "handoff_from_stream_id": None}
        return front_desk_commission(msg, getattr(self.ledger, "composite", None))

    def _check_origin(self, conn, msg, binding=None, scheduled=False):
        """A citation always needs its own proof, even alongside an active spec."""
        if tags.setting(conn, tags.HOME_ROUTE) != "on":
            return
        if "home_message_id" in msg:
            import home_handover
            key, thread = msg["home_message_id"], msg.get("thread_id")
            if not isinstance(key, str) or not key.strip() or not isinstance(thread, str):
                raise origin_error()
            try:
                home_handover.require_work(conn, self.ledger.composite_stream, key, thread)
            except ValueError:
                if not asked_back(conn, self.ledger.composite_stream, key, thread):
                    raise origin_error() from None
        elif _work(msg) and (binding is None or not _started(binding, scheduled)):
            raise origin_error()

    def check_claim(self, conn, msg, binding):
        """Under the reservation lock, before capacity exemptions or any pane."""
        auth = msg.get("_auth_context") or {}
        scheduled = bool(auth.get("service_authenticated"))
        if scheduled:
            kept = msg.get("_start_thread") or {}
            if auth.get("service_actor") != "daemon:scheduler" or not kept.get("front_desk") or msg.get("handoff"):
                return
            msg = {**msg, **kept}
        elif not auth.get("ruled_release") and not self._commission(msg):
            return
        if msg.get("_without_advisor"):
            from assistant_lane_rulings import advisor_never_chosen_conn
            if not advisor_never_chosen_conn(conn):
                raise VerbError("spawn_advisor_chosen", "An advisor was chosen meanwhile. Send the start again.", retryable=True)
        self._check_origin(conn, msg, binding, scheduled)

    async def refusal(self, msg, schedule=None):
        """The request-time check. ``schedule`` is the stored row an edit changes."""
        if "_start_thread" in msg or (msg.get("_auth_context") or {}).get("ruled_release"):
            return None  # Asked when it was scheduled or held.
        given = choice(msg)
        prior = json.loads((schedule or {}).get("start_thread_json") or "{}")
        desk = self._commission(self._edit(msg, schedule))
        if not given and self.ledger.start_required and not choice(prior) and desk:
            return VerbError("spawn_thread_required", f"A front desk start names its thread: give {FORMS}.")
        if len(given) > 1:
            return VerbError("spawn_thread_invalid", f"Give {FORMS}, not both.")
        if "home_message_id" in prior and msg.get("home_message_id", prior["home_message_id"]) != prior["home_message_id"]:
            return origin_error()
        origin = {**msg, **(given or choice(prior))}
        if "home_message_id" in prior:
            origin["home_message_id"] = prior["home_message_id"]
        # The normal work-link check handles explicit items. In particular, a
        # planner or a promptless work start may not use its assignment waiver
        # as proof. Schedule edits retain the previously admitted assignment.
        from spawnctl import front_desk_exemption
        from store import normalize_spec_ids
        explicit = normalize_spec_ids(msg.get("spec_ids"), msg.get("spec_id"))
        missing = (not explicit and (not schedule or "spec_ids" in msg or "spec_id" in msg)
                   and (str(msg.get("type")).startswith("schedule.")
                        or front_desk_exemption(msg, getattr(self.ledger, "composite", None))))
        if (desk or prior.get("front_desk")) and ("home_message_id" in origin or missing):
            try:
                await self.ledger.store.read_feature(lambda conn: self._check_origin(conn, origin), slow=True)
            except VerbError as error:
                return error
            except (FeatureReadTimeout, sqlite3.Error, OSError):
                return VerbError("thread_ledger_unavailable", "The thread could not be checked. Retry.", retryable=True)
        if not given:
            return None
        if "no_thread_reason" in given:
            reason = given["no_thread_reason"]
            if not isinstance(reason, str) or not reason.strip() or len(reason) > REASON_MAX:
                return VerbError("spawn_thread_invalid", f"--no-thread takes a reason of 1 to {REASON_MAX} characters.")
            return None
        thread_id, stream = given["thread_id"], self.ledger.composite_stream
        if isinstance(thread_id, str) and tags.THREAD_ID.fullmatch(thread_id):
            try:
                if await self.ledger.store.read_feature(lambda conn: ordinary(conn, stream, thread_id)):
                    return None
            except (FeatureReadTimeout, sqlite3.Error, OSError):
                log.exception("subsystem=start_threads action=thread_read_failed")
                return VerbError("thread_ledger_unavailable", "The thread could not be checked. Retry.", retryable=True)
        return VerbError("spawn_thread_invalid", "--thread takes the id of an existing ordinary thread, not the Home "
                                                 "thread or the thread of a direct chat.")

    @staticmethod
    def _edit(msg, schedule):
        # An edit does not repeat that its schedule is a hand-over.
        return {**msg, "handoff": bool(schedule.get("handoff_from_stream_id"))} if schedule else msg

    def record(self, msg, schedule=None):
        """What the start keeps of its choice, and whether it is the front desk's; None without a choice."""
        if "_start_thread" in msg:
            return msg["_start_thread"] if choice(msg["_start_thread"]) else None
        given = choice(msg)
        prior = json.loads((schedule or {}).get("start_thread_json") or "{}")
        if "home_message_id" in msg:
            given = given or choice(prior)
        if not given and msg.get("type") not in {"schedule.insert", "schedule.recurring.create"}:
            return None
        # Only a front desk start is ever held for a ruling.
        desk = bool((msg.get("_auth_context") or {}).get("ruled_release")) or self._commission(self._edit(msg, schedule))
        if schedule and not desk:
            desk = self._desk_schedule(schedule)
        if not given and not desk:
            return None
        if desk and ("home_message_id" in msg or "home_message_id" in prior):
            given["home_message_id"] = msg.get("home_message_id", prior.get("home_message_id"))
        return {"front_desk": desk, **given}

    def _desk_schedule(self, schedule):
        if schedule.get("start_thread_json"):
            return json.loads(schedule["start_thread_json"])["front_desk"]
        composite = self.ledger.composite
        return bool(composite is not None and composite.enabled and composite.config.direct_primary
                    and not schedule.get("handoff_from_stream_id")
                    and schedule.get("created_by_stream_id") == composite.config.direct_primary_stream_id)

    @staticmethod
    def launched(conn, host, session_name, request_id, kept):
        """Runs in the transaction that records the delivered start, and never fails it."""
        try:
            conn.execute("""INSERT OR IGNORE INTO v2_start_threads
                (host,session_name,request_id,front_desk,thread_id,no_thread_reason,launched_at) VALUES (?,?,?,?,?,?,?)""",
                         (host, session_name, request_id, int(kept["front_desk"]), kept.get("thread_id"),
                          kept.get("no_thread_reason"), tags.timestamp()))
        except Exception:
            log.exception("subsystem=start_threads action=count_failed stream=%s:%s", host, session_name)

    async def settled(self, host, session_name, kept):
        """A start is saved in the chat before it counts as delivered. Only now is a thread's start known to be private.

        Clients get the same event again with its mark, and the session summary forgets the text. Never fails the start."""
        if not (kept and kept.get("front_desk") and kept.get("thread_id")):
            return
        server, stream = self.ledger.server, f"{host}:{session_name}"
        try:
            row = await server.store.read_feature(lambda conn: conn.execute(
                """SELECT t.event_id FROM sessions s JOIN session_event_tail t
                       ON t.stream_id=? AND t.session_created_at=s.created_at
                   WHERE s.host=? AND s.session_name=? AND json_extract(t.event_json,'$.kind') IN ('USER','TELL')
                   ORDER BY t.event_id LIMIT 1""", (stream, host, session_name)).fetchone())
            event = row and await server.store.fetch_projected_session_event(stream, row["event_id"])
            if event and event["raw"].get("private_thread_start"):
                server.sessions.drop_message_summary(stream, row["event_id"])
                await server.broadcast({"type": "chat.event", "event": event})
                await server.sessions.emit_inventory(immediate=True)
        except Exception:
            log.exception("subsystem=start_threads action=hide_start_failed stream=%s", stream)


def audit(conn, since=None):
    starts = [{"launched_at": row["launched_at"], "stream_id": f"{row['host']}:{row['session_name']}",
               "reason": row["no_thread_reason"]} for row in conn.execute(
        """SELECT * FROM v2_start_threads WHERE front_desk=1 AND no_thread_reason IS NOT NULL AND launched_at>=?
           ORDER BY launched_at,host,session_name""", (since or "",))]
    return {"total": len(starts), "starts": starts}


def audit_lines(found):
    return [f"front desk starts without a thread {found['total']}",
            *(f"  {row['launched_at']} {row['stream_id']} — {' '.join(row['reason'].split())}" for row in found["starts"])]


def desk_send_guard(composite, msg):
    """A work send to a provisioned but empty seat is its first commission."""
    auth = msg.get("_auth_context") or {}
    if not (auth.get("token_verified") and composite and composite.enabled and composite.config.direct_primary):
        return None
    actor = auth["stream_id"]
    if not auth.get("ruled_release") and (actor, auth.get("session_generation")) != (
            composite.config.direct_primary_stream_id, composite.config.direct_primary_generation):
        return None

    def guard(conn, target, request, *, claim=False):
        from store_specs import session_row_conn, effective_assignment
        import home_handover
        if not home_handover.routes._installed(conn) or tags.setting(conn, tags.HOME_ROUTE) != "on":
            return
        if "home_message_id" in msg:
            try:
                home_handover.require_work(conn, composite.config.stream_id, msg["home_message_id"],
                                           msg.get("thread_id") or "")
            except ValueError:
                raise origin_error() from None
            return
        host, name = target.split(":", 1)
        seat = session_row_conn(conn, host, name)
        if (not seat or seat.get("commissioner_stream_id") != actor
                or seat.get("commissioner_generation") != seat.get("session_generation")
                or not conn.execute("""SELECT 1 FROM v2_spawn_outcomes WHERE host=? AND session_name=?
                    AND state='delivered' AND reason='not_requested'""", (host, name)).fetchone()):
            return
        assigned = effective_assignment(seat)
        if assigned and any(r.get("spec_id") == assigned and r.get("provenance") == "spawn_explicit"
                            for r in seat.get("spec_binding_provenance", ())):
            from assistant_lane_rulings import _work_item
            from work_attendance import WORKING_STATUSES
            if _work_item(assigned)[0]["status"] in WORKING_STATUSES:
                return
        raise origin_error()

    return guard
