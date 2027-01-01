"""assets.py - the operator review-tab asset verbs, LIFTED from v1.

Per `v1_code_reuse_map.md` (asset verbs: KS generic CRUD, 430 rows, no failure
class) this is a migration: the store is the shared `AssetStore` implementation
under `services/_shared/` (its own `assets.db`, so open reviews survive cutover)
and the report body validator is the shared `asset_schema.py` - so publishing a `report`
asset gets the exact nested run/block/section validation, byte-for-byte. The
handler orchestration is lifted from `chat_streamd.py`'s `_handle_asset_message`.

Adaptations at the two seams the reuse map allows:
  - I/O placement: the synchronous store runs behind a single worker thread.
  - by-ID verbs use v2's connection-bound operator fact or verified stream-token
    owner. Operators select one exact target session. Token owners may select
    their own row or a row carrying one of their raw server-known spec ids; a
    targetless shared-spec lookup must be unique. Caller identity/spec claims
    never authorize a row. This intentionally does not reproduce v1's broader
    qualified/equivalent-spec plane. A bound report also permits its current
    handler to read the exact revision and act on submitted comments. Its
    review uses durable submission receipts. Unbound schema-1 review tells
    ride `comms.tell` best-effort. The delete
    `audit_id` is synthesized (no lifecycle_audit subsystem in v2).

Version 1 wire shapes (types + fields + error vocabulary) are byte-identical - verified
against the `agent-orch asset` CLI (publish/list/get/comments/comments resolve/
health) and the Pentacle review tab (asset.get/comments.list/read.set/review.set
/comment.* + the asset.update / asset.removed pushes).
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import sqlite3
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Awaitable, Callable

SERVICES_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICES_ROOT))

from _shared.asset_schema import (
    AssetBodyTooLarge, AssetValidationError, normalize_tags, validate_asset_payload,
    hosted_dashboard_policy, validate_hosted_dashboard_url, CATALOG_BOARD_ID_RE,
)
from _shared.assets_store import (
    AssetNotFound, AssetStore, AssetStoreError, InvalidAsset, asset_metadata,
    normalize_asset_identity,
)

from _shared import design_review
from _shared import report_review as review
from _shared.notifications_store import NotificationResolutionInProgress
import report_producer
import thread_assets
from attachment_locks import settle_future

log = logging.getLogger("chat_streamd_v2.assets")

DEFAULT_ASSETS_DB = str(Path.home() / ".local/share/pentacle-stream/assets.db")
DEFAULT_DASHBOARD_CATALOG_SPEC_ID = "pentacle__dashboard_catalog"


def _nullable_text(value: object) -> str | None:
    text = str(value).strip() if isinstance(value, str) else str(value or "").strip()
    return text or None


# Additional handler access is confined to one exact publication. Operator
# decisions, deletion, publication, listing and arbitrary edits are excluded.
_HANDLER_READS = {"asset.get", "asset.review.get", "asset.comments.list"}
_HANDLER_WRITES = {"asset.comment.add", "asset.comment.resolve"}
# Why the front desk may answer another seat's report; stored with each write.
_DESK_REASON = "current_front_desk"
# A design review's comment store answers only these, and only through its binding.
_DESIGN_VERBS = {"asset.comments.list", "asset.comment.add", "asset.comment.edit", "asset.comment.delete",
                 "asset.comment.resolve"}
_DESIGN_WRITES = {"asset.comment.add", "asset.comment.edit", "asset.comment.delete"}


class Assets:
    """Asset CRUD + review workflow, lifted. The store is synchronous; every
    call runs on one worker thread (SQLite off the loop). Broadcasts/injection
    go through v2's server + comms."""

    def __init__(self, db_path: str = DEFAULT_ASSETS_DB, *, sessions: Any = None,
                 comms: Any = None, broadcast: Any = None, fleet_hosts: Any = (),
                 catalog_spec_id: str = DEFAULT_DASHBOARD_CATALOG_SPEC_ID,
                 assistant_binding: Callable[[], Awaitable[dict]] | None = None,
                 chat_roots: Callable[[str], Awaitable[list[dict]]] | None = None) -> None:
        self._db_path = db_path
        self._sessions = sessions
        # The question side of report review cards (Notify), set by the daemon.
        self.notify: Any = None
        self._fleet_hosts = frozenset(fleet_hosts)
        self._catalog_spec_id = catalog_spec_id
        self._assistant_binding = assistant_binding
        self._chat_roots = chat_roots
        self._comms = comms
        self._broadcast = broadcast
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asset-store")
        self._store: AssetStore | None = None
        self._ready = asyncio.Event()
        # No publication can cross a review's read, card check and store operation.
        self._review_lock = asyncio.Lock()
        self._delivery_lock = asyncio.Lock()

    async def start(self) -> None:
        self._store = await self._run(AssetStore, self._db_path)
        self._ready.set()

    async def stop(self) -> None:
        if self._store is not None:
            try:
                await self._run(self._store.close)
            except Exception:  # pragma: no cover
                pass
        self._pool.shutdown(wait=False)

    async def _run(self, fn: Callable[..., Any], *a: Any, **kw: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(
            self._pool, functools.partial(fn, *a, **kw))

    async def _call(self, method: str, /, **kwargs: Any) -> Any:
        if self._store is None:
            raise AssetStoreError("asset store not started")
        return await self._run(functools.partial(getattr(self._store, method), **kwargs))

    async def _fenced_call(self, method: str, /, **kwargs: Any) -> Any:
        """`_call` for a write under authority locks: a caller cancelled by a
        disconnect keeps those locks until the write has ended."""
        if self._store is None:
            raise AssetStoreError("asset store not started")
        return await settle_future(asyncio.get_running_loop().run_in_executor(
            self._pool, functools.partial(getattr(self._store, method), **kwargs)))

    async def _await_ready(self) -> None:
        if not self._ready.is_set():
            await asyncio.wait_for(self._ready.wait(), timeout=10.0)

    async def dashboard_boards(self) -> list[dict] | None:
        """The configured catalog's boards for dashboard link checks; None without exactly one valid catalog."""
        try:
            await self._await_ready()
            records = await self._call("list_by_spec_id", spec_id=self._catalog_spec_id)
        except (AssetStoreError, asyncio.TimeoutError, InvalidAsset, sqlite3.Error):
            return None
        catalogs = [record for record in records if record.get("asset_id") == "dashboard-catalog"
                    and record.get("content_type") == "dashboard-catalog"]
        if len(catalogs) != 1:
            return None
        try:
            return json.loads(validate_asset_payload("dashboard-catalog", catalogs[0]["body"]))["boards"]
        except (InvalidAsset, AssetValidationError, ValueError, TypeError):
            return None

    def wire_handlers(self) -> dict[str, Callable[[dict[str, Any]], Awaitable[Any]]]:
        verbs = ("publish", "get", "list", "health", "delete", "read.set", "review.set",
                 "comment.add", "comment.edit", "comment.delete", "comment.resolve",
                 "comments.list", "comments.send_to_chat", "review.get", "section.accept", "review.submit")
        return {**{f"asset.{v}": self.asset for v in verbs},
                "dashboard.add": self.dashboard, "dashboard.remove": self.dashboard,
                "dashboard.owner.transfer": self.transfer_catalog_owner}

    def _catalog_writer(self, msg: dict) -> dict:
        auth = msg.get("_auth_context") or {}
        sid = auth.get("stream_id")
        if (auth.get("token_verified") is not True or not isinstance(sid, str)
                or any(auth.get(k) for k in ("service_authenticated", "dot_principal", "scoped_principal", "scope"))
                or self._sessions is None):
            raise ValueError("asset_unauthorized")
        return self._catalog_seat(sid, auth.get("session_generation"))

    def _catalog_seat(self, sid: str, generation: str | None = None) -> dict:
        row = self._sessions.get(sid) if self._sessions is not None else None
        if (not isinstance(row, dict) or row.get("status") != "open"
                or row.get("host") not in self._fleet_hosts
                or sid.split(":", 1)[0] != row.get("host")
                or row.get("role") in {"external", "dot", "report-producer", "report_producer"}
                or row.get("scope") or row.get("dot_principal") or row.get("scoped_principal")
                or (generation is not None and row.get("session_generation") != generation)):
            raise ValueError("asset_unauthorized")
        return {**row, "stream_id": sid}

    async def _catalog_front_desk(self, msg: dict) -> dict:
        seat = self._catalog_writer(msg)
        generation = msg["_auth_context"].get("session_generation")
        if not isinstance(generation, str) or not generation or self._assistant_binding is None:
            raise ValueError("asset_unauthorized")
        try:
            binding = await self._assistant_binding()
        except Exception:
            raise ValueError("asset_unauthorized") from None
        stream_id = seat["stream_id"]
        if (not isinstance(binding, dict) or binding.get("stream_id") != stream_id
                or binding.get("generation") != generation):
            raise ValueError("asset_unauthorized")
        self._catalog_seat(stream_id, generation)
        return {"kind": "front_desk", "identity": stream_id, "generation": generation}

    async def transfer_catalog_owner(self, msg: dict[str, Any]) -> dict[str, Any]:
        request_id = str(msg.get("request_id") or "")
        try:
            await self._await_ready()
            if any(key in msg for key in ("spec_id", "asset_id", "body", "content_type")):
                raise InvalidAsset("owner transfer selects only the configured catalog and cannot change its body")
            for key in ("to_stream_id", "expected_owner"):
                value = msg.get(key)
                if not isinstance(value, str) or not re.fullmatch(r"[^:\s]+:[^:\s]+", value):
                    raise InvalidAsset(f"{key} must be a canonical host:session")
            generation = msg.get("target_generation")
            if not isinstance(generation, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", generation):
                raise InvalidAsset("target_generation is required")
            reason = msg.get("reason")
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
                raise InvalidAsset("reason must be 1-500 characters")
            if not request_id.strip() or len(request_id) > 200:
                raise InvalidAsset("request_id is required and must be at most 200 characters")
            auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
            if any(auth.get(k) for k in ("service_authenticated", "dot_principal", "scoped_principal", "scope")):
                raise ValueError("asset_unauthorized")
            credential = auth.get("credential_id")
            connection_operator = bool(
                auth.get("operator_authenticated") is True and auth.get("operator_trusted") is True
                and auth.get("transport") == "v2" and isinstance(credential, str) and credential
                and auth.get("operator_principal") == f"operator:{credential}"
            )
            if connection_operator:
                actor = {"kind": "operator", "identity": auth["operator_principal"], "generation": None}
            else:
                actor = await self._catalog_front_desk(msg)
            before, record, outcome = await self._run(self._transfer_catalog_checked, msg, actor, reason.strip())
        except AssetNotFound:
            return self._dashboard_error(request_id, "dashboard_catalog_missing")
        except InvalidAsset as exc:
            return self._dashboard_error(request_id, "dashboard_invalid", message=str(exc))
        except ValueError as exc:
            code = "dashboard_unauthorized" if str(exc) == "asset_unauthorized" else str(exc)
            return self._dashboard_error(request_id, code if code.startswith("dashboard_") else "dashboard_invalid")
        except asyncio.TimeoutError:
            return self._dashboard_error(request_id, "asset_store_not_ready")
        except Exception:
            log.exception("catalog owner transfer failed before commit")
            return self._dashboard_error(request_id, "asset_store_error")
        reply = {"type": "dashboard.owner.transfer.ok", "request_id": request_id,
                 "asset": asset_metadata(record), **outcome}
        if not outcome["unchanged"]:
            delivered = self._broadcast is not None
            for send, item in ((self._broadcast_removed, before), (self._broadcast_update, record)):
                try:
                    await send(item)
                except Exception:
                    delivered = False
                    log.exception("catalog ownership committed but broadcast failed audit_id=%s", outcome["audit_id"])
            reply["broadcast_delivered"] = delivered
        return reply

    def _transfer_catalog_checked(self, msg: dict, actor: dict, reason: str) -> tuple[dict, dict, dict]:
        # Seat state is checked on the serialized worker directly before the
        # transaction, not just before awaiting the assistant binding.
        if actor["kind"] == "front_desk":
            self._catalog_writer(msg)
        self._catalog_seat(msg["to_stream_id"], msg["target_generation"])
        if self._store is None:
            raise AssetStoreError("asset store not started")
        return self._store.transfer_catalog_owner(
            spec_id=self._catalog_spec_id, expected_owner=msg["expected_owner"],
            target_stream_id=msg["to_stream_id"], target_generation=msg["target_generation"],
            actor=actor, reason=reason, request_id=str(msg["request_id"]),
        )

    async def dashboard(self, msg: dict[str, Any]) -> dict[str, Any]:
        request_id = str(msg.get("request_id") or "")
        try:
            await self._await_ready()
            self._catalog_writer(msg)
            policy = hosted_dashboard_policy()
            if not policy:
                return self._dashboard_error(request_id, "dashboard_policy_unconfigured")
            verb = str(msg.get("type") or "")
            board_id = msg.get("id")
            if not isinstance(board_id, str) or not CATALOG_BOARD_ID_RE.fullmatch(board_id):
                raise InvalidAsset("id must be a valid board id")
            if verb not in {"dashboard.add", "dashboard.remove"}:
                raise InvalidAsset("unknown dashboard command")
            if verb == "dashboard.add":
                title = msg.get("title")
                if not isinstance(title, str) or not title.strip() or len(title) > 64:
                    raise InvalidAsset("title must be 1-64 characters")
                validate_hosted_dashboard_url(msg.get("url"), policy)
                if "hidden" in msg and not isinstance(msg["hidden"], bool):
                    raise InvalidAsset("hidden must be a boolean")
                if "order" in msg and (not isinstance(msg["order"], int) or isinstance(msg["order"], bool) or msg["order"] < 0):
                    raise InvalidAsset("order must be a nonnegative integer")
            record, outcome = await self._run(self._edit_dashboard, msg)
            if outcome.get("changed"):
                await self._broadcast_update(record)
            return {"type": verb + ".ok", "request_id": request_id, "id": board_id,
                    "asset": record, **{k:v for k,v in outcome.items() if k != "changed"}}
        except AssetNotFound:
            return self._dashboard_error(request_id, "dashboard_catalog_missing")
        except (InvalidAsset, AssetValidationError, AssetBodyTooLarge) as exc:
            return self._dashboard_error(request_id, "dashboard_invalid", message=str(exc))
        except ValueError as exc:
            code = "dashboard_unauthorized" if str(exc) == "asset_unauthorized" else "dashboard_collision" if str(exc) == "dashboard_collision" else "dashboard_invalid"
            return self._dashboard_error(request_id, code)
        except asyncio.TimeoutError:
            return self._dashboard_error(request_id, "asset_store_not_ready")
        except Exception:
            log.exception("dashboard RPC failed")
            return self._dashboard_error(request_id, "asset_store_error")

    def _edit_dashboard(self, msg: dict) -> tuple[dict, dict]:
        def edit(catalog):
            boards = catalog["boards"]
            index = next((i for i,b in enumerate(boards) if b["id"] == msg["id"]), None)
            if index is not None and boards[index]["kind"] != "hosted-view":
                raise ValueError("dashboard_collision")
            if msg["type"] == "dashboard.remove":
                if index is not None: boards.pop(index)
                return {"removed": index is not None, "changed": index is not None}
            existing = boards[index] if index is not None else None
            board = dict(existing or {}, id=msg["id"], name=msg["title"], kind="hosted-view", hosted={"url":msg["url"]})
            if "hidden" in msg: board["visible"] = not msg["hidden"]
            position = msg.get("order", index if index is not None else len(boards))
            # Position is in the final array. In a replacement the maximum is
            # len-1; in an addition len is the append position.
            if position > len(boards) - (1 if existing else 0):
                raise InvalidAsset("order is outside the catalog")
            if index is not None: boards.pop(index)
            boards.insert(position, board)
            catalog["requires"]["host_api"] = max(2, catalog["requires"]["host_api"])
            return {"replaced": existing is not None, "order":position, "changed":True}
        if self._store is None:
            raise AssetStoreError("asset store not started")
        return self._store.mutate_dashboard_catalog(spec_id=self._catalog_spec_id, asset_id="dashboard-catalog", edit=edit)

    @staticmethod
    def _dashboard_error(request_id: str, code: str, **extra: Any) -> dict:
        return {"type":"dashboard.error", "request_id":request_id, "error_code":code, "error":code, **extra}

    # -- dispatch (lifted) -------------------------------------------------

    async def asset(self, msg: dict[str, Any]) -> dict[str, Any]:
        request_id = str(msg.get("request_id") or "")
        verb = str(msg.get("type") or "")
        try:
            await self._await_ready()
            if design_review.reserved(_asset_id(msg)):
                return await self._design_review(msg, request_id, verb)
            if verb.startswith("asset.comment.") and msg.get("anchor") is not None:
                raise review.ReviewError("anchor_not_supported")
            if verb in ("asset.health", "asset.list", "asset.read.set"):
                return await getattr(self, "_" + verb.replace(".", "_"))(msg, request_id)
            # Match the outgoing handler fence used by lead.set and lead.clear.
            auth = msg.get("_auth_context") or {}
            handler_write = (verb in _HANDLER_WRITES and "expected_revision" in msg and not self._operator(msg)
                             and auth.get("token_verified") is True and hasattr(self._sessions, "_lifecycle_lock"))
            if verb == "asset.publish" and _publish_type(msg) == "report":
                msg = await thread_assets.with_desk_home(getattr(self.notify, "thread_ledger", None), msg, auth)
            bound_publish = verb == "asset.publish" and "thread_id" in msg
            sid = auth.get("stream_id")
            desk_write = handler_write and await self._is_front_desk(msg)
            if handler_write or bound_publish:
                if (self._sessions is None or auth.get("token_verified") is not True
                        or not self._stream_session_key(sid or "")):
                    raise ValueError("asset_unauthorized")
            for recovered in (False, True):
                pending_receipts = {}
                fence = (thread_assets.admission_fence(getattr(self.notify, "thread_ledger", None)) if bound_publish
                         # A desk change commits before this write's authority check or after its commit.
                         else self._sessions.store.front_desk_fence() if desk_write else nullcontext())
                producer = (self._sessions._lifecycle_lock(*self._sessions.split(sid))
                            if handler_write or bound_publish else nullcontext())
                async with fence, producer, self._review_lock:
                    result = await self._dispatch_asset(msg, request_id, verb, pending_receipts=pending_receipts,
                                                        recovered=recovered, desk_write=desk_write)
                # Recover older receipts before retrying a mutation and recheck
                # the card after taking the locks again. Delivery can take the
                # composite binding lock, so it always happens here.
                for receipt in pending_receipts.values():
                    await self._deliver_submit(receipt)
                if result is not None:
                    break
            standalone_id = result.pop("_standalone_submit_id", None)
            if standalone_id:
                pending = await self._call("submit_pending", submit_id=standalone_id)
                return {**result, "delivery": {"delivered": not pending, "status": "pending" if pending else "delivered"}}
            current_submit = pending_receipts.get(result.get("submit_id"))
            return {**result, **await self._submit_result(current_submit)} if current_submit else result
        except asyncio.TimeoutError:
            return self._error(request_id, "asset_store_not_ready")
        except review.ReviewError as exc:
            return self._error(request_id, str(exc), **exc.fields)
        except AssetBodyTooLarge as exc:
            return self._error(request_id, "asset_body_too_large", message=str(exc))
        except AssetNotFound:
            return self._error(request_id, "asset_not_found", asset_id=_asset_id(msg))
        except (InvalidAsset, AssetValidationError) as exc:
            return self._error(request_id, "asset_invalid", message=str(exc))
        except ValueError as exc:
            # v1 passes a whitelist of value-error codes through verbatim.
            code = str(exc)
            if code in {"asset_unauthorized", "asset_spec_unattached", "asset_spec_ambiguous",
                        "asset_spec_anchor_mismatch", "asset.session_closed",
                        "report_producer_immutable", "thread_writer_upgrade_required"}:
                return self._error(request_id, code)
            return self._error(request_id, "asset_invalid", message=code)
        except AssetStoreError as exc:
            return self._error(request_id, "asset_store_error", message=str(exc))
        except Exception:  # noqa: BLE001 - every asset RPC must settle with a typed error
            log.exception("asset RPC failed before reply verb=%s", verb)
            return self._error(request_id, "asset_store_error")

    @staticmethod
    def _operator(msg):
        auth = msg.get("_auth_context") or {}
        return auth.get("operator_authenticated") is True and auth.get("operator_authority_source") != "stream_token"

    async def _dispatch_asset(self, msg, request_id, verb, *, pending_receipts, recovered, desk_write=False):
        handler = getattr(self, "_" + verb.replace(".", "_"), None)
        if handler is None and verb not in {"asset.review.get", "asset.section.accept", "asset.review.submit"}:
            return self._error(request_id, "asset_unknown_command", command=verb)
        if verb == "asset.delete":
            return await handler(msg, request_id)
        if verb in ("asset.publish", "asset.get"):
            reply = await handler(msg, request_id)
            asset = reply["asset"]
            doc = await self._run(review.document, asset)
            if type(msg.get("report_schema")) is int and msg["report_schema"] == 2:
                if verb == "asset.get" and asset["content_type"] == "report":
                    log.info("report_schema=2 client_name=%r client_build=%r",
                             str(msg.get("client_name", ""))[:64], str(msg.get("client_build", ""))[:64])
                    if doc and self._operator(msg):
                        reply["review"] = await self._call("review_snapshot", record=asset, operator=True)
            elif doc:
                reply["asset"] = dict(asset, body=await self._run(review.project, doc))
                reply["body_projected"] = True
            return reply

        operator = self._operator(msg)
        ok = {"type": verb + ".ok", "request_id": request_id}
        if verb == "asset.review.submit" and operator and isinstance(msg.get("submit_id"), str):
            target = self._target_session_key(msg, required=True)
            prior = await self._call("submit_replay", msg=dict(msg, stream_id=target["stream_id"],
                                                               asset_id=_asset_id(msg)))
            if prior:
                if prior.get("origin_thread_id"):
                    record = await self._require_record(msg, replay=True)
                    if not self.same_publication(record, prior):
                        raise review.ReviewError("submit_id_conflict")
                if prior.get("home_answer_actor"):
                    pending_receipts[prior["result"]["submit_id"]] = prior
                return {**ok, **await self._submit_result(prior)}
        desk = None
        try:
            record = await self._require_record(msg)
        except ValueError as exc:
            if str(exc) != "asset_unauthorized":
                raise
            record, desk = await self._front_desk_report(msg, desk_write=desk_write)
        doc = await self._run(review.document, record)
        # Both schemas use the same submitted-comment filter and handler writes.
        bound_comments = (record.get("origin_thread_id") and not operator
                          and verb in _HANDLER_WRITES | {"asset.comments.list"})
        if not doc and not bound_comments and not (desk and verb in _HANDLER_WRITES):
            if record.get("origin_thread_id"):
                if verb in {"asset.review.set", "asset.comments.send_to_chat"}:
                    return await self._standalone_review(record, msg, ok, pending_receipts)
                if verb.startswith("asset.comment."):
                    review.check_revision(record, msg)
                    if record["review_status"] != "pending_review":
                        raise review.ReviewError("report_already_reviewed")
                    msg = dict(msg, author="operator", from_stream_id="operator", resolved_by="operator")
            if (verb in ("asset.review.get", "asset.review.submit", "asset.section.accept")
                    or (verb == "asset.comment.add" and msg.get("parent_comment_id") and not msg.get("block_id"))):
                return self._error(request_id, "report_version_1", message="use asset comments for version 1")
            return await handler(msg, request_id, record)

        if verb == "asset.review.get":
            return dict(ok, review=await self._call("review_snapshot", record=record, operator=operator))
        if verb == "asset.comments.list":
            rows = await self._call("review_comments", record=record, operator=operator,
                                    unresolved=bool(msg.get("unresolved")))
            return dict(ok, session_key=self._record_key(record), asset=asset_metadata(record), comments=rows)
        if verb in ("asset.comments.send_to_chat", "asset.review.set"):
            raise review.ReviewError("report_needs_new_client")
        if not operator and (verb in ("asset.section.accept", "asset.review.submit")
                             or (verb == "asset.comment.add" and not msg.get("parent_comment_id"))):
            raise review.ReviewError("review_operator_only")
        actor = "operator" if operator else msg["_auth_context"]["stream_id"]
        pending = await self._call("pending_submits", record=record)
        if pending and not recovered:
            pending_receipts.update((receipt["result"]["submit_id"], receipt) for receipt in pending)
            return None
        question = None
        home_answer_actor = None
        if operator:
            review.check_revision(record, msg)
            if self.notify:
                question = await self.notify.open_report_question(record["stream_id"], record["asset_id"])
            if (not question or question.get("origin_thread_id") != record.get("origin_thread_id")
                    or question["envelope"]["card"]["report"]["revision"] != record["revision"]
                    or (verb == "asset.review.submit" and msg.get("question_id") != question["question_id"])):
                raise review.ReviewError("report_card_missing")
        if any(not receipt["result"]["left"] and receipt["result"]["revision"] == record["revision"]
               for receipt in pending):
            raise review.ReviewError("report_unsent_pending")
        if verb == "asset.review.submit":
            if not isinstance(msg.get("submit_id"), str) or not msg["submit_id"].strip():
                raise review.ReviewError("asset_invalid", message="submit_id is required")
            home_answer_actor = await self.notify.home_report_submit_actor(question, msg["_auth_context"])
            failure = await self.notify.check_report_submit(msg, question, home_answer_actor=home_answer_actor)
            if failure:
                return self._error(request_id, failure["error_code"], message=failure.get("message", ""))
        result = await self._fenced_call("review_write", record=record, actor=actor, msg=msg, question=question,
                                         home_answer_actor=home_answer_actor, desk=desk)
        await self._broadcast_update(record)
        if verb == "asset.review.submit":
            pending_receipts[result["result"]["submit_id"]] = result
            result = await self._submit_result(result)
        return {**ok, **result}

    async def _submit_result(self, receipt):
        result = receipt["result"]
        if not receipt.get("home_answer_actor"):
            return result
        status = await self._call("submit_delivery", submit_id=result["submit_id"])
        return {**result, "delivery_status": status}

    async def _standalone_review(self, record, msg, ok, pending_receipts):
        review.check_revision(record, msg)
        if msg["type"] == "asset.comments.send_to_chat":
            status = "changes_requested"
        elif (msg.get("review_status") or msg.get("status")) == "approved":
            status = "approved"
        else:
            raise InvalidAsset("approve the revision or submit feedback with asset.comments.send_to_chat")
        async with self.notify.standalone_review(record):
            updated, receipt = await self._call("submit_bound_review", record=record, status=status)
        await self._broadcast_update(updated)
        submit_id = receipt["result"]["submit_id"]
        pending_receipts[submit_id] = receipt
        return dict(ok, asset=asset_metadata(updated), unresolved=receipt["unresolved"],
                    _standalone_submit_id=submit_id)

    @staticmethod
    def same_publication(record, receipt):
        return (record and record["revision"] == receipt["result"]["revision"]
                and all(record.get(key) == receipt[key] for key in
                        ("stream_id", "asset_id", "origin_thread_id", "author_generation")))

    async def pending_feedback(self, submit_id):
        return await self._call("pending_submit", submit_id=submit_id)

    async def feedback_delivered(self, submit_id):
        await self._call("finish_submit", submit_id=submit_id, status="delivered")

    async def recover_submits(self, record=None, *, bound_only=False):
        for pending in await self._call("pending_submits", record=record):
            if bound_only and not pending.get("origin_thread_id"):
                continue
            try:
                await self._deliver_submit(pending)
            except Exception:
                if record is not None:
                    raise
                # A transient failure must not prevent other rows from starting.
                log.exception("report Submit delivery pending until next review write")

    async def _deliver_submit(self, receipt):
        # The home route deduplicates its saved receipt in the composite and
        # question stores. It must not carry the ordinary delivery lock into
        # the composite binding while another answer is recovering feedback.
        delivery_lock = nullcontext() if receipt.get("home_answer_actor") else self._delivery_lock
        async with delivery_lock:
            submit_id = receipt["result"]["submit_id"]
            # An older answer and recovery can both queue the same receipt.
            if not await self._call("submit_pending", submit_id=submit_id):
                return
            try:
                status = await self.notify.deliver_report_submit(receipt)
            except (ConnectionError, TimeoutError, BlockingIOError, InterruptedError, NotificationResolutionInProgress):
                raise
            except Exception as exc:
                if isinstance(exc, sqlite3.OperationalError) and getattr(exc, "sqlite_errorcode", 0) & 255 in (
                    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL,
                ):
                    raise
                if (receipt.get("origin_thread_id") or receipt["result"]["left"]
                        or not await self._call("record_submit_failure", submit_id=submit_id)):
                    raise
                log.error("final Submit delivery failed submit_id=%r error=%s", submit_id, type(exc).__name__)
                return
            if status != "pending":
                await self._call("finish_submit", submit_id=submit_id, status=status)

    def answer_guard(self, report, *, accepted_home_question=None):
        self._store.guard_answer(report, accepted_home_question=accepted_home_question)

    async def _asset_publish(self, msg: dict, request_id: str) -> dict:
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        service_actor = auth.get("service_actor") if auth.get("service_authenticated") is True else ""
        # The configured report producer (report_producer.py) publishes under its
        # fixed synthetic anchor: the host and session of its stream id.
        producer = report_producer.load()
        principal = producer is not None and service_actor == producer.stream_id
        host, name = self._resolve(msg)
        if principal:
            host, name = producer.anchor
        stream_id = f"{host}:{name}"
        fields = dict(
            host=host, session_name=name, stream_id=stream_id,
            asset_id=_asset_id(msg) or None,
            title=str(msg.get("title") or ""),
            content_type=_publish_type(msg),
            body=str(msg.get("body") if msg.get("body") is not None else ""),
            tags=normalize_tags(msg.get("tags")),
            producer=_nullable_text(msg.get("producer")) or stream_id,
            spec_id=_nullable_text(msg.get("spec_id")),
        )
        home_report = False
        if "origin_thread_id" in msg or "author_generation" in msg:
            raise InvalidAsset("use thread_id to bind a report")
        if "thread_id" in msg:
            if (principal or fields["content_type"] != "report" or fields["producer"] != stream_id
                    or msg.get("from_stream_id", stream_id) != stream_id):
                raise ValueError("asset_unauthorized")
            origin, generation, home_report = await thread_assets.admit(
                getattr(self.notify, "thread_ledger", None), msg["thread_id"], auth, stream_id,
                kind="report", key=fields["asset_id"])
            fields.update(origin_thread_id=origin, author_generation=generation)
        elif fields["content_type"] == "report":
            await thread_assets.require_legacy_writer(getattr(self.notify, "thread_ledger", None))
        # Check and write in ONE call on the store's single worker thread, so no
        # other publish can interleave between the ownership check and the write.
        record, unchanged = await self._run(self._publish_checked, producer, principal, fields, msg, home_report)
        await thread_assets.finish_admission(getattr(self.notify, "thread_ledger", None), record, "report")
        if unchanged:
            return {"type": "asset.publish.ok", "request_id": request_id,
                    "asset": record, "unchanged": True}
        await self._broadcast_update(record)
        if record.get("content_type") == "report" and self.notify is not None:
            # A new publication of a report clears any card that names an older one. The row is
            # written, so the publish stands if this fails; the next ask for the report clears it.
            try:
                published = (self.notify.bound_report_published if record.get("origin_thread_id")
                             else self.notify.report_published)
                await published(f"{record['host']}:{record['session_name']}", record["asset_id"],
                                int(record.get("revision") or 1))
            except Exception as exc:  # noqa: BLE001
                log.error("report_published hook failed after publish: %s", type(exc).__name__)
        return {"type": "asset.publish.ok", "request_id": request_id, "asset": record}

    def _publish_checked(self, producer: Any, principal: bool, fields: dict, msg: dict, home_report: bool) -> tuple[dict, bool]:
        """Runs on the store worker thread. A report producer's asset id is
        immutable: an identical stored form is a no-op, anything else is refused,
        and no other caller may claim its producer id or write one of its ids
        under its spec, first or later (the store re-anchors a same spec+id
        publish onto the existing row and keeps its producer)."""
        if self._store is None:
            raise AssetStoreError("asset store not started")
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        records = self._store.find_assets_by_id(fields["asset_id"]) if fields["asset_id"] else []
        same_spec = [r for r in records if fields["spec_id"] and r.get("spec_id") == fields["spec_id"]]
        # Resolve the row the store will update: spec+id first, then the
        # physical owner anchor. Keep admission and write on the same worker.
        target = same_spec[0] if same_spec else next((r for r in records
            if r["host"] == fields["host"] and r["session_name"] == fields["session_name"]), None)
        if target is not None and target["content_type"] == "dashboard-catalog":
            self._catalog_writer(msg)
            # Apply the existing by-ID row authority to the resolved catalog.
            # Wire identity and requested spec tags are never authority.
            owner = self._stream_session_key(_nullable_text(auth.get("stream_id")) or "")
            allowed = auth.get("operator_authenticated") is True or (
                auth.get("token_verified") is True and owner is not None and (
                    self._record_in_session(target, owner)
                    or target.get("spec_id") in self._session_spec_ids(owner)))
            if not allowed:
                raise ValueError("asset_unauthorized")
            if fields["content_type"] != "dashboard-catalog":
                raise InvalidAsset("catalog content type cannot be replaced")
            if fields["spec_id"] and target.get("spec_id") != fields["spec_id"]:
                raise InvalidAsset("catalog publish conflicts with an existing asset under a different spec")
        catalog_target = (fields["content_type"] == "dashboard-catalog"
            or (fields["spec_id"] in {DEFAULT_DASHBOARD_CATALOG_SPEC_ID, self._catalog_spec_id}
                and fields["asset_id"] == "dashboard-catalog")
            or (target is not None and target["content_type"] == "dashboard-catalog"))
        if catalog_target:
            writer = self._catalog_writer(msg)
            if fields["content_type"] != "dashboard-catalog":
                raise InvalidAsset("catalog content type cannot be replaced")
            body = json.loads(validate_asset_payload("dashboard-catalog", fields["body"]))
            for board in body["boards"]:
                if board["kind"] == "hosted-view":
                    validate_hosted_dashboard_url(board["hosted"]["url"], hosted_dashboard_policy())
            fields["host"], fields["session_name"] = writer["stream_id"].split(":", 1)
            fields["stream_id"] = writer["stream_id"]
            # Re-resolve after the authenticated writer replaces wire claims.
            # A new catalog spec must never upsert another spec's owner row.
            target = same_spec[0] if same_spec else next((r for r in records
                if r["host"] == fields["host"] and r["session_name"] == fields["session_name"]), None)
            if target is not None and target.get("spec_id") != fields["spec_id"]:
                raise InvalidAsset("catalog publish conflicts with an existing asset under a different spec")
        if principal and same_spec:
            existing = same_spec[0]
            try:
                stored_form = validate_asset_payload(fields["content_type"], fields["body"])
            except (AssetValidationError, AssetBodyTooLarge):
                stored_form = None
            if (stored_form is not None
                    and existing.get("producer") == producer.stream_id
                    and existing.get("body") == stored_form
                    and existing.get("title") == fields["title"]
                    and existing.get("content_type") == fields["content_type"]):
                return existing, True
            raise ValueError("report_producer_immutable")
        if producer is not None and not principal and (
            # Readers trust that producer, so only the principal may claim it.
            fields["producer"] == producer.stream_id
            or (fields["spec_id"] == producer.spec_id and producer.owns_asset_id(fields["asset_id"]))
            or any(record.get("producer") == producer.stream_id for record in same_spec)
        ):
            raise ValueError("asset_unauthorized")
        if home_report and target:
            # Replaying an unchanged report must not invalidate a pending review.
            canonical = dict(fields, title=fields["title"].strip(), body=validate_asset_payload("report", fields["body"]))
            if all(target.get(key) == value for key, value in canonical.items()):
                return target, True
        return self._store.publish_asset(**fields), False

    async def _asset_health(self, msg: dict, request_id: str) -> dict:
        return {"type": "asset.health.ok", "request_id": request_id,
                "store": await self._call("identity")}

    async def _asset_list(self, msg: dict, request_id: str) -> dict:
        # Explicit spec-only searches are for dashboards. Chat selection is
        # ownership-based: shared specification tags never imply a commission.
        explicit_spec_ids = _normalize_spec_ids(msg.get("spec_ids"), msg.get("spec_id"))
        raw_limit = msg.get("limit")
        limit = int(raw_limit) if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else None
        # Optional dashboard report window: literal id prefix and/or exact
        # metadata producer, newest asset_id first, at most `limit` rows, read
        # from an index (no namespace scan). Reader selection only;
        # authorization is unchanged. Spec-scoped lists only.
        window = _list_window(msg, limit)
        session_key: dict | None = None
        scope: list[str] | None = None
        if explicit_spec_ids and not (
            _nullable_text(msg.get("stream_id")) or _nullable_text(msg.get("host"))
        ):
            records: list[dict] = []
            if window is not None:
                for spec_id in explicit_spec_ids:
                    records.extend(await self._call("list_spec_window", spec_id=spec_id, **window))
                # Python str order is code-point order, identical to UTF-8 byte order.
                records.sort(key=lambda r: str(r.get("asset_id") or ""), reverse=True)
                records = records[:window["limit"]]
            else:
                for spec_id in explicit_spec_ids:
                    records.extend(await self._call("list_by_spec_id", spec_id=spec_id))
                records.sort(key=lambda r: (r.get("updated_at") or "", r.get("asset_id") or ""), reverse=True)
                if limit is not None:
                    records = records[:limit]
        else:
            if window is not None:
                raise InvalidAsset("asset_id_prefix/producer/sort require a spec-scoped list (spec_id without stream_id)")
            session_key = self._session_key_from_msg(msg)
            if session_key is None:
                raise InvalidAsset("stream_id (or host + session_name) is required")
            scope = await self._chat_scope(session_key["stream_id"])
            # One read for the whole scope: the front desk's chat covers thousands of sessions.
            owners = [owner for stream_id in scope if (owner := self._stream_session_key(stream_id)) is not None]
            records = await self._call("list_assets_for_sessions",
                                       sessions=[(owner["host"], owner["session_name"]) for owner in owners])
            records.sort(key=lambda r: (r.get("updated_at") or "", r.get("asset_id") or ""), reverse=True)
            if limit is not None:
                records = records[:limit]
        # A stream/spec selector alone must not disclose a bound report title.
        auth = msg.get("_auth_context") or {}
        visible = []
        for record in records:
            if origin := record.get("origin_thread_id"):
                if not self._operator(msg) and (auth.get("token_verified") is not True
                        or not await self.report_may_read(auth.get("stream_id") or "", record)):
                    continue
                try:
                    await thread_assets.authorized_handler(getattr(self.notify, "thread_ledger", None),
                                                           origin, auth, item=record)
                except ValueError:
                    continue
            visible.append(asset_metadata(record))
        return {"type": "asset.list.ok", "request_id": request_id,
                "session_key": session_key,
                "scope_stream_ids": scope,
                "assets": visible}

    async def _chat_scope(self, viewer: str) -> list[str]:
        """Durable ownership, including closed workers and handoff continuity."""
        store = getattr(self._sessions, "store", None)
        rows = await store.list_session_lineage(reader=True) if store is not None else []
        records = {row["stream_id"]: row for row in rows}
        roots = {viewer}
        if self._chat_roots is not None:
            for binding in await self._chat_roots(viewer):
                sid = binding.get("stream_id")
                row = records.get(sid)
                if row and binding.get("generation") and row.get("session_generation") == binding["generation"]:
                    roots.add(sid)
        # A handed-off seat retains its predecessor's commissioned reports.
        pending = list(roots)
        while pending:
            previous = records.get(pending.pop(), {}).get("handoff_from_stream_id")
            if previous and previous not in roots:
                roots.add(previous)
                pending.append(previous)
        children: dict[str, list[str]] = {}
        for sid, row in records.items():
            for field in ("parent_stream_id", "handoff_from_stream_id"):
                if parent := row.get(field):
                    children.setdefault(parent, []).append(sid)
        scoped = set(roots)
        pending = list(roots)
        while pending:
            for child in children.get(pending.pop(), []):
                if child not in scoped:
                    scoped.add(child)
                    pending.append(child)
        return sorted(scoped)

    async def _asset_get(self, msg: dict, request_id: str) -> dict:
        try:
            record = await self._require_record(msg, allow_front_desk_catalog=True)
        except ValueError as exc:
            if str(exc) != "asset_unauthorized":
                raise
            record, _ = await self._front_desk_report(msg)
        return {"type": "asset.get.ok", "request_id": request_id,
                "session_key": self._record_key(record),
                "asset": {**record, "read": bool(record.get("read_at"))}}

    async def _asset_delete(self, msg: dict, request_id: str) -> dict:
        # Look up the actual target before ordinary row authorization: catalog
        # writes use the stricter internal-seat rule, including cross-host seats.
        records = await self._call("find_assets_by_id", asset_id=_asset_id(msg))
        target = self._target_session_key(msg, required=False)
        candidates = [r for r in records if target is None or self._record_in_session(r, target)]
        catalogs = [r for r in candidates if r["content_type"] == "dashboard-catalog"]
        if catalogs:
            self._catalog_writer(msg)
            if len(catalogs) != 1:
                raise ValueError("asset_spec_ambiguous")
            record = catalogs[0]
        else:
            record = await self._require_record(msg)
        if record.get("content_type") == "report" and self.notify is not None:
            # A report with an open card stays until that question is answered, skipped or cleared.
            question = await self.notify.open_report_question(f"{record['host']}:{record['session_name']}",
                                                              record["asset_id"])
            if question is not None:
                return self._error(request_id, "report_card_open", question_id=question["question_id"],
                                   title=str((question.get("envelope") or {}).get("title") or ""),
                                   message="this report has an open question card; answer it first")
        await self._call("delete_asset", host=record["host"], session_name=record["session_name"],
                         asset_id=record["asset_id"])
        await self._broadcast_removed(record)
        # No lifecycle_audit subsystem in v2; a synthesized id keeps the reply
        # shape (the CLI/UI only echo it).
        return {"type": "asset.delete.ok", "request_id": request_id,
                "asset_id": record["asset_id"], "audit_id": uuid.uuid4().hex}

    async def _asset_comment_add(self, msg: dict, request_id: str, record: dict) -> dict:
        run_index = msg.get("run_index")
        comment = await self._call(
            "add_comment", host=record["host"], session_name=record["session_name"],
            asset_id=record["asset_id"], section_id=str(msg.get("section_id") or ""),
            block_id=str(msg.get("block_id") or ""),
            run_index=run_index if isinstance(run_index, int) and not isinstance(run_index, bool) else None,
            excerpt=_nullable_text(msg.get("excerpt")), body=str(msg.get("body") or ""),
            author=self._author(msg, record), parent_comment_id=_nullable_text(msg.get("parent_comment_id")),
            comment_id=_nullable_text(msg.get("comment_id")))
        await self._broadcast_update(record)
        return {"type": "asset.comment.add.ok", "request_id": request_id, "comment": comment}

    async def _asset_comment_edit(self, msg: dict, request_id: str, record: dict) -> dict:
        comment = await self._call("edit_comment", comment_id=str(msg.get("comment_id") or ""),
                                   body=str(msg.get("body") or ""), host=record["host"],
                                   session_name=record["session_name"], asset_id=record["asset_id"])
        await self._broadcast_update(record)
        return {"type": "asset.comment.edit.ok", "request_id": request_id, "comment": comment}

    async def _asset_comment_delete(self, msg: dict, request_id: str, record: dict) -> dict:
        comment = await self._call("delete_comment", comment_id=str(msg.get("comment_id") or ""),
                                   host=record["host"], session_name=record["session_name"],
                                   asset_id=record["asset_id"])
        await self._broadcast_update(record)
        return {"type": "asset.comment.delete.ok", "request_id": request_id, "comment": comment}

    async def _asset_comment_resolve(self, msg: dict, request_id: str, record: dict) -> dict:
        comment = await self._call(
            "resolve_comment", comment_id=str(msg.get("comment_id") or ""),
            resolved=msg.get("resolved") is not False,
            resolved_by=_nullable_text(msg.get("resolved_by")) or _nullable_text(msg.get("from_stream_id"))
            or self._author(msg, record),
            resolution_note=_nullable_text(msg.get("note")), host=record["host"],
            session_name=record["session_name"], asset_id=record["asset_id"])
        await self._broadcast_update(record)
        return {"type": "asset.comment.resolve.ok", "request_id": request_id, "comment": comment}

    async def _asset_comments_list(self, msg: dict, request_id: str, record: dict) -> dict:
        comments = await self._call("list_comments", host=record["host"], session_name=record["session_name"],
                                    asset_id=record["asset_id"], unresolved_only=bool(msg.get("unresolved")))
        return {"type": "asset.comments.list.ok", "request_id": request_id,
                "session_key": self._record_key(record), "asset": asset_metadata(record), "comments": comments}

    async def _asset_read_set(self, msg: dict, request_id: str) -> dict:
        record = await self._require_record(msg)
        if not isinstance(msg.get("read"), bool):
            raise InvalidAsset("read must be a boolean")
        updated = await self._call("set_read", host=record["host"], session_name=record["session_name"],
                                   asset_id=record["asset_id"], read=msg["read"])
        await self._broadcast_update(updated)
        return {"type": "asset.read.set.ok", "request_id": request_id, "asset": asset_metadata(updated)}

    async def _asset_review_set(self, msg: dict, request_id: str, record: dict) -> dict:
        review_status = str(msg.get("review_status") or msg.get("status") or "")
        updated = await self._call("set_review_status", host=record["host"], session_name=record["session_name"],
                                   asset_id=record["asset_id"], review_status=review_status)
        reply = {"type": "asset.review.set.ok", "request_id": request_id, "asset": asset_metadata(updated)}
        if review_status == "approved":
            delivery = await self._deliver_review_tell(updated, approved=True)
            if delivery:
                reply["delivery"] = delivery
        await self._broadcast_update(updated)
        return reply

    async def _asset_comments_send_to_chat(self, msg: dict, request_id: str, record: dict) -> dict:
        updated = await self._call("set_review_status", host=record["host"], session_name=record["session_name"],
                                   asset_id=record["asset_id"], review_status="changes_requested")
        unresolved = await self._call("list_comments", host=record["host"], session_name=record["session_name"],
                                      asset_id=record["asset_id"], unresolved_only=True)
        delivery = await self._deliver_review_tell(updated, approved=False, unresolved=len(unresolved))
        await self._broadcast_update(updated)
        return {"type": "asset.comments.send_to_chat.ok", "request_id": request_id,
                "asset": asset_metadata(updated), "unresolved": len(unresolved), "delivery": delivery}

    # -- design review comments (design_review.py) ----------------------------

    async def _design_review(self, msg: dict, request_id: str, verb: str) -> dict:
        """Comment verbs on a reserved id: found by id alone, whatever stream the caller names."""
        if verb not in _DESIGN_VERBS:
            raise review.ReviewError("asset_id_reserved")
        operator = self._operator(msg)
        if verb in _DESIGN_WRITES and not operator:
            raise review.ReviewError("design_review_operator_only")
        asset_id = _asset_id(msg)
        if self.notify is None:
            raise review.ReviewError("design_review_unavailable")
        question = await self.notify.design_review_question(asset_id)
        binding = await self._call("design_binding", asset_id=asset_id)
        auth = msg.get("_auth_context") or {}
        if not operator:
            seats = await self.notify.design_review_seats(question, binding)
            if (auth.get("token_verified") is not True or auth.get("scope") or auth.get("service_authenticated")
                    or auth.get("stream_id") not in seats):
                raise ValueError("asset_unauthorized")
        by = "operator" if operator else msg["_auth_context"]["stream_id"]
        store = self._store

        def guarded(question, question_open):
            # Under the notification lock: no answer, cancellation or expiry commits between the
            # check of the question, the repair of its binding and the write (Contracts 2 and 11).
            binding = store.design_binding(asset_id=asset_id)
            if binding is None and question_open and design_review.card_design(question) is not None:
                # Repairs an interrupted ask, or a review asked before bindings existed.
                binding = store.bind_design_review(question=question)
            if binding is None:
                raise review.ReviewError("design_review_unavailable")
            if not question_open and binding["answered_at"] is None:
                binding = store.close_design_review(asset_id=asset_id)
            if verb == "asset.comments.list":
                return binding, store.design_comments(asset_id=asset_id, unresolved_only=bool(msg.get("unresolved")))
            if verb in _DESIGN_WRITES and not question_open:
                raise review.ReviewError("design_review_closed")
            return binding, store.design_comment(asset_id=asset_id, verb=verb, msg=msg, by=by)

        binding, result = await self.notify.design_guarded(asset_id, guarded)
        if verb == "asset.comments.list":
            return {"type": "asset.comments.list.ok", "request_id": request_id, "asset_id": asset_id,
                    "session_key": self._record_key(binding),
                    "design_review": design_review.proof(binding, binding["answered_at"] is None), "comments": result}
        await self._broadcast_design_update(binding)
        return {"type": verb + ".ok", "request_id": request_id, "comment": result}

    def design_answered(self, question_id: str, answer: dict) -> tuple[str | None, int] | None:
        """Runs inside the answer's acceptance, on the notification worker (like answer_guard)."""
        try:
            return self._store.design_answered(question_id=question_id, custom_text=answer.get("custom_text"))
        except Exception as exc:  # noqa: BLE001 - the answer never waits for its comments
            log.error("design review comments not counted question_id=%s error=%s", question_id, type(exc).__name__)
            return None

    async def bind_design_review(self, question: dict) -> dict | None:
        return await self._call("bind_design_review", question=question)

    async def _broadcast_design_update(self, binding: dict) -> None:
        # A new frame name: older tabs and phone builds ignore it. No content rides it.
        if self._broadcast is not None:
            await self._broadcast({"type": "design_review.update", "asset_id": binding["asset_id"],
                                   "question_id": binding["question_id"]})

    # -- report review cards ------------------------------------------------

    async def report_row(self, stream_id: str, asset_id: str) -> dict | None:
        """The report row a card names: the publisher's host:session and the asset id."""
        key = self._stream_session_key(stream_id)
        if key is None:
            return None
        for record in await self._call("find_assets_by_id", asset_id=asset_id):
            if self._record_in_session(record, key):
                return record
        return None

    async def report_may_read(self, asker: str, record: dict) -> bool:
        """The by-id read rule of `_require_record`: the asker owns the row or shares its spec."""
        key = self._stream_session_key(asker)
        if key is None:
            return False
        return (self._record_in_session(record, key)
                or _nullable_text(record.get("spec_id")) in set(self._session_spec_ids(key)))

    # -- helpers -----------------------------------------------------------

    async def _require_record(self, msg: dict, *, allow_front_desk_catalog: bool = False, replay=False) -> dict:
        record = await self._authorized_record(msg, allow_front_desk_catalog=allow_front_desk_catalog)
        if record.get("origin_thread_id"):
            try:
                binding = await thread_assets.authorized_handler(
                    getattr(self.notify, "thread_ledger", None), record["origin_thread_id"], msg.get("_auth_context") or {},
                    item=record, feedback_write=not replay and msg["type"] not in _HANDLER_READS | {"asset.read.set"})
                record = thread_assets.project(record, binding)
                handler = record["handler"]
            except ValueError:
                raise ValueError("asset_unauthorized") from None
            auth = msg.get("_auth_context") or {}
            if auth.get("scope") or auth.get("service_authenticated"):
                raise ValueError("asset_unauthorized")
            if self._operator(msg):
                if not (auth.get("operator_principal") or "").startswith("operator:"):
                    raise ValueError("asset_unauthorized")
            else:
                if (not handler or auth.get("token_verified") is not True
                        or auth.get("stream_id") != handler["stream_id"]
                        or auth.get("session_generation") != handler["generation"]):
                    raise ValueError("asset_unauthorized")
                if msg["type"] not in _HANDLER_READS | _HANDLER_WRITES:
                    raise ValueError("asset_unauthorized")
                if msg["type"] in _HANDLER_WRITES and (
                        not self._target_session_key(msg, required=False) or "expected_revision" not in msg
                        or not hasattr(self._sessions, "_lifecycle_lock")
                        or msg["type"] == "asset.comment.add" and not msg.get("parent_comment_id")):
                    raise ValueError("asset_unauthorized")
            if "expected_revision" in msg:
                review.check_revision(record, msg)
        return record

    async def _is_front_desk(self, msg: dict) -> bool:
        try:
            return bool(await self._catalog_front_desk(msg))
        except ValueError:
            return False

    async def _front_desk_report(self, msg: dict, *, desk_write: bool = False) -> tuple[dict, dict]:
        """A report with no thread that ordinary access refused, for the current front desk.

        Only the read, reply and resolve verbs reach this. `_require_record`
        stays unchanged because it also serves the verbs the desk may not use.
        A write needs the desk fence held, so the authority proved here still
        holds when the store commits.
        """
        verb = msg.get("type")
        if verb not in _HANDLER_READS | _HANDLER_WRITES:
            raise ValueError("asset_unauthorized")
        desk = {**await self._catalog_front_desk(msg), "reason": _DESK_REASON,
                "request_id": str(msg.get("request_id") or "")}
        target = self._target_session_key(msg, required=False)
        if target == self._stream_session_key(desk["identity"]):
            target = None  # The CLI names the caller's seat when no target is requested.
        reports = [record for record in await self._call("find_assets_by_id", asset_id=_asset_id(msg))
                   if record.get("content_type") == "report" and not record.get("origin_thread_id")
                   and (target is None or self._record_in_session(record, target))]
        if not reports:
            raise ValueError("asset_unauthorized")
        if len(reports) > 1:
            raise ValueError("asset_spec_ambiguous")
        record = reports[0]
        if verb in _HANDLER_WRITES:
            if verb == "asset.comment.add" and not msg.get("parent_comment_id"):
                raise ValueError("asset_unauthorized")
            review.check_revision(record, msg)
            if not desk_write:
                raise ValueError("asset_unauthorized")
        return record, desk

    async def _authorized_record(self, msg: dict, *, allow_front_desk_catalog: bool) -> dict:
        asset_id = _asset_id(msg)
        if not asset_id:
            raise InvalidAsset("asset_id is required")

        auth = msg.get("_auth_context")
        if not isinstance(auth, dict):
            auth = {}
        operator_authenticated = auth.get("operator_authenticated") is True
        token_verified = auth.get("token_verified") is True
        owner_stream_id = _nullable_text(auth.get("stream_id"))

        # The sufficient connection-bound operator fact wins even if the same
        # request carried a bad stream token. Its scope is nevertheless exact:
        # knowing an asset id never permits newest-row fallback.
        if operator_authenticated:
            target = self._target_session_key(msg, required=self._operator(msg))
            records = await self._call("find_assets_by_id", asset_id=asset_id)
            if target:
                for record in records:
                    if self._record_in_session(record, target):
                        if self._operator(msg) or not review.document(record):
                            return record
                        break
                else:
                    raise AssetNotFound(asset_id)

        # Only the server-derived token owner is authority. Wire claims and
        # message spec ids are deliberately absent from this decision.
        if not token_verified or not owner_stream_id:
            raise ValueError("asset_unauthorized")

        owner_key = self._stream_session_key(owner_stream_id)
        if owner_key is None:
            raise ValueError("asset_unauthorized")
        records = await self._call("find_assets_by_id", asset_id=asset_id)
        target = self._target_session_key(msg, required=False)
        owner_spec_ids = set(self._session_spec_ids(owner_key))

        if target is not None:
            record = next(
                (candidate for candidate in records if self._record_in_session(candidate, target)),
                None,
            )
            if record is not None and (self._record_in_session(record, owner_key)
                                       or _nullable_text(record.get("spec_id")) in owner_spec_ids):
                return record
            # This is a candidate only. _require_record rechecks the actual
            # thread, caller generation and revision before granting access.
            if (record and record.get("origin_thread_id") and "expected_revision" in msg
                    and msg.get("type") in _HANDLER_READS | _HANDLER_WRITES):
                return record
        else:
            # Without a target the caller's own row wins before the shared-spec fallback.
            for record in records:
                if self._record_in_session(record, owner_key):
                    return record
            authorized = [record for record in records if _nullable_text(record.get("spec_id")) in owner_spec_ids]
            if len(authorized) > 1:
                raise ValueError("asset_spec_ambiguous")
            if authorized:
                return authorized[0]

        if allow_front_desk_catalog and asset_id == "dashboard-catalog":
            catalogs = [record for record in records if record.get("spec_id") == self._catalog_spec_id
                        and record.get("content_type") == "dashboard-catalog"]
            if len(catalogs) == 1:
                catalog = catalogs[0]
                # The CLI supplies the caller's seat when no target is requested.
                if target is None or target == owner_key or self._record_in_session(catalog, target):
                    await self._catalog_front_desk(msg)
                    return catalog
        raise ValueError("asset_unauthorized")

    @staticmethod
    def _stream_session_key(stream_id: str) -> dict | None:
        host, separator, session_name = stream_id.partition(":")
        if not separator or not host or not session_name:
            return None
        return {"host": host, "session_name": session_name, "stream_id": stream_id}

    def _target_session_key(self, msg: dict, *, required: bool) -> dict | None:
        stream_id = _nullable_text(msg.get("stream_id"))
        host = _nullable_text(msg.get("host"))
        session_name = _nullable_text(msg.get("session_name"))
        if stream_id:
            target = self._stream_session_key(stream_id)
            if target is None:
                raise InvalidAsset("stream_id must be host:session_name")
            if (host and host != target["host"]) or (
                session_name and session_name != target["session_name"]
            ):
                raise InvalidAsset("stream_id conflicts with host/session_name")
            return target
        if host or session_name:
            if not host or not session_name:
                raise InvalidAsset("host and session_name are both required")
            return {"host": host, "session_name": session_name,
                    "stream_id": f"{host}:{session_name}"}
        if required:
            raise InvalidAsset("stream_id (or host + session_name) is required")
        return None

    @staticmethod
    def _record_in_session(record: dict, session_key: dict) -> bool:
        return (
            record.get("host") == session_key["host"]
            and record.get("session_name") == session_key["session_name"]
        )

    def _resolve(self, msg: dict) -> tuple[str, str]:
        # Reject aliases before any lookup/write can observe a different key
        # from the store. Check raw selectors before the wire helpers strip them.
        for field in ("stream_id", "from_stream_id", "host", "session_name", "spec_id", "asset_id", "asset_id_arg"):
            value = msg.get(field)
            if value is not None and value != normalize_asset_identity(value):
                raise InvalidAsset(f"{field} must be canonical")
        sid = msg.get("stream_id") or msg.get("from_stream_id")
        if sid:
            host, _, name = sid.partition(":")
        else:
            host, name = msg.get("host") or "", msg.get("session_name") or ""
        if not host or not name:
            raise InvalidAsset("stream_id (or host + session_name) is required")
        if host != normalize_asset_identity(host) or name != normalize_asset_identity(name):
            raise InvalidAsset("host and session_name must be canonical")
        return host, name

    def _session_key_from_msg(self, msg: dict) -> dict | None:
        try:
            host, name = self._resolve(msg)
        except InvalidAsset:
            return None
        return {"host": host, "session_name": name, "stream_id": f"{host}:{name}"}


    def _session_spec_ids(self, session_key: dict | None) -> list[str]:
        """Source the session's spec ids from the v2 sessions store (raw TEXT
        `spec_ids`/`spec_id`, as the store serves them)."""
        if self._sessions is None or not session_key:
            return []
        row = self._sessions.get(session_key["stream_id"])
        if not isinstance(row, dict):
            return []
        return _normalize_spec_ids(row.get("spec_ids"), row.get("spec_id"))

    @staticmethod
    def _record_key(record: dict) -> dict:
        return {"host": record["host"], "session_name": record["session_name"], "stream_id": record["stream_id"]}

    @staticmethod
    def _author(msg: dict, record: dict) -> str:
        return (_nullable_text(msg.get("from_stream_id")) or _nullable_text(msg.get("author"))
                or _nullable_text(msg.get("resolved_by")) or "operator")

    async def _broadcast_update(self, record: dict) -> None:
        if self._broadcast is not None:
            await self._broadcast({"type": "asset.update",
                                   "session_key": self._record_key(record), **asset_metadata(record)})

    async def _broadcast_removed(self, record: dict) -> None:
        if self._broadcast is not None:
            await self._broadcast({"type": "asset.removed", "session_key": self._record_key(record),
                                   "asset_id": record["asset_id"], "spec_id": record.get("spec_id")})

    async def _deliver_review_tell(self, record: dict, *, approved: bool, unresolved: int = 0) -> dict | None:
        """v1 sent the producer a peer tell on approve / changes-requested. v2
        routes it through the one injection path, best-effort (a closed/remote
        producer is not an error)."""
        if self._comms is None:
            return None
        target = str(record.get("stream_id") or "")
        if not target:
            return None
        if approved:
            text = f"[asset.review] approved: {record.get('title') or record.get('asset_id')}"
        else:
            text = (f"[asset.review] changes requested ({unresolved} unresolved): "
                    f"{record.get('title') or record.get('asset_id')}")
        try:
            reply = await self._comms.tell({
                "tell_id": f"asset-review-{record['asset_id']}-{record.get('updated_at')}",
                "stream_id": target, "message": text,
                "_notice_source": {"detail": "asset_review", "asset_id": record["asset_id"]},
            })
            return {"delivered": True, "to_stream_id": target, "tell_type": reply.get("type")}
        except Exception as exc:  # noqa: BLE001 - review status already persisted + broadcast
            log.info("asset review tell failed asset=%s: %s", record.get("asset_id"), exc)
            return {"delivered": False, "to_stream_id": target, "error": str(exc)}

    @staticmethod
    def _error(request_id: str, error_code: str, **extra: Any) -> dict:
        return {"type": "asset.error", "request_id": request_id,
                "error_code": error_code, "error": error_code, **extra}


_LIST_ID_PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
LIST_WINDOW_MAX = 400


def _list_window(msg: dict, limit: int | None) -> dict | None:
    """The bounded report window requested by asset_id_prefix/producer/sort,
    or None for the unchanged default list."""
    id_prefix = msg.get("asset_id_prefix")
    producer = msg.get("producer")
    sort = msg.get("sort")
    if id_prefix is None and producer is None and sort is None:
        return None
    if id_prefix is not None and (
        not isinstance(id_prefix, str) or not _LIST_ID_PREFIX_RE.fullmatch(id_prefix)
    ):
        raise InvalidAsset("asset_id_prefix must match [a-z0-9][a-z0-9._-]{0,63}")
    if producer is not None and (not isinstance(producer, str) or not producer or len(producer) > 256):
        raise InvalidAsset("producer must be a non-empty string")
    if sort != "asset_id_desc":
        raise InvalidAsset("sort must be 'asset_id_desc' (required with asset_id_prefix/producer)")
    if limit is None or not 1 <= limit <= LIST_WINDOW_MAX:
        raise InvalidAsset(f"limit 1-{LIST_WINDOW_MAX} is required with asset_id_prefix/producer/sort")
    return {"limit": limit, "asset_id_prefix": id_prefix, "producer": producer}


def _publish_type(msg: dict) -> str:
    return str(msg.get("content_type") or msg.get("type_hint") or "")


def _asset_id(msg: dict) -> str:
    return str(msg.get("asset_id") or msg.get("asset_id_arg") or "").strip()


def _normalize_spec_ids(spec_ids: object = None, spec_id: object = None) -> list[str]:
    """Lifted verbatim from v1 `_normalize_spec_ids`: accepts a JSON-encoded
    list, a comma-separated string, or a sequence, plus an optional scalar
    `spec_id`; returns a de-duplicated, order-preserving list of non-empty ids."""
    values: list[object] = []
    if isinstance(spec_ids, str):
        try:
            decoded = json.loads(spec_ids)
            values.extend(decoded if isinstance(decoded, list) else [spec_ids])
        except Exception:
            values.extend(part.strip() for part in spec_ids.split(","))
    elif isinstance(spec_ids, (list, tuple, set)):
        values.extend(spec_ids)
    if spec_id:
        values.insert(0, spec_id)
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return normalized
