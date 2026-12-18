"""Both subscription schemas under the daemon's transaction and offline writer lock."""

from contextlib import closing
import json
import sqlite3

import pytest

from deploy.packet.release_pin import Refusal
from deploy.packet.subscription_rows import downgrade
import thread_delivery_resolver as resolver
import thread_request
import thread_subscription as subscriptions
from thread_subscription_schema import LEAD_MIGRATION
import thread_tags


def existing(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT rowid,* FROM v2_thread_subscriptions WHERE role!='thread_lead' ORDER BY rowid")]


def marker(conn, source):
    return conn.execute("SELECT * FROM v2_thread_filing_state WHERE source=?", (source,)).fetchone()


def snapshot(conn):
    return (existing(conn), tuple(marker(conn, subscriptions.MIGRATION)),
            list(map(tuple, conn.execute("SELECT * FROM v2_thread_lane_row_leads"))))


def rules(conn):
    return subscriptions.rows(conn, defaults=True) + subscriptions.rows(conn, all_roles=True)


def deliveries(conn):
    return [resolver.resolve(resolver.Event(("fixture", "", "one"), kind, detail, {}, "operator", 100),
                            rules(conn), desk=("desk", "1"), owner=("owner", "2"), led=True,
                            parent=("parent", "3"))
            for kind, detail in [("request", "blocked"), ("report", "done"), ("operator_message", "")]]


def probe_limits(conn, *, wide):
    conn.execute("BEGIN")
    try:
        for role, selector in [("desk", "lane"), ("thread_lead", "lane"), ("desk", "thread")]:
            def insert():
                conn.execute("""INSERT INTO v2_thread_subscriptions
                    VALUES (?,?,?,'one','operator_message','','immediate',0,'fixture','then',0)""",
                    (role + selector, role, selector))
            if wide or (role, selector) == ("desk", "lane"):
                insert()
            else:
                with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                    insert()
    finally:
        conn.rollback()


def upgrade(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        subscriptions.initialize(conn, lead_delivery=True)
        thread_request.initialize(conn)
        subscriptions.add_defaults(conn, resolver.defaults())


def test_both_migrations_preserve_order_cutoffs_and_pins(tmp_path):
    path = tmp_path / "rows.db"
    export = tmp_path / "lead.json"
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY,v TEXT)")
        conn.execute(next(s for s in thread_tags.DDL if s.startswith(
            "CREATE TABLE IF NOT EXISTS v2_thread_filing_state")))
        conn.execute("CREATE TABLE v2_thread_entries(subject_id)")
        conn.execute("CREATE TABLE v2_outbound_notices(notice_id, delivered_at, terminal_at)")
        saved = json.dumps([dict(lane="wl-one", kind="tell", detail="blocker", timing="next_wake", after_position=97)])
        with conn:
            conn.execute("INSERT INTO kv VALUES (?,?)", (subscriptions.ROWS_KEY, saved))
            subscriptions.initialize(conn)
            thread_request.initialize(conn)
            subscriptions.add_defaults(conn, resolver.defaults())
            lane = subscriptions.save_lane_row(conn, "wl-one", "request", "blocked", "immediate", "owner")
            conn.execute("UPDATE v2_thread_subscriptions SET rowid=rowid+300 WHERE id=?", (lane["id"],))
            conn.execute("INSERT INTO v2_thread_lane_row_leads VALUES (?,'owner','g')", (lane["id"],))
        before = snapshot(conn)
        direct = deliveries(conn)
        assert [len(row) for row in direct] == [2, 1, 0]
        assert json.loads(marker(conn, subscriptions.MIGRATION)["reply_state"])[subscriptions.ROWS_KEY] == saved
        conn.execute(f"""CREATE TRIGGER abort_upgrade BEFORE INSERT ON v2_thread_filing_state
            WHEN NEW.source='{LEAD_MIGRATION}' BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            upgrade(conn)
        assert snapshot(conn) == before and not marker(conn, LEAD_MIGRATION)
        probe_limits(conn, wide=False)
        conn.execute("DROP TRIGGER abort_upgrade")
        upgrade(conn)
        upgrade(conn)
        assert snapshot(conn) == before and deliveries(conn) == direct
        lead, = [r for r in rules(conn) if r["role"] == "thread_lead"]
        assert marker(conn, LEAD_MIGRATION)
        with conn:
            conn.execute("UPDATE v2_thread_subscriptions SET timing='next_wake' WHERE id=?", (lane["id"],))
            subscriptions.save_lane_row(conn, "wl-two", "request", "none", "immediate", "second")
            conn.execute("INSERT INTO v2_outbound_notices VALUES ('thread-lead:one',NULL,NULL)")
        updated = snapshot(conn)
        with pytest.raises(Refusal, match="outstanding"):
            downgrade(path, export)
        assert not export.exists() and marker(conn, LEAD_MIGRATION)
        with conn:
            conn.execute("UPDATE v2_outbound_notices SET delivered_at='landed'")
            conn.executemany("INSERT INTO v2_outbound_notices VALUES (?,NULL,?)",
                             [("thread-lead:two", "failed"), ("unrelated", None)])
        with conn:
            conn.execute("INSERT INTO v2_outbound_notices VALUES ('thread_lead_return:one',NULL,NULL)")
        with pytest.raises(Refusal, match="outstanding"):
            downgrade(path, export)
        assert not export.exists() and marker(conn, LEAD_MIGRATION) and snapshot(conn) == updated
        with conn:
            conn.execute("UPDATE v2_outbound_notices SET terminal_at='ended' WHERE notice_id='thread_lead_return:one'")
        downgrade(path, export)
        exported, = json.loads(export.read_text())["rows"]
        assert exported["id"] == lead["id"] and exported["role"] == "thread_lead"
        assert not marker(conn, LEAD_MIGRATION) and snapshot(conn) == updated
        probe_limits(conn, wide=False)
        with conn:
            subscriptions.initialize(conn)
        assert deliveries(conn) == direct
        upgrade(conn)
        probe_limits(conn, wide=True)
        assert snapshot(conn) == updated and deliveries(conn) == direct
        assert [r["id"] for r in rules(conn) if r["role"] == "thread_lead"] == [lead["id"]]


def test_clean_database_and_optional_thread_binding():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY,v TEXT)")
        conn.execute(next(s for s in thread_tags.DDL if s.startswith(
            "CREATE TABLE IF NOT EXISTS v2_thread_filing_state")))
        upgrade(conn)
        upgrade(conn)
        assert marker(conn, subscriptions.MIGRATION) and marker(conn, LEAD_MIGRATION)
        row, = [r for r in rules(conn) if r["role"] == "thread_lead"]
        event = resolver.Event(("operator_message", "chat", "id"), "operator_message", "",
                               {"thread": "A"}, "operator", 17)
        args = dict(desk=None, owner=None, led=False, parent=None)
        assert not resolver.resolve(event, rules(conn), **args)
        args["thread_lead"] = ("lead", "generation")
        exact = dict(row, id="exact", is_default=False, selector="thread", selector_value="A", after_position=16)
        delivery, = resolver.resolve(event, [row, exact], **args)
        assert delivery.rule == "exact" and delivery.seat == args["thread_lead"]
        assert not resolver.resolve(event, [dict(exact, selector_value="B")], **args)
        assert not resolver.resolve(event, [dict(exact, after_position=17)], **args)
