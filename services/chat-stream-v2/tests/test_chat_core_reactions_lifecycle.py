"""Session lifecycle and runtime support name no feature to tell it about a
recorded fact (D5 reactions P2); `main.py` attaches the reactions."""

import asyncio
import re
from pathlib import Path

from main import assemble_sessions
from store import Store

ROOT = Path(__file__).resolve().parents[1]

#: Per chat-core file, the reaction calls that moved to assembly.
MOVED = {
    "sessions.py": (r"\.alerts\.(emit|record)\(", r"routing_integrity_episode\(",
                    r"create_internal_notification\("),
    "store_call_diag.py": (r"ErrorFact",),
    "loop_watchdog.py": (r"\.alerts\.record\(",),
}


def test_lifecycle_core_names_no_moved_reaction():
    found = [f"{name}:{number}: {line.strip()}"
             for name, patterns in MOVED.items()
             for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
             if any(re.search(pattern, line) for pattern in patterns)]
    assert found == []


def test_rebuilt_inventory_row_carries_its_routing_mismatch_before_refresh_returns():
    async def run():
        store = Store(":memory:")
        store.start()
        try:
            await store.open_session("fixture", "seat")
            read = []

            async def episode(sid):
                read.append(sid)
                return {"requested_model": "opus", "effective_model": "sonnet", "reason": "model_mismatch",
                        "episode_id": "episode-1", "updated_at": "2026-11-29T00:00:00Z"}

            store.routing_integrity_episode = episode
            sessions = assemble_sessions(store, tmux=None, local_host="fixture")
            await sessions.refresh()
            row = sessions.get("fixture:seat")
            assert read == ["fixture:seat"]
            assert (row["routing_integrity"], row["routing_integrity_reason"],
                    row["routing_integrity_event_id"], row["effective_model"]) == (
                "mismatch", "model_mismatch", "episode-1", "sonnet")
        finally:
            store.stop()

    asyncio.run(run())
