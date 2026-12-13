"""QA3 probe (r16): an acknowledged cancel that commits just before a driver-owned cell write which patch()
now re-applies, so the forward roll of that cell continues under rolling_back. Expected for every case: the
cancel is acknowledged as rolling_back and the operation ends rolled_back on pin revision 3 without restart."""
import asyncio
import json
import os

import pytest

from test_account_runtime import AUTH
from test_provider_cli_upgrade_interruption import observe
from test_provider_cli_upgrade_settlement import Journey, run


@pytest.mark.parametrize("canary_only", [False, True])
@pytest.mark.parametrize("trigger", [{"state": "rolling"}, {"intent": "selected"}, {"state": "rolled"}])
def test_cancel_racing_a_patched_cell_write(tmp_path, monkeypatch, request, canary_only, trigger):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        out = {"canary_only": canary_only, "trigger": trigger}
        try:
            real = j.upgrades.set_cell
            fired = []

            async def hooked(value, key, **changes):
                if (not fired and value.get("state") == "rolling"
                        and all(changes.get(k) == v for k, v in trigger.items())):
                    fired.append(value.get("record_revision"))
                    out["cancel_ack"] = (await j.upgrades.cancel(j.provider, AUTH))["state"]
                return await real(value, key, **changes)
            j.upgrades.set_cell = hooked
            await j.upgrades.start({"provider": j.provider, "version": j.entry["version"],
                                    **({"canary_only": True} if canary_only else {})}, AUTH)
            out["driver_end"] = repr(await j.idle())
            out["fired"] = fired
            out["task_done"] = j.upgrades.tasks[j.provider].done()
            out["final"] = await observe(j, "final")
            root = os.environ.get("QA3_OUT")
            if root:
                name = request.node.name.replace("/", "_").replace("[", "-").replace("]", "").replace("'", "")
                with open(os.path.join(root, name + ".json"), "w") as f:
                    json.dump(out, f, indent=1, sort_keys=True, default=str)
            assert fired, "trigger did not fire"
            assert out["cancel_ack"] == "rolling_back"
            assert out["final"]["state"] == "rolled_back", (out["final"]["state"], out["final"]["state_history"])
            assert out["final"]["active_pin_revision"] == 3
        finally:
            j.close()
    run(go())
