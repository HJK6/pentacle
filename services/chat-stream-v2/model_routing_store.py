"""Single-daemon model settings, exact grants and launch evidence."""
from __future__ import annotations

import asyncio
from collections import deque
from contextvars import Context, ContextVar
from copy import deepcopy
from functools import wraps
import hashlib
import json
import time

from sessions import VerbError


# A detached spawn may return admission before it finishes, or finish before
# its caller has built the reply. Neither side should wait on an observation.
_replies = ContextVar("routing_replies", default=())


def before_comparisons(method):
    @wraps(method)
    async def answer(*args, **kwargs):
        done = asyncio.get_running_loop().create_future()
        parents = tuple(reply for reply in _replies.get() if not reply.done())
        token = _replies.set((*parents, done))
        try:
            return await method(*args, **kwargs)
        finally:
            _replies.reset(token)
            done.set_result(None)
    return answer


class Comparisons:
    """Best-effort samples. Only the existing store writer touches SQLite."""
    limit = 32
    lifetime = 1.0

    def __init__(self, store):
        self.store = store
        self.queue = deque()
        self.worker = None
        self.dropped = 0

    def offer(self, receipt):
        if len(self.queue) >= self.limit:
            self.dropped += 1
            return
        self.queue.append((time.monotonic() + self.lifetime, _replies.get(), deepcopy(receipt)))
        if self.worker is None or self.worker.done():
            # Do not retain the request's authority or cancellation context.
            self.worker = asyncio.create_task(self._drain(), context=Context())

    async def _drain(self):
        from account_store import transaction
        while self.queue:
            deadline, replies, receipt = self.queue.popleft()
            if replies:
                _, pending = await asyncio.wait(replies, timeout=max(0, deadline - time.monotonic()))
                if pending:
                    self.dropped += 1
                    continue

            def write(conn):
                if time.monotonic() >= deadline or self.store.model_routing.comparisons is not self:
                    return False
                with transaction(conn):
                    active = current(conn)
                    if active["mode"] != "compare" or active["revision"] != receipt["revision"]:
                        return False
                    # A comparison must never establish a real launch binding.
                    record(conn, receipt)
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                return True

            try:
                if time.monotonic() < deadline and await self.store.submit(write):
                    continue
            except Exception:
                pass
            self.dropped += 1


def install(conn):
    # Keep the owning Store's transaction. No default policy is seeded.
    for ddl in (
        """CREATE TABLE IF NOT EXISTS routing_revisions(
            revision INTEGER PRIMARY KEY, mode TEXT NOT NULL, policy TEXT NOT NULL,
            actor TEXT NOT NULL, reason TEXT NOT NULL, changed TEXT NOT NULL,
            restored_from INTEGER, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS routing_writes(
            request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, response TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS routing_approvals(
            scope TEXT PRIMARY KEY, actor TEXT NOT NULL, approved TEXT NOT NULL,
            expires REAL NOT NULL, reason TEXT NOT NULL, authority_ref TEXT NOT NULL,
            used_by TEXT, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS routing_decisions(
            decision_id TEXT PRIMARY KEY, stream_id TEXT, generation TEXT,
            revision INTEGER NOT NULL, receipt TEXT NOT NULL, created REAL NOT NULL,
            UNIQUE(stream_id,generation))""",
    ):
        conn.execute(ddl)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def current(conn, revision=None):
    row = (conn.execute("SELECT revision,mode,policy FROM routing_revisions ORDER BY revision DESC LIMIT 1")
           if revision is None else conn.execute(
               "SELECT revision,mode,policy FROM routing_revisions WHERE revision=?", (revision,))).fetchone()
    if row is None:
        if revision is not None:
            raise VerbError("routing_revision_unknown", "Select an existing policy revision")
        return {"revision": 0, "mode": "off", "policy": None}
    return {"revision": row[0], "mode": row[1], "policy": json.loads(row[2])}


def mode(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='routing_revisions'").fetchone():
        return "off"
    row = conn.execute("SELECT mode FROM routing_revisions ORDER BY revision DESC LIMIT 1").fetchone()
    return row[0] if row else "off"


def history(conn):
    return [dict(revision=r[0], mode=r[1], actor=r[2], reason=r[3], changed=json.loads(r[4]),
                 restored_from=r[5], created=r[6]) for r in conn.execute(
                     "SELECT revision,mode,actor,reason,changed,restored_from,created "
                     "FROM routing_revisions ORDER BY revision DESC LIMIT 100")]


def diff(old, new, prefix=""):
    if isinstance(old, dict) and isinstance(new, dict):
        return [path for key in sorted(old.keys() | new.keys())
                for path in diff(old.get(key), new.get(key), prefix + "/" + key)]
    return [] if old == new else [prefix]


def publish(conn, before, after, actor, reason, restored_from):
    revision = before["revision"] + 1
    changed = diff({k: before[k] for k in after}, after)
    conn.execute("INSERT INTO routing_revisions VALUES(?,?,?,?,?,?,?,?)",
                 (revision, after["mode"], canonical(after["policy"]), actor, reason,
                  canonical(changed), restored_from, time.time()))
    return dict(revision=revision, mode=after["mode"], changed=changed)


def scope(request):
    fields = {k: request.get(k) for k in (
        "stream_id", "generation", "spawn_key", "spec_id", "host", "role", "expected_revision")}
    phase = request.get("phase") or ("qa" if fields["role"] == "qa" else None)
    if phase:
        fields["phase"] = phase
    for key in ("assignment", "complexity", "surface", "cycle", "candidate"):
        if request.get(key) is not None:
            fields[key] = request[key]
    return digest(fields)


def approval(conn, key, now, *, continuing=None):
    row = conn.execute("SELECT approved FROM routing_approvals WHERE scope=? "
                       "AND expires>? AND (used_by IS NULL OR used_by=?)", (key, now, continuing)).fetchone()
    return json.loads(row[0]) if row else None


def consume(conn, key, decision_id):
    if not conn.execute("UPDATE routing_approvals SET used_by=? WHERE scope=? AND "
                        "used_by IS NULL AND expires>?", (decision_id, key, time.time())).rowcount:
        raise VerbError("routing_approval_required", "Request a new exact desk approval")


def record(conn, receipt, stream_id=None, generation=None):
    conn.execute("INSERT INTO routing_decisions VALUES(?,?,?,?,?,?)",
                 (receipt["decision_id"], stream_id, generation, receipt["revision"],
                  canonical(receipt), time.time()))


def for_session(conn, stream_id, generation):
    row = conn.execute("SELECT receipt FROM routing_decisions WHERE stream_id=? AND generation=?",
                       (stream_id, generation)).fetchone()
    return json.loads(row[0]) if row else None


def update(conn, receipt):
    conn.execute("UPDATE routing_decisions SET receipt=? WHERE decision_id=?",
                 (canonical(receipt), receipt["decision_id"]))


def selection_only(receipt):
    """A comparison describes a choice, including when later delivery fails."""
    if receipt.get("outcome") == "comparison":
        receipt["delivery_outcome"] = "outcome not recorded"
    return receipt


def review_outcome(conn, decision):
    """Join the admitted decision to the durable commission and exact delivery.

    Delivery may settle after the RPC returned. Use the same proof as send
    reconciliation, without overwriting the reviewer's original launch row.
    """
    if decision.get("outcome") != "admitted" or "msg_id" not in decision:
        return decision
    from model_routing_qa import review
    from store import _read_send_receipt

    target = decision["stream_id"]
    commission = review(conn, target, decision["generation"], decision["msg_id"])
    if not commission or commission["decision_id"] != decision["decision_id"]:
        raise VerbError("routing_decision_stale", "Review commission no longer matches this decision")
    linked = dict(decision, receipt_id=commission["receipt_id"])
    if commission["report_id"]:
        linked["report_id"] = commission["report_id"]
    _, proof = _read_send_receipt(conn, target, commission["request_id"])
    if not proof or proof["receipt_id"] != commission["receipt_id"]:
        return linked
    linked["delivery"] = proof["delivery"]
    if proof["delivery"] == "landed" and proof["submission_confirmed"] and commission["started"]:
        linked["outcome"] = "accepted"
    elif proof["delivery"] == "not_landed":
        linked.update(outcome="refused", error_code=proof.get("reason") or "not_landed")
    else:
        linked["outcome"] = "pending"
    return linked
