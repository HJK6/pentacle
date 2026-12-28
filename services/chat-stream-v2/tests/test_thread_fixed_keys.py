"""Thread keys fixed at their live values through the RETIRED rule."""
import pytest

import thread_tags as tags
from test_thread_publish_tags import run
from test_thread_registry import OPERATOR

FIXED = {tags.REQUEST_DELIVERY: "on", tags.REQUIRED: "on", tags.APPEND_V2: "on", tags.FILING: "on",
         tags.KINDS: "goal,lane,management,idea,issue,general_question,thread"}


@pytest.mark.parametrize(("name", "value"), sorted(FIXED.items()))
def test_fixed_key_reads_live_value_and_no_write_touches_the_stored_row(tmp_path, name, value):
    other = "goal,lane" if name == tags.KINDS else "off"

    async def body(h):
        assert tags.DEFAULTS[name] == value and name in tags.RETIRED
        def store_other(conn):
            with conn:
                conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (name, other))
        await h.store.submit(store_other)
        assert (await h.ledger.request("setting.set", {"name": name, "value": value}, OPERATOR))["value"] == value
        assert await h.store.get(name) == other
        with pytest.raises(ValueError, match="thread_setting_retired"):
            await h.ledger.request("setting.set", {"name": name, "value": other}, OPERATOR)
        await h.ledger.initialize()
        assert h.ledger.available, h.ledger.init_error
        result = await h.ledger.request("setting.get", {"name": name}, OPERATOR)
        assert (result["value"], result["retired"]) == (value, True)
        assert await h.store.read_feature(lambda conn: tags.setting(conn, name)) == value
        # The row stays, so an earlier release reads the same choice after a rollback.
        assert await h.store.get(name) == other
    run(tmp_path, body)


@pytest.mark.parametrize("guard,value", [(tags.HOME_DISCUSSIONS, "enforce"), (tags.ROLLING, "on")])
def test_a_fixed_key_is_refused_as_retired_while_a_dependent_switch_is_on(tmp_path, guard, value):
    async def body(h):
        await h.store.put(guard, value)
        for name in FIXED:
            with pytest.raises(ValueError, match="^thread_setting_retired$"):
                await h.ledger.request("setting.set", {
                    "name": name, "value": "goal,lane" if name == tags.KINDS else "off"}, OPERATOR)
    run(tmp_path, body)


def test_fresh_store_records_its_filing_start_rows(tmp_path):
    async def body(h):
        rows = await h.store.read_feature(lambda conn: {row[0] for row in conn.execute(
            "SELECT source FROM v2_thread_filing_state WHERE source IN ('started','direct_input_started')")})
        assert rows == {"started", "direct_input_started"}
    run(tmp_path, body)


def test_promise_writer_settings_are_unchanged(tmp_path):
    import thread_promises

    async def body(h):
        # ready() reads these three names. The fixed append key answers on, even over a stored off row.
        # thread.legacy.cutoff is still a setting; the live host has it on.
        def store_off(conn):
            with conn:
                conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,'off')", (tags.APPEND_V2,))
        await h.store.submit(store_off)
        await h.ledger.request("setting.set", {"name": tags.LEGACY_CUTOFF, "value": "on"}, OPERATOR)
        for protection, expected in (("off", False), ("on", True)):
            await h.ledger.request("setting.set", {"name": tags.PROTECTED_HOME, "value": protection}, OPERATOR)
            assert await h.store.read_feature(thread_promises.writer_settings) is expected
    run(tmp_path, body)
