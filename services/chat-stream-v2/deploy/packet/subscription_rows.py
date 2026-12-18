"""Preserve desk subscription preferences across the Slice 2 schema migration."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import sqlite3

from .release_pin import Refusal, require

ROWS = "thread.subscription.rows"
LEGACY = "thread.subscription.spec_completion"
KEYS = (ROWS, LEGACY)
FIELDS = ("role", "selector", "selector_value", "kind", "detail", "timing", "after_position")


@contextmanager
def preferences(database, *, write=False):
    path = Path(database).resolve(strict=True)
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield path, connection


def raw_preferences(connection):
    raw = dict.fromkeys(KEYS)
    raw.update(tuple(row) for row in connection.execute("SELECT k,v FROM kv WHERE k IN (?,?)", KEYS))
    require(all(value is None or isinstance(value, str) for value in raw.values()),
            "stored subscription preferences must be SQLite text")
    return raw


def decoded(raw):
    try:
        return json.loads(raw) if raw is not None else None
    except (TypeError, ValueError):
        return False


def expected_rows(raw):
    rows = decoded(raw[ROWS])
    if rows is None:
        legacy = decoded(raw[LEGACY])
        if (isinstance(legacy, dict) and isinstance(legacy.get("lane_id"), str)
                and re.fullmatch(r"(?:wl-|assistant-lane-)[A-Za-z0-9_-]+", legacy["lane_id"])
                and legacy.get("timing") in ("immediate", "next_wake")
                and type(legacy.get("after_position")) is int and legacy["after_position"] >= 0):
            rows = [{"lane": legacy["lane_id"], "kind": "spec_completion", "detail": None,
                     "timing": legacy["timing"], "after_position": legacy["after_position"]}]
    if not isinstance(rows, list):
        return []
    try:
        return [
            dict(zip(FIELDS, ("desk", "all_led_lanes" if row["lane"] is None else "lane",
                              row["lane"] or "", row["kind"], row["detail"], row["timing"], row["after_position"])))
            for row in rows
        ]
    except (TypeError, KeyError):
        raise Refusal("stored subscription preferences cannot be compared after migration") from None


def capture(database):
    """Return raw prior text and the expected migrated rows from a read-only connection."""
    with preferences(database) as (path, connection):
        require(not connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='v2_thread_subscriptions'"
        ).fetchone(), "subscription capture requires the pre-migration database")
        raw = raw_preferences(connection)
        return {"database": str(path), "raw": raw, "rows": expected_rows(raw)}


def verify_preimage(path, preimage):
    raw = preimage.get("raw")
    require(preimage.get("database") == str(path) and isinstance(raw, dict) and set(raw) == set(KEYS)
            and all(value is None or isinstance(value, str) for value in raw.values())
            and preimage.get("rows") == expected_rows(raw), "subscription preimage differs from the database or receipt")
    return raw


def compare(database, preimage):
    """Verify the candidate preserved the desk preferences and selectors."""
    with preferences(database) as (path, connection):
        verify_preimage(path, preimage)
        actual = [dict(row) for row in connection.execute(
            "SELECT role,selector,selector_value,kind,detail,timing,after_position "
            "FROM v2_thread_subscriptions WHERE role='desk' AND is_default=0 ORDER BY rowid"
        )]
        require(actual == preimage["rows"], "migrated desk subscription rows differ from the prior preferences")


def restore(database, preimage):
    """Restore the exact prior values while the release owner holds writer custody."""
    with preferences(database, write=True) as (path, connection):
        raw = verify_preimage(path, preimage)
        connection.execute("DELETE FROM kv WHERE k IN (?,?)", KEYS)
        connection.executemany("INSERT INTO kv(k,v) VALUES (?,?)",
                               ((key, value) for key, value in raw.items() if value is not None))
        require(raw_preferences(connection) == raw, "raw subscription preference restoration did not match")


def downgrade(database, export):
    """Run with the daemon stopped. Keep delivery history for a later upgrade."""
    import os
    import thread_subscription_schema as schema

    with preferences(database, write=True) as (path, connection):
        require(connection.execute("SELECT 1 FROM v2_thread_filing_state WHERE source=?",
                                   (schema.LEAD_MIGRATION,)).fetchone(), "lead rows are not installed")
        require(not connection.execute("""SELECT 1 FROM v2_outbound_notices
            WHERE (notice_id GLOB 'thread-lead:*' OR notice_id GLOB 'thread_lead_return:*')
              AND delivered_at IS NULL AND terminal_at IS NULL
            LIMIT 1""").fetchone(), "wait for outstanding lead copies and return notices to settle")
        rows = [dict(row) for row in connection.execute(
            "SELECT rowid,* FROM v2_thread_subscriptions WHERE role='thread_lead' ORDER BY rowid")]
        with Path(export).open("x", encoding="utf-8") as output:
            json.dump({"database": str(path), "rows": rows}, output, indent=2)
            output.flush()
            os.fsync(output.fileno())
        connection.execute("DELETE FROM v2_thread_subscriptions WHERE role='thread_lead'")
        schema.rebuild(connection, wide=False)
        connection.execute("DELETE FROM v2_thread_filing_state WHERE source=?", (schema.LEAD_MIGRATION,))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Restore subscription limits under offline writer custody.")
    parser.add_argument("command", choices=["downgrade"])
    parser.add_argument("database")
    parser.add_argument("export")
    args = parser.parse_args()
    try:
        downgrade(args.database, args.export)
    except (Refusal, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
