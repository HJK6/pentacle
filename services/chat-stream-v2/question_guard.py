"""One pending question guards one dependent dispatch.

spec_pentacle__chat_answer_dependency_2026_12. A seat binds one action (a
one-shot schedule or a direct spawn) to one of its open questions. The binding
lives in the daemon Store's ``kv`` table (sessions.db), written in the same
transaction as the schedule it guards. The answer stays in the notification
store (notifications.db) behind its own single writer, where the card/chat race
already resolves to one terminal winner.

The two files meet only here. A reconciliation reads the committed terminal
answer, derives a decision and copies it onto the binding once: the write
revalidates the binding, its owner epoch, the action digest and the absence of
an earlier decision in one sessions.db transaction, and never overwrites. The
scheduler's due query and ``_fire_schedule.prepare`` read that decision of
record; a missing or late copy holds the action (fail closed), and every poll
and restart re-derives it.

Only a permitting decision releases the action, once:
- a direct authenticated card choice of the bound permit value;
- a relayed selection whose verified chat source names exactly that option (or
  its predeclared token);
- the asking owner's explicit disposition of a verified prose reply.
Refusal, cancel, skip and expiry deny and permanently disable the action. Prose
awaiting disposition and a snoozed card keep waiting.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from sessions import VerbError

SCHEDULE_PREFIX = "question_guard:schedule:"
SPAWN_PREFIX = "question_guard:spawn:"
QUESTION_PREFIX = "question_guard:question:"
#: v2 binds the whole spawn request (spec_pentacle__question_guard_digest_fields_2026_12).
#: A v1 binding's digest left fields out, so a direct start bound by one is never
#: admitted again and cannot be succeeded: the seat asks a new question.
SCHEMA = "question_guard_v2"
SCHEDULER_ACTOR = "daemon:scheduler"
_SCHEDULE_KEY = re.compile(r"schedule:(sched-[0-9a-f]+):\d+")
_OPEN = {"open"}
_ANSWERED = {"answered", "consumed"}
GUARD_FIELDS = ("question_id", "question_permit_value", "question_confirm_token")
#: Every request field the spawn path acts on: where and how the seat runs, what
#: it is told, its account, folder, resume source, lineage, lane, assignment,
#: visibility, lifecycle and admission terms. Identity, auth, provenance and the
#: guard terms stay out; admit_spawn checks the terms and the asking seat itself.
ACTION_FIELDS = (
    "host", "target_host", "provider", "requested_provider", "model", "requested_model",
    "effort", "requested_effort", "schema", "spawn_profile", "catalog_version", "resolution_source",
    "command", "session_name", "cwd", "account", "resume_session_id", "role", "phase", "objective",
    "parent_stream_id", "handoff", "handoff_from_stream_id", "confirm_model_change", "reparent_children",
    "spec_id", "spec_ids", "lane_id", "visibility", "no_watch", "no_connectors", "self_close_on_completion",
    "provision_only", "disposition_waived_reason", "qa_spec_id", "qa_surface", "qa_cycle", "target_sha",
    "pool_override_reason", "pool_authority_ref", "initial_prompt_blob_sha",
    "routing", "coordination_only", "thread_id", "no_thread_reason", "home_message_id",
)
#: Inline brief sources, bound by digest; the spawn path reads the first present.
PROMPT_FIELDS = ("prompt", "brief", "initial_prompt")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def normalize(text: str) -> str:
    """Trim outer whitespace and apply Unicode NFC; case and punctuation stay."""
    return unicodedata.normalize("NFC", text.strip())


def logical_action(msg: dict[str, Any]) -> dict[str, Any]:
    """The fields that name one dependent start, for its digest. Each field keeps its
    own value (no alias falls back to another); a missing or empty one is omitted."""
    action: dict[str, Any] = {k: msg[k] for k in ACTION_FIELDS if msg.get(k) not in (None, "")}
    if isinstance(action.get("spec_ids"), (list, tuple)):
        action["spec_ids"] = [str(s) for s in action["spec_ids"]]
    for key in PROMPT_FIELDS:
        if msg.get(key) is not None:
            action[key + "_sha256"] = hashlib.sha256(str(msg[key]).encode("utf-8")).hexdigest()
    return json.loads(_compact(action))  # the stored form: JSON values only


def action_digest(action: dict[str, Any]) -> str:
    return hashlib.sha256(_compact(action).encode("utf-8")).hexdigest()


def guard_terms(msg: dict[str, Any]) -> dict[str, str | None]:
    """The requested permit value and confirmation token, as one binding records them."""
    value = lambda key: None if msg.get(key) in (None, "") else str(msg[key])  # noqa: E731
    return {"permit_value": value("question_permit_value"), "confirm_token": value("question_confirm_token")}


def _owned_by(binding: dict[str, Any], actor: str, generation: str) -> bool:
    """The current asking owner: its seat, and its generation when one was recorded."""
    owner_generation = str(binding.get("owner_generation") or "")
    return bool(actor) and actor == binding["owner_stream_id"] and (
        not owner_generation or generation == owner_generation)


def answer_identity(question: dict[str, Any]) -> str:
    """The answer's stable identity: consumption rewrites the envelope, never these."""
    material = {"question_id": question.get("question_id"), "answered_at": question.get("answered_at"),
                "answer": question.get("answer")}
    return hashlib.sha256(_compact(material).encode("utf-8")).hexdigest()


def _prose(answer: dict[str, Any]) -> str | None:
    for key in ("text", "custom_text", "note"):
        value = answer.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _load(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _save(conn: sqlite3.Connection, key: str, value: dict[str, Any]) -> None:
    conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (key, _compact(value)))


def transfer_binding_tx(conn: sqlite3.Connection, key: str, binding: dict[str, Any],
                        old: str, old_generation: str, new: str, new_generation: str, at: str) -> None:
    """Record a validated succession in the caller's writer transaction."""
    binding["transfers"] = [*binding.get("transfers", []), {
        "from": old, "from_generation": old_generation, "to": new, "at": at}]
    binding.update({"owner_stream_id": new, "owner_generation": new_generation or None,
                    "owner_epoch": int(binding["owner_epoch"]) + 1})
    _save(conn, key, binding)


def _index(conn: sqlite3.Connection, question_id: str) -> list[str]:
    return list((_load(conn, QUESTION_PREFIX + question_id) or {}).get("bindings") or [])


def _bindings_tx(conn: sqlite3.Connection, question_id: str) -> list[tuple[str, dict[str, Any]]]:
    return [(key, b) for key in _index(conn, question_id) if (b := _load(conn, key)) is not None]


def _bind_refusal(others: list[tuple[str, dict[str, Any]]], template: dict[str, Any], *,
                  routed: bool = True) -> VerbError | None:
    """Why ``template`` cannot bind beside the question's other bindings, or None.
    ``routed=False`` leaves out the one check that needs the routed digest."""
    question_id = template["question_id"]
    tokens = {normalize(b["confirm_token"]) for _, b in others if b.get("confirm_token")}
    if template.get("confirm_token") and normalize(template["confirm_token"]) in tokens:
        return VerbError("question_guard_invalid", "the confirmation token is already declared")
    if others:
        # One question guards one action. The only exception is one narrower
        # successor under the same question and verified prose source, after
        # the predecessor's deny receipt committed and disabled it.
        prior = others[0][1]
        answer = template.get("answer") or {}
        source = answer.get("source") if isinstance(answer.get("source"), dict) else {}
        if (len(others) != 1 or (prior.get("decision") or {}).get("decision") != "deny"
                or (prior.get("decision") or {}).get("basis") != "disposition"
                or prior.get("predecessor_action_sha256") or prior.get("schema") != SCHEMA
                or template["question_state"] not in _ANSWERED
                or source.get("verified") is not True or _prose(answer) is None
                or (routed and prior["action_sha256"] == template["action_sha256"])):
            return VerbError("question_guard_conflict", "this question already guards an action",
                             question_id=question_id)
    elif template["question_state"] not in _OPEN:
        return VerbError("question_guard_invalid", "bind a guard while its question is open",
                         question_id=question_id)
    return None


def derive(binding: dict[str, Any], question: dict[str, Any] | None) -> dict[str, Any] | None:
    """The decision the committed answer supports, or None while it still waits."""
    if question is None:
        return None  # missing proof stays non-permitting
    state = str(question.get("state") or "")
    if state in _OPEN:
        return None  # open or snoozed
    base = {"question_id": binding["question_id"], "action_sha256": binding["action_sha256"],
            "owner_stream_id": binding["owner_stream_id"], "owner_epoch": binding["owner_epoch"]}
    if state not in _ANSWERED:
        return {**base, "decision": "deny", "basis": f"question_{state or 'missing'}"}
    answer = question.get("answer") if isinstance(question.get("answer"), dict) else {}
    base["answer_identity"] = answer_identity(question)
    source = answer.get("source") if isinstance(answer.get("source"), dict) else {}
    actor = str(answer.get("actor_class") or "")
    if not (actor == "direct_operator" or (actor == "verified_agent_relay" and source.get("verified") is True)):
        return {**base, "decision": "deny", "basis": "unverified_answer"}
    selections = [str(s) for s in answer.get("selections") or []]
    if _prose(answer) is not None:
        return None  # prose waits for the owner's explicit disposition
    if not selections:
        return {**base, "decision": "deny", "basis": "question_dismissed"}
    if binding.get("permit_value") and selections == [binding["permit_value"]] and not binding.get("predecessor_action_sha256"):
        basis = "direct_choice" if actor == "direct_operator" else "exact_selection"
        return {**base, "decision": "permit", "basis": basis}
    return {**base, "decision": "deny", "basis": "other_choice"}


class QuestionGuard:
    def __init__(self, *, store: Any, notify: Any) -> None:
        self.store = store
        self.notify = notify

    # -- the one writer caller (FEATURE-RULES.md, approved exception) --------

    async def write(self, op: Callable[[sqlite3.Connection], Any]) -> Any:
        """Every guard write outside an existing writer transaction, and the guard's reads
        that decide an effect or run under Notify's host-transfer lock."""
        return await self.store.submit(op)

    # -- reads -------------------------------------------------------------

    async def _question_for(self, question_id: str) -> dict[str, Any] | None:
        return await self.notify._db.call("get_agent_question", question_id)

    async def _binding(self, key: str) -> dict[str, Any] | None:
        return await self.write(lambda conn: _load(conn, key))

    async def bindings_for(self, question_id: str) -> list[tuple[str, dict[str, Any]]]:
        return await self.write(lambda conn: _bindings_tx(conn, question_id))

    async def is_guarded(self, question_id: str) -> bool:
        return bool(await self.bindings_for(question_id))

    # -- bind --------------------------------------------------------------

    async def prepare_binding(self, msg: dict[str, Any], *, actor: str, generation: str) -> dict[str, Any]:
        """Validate a requested binding against the question before any write."""
        question_id = str(msg.get("question_id") or "").strip()
        question = await self._question_for(question_id) if question_id else None
        if question is None:
            raise VerbError("question_guard_invalid", "bind a guard to a known question", question_id=question_id)
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        if envelope.get("_assistant_composite_question_proxy") or question.get("producer_stream_id") != actor:
            raise VerbError("question_guard_invalid", "only the asking seat binds its own ordinary question",
                            question_id=question_id)
        stored = str(question.get("producer_session_generation") or "")
        if stored and stored != generation:
            raise VerbError("question_guard_invalid", "the asking generation no longer owns this question",
                            question_id=question_id)
        options = [{"value": str(o["value"]), "label": str(o.get("label") or "")}
                   for o in envelope.get("options") or [] if isinstance(o, dict) and isinstance(o.get("value"), str)]
        terms = guard_terms(msg)
        permit, token = terms["permit_value"], terms["confirm_token"]
        if permit is not None and permit not in {o["value"] for o in options}:
            raise VerbError("question_guard_invalid", "the permit value must be one of the question's options")
        if token is not None:
            names = {normalize(o[k]) for o in options for k in ("value", "label") if o[k]}
            if permit is None or not normalize(token) or normalize(token) in names:
                raise VerbError("question_guard_invalid",
                                "a confirmation token needs a permit value and must not collide with an option")
        action = logical_action(msg)
        return {
            "schema": SCHEMA, "question_id": question_id, "question_state": question.get("state"),
            "question_created_at": question.get("created_at"), "action": action,
            "action_sha256": action_digest(action), "owner_stream_id": actor, "owner_generation": generation or None,
            "owner_epoch": 1, "permit_value": permit, "confirm_token": token, "terms": terms, "options": options,
            "answer": question.get("answer") if isinstance(question.get("answer"), dict) else None,
            "answer_identity": answer_identity(question) if question.get("state") in _ANSWERED else None,
        }

    def bind_tx(self, conn: sqlite3.Connection, key: str, template: dict[str, Any]) -> dict[str, Any]:
        """Persist one binding inside the caller's transaction; replay returns it unchanged."""
        existing = _load(conn, key)
        if existing is not None:
            if (existing["question_id"], existing["action_sha256"]) != (template["question_id"], template["action_sha256"]):
                raise VerbError("question_guard_conflict", "this action is already bound differently")
            return existing
        question_id = template["question_id"]
        others = _bindings_tx(conn, question_id)
        refusal = _bind_refusal(others, template)
        if refusal is not None:
            raise refusal
        predecessor = others[0][1]["action_sha256"] if others else None
        binding = {key_: template[key_] for key_ in (
            "schema", "question_id", "action", "action_sha256", "owner_stream_id", "owner_generation",
            "owner_epoch", "permit_value", "confirm_token", "terms", "options")}
        binding.update({"key": key, "predecessor_action_sha256": predecessor, "bound_at": _now(),
                        "decision": None, "transfers": []})
        if template.get("request_sha256"):
            binding["request_sha256"] = template["request_sha256"]
        if predecessor is not None:
            binding["permit_value"] = None  # a successor is released only by its own disposition
            binding["source_message_id"] = (template["answer"].get("source") or {}).get("message_id")
        _save(conn, key, binding)
        _save(conn, QUESTION_PREFIX + question_id, {"bindings": [k for k, _ in others] + [key]})
        return binding

    async def bind_refusal(self, template: dict[str, Any], *, routed: bool = True,
                           key: str | None = None) -> VerbError | None:
        """bind_tx's refusal for a new key, read without binding; bind_tx checks again.
        A binding that appeared under ``key`` meanwhile is left to bind_tx."""
        def op(conn: sqlite3.Connection) -> VerbError | None:
            if key is not None and _load(conn, key) is not None:
                return None
            return _bind_refusal(_bindings_tx(conn, template["question_id"]), template, routed=routed)
        return await self.write(op)

    @staticmethod
    def public(binding: dict[str, Any]) -> dict[str, Any]:
        decision = binding.get("decision") or {}
        return {"question_id": binding["question_id"], "action_sha256": binding["action_sha256"],
                "permit_value": binding.get("permit_value"),
                "predecessor_action_sha256": binding.get("predecessor_action_sha256"),
                "decision": decision.get("decision"), "basis": decision.get("basis")}

    # -- decisions: the one-way copy notifications.db -> sessions.db -------

    async def _write_decision(self, key: str, decision: dict[str, Any]) -> bool:
        """Write once, revalidating everything the decision was derived from."""
        written_at = _now()

        def op(conn: sqlite3.Connection) -> bool:
            conn.execute("BEGIN IMMEDIATE")
            try:
                binding = _load(conn, key)
                if (binding is None or binding.get("decision") is not None
                        or binding["question_id"] != decision.get("question_id")
                        or binding["action_sha256"] != decision.get("action_sha256")
                        or binding["owner_epoch"] != decision.get("owner_epoch")
                        or binding["owner_stream_id"] != decision.get("owner_stream_id")):
                    conn.rollback()
                    return False
                if decision.get("decision") == "permit" and any(
                        ((other or {}).get("decision") or {}).get("decision") == "permit"
                        for other in (_load(conn, k) for k in _index(conn, binding["question_id"]) if k != key)):
                    conn.rollback()
                    return False
                binding["decision"] = {**decision, "receipt_id": f"qg-{uuid.uuid4().hex}", "written_at": written_at}
                _save(conn, key, binding)
                if decision.get("decision") == "deny" and key.startswith(SCHEDULE_PREFIX):
                    conn.execute(
                        "UPDATE v2_schedules SET state='cancelled',terminal_at=?,updated_at=?,last_error_code=? "
                        "WHERE schedule_id=? AND state IN ('pending','retry_pending')",
                        (written_at, written_at, "question_denied", key[len(SCHEDULE_PREFIX):]))
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise
        return await self.write(op)

    async def _copy(self, key: str, binding: dict[str, Any], question: dict[str, Any] | None) -> int:
        """Copy one derived decision; a refused write re-reads the binding once (handoff or race)."""
        decision = derive(binding, question)
        if decision is None:
            return 0
        if await self._write_decision(key, decision):
            return 1
        current = await self._binding(key)
        if current is None or current.get("decision") is not None:
            return 0
        decision = derive(current, await self._question_for(current["question_id"]))
        return int(decision is not None and await self._write_decision(key, decision))

    async def reconcile_question(self, question_id: str) -> int:
        """Copy the committed answer's decision onto each undecided binding; returns writes."""
        written = 0
        for key, binding in await self.bindings_for(question_id):
            if binding.get("decision") is None:
                written += await self._copy(key, binding, await self._question_for(question_id))
        return written

    async def reconcile_pending(self) -> int:
        """The periodic pass: candidates come from a feature-read snapshot, so an
        unresolved binding costs no writer turn; only an actual copy writes, and it
        revalidates everything in its own transaction."""
        def op(conn):
            return [(row[0], json.loads(row[1])) for row in conn.execute(
                "SELECT k,v FROM kv WHERE (k GLOB ? OR k GLOB ?) AND json_extract(v,'$.decision') IS NULL "
                "ORDER BY k", (SCHEDULE_PREFIX + "*", SPAWN_PREFIX + "*")).fetchall()]
        candidates: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for key, binding in await self.store.read_feature(op):
            candidates.setdefault(binding["question_id"], []).append((key, binding))
        written = 0
        for question_id, bindings in sorted(candidates.items()):
            question = await self._question_for(question_id)
            for key, binding in bindings:
                written += await self._copy(key, binding, question)
        return written

    # -- enforcement -------------------------------------------------------

    @staticmethod
    def hold_tx(conn: sqlite3.Connection, schedule_id: str) -> list[str]:
        """The question reason that defers this schedule, read inside the caller's transaction."""
        binding = _load(conn, SCHEDULE_PREFIX + schedule_id)
        if binding is None:
            return []
        decision = binding.get("decision") or {}
        if decision.get("decision") == "permit" and decision.get("action_sha256") == binding["action_sha256"]:
            return []
        return ["question_denied" if decision.get("decision") == "deny" else "question_pending"]

    async def admit_spawn(self, msg: dict[str, Any]) -> None:
        """Refuse a guarded start until its committed decision permits it."""
        await self._admit_spawn(msg, early=False)

    async def early_refusal(self, msg: dict[str, Any]) -> VerbError | None:
        """The refusal admit_spawn would give, from local records and before routing, or
        None when only the full path can tell. It never binds: the first request binds
        after its target checks, so a correctable failure keeps the question
        (spec_pentacle__question_guard_before_reachability_probe_2026_12)."""
        try:
            await self._admit_spawn(msg, early=True)
        except VerbError as exc:
            return exc
        return None

    async def _admit_spawn(self, msg: dict[str, Any], *, early: bool) -> None:
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        question_id = str(msg.get("question_id") or "").strip()
        if not question_id and any(msg.get(field) is not None for field in GUARD_FIELDS):
            # A blank question, or guard terms without one, never starts unguarded.
            raise VerbError("question_guard_invalid", "a guarded start names one question; "
                            "an empty question or a permit or token without one is refused")
        if question_id:
            stable = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
            actor = str(auth.get("stream_id") or "") if auth.get("token_verified") is True else ""
            generation = str(auth.get("session_generation") or "")
            if not stable or not actor:
                raise VerbError("question_guard_invalid", "a guarded spawn needs a stable request and a seat owner")
            key = SPAWN_PREFIX + stable
            binding = await self._binding(key)
            # The request before routing, so an early retry can be matched exactly.
            request_sha = action_digest(logical_action(msg.get("_routing_wire", msg)))
            if binding is None:
                template = await self.prepare_binding(msg, actor=actor, generation=generation)
                if early:
                    # Only the routed request binds, and its successor check needs that digest.
                    refusal = await self.bind_refusal(template, routed=False, key=key)
                    if refusal is not None:
                        raise refusal
                    return
                template["request_sha256"] = request_sha

                def op(conn):
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        bound = self.bind_tx(conn, key, template)
                        conn.commit()
                        return bound
                    except Exception:
                        conn.rollback()
                        raise
                binding = await self.write(op)
            if early:
                # Only the same request, terms and owner is answered here; anything
                # else, or a binding without the request digest, takes the full path.
                if not (binding.get("schema") == SCHEMA and binding.get("request_sha256") == request_sha
                        and binding["question_id"] == question_id and binding.get("terms") == guard_terms(msg)
                        and _owned_by(binding, actor, generation)):
                    return
            else:
                # A retry, or a concurrent first request, must be the bound request exactly.
                if binding.get("schema") != SCHEMA:
                    raise VerbError("question_guard_conflict", "this start was bound before the guard covered "
                                    "its whole request; ask a new question", question_id=binding["question_id"])
                if (binding["question_id"] != question_id
                        or binding["action_sha256"] != action_digest(logical_action(msg))
                        or binding.get("terms") != guard_terms(msg)
                        or not _owned_by(binding, actor, generation)):
                    raise VerbError("question_guard_conflict", "this request is already bound to another action",
                                    question_id=binding["question_id"])
        else:
            match = _SCHEDULE_KEY.fullmatch(str(msg.get("idempotency_key") or ""))
            if not match or auth.get("service_actor") != SCHEDULER_ACTOR:
                # A bound request may not drop its question on retry, and only the
                # scheduler may use a guarded schedule's dispatch key.
                stable = str(msg.get("idempotency_key") or msg.get("request_id") or "").strip()
                keys = ([SPAWN_PREFIX + stable] if stable else []) + (
                    [SCHEDULE_PREFIX + match.group(1)] if match else [])
                bound = await self.store.read_feature(lambda conn: next(
                    (b for b in map(lambda k: _load(conn, k), keys) if b is not None), None)) if keys else None
                if bound is not None:
                    raise VerbError("question_guard_conflict",
                                    "this request is bound to a question; retry it with the same --question-id",
                                    question_id=bound["question_id"], action_sha256=bound["action_sha256"])
                return
            if early:
                return  # the scheduler's dispatch holds on its schedule's binding
            key = SCHEDULE_PREFIX + match.group(1)
            binding = await self._binding(key)
            if binding is None:
                return
        await self.reconcile_question(binding["question_id"])
        binding = await self._binding(key) or binding
        decision = binding.get("decision") or {}
        extra = {"question_id": binding["question_id"], "action_sha256": binding["action_sha256"]}
        if decision.get("decision") == "permit" and decision.get("action_sha256") == binding["action_sha256"]:
            return
        if decision.get("decision") == "deny":
            raise VerbError("question_denied", "the answer denied this action; it is not retryable as approved",
                            reasons=["question_denied"], **extra)
        raise VerbError("question_pending", "the guarding question is not answered with permission yet; "
                        "retry this same request later, or schedule it to wait durably",
                        retryable=True, reasons=["question_pending"], **extra)

    # -- answers: verify the chat source before card mutation ---------------

    async def _source_receipt(self, message_id: str) -> dict[str, Any] | None:
        def op(conn):
            rows = [dict(r) for r in conn.execute(
                "SELECT rowid AS seq,to_stream_id,request_id,optimistic_id,state,display_text,created_at,"
                "actor_trusted,meta_json FROM v2_send_receipts WHERE request_id=? OR optimistic_id=? ORDER BY rowid",
                (message_id, message_id)).fetchall()]
            return rows
        rows = await self.write(op)
        identities = {(r["to_stream_id"], r["request_id"]) for r in rows}
        if len(identities) != 1:
            return None  # unknown, or an ID that names two messages
        first, latest = rows[0], rows[-1]
        try:
            meta = json.loads(first.get("meta_json") or "{}")
        except ValueError:
            meta = {}
        return {"to_stream_id": first["to_stream_id"], "request_id": first["request_id"],
                "optimistic_id": first.get("optimistic_id"), "body": first["display_text"],
                "accepted_at": first["created_at"], "state": latest["state"],
                "operator": bool(first.get("actor_trusted")) and isinstance(meta.get("operator_ingress"), dict)}

    async def verify_answer(self, question: dict[str, Any], msg: dict[str, Any]) -> tuple[dict | None, str | None]:
        """Return ``(source, None)`` to record, ``(None, None)`` for an unguarded legacy answer, or an error."""
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        question_id = str(question.get("question_id") or "")
        claimed = msg.get("source_message_id")
        relay = auth.get("token_verified") is True and auth.get("operator_authenticated") is not True
        bindings = [b for _, b in await self.bindings_for(question_id)]
        if claimed is None:
            return None, ("answer_source_required" if bindings and relay else None)
        if not relay or not isinstance(claimed, str) or not claimed.strip():
            return None, "answer_source_unverified"
        receipt = await self._source_receipt(claimed)
        relay_stream = str(auth.get("stream_id") or "")
        stored_generation = str(question.get("producer_session_generation") or "")
        accepted, created = (_parse(receipt["accepted_at"]) if receipt else None), _parse(question.get("created_at"))
        if (receipt is None or not receipt["operator"] or receipt["state"] == "not_landed"
                or receipt["to_stream_id"] != relay_stream
                or question.get("producer_stream_id") != relay_stream
                or (stored_generation and str(auth.get("session_generation") or "") != stored_generation)
                or accepted is None or created is None or accepted <= created):
            return None, "answer_source_unverified"
        body = normalize(receipt["body"] or "")
        selections = msg.get("selections") if isinstance(msg.get("selections"), list) else None
        text = msg.get("text") if isinstance(msg.get("text"), str) else None
        if selections:
            if (text is not None and text.strip()) or len(selections) != 1:
                return None, "answer_source_mismatch"
            envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
            matches = {str(o["value"]) for o in envelope.get("options") or []
                       if isinstance(o, dict) and isinstance(o.get("value"), str)
                       and body in {normalize(str(o["value"])), normalize(str(o.get("label") or ""))}}
            matches |= {str(b["permit_value"]) for b in bindings
                        if b.get("confirm_token") and normalize(b["confirm_token"]) == body}
            if len(matches) > 1:
                return None, "answer_source_ambiguous"
            if matches != {str(selections[0])}:
                return None, "answer_source_mismatch"
            match = "selection"
        else:
            if text is None or not body or normalize(text) != body:
                return None, "answer_source_mismatch"
            match = "prose"
        source = {"message_id": receipt["request_id"], "body": receipt["body"], "to_stream_id": receipt["to_stream_id"],
                  "accepted_at": receipt["accepted_at"], "relay_stream_id": relay_stream,
                  "relay_generation": auth.get("session_generation"), "verified": True, "match": match}
        if claimed != receipt["request_id"]:
            source["alias"] = claimed
        return source, None

    # -- prose disposition ---------------------------------------------------

    async def disposition(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Record the asking owner's permit or deny for one bound action of a prose answer."""
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        question_id = str(msg.get("question_id") or "")
        digest = str(msg.get("action_sha256") or "")
        decision = msg.get("decision")
        reason = msg.get("reason")
        claimed = str(msg.get("source_message_id") or "")
        if decision not in {"permit", "deny"} or not isinstance(reason, str) or not reason.strip() or not claimed:
            raise VerbError("prompt_invalid", "disposition needs a source, an action digest, permit|deny and a reason")
        found = [(k, b) for k, b in await self.bindings_for(question_id) if b["action_sha256"] == digest]
        if not found:
            raise VerbError("disposition_mismatch", "no action with this digest is bound to the question")
        key, binding = found[0]
        actor = str(auth.get("stream_id") or "") if auth.get("token_verified") is True else ""

        def authorized(b: dict[str, Any]) -> bool:
            return _owned_by(b, actor, str(auth.get("session_generation") or ""))
        if not authorized(binding):
            raise VerbError("question_unauthorized", "only the current asking owner records a disposition")
        question = await self._question_for(question_id)
        answer = (question or {}).get("answer") if isinstance((question or {}).get("answer"), dict) else {}
        source = answer.get("source") if isinstance(answer.get("source"), dict) else {}
        if question is None or question.get("state") not in _ANSWERED or _prose(answer) is None:
            raise VerbError("disposition_not_prose", "a disposition applies only to a saved prose answer")
        operator_direct = answer.get("actor_class") == "direct_operator"
        if not (source.get("verified") is True or operator_direct):
            raise VerbError("disposition_not_prose", "the prose answer has no verified source")
        if claimed not in {source.get("message_id"), source.get("alias")} or (
                binding.get("source_message_id") and binding["source_message_id"] != source.get("message_id")):
            if not (operator_direct and not source and claimed == question.get("notification_id")):
                raise VerbError("disposition_mismatch", "the source is not the saved answer's source")
        identity = answer_identity(question)
        record = {"question_id": question_id, "action_sha256": digest, "decision": decision, "basis": "disposition",
                  "answer_identity": identity, "source_message_id": source.get("message_id") or claimed,
                  "owner_stream_id": binding["owner_stream_id"], "owner_epoch": binding["owner_epoch"],
                  "actor_stream_id": actor, "actor_generation": auth.get("session_generation"),
                  "reason": reason.strip()}
        existing = binding.get("decision")
        if existing is None and await self._write_decision(key, record):
            existing = (await self._binding(key) or {}).get("decision")
            return {"receipt": existing, "replayed": False}
        current = await self._binding(key) or binding
        existing = current.get("decision")
        if existing is None:
            if not authorized(current):
                raise VerbError("question_unauthorized", "the question moved to a successor")
            raise VerbError("disposition_stale", "the binding changed while recording; retry")
        same = {k: existing.get(k) for k in ("decision", "basis", "answer_identity", "action_sha256",
                                              "source_message_id", "actor_stream_id", "reason")}
        if same == {k: record.get(k) for k in same}:
            return {"receipt": existing, "replayed": True}
        raise VerbError("disposition_conflict", "a different decision is already recorded for this action")

    # -- handoff ----------------------------------------------------------------

    @staticmethod
    def _pending_owned(conn, stream_id, generation):
        for key, raw in conn.execute(
                "SELECT k,v FROM kv WHERE k GLOB ? OR k GLOB ?",
                (SCHEDULE_PREFIX + "*", SPAWN_PREFIX + "*")).fetchall():
            binding = json.loads(raw)
            if (binding.get("owner_stream_id") == stream_id and binding.get("decision") is None
                    and binding.get("owner_generation") in (None, "", generation)):
                yield key, binding

    async def pending_references(self, stream_id, generation):
        return await self.write(lambda conn: [
            {"question_id": b["question_id"], "action_sha256": b["action_sha256"]}
            for _, b in self._pending_owned(conn, stream_id, generation)])

    async def transfer_bindings(self, source: dict[str, Any], successor: dict[str, Any]) -> int:
        """Move undecided obligations to the verified successor and revoke the predecessor."""
        old, old_generation = str(source.get("stream_id") or ""), str(source.get("session_generation") or "")
        new, new_generation = str(successor.get("stream_id") or ""), str(successor.get("session_generation") or "")
        at = _now()

        def op(conn: sqlite3.Connection) -> int:
            conn.execute("BEGIN IMMEDIATE")
            try:
                moved = 0
                for key, binding in self._pending_owned(conn, old, old_generation):
                    transfer_binding_tx(conn, key, binding, old, old_generation, new, new_generation, at)
                    moved += 1
                conn.commit()
                return moved
            except Exception:
                conn.rollback()
                raise
        return await self.write(op)
