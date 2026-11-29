"""A hidden pane change moves ``last_activity``, and that change is pushed once.

The preview is the last non-blank line, so text changing above an unchanged
footer alters only ``last_activity`` (and the capture clock). The idle loop in
``test_session_inventory_clocks`` keeps identical content at 0 pushes.
"""
from __future__ import annotations

import time

import pytest

from test_session_inventory_clocks import SIDS, run


@pytest.mark.timeout(60)
def test_hidden_pane_change_pushes_one_inventory_frame(monkeypatch):
    real = time.gmtime

    async def body(rig):
        # last_activity is stamped at whole seconds of wall time; follow the rig clock instead.
        monkeypatch.setattr(time, "gmtime", lambda *a: real(a[0]) if a else real(rig.clock["ms"] / 1000))
        rig.tmux.panes["v2-idle00"] = "older reply\nready\n❯\n"
        await rig.capture_pass()
        before = rig.sessions.get(SIDS[0])
        rig.inventory.clear(); rig.rebuilds = 0
        rig.tmux.panes["v2-idle00"] = "newer reply text\nready\n❯\n"
        for _ in range(5):  # The change, then identical captures.
            await rig.capture_pass()
        after = rig.sessions.get(SIDS[0])
        assert after["preview"] == before["preview"]
        assert after["last_activity"] != before["last_activity"]
        assert (len(rig.inventory), rig.rebuilds) == (1, 1)
    run(body)
