"""Daemon-owned inline secret requests and terminal receipts. This module never sees values."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import time

from _shared import secret_view as sv
from _shared import secret_view_store

log = logging.getLogger("chat_streamd_v2.secret_view")


def deadline_epoch(card):
    return card["secret_view"]["expires_at"]


class SecretViewNotify:
    def secret_view_on(self):
        return self.__dict__.get("_secret_view_enabled", sv.switch_on)()

    def secret_view_now(self):
        return self.__dict__.get("_secret_view_clock", time.time)()

    @property
    def secret_reveal(self):
        if "_secret_reveal" not in self.__dict__:
            from secret_reveal import SecretReveal
            self._secret_reveal = SecretReveal(self)
        return self._secret_reveal

    async def secret_view_key(self, credential_id):
        reader = self.__dict__.get("secret_view_keys")
        return await reader(credential_id) if reader else None

    def secret_view_expiry_check(self, card):
        def check():
            if not self.secret_view_on():
                return "secret_view_disabled"
            if deadline_epoch(card) <= self.secret_view_now():
                return "secret_view_deadline"
            return None
        return check

    async def secret_view_ask_refusal(self, msg, envelope, request_id):
        auth = msg.get("_auth_context") or {}
        view = envelope["card"].get("secret_view")
        if not self.secret_view_on():
            rule = "secret_view_disabled"
        elif (auth.get("assistant_composite_question_proxy") or envelope.get("_assistant_composite_question_proxy")
              or not auth.get("token_verified") or not auth.get("session_generation")):
            rule = "secret_view_unauthorized"
        elif (not isinstance(view, dict) or set(view) != sv.ASK_KEYS or view.get("store") != "ssm"
              or not sv.valid_parameter_path(view.get("name")) or envelope.get("ttl_seconds") is not None
              or envelope.get("context") is not None or envelope.get("default_action") is not None
              or envelope.get("title") != sv.TITLE or envelope.get("body") != sv.BODY):
            rule = "secret_view_request_invalid"
        elif not sv.view_name_allowed(view["name"]):
            rule = "secret_view_name_not_allowed"
        else:
            return None
        return self._prompt_error(request_id, rule, question_id=envelope.get("question_id"))

    async def secret_view_ask_card(self, msg, envelope, request_id, *, held=None):
        """No store lookup. On resend keep the daemon timestamps and check immutable identity."""
        qid = envelope["question_id"]
        producer = envelope["producer_stream_id"]
        auth = msg["_auth_context"]
        generation = auth["session_generation"]
        if (producer != auth.get("stream_id") or generation != envelope.get("producer_session_generation")
                or self._sessions is None):
            return envelope, self._prompt_error(request_id, "secret_view_unauthorized", question_id=qid)
        old = await self._db.call("get_agent_question", qid)
        card = envelope["card"]
        view = card["secret_view"]
        previous = old.get("envelope") if old else held
        if old is not None or held is not None:
            original = ((previous or {}).get("card") or {}).get("secret_view") or {}
            if (original.get("asker_stream_id") != producer or original.get("asker_generation") != generation
                    or any(original.get(k) != view.get(k) for k in sv.ASK_KEYS)):
                return envelope, self._prompt_error(request_id, "secret_view_request_invalid", question_id=qid)
            view = original
        else:
            now = int(self.secret_view_now())
            view = {**view, "asker_stream_id": producer, "asker_generation": generation,
                    "asker_display_name": producer, "created_at": now, "expires_at": now + sv.LIFETIME_MAX_S}
        # Rebuild the durable envelope. No caller prose, clock, answer, or extra metadata survives.
        written = {k: envelope.get(k) for k in (
            "schema_version", "question_id", "producer_stream_id", "producer_session_generation",
            "producer_provider", "spec_id", "dedup_key", "response_mode")}
        # Keep the submitted address for replay comparison. The audience comes
        # from desk validation on admission and stays fixed on ordinary or held retries.
        for field in ("home_message_ids", "home_people"):
            if field in envelope:
                written[field] = envelope[field]
        routing = previous if previous is not None else envelope
        if "_home_recipients" in routing:
            written["_home_recipients"] = routing["_home_recipients"]
        written.update(card={"v": 1, "kind": "input", "subkind": sv.SUBKIND, "secret_view": view},
                       options=[dict(sv.DECLINE)], title=sv.TITLE, body=sv.BODY, ttl_seconds=None,
                       created_at=datetime.fromtimestamp(view["created_at"], timezone.utc).isoformat())
        return written, None

    async def secret_view_finish(self, question, row, outcome, msg):
        """Release is authorized only after both challenge and question have committed together."""
        import notify
        provenance = notify._actor_provenance({"_auth_context": msg.get("_auth_context")}, system=not msg)

        def commit(conn):
            if outcome == "shown" and not self.secret_view_on():
                raise secret_view_store.ChallengeUsed
            secret_view_store.finish(conn, row, outcome, self.secret_view_now())

        async with self._host_transfer_lock:
            await self.project_host_transfer()
            if outcome == "shown" and not await self._producer_is_current(question):
                raise secret_view_store.ChallengeUsed
            record = await self._db.call(
                "resolve_notification", question["notification_id"], action_kind="resolved", by=provenance["by"],
                actor_provenance=provenance, selections=[], text=sv.SHOWN if outcome == "shown" else sv.FAILED,
                note=None, v2_answer_delivery=await self._answer_owner(question),
                expected_question_owner=(question["producer_stream_id"], question.get("producer_session_generation")),
                secret_view_release=commit)
            if record.get("_resolution_replayed"):
                raise secret_view_store.ChallengeUsed
        try:
            await self._after_resolution(record, request_id=str(msg.get("request_id") or ""))
        except Exception as exc:
            log.warning("secret view receipt pending error=%s", type(exc).__name__)

    async def secret_view_expire_when_off(self, now=None):
        """Finish orphaned read claims first. A crash cannot grant another read."""
        moment = self.secret_view_now() if now is None else now
        for row in await self._db.call("secret_view_abandoned", self.secret_reveal.running):
            if row["state"] == "trying":
                await self._db.call("secret_view_refused", row)
                continue
            question = await self._db.call("get_agent_question", row["request_id"])
            if question and question["state"] == "open":
                try:
                    await self.secret_view_finish(question, row, "failed", {})
                except Exception as exc:
                    log.warning("secret view recovery pending error=%s", type(exc).__name__)
        return await self.expire_due_secret_views(moment)

    async def expire_due_secret_views(self, moment, *, producer=None):
        expired = 0
        for question in await self._db.call("secret_view_open_questions", producer=producer):
            try:
                due = deadline_epoch(question["envelope"]["card"]) <= moment
            except (TypeError, KeyError):
                due = True
            if self.secret_view_on() and not due:
                continue
            reason = "secret_view_deadline" if due else "secret_view_disabled"
            if await self._db.call("expire_open_question", question["notification_id"], reason=reason):
                expired += 1
                await self._broadcast_notification_by_id(question["notification_id"])
        return expired
