"""Shared fixtures for the assistant mirror tests.

Mirror reads run on the feature reader, which needs a file-backed Store, so
these tests open their stores at `file_db()`. Importing `mirror_fate_agreement`
into a test module checks, for every append there, that the writer's mirror
fate names exactly the row the source lookup finds.
"""
import atexit
from pathlib import Path
import shutil
import tempfile

import pytest

from store import Store

_DIR = []


@pytest.fixture(autouse=True)
def _file_db_dir(tmp_path):
    _DIR[:] = [tmp_path, 0]
    yield
    _DIR.clear()


def file_db() -> str:
    """A fresh database path in its own directory of this test's tmp_path (a store keeps its archive beside it)."""
    if not _DIR:  # a module reusing these helpers without the fixture
        root = Path(tempfile.mkdtemp(prefix="mirror-store-"))
        atexit.register(shutil.rmtree, root, True)
        _DIR[:] = [root, 0]
    _DIR[1] += 1
    folder = _DIR[0] / f"store-{_DIR[1]}"
    folder.mkdir()
    return str(folder / "sessions.db")


@pytest.fixture(autouse=True)
def mirror_fate_agreement(monkeypatch):
    """Every committed source row's fate equals today's lookup by source id."""
    checked = []
    append = Store.append_session_events_lifecycle_cas

    async def agreeing(self, entries, *, limit, commit_gaps_ms=None, mirror_fates=None):
        fates = [] if mirror_fates is None else mirror_fates
        start = len(fates)
        inserted = await append(self, entries, limit=limit, commit_gaps_ms=commit_gaps_ms, mirror_fates=fates)
        assert len(fates) - start == len(inserted or [])
        for seq, fate in zip(inserted or [], fates[start:]):
            if isinstance(seq, int):
                row = await self.submit(lambda conn, seq=seq: Store._mirror_event_for_source_conn(conn, seq))
                assert (fate and fate[0]) == (row and row["daemon_seq"]), (seq, fate, row)
                assert fate is None or fate[1] == row["stream_id"]
                checked.append((seq, fate))
            else:
                assert fate is None
        return inserted
    monkeypatch.setattr(Store, "append_session_events_lifecycle_cas", agreeing)
    return checked
