"""The Store writes no lifecycle-authority audit row of its own (D5 reactions
P6); the audit belongs to `store_lifecycle_authority`, on the Store writer."""

import asyncio
import re
from pathlib import Path

from store import Store

ROOT = Path(__file__).resolve().parents[1]

#: Per chat-core file, the feature calls that moved out.
MOVED = {
    "store.py": (r"lifecycle_authority\.audit\(", r"def lifecycle_authority_audit\("),
}


def test_store_core_names_no_moved_feature_write():
    found = [f"{name}:{number}: {line.strip()}"
             for name, patterns in MOVED.items()
             for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
             if any(re.search(pattern, line) for pattern in patterns)]
    assert found == []


def test_appended_audit_row_is_committed_on_the_store_writer(tmp_path):
    import store_lifecycle_authority as lifecycle_authority

    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            await lifecycle_authority.append_audit(
                store, action="manager_close", actor_kind="unauthenticated", target_stream_id="h:t",
                reason="dropped for an unverified caller", result="refused")
            rows = await store.lifecycle_authority_audit_rows("h:t")
            assert [(r["action"], r["result"], r["reason"]) for r in rows] == [
                ("manager_close", "refused", None)]
        finally:
            store.stop()

    asyncio.run(run())
