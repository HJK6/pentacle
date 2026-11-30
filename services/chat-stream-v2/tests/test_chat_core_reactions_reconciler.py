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


def _recording_reconciler(calls, *, fail=()):
    import asyncio
    from types import SimpleNamespace

    from main import attach_reconciler_reactions

    async def step(name, *args, **kwargs):
        calls.append(name)
        await asyncio.sleep(0)
        if name in fail:
            raise RuntimeError(f"{name} unavailable")

    rows = {"h:top": {"host": "h", "session_name": "top"},
            "h:child": {"host": "h", "session_name": "child", "visibility": "child", "parent_stream_id": "h:lead"}}

    async def fetch_session(host, name):
        return rows[f"{host}:{name}"]

    async def has_report(row):
        calls.append("terminal_report_read")
        return False

    reconciler = SimpleNamespace(
        alerts=SimpleNamespace(record=lambda kind, **f: step("alert"), emit=lambda kind, **f: calls.append("alert")),
        notify=SimpleNamespace(notification=lambda frame: step("notification")),
        outbound=SimpleNamespace(enqueue=lambda **f: step("enqueue"), deliver_now=lambda nid: step("deliver_now")),
        cfg=SimpleNamespace(threshold_checks=2), store=SimpleNamespace(fetch_session=fetch_session),
        _has_authorized_terminal_report=has_report)
    return attach_reconciler_reactions(reconciler), rows


def test_dead_session_notices_run_in_order_and_contain_their_failures():
    import asyncio

    calls = []
    reconciler, rows = _recording_reconciler(calls, fail={"notification", "enqueue"})
    episode = {"episode_id": "e1"}
    asyncio.run(reconciler.hooks.on_session_confirmed_dead(rows["h:top"], episode, "dead_pane"))
    asyncio.run(reconciler.hooks.on_session_confirmed_dead(rows["h:child"], episode, "dead_pane"))
    # Top level: alert, then the contained notification. Child: the terminal-report
    # read, then the contained enqueue, which skips deliver_now as on base.
    assert calls == ["alert", "notification", "terminal_report_read", "enqueue"]

    calls.clear()
    reconciler, rows = _recording_reconciler(calls, fail={"deliver_now"})
    asyncio.run(reconciler.hooks.on_session_confirmed_dead(rows["h:child"], episode, "dead_pane"))
    assert calls == ["terminal_report_read", "enqueue", "deliver_now"]


def test_survivor_notices_run_in_order_and_contain_their_failures():
    import asyncio

    calls = []
    reconciler, _rows = _recording_reconciler(calls, fail={"notification", "deliver_now"})
    asyncio.run(reconciler.hooks.on_survivors_remain("h:child", [{"pid": 1}], True))
    asyncio.run(reconciler.hooks.on_survivors_remain("h:top", [{"pid": 1}], False))
    asyncio.run(reconciler.hooks.on_survivors_remain("h:top", [{"pid": 1}], True))
    # Child: enqueue, then the contained deliver_now. Top level: the alert always,
    # the contained notification only once reaping is exhausted.
    assert calls == ["enqueue", "deliver_now", "alert", "alert", "notification"]
