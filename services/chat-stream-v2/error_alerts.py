"""Typed error facts delivered through the existing notice outbox.

One coordinator runs inside the existing five-second outbox pass. No content,
second delivery queue, independent retry loop, or client-controlled destination.
"""

from __future__ import annotations
import asyncio
import base64
from contextlib import asynccontextmanager
import re
import uuid
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from jsonschema import Draft202012Validator, FormatChecker
from error_adapters import ErrorFact
from outbound_notices import NoticeDecision
from store_routing import _insert_outbound_notice_conn
from store_voice_operations import iso

log = logging.getLogger("chat_streamd_v2.error_alerts")
SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "docs/contracts/error-alerts-v1.schema.json"
    ).read_text()
)
VALIDATORS = {
    verb: Draft202012Validator(
        {**shape, "$defs": SCHEMA["$defs"]}, format_checker=FormatChecker()
    )
    for verb, shape in SCHEMA["requests"].items()
}
INTENT_VALIDATOR = Draft202012Validator(
    SCHEMA["$defs"]["voice_operation"], format_checker=FormatChecker()
)
MANDATE_VALIDATOR = Draft202012Validator(
    SCHEMA["$defs"]["send_mandate"], format_checker=FormatChecker()
)
EXPECTED_CODES = {
    "no_speech",
    "too_long",
    "unsupported",
    "permission_declined",
    "operation_cancelled",
}
#: Fixed delivery policy; excess immediates fold into the digest by rate limit.
POLICY = {"effective_delivery_mode": "immediate"}
VOICE = "voice_operation.v1"
WORK_LANE = "work_lane.v1"
OPERATOR_NOTIFICATION = "operator_notification.v1"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
LANE_DIGEST = {"effective_delivery_mode": "digest"}


def _delivery_policy(family: str | None, episode_id: str | None) -> dict:
    """Work-lane FLAGs ride the Work update digest; a lost lead alerts the FD directly.

    Episode ids are ``<lane_id>:<kind>:<sequence>``. The immediate path keeps the
    existing storm guard, which still holds a repeat or a burst."""
    if family != WORK_LANE:
        return POLICY
    return POLICY if str(episode_id or "").split(":")[-2:-1] == ["lead_lost"] else LANE_DIGEST
_PRINCIPAL = re.compile(r"(daemon|system):[A-Za-z0-9._:@-]{1,160}")
DELIVERY_FIELDS = (
    "state", "notice_id", "tell_id", "recipient_stream_id", "recipient_generation",
    "proof_at", "folded_into_notice_id", "predecessor_notice_id", "next_action",
)


def metadata(row):
    value = row.get("metadata") or "{}"
    return json.loads(value) if isinstance(value, str) else value


def epoch(value):
    return (
        datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        if value
        else None
    )


def send_committed(result):
    """A send reply that proves the message was accepted for the origin."""
    return bool(
        result.get("action_committed")
        or result.get("submission_confirmed")
        or result.get("delivery") in ("landed", "persisted", "accepted")
    )


def _server_request_ids(data):
    return data.get("server_send_request_ids") or (
        [data["server_send_request_id"]] if data.get("server_send_request_id") else []
    )


def fingerprint(ctx):
    return hashlib.sha256(
        "\0".join((ctx["principal"], ctx["family"], ctx.get("stage") or "", ctx["code"])).encode()
    ).hexdigest()


def evaluate_implicit(operation, now):
    """Installed-client operations: only failures the daemon actually observed."""
    d = operation["data"]
    if operation["operation_kind"] == "implicit_send":
        if d.get("send_proved"):
            return "recovered", "recovered", "send"
        if d.get("send_committed"):
            if now >= epoch(d["send_committed"]) + 60:
                return "unknown", "send_unconfirmed", "send"
            return "unknown", None, "send"
        if d.get("send_failed") and now >= epoch(d["send_failed"]) + 60:
            return "active", "send_transport_failed", "send"
        return "unknown", None, "send"
    if d.get("transcribe_result"):
        return "recovered", "recovered", "transcribe"
    if d.get("transcribe_failed_code") in EXPECTED_CODES:
        return "cancelled", d["transcribe_failed_code"], "transcribe"
    if d.get("transcribe_failed"):
        if now >= epoch(d["transcribe_failed"]) + 60:
            return "active", "transcribe_failed", "transcribe"
        return "unknown", None, "transcribe"
    if d.get("transcribe_started") and now >= epoch(d["transcribe_started"]) + 150:
        return "unknown", "transcribe_milestone_missing", "transcribe"
    return "unknown", None, "transcribe"


def evaluate_mandate(d, now):
    """Server-owned units (send mandate); None defers to the evidence rules."""
    state = d.get("state")
    if state == "failed":
        code = d.get("server_finish_failed_code")
        if code in EXPECTED_CODES:
            return "cancelled", code, "transcribe"
        stage = "transcribe" if code in ("transcribe_unavailable", "transcribe_failed", "too_long") else "send"
        return "active", "server_finish_failed", stage
    if state == "cancelled":
        return "cancelled", "operation_cancelled", "send"
    if state in ("pending", "running"):
        if d.get("ready_at"):
            if (not d.get("transcribe_started") and not d.get("send_attempted")
                    and now >= epoch(d["ready_at"]) + 60):
                return "unknown", "server_finish_stalled", "upload"
        elif now >= epoch(d["server_mandate_at"]) + 600:
            return "unknown", "server_finish_stalled", "upload"
    if state == "submitting" and not d.get("send_committed"):
        if now >= epoch(d["send_attempted"]) + 60:
            return "unknown", "send_unconfirmed", "send"
        return "unknown", None, "send"
    return None


def evaluate(operation, now):
    """Project evidence, never turn a missing milestone into definite failure."""
    if operation["operation_kind"].startswith("implicit_"):
        return evaluate_implicit(operation, now)
    d = operation["data"]
    e = d.get("client_event") or {}
    condition = "unknown"
    code = None
    stage = "upload"
    if d.get("send_proved"):
        return "recovered", "recovered", "send"
    if d.get("send_committed"):
        return (
            ("unknown", "send_unconfirmed", "send")
            if now >= epoch(d["send_committed"]) + 60
            else ("unknown", None, "send")
        )
    if d.get("server_mandate"):
        projected = evaluate_mandate(d, now)
        if projected is not None:
            return projected
    if e.get("outcome") == "cancelled" or e.get("code") in EXPECTED_CODES:
        return (
            "cancelled",
            e.get("code", "operation_cancelled"),
            e.get("stage", "upload"),
        )
    if e.get("outcome") == "recovered":
        return "recovered", "recovered", e.get("stage", "upload")
    if e.get("code") == "report_gap":
        return "unknown", "report_gap", e.get("stage", "upload")
    if d.get("report_gap_count") and not e and not d.get("upload_committed"):
        return "unknown", "report_gap", "upload"
    if e.get("outcome") in ("failed", "unconfirmed"):
        if now < epoch(e["at"]) + 60:
            return "unknown", None, e["stage"]
        return (
            (
                "active"
                if e["outcome"] == "failed" and e.get("retry_state") != "pending"
                else "unknown"
            ),
            e["code"],
            e["stage"],
        )
    # An authenticated resumable upload can legitimately wait offline between
    # stages indefinitely. Only absence is suppressed; explicit evidence above
    # and actual ASR failures/hangs below retain their established precedence.
    offline_gap = (d.get("upload_protocol") == 2 and
                   not d.get("server_send_request_id") and
                   not d.get("server_send_request_ids"))
    if d.get("transcribe_result") and now >= epoch(d["transcribe_result"]) + 60:
        return "unknown", None if offline_gap else "send_unconfirmed", "send"
    if d.get("transcribe_failed_code") in EXPECTED_CODES:
        return "cancelled", d["transcribe_failed_code"], "transcribe"
    if d.get("transcribe_failed") and now >= epoch(d["transcribe_failed"]) + 60:
        return "active", "transcribe_failed", "transcribe"
    if (
        d.get("transcribe_started")
        and not d.get("transcribe_result")
        and not d.get("transcribe_failed")
        and now >= epoch(d["transcribe_started"]) + 150
    ):
        return "unknown", "transcribe_milestone_missing", "transcribe"
    if (
        d.get("upload_committed")
        and not offline_gap
        and not d.get("transcribe_started")
        and now >= epoch(d["upload_committed"]) + 60
    ):
        return "unknown", "upload_milestone_missing", "upload"
    return condition, code, stage


class ErrorAlerts:
    def __init__(self, server, queue):
        self.server = server
        self.store = server.store
        self.notify = server.notify
        self.queue = queue
        self._facts_lock = asyncio.Lock()
        self.cutover_at = None
        self.finisher = None  # OutboundFinisher, composed by Server.configure_error_alerts
        queue.error_alerts = self
        queue.register_kind(
            "error_alert", guard=self.guard, lock_factory=self.delivery_lock
        )

    def mode(self):
        value = os.environ.get("PENTACLE_ERROR_ALERTS_MODE", "off").lower()
        return value if value in ("off", "record-only", "on") else "off"

    @property
    def composite(self):
        return self.server.assistant_composite

    async def start(self):
        self.cutover_at = await self.notify._db.call("error_cutover")

    async def emit(self, fact, *, principal=None, source_notification_id=None):
        """Record one typed fact from error_adapters; delivery follows reconcile."""
        principal = principal or "daemon:" + str(self.server.local_host)
        if not isinstance(fact, ErrorFact) or not (
            isinstance(principal, str) and _PRINCIPAL.fullmatch(principal)
        ) or fact.family == VOICE:
            raise ValueError("invalid_error_fact")
        key = ":".join((fact.family, principal, fact.episode_id))
        nid = str(uuid.uuid5(uuid.NAMESPACE_URL, "error-alert:" + key))
        async with self._facts_lock:
            prior = await self.notify._db.call("error_get", nid)
            ctx = prior and prior["error_context"]
            if fact.code == "ingest_identity_blocked" and prior:
                return nid  # Historical incident: first durable fact wins, including after acknowledgement.
            if fact.family == WORK_LANE:
                # Lane-owned clears are silent; retain the durable opening fact.
                # Replayed two-step sink calls return the canonical ref unchanged.
                if prior or fact.condition != "active":
                    return nid if prior else None
            if not ctx and fact.condition in ("recovered", "cancelled"):
                return None
            if ctx and ctx["condition"] in ("recovered", "cancelled"):
                # A closed episode never reopens; a recurrence is a new episode_id.
                log.warning(
                    "subsystem=error_alerts family=%s action=episode_closed", fact.family
                )
                return nid
            context = {
                "version": 1,
                "family": fact.family,
                "principal": principal,
                "episode_id": fact.episode_id,
                "operation_revision": (ctx["operation_revision"] if ctx else 0) + 1,
                "condition": fact.condition,
                "code": fact.code,
                "stage": fact.stage,
                "cutover_at": self.cutover_at,
            }
            if source_notification_id is not None:
                context["source_notification_id"] = str(source_notification_id)
            row = await self.notify._db.call(
                "error_upsert",
                error_key=key,
                context=context,
                title="Work update" if fact.family == WORK_LANE else "Error alert needs review",
                now=iso(),
            )
        return row["notification_id"]

    async def _current(self, ctx, now):
        """Fresh condition/code immediately before enqueue or submission."""
        if ctx["family"] == WORK_LANE and ctx["code"] == "lane_status_behind":
            from work_item_tracking import active
            if await self.store.submit(active):
                return "cancelled", ctx["code"]
        if ctx["family"] == VOICE:
            operation = await self.store.voice_get(ctx["principal"], ctx["operation_id"])
            condition, code, _ = evaluate(operation, now)
            return condition, code
        key = ":".join((ctx["family"], ctx["principal"], ctx["episode_id"]))
        fact = await self.notify._db.call(
            "error_get", str(uuid.uuid5(uuid.NAMESPACE_URL, "error-alert:" + key))
        )
        current = fact["error_context"] if fact else ctx
        return current["condition"], current["code"]

    async def principal(self, msg):
        a = msg.get("_auth_context") or {}
        cid = a.get("credential_id")
        if (
            a.get("operator_authenticated") is not True
            or a.get("transport") != "v2"
            or not cid
            or a.get("operator_authority_source") == "stream_token"
            or a.get("token_verified")
            or any(
                a.get(k)
                for k in ("scoped_principal", "dot_principal", "service_authenticated")
            )
        ):
            raise ValueError("operator_required")
        try:
            r = (
                await asyncio.to_thread(self.server.operator_credential_registry.load)
            ).credentials.get(cid)
        except Exception:
            raise ValueError("credential_revoked") from None
        if not r or r.get("revoked_at") or r.get("scope"):
            raise ValueError("credential_revoked")
        return "operator:" + cid

    async def request(self, msg):
        verb = msg.get("type")
        rid = msg.get("request_id", "")
        wire = {k: v for k, v in msg.items() if not k.startswith("_")}
        try:
            principal = await self.principal(msg)
            if list(VALIDATORS[verb].iter_errors(wire)):
                raise ValueError("invalid_request")
            if verb == "error.report":
                if len(json.dumps(wire, separators=(",", ":")).encode()) > 4096:
                    raise ValueError("invalid_request")
                if msg.get("dropped_count") and msg["code"] != "report_gap":
                    raise ValueError("invalid_request")
                code = msg["code"]
                outcome = msg["outcome"]
                stage = msg["stage"]
                if code in ("upload_milestone_missing", "transcribe_milestone_missing"):
                    raise ValueError("invalid_request")
                if code.startswith(
                    ("upload_", "transcribe_", "send_")
                ) and not code.startswith(stage + "_"):
                    raise ValueError("invalid_request")
                if code == "recovered" and outcome != "recovered":
                    raise ValueError("invalid_request")
                if code in EXPECTED_CODES and outcome != "cancelled":
                    raise ValueError("invalid_request")
                if code == "report_gap" and outcome != "unconfirmed":
                    raise ValueError("invalid_request")
                async with self._facts_lock:
                    result = await self.store.voice_report(principal, msg)
            elif self.finisher is None:
                raise ValueError("unavailable")
            elif verb == "outbound.commit":
                intent = msg["voice_operation"]
                self.finisher.validate(intent, msg["send_mandate"])
                await self.store.voice_register(principal, intent)
                await self.finisher.register(principal, intent, msg["send_mandate"])
                result = {"operation_id": intent["operation_id"], "server_send": True}
            elif verb == "outbound.cancel":
                result = {"operation_id": msg["operation_id"],
                          "state": await self.finisher.cancel(principal, msg["operation_id"])}
            elif verb == "outbound.get":
                result = await self.finisher.get(principal, msg["operation_id"])
            else:
                raise ValueError("invalid_request")
            return {"type": verb + ".ok", "request_id": rid, **result}
        except ValueError as exc:
            code = str(exc)
            if code not in SCHEMA["$defs"]["error"]["properties"]["error_code"]["enum"]:
                code = "invalid_request"
            result = {"type": verb + ".error", "request_id": rid, "error_code": code}
            if code == "rate_limited":
                result["retry_after"] = 60
            return result
        except Exception:
            # Never echo exception strings or caller fields through this surface.
            log.warning(
                "subsystem=error_alerts bug_ref=error_alerts_v1 action=persistence_failed"
            )
            return {
                "type": verb + ".error",
                "request_id": rid,
                "error_code": "persistence_failed",
            }

    async def register_upload(self, msg):
        principal = await self.principal(msg)
        intent = msg["voice_operation"]
        if list(INTENT_VALIDATOR.iter_errors(intent)):
            raise ValueError("invalid_request")
        if msg.get("protocol") == 2:
            upload_id = msg.get("upload_id")
            if (not isinstance(upload_id, str) or not re.fullmatch(
                    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", upload_id)):
                raise ValueError("invalid_request")
            await self.store.voice_register(
                principal, intent, upload_request_id=upload_id, upload_protocol=2
            )
        else:
            await self.store.voice_register(
                principal, intent, upload_request_id=msg["request_id"]
            )
        return principal, intent["operation_id"]

    def validate_mandate(self, intent, mandate, upload_audio):
        """Protocol-2 init carrier: schema + semantics before anything is stored."""
        if self.finisher is None or list(MANDATE_VALIDATOR.iter_errors(mandate)):
            raise ValueError("invalid_request")
        self.finisher.validate(intent, mandate, upload_audio=upload_audio)

    async def _implicit(self, msg, kind, origin, generation, *parts):
        """Register an installed-client voice operation, or None. Never blocks."""
        try:
            principal = await self.principal(msg)
        except ValueError:
            return None  # agents, scoped and anonymous callers are never voice
        oid = str(uuid.uuid5(uuid.NAMESPACE_URL, "\0".join((principal, kind, *parts))))
        if not await self._quiet(
            self.store.voice_register_implicit(principal, oid, kind, origin, generation)
        ):
            return None
        return principal, oid

    async def _quiet(self, coro):
        # Alert bookkeeping never changes or blocks the ordinary verb.
        try:
            await coro
            return True
        except Exception:
            log.warning("subsystem=error_alerts bug_ref=error_alerts_v1 action=implicit_record_failed")
            return False

    async def _transcribe_implicit(self, msg, handler):
        mime = msg.get("mime")
        rid = str(msg.get("request_id") or "")
        found = (
            isinstance(mime, str) and mime.startswith("audio/") and rid
            and await self._implicit(msg, "implicit_transcribe", "", "", "transcribe", rid)
        )
        if not found:
            return await handler(msg)
        principal, oid = found
        m = self.store.voice_milestone
        await self._quiet(m(principal, oid, "transcribe_started", request_id=rid))
        try:
            result = await handler(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", "transcribe_failed")
            code = "unsupported" if code == "mime_unsupported" else code
            code = code if code in EXPECTED_CODES else "transcribe_failed"
            await self._quiet(m(principal, oid, "transcribe_failed", code=code))
            raise
        await self._quiet(m(principal, oid, "transcribe_result"))
        return result

    async def _implicit_send_register(self, msg, target, rid):
        # Operator check first; every lookup is best-effort bookkeeping.
        try:
            principal = await self.principal(msg)
        except ValueError:
            return None
        try:
            host, _, name = target.partition(":")
            session = await self.store.fetch_session(host, name) if name else None
        except Exception:
            log.warning("subsystem=error_alerts bug_ref=error_alerts_v1 action=implicit_record_failed")
            return None
        key = (principal, "implicit_send", "send", target, str(msg.get("msg_id") or rid))
        oid = str(uuid.uuid5(uuid.NAMESPACE_URL, "\0".join(key)))
        generation = str((session or {}).get("session_generation") or "")
        if not await self._quiet(self.store.voice_register_implicit(
            principal, oid, "implicit_send", target, generation)):
            return None
        return principal, oid

    async def _send_implicit(self, msg, handler):
        rid = str(msg.get("request_id") or "")
        target = str(msg.get("stream_id") or msg.get("to_stream_id") or "") or str(
            msg.get("host") or self.server.local_host
        ) + ":" + str(msg.get("session_name") or "")
        found = None
        if isinstance((msg.get("meta") or {}).get("voice"), dict) and rid:
            found = await self._implicit_send_register(msg, target, rid)
        if not found:
            return await handler(msg)
        principal, oid = found
        m = self.store.voice_milestone
        bound = await self._quiet(self.store.voice_bind_send(principal, oid, rid))
        try:
            result = await handler(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            if bound:
                await self._quiet(m(principal, oid, "send_failed", request_id=rid))
            raise
        if bound:
            await self._quiet(m(principal, oid, "send_committed" if send_committed(result) else "send_failed", request_id=rid))
            if result.get("submission_confirmed") is True:
                await self._quiet(m(principal, oid, "send_proved", request_id=rid))
        return result

    async def transcribe(self, msg, handler):
        if "voice_operation" not in msg:
            return await self._transcribe_implicit(msg, handler)
        principal = await self.principal(msg)
        intent = msg["voice_operation"]
        if list(INTENT_VALIDATOR.iter_errors(intent)):
            raise ValueError("invalid_request")
        op = await self.store.voice_get(principal, intent["operation_id"])
        if op is None:
            raise ValueError("operation_forbidden")
        fields = ("origin_stream_id", "origin_generation", "operation_kind")
        if op["data"].get("upload_protocol") == 2:
            fields += ("client_build",)
        for key in fields:
            if op[key] != intent[key]:
                raise ValueError("origin_mismatch")
        await self.store.voice_milestone(
            principal,
            intent["operation_id"],
            "transcribe_started",
            blob_sha=msg.get("blob_sha"),
            request_id=msg["request_id"],
        )
        try:
            result = await handler(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", "transcribe_failed")
            if code == "mime_unsupported":
                code = "unsupported"
            code = code if code in EXPECTED_CODES else "transcribe_failed"
            await self.store.voice_milestone(
                principal, intent["operation_id"], "transcribe_failed", code=code
            )
            raise
        await self.store.voice_milestone(
            principal, intent["operation_id"], "transcribe_result"
        )
        return result

    async def send(self, msg, handler):
        oid = msg.get("operation_id")
        if not oid:
            return await self._send_implicit(msg, handler)
        principal = await self.principal(msg)
        op = await self.store.voice_get(principal, oid)
        target = str(msg.get("stream_id") or msg.get("to_stream_id") or "") or str(
            msg.get("host") or self.server.local_host
        ) + ":" + str(msg.get("session_name") or "")
        if not op or target != op["origin_stream_id"]:
            raise ValueError("operation_forbidden")
        voice_answers = (msg.get("meta") or {}).get("voice_answers")
        if voice_answers and voice_answers.get("recording_id") != oid:
            raise ValueError("operation_forbidden")
        await self.store.voice_bind_send(principal, oid, msg["request_id"])
        result = await handler(
            {**msg, "_voice_operation_generation": op["origin_generation"]}
        )
        if send_committed(result):
            await self.store.voice_milestone(
                principal, oid, "send_committed", request_id=msg["request_id"]
            )
        if result.get("submission_confirmed") is True:
            await self.store.voice_milestone(
                principal, oid, "send_proved", request_id=msg["request_id"]
            )
        return result

    async def _error_rows(self):
        """Read supported typed facts on Notify's existing serialized worker.

        error_upsert supplies both error_key and error_context. Reusing its
        existing partial index avoids examining unrelated notification history.
        The small call-only adapter is retained for existing isolated fixtures.
        """
        db = self.notify._db
        if not hasattr(db, "_run"):
            return await db.call("error_rows")
        from _shared.notifications_store import NotificationStoreError
        store = db._store
        if store is None:
            raise NotificationStoreError("notification store not started")
        def read():
            with store._lock:
                store._require_open()
                rows = store._conn.execute(
                    "SELECT * FROM notifications INDEXED BY notifications_error_key "
                    "WHERE error_key IS NOT NULL AND error_context IS NOT NULL ORDER BY rowid"
                ).fetchall()
                return [store._error_row(row) for row in rows]
        return await db._run(read)

    async def notice_rows(self, *, notice_ids=None, notification_ids=(), pending=False,
                          predecessor_ids=(), dependencies=True, snapshot=False, writer=False):
        """Indexed notice/proof inputs plus their explicit dependency closure.

        No-argument inventory remains for existing inspection consumers. Every
        reconciliation caller supplies selectors, including an empty ID list.
        Fresh reads after writes avoid a stale pass-local cache: each is its
        own feature-reader job, issued once the writes before it are awaited,
        so it sees their commits. A reader error fails the pass like any read.
        ``writer=True`` keeps a read on the writer: the rebind reads under the
        binding lock, which must agree with that lock.
        """
        def read(conn):
            select = ("SELECT n.*,t.reply AS proof_envelope FROM v2_outbound_notices n "
                      "LEFT JOIN v2_tell_deliveries t ON t.tell_id=n.tell_id ")
            rows, attempted = {}, set()
            def query(where, values=()):
                for row in conn.execute(select + where, values):
                    rows[row["notice_id"]] = dict(row)
            def by_ids(ids):
                ids = list(dict.fromkeys(ids))
                for start in range(0, len(ids), 400):
                    chunk = ids[start:start + 400]
                    if chunk:
                        query("WHERE n.notice_id IN (" + ",".join("?" for _ in chunk) + ")", chunk)
                    attempted.update(chunk)
            if notice_ids is None and not notification_ids and not pending and not predecessor_ids:
                query("ORDER BY n.rowid")
            else:
                by_ids(notice_ids or ())
                for nid in dict.fromkeys(notification_ids):
                    query("WHERE json_extract(n.metadata,'$.notification_id')=? ORDER BY n.rowid", (nid,))
                if pending:
                    query("WHERE json_extract(n.metadata,'$.error_alert_v1')=1 "
                          "AND n.terminal_at IS NULL AND n.delivered_at IS NULL ORDER BY n.rowid")
                for nid in dict.fromkeys(predecessor_ids):
                    query("WHERE json_extract(n.metadata,'$.predecessor_notice_id')=? "
                          "AND json_extract(n.metadata,'$.awareness')=1 ORDER BY n.rowid", (nid,))
            if dependencies:
                expanded = set()
                while True:
                    wanted = set()
                    for nid, row in list(rows.items()):
                        if nid in expanded:
                            continue
                        expanded.add(nid)
                        meta = metadata(row)
                        wanted.update(value for value in (meta.get("folded_into_notice_id"),
                                                          meta.get("predecessor_notice_id")) if value)
                        wanted.update(meta.get("member_notice_ids") or ())
                    wanted.difference_update(rows)
                    wanted.difference_update(attempted)
                    if not wanted:
                        break
                    by_ids(wanted)
            return list(rows.values())
        if snapshot:
            read.__qualname__ = "ErrorAlerts.advisory_snapshot"
            return await self.store.read(read)
        if writer:
            read.__qualname__ = "ErrorAlerts.notice_rows_binding_lock"
            return await self.store.submit(read)
        return await self.store.read_feature(read)

    async def reconcile(self, now=None):
        now = time.time() if now is None else now
        if self.finisher is not None:
            try:
                await self.finisher.reconcile_pass(now)
            except Exception:
                log.warning("subsystem=error_alerts bug_ref=outbound_commit_v1 action=finisher_pass_failed")
        snapshot = await self._notice_snapshot()
        # No new records are backfilled from old native outbox/legacy rows.
        for operation in await self.store.voice_list():
            operation = await self._reconcile_send(operation)
            condition, code, stage = evaluate(operation, now)
            key = operation["principal"] + ":" + operation["operation_id"]
            nid = str(
                __import__("uuid").uuid5(
                    __import__("uuid").NAMESPACE_URL, "error-alert:" + key
                )
            )
            prior = await self.notify._db.call("error_get", nid)
            if code is None or (not prior and condition in ("recovered", "cancelled")):
                continue
            context = {
                "version": 1,
                "family": "voice_operation.v1",
                "principal": operation["principal"],
                "operation_id": operation["operation_id"],
                "origin_stream_id": operation["origin_stream_id"],
                "origin_generation": operation["origin_generation"],
                "operation_revision": operation["revision"],
                "condition": condition,
                "code": code,
                "stage": stage,
                "cutover_at": self.cutover_at,
            }
            # Timer projection can change without a new producer revision. Keep
            # condition/code authoritative but never fabricate operation progress.
            if (
                prior
                and prior["error_context"]["operation_revision"]
                == operation["revision"]
            ):
                row = prior
            else:
                row = await self.notify._db.call(
                    "error_upsert",
                    error_key=key,
                    context=context,
                    title="Voice operation needs review",
                    now=iso(now),
                )
            # The watermark only rises, so a read showing it at the revision is final.
            if operation["projected_revision"] < operation["revision"]:
                await self.store.voice_projected(
                    operation["principal"], operation["operation_id"], operation["revision"]
                )
            await self._reconcile_fact(row, now, snapshot)
        for row in await self._error_rows():
            if row["error_context"]["family"] != VOICE:
                await self._reconcile_fact(row, now, snapshot)
        await self._rebind_pending(now)
        await self._prune(now)

    async def _notice_snapshot(self):
        """One notice read for the whole pass, in the shape _prune uses.

        Returns (rows by notice id, notice ids by notification id, notification
        ids covered, notice ids covered). Each row's metadata is decoded once
        here, so a fact visits only its own rows. A fact reads the snapshot
        only to find it has nothing to do; before any write that depends on
        its notices it reads its own rows fresh.
        """
        facts = await self._error_rows()
        nids = list(dict.fromkeys(fact["notification_id"] for fact in facts))
        notice_ids = list(dict.fromkeys(nid for fact in facts
                                        for nid in (fact.get("error_context") or {}).get("notice_ids", ())))
        rows = {r["notice_id"]: r for r in await self.notice_rows(
            notice_ids=notice_ids, notification_ids=nids, snapshot=True)}
        by_fact = {}
        for notice_id, notice in rows.items():
            owner = metadata(notice).get("notification_id")
            if owner:
                by_fact.setdefault(owner, []).append(notice_id)
        return rows, by_fact, set(nids), set(notice_ids)

    async def _reconcile_send(self, operation):
        data = operation["data"]
        if data.get("send_proved") or not _server_request_ids(data):
            return operation
        await self.send_receipts(operation)
        return await self.store.voice_get(operation["principal"], operation["operation_id"])

    async def send_receipts(self, operation):
        """Record server-bound send receipts as milestones (client-reported ids
        are never consulted); returns proved, committed, not_landed or None."""
        outcome = None
        for request_id in _server_request_ids(operation["data"]):
            receipt = await self.store.reconcile_send_receipt(
                operation["origin_stream_id"],
                request_id,
                original_generation=operation["origin_generation"],
            )
            if not receipt:
                continue
            if receipt.get("state") == "not_landed":
                outcome = outcome or "not_landed"
                continue
            await self.store.voice_milestone(
                operation["principal"],
                operation["operation_id"],
                "send_committed",
                request_id=request_id,
                now=receipt.get("created_at"),
            )
            if receipt.get("submission_confirmed") is True:
                await self.store.voice_milestone(
                    operation["principal"],
                    operation["operation_id"],
                    "send_proved",
                    request_id=request_id,
                    now=receipt.get("created_at"),
                )
                return "proved"
            outcome = "committed"
        return outcome

    async def _reconcile_fact(self, row, now, snapshot=None):
        ctx = row["error_context"]
        nid = row["notification_id"]
        lane = ctx["family"] == WORK_LANE
        policy = _delivery_policy(ctx["family"], ctx.get("episode_id"))
        # The pass snapshot can only show a fact that it has nothing to do.
        # Every write below that depends on these rows first re-reads them,
        # as each fact did before (a fresh call takes no snapshot).
        rows, by_fact, covered_nids, covered_ids = snapshot or ({}, {}, (), ())
        stale = nid in covered_nids and set(ctx.get("notice_ids", ())) <= covered_ids
        if stale:
            notices = rows  # keyed by notice id, as _prune uses it
            own = by_fact.get(nid, ())
        else:
            notices = {r["notice_id"]: r for r in await self.notice_rows(
                notice_ids=ctx.get("notice_ids", ()), notification_ids=(nid,))}
            own = [r["notice_id"] for r in notices.values()
                   if metadata(r).get("notification_id") == nid]
        # A crash can commit enqueue before the cross-store link/watermark.
        # Recover those immutable rows before applying cancellation or policy.
        ids = list(dict.fromkeys([*ctx.get("notice_ids", []), *own]))
        if ids != ctx.get("notice_ids", []):
            if stale:
                return await self._reconcile_fact(row, now)
            await self.notify._db.call(
                "error_patch",
                nid,
                {"notice_ids": ids},
                expected_operation_revision=ctx["operation_revision"],
            )
            ctx = {**ctx, "notice_ids": ids}
        linked = [notices[n] for n in ids if n in notices]
        changed_policy = [
            r
            for r in linked
            if r["kind"] == "front_desk_held"
            and not r["terminal_at"]
            and metadata(r).get("intent_kind") == "initial"
            and not metadata(r).get("awareness")
            and metadata(r).get("policy_mode") != policy["effective_delivery_mode"]
        ]
        if changed_policy:
            if stale:
                return await self._reconcile_fact(row, now)
            await self._suppress_unattempted(changed_policy, "suppressed_policy", now)
            for r in changed_policy:
                r.update(terminal_at=iso(now), terminal_reason="suppressed_policy")
        recovering = ctx["condition"] in ("recovered", "cancelled")
        transport_rows = [
            notices.get(metadata(r).get("folded_into_notice_id"), r) for r in linked
        ]
        # Delivery can still suppress or fold a pending transport at any
        # moment, which can call for a new alert; only a delivered or
        # terminal latest transport is settled enough for the pass read.
        if stale and transport_rows and not (
            transport_rows[-1]["delivered_at"] or transport_rows[-1]["terminal_at"]
        ):
            return await self._reconcile_fact(row, now)
        # Claims and guards consume queue attempts without reaching input.
        # Only the existing pre-input tell record makes submission possible.
        attempted = any(
            r.get("proof_envelope") or r["delivered_at"] for r in transport_rows
        )
        if recovering and not attempted:
            if stale:
                return await self._reconcile_fact(row, now)
            await self._suppress_unattempted(
                linked, "suppressed_" + ctx["condition"], now
            )
            await self.notify._db.call(
                "error_patch",
                nid,
                {
                    "disposition": "suppressed_" + ctx["condition"],
                    "enqueued_notice_revision": ctx["desired_notice_revision"],
                },
            )
            return
        if ctx["code"] == "report_gap":
            return
        if (not lane and self.mode() != "on") or policy["effective_delivery_mode"] == "muted":
            if ctx["desired_notice_revision"] == ctx["enqueued_notice_revision"]:
                await self.notify._db.call(
                    "error_patch", nid,
                    {"disposition": "muted", "muted_revision": ctx["operation_revision"]})
            return
        if ctx.get("disposition") == "muted":
            # Activation gate: a fact muted before the mode turned on stays
            # muted; only a newer emit for its episode delivers. Legacy muted
            # rows without a revision are adopted at their current revision.
            muted = ctx.get("muted_revision")
            if muted is None:
                await self.notify._db.call(
                    "error_patch", nid, {"muted_revision": ctx["operation_revision"]},
                    expected_operation_revision=ctx["operation_revision"])
                return
            if ctx["operation_revision"] <= muted:
                return
        intent = ctx.get("notice_intent")
        desired = ctx["desired_notice_revision"]
        enqueued = ctx["enqueued_notice_revision"]
        latest = linked[-1] if linked else None
        latest_transport = transport_rows[-1] if transport_rows else None
        need_initial = not desired or (
            latest_transport
            and latest_transport["terminal_reason"]
            in ("suppressed_policy", "suppressed_members_changed")
        )
        need_recovery = (
            recovering
            and not lane
            and attempted
            and (not intent or intent.get("kind") != "recovery")
        )
        if desired == enqueued and (need_initial or need_recovery):
            if stale:
                return await self._reconcile_fact(row, now)
            desired += 1
            intent = {
                "kind": "recovery" if need_recovery else "initial",
                "condition": ctx["condition"],
                "code": ctx["code"],
                "stage": ctx["stage"],
                "first_at": row["first_fired_at"],
                "latest_at": row["last_fired_at"],
                "count": row["firing_count"],
                "mode": (
                    "digest" if need_recovery else policy["effective_delivery_mode"]
                ),
                "fingerprint": fingerprint(ctx),
            }
            updated = await self.notify._db.call(
                "error_patch",
                nid,
                {
                    "desired_notice_revision": desired,
                    "notice_intent": intent,
                    "disposition": None,
                },
                expected_operation_revision=ctx["operation_revision"],
            )
            if not updated:
                return
            ctx = {**ctx, "desired_notice_revision": desired, "notice_intent": intent}
        if desired > enqueued:
            composite = self.composite
            if not composite or not composite.enabled:
                return
            if stale:
                return await self._reconcile_fact(row, now)
            async with composite._binding_lock:
                binding = await composite.binding()
                if not binding.get("stream_id") or not binding.get("generation"):
                    return
                async with self._facts_lock:
                    condition, code = await self._current(ctx, now)
                    if (
                        condition in ("recovered", "cancelled")
                        and intent["kind"] != "recovery"
                    ) or code is None:
                        return
                    notice = await self._enqueue(row, ctx, binding, now)
            ids = list(dict.fromkeys([*ctx.get("notice_ids", []), notice["notice_id"]]))
            await self.notify._db.call(
                "error_patch",
                nid,
                {"enqueued_notice_revision": desired, "notice_ids": ids},
                expected_operation_revision=ctx["operation_revision"],
            )

    async def _suppress_unattempted(self, rows, reason, now):
        def op(conn):
            with conn:
                for row in rows:
                    conn.execute(
                        "UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=? WHERE notice_id=? AND delivered_at IS NULL AND terminal_at IS NULL AND NOT EXISTS (SELECT 1 FROM v2_tell_deliveries t WHERE t.tell_id=v2_outbound_notices.tell_id)",
                        (iso(now), reason, row["notice_id"]),
                    )

        await self.store.submit(op)

    def _notice_spec(
        self, row, ctx, binding, now, *, predecessor=None, awareness=False
    ):
        intent = ctx["notice_intent"]
        revision = ctx["desired_notice_revision"]
        nid = row["notification_id"]
        ident = (
            "error-alert:"
            + hashlib.sha256(
                "\0".join(
                    (
                        nid,
                        str(revision),
                        binding["stream_id"],
                        binding["generation"],
                        "awareness" if awareness else "",
                    )
                ).encode()
            ).hexdigest()
        )
        prefix = "Work update" if ctx["family"] == WORK_LANE else (
            "BLOCKER"
            if intent["kind"] == "initial" and not awareness
            else "Error alert update"
        )
        episode = ctx.get("operation_id") or ctx["episode_id"]
        text = (
            f"{prefix} {ctx['family']} {intent['code']} alert={nid} episode={episode} "
            f"condition={intent['condition']} milestone={intent['stage']} first={intent['first_at']} latest={intent['latest_at']} count={intent['count']} "
            + ("prior_submission=unconfirmed " if awareness else "")
            + "Awareness only; no replay or repair requested."
        )
        meta = {
            "error_alert_v1": True,
            "notification_id": nid,
            "principal": ctx["principal"],
            "family": ctx["family"],
            "episode_id": episode,
            "revision": revision,
            "root_generation": binding["generation"],
            "fingerprint": intent["fingerprint"],
            "intent_kind": intent["kind"],
            "policy_mode": intent["mode"],
            "predecessor_notice_id": predecessor,
            "awareness": awareness,
        }
        return dict(
            notice_id=ident,
            tell_id=ident,
            kind="error_alert",
            dedupe_key=ident,
            recipient_stream_id=binding["stream_id"],
            body=text,
            metadata=meta,
            created_at=iso(now),
        )

    async def _enqueue(
        self, row, ctx, binding, now, *, predecessor=None, awareness=False
    ):
        spec = self._notice_spec(
            row, ctx, binding, now, predecessor=predecessor, awareness=awareness
        )
        if ctx["family"] == OPERATOR_NOTIFICATION and ctx.get("source_notification_id"):
            # Name the producer and title from the stored card, never the request.
            card = await self.notify._db.call("get_notification", ctx["source_notification_id"])
            if card is not None:
                intent = ctx["notice_intent"]
                prefix = "BLOCKER" if intent["kind"] == "initial" and not awareness else "Error alert update"
                producer = _CONTROL.sub("", str(card.get("producer") or ""))[:64]
                title = _CONTROL.sub("", str(card.get("title") or ""))[:200]
                spec["body"] = (
                    f"{prefix} {intent['code']} from {producer}: {title} "
                    f"alert={row['notification_id']} card={card['notification_id']} "
                    f"first={intent['first_at']} count={intent['count']}"
                    + (" prior_submission=unconfirmed" if awareness else "")
                    + "; the FD decides, no auto-repair."
                )

        def op(conn):
            with conn:
                existing = conn.execute(
                    "SELECT * FROM v2_outbound_notices WHERE notice_id=?",
                    (spec["notice_id"],),
                ).fetchone()
                if existing:
                    return dict(existing)  # immutable bytes win after recovery/crash
                if ctx["family"] == WORK_LANE and ctx["code"] == "lane_estimate_missing":
                    # Resolve the structured opening; never trust producer text
                    # or treat a pending historical opening as a current defect.
                    opening = conn.execute("SELECT lane_id,cleared_at FROM v2_work_lane_episodes "
                                           "WHERE episode_id=? AND kind='estimate_missing'",
                                           (ctx["episode_id"],)).fetchone()
                    if opening is not None:
                        state = "historical opening; condition cleared" if opening["cleared_at"] else "recorded opening"
                        spec["body"] = (f"Work update lane_estimate_missing lane={opening['lane_id']} "
                                        f"episode={ctx['episode_id']} {state}: remaining estimate missing at opening. "
                                        f"Current members/state: agent-orch work-lane show {opening['lane_id']} --members. "
                                        "Awareness only; FLAG, no admission block.")
                if ctx["family"] == WORK_LANE and ctx["code"] == "lane_status_behind":
                    opening = conn.execute("SELECT lane_id,opened_at,cleared_at,fact_json FROM v2_work_lane_episodes "
                                           "WHERE episode_id=? AND kind='status_behind'", (ctx["episode_id"],)).fetchone()
                    if opening is not None:
                        state = "historical opening; condition cleared" if opening["cleared_at"] else "recorded opening"
                        lane_id = opening["lane_id"]
                        items = ", ".join(json.loads(opening["fact_json"]).get("items", [])[:3])
                        spec["body"] = (f"Work update lane_status_behind lane={lane_id} episode={ctx['episode_id']} "
                                        f"{state} at {opening['opened_at']}: a review had passed or a lead had reported done "
                                        f"over 30 minutes earlier and the Status line had not changed on: {items}. "
                                        f"Current flags: agent-orch work-lane show {lane_id} --members. "
                                        "Ask the lead of each item still flagged for a one-line Status update, or write it if the lead is gone.")
                if ctx["family"] == WORK_LANE and ctx["code"] == "lane_lead_lost":
                    # Name the lost owner and the repair from the stored lane, never producer text.
                    opening = conn.execute(
                        "SELECT e.lane_id,e.cleared_at,l.bound_stream_id,l.bound_generation "
                        "FROM v2_work_lane_episodes AS e LEFT JOIN v2_assistant_composite_lanes AS l "
                        "ON l.lane_id=e.lane_id WHERE e.episode_id=? AND e.kind='lead_lost'",
                        (ctx["episode_id"],)).fetchone()
                    if opening is not None:
                        state = "historical opening; condition cleared" if opening["cleared_at"] else "recorded opening"
                        lane_id = opening["lane_id"]
                        spec["body"] = (f"Work update lane_lead_lost lane={lane_id} episode={ctx['episode_id']} {state}: "
                                        f"lead {opening['bound_stream_id'] or 'none'} "
                                        f"(generation {opening['bound_generation'] or 'none'}) no longer qualifies. "
                                        "The FD repairs: agent-orch work-lane set-lead "
                                        f"{lane_id} <qualifying seat>, a verified restart, or "
                                        f"agent-orch work-lane set-state {lane_id} --to paused|blocked with a reason. "
                                        "Acknowledging this notice does not clear it.")
                meta = spec["metadata"]
                since = iso(now - 900)
                # A superseded never-submitted predecessor was not an immediate
                # notice; its target-bound successor inherits its admission.
                recent = [
                    json.loads(r[0])
                    for r in conn.execute(
                        "SELECT metadata FROM v2_outbound_notices WHERE kind='error_alert' AND created_at>? AND json_extract(metadata,'$.error_alert_v1')=1 AND json_extract(metadata,'$.intent_kind')='initial' AND json_extract(metadata,'$.typed_digest') IS NULL AND notice_id!=? AND COALESCE(terminal_reason,'')!='superseded_binding'",
                        (since, predecessor or ""),
                    )
                ]
                if (
                    ctx["notice_intent"]["mode"] == "digest"
                    or awareness
                    or len(recent) >= 3
                    or any(r.get("fingerprint") == meta["fingerprint"] for r in recent)
                ):
                    spec["kind"] = "front_desk_held"
                result = _insert_outbound_notice_conn(conn, **spec)
                if predecessor:
                    old = conn.execute(
                        "SELECT * FROM v2_outbound_notices WHERE notice_id=?",
                        (predecessor,),
                    ).fetchone()
                    if (
                        old
                        and not conn.execute(
                            "SELECT 1 FROM v2_tell_deliveries WHERE tell_id=?",
                            (old["tell_id"],),
                        ).fetchone()
                    ):
                        conn.execute(
                            "UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='superseded_binding' WHERE notice_id=? AND delivered_at IS NULL AND terminal_at IS NULL",
                            (iso(now), predecessor),
                        )
                return result

        return await self.store.submit(op)

    @asynccontextmanager
    async def delivery_lock(self, row):
        composite = self.composite
        if not composite:
            yield
            return
        async with composite._binding_lock:
            host, name = self.server.sessions.split(row["recipient_stream_id"])
            async with self.server.sessions._lifecycle_lock(host, name):
                async with self._facts_lock:
                    yield

    async def guard(self, row):
        m = metadata(row)
        composite = self.composite
        lane = m.get("family") == WORK_LANE
        if not lane and self.mode() != "on":
            return NoticeDecision.defer("delivery_disabled")
        if not composite or not composite.enabled:
            return NoticeDecision.defer("waiting_for_fd")
        binding = await composite.binding()
        if not binding.get("stream_id"):
            return NoticeDecision.defer("waiting_for_fd")
        if (binding["stream_id"], binding["generation"]) != (
            row["recipient_stream_id"],
            m["root_generation"],
        ):
            return NoticeDecision.defer("binding_changed")
        session = await self.store.fetch_session(
            *self.server.sessions.split(row["recipient_stream_id"])
        )
        if (
            not session
            or session["status"] != "open"
            or session["session_generation"] != m["root_generation"]
        ):
            return NoticeDecision.defer("waiting_for_fd")
        # Retry of possible input is always evidence-only, never suppressed into
        # a claim that the old input did not occur.
        if await self.store.get_tell_delivery(row["tell_id"]):
            return None
        policy = _delivery_policy(m.get("family"), m.get("episode_id"))
        if policy["effective_delivery_mode"] == "muted":
            return NoticeDecision.terminal("suppressed_policy")
        if (
            not m.get("awareness")
            and m.get("intent_kind") == "initial"
            and m.get("policy_mode") != policy["effective_delivery_mode"]
        ):
            return NoticeDecision.terminal("suppressed_policy")
        members = m.get("members") or [m["notification_id"]]
        active = 0
        cancelled = 0
        for nid in members:
            fact = await self.notify._db.call("error_get", nid)
            if not fact:
                continue
            condition, code = await self._current(fact["error_context"], time.time())
            if code is None:
                return NoticeDecision.defer("recovery_grace")
            if (
                condition not in ("recovered", "cancelled")
                or m.get("intent_kind") == "recovery"
            ):
                active += 1
            else:
                cancelled += 1
        if active and cancelled:
            return NoticeDecision.terminal("suppressed_members_changed")
        return None if active else NoticeDecision.terminal("suppressed_recovered")

    async def _rebind_pending(self, now):
        composite = self.composite
        if not composite or not composite.enabled:
            return
        async with composite._binding_lock:
            binding = await composite.binding()
            if not binding.get("stream_id") or not binding.get("generation"):
                return
            # Rebind decides from fresh rows that agree with the binding lock
            # it holds, so these reads stay on the writer (FEATURE-RULES.md).
            rows = await self.notice_rows(notice_ids=(), pending=True, dependencies=False, writer=True)
            for old in rows:
                m = metadata(old)
                if (
                    not m.get("error_alert_v1")
                    or old["delivered_at"]
                    or old["terminal_at"]
                ):
                    continue
                if (old["recipient_stream_id"], m["root_generation"]) == (
                    binding["stream_id"],
                    binding["generation"],
                ):
                    continue
                prior = await self.store.get_tell_delivery(old["tell_id"])
                if prior:
                    async with self.server.sessions._lifecycle_lock(
                        *self.server.sessions.split(old["recipient_stream_id"])
                    ):
                        prior = await self.server.comms.reconcile_notification_answer(
                            old["tell_id"],
                            old["recipient_stream_id"],
                            m["root_generation"],
                        )
                    if prior and prior["reply"].get("delivery_status") == "delivered":
                        await self.store.submit(
                            lambda conn: self._mark_proved(conn, old["notice_id"], now)
                        )
                        continue
                if m.get("typed_digest"):
                    history = await self.notice_rows(notice_ids=(), predecessor_ids=(old["notice_id"],), writer=True) if prior else []
                    await self._rebind_digest(old, binding, prior, history, now)
                    continue
                fact = await self.notify._db.call("error_get", m["notification_id"])
                if not fact:
                    continue
                ctx = fact["error_context"]
                if ctx["condition"] in ("recovered", "cancelled") and not prior:
                    continue
                history = await self.notice_rows(notice_ids=(), notification_ids=(m["notification_id"],), writer=True) if prior else []
                if prior and any(
                    metadata(r).get("awareness")
                    and metadata(r).get("notification_id") == m["notification_id"]
                    for r in history
                ):
                    continue
                new = await self._enqueue(
                    fact,
                    ctx,
                    binding,
                    now,
                    predecessor=old["notice_id"],
                    awareness=bool(prior),
                )
                await self.notify._db.call(
                    "error_patch",
                    fact["notification_id"],
                    {
                        "notice_ids": list(
                            dict.fromkeys([*ctx["notice_ids"], new["notice_id"]])
                        )
                    },
                )

    async def _rebind_digest(self, old, binding, prior, rows, now):
        meta = metadata(old)
        if prior and any(
            metadata(r).get("awareness")
            and metadata(r).get("predecessor_notice_id") == old["notice_id"]
            for r in rows
        ):
            return
        nid = (
            "error-digest:"
            + hashlib.sha256(
                (
                    old["notice_id"]
                    + "\0"
                    + binding["stream_id"]
                    + "\0"
                    + binding["generation"]
                ).encode()
            ).hexdigest()
        )
        new_meta = {
            **meta,
            "root_generation": binding["generation"],
            "predecessor_notice_id": old["notice_id"],
            "awareness": bool(prior),
        }
        body = (
            "Prior submission unconfirmed. Awareness summary only.\n" if prior else ""
        ) + old["body"]

        def op(conn):
            with conn:
                existing = conn.execute(
                    "SELECT notice_id FROM v2_outbound_notices WHERE notice_id=?",
                    (nid,),
                ).fetchone()
                if not existing:
                    _insert_outbound_notice_conn(
                        conn,
                        notice_id=nid,
                        tell_id=nid,
                        kind="error_alert",
                        dedupe_key=nid,
                        recipient_stream_id=binding["stream_id"],
                        body=body,
                        metadata=new_meta,
                        created_at=iso(now),
                    )
                if not prior:
                    conn.execute(
                        "UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='superseded_binding' WHERE notice_id=?",
                        (iso(now), old["notice_id"]),
                    )
                    for member_id in meta["member_notice_ids"]:
                        row = conn.execute(
                            "SELECT metadata FROM v2_outbound_notices WHERE notice_id=?",
                            (member_id,),
                        ).fetchone()
                        if row:
                            m = json.loads(row[0])
                            m["folded_into_notice_id"] = nid
                            conn.execute(
                                "UPDATE v2_outbound_notices SET metadata=? WHERE notice_id=?",
                                (json.dumps(m, sort_keys=True), member_id),
                            )

        await self.store.submit(op)

    @staticmethod
    def _mark_proved(conn, nid, now):
        with conn:
            conn.execute(
                "UPDATE v2_outbound_notices SET delivered_at=?,lease_owner=NULL,lease_until=NULL WHERE notice_id=?",
                (iso(now), nid),
            )

    async def _prune(self, now):
        facts = await self._error_rows()
        notice_ids = {nid for fact in facts for nid in (fact.get("error_context") or {}).get("notice_ids", ())}
        notices = {r["notice_id"]: r for r in await self.notice_rows(notice_ids=notice_ids)}
        settled = set()
        for fact in facts:
            ctx = fact.get("error_context")
            if not ctx:
                continue
            lane = ctx["family"] == WORK_LANE
            if not lane and ctx["condition"] not in ("recovered", "cancelled"):
                continue
            if lane and not ctx["notice_ids"]:
                continue
            if ctx["desired_notice_revision"] > ctx["enqueued_notice_revision"]:
                continue
            if all(
                self.delivery(notices.get(n), notices)["state"]
                in (("delivered",) if lane else (
                    "delivered", "failed", "suppressed_recovered", "suppressed_cancelled",
                ))
                for n in ctx["notice_ids"]
            ):
                settled.add(fact["notification_id"])
                if lane and fact["state"] == "open":
                    await self.notify._db.call(
                        "resolve_notification", fact["notification_id"],
                        action_kind="resolved", by="system", now=iso(now),
                    )
        await self.notify._db.call(
            "prune_resolved", now=iso(now), settled_error_ids=settled
        )

        async def retained_voice_keys():
            return {
                (r["error_context"]["principal"], r["error_context"]["operation_id"])
                for r in await self._error_rows()
                if r["error_context"]["family"] == VOICE
            }

        retained = await retained_voice_keys()
        try:
            would_change = await self.store.voice_prune(retained, now, probe=True)
        except Exception as exc:
            log.warning("subsystem=error_alerts action=voice_prune_probe_failed error=%s", type(exc).__name__)
        else:
            if would_change is False:
                return
        # The probe may have waited while Notify gained new retained facts.
        await self.store.voice_prune(await retained_voice_keys(), now)

    @staticmethod
    def proof_at(row):
        if not row or not row.get("delivered_at"):
            return None
        try:
            envelope = json.loads(row.get("proof_envelope") or "{}")
        except (ValueError, TypeError):
            return None
        proof = envelope.get("delivery") or {}
        reply = envelope.get("reply") or {}
        m = metadata(row)
        generation = proof.get("notification_answer_generation")
        if (
            reply.get("delivery_status") == "delivered"
            and proof.get("proof_state") == "proven"
            and proof.get("proof_event_id")
            and generation
            and proof.get("to_stream_id") == row["recipient_stream_id"]
            and (not m.get("root_generation") or generation == m["root_generation"])
        ):
            return proof.get("proof_event_at") or row["delivered_at"]
        return None

    def delivery(self, row, notices, ctx=None):
        result = dict.fromkeys(DELIVERY_FIELDS)
        result["state"] = "legacy_unknown"

        def terminal_state(reason):
            if reason in ("unconfirmed_after_bound", "submission_proof_pending"):
                return "unconfirmed"
            if reason == "suppressed_policy":
                return "muted"
            if reason in (
                "suppressed_cancelled",
                "suppressed_recovered",
                "suppressed_members_changed",
            ):
                return (
                    "suppressed_cancelled"
                    if reason == "suppressed_cancelled"
                    or (ctx or {}).get("condition") == "cancelled"
                    else "suppressed_recovered"
                )
            return "failed"

        if row:
            m = metadata(row)
            result.update(
                notice_id=row["notice_id"],
                tell_id=row["tell_id"],
                recipient_stream_id=row["recipient_stream_id"],
                recipient_generation=m.get("root_generation"),
                predecessor_notice_id=m.get("predecessor_notice_id"),
                folded_into_notice_id=m.get("folded_into_notice_id"),
            )
            if row["delivered_at"]:
                proved = self.proof_at(row)
                result.update(
                    state=(
                        "delivered"
                        if proved and not m.get("awareness")
                        else (
                            "unconfirmed"
                            if m.get("error_alert_v1")
                            else "legacy_unknown"
                        )
                    ),
                    proof_at=proved if not m.get("awareness") else None,
                )
            elif m.get("folded_into_notice_id"):
                folded = notices.get(m["folded_into_notice_id"])
                if folded:
                    result.update(
                        recipient_stream_id=folded["recipient_stream_id"],
                        recipient_generation=metadata(folded).get("root_generation"),
                    )
                if folded and folded["delivered_at"]:
                    proved = self.proof_at(folded)
                    result.update(
                        state="delivered" if proved else "unconfirmed", proof_at=proved
                    )
                elif folded and folded["terminal_at"]:
                    result["state"] = terminal_state(folded.get("terminal_reason"))
                else:
                    result["state"] = "folded"
            elif row["terminal_at"]:
                reason = row.get("terminal_reason") or ""
                result["state"] = terminal_state(reason)
            elif row.get("last_error") in ("waiting_for_fd", "binding_changed"):
                result["state"] = "waiting_for_fd"
            elif row["kind"] == "front_desk_held":
                result["state"] = "held_for_digest"
            elif row.get("last_error") in (
                "submission_proof_pending",
                "submission_unconfirmed",
            ):
                result["state"] = "unconfirmed"
            elif row["attempts"]:
                result["state"] = "retrying"
            else:
                result["state"] = "queued"
            if result["state"] == "failed":
                result["next_action"] = (
                    "Owner disposition required; automatic voice replay is disabled"
                )
        elif ctx:
            result["state"] = ctx.get("disposition") or (
                "waiting_for_fd"
                if ctx["desired_notice_revision"] > ctx["enqueued_notice_revision"]
                else "muted"
            )
        return result
