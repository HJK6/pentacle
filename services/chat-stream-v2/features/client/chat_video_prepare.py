"""Turn an uploaded file into a film a chat can play: check it, take one still, put the index first.

The picture and the sound are copied, never encoded again. The tools run one after another at
low priority as argument lists, in their own process group, with an empty environment and one
time limit for all of them. They read one local file whose name the daemon chose, as MP4 or MOV
only, and never follow a reference out of it.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sys

from attachment_locks import attachment_io, settle_future
from chat_video_place import hash_file
from chat_video_types import LENGTH_MAX_MS, SIDE_MAX

OUTPUT_MAX_BYTES = 1024 * 1024
STILL_MAX_BYTES = 4 * 1024 * 1024
# Allow the index to grow during remux. Bound the file itself, including the
# trailer, since a tool's approximate output size target can be exceeded.
REMUX_GROWTH_BYTES = 4 * 1024 * 1024
PREPARATION_OVERHEAD = STILL_MAX_BYTES + REMUX_GROWTH_BYTES
_LIMIT_OUTPUT = """
import os, resource, sys
limit = int(sys.argv[1])
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
os.execvpe(sys.argv[2], sys.argv[2:], {})
"""
STILL_SIDE = 1280
#: Eight-bit 4:2:0, and ten-bit for HEVC, are what phones and browsers decode.
PLAYABLE = {
    "h264": frozenset({"yuv420p", "yuvj420p"}),
    "hevc": frozenset({"yuv420p", "yuvj420p", "yuv420p10le"}),
}
_READ = ("-protocol_whitelist", "file", "-enable_drefs", "0", "-f", "mov")


class NotPlayable(ValueError):
    """The file is not a film a chat can play."""


@dataclass(frozen=True)
class Tracks:
    video: int
    audio: int | None
    codec: str
    width: int
    height: int
    duration: float


@dataclass(frozen=True)
class Film:
    path: Path
    sha256: str
    size: int
    duration_ms: int
    width: int
    height: int
    still: bytes
    still_width: int
    still_height: int


def _number(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _seen_size(stream: dict) -> tuple[int, int]:
    """Width and height as on screen: pixel shape and rotation applied."""
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    across, _, down = str(stream.get("sample_aspect_ratio") or "").partition(":")
    if _number(across) > 0 and _number(down) > 0:
        width = round(width * _number(across) / _number(down))
    turns = [_number(side.get("rotation")) for side in stream.get("side_data_list") or [] if "rotation" in side]
    if turns and round(abs(turns[0])) % 180 == 90:
        width, height = height, width
    return width, height


def choose_tracks(probed: dict) -> Tracks:
    """The main picture and the AAC sound, each chosen by what it is and not by its position."""
    streams = [s for s in probed.get("streams") or [] if isinstance(s, dict)]

    def flag(stream, name):
        return bool((stream.get("disposition") or {}).get(name))

    pictures = [s for s in streams if s.get("codec_type") == "video"
                and not flag(s, "attached_pic") and not flag(s, "timed_thumbnails")]
    sounds = [s for s in streams if s.get("codec_type") == "audio"]
    if not pictures:
        raise NotPlayable("no picture")
    main = max(pictures, key=lambda s: (flag(s, "default"), int(s.get("width") or 0) * int(s.get("height") or 0)))
    codec = str(main.get("codec_name") or "")
    if main.get("pix_fmt") not in PLAYABLE.get(codec, ()):
        raise NotPlayable("picture format")
    # Newer phones add a second sound track in a format of their own beside the AAC one.
    aac = [s for s in sounds if s.get("codec_name") == "aac"]
    if sounds and not aac:
        raise NotPlayable("sound format")
    sound = max(aac, key=lambda s: flag(s, "default")) if aac else None
    width, height = _seen_size(main)
    duration = _number((probed.get("format") or {}).get("duration"))
    if not (0 < width <= SIDE_MAX and 0 < height <= SIDE_MAX and 0 < duration <= LENGTH_MAX_MS / 1000):
        raise NotPlayable("size or length")
    return Tracks(int(main["index"]), None if sound is None else int(sound["index"]), codec, width, height, duration)


class Preparer:
    def __init__(self, ffmpeg: str, ffprobe: str, *, seconds: float) -> None:
        self._ffmpeg, self._ffprobe, self._seconds = ffmpeg, ffprobe, seconds
        nice = shutil.which("nice")
        self._low = (nice, "-n", "19") if nice else ()

    async def prepare(self, source: Path, folder: Path, name: str,
                      before_copy: Callable[[], Awaitable[None]]) -> Film:
        """The film and its still from `source`. The film lies in `folder` until its place takes it."""
        still, film = folder / f"{name}.jpg", folder / f"{name}.mp4"
        try:
            async with asyncio.timeout(self._seconds):
                tracks = choose_tracks(await self._probe(source, *_READ))
                await before_copy()
                await self._still(source, tracks, still)
                picture = await attachment_io(self._read_still, still)
                facts = await self._probe(still, "-protocol_whitelist", "file", "-f", "jpeg_pipe")
                shape = next((s for s in facts.get("streams") or [] if s.get("width") and s.get("height")), None)
                if shape is None:
                    raise NotPlayable("still")
                await attachment_io(still.unlink)
                await before_copy()
                await self._copy(source, tracks, film)
                done = choose_tracks(await self._probe(film, *_READ))
                # The copy is what plays, so its own facts count. Anything lost on the way refuses it.
                if ((done.codec, done.audio is None, done.width, done.height)
                        != (tracks.codec, tracks.audio is None, tracks.width, tracks.height)
                        or abs(done.duration - tracks.duration) > max(3.0, tracks.duration * 0.05)):
                    raise NotPlayable("copy differs")
                sha256, size = await attachment_io(hash_file, film)
        except TimeoutError as exc:
            raise NotPlayable("time limit") from exc
        finally:
            await attachment_io(still.unlink, missing_ok=True)
        return Film(film, sha256, size, max(1, round(done.duration * 1000)), done.width, done.height,
                    picture, int(shape["width"]), int(shape["height"]))

    async def _probe(self, path: Path, *reader: str) -> dict:
        output = await self._run(self._ffprobe, "-v", "error", *reader, "-show_format", "-show_streams",
                                 "-of", "json", "-i", f"file:{path}")
        try:
            probed = json.loads(output)
        except ValueError as exc:
            raise NotPlayable("unreadable") from exc
        if not isinstance(probed, dict):
            raise NotPlayable("unreadable")
        return probed

    async def _still(self, source: Path, tracks: Tracks, still: Path) -> None:
        scale = ("scale=iw*sar:ih,setsar=1,"
                 f"scale=w='min({STILL_SIDE},iw)':h='min({STILL_SIDE},ih)'"
                 ":force_original_aspect_ratio=decrease:force_divisible_by=2,format=yuvj420p")
        # A moment in, past a black first picture. A film too short for that gives its first one.
        for moment in (min(1.0, tracks.duration / 2), 0.0):
            await self._run(self._ffmpeg, "-nostdin", "-v", "error", "-y", "-threads", "2", *_READ,
                            "-ss", f"{moment:.3f}", "-i", f"file:{source}", "-map", f"0:{tracks.video}",
                            "-frames:v", "1", "-vf", scale, "-q:v", "4", "-map_metadata", "-1",
                            "-f", "mjpeg", f"file:{still}", file_limit=STILL_MAX_BYTES)
            if await attachment_io(lambda: still.is_file() and still.stat().st_size > 0):
                return
        raise NotPlayable("still")

    @staticmethod
    def _read_still(still: Path) -> bytes:
        with open(still, "rb") as handle:
            data = handle.read(STILL_MAX_BYTES + 1)
        if not data.startswith(b"\xff\xd8\xff") or len(data) > STILL_MAX_BYTES:
            raise NotPlayable("still")
        return data

    async def _copy(self, source: Path, tracks: Tracks, film: Path) -> None:
        limit = (await attachment_io(source.stat)).st_size + REMUX_GROWTH_BYTES
        sound = () if tracks.audio is None else ("-map", f"0:{tracks.audio}")
        # Metadata goes, the place of recording with it. The rotation is part of the picture track and stays.
        # Apple players open HEVC only under this tag.
        tag = ("-tag:v", "hvc1") if tracks.codec == "hevc" else ()
        await self._run(self._ffmpeg, "-nostdin", "-v", "error", "-y", *_READ, "-i", f"file:{source}",
                        "-map", f"0:{tracks.video}", *sound, "-c", "copy", *tag,
                        "-map_metadata", "-1", "-map_chapters", "-1", "-write_tmcd", "0",
                        "-movflags", "+faststart", "-f", "mp4", f"file:{film}", file_limit=limit)

    async def _run(self, tool: str, *arguments: str, file_limit: int | None = None) -> bytes:
        # Apply the limit in a fresh interpreter, never a pre-exec callback in this threaded daemon.
        prefix = () if file_limit is None else (sys.executable, "-I", "-S", "-c", _LIMIT_OUTPUT, str(file_limit))
        process = await asyncio.create_subprocess_exec(
            *self._low, *prefix, tool, *arguments, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env={}, start_new_session=True)
        try:
            try:
                await process.stdout.readexactly(OUTPUT_MAX_BYTES + 1)
                raise NotPlayable("too much output")
            except asyncio.IncompleteReadError as exc:
                output = exc.partial
            if await process.wait():
                raise NotPlayable("tool refused")
            return output
        finally:
            # The whole group, so nothing of a stopped preparation goes on.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            await settle_future(asyncio.ensure_future(process.wait()))
