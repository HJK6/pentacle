"""Background-task switches parse; unsupported switches do not."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]

from main import parse_args  # noqa: E402

_SWITCH = re.compile(r"--disable-([a-z][a-z-]*)")
_REMOVED_SWITCHES = frozenset({"reaper", "alerts", "schedule", "usage-probes"})


def _advertised_switches() -> set[str]:
    names: set[str] = set()
    for module in SERVICE_DIR.glob("*.py"):
        # This separate native CLI has its own parser/process. Its vendor
        # updater switch is not a daemon background-task kill switch.
        if module == SERVICE_DIR / "cursor_repl.py":
            continue
        names.update(_SWITCH.findall(module.read_text()))
    # The accepted legacy argument has no backing task switch. Tested separately below.
    return names - {"routing-integrity"}


def test_every_advertised_kill_switch_parses() -> None:
    switches = sorted(_advertised_switches())
    # Sanity: retained non-core switches must be discovered.
    assert {"nudges", "notification-expiry"} <= set(switches)
    # A parser missing any advertised flag raises SystemExit here.
    args = parse_args([f"--disable-{name}" for name in switches])
    for name in switches:
        assert getattr(args, f"disable_{name.replace('-', '_')}") is True


def test_switches_default_off() -> None:
    args = parse_args([])
    for name in _advertised_switches():
        assert getattr(args, f"disable_{name.replace('-', '_')}") is False


def test_removed_task_owner_switches_are_rejected() -> None:
    for name in sorted(_REMOVED_SWITCHES):
        try:
            parse_args([f"--disable-{name}"])
        except SystemExit:
            continue
        raise AssertionError(f"removed task-owner switch still parses: {name}")


def test_retired_routing_switch_is_accepted_but_absent_from_settings_and_help(capsys):
    plain = parse_args(["--disable-mirror"])
    old = parse_args(["--disable-routing-integrity", "--disable-mirror"])
    assert old.disable_mirror
    assert not hasattr(plain, "disable_routing_integrity")
    assert vars(old) == vars(plain)
    with pytest.raises(SystemExit) as help_exit:
        parse_args(["--help"])
    assert help_exit.value.code == 0
    assert "--disable-routing-integrity" not in capsys.readouterr().out


def test_standalone_help_accepts_old_launch_arguments_without_pythonpath():
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-B", "main.py", "--disable-routing-integrity", "--help"],
                            cwd=SERVICE_DIR, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "--disable-routing-integrity" not in result.stdout
