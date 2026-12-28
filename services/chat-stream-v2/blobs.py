"""blobs.py - chunked base64 blob transfer (upload + fetch), streamed off-loop.

Contract: v1's blob transport, reimplemented to the exact wire bytes but with
every syscall off the asyncio loop (spec constraint 2). v1 ran base64 decode,
`file.write`, `os.fsync`, `os.replace`, and a whole-blob `read_bytes` +
`b64encode` INLINE on the event loop; a single fsync stall wedged the daemon.
v2 does all of that in the default bounded executor and never holds a whole
blob in loop memory: uploads stream 1 MiB chunks to a temp file, fetches stream
1 MiB slices back out.

Consumers (spike_verbs.md, ~101 rpc/12d each): the `agent-orch` CLI blob
helpers (`upload_blob` / `fetch_blob` in `wsclient.py`) that back `report
--result-blob` and the spawn initial-prompt-blob path. `asset.publish` sends
its body inline and does NOT use this path.

Content addressing (v1 `blob_store.py`, byte-parity): the filename IS the
lowercase sha256 hex; layout is `<root>/<sha[:2]>/<sha>`; uploads land in
`<root>/.tmp/<sanitized request_id>` first, then `os.replace` into place, so a
re-upload of identical bytes dedups (`was_existing`). Dirs 0o700, files 0o600.

Wire (dotting is deliberate and matches v1): request types use underscores
(`upload_blob_init`, `upload_blob_chunk`, `fetch_blob`); reply types use dots
(`upload_blob.init.ok`, `upload_blob.ok`, `fetch_blob.ok`, `fetch_blob.chunk`,
`upload_blob.error`, ...). `request_id` doubles as the upload-session id - there
is no separate token. A non-final chunk is acked with NO frame (fire and
forget); completion is a `final: true` chunk, never a separate commit verb.

Size gates (v1 constants, preserved): generic total <= 64 MiB, per-chunk <= 1 MiB.
Managed chat attachments add a 25 MiB per-purpose cap and server provenance.
Opt-in protocol=2 voice uploads use voice_uploads.py for durable 64 KiB ACKs;
their principal-bound lifetime is independent of v1 connection ownership.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import re
import uuid
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from chat_attachment_types import (
    AttachmentError, ATTACHMENT_MAX_BYTES, CHAT_ATTACHMENT_PURPOSE, TEXT_MEDIA_TYPES, media_type_for,
    sanitized_filename, validated_media_type, verified_uploader,
)
import store_attachments as operator_documents

log = logging.getLogger("chat_streamd_v2.blobs")

TOTAL_MAX_BYTES = 64 * 1024 * 1024
CHUNK_MAX_BYTES = 1 * 1024 * 1024
DEFAULT_BLOB_ROOT = str(Path.home() / ".local/share/pentacle-stream/blobs")

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _check_text(decoder, block: bytes, *, final: bool) -> None:
    if b"\x00" in block:
        raise AttachmentError("type_mismatch")
    try:
        decoder.decode(block, final=final)
    except UnicodeDecodeError as exc:
        raise AttachmentError("type_mismatch") from exc


class _Upload:
    """One in-flight upload's mutable state: the open temp file, the running
    sha, and the running total (the per-purpose gate is a running check, not just an
    init hint - a client can lie about `size_hint_bytes`)."""

    __slots__ = ("fd", "tmp_path", "hasher", "size", "owner", "purpose", "filename", "identity", "max_bytes", "voice_operation")

    def __init__(self, fd: int, tmp_path: str, owner: Any = None, *, purpose=None, filename=None, identity=None, max_bytes=TOTAL_MAX_BYTES) -> None:
        self.voice_operation = None
        self.fd = fd
        self.tmp_path = tmp_path
        self.hasher = hashlib.sha256()
        self.size = 0
        #: The connection (websocket) that sent this upload's `upload_blob_init`.
        #: It is the upload's one owning path: when the connection closes, the
        #: server calls `abort_connection` and this partial upload is torn down.
        self.owner = owner
        self.purpose, self.filename, self.identity, self.max_bytes = purpose, filename, identity, max_bytes


async def _ignore_async(*_args: Any, **_kwargs: Any) -> None:
    return None


@dataclass
class BlobHooks:
    """Uploads the store just committed; `main.assemble_blobs` attaches the reactions."""
    on_blob_committed: Callable[[dict, str], Awaitable[None]] = _ignore_async
    on_voice_upload_committed: Callable[[tuple, str], Awaitable[None]] = _ignore_async


class BlobStore:
    """Content-addressed blob store with the v1 wire protocol.

    Disk operations run off-loop, through `_run` or the managed Store worker.
    Managed row/file transitions share a per-digest lock. Chunks
    of one upload are serialized by a per-upload lock: the server dispatches one
    task per WS frame and those tasks run concurrently, so without the lock two
    chunks of the same blob could append out of order and corrupt the sha. The
    lock is acquired before the first `await`, so waiters queue in frame order.
    """

    def __init__(self, root: str = DEFAULT_BLOB_ROOT, *, attachment_store=None) -> None:
        self._root = Path(root)
        self.attachment_store = attachment_store
        if attachment_store is not None:
            attachment_store.configure_attachment_root(self._root)
        self._tmp = self._root / ".tmp"
        self._uploads: dict[str, _Upload] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        #: Owning connection -> the request_ids of its in-flight uploads. An
        #: upload is owned by the connection that sent its `upload_blob_init`; a
        #: partial upload's lifetime is bounded by that connection's. When the
        #: connection closes, `abort_connection` tears its uploads down. No
        #: reaper, no deadline timer: the socket close IS the bound.
        self._by_conn: dict[Any, set[str]] = {}
        self.error_alerts = None
        self.hooks = BlobHooks()
        self.voice_uploads: Any = None
        #: Set once the store dirs exist; a blob verb in the boot window parks on
        #: it rather than writing under a missing root.
        self._ready = asyncio.Event()

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Create the store dirs and wipe stale temp uploads (v1 cleans `.tmp`
        on boot). Off-loop; called after the port binds."""
        await self._run(self._prepare_dirs)
        await self.voice_uploads.start()
        self._ready.set()

    async def _await_ready(self) -> None:
        if not self._ready.is_set():
            await asyncio.wait_for(self._ready.wait(), timeout=10.0)

    def _prepare_dirs(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self._tmp.exists():
            for stale in self._tmp.iterdir():
                try:
                    stale.unlink()
                except OSError:  # pragma: no cover - best-effort cleanup
                    pass
        self._tmp.mkdir(parents=True, exist_ok=True, mode=0o700)

    def wire_handlers(self) -> dict[str, Callable[[dict[str, Any]], Awaitable[Any]]]:
        """The dispatch entries `server.py` merges. Two families share one code
        path, differing only in reply-type prefix + final field name + the
        prompt variant's UTF-8 gate."""
        return {
            "upload_blob_init": lambda m: self._on_init(m, Promptless),
            "upload_blob_chunk": lambda m: self._on_chunk(m, Promptless),
            "upload_prompt_blob_init": lambda m: self._on_init(m, PromptBlob),
            "upload_prompt_blob_chunk": lambda m: self._on_chunk(m, PromptBlob),
            "fetch_blob": self._on_fetch,
        }

    # -- upload ------------------------------------------------------------

    async def _on_init(self, msg: dict[str, Any], flavor: "_Flavor") -> dict[str, Any]:
        await self._await_ready()
        if msg.get("protocol") == 2:
            if flavor is not Promptless:
                return flavor.error(str(msg.get("request_id") or ""), "invalid_request")
            return await self.voice_uploads.handle(msg, init=True)
        rid = str(msg.get("request_id") or "")
        owner = msg.get("_client_websocket")
        purpose = msg.get("purpose")
        voice_operation = None
        if "voice_operation" in msg:
            if self.error_alerts is None or purpose not in (None, "generic"):
                return flavor.error(rid, "invalid_request")
            try:
                voice_operation = await self.error_alerts.register_upload(msg)
            except ValueError as exc:
                return flavor.error(rid, str(exc))
            except Exception:
                return flavor.error(rid, "persistence_failed")
        filename = identity = None
        max_bytes = TOTAL_MAX_BYTES
        if purpose == CHAT_ATTACHMENT_PURPOSE:
            if flavor is not Promptless:
                return flavor.error(rid, "upload_purpose_invalid")
            if any(key in msg for key in ("uploader", "generation", "seat_stream_id", "seat_generation", "credential_id", "auth_kind", "principal_id", "uploaded_at", "upload_id", "blob_sha", "origin")):
                return flavor.error(rid, "upload_identity_not_allowed")
            try:
                identity = verified_uploader(msg.get("_auth_context"))
                filename = sanitized_filename(msg.get("filename"))
            except AttachmentError as exc:
                return flavor.error(rid, exc.code)
            if identity["auth_kind"] == "operator":
                # An operator's managed upload exists only to send a document.
                if not operator_documents.enabled():
                    return flavor.error(rid, operator_documents.DISABLED)
                if operator_documents.plain_operator(msg.get("_auth_context")) is None:
                    return flavor.error(rid, "upload_identity_invalid")
            if self.attachment_store is None:
                return flavor.error(rid, "upload_provenance_unavailable")
            max_bytes = ATTACHMENT_MAX_BYTES
        elif purpose not in (None, "generic", "report"):
            return flavor.error(rid, "upload_purpose_invalid")
        try:
            size_hint = int(msg.get("size_hint_bytes") or 0)
        except (TypeError, ValueError):
            size_hint = 0
        if size_hint > max_bytes:
            return flavor.error(rid, flavor.code_too_large)
        # The per-upload lock is REUSED across an idempotent reset, never
        # replaced, so "one lock per request_id" holds even while a chunk task
        # for a prior attempt is in flight. Reset runs UNDER that lock: a
        # concurrent chunk is serialized against it instead of racing it (an
        # unlocked reset let a stale final chunk complete the wrong attempt and
        # left dangling ownership).
        async with self._rid_lock(rid):
            # Idempotent reset: an init for a request_id that still has a live
            # upload (client resent init) discards the prior partial first so its
            # open fd + temp file cannot leak and a client retry is trivial.
            prior = self._uploads.get(rid)
            if prior is not None and prior.voice_operation is not None and (
                prior.owner is not owner or prior.voice_operation != voice_operation
            ):
                return flavor.error(rid, "upload_blob_forbidden")
            if prior is not None and prior.purpose == CHAT_ATTACHMENT_PURPOSE and (
                prior.owner is not owner or prior.identity != identity
            ):
                return flavor.error(rid, "upload_blob_forbidden")
            prior = self._uploads.pop(rid, None)
            if prior is not None:
                self._drop_owner(rid, prior)
                await self._run_joined(self._discard, prior)
            opening = asyncio.get_running_loop().run_in_executor(None, self._open_tmp, ("attachment-" + uuid.uuid4().hex) if purpose == CHAT_ATTACHMENT_PURPOSE else rid)
            try:
                fd, tmp_path = await self._join_task(opening)
            except OSError:
                return flavor.error(rid, flavor.code_disk_full)
            except asyncio.CancelledError:
                # Install or clean: a cancelled init still owns what it opened.
                if not opening.cancelled() and opening.exception() is None:
                    await self._run_joined(self._discard, _Upload(*opening.result()))
                raise
            self._uploads[rid] = _Upload(fd, tmp_path, owner, purpose=purpose, filename=filename, identity=identity, max_bytes=max_bytes)
            self._uploads[rid].voice_operation = voice_operation
            self._by_conn.setdefault(owner, set()).add(rid)
        return {"type": flavor.init_ok, "request_id": rid}

    async def _on_chunk(self, msg: dict[str, Any], flavor: "_Flavor") -> dict[str, Any]:
        if msg.get("protocol") == 2:
            await self._await_ready()
            if flavor is not Promptless:
                return flavor.error(str(msg.get("request_id") or ""), "invalid_request")
            return await self.voice_uploads.handle(msg, init=False)
        rid = str(msg.get("request_id") or "")
        async with self._rid_lock(rid):  # acquired before any await => chunks stay in arrival order
            up = self._uploads.get(rid)
            if up is None:  # no init seen (or already finished/aborted)
                return flavor.error(rid, flavor.code_unknown)
            if up.voice_operation is not None:
                try:
                    principal = await self.error_alerts.principal(msg)
                except ValueError:
                    return flavor.error(rid, "upload_blob_forbidden")
                if up.owner is not msg.get("_client_websocket") or principal != up.voice_operation[0]:
                    return flavor.error(rid, "upload_blob_forbidden")
            if up.purpose == CHAT_ATTACHMENT_PURPOSE:
                try:
                    current_identity = verified_uploader(msg.get("_auth_context"))
                except AttachmentError as exc:
                    return flavor.error(rid, exc.code)
                if up.owner is not msg.get("_client_websocket") or up.identity != current_identity:
                    return flavor.error(rid, "upload_blob_forbidden")
            sender = msg.get("_client_websocket")
            if sender is not None and up.owner is not sender:  # a stale connection's chunk never touches a successor attempt
                return flavor.error(rid, flavor.code_unknown)
            final = bool(msg.get("final"))
            data = _b64decode(msg.get("data_b64"))
            if len(data) > CHUNK_MAX_BYTES:
                await self._abort(rid)
                return flavor.error(rid, flavor.code_chunk_oversize)
            if up.size + len(data) > up.max_bytes:
                await self._abort(rid)
                return flavor.error(rid, flavor.code_too_large)
            try:
                # Joined: if this chunk task is cancelled (connection close), the
                # write finishes before the lock releases, so teardown cannot
                # close this fd mid-write.
                await self._run_joined(self._append, up, data)
            except OSError:
                await self._abort(rid)
                return flavor.error(rid, flavor.code_disk_full)
            if not final:
                # v1 acks non-final chunks with nothing. An empty frame list is
                # sent as zero frames by the dispatcher, so the CLI - which only
                # awaits the final chunk - is undisturbed.
                return []
            if flavor.require_utf8 and not _is_utf8(up):
                await self._abort(rid)
                return flavor.error(rid, flavor.code_invalid_utf8)
            try:
                # Joined for the same reason: fsync/close/replace must finish
                # before a cancelled task releases the lock.
                managed_receipt = None
                if up.voice_operation is not None:
                    # Join bytes+milestone even if the final reply connection closes.
                    task = asyncio.create_task(self._finish_voice(up))
                    try:
                        sha = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        with contextlib.suppress(BaseException):
                            await task
                        raise
                elif up.purpose == CHAT_ATTACHMENT_PURPOSE:
                    managed_receipt = await self._finish_managed(rid, up)
                    sha = managed_receipt["blob_sha"]
                elif self.attachment_store is not None:
                    task = asyncio.ensure_future(self.attachment_store.complete_unmanaged_upload(
                        root=self._root, sha=up.hasher.hexdigest(), materialize=partial(self._finish, up)))
                    try:
                        sha = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        with contextlib.suppress(BaseException):
                            await task
                        raise
                else:
                    sha = await self._run_joined(self._finish, up)
            except AttachmentError as exc:
                await self._abort(rid)
                return flavor.error(rid, exc.code)
            except OSError:
                await self._abort(rid)
                return flavor.error(rid, flavor.code_disk_full)
            size = up.size
            self._uploads.pop(rid, None)
            self._drop_owner(rid, up)
            await self._kick_outbound(msg, sha)
            return {"type": flavor.upload_ok, "request_id": rid,
                    flavor.sha_field: sha, "size_bytes": size,
                    **(managed_receipt or {})}

    async def _kick_outbound(self, msg, sha):
        """A committed blob may complete a server-owned send; never fails the upload."""
        try:
            await self.hooks.on_blob_committed(msg, sha)
        except Exception:  # noqa: BLE001 - agents/anonymous callers own no mandate
            pass

    async def _finish_voice(self, up):
        sha = await self.attachment_store.complete_unmanaged_upload(
            root=self._root, sha=up.hasher.hexdigest(), materialize=partial(self._finish, up))
        await self.hooks.on_voice_upload_committed(up.voice_operation, sha)
        return sha

    async def _finish_managed(self, rid: str, up: _Upload) -> dict:
        metadata = await self._run_joined(self._managed_metadata, up)
        task = asyncio.ensure_future(self.attachment_store.complete_attachment_upload(
            root=self._root, request_id=rid, sha=metadata["sha"], size=up.size,
            media_type=metadata["mime"], filename=up.filename, identity=up.identity,
            materialize=partial(self._materialize_managed, up, metadata["sha"]),
        ))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The Store worker cannot be cancelled: retain the upload lock until
            # pending/materialize/ready finishes, then let disconnect clean up.
            with contextlib.suppress(BaseException):
                await task
            raise
        except AttachmentError:
            raise
        except ValueError as exc:
            raise AttachmentError("upload_request_conflict" if str(exc) == "upload_request_conflict" else "upload_provenance_failed") from exc
        except Exception as exc:
            raise AttachmentError("upload_provenance_failed") from exc

    async def store_managed(self, *, request_id: str, filename: str, data: bytes, identity: dict) -> dict:
        """Keep bytes the daemon made itself, under the contract of a managed upload."""
        await self._await_ready()
        # Joined as a whole, so a cancelled caller leaves no open file.
        return await self._join_task(asyncio.create_task(self._store_managed(request_id, filename, data, identity)))

    async def _store_managed(self, request_id: str, filename: str, data: bytes, identity: dict) -> dict:
        fd, tmp_path = await self._run(self._open_tmp, "attachment-" + uuid.uuid4().hex)
        up = _Upload(fd, tmp_path, purpose=CHAT_ATTACHMENT_PURPOSE, filename=filename, identity=identity,
                     max_bytes=ATTACHMENT_MAX_BYTES)
        try:
            await self._run(self._append, up, data)
            return await self._finish_managed(request_id, up)
        except BaseException:
            await self._run(self._discard, up)
            raise

    def _managed_metadata(self, up: _Upload) -> dict:
        from comms import validate_send_attachments
        os.fsync(up.fd)
        os.close(up.fd)
        up.fd = -1  # cancellation cleanup must not close a recycled descriptor
        if up.size == 0:
            raise AttachmentError("attachment_empty")
        text = media_type_for(up.filename) in TEXT_MEDIA_TYPES
        try:
            sha, size, prefix = self._file_identity(Path(up.tmp_path), expected_size=up.size, text=text)
        except AttachmentError:
            raise
        except ValueError as exc:
            raise AttachmentError('blob_digest_mismatch') from exc
        if size != up.size or sha != up.hasher.hexdigest():
            raise AttachmentError("blob_digest_mismatch")
        if size > ATTACHMENT_MAX_BYTES:
            raise AttachmentError("upload_blob_too_large")
        mime = validated_media_type(up.filename, prefix)
        if mime.startswith("image/"):
            validate_send_attachments([{"key": sha, "mime": mime, "bytes": size}])
        return {"sha": sha, "mime": mime}

    @staticmethod
    def _file_identity(path: Path, *, expected_size: int, text: bool = False) -> tuple[str, int, bytes]:
        """Reject wrong-sized/nonregular files before hashing; bound growth reads.

        With ``text`` every piece is also decoded as strict UTF-8 while it is
        hashed, including a character split across pieces and the last piece,
        and a NUL byte anywhere is ``type_mismatch``.
        """
        import codecs
        import stat
        hasher, size, prefix = hashlib.sha256(), 0, b""
        decoder = codecs.getincrementaldecoder("utf-8")("strict") if text else None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size != expected_size:
                raise ValueError('blob_digest_mismatch')
            while True:
                block = source.read(min(CHUNK_MAX_BYTES, expected_size + 1 - size))
                if not block:
                    break
                if size == 0:
                    prefix = block[:4]
                size += len(block)
                if size > expected_size:
                    raise ValueError('blob_digest_mismatch')
                hasher.update(block)
                if decoder is not None:
                    _check_text(decoder, block, final=False)
            if decoder is not None:
                _check_text(decoder, b"", final=True)
            after = os.fstat(source.fileno())
            if (size != expected_size or
                    (before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
                    (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise ValueError('blob_digest_mismatch')
        return hasher.hexdigest(), size, prefix

    def _materialize_managed(self, up: _Upload, sha: str) -> None:
        # Runs off Store while the asynchronous owner retains the digest lock.
        dest = self._path_for(sha)
        if dest.exists():
            try:
                existing_sha, existing_size, _ = self._file_identity(dest, expected_size=up.size)
            except ValueError as exc:
                raise AttachmentError('blob_digest_mismatch') from exc
            if existing_sha != sha or existing_size != up.size:
                raise AttachmentError("blob_digest_mismatch")
            os.unlink(up.tmp_path)
            return
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(up.tmp_path, dest)
        os.chmod(dest, 0o600)
        directory = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _materialize_verified(self, source: Path, sha: str, size: int) -> str:
        """Canonical voice materialization under the operation's digest lock.

        The source may be absent only after a crash following the prior move.
        Canonical bytes are rehashed in either case; a filename is never proof.
        """
        from voice_uploads import UploadError
        dest = self._path_for(sha)
        def identity(path):
            try:
                return self._file_identity(path, expected_size=size)
            except ValueError as exc:
                raise UploadError('digest_mismatch') from exc
        if source.exists():
            source_sha, source_size, _ = identity(source)
            if (source_sha, source_size) != (sha, size):
                raise UploadError("digest_mismatch")
        if dest.exists():
            existing_sha, existing_size, _ = identity(dest)
            if (existing_sha, existing_size) != (sha, size):
                raise UploadError("digest_mismatch")
            # A legacy producer may have materialized this digest without a
            # directory fsync. Establish v2 durability even on dedup/recovery.
            with dest.open("rb") as complete:
                os.fsync(complete.fileno())
            self.voice_uploads._sync_dir(dest.parent)
            self.voice_uploads._sync_dir(self._root)
            if source.exists():
                source.unlink()
                self.voice_uploads._sync_dir(source.parent)
            return sha
        if not source.exists():
            raise UploadError("upload_conflict")
        if not dest.parent.exists():
            dest.parent.mkdir(mode=0o700)
            self.voice_uploads._sync_dir(self._root)
        os.replace(source, dest)
        os.chmod(dest, 0o600)
        with dest.open("rb") as complete:
            os.fsync(complete.fileno())
        self.voice_uploads._sync_dir(dest.parent)
        # An existing bucket may have been created by legacy materialization,
        # which does not fsync its parent. A distinct v2 digest needs that
        # barrier just as much as exact-digest dedup does.
        self.voice_uploads._sync_dir(self._root)
        self.voice_uploads._sync_dir(source.parent)
        return sha

    @contextlib.asynccontextmanager
    async def _rid_lock(self, rid: str) -> AsyncIterator[None]:
        """Hold the request_id's one lock. It stays registered while any task
        holds or awaits it, or an upload is installed, so completion or abort
        never lets a later same-rid task take a second lock."""
        lock = self._locks.setdefault(rid, asyncio.Lock())
        self._lock_users[rid] = self._lock_users.get(rid, 0) + 1
        try:
            async with lock:
                yield
        finally:
            users = self._lock_users.pop(rid) - 1
            if users:
                self._lock_users[rid] = users
            elif rid not in self._uploads:
                self._locks.pop(rid, None)

    async def _abort(self, rid: str) -> None:
        """Discard an upload's state. The caller must already hold `_rid_lock`
        (chunk-error paths, `_on_init` reset, `abort_connection`)."""
        up = self._uploads.pop(rid, None)
        self._drop_owner(rid, up)
        if up is not None:
            await self._run_joined(self._discard, up)

    def _drop_owner(self, rid: str, up: "_Upload | None") -> None:
        """Forget this upload's connection ownership (completion or abort)."""
        if up is None:
            return
        owned = self._by_conn.get(up.owner)
        if owned is not None:
            owned.discard(rid)
            if not owned:
                self._by_conn.pop(up.owner, None)

    async def abort_connection(self, owner: Any) -> None:
        """Tear down every in-flight upload owned by a now-closed connection.

        The connection that sent `upload_blob_init` owns its uploads; when it
        closes there is no terminal reply to send (the socket is gone), so each
        partial v1 upload — fd, temp file, and per-upload state — is discarded.
        Protocol-2 voice uploads have no connection-owned files in these maps;
        their joined writes/checkpoints survive disconnect for authenticated resume.
        Any later chunk for the same request_id then meets the existing
        `upload_blob_unknown_request_id` reply, which the client acts on. Each
        teardown takes the per-upload lock so it serializes with any chunk task
        still unwinding on that upload."""
        for rid in tuple(self._by_conn.pop(owner, ())):
            async with self._rid_lock(rid):
                # Revalidate under the lock: another connection may have
                # re-initialized this rid since the snapshot.
                up = self._uploads.get(rid)
                if up is not None and up.owner is owner:
                    await self._abort(rid)

    # -- fetch -------------------------------------------------------------

    async def _on_fetch(self, msg: dict[str, Any]) -> Any:
        await self._await_ready()
        rid = str(msg.get("request_id") or "")
        sha = str(msg.get("blob_sha") or "")
        path = self._path_for(sha)
        size = await self._run(self._size_if_present, path)
        if self.attachment_store is not None and not await self.attachment_store.attachment_blob_ready(sha.lower()):
            size = None
        if size is None:
            return {"type": "fetch_blob.error", "request_id": rid, "error_code": "blob_unknown"}
        return self._stream_fetch(rid, sha, path, size)

    async def check_blob(self, blob: dict) -> str | None:
        """How a card's claimed `{sha, mime, bytes}` stands against the stored blob: None when it
        is there for `fetch_blob` (same checks) and its size and picture type match the claim,
        "missing" when it is not, "mismatch" when the claim is wrong."""
        await self._await_ready()
        normalized = str(blob.get("sha") or "").lower()
        if not _SHA_RE.fullmatch(normalized):
            return "missing"
        path = self._path_for(normalized)
        size = await self._run(self._size_if_present, path)
        if size is None or not (self.attachment_store is None
                                or await self.attachment_store.attachment_blob_ready(normalized)):
            return "missing"
        try:
            head = await self._run(self._read_slice, path, 0, 8)
        except OSError:  # removed between the size check and the read
            return "missing"
        mime = "image/png" if head.startswith(b"\x89PNG\r\n\x1a\n") else (
            "image/jpeg" if head.startswith(b"\xff\xd8\xff") else None)
        return None if size == blob.get("bytes") and mime == blob.get("mime") else "mismatch"

    async def read_prompt(self, sha: str) -> str:
        """Dereference a completed prompt upload for the spawn path.

        The content-addressed file is read in the blob executor, never on the
        daemon event loop. Validate the digest again at the handoff boundary so
        a missing or damaged upload cannot turn into an empty initial prompt.
        """
        await self._await_ready()
        normalized = str(sha or "").lower()
        if not _SHA_RE.fullmatch(normalized):
            raise ValueError("prompt_blob_unknown")
        path = self._path_for(normalized)
        try:
            data = await self._run(self._read_all, path)
        except OSError as exc:
            raise ValueError("prompt_blob_unknown") from exc
        if hashlib.sha256(data).hexdigest() != normalized:
            raise ValueError("prompt_blob_corrupt")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:  # defensive: upload already gates UTF-8
            raise ValueError("prompt_blob_invalid_utf8") from exc

    async def read_verified(self, sha: str, *, max_bytes: int | None = None) -> bytes:
        """Read one completed blob off-loop and verify its content address."""
        await self._await_ready()
        normalized = str(sha or "").lower()
        if not _SHA_RE.fullmatch(normalized):
            raise ValueError("blob_unknown")
        if self.attachment_store is not None and not await self.attachment_store.attachment_blob_ready(normalized):
            raise ValueError("blob_unknown")
        path = self._path_for(normalized)
        try:
            data = await self._run(self._read_all, path)
        except OSError as exc:
            raise ValueError("blob_unknown") from exc
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("blob_too_large")
        if hashlib.sha256(data).hexdigest() != normalized:
            raise ValueError("blob_corrupt")
        return data

    async def _stream_fetch(self, rid: str, sha: str, path: Path, size: int) -> AsyncIterator[dict[str, Any]]:
        """v1 framing, byte-parity: a blob <= 1 MiB is one `fetch_blob.ok` with
        `content_b64` + `final: true`; a larger one is N `fetch_blob.chunk`
        frames (`size_bytes` = the TOTAL, `final: false`) then a terminal
        `fetch_blob.ok` carrying `final: true` and NO body. Each slice is read +
        encoded off-loop, one at a time, so the loop never holds the whole blob."""
        if size <= CHUNK_MAX_BYTES:
            body = await self._run(self._read_slice, path, 0, size)
            yield {"type": "fetch_blob.ok", "request_id": rid, "blob_sha": sha,
                   "size_bytes": size, "content_b64": _b64encode(body), "final": True}
            return
        offset = 0
        while offset < size:
            body = await self._run(self._read_slice, path, offset, CHUNK_MAX_BYTES)
            if not body:
                break
            yield {"type": "fetch_blob.chunk", "request_id": rid, "blob_sha": sha,
                   "size_bytes": size, "content_b64": _b64encode(body), "final": False}
            offset += len(body)
        yield {"type": "fetch_blob.ok", "request_id": rid, "blob_sha": sha,
               "size_bytes": size, "final": True}

    # -- disk (all of this runs in the executor, never on the loop) --------

    def _open_tmp(self, rid: str) -> tuple[int, str]:
        self._tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_path = str(self._tmp / (_SANITIZE_RE.sub("_", rid) or "blob"))
        fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        return fd, tmp_path

    @staticmethod
    def _append(up: _Upload, data: bytes) -> None:
        if data:
            os.write(up.fd, data)
            up.hasher.update(data)
            up.size += len(data)

    def _finish(self, up: _Upload) -> str:
        os.fsync(up.fd)
        os.close(up.fd)
        sha = up.hasher.hexdigest()
        dest = self._path_for(sha)
        if dest.exists():  # content-addressed dedup: identical bytes already stored
            os.unlink(up.tmp_path)
            return sha
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(up.tmp_path, dest)
        os.chmod(dest, 0o600)
        return sha

    @staticmethod
    def _discard(up: _Upload) -> None:
        try:
            os.close(up.fd)
        except OSError:
            pass
        try:
            os.unlink(up.tmp_path)
        except OSError:
            pass

    @staticmethod
    def _size_if_present(path: Path) -> int | None:
        try:
            return path.stat().st_size
        except OSError:
            return None

    @staticmethod
    def _read_slice(path: Path, offset: int, length: int) -> bytes:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read(length)

    @staticmethod
    def _read_all(path: Path) -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    def _path_for(self, sha: str) -> Path:
        sha = sha.lower()
        if not _SHA_RE.match(sha):
            return self._root / "__invalid__" / (sha or "empty")
        return self._root / sha[:2] / sha

    @staticmethod
    async def _run(fn: Callable[..., Any], *a: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(None, fn, *a)

    @staticmethod
    async def _run_joined(fn: Callable[..., Any], *a: Any) -> Any:
        """Run a disk op that must COMPLETE even if the awaiting task is cancelled.

        A `run_in_executor` worker cannot be cancelled once it is running; a bare
        `await self._run(...)` lets the cancelled coroutine unwind — releasing the
        per-upload lock — while the worker is still mid-write. Teardown could then
        take that lock and `os.close` the fd out from under an in-flight `_append`,
        landing bytes in whatever reuses the fd. Shield the future and JOIN it
        before re-raising, so the lock is held until the write actually finishes.
        """
        from attachment_locks import attachment_io
        return await attachment_io(fn, *a)

    @staticmethod
    async def _join_task(fut: asyncio.Future) -> Any:
        """Keep ownership through repeated cancellation, including shutdown."""
        cancelled = False
        while not fut.done():
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                if not cancelled:
                    raise
                break
        if cancelled:
            with contextlib.suppress(BaseException):
                fut.result()  # retrieve a worker failure without hiding cancellation
            raise asyncio.CancelledError
        return fut.result()


class _Flavor:
    """The two upload families are one code path; only these strings differ."""

    init_ok: str
    upload_ok: str
    error_type: str
    sha_field: str
    require_utf8: bool
    code_too_large: str
    code_unknown: str
    code_chunk_oversize: str
    code_disk_full: str
    code_invalid_utf8: str

    @classmethod
    def error(cls, rid: str, code: str) -> dict[str, Any]:
        return {"type": cls.error_type, "request_id": rid, "error_code": code}


class Promptless(_Flavor):
    init_ok = "upload_blob.init.ok"
    upload_ok = "upload_blob.ok"
    error_type = "upload_blob.error"
    sha_field = "blob_sha"
    require_utf8 = False
    code_too_large = "upload_blob_too_large"
    code_unknown = "upload_blob_unknown_request_id"
    code_chunk_oversize = "upload_blob_chunk_oversize"
    code_disk_full = "upload_blob_disk_full"
    code_invalid_utf8 = ""  # unused


class PromptBlob(_Flavor):
    init_ok = "upload_prompt_blob.init.ok"
    upload_ok = "upload_prompt_blob.ok"
    error_type = "upload_prompt_blob.error"
    sha_field = "prompt_blob_sha"
    require_utf8 = True  # a prompt blob is injected as text; it must be valid UTF-8
    code_too_large = "upload_prompt_blob_too_large"
    code_unknown = "upload_prompt_blob_unknown_request_id"
    code_chunk_oversize = "upload_prompt_blob_chunk_oversize"
    code_disk_full = "upload_prompt_blob_disk_full"
    code_invalid_utf8 = "prompt_blob_invalid_utf8"


def _b64decode(raw: object) -> bytes:
    """v1 tolerates a bad chunk as empty bytes (no error). Match that."""
    try:
        return base64.b64decode(str(raw or ""), validate=True)
    except (ValueError, TypeError):
        return b""


def _b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _is_utf8(up: _Upload) -> bool:
    """A prompt blob's final bytes must decode as UTF-8 (v1 gate). The bytes are
    already on disk in the temp file; re-read them off-loop only when the gate
    applies (prompt blobs, which are small briefs)."""
    try:
        with open(up.tmp_path, "rb") as fh:
            fh.read().decode("utf-8")
        return True
    except (OSError, UnicodeDecodeError):
        return False
