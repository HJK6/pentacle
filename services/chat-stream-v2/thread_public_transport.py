"""Local-only inherited OS lock for public thread physical submission."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import time

from tmux_transport import CHAT_GUARDS, ChatGuard, INPUT_GUARD_FDS as ACTIVE_FDS


@contextmanager
def dispatch_barrier(store_path, *, exclusive=False, chat=None):
    """Independent witness for global settings, even if a request file is lost.

    Every active local sender shares the store directory lock with its child.
    Exclusive recovery never waits and never clears a destination quarantine.
    """
    parent = Path(store_path).absolute().parent
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        info = os.fstat(fd)
        guards = CHAT_GUARDS if chat else ACTIVE_FDS
        token = guards.set((*guards.get(), ChatGuard(fd, *chat) if chat else fd))
        try:
            yield info.st_dev, info.st_ino
        finally:
            guards.reset(token)
    finally:
        os.close(fd)


def _open_lock(store_path, claim, *, create, expected=None):
    if not isinstance(claim, dict) or not all(isinstance(claim.get(key), str) and claim[key]
                                               for key in ("stream_id", "request_id")):
        raise ValueError("thread_public_append_fence_invalid")
    base = Path(store_path).absolute().parent / "thread-public-transport-locks"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("thread_public_append_fence_invalid")
    name = hashlib.sha256((claim["stream_id"] + "\0" + claim["request_id"]).encode()).hexdigest()
    flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    fd = os.open(base / name, flags, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError("thread_public_append_fence_invalid")
    if expected is not None and (info.st_dev, info.st_ino) != expected:
        os.close(fd)
        raise ValueError("thread_public_append_fence_invalid")
    return fd


@asynccontextmanager
async def local_barrier(store_path, claim, *, timeout=12.0, create=True, expected=None):
    """Acquire after every inherited local sender has exited, or fail closed."""
    fd = _open_lock(store_path, claim, create=create, expected=expected)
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
        token = ACTIVE_FDS.set((*ACTIVE_FDS.get(), fd))
        try:
            yield fd
        finally:
            ACTIVE_FDS.reset(token)
    finally:
        os.close(fd)
