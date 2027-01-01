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
    """Pin of existing behaviour: the start was refused before the key was retired."""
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
            await h.store.read_feature(thread_registry.require_evolution)
    _run(tmp_path, body, front_desk=True)


def test_private_lead_relaunch_stays_refused(tmp_path, monkeypatch):
    """Pin of existing behaviour: a send whose lead is gone needs a relaunch, which stays refused."""
    from sessions import VerbError
    from test_assistant_composite_addressing import _run
    from test_thread_direct import (close_lead, direct, install_fake_launcher, install_transcript,
                                    native_event, prepare, start_args)
    import thread_registry

    async def body(h):
        _, filing = await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        with monkeypatch.context() as patch:
            # Only the setup start is admitted; the relaunch below runs on the real switch.
            patch.setattr(thread_registry, "evolution_writes", lambda: True)
            first = await direct(h, "start", start_args())
        identity, lead = first["thread_id"], first["lead"]
        await native_event(h, lead["stream_id"], "Private answer marker 3r5t", "assistant", "final")
        await filing.tick()
        assert not (await direct(h, "show", {"thread_id": identity}))["pending"]
        await close_lead(h, lead)
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await direct(h, "send", {"thread_id": identity, "request_id": "next", "input": "follow up",
                                     "expected_lead": lead})
        assert len(calls) == 1 and h.inputs_at(lead["stream_id"]) == 1
        assert len((await direct(h, "show", {"thread_id": identity}))["turns"]) == 1
    _run(tmp_path, body, front_desk=True)


def test_private_recovery_starts_no_agent_either(tmp_path, monkeypatch):
    """A turn that waits when its lead dies stays readable. Its recovery is refused like a relaunch."""
    from sessions import VerbError
    from test_assistant_composite_addressing import _run
    from test_thread_direct import close_lead, direct, install_fake_launcher, install_transcript, prepare, start_args
    import thread_registry

    async def body(h):
        await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        with monkeypatch.context() as patch:
            patch.setattr(thread_registry, "evolution_writes", lambda: True)
            first = await direct(h, "start", start_args())
        identity, lead = first["thread_id"], first["lead"]
        recovery = {"thread_id": identity, "request_id": "start-one", "expected_lead": lead}
        # With its agent alive, a recovery starts nobody and is still answered.
        assert (await direct(h, "recover", recovery))["lead"] == lead
        await close_lead(h, lead)
        before = await direct(h, "show", {"thread_id": identity})
        for _ in range(2):
            with pytest.raises(VerbError, match="thread_evolution_disabled"):
                await direct(h, "recover", recovery)
        assert await direct(h, "show", {"thread_id": identity}) == before and before["pending"]
        assert len(calls) == 1 and h.inputs_at(lead["stream_id"]) == 1
    _run(tmp_path, body, front_desk=True)
