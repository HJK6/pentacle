"""The reconciler names no feature to tell it about a fact a pass just
established (D5 reactions P4); `main.py` attaches the reactions."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Per chat-core file, the reaction calls that moved to assembly.
MOVED = {
    "reconciler.py": (r"apply_observation\(", r"capture_previews\(", r"\.alerts\.(emit|record)\(",
                      r"notify\.notification\(", r"outbound\.(enqueue|deliver_now)\("),
}


def test_reconciler_core_names_no_moved_reaction():
    found = [f"{name}:{number}: {line.strip()}"
             for name, patterns in MOVED.items()
             for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
             if any(re.search(pattern, line) for pattern in patterns)]
    assert found == []


def test_presence_overlay_applies_each_host_then_captures_once():
    import asyncio
    from types import SimpleNamespace

    from main import attach_reconciler_reactions

    calls = []

    async def capture_previews():
        calls.append(("capture",))

    presence = SimpleNamespace(apply_observation=lambda rows, seen: calls.append(("apply", rows, seen)),
                               capture_previews=capture_previews)
    reconciler = SimpleNamespace(presence=presence)
    attach_reconciler_reactions(reconciler)
    asyncio.run(reconciler.hooks.on_hosts_observed({"a": ["ra"], "b": []}, {"a": "seen-a", "b": "seen-b"}))
    assert calls == [("apply", ["ra"], "seen-a"), ("apply", [], "seen-b"), ("capture",)]
