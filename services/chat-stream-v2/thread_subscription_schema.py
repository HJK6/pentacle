"""Subscription row limits shared by daemon startup and the offline downgrade."""

TABLE = "v2_thread_subscriptions"
LEAD_MIGRATION = "thread_subscriptions_table_v2"


def create(conn, *, wide):
    role = ",'thread_lead'" if wide else ""
    selector = ",'thread'" if wide else ""
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        id TEXT PRIMARY KEY NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('desk','lane_owner','parent'{role})),
        selector TEXT NOT NULL CHECK(selector IN ('lane','all_led_lanes','goal','work_item','any'{selector})),
        selector_value TEXT NOT NULL,
        kind TEXT NOT NULL, detail TEXT,
        timing TEXT NOT NULL CHECK(timing IN ('immediate','next_wake','record_only','dropped')),
        after_position INTEGER NOT NULL CHECK(after_position >= 0),
        set_by TEXT NOT NULL, set_at TEXT NOT NULL,
        is_default INTEGER NOT NULL CHECK(is_default IN (0,1)),
        CHECK((selector IN ('any','all_led_lanes')) = (selector_value = '')),
        CHECK(selector != 'any' OR (is_default = 1 AND detail IS NOT NULL))
    )""")


def rebuild(conn, *, wide):
    """The caller holds the write transaction. Preserve even gaps in row order."""
    conn.execute(f"ALTER TABLE {TABLE} RENAME TO previous_subscriptions")
    create(conn, wide=wide)
    conn.execute(f"""INSERT INTO {TABLE}
        (rowid,id,role,selector,selector_value,kind,detail,timing,after_position,set_by,set_at,is_default)
        SELECT rowid,* FROM previous_subscriptions ORDER BY rowid""")
    conn.execute("DROP TABLE previous_subscriptions")
