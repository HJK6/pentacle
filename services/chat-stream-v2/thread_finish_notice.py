"""One lane update and one phone notification when the desk finishes a thread.

The finish is already decided here. Nothing in this module can refuse, delay or repeat it.
"""

import asyncio
from decimal import Decimal
import hashlib
import json
import logging
import time

from consent_push import SEND_URL, post
import thread_organization as organization
import thread_tags as tags

log = logging.getLogger(__name__)
_tasks = set()


def latest(conn, identity):
    from thread_lifecycle import _latest_state

    return _latest_state(conn, identity)


def _text(reason):
    from store_work_lanes import UPDATE_TEXT_MAX

    text = "Thread closed: " + " ".join(reason.split())
    return text if len(text) <= UPDATE_TEXT_MAX else text[:UPDATE_TEXT_MAX - 1].rstrip() + "…"


def record(conn, ledger, result, before, actor, generation, finished):
    """Write the lane update when the thread turns finished. A replay or a new reason on a finished one adds none."""
    if tags.setting(conn, tags.CLOSE_NOTICE) != "on" or before["operation"] in ("finished", "merge_undo_finished"):
        return
    identity = result["thread_id"]
    sequence = latest(conn, identity)["sequence"]
    row = conn.execute("SELECT request_id,decision_json FROM v2_thread_lifecycle_events WHERE sequence=?",
                       (sequence,)).fetchone()
    if sequence == before["sequence"] or row is None:
        return
    text = _text(json.loads(row["decision_json"])["reason"])
    notice = {"thread_id": identity, "title": result["title"], "text": text, "publication": None}
    conn.execute("SAVEPOINT thread_finish_notice")
    try:
        notice["publication"] = _lane_update(conn, ledger, identity, row["request_id"], text, actor, generation)
    except Exception:
        conn.execute("ROLLBACK TO thread_finish_notice")
        log.warning("subsystem=thread_finish_notice action=lane_update_failed thread=%s", identity, exc_info=True)
    finally:
        conn.execute("RELEASE thread_finish_notice")
    finished.append(notice)


def _lane_update(conn, ledger, identity, request_id, text, actor, generation):
    from store_work_lanes import _apply_conn, lane_row_conn

    home = organization.filing(conn, identity)["home_lane"]
    lane = lane_row_conn(conn, home) if home else None
    if lane is None or lane.get("work_state") is None:
        return None
    source = f"thread-finish:{identity}:{request_id}"
    payload = {"kind": "milestone", "source_id": source, "summary": text}
    composite = ledger.composite
    result = _apply_conn(
        conn, stream_id=ledger.composite_stream, request_id=source, operation="update", lane_id=home,
        expected=int(lane["version"]), payload=payload, actor=actor, generation=generation,
        binding_name=composite.config.name, env_binding=composite._env_binding(),
        digest=hashlib.sha256(source.encode()).hexdigest(), legacy_digest=None, fault=None, finished_thread=identity)
    return result.get("publication")


def announce(ledger, notice):
    """Runs after the finish has committed and never holds up its reply."""
    task = asyncio.create_task(_announce(ledger, notice))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _announce(ledger, notice):
    composite, published = ledger.composite, notice["publication"]
    if published is not None:
        try:
            composite._advance_summary(published)
            if composite.broadcast is not None:
                await composite.broadcast({"type": "chat.event", "event": published})
            if composite.work_lanes_changed is not None:
                await composite.work_lanes_changed()
        except Exception:
            log.warning("subsystem=thread_finish_notice action=broadcast_failed thread=%s",
                        notice["thread_id"], exc_info=True)
    if ledger.finish_push is not None:
        try:
            await ledger.finish_push(notice, stream_id=ledger.composite_stream)
        except Exception:
            log.warning("subsystem=thread_finish_notice action=push_failed thread=%s",
                        notice["thread_id"], exc_info=True)


class FinishPush:
    """Sends once to each phone the operator registered. It never retries or edits the registry."""

    def __init__(self, *, table_factory, registry, transport=None):
        # A DynamoDB Table, or a stub with ``scan()`` and ``get_item()``. Scoped devices register in another table.
        self._table_factory = table_factory
        self._registry = registry
        self._transport = transport or post

    async def __call__(self, notice, *, stream_id):
        return await asyncio.to_thread(self._send, notice, stream_id)

    def _registered(self, item):
        """Whether a current operator credential of the phone app holds this row now. The table proves nothing by itself."""
        owner, ttl = self._registry.load().credentials.get(item.get("credential_id")), item.get("ttl")
        return bool(item.get("active") is True and item.get("push_token") and isinstance(ttl, (int, Decimal))
                    and ttl > time.time() and owner and owner["client_kind"] == "pentacle-mobile"
                    and not owner.get("revoked_at") and not owner.get("scope"))

    def _phones(self, table):
        start, tokens = {}, {}
        while True:
            page = table.scan(**start)
            tokens.update((item["push_token"], None) for item in page.get("Items") or [] if self._registered(item))
            if not page.get("LastEvaluatedKey"):
                return list(tokens)
            start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}

    def _send(self, notice, stream_id):
        sent, table = 0, self._table_factory()
        for token in self._phones(table):
            try:
                # The phone may have been signed out since the scan or the request before.
                if not self._registered(table.get_item(Key={"push_token": token}, ConsistentRead=True).get("Item") or {}):
                    continue
                # One request per phone, so one stale token cannot fail the others.
                result = self._transport(SEND_URL, {
                    "to": token, "title": notice["title"], "body": notice["text"], "sound": "default",
                    "data": {"stream_id": stream_id, "thread_id": notice["thread_id"]}})
            except Exception as exc:
                log.warning("subsystem=thread_finish_notice action=push_failed error=%s", type(exc).__name__)
                continue
            data = result.get("data") if isinstance(result, dict) else None
            data = data[0] if isinstance(data, list) and data else data
            sent += isinstance(data, dict) and data.get("status") == "ok"
        return sent
