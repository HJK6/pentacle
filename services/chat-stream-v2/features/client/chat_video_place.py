"""Where chat videos lie. Each film's row names its place, and every byte goes through it.

A place that does not answer raises `PlaceAway`, which says nothing about the films in it:
an outage never looks like a missing film. The folder below is the only place today.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from functools import partial
import hashlib
import os
from pathlib import Path
import re
import stat

KEY = re.compile(r"[0-9a-f]{2}/vid-[0-9a-f]{32}\.mp4")
MARKER = ".chat-videos"
SCRATCH = ".work"
READ_SECONDS = 5.0
#: Writing and hashing one whole film.
FILM_SECONDS = 60.0
BLOCK = 1024 * 1024


class PlaceAway(Exception):
    """The place cannot be reached right now."""


def place_key(video_id: str) -> str:
    """One file per film id, never shared between films with the same bytes."""
    return f"{video_id[4:6]}/{video_id}.mp4"


def hash_file(path) -> tuple[str, int]:
    hasher, size = hashlib.sha256(), 0
    with open(path, "rb") as source:
        while block := source.read(BLOCK):
            hasher.update(block)
            size += len(block)
    return hasher.hexdigest(), size


class FolderPlace:
    """One folder on this machine, with its own workers and a time limit on each call."""

    def __init__(self, root, *, name: str = "folder", read_seconds: float = READ_SECONDS,
                 film_seconds: float = FILM_SECONDS) -> None:
        self.name = name
        self.root = Path(os.path.abspath(root))
        self.scratch = self.root / SCRATCH
        self._read_seconds, self._film_seconds = read_seconds, film_seconds
        self._workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"video-{name}")

    # -- the interface -----------------------------------------------------

    async def open(self, *, create: bool) -> None:
        """Empty the work folder. `create` only while no film names this place: a folder
        that should hold films and does not is an outage, not a fresh start."""
        await self._call(self._open, create)

    async def free_bytes(self) -> int:
        return await self._call(self._free_bytes)

    async def put(self, source, key: str) -> None:
        """Take over a finished file from the work folder."""
        await self._call(self._put, source, key, seconds=self._film_seconds)

    async def size(self, key: str) -> int | None:
        """The film's size, or None when the place is there and the film is not."""
        return await self._call(self._size, key)

    async def read(self, key: str, offset: int, length: int) -> bytes:
        return await self._call(self._read, key, offset, length)

    async def verify(self, key: str, sha256: str, size: int) -> bool | None:
        """Whether the film has these bytes, or None when the place is there and the film is not."""
        return await self._call(self._verify, key, sha256, size, seconds=self._film_seconds)

    async def remove(self, key: str) -> None:
        await self._call(self._remove, key)

    def close(self) -> None:
        self._workers.shutdown(wait=False, cancel_futures=True)

    # -- on this place's workers -------------------------------------------

    async def _call(self, fn, *args, seconds: float | None = None):
        future = asyncio.get_running_loop().run_in_executor(self._workers, partial(fn, *args))
        try:
            async with asyncio.timeout(self._read_seconds if seconds is None else seconds):
                return await future
        except TimeoutError as exc:
            raise PlaceAway(self.name) from exc

    @contextmanager
    def _folder(self, name: str | None = None):
        # Walk from the filesystem root without following a link, and keep the folder open
        # through the operation, so a replaced path cannot redirect it.
        with ExitStack() as stack:
            def opened(part, parent=None):
                fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, fd)
                return fd
            try:
                folder = opened(self.root.anchor)
                for part in self.root.parts[1:]:
                    folder = opened(part, folder)
                os.stat(MARKER, dir_fd=folder, follow_symlinks=False)
            except OSError as exc:
                raise PlaceAway(self.name) from exc
            if name is None:
                yield folder
                return
            try:
                shard = opened(name, folder)
            except FileNotFoundError:
                shard = None
            except OSError as exc:
                raise PlaceAway(self.name) from exc
            yield shard

    @contextmanager
    def _film(self, key: str):
        """The open film, or None when its folder is there and it is not."""
        if not KEY.fullmatch(key):
            raise ValueError("chat_video_key_invalid")
        shard, name = key.split("/")
        with self._folder(shard) as folder:
            if folder is None:
                yield None
                return
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            except FileNotFoundError:
                yield None
                return
            except OSError as exc:
                raise PlaceAway(self.name) from exc
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise PlaceAway(self.name)
                yield fd
            except OSError as exc:
                raise PlaceAway(self.name) from exc
            finally:
                os.close(fd)

    def _open(self, create: bool) -> None:
        if create:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(self.root / MARKER, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        with self._folder() as folder:
            try:
                os.mkdir(SCRATCH, 0o700, dir_fd=folder)
            except FileExistsError:
                pass
        with self._folder(SCRATCH) as work:
            for name in os.listdir(work):
                # Only this feature writes here, and only plain files.
                if stat.S_ISREG(os.stat(name, dir_fd=work, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=work)

    def _free_bytes(self) -> int:
        with self._folder() as folder:
            facts = os.fstatvfs(folder)
        return facts.f_bavail * facts.f_frsize

    def _put(self, source, key: str) -> None:
        if not KEY.fullmatch(key):
            raise ValueError("chat_video_key_invalid")
        shard, name = key.split("/")
        with self._folder() as folder:
            try:
                os.mkdir(shard, 0o700, dir_fd=folder)
                os.fsync(folder)
            except FileExistsError:
                pass
        with open(source, "rb") as finished:
            os.fsync(finished.fileno())
        with self._folder(SCRATCH) as work, self._folder(shard) as films:
            os.rename(Path(source).name, name, src_dir_fd=work, dst_dir_fd=films)
            os.chmod(name, 0o600, dir_fd=films)
            os.fsync(films)

    def _size(self, key: str) -> int | None:
        with self._film(key) as fd:
            return None if fd is None else os.fstat(fd).st_size

    def _read(self, key: str, offset: int, length: int) -> bytes:
        with self._film(key) as fd:
            if fd is None:
                raise PlaceAway(self.name)
            data = os.pread(fd, length, offset)
            if len(data) != length:
                raise PlaceAway(self.name)
            return data

    def _verify(self, key: str, sha256: str, size: int) -> bool | None:
        with self._film(key) as fd:
            if fd is None:
                return None
            if os.fstat(fd).st_size != size:
                return False
            hasher = hashlib.sha256()
            offset = 0
            while block := os.pread(fd, BLOCK, offset):
                hasher.update(block)
                offset += len(block)
            return offset == size and hasher.hexdigest() == sha256

    def _remove(self, key: str) -> None:
        with self._film(key) as fd:
            if fd is None:
                return
        shard, name = key.split("/")
        with self._folder(shard) as folder:
            os.unlink(name, dir_fd=folder)
            os.fsync(folder)
