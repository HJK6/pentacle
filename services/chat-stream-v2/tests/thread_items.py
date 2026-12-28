"""What the desk took over from a finished thread, as its own list shows it."""


async def items(h, state="open"):
    """The kind of each open entry with its row. An entry that is not from a finish has its own ID as its kind."""
    rows = await h.store.read_feature(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_assistant_owed WHERE state=? ORDER BY source_id", (state,))])
    return {row["source_id"].partition(":")[2].partition(":")[0] if row["source_kind"] == "thread" else row["owed_id"]: row
            for row in rows}
