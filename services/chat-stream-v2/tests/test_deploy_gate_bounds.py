"""A hung gate tier is still killed at its bound."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tools import run_gate


def test_hung_tier_still_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_gate, "_TERMINATION_REQUESTED", False)

    code, timed_out = run_gate._run_process(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        env={"PATH": "/usr/bin:/bin"}, log_path=tmp_path / "hung.log", timeout=0.5,
    )

    assert (code, timed_out) == (124, True)
    assert run_gate._LAST_PROCESS["termination"] == {"kind": "internal_timeout", "signal": None, "bound_s": 0.5}
