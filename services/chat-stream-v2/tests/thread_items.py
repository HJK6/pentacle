"""What the desk took over from a finished thread, as its own list shows it."""
import shlex


async def items(h, state="open"):
    """The kind of each open entry with its row. An entry that is not from a finish has its own ID as its kind."""
    rows = await h.store.read_feature(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_assistant_owed WHERE state=? ORDER BY source_id", (state,))])
    return {row["source_id"].partition(":")[2].partition(":")[0] if row["source_kind"] == "thread" else row["owed_id"]: row
            for row in rows}


async def shown(h, caller):
    """The one open entry of each kind as the desk lists it."""
    rows = (await h.composite.owed.request("list", {}, caller))["items"]
    return {row["work"].partition(":")[0]: row for row in rows if row["source_kind"] == "thread"}


def commands(text):
    """Every command a text names, read by the real command line."""
    from agent_orch.cli import build_parser

    return [build_parser().parse_args(shlex.split(line.partition(" < ")[0])[1:])
            for line in text.splitlines() if line.startswith("agent-orch ")]
