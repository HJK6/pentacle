"""thread.evolution.writes is retired at off. The desk's own lifecycle commands work without it."""
import pytest

import thread_tags as tags
from test_assistant_owed import auth
from test_thread_brief import LANE
from test_thread_desk_cleanup import request, setup
from test_thread_publish_tags import run
from test_thread_registry import OPERATOR, command


def test_setting_reads_off_retired_and_refuses_on(tmp_path):
    async def body(h):
        await h.ledger.request("setting.set", {"name": tags.EVOLUTION, "value": "off"}, OPERATOR)
        with pytest.raises(ValueError, match="thread_setting_retired"):
            await h.ledger.request("setting.set", {"name": tags.EVOLUTION, "value": "on"}, OPERATOR)
        result = await h.ledger.request("setting.get", {"name": tags.EVOLUTION}, OPERATOR)
        assert (result["value"], result["retired"]) == ("off", True)
        await h.store.submit(lambda conn: conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                                                       (tags.EVOLUTION, "on")))
        assert (await h.ledger.request("setting.get", {"name": tags.EVOLUTION}, OPERATOR))["value"] == "off"
    run(tmp_path, body)


def test_governed_lifecycle_writes_need_no_switch_and_filing_stays_initial(tmp_path):
    async def body(h):
        survivor = await setup(h)
        desk = auth(h)
        source = (await command(h, "open", caller=desk, title="Duplicate"))["thread_id"]
        await command(h, "file", source, caller=desk, home_lane=LANE, expected_filing=0)
        first, second = await command(h, "show", source), await command(h, "show", survivor)
        merged = await command(h, "merge", source, caller=desk, survivor_id=survivor, request_id="combine",
                               reason="Same work", expected_revision=first["revision"],
                               expected_survivor_revision=second["revision"])
        assert merged["merged_into"] == survivor
        parked = await command(h, "park", survivor, caller=desk,
                               **dict(await request(h, survivor, "park"), due_at="2099-01-01T00:00:00Z"))
        assert parked["state"] == "parked"
        reopened = await command(h, "reopen", survivor, caller=desk, **await request(h, survivor, "reopen"))
        assert reopened["state"] == "open"
        current = await command(h, "show", survivor)
        parked = await command(h, "park", survivor, request_id="operator-park", reason="Later",
                               expected_revision=current["revision"], due_at="2099-01-01T00:00:00Z")
        assert parked["state"] == "parked"
        # Filing past the first lane was reachable only with the switch on and stays refused.
        for caller in (OPERATOR, desk):
            with pytest.raises(ValueError, match="thread_evolution_disabled"):
                await command(h, "file", survivor, caller=caller, home_lane=LANE, expected_filing=1)
    run(tmp_path, body)


def test_private_direct_start_stays_refused(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_assistant_composite_addressing import _run
    from test_thread_direct import direct, prepare, start_args
    import thread_registry

    async def body(h):
        await prepare(h)
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await direct(h, "start", start_args())
        assert not (await h.ledger.request("thread.list", {}, OPERATOR))["threads"]
        with pytest.raises(ValueError, match="thread_evolution_disabled"):
            thread_registry.require_evolution(None)
    _run(tmp_path, body, front_desk=True)
