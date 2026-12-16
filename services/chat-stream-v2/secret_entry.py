"""`secret.put`: save a secret entered on a secret card, then answer the card.

The value exists here only in the request's `values` for the length of the store writes. It is
never logged, stored, echoed or put in an error: every refusal is a fixed message per rule, and
no exception text is ever read, because the AWS library's errors can quote what was written.
The verb is accepted only through the daemon's operator admission (`admit_operator`), checked
again just before the answer is recorded.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

SERVICES_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICES_ROOT))

from logging_config import pin_websockets_loggers  # noqa: E402
from _shared.question_card import is_secret_card  # noqa: E402
from _shared.secret_entry_store import SsmSecretStore, pin_library_loggers  # noqa: E402

log = logging.getLogger("chat_streamd_v2.secret_entry")
pin_library_loggers()
pin_websockets_loggers()  # also on import, for a daemon whose logging was set up elsewhere

VALUE_MAX_BYTES = 4096
MESSAGES = {
    "secret_unauthorized": "Saving a secret needs the operator's own connection.",
    "secret_disabled": "Secret cards are not turned on in this daemon yet.",
    "secret_question_unknown": "No question has that id.",
    "secret_not_secret_card": "That question is not a secret card.",
    "secret_question_closed": "That secret card is no longer open.",
    "secret_values_invalid": ("Give a value for each field of the card and no other: one non-empty line "
                              "of text, up to 4096 bytes."),
    "secret_write_failed": "The secret store did not accept the value. Nothing was answered; try again.",
    "secret_failed": "The secret could not be saved. Nothing was answered; try again.",
    "secret_record_failed": "The value was saved but the card could not be answered. Try again.",
}


def _valid_values(values: Any, field_ids: list[str]) -> bool:
    if not isinstance(values, dict) or set(values) != set(field_ids) or len(values) != len(field_ids):
        return False
    for value in values.values():
        if (not isinstance(value, str) or not value or "\n" in value or "\r" in value
                or len(value.encode("utf-8", "surrogatepass")) > VALUE_MAX_BYTES):
            return False
    return True


class SecretEntry:
    def __init__(self, notify: Any, store: Any = None) -> None:
        self._notify = notify
        self._store = store
        # One lock per secret name, the store's own key: held from the open check through the writes, any
        # put-back and the answer, so two saves to one name (one card or two cards naming it) never mix.
        # The daemon's other answers to a secret card take it too. An entry lives only while it is held
        # or awaited.
        self._locks: dict[str, list] = {}

    @property
    def store(self) -> Any:
        if self._store is None:
            self._store = SsmSecretStore()
        return self._store

    @contextlib.asynccontextmanager
    async def name_lock(self, name: str):
        entry = self._locks.setdefault(name, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if not entry[1]:
                del self._locks[name]

    def wire_handlers(self) -> dict[str, Callable[..., Awaitable[Any]]]:
        return {"secret.put": self.put}

    @staticmethod
    def _error(request_id: Any, rule: str) -> dict[str, Any]:
        log.warning("secret.put refused rule=%s", rule)
        return {"type": "secret.put.error", "request_id": request_id, "ok": False,
                "error_code": rule, "error": rule, "message": MESSAGES[rule]}

    async def put(self, msg: dict[str, Any], *,
                  admit_operator: Callable[[], Callable[[], str | None] | None] | None = None) -> dict[str, Any]:
        request_id = msg.get("request_id")
        values = msg.pop("values", None)
        try:
            return await self._put(msg, request_id, values, admit_operator)
        except Exception as exc:  # noqa: BLE001 - never let the server's generic handler quote an error's text
            log.warning("secret.put failed error=%s", type(exc).__name__)
            return self._error(request_id, "secret_failed")
        finally:
            values = None

    async def _put(self, msg: dict, request_id: Any, values: Any, admit_operator: Any) -> dict[str, Any]:
        admission = admit_operator() if admit_operator is not None else None
        principal = admission() if admission is not None else None
        if not principal:
            return self._error(request_id, "secret_unauthorized")
        notify = self._notify
        if not notify.secret_cards_on():
            return self._error(request_id, "secret_disabled")
        qid = msg.get("question_id")
        if not isinstance(qid, str) or not qid:
            return self._error(request_id, "secret_question_unknown")
        question = await notify.secret_question(qid)
        if question is None:
            return self._error(request_id, "secret_question_unknown")
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        card = envelope.get("card")
        if not is_secret_card(card):
            return self._error(request_id, "secret_not_secret_card")
        # The locked part runs to its end even when the request is cancelled (the operator's socket
        # closed): a store write already running in its thread would otherwise outlive the lock, and a
        # retry could write beside it. The trust check before the answer still applies.
        saving = asyncio.ensure_future(self._put_named(card["secret"]["name"], msg, request_id, values, qid,
                                                       admission, principal))
        saving.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(saving)

    async def _put_named(self, name: str, msg: dict, request_id: Any, values: Any, qid: str, admission: Any,
                         principal: str) -> dict[str, Any]:
        async with self.name_lock(name):
            if admission() != principal:
                return self._error(request_id, "secret_unauthorized")
            return await self._put_locked(msg, request_id, values, qid, admission, principal)

    async def _put_locked(self, msg: dict, request_id: Any, values: Any, qid: str, admission: Any,
                          principal: str) -> dict[str, Any]:
        notify = self._notify
        question = await notify.secret_question(qid)
        if question is None:
            return self._error(request_id, "secret_question_unknown")
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        card = envelope.get("card")
        if not is_secret_card(card):
            return self._error(request_id, "secret_not_secret_card")
        if question.get("state") != "open":
            return self._error(request_id, "secret_question_closed")
        name = card["secret"]["name"]
        field_ids = [field["id"] for field in card["secret"]["fields"]]
        if not _valid_values(values, field_ids):
            return self._error(request_id, "secret_values_invalid")
        pin_library_loggers()
        # All fields or none: what a card of several fields replaces is read first, so a failed later
        # write can put the earlier fields of this save back (or remove them if they were new).
        before: dict[str, str] = {}
        if len(field_ids) > 1:
            try:
                before = await asyncio.to_thread(self.store.get_fields, name)
            except Exception as exc:  # noqa: BLE001
                log.warning("secret.put read failed question=%s error=%s", qid, type(exc).__name__)
                return self._error(request_id, "secret_write_failed")
        try:
            for index, field_id in enumerate(field_ids):
                try:
                    await asyncio.to_thread(self.store.put, name, field_id, values[field_id])
                except Exception as exc:  # noqa: BLE001 - its text may hold the value; only the class is named
                    log.warning("secret.put write failed question=%s field=%s error=%s", qid, field_id,
                                type(exc).__name__)
                    await self._put_back(qid, name, field_ids[:index], before)
                    return self._error(request_id, "secret_write_failed")
        finally:
            before = {}
        try:
            status = await notify.record_secret_saved(
                msg, qid, name, lambda: admission() == principal)
        except Exception as exc:  # noqa: BLE001
            log.warning("secret.put record failed question=%s error=%s", qid, type(exc).__name__)
            return self._error(request_id, "secret_record_failed")
        if status == "unauthorized":
            return self._error(request_id, "secret_unauthorized")
        if status != "saved":
            return self._error(request_id, "secret_question_closed")
        log.info("secret.put saved question=%s fields=%d", qid, len(field_ids))
        return {"type": "secret.put.ok", "request_id": request_id, "ok": True,
                "question_id": qid, "name": name}


    async def _put_back(self, qid: str, name: str, written: list[str], before: dict[str, str]) -> None:
        for field_id in written:
            try:
                if field_id in before:
                    await asyncio.to_thread(self.store.put, name, field_id, before[field_id])
                else:
                    await asyncio.to_thread(self.store.delete, name, field_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("secret.put put-back failed question=%s field=%s error=%s", qid, field_id,
                            type(exc).__name__)


# The server passes `admit_operator` to a handler that sets this, as it does for `send`.
SecretEntry.put.takes_operator_admission = True
