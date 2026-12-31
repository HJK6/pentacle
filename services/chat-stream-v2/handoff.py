"""Post-delivery custody. The spawn outcome is the only durable work record."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from contextlib import AsyncExitStack

log = logging.getLogger("chat_streamd_v2.handoff")
MAX_RETRIES = 3
STEPS = ("children", "prompts", "work_lanes", "watch_custody", "custody", "source_close", "authority_carry")
IDENTITY = (
    "host",
    "request_id",
    "key",
    "payload_hash",
    "predecessor",
    "source_generation",
    "successor",
    "successor_generation",
    "daemon",
    "authorization",
    "kind",
    "reparent_children",
)


class LostClaim(Exception):
    """A later revision owns the operation."""


class Stop(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def binding_digest(binding):
    if binding:
        return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def pending(msg, source, successor, generation, *, daemon, request_id, key, payload_hash, grant):
    auth = msg.get("_auth_context") or {}
    predecessor = msg["handoff_from_stream_id"]
    actor = auth.get("stream_id") if auth.get("token_verified") else None
    scheduled = auth.get("service_actor") == "daemon:scheduler"
    if scheduled:
        kind = "scheduled"
    elif actor == predecessor:
        kind = "self"
    elif actor:
        kind = "parent" if actor == (source or {}).get("parent_stream_id") else "manager"
    else:
        kind = "internal"
    return {
        **({"operation": msg["_thread_operation"]} if msg.get("_thread_operation") else {}),
        **({"assistant": True} if msg.get("_assistant_model") else {}),
        "state": "pending",
        "stage": "post_steps",
        "revision": 0,
        "retries": 0,
        "daemon": daemon,
        "host": successor.split(":", 1)[0],
        "key": key,
        "request_id": request_id,
        "payload_hash": payload_hash,
        "kind": kind,
        "predecessor": predecessor,
        "source_generation": (source or {}).get("session_generation"),
        "successor": successor,
        "successor_generation": generation,
        "authorization": {
            "actor": actor,
            "generation": auth.get("session_generation"),
            "scheduled_generation": auth.get("session_generation") if scheduled else None,
            "grant": grant,
        },
        "reparent_children": bool(msg.get("reparent_children", True)),
        "steps": {},
        "children_moved": 0,
        "prompts_moved": 0,
    }


def unfinished(receipt):
    return (
        receipt.get("state") in ("pending", "incomplete", "indeterminate")
        and receipt.get("recovery") != "manual"
    )


def proved(row, receipt):
    return (
        all(receipt.get(k) for k in IDENTITY if k != "reparent_children")
        and isinstance(receipt.get("revision"), int)
        and isinstance(receipt.get("steps"), dict)
        and isinstance(receipt.get("authorization"), dict)
        and isinstance(receipt.get("reparent_children"), bool)
        and isinstance(receipt.get("retries"), int)
        and receipt["kind"] in ("self", "parent", "scheduled", "manager", "internal")
        and receipt["host"] == row["host"]
        and receipt["request_id"] == row["request_id"]
        and receipt["key"] == row["idempotency_key"]
        and receipt["payload_hash"] == row["request_payload_hash"]
        and receipt["successor"] == f"{row['host']}:{row['session_name']}"
        and isinstance(receipt["predecessor"], str)
        and ":" in receipt["predecessor"]
        and receipt["predecessor"] != receipt["successor"]
    )


def advance_conn(conn, prior, **changes):
    """Compare the entire previous handoff and the enclosing delivery identity.

    This also runs *inside* the retirement, authority and re-key transactions.
    No other post-step can claim those effects without their committed proof.
    """
    host, name = prior["successor"].split(":", 1)
    row = conn.execute(
        "SELECT * FROM v2_spawn_outcomes WHERE host=? AND session_name=? "
        "AND request_id=? AND state='delivered'",
        (host, name, prior["request_id"]),
    ).fetchone()
    if not row or not unfinished(prior) or not proved(row, prior):
        raise LostClaim
    delivery = json.loads(row["delivery_receipt"])
    if delivery.get("handoff") != prior:
        raise LostClaim
    updated = {**prior, **changes, "revision": prior["revision"] + 1}
    if any(prior.get(k) != updated.get(k) for k in IDENTITY):
        raise LostClaim
    delivery["handoff"] = updated
    written = conn.execute(
        "UPDATE v2_spawn_outcomes SET delivery_receipt=? WHERE host=? AND session_name=? "
        "AND request_id=? AND state='delivered' AND delivery_receipt=?",
        (json.dumps(delivery), host, name, prior["request_id"], row["delivery_receipt"]),
    )
    if written.rowcount != 1:
        raise LostClaim
    return updated


def mark_closed_conn(conn, prior, stream, generation, closed_at):
    if (stream, generation) != (prior["predecessor"], prior["source_generation"]) or prior[
        "stage"
    ] != "source_close":
        raise LostClaim
    return advance_conn(
        conn,
        prior,
        stage="authority_carry",
        closed_at=closed_at,
        steps={**prior["steps"], "source_close": "done"},
    )


def candidates(conn, daemon):
    # The partial index on unfinished deliveries keeps the recurring read bounded.
    rows = conn.execute("SELECT * FROM v2_spawn_outcomes WHERE " + PENDING_SQL)
    for row in rows:
        receipt = json.loads(row["delivery_receipt"])["handoff"]
        if receipt.get("daemon", row["host"]) == daemon:
            yield dict(row), receipt


PENDING_SQL = """state='delivered'
        AND json_valid(delivery_receipt)
        AND json_extract(delivery_receipt,'$.handoff.state') IN ('pending','incomplete','indeterminate')
        AND json_extract(delivery_receipt,'$.handoff.recovery') IS NOT 'manual'"""


def manual(receipt, stage, code):
    return {
        **receipt,
        "state": "incomplete",
        "stage": stage,
        "error_code": code,
        "recovery": "manual",
        "next_action": "Have the desk inspect ownership with spawn-status using the original key. "
        "Preserve both generations.",
    }


def public(row):
    receipt = (row.get("delivery_receipt") or {}).get("handoff")
    if receipt and unfinished(receipt) and not proved(row, receipt):
        return manual(receipt, receipt.get("stage", "receipt"), "handoff_proof_missing")
    return receipt


def log_stop(result):
    log.warning(
        "handoff %s host=%s request=%s key=%s predecessor=%s successor=%s stage=%s code=%s",
        result.get("recovery"),
        result.get("host"),
        result.get("request_id"),
        result.get("key"),
        result.get("predecessor"),
        result.get("successor"),
        result.get("stage"),
        result.get("error_code"),
        extra={"subsystem": "lifecycle", "bug_ref": "operator_question_place_ownership"},
    )


class Operation:
    """One live owner, from publication through the conditional final write."""

    def __init__(self, ctl, receipt, *, recovering=False):
        self.ctl = ctl
        self.store = ctl.store
        self.sessions = ctl.sessions
        self.receipt = receipt
        self.recovering = recovering
        self.source = receipt["predecessor"]
        self.target = receipt["successor"]
        self.pair = (
            self.source,
            receipt.get("source_generation"),
            self.target,
            receipt.get("successor_generation"),
        )
        self.stage = "source"
        self.durable = "revision" in receipt
        self.decided = False

    async def current(self):
        row = await self.store.get_spawn_outcome(*self.target.split(":", 1))
        if row and row.get("request_id") == self.receipt["request_id"] and row["state"] == "delivered":
            current = public(row)
            if current and all(current.get(k) == self.receipt.get(k) for k in IDENTITY):
                return current
        return manual(self.receipt, "receipt", "handoff_proof_missing")

    async def advance(self, **changes):
        if not self.durable:
            self.receipt = {**self.receipt, **changes}
            return

        def write(conn):
            with conn:
                return advance_conn(conn, self.receipt, **changes)

        self.receipt = await self.store.submit(write)

    async def record_step(self, name, next_stage, **changes):
        await self.advance(stage=next_stage, steps={**self.receipt["steps"], name: "done"}, **changes)

    async def publish(self, **changes):
        result = {**self.receipt, **changes}
        if not self.durable:
            return result
        host, name = self.target.split(":", 1)
        return await self.store.record_handoff_outcome(
            host, name, self.receipt["request_id"], self.receipt, changes
        )

    async def reserved(self, target):
        """Only the successor this source generation reserved may take work or custody.

        A late stale candidate gets no authority first, then is closed through
        the normal session close under the lifecycle lock already held."""
        old, generation, new, successor_generation = self.pair
        record = await self.store.handoff_successor(old, str(generation or ""))
        if record is not None and (f"{record['host']}:{record['session_name']}",
                                   record["successor_generation"]) == (new, str(successor_generation or "")):
            return
        self.stage = "successor"
        await self.sessions._close_locked(*new.split(":", 1), reason="handoff_successor_stale",
                                          expected_generation=str(target.get("session_generation") or ""))
        raise Stop("handoff_successor_stale")

    async def validate(self, source, target):
        old, generation, new, successor_generation = self.pair
        if not source or not generation or source.get("session_generation") != generation:
            raise Stop("handoff_source_changed")
        if (
            not target
            or target.get("status") != "open"
            or target.get("session_generation") != successor_generation
        ):
            self.stage = "successor"
            raise Stop("handoff_successor_closed")
        await self.reserved(target)
        binding = self.receipt.get("authorization", {}).get("account_binding")
        if binding and binding_digest(target.get("account_binding")) != binding:
            self.stage = "binding"
            raise Stop("account_launch_binding_mismatch")
        for sid, gen in ((old, generation), (new, successor_generation)):
            if await self.store.transfer_authority_state(sid, gen):
                raise Stop("handoff_authority_lost")
        if not self.durable:
            if source["status"] != "open":
                raise Stop("handoff_source_closed")
            return
        r = self.receipt
        if r["daemon"] != self.sessions.local_host:
            raise Stop("handoff_not_authoritative")
        if source["status"] != "open" and not (self.decided and not r.get("closed_at")):
            if (
                source["status"] != "closed"
                or source.get("close_kind") != "handed_off"
                or not r.get("closed_at")
                or r["closed_at"] != source.get("closed_at")
                or any(r["steps"].get(step) != "done" for step in STEPS[:-1])
            ):
                raise Stop("handoff_retirement_unproved")
        elif source["status"] == "open" and r.get("closed_at"):
            raise Stop("handoff_source_changed")
        auth = r["authorization"]
        if self.decided:
            pass  # The stored decision outlives the caller that asked for it.
        elif r["kind"] == "scheduled" and auth.get("scheduled_generation") != generation:
            raise Stop("stale_owner_generation")
        elif r["kind"] in ("self", "scheduled"):
            if (auth.get("actor"), auth.get("generation")) != (old, generation):
                raise Stop("handoff_authority_lost")
        elif r["kind"] in ("parent", "manager"):
            actor = auth.get("actor")
            if not isinstance(actor, str) or ":" not in actor:
                raise Stop("handoff_authority_unproved")
            parent = await self.store.fetch_session(*actor.split(":", 1))
            if (
                not parent
                or parent["status"] != "open"
                or not auth.get("generation")
                or parent["session_generation"] != auth["generation"]
                or (r["kind"] == "parent" and source.get("parent_stream_id") != actor)
                or await self.store.transfer_authority_state(actor, auth["generation"])
            ):
                raise Stop("handoff_authority_lost")
            if r["kind"] == "manager":
                current = await self.store.lifecycle_authority_effective()
                if (current["holder_stream_id"], current["holder_generation"]) != (
                    actor,
                    auth["generation"],
                ) or current != auth.get("manager"):
                    raise Stop("handoff_authority_lost")
        elif self.recovering:
            raise Stop("handoff_authority_unproved")
        grant = auth.get("grant")
        if grant is None and self.sessions.assistant.protects(source):
            raise Stop("handoff_grant_unproved")
        if grant is not None:
            current = await self.store.lifecycle_authority_current()
            expected = r.get("carried_grant", grant)
            if current != expected:
                raise Stop("handoff_grant_changed")

    async def references(self, sid, generation):
        """Identifiers only. Never expose question text, permit values or wake bodies."""
        # These reads must agree with the held lifecycle locks and the
        # immediately preceding writes. Discovery alone uses the reader.
        reminders = await self.store.submit(
            lambda conn: [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM v2_watch_wake WHERE owner=? AND owner_generation=? ORDER BY id",
                    (sid, generation),
                )
            ]
        )
        refs = {"reminders": reminders}
        notify = getattr(self.ctl, "consent_notify", None)
        if notify is not None:
            refs.update(await notify.handoff_references(sid, generation))
        return refs

    async def capture(self):
        # Save source references before any effect. An intervening successor
        # close can expire a question before the next reconciliation pass.
        affected = dict(self.receipt.get("affected", {}))
        current = await self.references(*self.pair[:2])
        for name, values in current.items():
            previous = affected.get(name, [])
            affected[name] = previous + [v for v in values if v not in previous]
        # Only cards awaiting publication can be replayed. A later interruption
        # at watch custody must not announce an already completed move again.
        pending = self.receipt.get("pending_cards", []) + current.get("questions", [])
        await self.advance(affected=affected, pending_cards=list(dict.fromkeys(pending)))

    async def inventory(self):
        owners = {}
        affected = self.receipt.get("affected", {})
        for sid, generation in (self.pair[:2], self.pair[2:]):
            entry = {"generation": generation}
            for name, values in (await self.references(sid, generation)).items():
                if sid == self.target:
                    values = [v for v in values if v in affected.get(name, [])]
                entry[name] = values
            owners[sid] = entry
        return owners

    def thread_guard(self):
        gate = getattr(self.ctl, "thread_gate", None)
        return {"guard": lambda conn: gate.guard_move(conn, self.receipt)} if gate else {}

    async def move(self, source, target):
        """All writers select current source ownership, including late arrivals."""
        await self.move_chat("children")
        r = self.receipt
        if self.durable:
            self.stage = "inventory"
            await self.capture()
        self.stage = "watch_custody"

        def persist_mapping(conn, changes):
            return advance_conn(conn, self.receipt, rekeyed=self.receipt.get("rekeyed", []) + changes)

        updated = await self.store.prepare_handoff_watches(
            *self.pair, record=persist_mapping if self.recovering and r.get("collision") else None
        )
        if updated:
            self.receipt = updated

        self.stage = "children"
        count = 0
        if r["reparent_children"]:
            count = await self.sessions.reparent_children(self.source, self.target)
        await self.record_step("children", "prompts", children_moved=r["children_moved"] + count)
        async with self.sessions._graph_lock:
            self.stage = "preservation"
            await self.store.work_lane_handoff(self.source, self.target, check_only=True, **self.thread_guard())
            await self.sessions._guard_child_preservation(self.source)
            self.stage = "watch_custody"
            await self.store.prepare_handoff_watches(*self.pair)
            self.stage = "prompts"
            notify = getattr(self.ctl, "consent_notify", None)
            pending = r.get("pending_cards") if self.recovering else None
            options = {"recover_questions": frozenset(pending)} if pending else {}
            count = await notify.transfer_questions_for_handoff(source, target, **options) if notify else 0
            await self.record_step("prompts", "work_lanes", prompts_moved=r["prompts_moved"] + count,
                                   pending_cards=[])
            self.stage = "work_lanes"
            lanes = await self.store.work_lane_handoff(self.source, self.target, **self.thread_guard())
            await self.record_step(
                "work_lanes",
                "watch_custody",
                work_lanes_moved=r.get("work_lanes_moved", 0) + len(lanes),
                lane_ids=r.get("lane_ids", []) + [lane["lane_id"] for lane in lanes],
            )
            self.stage = "watch_custody"
            count = await self.store.transfer_watch_custody(*self.pair, defer_notices=True)
            await self.record_step(
                "watch_custody", "custody", watches_moved=r.get("watches_moved", 0) + count
            )
            self.stage = "custody"
            owned = await notify.questions_owned_by(*self.pair[2:]) if notify else frozenset()
            prior = self.receipt

            def record_custody(conn, moved):
                # Once moved, the rows no longer match a source-side retry.
                # A lost receipt comparison must roll back the moves as well.
                return advance_conn(
                    conn, prior, stage="source_close", steps={**prior["steps"], "custody": "done"},
                    notices_moved=prior.get("notices_moved", 0) + moved["notices_moved"],
                    holds_moved=prior.get("holds_moved", 0) + moved["holds_moved"],
                    notice_ids=prior.get("notice_ids", []) + moved["notice_ids"],
                    hold_ids=prior.get("hold_ids", []) + moved["hold_ids"],
                )

            if self.durable:
                moved = await self.store.handoff_custody_move(*self.pair, owned, record=record_custody)
                self.receipt = moved["receipt"]
            else:
                moved = await self.store.handoff_custody_move(*self.pair, owned)
                await self.record_step("custody", "source_close", **moved)
            self.stage = "source_close"
            if self.durable:
                owners = await self.inventory()
                # A transfer can commit before its await returns. Recover
                # counts for those IDs even when the next move finds zero.
                await self.advance(
                    owners=owners,
                    prompts_moved=max(
                        self.receipt["prompts_moved"], len(owners[self.target].get("questions", []))
                    ),
                    watches_moved=max(self.receipt["watches_moved"], len(owners[self.target]["reminders"])),
                )
                source = await self.store.fetch_session(*self.source.split(":", 1))
                target = await self.store.fetch_session(*self.target.split(":", 1))
                await self.validate(source, target)
            self.sessions.assistant.guard_close(source, "handed_off")
            closed = await self.sessions._close_locked(
                *self.source.split(":", 1),
                reason="handed_off",
                close_kind="handed_off",
                expected_generation=self.pair[1],
                attribution={"handoff_receipt": self.receipt} if self.durable else None,
            )
            if any(closed.get(k) for k in ("failed", "stale_generation", "already_closed")):
                raise Stop("handoff_source_not_closed")
            if self.durable:
                self.receipt = await self.current()
                if not self.receipt.get("closed_at"):
                    raise Stop("handoff_retirement_unproved")

    async def move_chat(self, next_stage):
        """The chat of the assistant moves first. A refusal here leaves everything with the present assistant."""
        if self.receipt.get("assistant") and self.receipt["steps"].get("assistant") != "done":
            self.stage = "assistant"
            async with self.sessions._graph_lock:
                await self.store.work_lane_handoff(self.source, self.target, check_only=True, **self.thread_guard())
            await self.ctl.assistant_model.move(self.receipt)
            await self.record_step("assistant", next_stage)

    async def adopt(self):
        """The predecessor died before its replacement. Its thread and waiting notices still move once."""
        await self.move_chat("work_lanes")
        self.stage = "work_lanes"
        await self.store.work_lane_handoff(self.source, self.target, **self.thread_guard())
        self.stage = "custody"
        await self.store.handoff_custody_move(*self.pair)

    async def carry(self, source, policy):
        self.stage = "authority_carry"
        if self.receipt["steps"].get(self.stage) == "done":
            return
        if policy and policy.protects(source):
            grant = await self.store.lifecycle_authority_current()
            if (grant["stream_id"], grant["session_generation"]) == self.pair[:2]:
                moved = await self.store.lifecycle_authority_carry_on_handoff(
                    *self.pair, policy.role, **({"handoff": self.receipt} if self.durable else {})
                )
                if self.durable:
                    self.receipt = await self.current()
                if moved:
                    await self.ctl.hooks.on_authority_carried(
                        moved, self.target, self.receipt["kind"] == "scheduled"
                    )
                elif self.durable and self.receipt["steps"].get(self.stage) != "done":
                    raise Stop("handoff_grant_unconfirmed")
        if self.receipt["steps"].get(self.stage) != "done":
            await self.record_step(self.stage, "receipt")

    async def execute(self, msg=None):
        policy = getattr(self.sessions, "assistant", None)
        held = self.ctl._handoff_fences.get(asyncio.current_task())
        async with AsyncExitStack() as locks:
            if self.receipt.get("assistant"):
                # Writers of the binding take this gate first. A host transfer can hold it and wait for this start.
                async with asyncio.timeout(30):
                    await locks.enter_async_context(self.store.front_desk_fence())
            if not held and policy:
                await locks.enter_async_context(policy.authority_lock)
            for sid in sorted({self.source, self.target}):
                if not held or sid != held[0]:
                    await locks.enter_async_context(self.sessions._lifecycle_lock(*sid.split(":", 1)))
            if self.durable:
                current = await self.current()
                if current != self.receipt:
                    return current
            source = await self.store.fetch_session(*self.source.split(":", 1))
            target = await self.store.fetch_session(*self.target.split(":", 1))
            if msg is not None:
                generation = self.ctl._scheduled_handoff_generation(msg, source, policy)
                if held and held != (self.source, generation):
                    raise Stop("stale_owner_generation")
            try:
                await self.validate(source, target)
                if self.recovering:
                    if self.receipt["retries"] >= MAX_RETRIES:
                        self.stage = self.receipt["stage"]
                        raise Stop("handoff_retry_limit")
                    await self.advance(
                        state="pending",
                        recovery="active",
                        retries=self.receipt["retries"] + 1,
                        error_code=None,
                        next_action=None,
                    )
                if source["status"] == "open":
                    await self.move(source, target)
                elif not self.receipt.get("closed_at"):
                    await self.adopt()
                await self.carry(source, policy)
            except LostClaim:
                raise
            except Exception as exc:  # noqa: BLE001 - classify all post-delivery failures without spawn rollback
                return await self.failure(exc)
            self.stage = "receipt"
            return await self.publish(
                state="complete", stage="complete", recovery="complete", error_code=None, next_action=None
            )

    async def failure(self, exc):
        code = getattr(exc, "code", "handoff_post_step_failed")
        collision = code == "watch_request_conflict"
        transient = self.stage not in ("source", "preservation", "source_close", "authority_carry") and (
            isinstance(exc, TimeoutError)
            or getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        )
        result = manual(self.receipt, self.stage, code)
        if not self.durable:
            result.update(error=str(exc)[:300], **getattr(exc, "extra", {}))
        if (collision or transient) and self.receipt.get("retries", 0) < MAX_RETRIES:
            result.update(
                recovery="retryable",
                collision=collision or self.receipt.get("collision", False),
                next_action="Daemon will resume this handoff with the same key. Check spawn-status.",
            )
        if self.durable:
            try:
                owners = result["owners"] = await self.inventory()
                # Keep a terminal question's exact last producer visible even
                # if normal close/expiry has removed it from the open list.
                notify = getattr(self.ctl, "consent_notify", None)
                for qid in self.receipt.get("affected", {}).get("questions", []):
                    if any(qid in entry.get("questions", []) for entry in owners.values()):
                        continue
                    result.setdefault("question_history", {})[qid] = (
                        await notify.handoff_question_state(qid) if notify else None
                    )
            except Exception:
                log.exception("Handoff inventory unavailable for %s", self.target)
                result = manual(result, self.stage, "handoff_inventory_unconfirmed")
        log_stop(result)
        return await self.publish(**result)

    async def run(self, msg=None):
        result = await self._run(msg)
        if result.get("assistant") and self.ctl.assistant_model is not None:
            # The binding says whether the chat moved, also when a step after it could not be recorded.
            await self.ctl.assistant_model.moved(result)
        return result

    async def _run(self, msg):
        gate = getattr(self.ctl, "thread_gate", None)
        try:
            # A thread's lead moves only after its successor has confirmed.
            try:
                decision = await gate.decided(self.receipt) if gate else None
            except Stop as exc:
                self.stage = "confirm"
                return await self.failure(exc)
            if decision is False:
                return {**self.receipt, "stage": "confirm"}
            self.decided = decision is True or bool(self.receipt.get("assistant"))
            return await self.execute(msg)
        except LostClaim:
            return await self.current()
        except Exception as exc:
            if not self.durable:
                raise
            # A durable close or grant may have committed before its await
            # failed. Never overwrite that revision or enter spawn rollback.
            log.exception("Handoff receipt unconfirmed for %s", self.target)
            try:
                current = await self.current()
                if current != self.receipt:
                    return current
            except Exception:
                log.exception("Handoff readback unavailable for %s", self.target)
            return {
                **self.receipt,
                "state": "indeterminate",
                "stage": "receipt",
                "error_code": getattr(exc, "code", "handoff_receipt_unconfirmed"),
                "next_action": "Check spawn-status with the original key. Do not respawn.",
            }


async def ledger_blocks_handoff(ctl):
    return ctl.start_threads is not None and await ctl.start_threads.ledger.handoff_blocked()


async def recover(ctl, receipt, *, caller=False):
    """Claim only in this daemon. A crash leaves the durable revision resumable."""
    key = receipt["host"], receipt["key"]
    if key in ctl._handoffs or not unfinished(receipt):
        return receipt
    if receipt["daemon"] != ctl.sessions.local_host:
        return receipt
    # Leave the durable revision and retry count untouched for a healthy boot.
    if await ledger_blocks_handoff(ctl) or key in ctl._handoffs:
        return receipt
    if caller:
        # An unchanged hash authenticates the original request. It does
        # not prove that a former parent is still allowed to resume it.
        source = await ctl.store.fetch_session(*receipt["predecessor"].split(":", 1))
        if (
            not source
            or source["status"] != "open"
            or source["session_generation"] != receipt["source_generation"]
            or (
                receipt["kind"] == "parent"
                and source.get("parent_stream_id") != receipt["authorization"]["actor"]
            )
        ):
            return receipt
        if key in ctl._handoffs:
            return receipt
    operation = Operation(ctl, receipt, recovering=True)
    ctl._handoffs[key] = operation
    try:
        async with AsyncExitStack() as stack:
            if not caller:
                auth = receipt["authorization"]
                actor_lock = getattr(ctl.sessions, "actor_effect_lock", None)
                if actor_lock and auth.get("actor") and auth.get("generation"):
                    await stack.enter_async_context(actor_lock((auth["actor"], auth["generation"])))
                if receipt["authorization"].get("grant") is not None:
                    await stack.enter_async_context(ctl.sessions.assistant.lock)
            return await operation.run()
    finally:
        del ctl._handoffs[key]
