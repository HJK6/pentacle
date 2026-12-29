"""A failed or interrupted pull must leave earlier completed copies intact."""
import asyncio
import base64
import errno
import hashlib
from types import SimpleNamespace

import pytest

from agent_orch import fetch_attachments as fetch


@pytest.mark.parametrize("failure", ["initial", "midway", "disconnect", "cancel", "finalize", "fsync"])
def test_failed_copy_is_private_and_removed(tmp_path, monkeypatch, failure):
    earlier = tmp_path / "earlier.mp4"
    earlier.write_bytes(b"completed")
    body = b"x" * (fetch.PIECE + 1)
    item = dict(filename="clip.mp4", size=len(body), mime="video/mp4",
                key=hashlib.sha256(body).hexdigest(), receipt="private")
    calls = []

    def space(folder):
        assert folder.parent == tmp_path
        free = 25_000_000_000 + len(body)
        if failure == "initial":
            free -= 1
        if failure == "midway" and calls:
            free = 25_000_000_000  # Still one byte to write.
        return SimpleNamespace(free=free)

    def full(fd):
        raise OSError(errno.ENOSPC, "disk full")

    async def ask(action, **fields):
        assert fields["receipt"] == item["receipt"]
        assert not list(tmp_path.glob("copy-*/attachment.mp4"))
        partial, = tmp_path.glob("copy-*/receiving")
        assert partial.stat().st_mode & 0o777 == 0o600
        calls.append(action)
        if action == "complete":
            assert failure == "finalize"
            assert partial.read_bytes() == body
            raise asyncio.CancelledError
        assert action == "read"
        offset, size = fields["offset"], fields["length"]
        assert (offset, size) == ((0, fetch.PIECE) if len(calls) == 1 else (fetch.PIECE, 1))
        if offset:
            if failure == "disconnect":
                raise ConnectionError("interrupted")
            if failure == "cancel":
                raise asyncio.CancelledError
        return dict(offset=offset, data_b64=base64.b64encode(body[offset:offset+size]).decode())

    expected = {"initial": ValueError, "midway": ValueError, "disconnect": ConnectionError,
                "cancel": asyncio.CancelledError, "finalize": asyncio.CancelledError, "fsync": OSError}
    with monkeypatch.context() as patch:
        patch.setattr(fetch.shutil, "disk_usage", space)
        if failure == "fsync":
            patch.setattr(fetch.os, "fsync", full)
        with pytest.raises(expected[failure]) as caught:
            asyncio.run(fetch.receive(ask, item, tmp_path))
    if failure == "fsync":
        assert caught.value.errno == errno.ENOSPC
    if failure in ("initial", "midway"):
        assert str(caught.value) == "no room"
    assert calls == {"initial": [], "midway": ["read"], "finalize": ["read", "read", "complete"]}.get(
        failure, ["read", "read"])
    assert list(tmp_path.iterdir()) == [earlier] and earlier.read_bytes() == b"completed"
