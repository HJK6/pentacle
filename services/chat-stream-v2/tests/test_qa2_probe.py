"""QA2 probe: an operator cancel that commits between rolling()'s load and its rolling->promoting write."""
import asyncio
import json
import os

from test_account_runtime import AUTH
from test_provider_cli_upgrade_interruption import observe
from test_provider_cli_upgrade_settlement import Journey, run


def test_cancel_racing_promoting_transition(tmp_path, monkeypatch):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        out = {}
        try:
            real = j.upgrades.transition
            fired = []

            async def hooked(value, state, **changes):
                if state == "promoting" and not fired:
                    fired.append(value.get("record_revision"))
                    out["cancel_ack"] = (await j.upgrades.cancel(j.provider, AUTH))["state"]
                return await real(value, state, **changes)
            j.upgrades.transition = hooked
            await j.upgrades.start({"provider": j.provider, "version": j.entry["version"]}, AUTH)
            out["driver_end"] = repr(await j.idle())
            out["fired"] = fired
            out["final"] = await observe(j, "final")
            j.upgrades.transition = real
            if out["final"]["state"] == "parked":
                # Diagnostic only, for a candidate that still parks: a second cancel then converges.
                out["second_cancel"] = (await j.upgrades.cancel(j.provider, AUTH))["state"]
                out["driver_end2"] = repr(await j.idle())
                out["after_second_cancel"] = await observe(j, "after_second_cancel")
            if os.environ.get("QA2_OUT"):
                with open(os.environ["QA2_OUT"], "w") as f:
                    json.dump(out, f, indent=1, sort_keys=True, default=str)
            assert fired, "trigger did not fire"
            assert out["cancel_ack"] == "rolling_back"
            assert out["final"]["state"] == "rolled_back", out["final"]["state"]
        finally:
            j.close()
    run(go())
