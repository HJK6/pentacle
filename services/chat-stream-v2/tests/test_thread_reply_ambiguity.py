"""The oldest desk boundary consulted for an operator reply must be unique."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

from store_assistant_binding import ASSISTANT_REBIND_AUDIT_DDL, ASSISTANT_RESTORE_EPISODE_DDL
from thread_chat import _desk_decisions
from thread_tags import instant


def test_oldest_desk_boundary_requires_one_transition():
    # Both lead changes were made after revision one. A backwards walk can
    # account for every lead before examining the second row for that revision.
    old = dict(stream_id="host:desk", generation="old", revision=0)
    new = dict(stream_id="host:next", generation="current", revision=1)
    composite = SimpleNamespace(config=SimpleNamespace(name="fixture"),
                                owed=SimpleNamespace(binding=lambda conn: new))

    def authorized(conn):
        return _desk_decisions(conn, composite, [
            (instant(stamp), new["stream_id"], new["generation"])
            for stamp in ("2026-12-26T03:00:00Z", "2026-12-26T04:00:00Z")])

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(ASSISTANT_REBIND_AUDIT_DDL)
        conn.execute(ASSISTANT_RESTORE_EPISODE_DDL)

        def transition(request, stamp):
            conn.execute("""INSERT INTO v2_assistant_rebind_audit
                (request_id,payload_digest,actor_stream_id,actor_generation,old_binding_json,
                 new_binding_json,outcome,created_at,binding_name)
                VALUES (?,?,?,?,?,?,'ok',?,?)""",
                (request, "fixture", new["stream_id"], new["generation"], json.dumps(old),
                 json.dumps(new), stamp, composite.config.name))

        transition("first", "2026-12-26T01:00:00Z")
        assert authorized(conn)
        transition("second", "2026-12-26T02:00:00Z")
        assert not authorized(conn), "ambiguous oldest desk boundary accepted"
