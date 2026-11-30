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
            job.hooks.on_events_stage_done = events_archived
            await job.run_pass()
            assert stages == [("sessions", 0), ("events", tmp_path)]
        finally:
            store.stop()

    asyncio.run(run())


def test_blob_kick_runs_after_the_commit_and_before_upload_ok(tmp_path):
    import base64
    from types import SimpleNamespace

    from blobs import Promptless
    from main import assemble_blobs

    async def run():
        blobs = assemble_blobs(str(tmp_path / "blobs"))
        await blobs.start()
        seen = []

        async def principal(msg):
            return "operator:fixture"

        async def kick_blob(principal, sha):
            seen.append(("kick", principal, blobs._path_for(sha).exists()))

        blobs.error_alerts = SimpleNamespace(finisher=SimpleNamespace(kick_blob=kick_blob), principal=principal)
        owner = object()
        await blobs._on_init({"request_id": "r1", "size_hint_bytes": 5, "_client_websocket": owner}, Promptless)
        reply = await blobs._on_chunk(
            {"request_id": "r1", "data_b64": base64.b64encode(b"bytes").decode(), "final": True}, Promptless)
        seen.append(("reply", reply["type"]))
        assert seen == [("kick", "operator:fixture", True), ("reply", Promptless.upload_ok)]

    asyncio.run(run())


def test_voice_milestone_failure_propagates_out_of_the_voice_finish(tmp_path):
    import hashlib
    from types import SimpleNamespace

    import pytest

    from main import assemble_blobs

    async def run():
        blobs = assemble_blobs(str(tmp_path / "blobs"))

        async def complete_unmanaged_upload(**_kwargs):
            return "f" * 64

        async def voice_milestone(*args, **kwargs):
            raise RuntimeError("milestone write failed")

        blobs.attachment_store = SimpleNamespace(complete_unmanaged_upload=complete_unmanaged_upload)
        blobs.error_alerts = SimpleNamespace(store=SimpleNamespace(voice_milestone=voice_milestone))
        up = SimpleNamespace(hasher=hashlib.sha256(), voice_operation=("operator:fixture", "op-1"))
        with pytest.raises(RuntimeError, match="milestone write failed"):
            await blobs._finish_voice(up)

    asyncio.run(run())
