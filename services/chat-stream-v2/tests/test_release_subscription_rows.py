"""Exercise byte-preserving subscription recovery on owned SQLite files."""
from contextlib import closing
import json
import sqlite3

import pytest

from deploy.packet.release_pin import Refusal
from deploy.packet import subscription_rows


@pytest.mark.parametrize("legacy", (False, True))
def test_capture_compare_restore_prior_subscription_text(tmp_path, legacy):
    db = tmp_path / "sessions.db"
    rows = [{"lane": "wl-fixture", "kind": "spec_completion", "detail": None,
             "timing": "next_wake", "after_position": 100}]
    key = subscription_rows.LEGACY if legacy else subscription_rows.ROWS
    value = ({"lane_id": "wl-fixture", "timing": "next_wake", "after_position": 100} if legacy else rows)
    original = "  " + json.dumps(value, indent=2) + "\n"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        conn.executemany("INSERT INTO kv VALUES (?,?)", ((key, original), ("outside", "retain me")))
        conn.commit()

        saved = subscription_rows.capture(db)
        assert saved["raw"][key] == original and len(saved["rows"]) == 1
        with conn:
            conn.execute("DELETE FROM kv WHERE k=?", (key,))
            conn.execute("CREATE TABLE v2_thread_subscriptions "
                         "(role, selector, selector_value, kind, detail, timing, after_position, is_default)")
            conn.execute("INSERT INTO v2_thread_subscriptions VALUES (?,?,?,?,?,?,?,0)",
                         tuple(saved["rows"][0].values()))
        subscription_rows.compare(db, saved)
        with conn:
            conn.execute("UPDATE v2_thread_subscriptions SET selector_value='wl-other'")
        with pytest.raises(Refusal, match="differ"):
            subscription_rows.compare(db, saved)

        with pytest.raises(Refusal, match="pre-migration"):
            subscription_rows.capture(db)
        with pytest.raises(Refusal, match="preimage"):
            subscription_rows.restore(db, {**saved, "database": str(tmp_path / "elsewhere.db")})
        assert conn.execute("SELECT k,v FROM kv").fetchall() == [("outside", "retain me")]
        subscription_rows.restore(db, saved)
        assert dict(conn.execute("SELECT k,v FROM kv")) == {"outside": "retain me", key: original}
