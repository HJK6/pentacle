"""Videos in chat: their rows, their uploads and the verbs that serve them.

A film is uploaded in acknowledged pieces, prepared once and kept as one file per id. Its row is
written only when the prepared film exists, so an upload or a preparation that a restart cut off
leaves nothing but a work file, which the next start empties. Until its row is ready, an upload
belongs to the connection that began it.

Completed uploads have no age limit. Cleanup handles only unfinished work.
A sent film keeps its row and its still even if its file becomes unavailable.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from contextvars import Context
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import json
import logging
import time
from typing import Any
import uuid

from attachment_locks import attachment_io, settle_future
from chat_attachment_types import AttachmentError, verified_uploader
from chat_video_place import FolderPlace, PlaceAway, place_key
from chat_video_prepare import PREPARATION_OVERHEAD, Film, NotPlayable, Preparer
from chat_video_settings import VideoSettings
from chat_video_types import (
    AWAY, BUSY, GONE, INTERRUPTED, NO_ROOM, NOT_PLAYABLE, OTHER_CHAT, PIECE_MAX_BYTES, SWITCHED_OFF,
    VIDEO_MEDIA_TYPE, is_video_id, too_big, video_filename,
)
from sessions import VerbError
from store_attachments import auth_fingerprint
import operator_videos

log = logging.getLogger("chat_streamd_v2.chat_videos")

DDL = """CREATE TABLE IF NOT EXISTS v2_chat_videos (
    video_id TEXT PRIMARY KEY,
    request_key TEXT NOT NULL,
    auth_fingerprint TEXT NOT NULL,
    original_sha256 TEXT NOT NULL,
    original_bytes INTEGER NOT NULL CHECK(original_bytes > 0),
    file_sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
    filename TEXT NOT NULL,
    duration_ms INTEGER NOT NULL CHECK(duration_ms > 0),
    width INTEGER NOT NULL CHECK(width > 0),
    height INTEGER NOT NULL CHECK(height > 0),
    still_upload_id TEXT NOT NULL,
    still_sha256 TEXT NOT NULL,
    still_bytes INTEGER NOT NULL,
    still_width INTEGER NOT NULL,
    still_height INTEGER NOT NULL,
    auth_kind TEXT NOT NULL CHECK(auth_kind IN ('seat','operator')),
    principal_id TEXT NOT NULL,
    seat_stream_id TEXT,
    seat_generation TEXT,
    credential_id TEXT,
    uploaded_at TEXT NOT NULL,
    sent_at TEXT,
    state TEXT NOT NULL CHECK(state IN ('storing','ready','discarding','gone')),
    place TEXT NOT NULL,
    place_key TEXT NOT NULL,
    UNIQUE(auth_fingerprint, request_key),
    UNIQUE(place, place_key)
)"""
UNDER_WAY_PER_SENDER = 2
UNDER_WAY_IN_ALL = 4
IDLE_SECONDS = 600.0
NOTICE_KEY = "chat_videos_notice"


def stamp(when: datetime | None = None) -> str:
    """One fixed form, so the text sorts by time."""
    return (when or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="microseconds")


def refusal(code: str, sentence: str, **fields) -> VerbError:
    return VerbError(code, sentence, **fields)


def attachment(row: dict, publisher: dict | None = None) -> dict:
    """What one message carries. `upload_id` is the film's id."""
    result = {
        "key": row["file_sha256"], "mime": VIDEO_MEDIA_TYPE, "size": row["size_bytes"],
        "filename": row["filename"], "upload_id": row["video_id"], "uploaded_at": row["uploaded_at"],
        "uploader": {"auth_kind": row["auth_kind"], "principal_id": row["principal_id"],
                     "stream_id": row["seat_stream_id"], "generation": row["seat_generation"],
                     "credential_id": row["credential_id"], "assistant_scope": None},
        "duration_ms": row["duration_ms"], "width": row["width"], "height": row["height"],
        "still": {"key": row["still_sha256"], "mime": "image/jpeg", "bytes": row["still_bytes"],
                  "width": row["still_width"], "height": row["still_height"]},
    }
    if row["auth_kind"] == "operator":
        del result["uploader"]
    if publisher is not None:
        result["publisher"] = publisher
    return result


def facts(row: dict) -> dict:
    """The film as it is now. A message's own copy never changes, so only this says whether it is stored."""
    return {**attachment(row), "stored": row["state"] == "ready"}


@dataclass
class _Upload:
    video_id: str
    owner: Any
    identity: dict
    filename: str
    size: int
    request_key: str
    path: Any
    sender: Any = None
    offset: int = 0
    hasher: Any = field(default_factory=hashlib.sha256)
    state: str = "receiving"
    error: VerbError | None = None
    task: asyncio.Task | None = None
    touched: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def still_needs(self) -> int:
        """Disk this upload will yet take: the rest of the original, and the prepared copy and its still."""
        return 2 * self.size - self.offset + PREPARATION_OVERHEAD


class ChatVideos:
    def __init__(self, store, blobs, place: FolderPlace, settings: VideoSettings, *,
                 desk_bound: Callable[[], bool] = lambda: False,
                 preparer: Preparer | None = None, sends_to: Callable[[str], bool] = lambda _stream: False,
                 tell_desk: Callable[[str, str], Awaitable[None]] | None = None, broadcast=None) -> None:
        self.store, self.blobs, self.place, self.settings = store, blobs, place, settings
        #: Every place a row can name. New films go to `place`.
        self.places = {place.name: place}
        self.desk_bound = desk_bound
        self.preparer = preparer
        if preparer is None and settings.takes_films:
            self.preparer = Preparer(settings.ffmpeg, settings.ffprobe, seconds=settings.prepare_seconds)
        self.sends_to = sends_to
        self.tell_desk = tell_desk
        self.broadcast = broadcast
        self.operator = operator_videos.OperatorVideos(self)
        self._uploads: dict[str, _Upload] = {}
        self._storing: set[str] = set()
        self._one = asyncio.Lock()
        self._ready = asyncio.Event()

    @property
    def takes_films(self) -> bool:
        return (self.settings.enabled and self.preparer is not None
                and (not self.settings.requires_desk or self.desk_bound()))

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        def create(conn):
            conn.execute(DDL)
            conn.execute(operator_videos.DDL)
            conn.commit()
        await self.write(create)

        def held(conn):
            return conn.execute("SELECT 1 FROM v2_chat_videos WHERE place=? LIMIT 1", (self.place.name,)).fetchone()
        try:
            await self.place.open(create=await self.store.read_feature(held) is None)
        except (PlaceAway, OSError):
            log.warning("chat videos: the place %s is away", self.place.name)
        self._ready.set()
        await self.settle()

    async def stop(self) -> None:
        for up in list(self._uploads.values()):
            await self._drop(up)
        for place in self.places.values():
            place.close()

    async def write(self, fn):
        return await self.store.submit(fn, settle_on_cancel=True)

    def wire_handlers(self) -> dict[str, Callable[[dict], Awaitable[dict]]]:
        return {
            **{"chat_attachment." + action: self.operator.pull for action in ("open", "read", "complete")},
            "chat_video.begin": self._on_begin,
            "chat_video.append": self._on_append,
            "chat_video.finish": self._on_finish,
            "chat_video.get": self._on_get,
            "chat_video.cancel": self._on_cancel,
            "chat_video.read": self._on_read,
            "chat_video.post": self._on_post,
            "chat_video.limits": self._on_limits,
        }

    async def _on_limits(self, msg: dict) -> dict:
        upload = self.takes_films and ((msg.get("_auth_context") or {}).get("token_verified") is True
                                       or self.operator.offered(msg))
        if upload and self.settings.requires_desk:
            try:
                await self._check_room(still_bytes=2 + PREPARATION_OVERHEAD)
            except VerbError:
                upload = False
        reply = {"type": "chat_video.limits.ok", "request_id": msg.get("request_id"),
                 "max_bytes": self.settings.max_bytes}
        if "recipient" in msg:
            upload = reply["receiver_ready"] = bool(upload and await self.operator.receiver_ready(msg))
        return dict(reply, upload=upload)

    # -- upload ------------------------------------------------------------

    async def _on_begin(self, msg: dict) -> dict:
        await self._await_ready()
        auth = msg.get("_auth_context") or {}
        if not self.takes_films and auth.get("token_verified"):
            raise refusal("chat_video_off", SWITCHED_OFF)
        sender = (self.operator.sender(auth, msg.get("_client_websocket"))
                  if auth.get("operator_authenticated") and not auth.get("token_verified") else None)
        identity = sender.uploader() if sender else self._uploader(msg)
        try:
            filename = video_filename(msg.get("name"))
        except AttachmentError as exc:
            raise refusal("chat_video_not_playable", NOT_PLAYABLE) from exc
        size = msg.get("size_bytes")
        if type(size) is not int or size <= 0:
            raise refusal("bad_request", "size_bytes must be a positive integer")
        if size > self.settings.max_bytes:
            raise refusal("chat_video_too_big", too_big(size, self.settings.max_bytes))
        request_key, sha256 = msg.get("request_key"), msg.get("sha256")
        if request_key is not None and (not isinstance(request_key, str) or not 0 < len(request_key) <= 256):
            raise refusal("bad_request", "request_key must be a short text")
        if request_key is not None and (row := await self._row_by_key(identity, request_key)) is not None:
            if row["state"] == "ready" and (row["original_sha256"], row["filename"]) == (sha256, filename):
                return self._answer("chat_video.begin.ok", msg, row)
            raise refusal("upload_request_conflict", "This request id already belongs to another upload.")
        await self._drop_idle()
        # From the count to the entry in the table nothing yields, except the disk question, which is asked first.
        free = await self._free_bytes()
        under_way = [up for up in self._uploads.values() if up.state in {"receiving", "preparing"}]
        if (len(under_way) >= UNDER_WAY_IN_ALL
                or sum(up.identity == identity for up in under_way) >= UNDER_WAY_PER_SENDER):
            raise refusal("chat_video_busy", BUSY, retryable=True)
        if free - sum(up.still_needs for up in under_way) - 2 * size - PREPARATION_OVERHEAD < self.settings.free_floor_bytes:
            raise refusal("chat_video_no_room", NO_ROOM)
        video_id = "vid-" + uuid.uuid4().hex
        self._uploads[video_id] = _Upload(
            video_id, msg.get("_client_websocket"), identity, filename, size, request_key or video_id,
            self.place.scratch / f"{video_id}.upload", sender=sender)
        return {"type": "chat_video.begin.ok", "request_id": msg.get("request_id"),
                "video_id": video_id, "state": "receiving", "next_offset": 0}

    async def _on_append(self, msg: dict) -> dict:
        up = await self._own(msg)
        async with up.lock:
            if up.state != "receiving":
                raise refusal("chat_video_not_receiving", INTERRUPTED)
            try:
                data = base64.b64decode(str(msg.get("data_b64") or ""), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise refusal("bad_request", "data_b64 is not base64") from exc
            if (msg.get("offset") != up.offset or not 0 < len(data) <= PIECE_MAX_BYTES
                    or up.offset + len(data) > up.size):
                await self._end(up)
                raise refusal("chat_video_piece_invalid", INTERRUPTED)

            def write():
                with open(up.path, "ab" if up.offset else "xb") as target:
                    target.write(data)
                up.hasher.update(data)
            try:
                await self._check_room()
                await attachment_io(write)
            except VerbError:
                await self._end(up)
                raise
            except OSError as exc:
                await self._end(up)
                raise self._disk_refusal(exc) from exc
            up.offset += len(data)
            up.touched = time.monotonic()
            return {"type": "chat_video.append.ok", "request_id": msg.get("request_id"),
                    "video_id": up.video_id, "next_offset": up.offset}

    async def _on_finish(self, msg: dict) -> dict:
        up = await self._own(msg)
        async with up.lock:
            if up.state == "receiving":
                if up.offset != up.size:
                    await self._end(up)
                    raise refusal("chat_video_incomplete", INTERRUPTED)
                up.state = "preparing"
                # A context of its own: the caller's authority and timing end with its request.
                up.task = asyncio.create_task(self._prepare(up), name="chat-video-prepare", context=Context())
        return self._state(msg, up)

    async def _on_get(self, msg: dict) -> dict:
        """The state of the caller's own upload, or the facts of a film the caller may play."""
        await self._await_ready()
        up = self._uploads.get(str(msg.get("video_id") or ""))
        if up is not None and up.owner is msg.get("_client_websocket"):
            return self._state(msg, await self._own(msg))
        return self._answer("chat_video.get.ok", msg, await self._visible(msg))

    async def _on_cancel(self, msg: dict) -> dict:
        await self._drop(await self._own(msg))
        return {"type": "chat_video.cancel.ok", "request_id": msg.get("request_id")}

    def _state(self, msg: dict, up: _Upload) -> dict:
        if up.state == "refused":
            self._uploads.pop(up.video_id, None)
            raise up.error
        return {"type": msg["type"] + ".ok", "request_id": msg.get("request_id"),
                "video_id": up.video_id, "state": up.state}

    async def _prepare(self, up: _Upload) -> None:
        kept = False
        try:
            try:
                async with self._one:
                    await self._check_room()
                    film = await self.preparer.prepare(up.path, self.place.scratch, up.video_id,
                                                       self._check_room)
                    # The remux can change the size. Check actual free space before committing the still.
                    await self._check_room(prepared=up, still_bytes=len(film.still))
                    if up.sender:
                        self.operator.check(up.sender)
                    still = await self.blobs.store_managed(
                        request_id="video-still:" + up.video_id, filename="still.jpg",
                        data=film.still, identity=up.identity)
                    self._storing.add(up.video_id)
                    kept = True
                    await settle_future(asyncio.create_task(self._keep(up, film, still)))
                self._uploads.pop(up.video_id, None)
            except NotPlayable as exc:
                log.info("chat video refused: %s", exc)
                raise refusal("chat_video_not_playable", NOT_PLAYABLE) from exc
            except PlaceAway as exc:
                raise refusal("chat_video_away", AWAY, retryable=True) from exc
            except OSError as exc:
                raise self._disk_refusal(exc) from exc
        except VerbError as exc:
            up.state, up.error, up.touched = "refused", exc, time.monotonic()
        except asyncio.CancelledError:
            if kept:
                await settle_future(asyncio.create_task(self._discard(up.video_id)))
            raise
        except Exception:
            log.exception("chat video preparation failed")
            up.state, up.error, up.touched = "refused", refusal("chat_video_failed", INTERRUPTED), time.monotonic()
        finally:
            self._storing.discard(up.video_id)
            await attachment_io(self._clean, up)

    async def _keep(self, up: _Upload, film: Film, still: dict) -> None:
        """The row first, then the file, then `ready`: a crash in between is settled at the next start."""
        key = place_key(up.video_id)
        row = {
            "video_id": up.video_id, "request_key": up.request_key, "auth_fingerprint": auth_fingerprint(up.identity),
            "original_sha256": up.hasher.hexdigest(), "original_bytes": up.size, "file_sha256": film.sha256,
            "size_bytes": film.size, "filename": up.filename, "duration_ms": film.duration_ms,
            "width": film.width, "height": film.height, "still_upload_id": still["upload_id"],
            "still_sha256": still["blob_sha"], "still_bytes": still["bytes"], "still_width": film.still_width,
            "still_height": film.still_height,
            **{name: up.identity[name] for name in
               ("auth_kind", "principal_id", "seat_stream_id", "seat_generation", "credential_id")},
            "uploaded_at": stamp(), "state": "storing", "place": self.place.name, "place_key": key,
        }

        def insert(conn):
            if up.sender:
                self.operator.check(up.sender)
            with conn:
                conn.execute(f"INSERT INTO v2_chat_videos({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                             tuple(row.values()))
        await self.write(insert)
        try:
            await self.place.put(film.path, key)
        except OSError:
            await self._discard(up.video_id)
            raise
        await self._mark_ready(up.video_id)

    async def _mark_ready(self, video_id: str) -> None:
        def ready(conn):
            with conn:
                conn.execute("UPDATE v2_chat_videos SET state='ready' WHERE video_id=? AND state='storing'", (video_id,))
        await self.write(ready)

    async def _drop(self, up: _Upload) -> None:
        # Under the lock, so a piece still being written cannot bring the file back.
        async with up.lock:
            await self._end(up)

    async def _end(self, up: _Upload) -> None:
        """End an upload that is not a film yet, with everything it wrote. The caller holds its lock."""
        self._uploads.pop(up.video_id, None)
        up.state = "dropped"
        if up.task is not None and up.task is not asyncio.current_task():
            up.task.cancel()
            await asyncio.wait({up.task})
        await attachment_io(self._clean, up)

    async def _drop_idle(self) -> None:
        now = time.monotonic()
        for up in list(self._uploads.values()):
            if up.state in {"receiving", "refused"} and now - up.touched > IDLE_SECONDS:
                await self._drop(up)

    async def abort_connection(self, owner: Any) -> None:
        self.operator.connections.pop(owner, None)
        for up in list(self._uploads.values()):
            if up.owner is owner:
                await self._drop(up)

    @staticmethod
    def _clean(up: _Upload) -> None:
        for path in (up.path, up.path.with_suffix(".mp4"), up.path.with_suffix(".jpg")):
            path.unlink(missing_ok=True)

    async def _free_bytes(self) -> int:
        try:
            return await self.place.free_bytes()
        except (PlaceAway, OSError) as exc:
            raise refusal("chat_video_away", AWAY, retryable=True) from exc

    async def _check_room(self, *, prepared: _Upload | None = None, still_bytes: int = 0) -> None:
        free = await self._free_bytes()
        reserved = sum(up.still_needs for up in self._uploads.values()
                       if up is not prepared and up.state in {"receiving", "preparing"})
        if free - reserved - still_bytes < self.settings.free_floor_bytes:
            raise refusal("chat_video_no_room", NO_ROOM)

    @staticmethod
    def _disk_refusal(exc: OSError) -> VerbError:
        if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
            return refusal("chat_video_no_room", NO_ROOM)
        log.warning("chat video write failed: %s", type(exc).__name__)
        return refusal("chat_video_failed", INTERRUPTED)

    # -- who ---------------------------------------------------------------

    def _uploader(self, msg: dict) -> dict:
        try:
            identity = verified_uploader(msg.get("_auth_context"))
        except AttachmentError as exc:
            raise refusal(exc.code, "An upload needs a verified sender.") from exc
        if identity["auth_kind"] == "scoped":
            raise refusal("chat_video_other_chat", OTHER_CHAT)
        if identity["auth_kind"] == "operator":
            return self.operator.sender(msg["_auth_context"], msg.get("_client_websocket")).uploader()
        return identity

    async def _own(self, msg: dict) -> _Upload:
        up = self._uploads.get(str(msg.get("video_id") or ""))
        if up and up.sender:
            if up.owner is not msg.get("_client_websocket"):
                operator_videos.reject(operator_videos.UNVERIFIED)
            try:
                if up.identity != self._uploader(msg):
                    operator_videos.reject(operator_videos.UNVERIFIED)
            except VerbError:
                # Only the owning connection can terminate this upload.
                await self._drop(up)
                raise
        elif up is None or up.owner is not msg.get("_client_websocket") or up.identity != self._uploader(msg):
            raise refusal("chat_video_unknown_upload", INTERRUPTED)
        return up

    async def _row_by_key(self, identity: dict, request_key: str) -> dict | None:
        def read(conn):
            row = conn.execute("SELECT * FROM v2_chat_videos WHERE auth_fingerprint=? AND request_key=?",
                               (auth_fingerprint(identity), request_key)).fetchone()
            return None if row is None else dict(row)
        return await self.store.read_feature(read)

    async def row(self, video_id: object) -> dict | None:
        """The film with this id, `ready` or `gone`."""
        if not is_video_id(video_id):
            return None

        def read(conn):
            row = conn.execute("SELECT * FROM v2_chat_videos WHERE video_id=? AND state IN ('ready','gone')",
                               (video_id,)).fetchone()
            return None if row is None else dict(row)
        return await self.store.read_feature(read)

    async def _visible(self, msg: dict) -> dict:
        """A film for the operator, or for the agent that uploaded it."""
        row, auth = await self.row(msg.get("video_id")), msg.get("_auth_context") or {}
        own = (auth.get("token_verified") is True and row is not None
               and row["seat_stream_id"] is not None and row["seat_stream_id"] == auth.get("stream_id"))
        operator = (auth.get("operator_authenticated") is True and auth.get("token_verified") is not True
                    and not auth.get("scoped_principal") and not auth.get("dot_principal"))
        if row and row["auth_kind"] == "operator" and row["sent_at"] is None and operator:
            sender = self.operator.sender(auth, msg.get("_client_websocket") or auth.get("video_socket"))
            if row["auth_fingerprint"] != auth_fingerprint(sender.uploader()):
                operator_videos.reject(operator_videos.UNVERIFIED)
        if row is None or not (own or operator):
            raise refusal("chat_video_unknown", "This video does not exist.")
        return row

    @staticmethod
    def _answer(kind: str, msg: dict, row: dict) -> dict:
        return {"type": kind, "request_id": msg.get("request_id"), "video_id": row["video_id"],
                "state": row["state"], "video": facts(row)}

    async def _await_ready(self) -> None:
        if not self._ready.is_set():
            await asyncio.wait_for(self._ready.wait(), timeout=10.0)

    def _place(self, row: dict) -> FolderPlace:
        place = self.places.get(row["place"])
        if place is None:
            raise PlaceAway(row["place"])
        return place

    # -- range read --------------------------------------------------------

    async def _on_read(self, msg: dict) -> dict:
        """One piece per question. Length 0 asks for the facts alone, which also asks whether the film is there."""
        await self._await_ready()
        row = await self._visible(msg)
        if row["state"] == "gone":
            raise refusal("chat_video_gone", GONE)
        offset, length = msg.get("offset", 0), msg.get("length", 0)
        if (type(offset) is not int or type(length) is not int or offset < 0
                or not 0 <= length <= PIECE_MAX_BYTES or length and offset >= row["size_bytes"]):
            raise refusal("chat_video_range_invalid", "The range is outside the film.")
        frame = {"type": "chat_video.read.ok", "request_id": msg.get("request_id"), "video_id": row["video_id"],
                 "size_bytes": row["size_bytes"], "file_sha256": row["file_sha256"],
                 "media_type": VIDEO_MEDIA_TYPE, "filename": row["filename"], "offset": offset}
        try:
            place = self._place(row)
            if not length:
                if await place.size(row["place_key"]) != row["size_bytes"]:
                    raise PlaceAway(row["place"])
                return frame
            data = await place.read(row["place_key"], offset, min(length, row["size_bytes"] - offset))
        except (PlaceAway, OSError) as exc:
            raise refusal("chat_video_away", AWAY, retryable=True) from exc
        return {**frame, "data_b64": base64.b64encode(data).decode("ascii")}

    # -- sending -----------------------------------------------------------

    @staticmethod
    def names(upload_ids: object) -> bool:
        """Whether these ids of a message name a film."""
        return isinstance(upload_ids, list) and any(is_video_id(value) for value in upload_ids)

    async def for_message(self, upload_ids: list, stream_id: str, *, uploader: str | None = None) -> list[dict]:
        """The one attachment of a message that carries a film, checked before the publication."""
        if not self.takes_films:
            raise refusal("chat_video_off", SWITCHED_OFF)
        if not self.sends_to(stream_id):
            raise refusal("chat_video_other_chat", OTHER_CHAT)
        if len(upload_ids) != 1:
            raise refusal("chat_video_one_per_message", "A message carries one video.")
        row = await self.row(upload_ids[0])
        if row is None or row["auth_kind"] != "seat" or row["state"] != "ready" or uploader is not None and row["seat_stream_id"] != uploader:
            raise ValueError("assistant_publish_attachment_unverified")
        try:
            if await self._place(row).size(row["place_key"]) != row["size_bytes"]:
                raise PlaceAway(row["place"])
        except (PlaceAway, OSError) as exc:
            raise refusal("chat_video_away", AWAY, retryable=True) from exc
        return [attachment(row)]

    def publishing(self, upload_ids: list, expected: list, publisher: dict | None, operation):
        """The publication's writer turn with its film: checked again and marked as sent in the same turn."""
        def publish(conn):
            row = conn.execute("SELECT * FROM v2_chat_videos WHERE video_id=? AND state='ready'",
                               (upload_ids[0],)).fetchone() if len(upload_ids) == 1 else None
            if row is None or row["auth_kind"] != "seat" or [attachment(dict(row), publisher)] != expected:
                raise ValueError("assistant_publish_attachment_unverified")
            self._mark_sent(conn, row["video_id"])
            try:
                return operation(conn)
            except BaseException:
                if row["sent_at"] is None and not self._named(conn, row["video_id"]):
                    with conn:
                        conn.execute("UPDATE v2_chat_videos SET sent_at=NULL WHERE video_id=?", (row["video_id"],))
                raise
        return publish

    async def _on_post(self, msg: dict) -> dict:
        """A film in the caller's own chat, under the rule of `send_image`: the verified seat is the target."""
        from comms import report_broadcast_failure
        from server import RECENT_LIMIT

        await self._await_ready()
        auth, request_id = msg.get("_auth_context") or {}, str(msg.get("request_id") or "").strip()
        stream_id = str(auth.get("stream_id") or "").strip()
        if not (auth.get("token_verified") is True and stream_id):
            raise refusal("stream_ownership_unverified", "A video in an own chat needs a verified seat.")
        if not request_id:
            raise refusal("bad_request", "request_id is required")
        try:
            films = await self.for_message([msg.get("video_id")], stream_id, uploader=stream_id)
        except ValueError as exc:
            raise refusal("chat_video_unknown", "This video does not exist.") from exc
        # Marked first: a post that then fails keeps an unused film, never the other way round.
        await self.write(lambda conn: self._mark_sent(conn, films[0]["upload_id"]))
        host, name = stream_id.split(":", 1)
        row = await self.store.fetch_session(host, name) or {}
        caption = str(msg.get("caption") or "").strip()
        event = {
            "stream_id": stream_id, "host": host, "session_name": name,
            "session_id": str(row.get("session_id") or row.get("created_at") or ""),
            "provider": str(row.get("provider") or ""), "timestamp": stamp(), "kind": "ASSIST", "text": caption,
            "attachments": films, "attachment_count": 1,
            "content_kind": "video_and_text" if caption else "attachment_only",
            "raw": {"source": "agent_video", "request_id": request_id},
        }
        seq = await self.store.append_session_event(
            stream_id, event, identity=f"chat_video:{stream_id}:{request_id}", limit=RECENT_LIMIT)
        if seq is not None:
            try:
                projected, = await self.store.project_session_events([{**event, "daemon_seq": seq}])
                await self.broadcast({"type": "chat.event", "event": projected})
            except Exception:
                await report_broadcast_failure(self.broadcast, [{**event, "daemon_seq": seq}], "chat_video")
                raise
        return {"type": "chat_video.post.ok", "request_id": request_id, "stream_id": stream_id,
                "event_id": seq, "video_id": films[0]["upload_id"], "duplicate": seq is None}

    def thread_attachments(self, conn, stream_id: str, publication_key: str) -> list[dict]:
        """The film of a thread's publication, for the reader that has already authorized the row."""
        if not self._ready.is_set():
            return []
        return [facts(dict(row)) for row in conn.execute(
            """SELECT v.* FROM v2_assistant_composite_publications p
               JOIN v2_attachment_refs r ON r.owner_kind='publication' AND r.owner_id=p.publication_key
                AND r.stream_id=p.stream_id
               JOIN v2_chat_videos v ON v.video_id=r.upload_id AND v.state IN ('ready','gone')
               WHERE p.stream_id=? AND p.publication_key=? AND p.merged_into_event_id IS NULL""",
            (stream_id, publication_key))]

    @staticmethod
    def _mark_sent(conn, video_id: str) -> None:
        with conn:
            conn.execute("UPDATE v2_chat_videos SET sent_at=? WHERE video_id=? AND sent_at IS NULL", (stamp(), video_id))

    @staticmethod
    def _named(conn, video_id: str) -> bool:
        return conn.execute("SELECT 1 FROM v2_attachment_refs WHERE upload_id=? LIMIT 1", (video_id,)).fetchone() is not None

    # -- the regular pass --------------------------------------------------

    async def tick(self) -> None:
        """Recover incomplete operations and report storage use. Completed films never expire."""
        await self._drop_idle()
        await self.settle()
        await self._tell_room()

    async def settle(self) -> None:
        def cut(conn):
            return [dict(row) for row in conn.execute("SELECT * FROM v2_chat_videos WHERE state IN ('storing','discarding')")]
        for row in await self.store.read_feature(cut):
            if row["video_id"] in self._storing:
                continue
            try:
                if row["state"] == "storing" and await self._place(row).verify(
                        row["place_key"], row["file_sha256"], row["size_bytes"]):
                    await self._mark_ready(row["video_id"])
                else:
                    await self._discard(row["video_id"])
            except (PlaceAway, OSError):
                # Says nothing about the film. The next pass asks again.
                log.warning("chat videos: a cut-off film waits for its place")

    async def _discard(self, video_id: str) -> None:
        """Remove a film that no message has ever named. A sent film never reaches the unlink."""
        def mark(conn):
            with conn:
                if self._named(conn, video_id):
                    return None
                conn.execute("UPDATE v2_chat_videos SET state='discarding' WHERE video_id=? AND state='storing' AND sent_at IS NULL", (video_id,))
                row = conn.execute("SELECT place,place_key FROM v2_chat_videos WHERE video_id=? AND state='discarding' "
                                   "AND sent_at IS NULL", (video_id,)).fetchone()
                return None if row is None else dict(row)
        row = await self.write(mark)
        if row is None:
            return
        await self._place(row).remove(row["place_key"])

        def forget(conn):
            with conn:
                conn.execute("DELETE FROM v2_chat_videos WHERE video_id=? AND state='discarding' AND sent_at IS NULL", (video_id,))
        await self.write(forget)

    async def _tell_room(self) -> None:
        limit = self.settings.notice_bytes

        def reached(conn):
            told = conn.execute("SELECT v FROM kv WHERE k=?", (NOTICE_KEY,)).fetchone()
            held = conn.execute("SELECT COALESCE(SUM(size_bytes),0) FROM v2_chat_videos WHERE state='ready'").fetchone()[0]
            return held if held >= limit and (told is None or json.loads(told[0]) != limit) else None
        held = await self.store.read_feature(reached)
        if held is None or self.tell_desk is None:
            return
        await self.tell_desk(
            f"Videos in chat now take {held / 1e9:.1f} GB. The notice level is {limit / 1e9:.0f} GB. "
            "New videos are still accepted and no sent video is removed.", f"chat-videos-room:{limit}")

        def told(conn):
            with conn:
                conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                             (NOTICE_KEY, json.dumps(limit)))
        await self.write(told)
