"""One-use fresh primary enrollment and the explicit upgrade path."""
from contextlib import ExitStack
import json
import sqlite3

from store_assistant_binding import _seat_conn
from store_lifecycle_authority import eligible
import thread_home
import thread_record
import thread_tags as tags

VERB = "thread_ledger.home.enroll"
BIRTH = "assistant.home.initial_store"
CHANGED = "assistant_home_binding_changed"
REVIEW = "assistant_home_review_required"
SAVED = "assistant_home_saved_choice"


def _pin(ledger, binding):
    return json.dumps([ledger.composite_stream, binding["stream_id"], binding["generation"], binding["revision"]])


def reserve(conn, ledger):
    """Keep the receipt through the bootstrap restart. It cannot follow a replacement."""
    receipt = conn.execute("SELECT v FROM kv WHERE k=?", (BIRTH,)).fetchone()
    if not receipt or not thread_home._is_primary(ledger, ledger.composite_stream):
        return False
    binding = ledger.composite.owed.binding(conn)
    pin = _pin(ledger, binding)
    if (tags.setting(conn, tags.HOME_ROUTE) != "on" or binding["source"] != "env"
            or binding["revision"] or receipt[0] not in ("new", pin)):
        conn.execute("DELETE FROM kv WHERE k=?", (BIRTH,))
        return False
    conn.execute("UPDATE kv SET v=? WHERE k=?", (pin, BIRTH))
    return True


def _validate(conn, ledger, expected, automatic):
    if not thread_home._is_primary(ledger, ledger.composite_stream):
        raise ValueError(CHANGED)
    binding = ledger.composite.owed.binding(conn)
    actual = {k: binding[k] for k in ("stream_id", "generation", "revision")}
    config = ledger.composite.config
    stream, generation = binding["stream_id"], binding["generation"]
    seat = _seat_conn(conn, stream)
    if ((stream, generation) != (config.direct_primary_stream_id, config.direct_primary_generation)
            or not seat or seat["role"] != "assistant" or seat["parent_stream_id"]
            or eligible(conn, stream, generation, "assistant")):
        raise ValueError(CHANGED)
    if automatic:
        if binding["source"] != "env" or expected != _pin(ledger, binding):
            raise ValueError(CHANGED)
    elif actual != expected or type(expected.get("revision")) is not int:
        raise ValueError(CHANGED)
    settings = dict(conn.execute("SELECT k,v FROM kv WHERE k IN (?,?,?,?)",
        (tags.LEGACY_CUTOFF, tags.PROTECTED_HOME, tags.HOME_ROUTE, tags.ENFORCE)))
    # Enrollment never changes routing. Check again inside the same write as
    # protection so a mode change after reservation cannot leave half a setup.
    if (tags.setting(conn, tags.HOME_ROUTE) != "on" or (automatic and settings)
            or any(value != "on" for value in settings.values())):
        raise ValueError(SAVED)
    if automatic:
        # A registration after an older client used this installation is an upgrade.
        if conn.execute(f"""SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=?1
                UNION ALL SELECT 1 FROM {tags.PUBLICATION_TABLE} WHERE stream_id=?1
                UNION ALL SELECT 1 FROM v2_assistant_home_threads
                UNION ALL SELECT 1 FROM v2_assistant_home_occurrences
                UNION ALL SELECT 1 FROM v2_threads WHERE stream_id=?1 LIMIT 1""",
                (ledger.composite_stream,)).fetchone():
            raise ValueError(REVIEW)
    return settings


def _apply(conn, ledger, actor, expected, automatic):
    settings = _validate(conn, ledger, expected, automatic)
    if tags.PROTECTED_HOME in settings:
        if tags.LEGACY_CUTOFF not in settings:
            raise ValueError(REVIEW)
        return "already_enabled"
    with ExitStack() as external:
        tags.set_setting(conn, tags.LEGACY_CUTOFF, "on")
        # No revision or choice is supplied. The normal census refuses any case
        # that needs review, including mixed sources and ambiguous aliases.
        value = thread_home.configure(conn, ledger, "on", {}, actor, external)
        tags.set_setting(conn, tags.PROTECTED_HOME, value)
    return "enabled"


async def enroll(ledger, auth, *, expected=None, automatic=False):
    """Run under the normal setting fence. The snapshot observes both changes together."""
    if not auth.get("credential_id") or not callable(auth.get("current_operator")):
        raise ValueError("thread_ledger_unauthorized")

    def commit(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            actor = thread_record.operator(ledger, auth)
            proof = expected
            if automatic:
                row = conn.execute("SELECT v FROM kv WHERE k=?", (BIRTH,)).fetchone()
                if row is None:
                    return None
                proof = row[0]
            conn.execute("DELETE FROM kv WHERE k=?", (BIRTH,))
            conn.execute("SAVEPOINT home_enrollment")
            try:
                status = _apply(conn, ledger, actor, proof, automatic)
            except (ValueError, sqlite3.Error) as exc:
                conn.execute("ROLLBACK TO home_enrollment")
                if not automatic:
                    if str(exc) in (CHANGED, SAVED):
                        raise
                    raise ValueError(REVIEW) from exc
                status = None
            conn.execute("RELEASE home_enrollment")
            return status

    async with ledger.store.front_desk_fence():
        status = await ledger.write(commit, settle_on_cancel=True)
        ledger.home_setup_pending = False
        if status:
            ledger.thread_home = ledger.protected_home = ledger.home_direct_reply = True
        return status
