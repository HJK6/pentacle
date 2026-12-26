"""A daemon-side video store in a temporary folder, with made-up films and no real tools unless asked."""
import asyncio
import base64
from contextlib import asynccontextmanager
from pathlib import Path
import subprocess

from chat_video_place import FolderPlace, hash_file
from chat_video_prepare import Film
from chat_video_settings import VideoSettings
from chat_videos import ChatVideos
from test_managed_attachment_upload import AUTH, fixture

OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:synthetic", "credential_id": "synthetic"}
OTHER_SEAT = {**AUTH, "stream_id": "test-host:other"}
SETTINGS = VideoSettings(enabled=True, ffmpeg="ffmpeg", ffprobe="ffprobe", max_bytes=4_000_000,
                         free_floor_bytes=1_000, notice_bytes=1_000_000_000)
JPEG = b"\xff\xd8\xff synthetic still"


class RoomyPlace(FolderPlace):
    """The folder, with free space a test can choose."""
    free = 10**12

    async def free_bytes(self):
        await super().free_bytes()
        return self.free


class CopyPreparer:
    """Keeps the bytes as they are. `gate` holds a preparation, `refuse` ends it."""

    def __init__(self):
        self.gate, self.refuse, self.started = None, None, asyncio.Event()

    async def prepare(self, source, folder, name, before_copy):
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.refuse is not None:
            raise self.refuse
        await before_copy()
        film = Path(folder) / f"{name}.mp4"
        film.write_bytes(Path(source).read_bytes())
        sha256, size = hash_file(film)
        return Film(film, sha256, size, 1500, 320, 180, JPEG + name.encode(), 320, 180)


@asynccontextmanager
async def videos_fixture(tmp_path, *, settings=SETTINGS, preparer=None, start=True, **kwargs):
    async with fixture(tmp_path) as (blobs, store):
        videos = ChatVideos(store, blobs, RoomyPlace(tmp_path / "videos"), settings,
                            preparer=preparer or CopyPreparer(), **{"sends_to": lambda _stream: True, **kwargs})
        if start:
            await videos.start()
        try:
            yield videos, store
        finally:
            await videos.stop()


async def call(videos, verb, *, auth=AUTH, owner="connection", **fields):
    return await videos.wire_handlers()["chat_video." + verb](
        {"type": "chat_video." + verb, "request_id": "request-" + verb, "_auth_context": auth,
         "_client_websocket": owner, **fields})


async def send_pieces(videos, body, *, piece=1024 * 1024, name="clip.mp4", auth=AUTH, owner="connection", **fields):
    begun = await call(videos, "begin", auth=auth, owner=owner, name=name, size_bytes=len(body), **fields)
    if begun["state"] == "ready":
        return begun["video_id"]
    for offset in range(0, len(body), piece):
        answer = await call(videos, "append", auth=auth, owner=owner, video_id=begun["video_id"], offset=offset,
                            data_b64=base64.b64encode(body[offset:offset + piece]).decode())
        assert answer["next_offset"] == min(offset + piece, len(body))
    return begun["video_id"]


async def settled(videos, video_id, *, auth=AUTH, owner="connection"):
    async with asyncio.timeout(30):
        while (answer := await call(videos, "get", auth=auth, owner=owner, video_id=video_id))["state"] != "ready":
            await asyncio.sleep(0.01)
    return answer


async def store_film(videos, body=b"synthetic film", *, auth=AUTH, owner="connection", **fields):
    video_id = await send_pieces(videos, body, auth=auth, owner=owner, **fields)
    await call(videos, "finish", auth=auth, owner=owner, video_id=video_id)
    return (await settled(videos, video_id, auth=auth, owner=owner))["video"]


def rows(store):
    return store.submit(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM v2_chat_videos ORDER BY uploaded_at")])


async def change(store, video_id, **fields):
    names = ",".join(f"{name}=?" for name in fields)
    await store.submit(lambda conn: (conn.execute(f"UPDATE v2_chat_videos SET {names} WHERE video_id=?",
                                                  (*fields.values(), video_id)), conn.commit()))


def films(tmp_path):
    return sorted(path.name for path in (tmp_path / "videos").glob("??/*"))


def work_files(tmp_path):
    return sorted(path.name for path in (tmp_path / "videos" / ".work").iterdir())


def make_film(path, *, seconds=2, size="320x180", source="testsrc2", video=("-c:v", "libx264", "-pix_fmt", "yuv420p"),
              audio=("-map", "1:a", "-c:a", "aac"), extra=()):
    """A made-up film from the test sources of ffmpeg."""
    source += (":" if "=" in source else "=") + f"size={size}:rate=30"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", source,
                    "-f", "lavfi", "-i", "sine=frequency=440", "-map", "0:v", *video, *audio,
                    "-t", str(seconds), *extra, str(path)], check=True)
    return path
