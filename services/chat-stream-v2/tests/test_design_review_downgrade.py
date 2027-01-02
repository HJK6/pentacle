"""Rollback of design review comments: the daemon before them, on a store that has them.

The base commit's own asset code is taken from git and run in a child process against the
store this candidate wrote. It must answer not found for the reserved id, list nothing extra
and accept no write; back on the candidate every comment is intact.
"""
from __future__ import annotations

import json
import subprocess
import sys
import io
import tarfile
from pathlib import Path

import pytest

from assets import Assets
from test_design_review_comments import ASKER, OPERATOR, aid, ask, listed, pin, wired

# Version 3.1.1: the last released daemon without design review bindings.
BASE = "92626fcfcb8531bfa537be40bb73f00c7ddcb43b"
ROOT = Path(__file__).resolve().parents[3]

OLD_DAEMON = r"""
import asyncio, json, sys
root, db, asset_id, asker = sys.argv[1:]
sys.path[:0] = [root + "/services/chat-stream-v2", root + "/services"]
from assets import Assets

async def main():
    assets = Assets(db)
    await assets.start()
    operator = {"operator_authenticated": True}
    seat = {"stream_id": asker, "token_verified": True}
    calls = {
        "list": {"type": "asset.comments.list", "stream_id": asker, "asset_id": asset_id, "_auth_context": operator},
        "list_seat": {"type": "asset.comments.list", "asset_id": asset_id, "_auth_context": seat},
        "add": {"type": "asset.comment.add", "stream_id": asker, "asset_id": asset_id, "section_id": "overview",
                "block_id": "pin-1", "excerpt": "Overview", "body": "old daemon", "_auth_context": operator},
        "get": {"type": "asset.get", "stream_id": asker, "asset_id": asset_id, "_auth_context": operator},
        "assets": {"type": "asset.list", "stream_id": asker, "_auth_context": operator},
    }
    out = {}
    for name, msg in calls.items():
        out[name] = await assets.asset({**msg, "request_id": name})
    await assets.stop()
    print(json.dumps(out))

asyncio.run(main())
"""


def _base_tree(tmp_path: Path) -> Path:
    made = subprocess.run(["git", "-C", str(ROOT), "archive", BASE, "services", "pentacle-chat-core/*.json",
                           "pentacle-chat-core/tests/fixtures"],
                          capture_output=True)
    if made.returncode:
        pytest.skip(f"base commit {BASE[:12]} is not in this checkout: {made.stderr.decode()[:200]}")
    tree = tmp_path / "base"
    with tarfile.open(fileobj=io.BytesIO(made.stdout)) as archive:
        archive.extractall(tree, filter="data")
    return tree


@pytest.mark.asyncio
async def test_the_daemon_before_bindings_ignores_them_and_the_candidate_finds_them_again(tmp_path):
    path = tmp_path / "assets.db"
    async with wired(tmp_path, path=path) as env:
        notify, assets = env[0], env[6]
        await ask(env, "q-rollback")
        await pin(assets, "q-rollback", "Survives rollback")
        before = (await listed(assets, "q-rollback"))["comments"]
        await assets.stop()
        old = subprocess.run([sys.executable, "-c", OLD_DAEMON, str(_base_tree(tmp_path)), str(path),
                              aid("q-rollback"), ASKER], capture_output=True, text=True, timeout=120)
        assert old.returncode == 0, old.stderr[-2000:]
        replies = json.loads(old.stdout.strip().splitlines()[-1])
        assert replies["list"]["error_code"] == "asset_not_found", replies["list"]
        assert replies["list_seat"]["error_code"] == "asset_unauthorized", replies["list_seat"]
        assert replies["add"]["error_code"] == "asset_not_found", replies["add"]
        assert replies["get"]["error_code"] == "asset_not_found", replies["get"]
        assert replies["assets"]["type"] == "asset.list.ok" and replies["assets"]["assets"] == []
        again = Assets(str(path), sessions=env[4])
        await again.start()
        notify.report_assets, again.notify = again, notify
        try:
            after = await listed(again, "q-rollback")
            assert after["comments"] == before and after["design_review"]["open"] is True
            assert (await pin(again, "q-rollback", "After upgrade"))["comment"]["block_id"] == "pin-2"
            assert (await again.asset({"type": "asset.comments.list", "request_id": "x", "asset_id": aid("q-rollback"),
                                       "_auth_context": OPERATOR}))["type"] == "asset.comments.list.ok"
        finally:
            await again.stop()
