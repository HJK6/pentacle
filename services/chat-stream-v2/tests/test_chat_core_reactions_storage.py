"""Blob upload and retention name no feature to tell it about a recorded fact
(D5 reactions P5); `main.py` attaches the reactions."""

import asyncio
import re
from pathlib import Path

from store import Store

ROOT = Path(__file__).resolve().parents[1]

#: Per chat-core file, the reaction calls that moved to assembly.
MOVED = {
    "blobs.py": (r"kick_blob", r"voice_milestone"),
    "retention.py": (r"prune_generation_history_conn", r"sweep_managed"),
}


def test_storage_core_names_no_moved_reaction():
    found = [f"{name}:{number}: {line.strip()}"
             for name, patterns in MOVED.items()
             for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
             if any(re.search(pattern, line) for pattern in patterns)]
    assert found == []


def test_retention_pass_reaches_each_archive_stage_once_in_order(tmp_path):
    from main import assemble_retention
    from retention import RetentionConfig

    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            job = assemble_retention(store, RetentionConfig(blob_root=tmp_path / "blobs"))
            stages = []

            async def sessions_archived(result):
                stages.append(("sessions", result.sessions_moved))

            async def events_archived(result, archive_path):
                stages.append(("events", Path(archive_path).parent))

            job.hooks.on_sessions_archived = sessions_archived
            job.hooks.on_events_archived = events_archived
            await job.run_pass()
            assert stages == [("sessions", 0), ("events", tmp_path)]
        finally:
            store.stop()

    asyncio.run(run())
