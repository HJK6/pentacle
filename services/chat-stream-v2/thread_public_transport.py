"""Local-only inherited OS lock for public thread physical submission."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import time


ACTIVE_FD = ContextVar("thread_public_transport_fd", default=None)


def _open_lock(store_path, claim):
    if not isinstance(claim, dict) or not all(isinstance(claim.get(key), str) and claim[key]
                                               for key in ("stream_id", "request_id")):
        raise ValueError("thread_public_append_fence_invalid")
    base = Path(store_path).absolute().parent / "thread-public-transport-locks"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("thread_public_append_fence_invalid")
    name = hashlib.sha256((claim["stream_id"] + "\0" + claim["request_id"]).encode()).hexdigest()
    fd = os.open(base / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError("thread_public_append_fence_invalid")
    return fd


@asynccontextmanager
async def local_barrier(store_path, claim, *, timeout=12.0):
    """Acquire after every inherited local sender has exited, or fail closed."""
    fd = _open_lock(store_path, claim)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError("thread_public_append_fence_busy") from None
                await asyncio.sleep(0.05)
        token = ACTIVE_FD.set(fd)
        try:
            yield fd
        finally:
            ACTIVE_FD.reset(token)
    finally:
        os.close(fd)
