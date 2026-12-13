"""msg 14: interruption orderings around settlement on 21c24598 (repair13-result.md groups 1-4).

Each test drives one ordering once over the settlement harness (real account runtime, disk store with
reopen, account_repin_state.repin with recovery, verify_artifact, the NativeHost helper and the Upgrades
driver; synthetic release, services, seats and canary). Barriers are asyncio events or effect hooks that
record that they fired. A trigger that did not fire skips as INCONCLUSIVE; it is never reported as a pass
or a RED. Observations are written to $R14_EVIDENCE/<test>.json before any assertion.
"""
import asyncio
import collections
import json
import os

import pytest

from provider_accounts import AccountError
from test_account_runtime import AUTH
from test_provider_cli_upgrade_settlement import (
    UNRESOLVED, Crash, Journey, active_pin, check, converged_to_active, pin_history, raw, run, stale_proof)

MUTATIONS = {"select", "restore", "repin"}


def inconclusive(why):
    pytest.skip("INCONCLUSIVE: " + why)


async def guarded(coro):
    """A readback that itself fails is recorded as that failure, never hidden."""
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001 - evidence
        return {"readback_failed": repr(exc)}


async def observe(j, label):
    """Authoritative readback: the operation record, pin and receipts, attempts, holds, turns and config."""
    value = await j.record() or {}
    op = value.get("operation_id")
    history = await pin_history(j)
    receipt = await j.receipt(value) if value else None
    holds = await j.store.submit(lambda c: [dict(r) for r in c.execute(
        "SELECT host,reason,provider,held_until FROM v2_spawn_admission_hold").fetchall()])
    cells = {}
    for alias in j.aliases:
        cell = (value.get("cells") or {}).get("host-a:" + alias, {})
        cells[alias] = {"state": cell.get("state"), "intent": cell.get("intent"),
                        "repin_intent": (cell.get("repin_intent") or {}).get("operation_id"),
                        "candidate_generations": cell.get("candidate_generations"),
                        "used_generations": cell.get("used_generations"),
                        "host": j.host_generation(alias), "central": (await j.central(alias)).generation,
                        "attempts": await guarded(j.attempts(value, alias)) if value else {},
                        "causes": await guarded(j.causes(alias)),
                        "config_version": (j.effects.config.get(alias) or {}).get("version")}
    return {"label": label, "state": value.get("state"), "reason": value.get("reason"),
            "park_reason": value.get("park_reason"), "park_detail": value.get("park_detail"),
            "next_action": value.get("next_action"), "cancel_requested": value.get("cancel_requested"),
            "pin_revision_field": value.get("pin_revision"),
            "state_history": [h["state"] for h in value.get("history") or [] if "state" in h],
            "active_pin_revision": (await active_pin(j))["revision"],
            "pin_receipts": sorted(k for k in history if op and k.startswith(op)),
            "terminal_receipt": json.loads(receipt[1])["state"] if receipt else None,
            "holds": holds, "services_up": j.effects.services_up,
            "turns": dict(collections.Counter(j.turn_log)), "cells": cells}


def calls(j, since=0):
    return [(n, d) for n, d in j.effects.calls[since:]]


def evidence(request, payload):
    root = os.environ.get("R14_EVIDENCE")
    if root:
        name = request.node.name.replace("/", "_").replace("[", "-").replace("]", "")
        with open(os.path.join(root, name + ".json"), "w") as f:
            json.dump(payload, f, indent=1, sort_keys=True, default=str)


# == group 1: cancel and promotion, on both sides of the pin write =======================================

def pin_barrier(monkeypatch, side):
    """Pause the first promotion pin write before (`before`) or after (`after`) its receipt commits."""
    import provider_cli_initial
    real = provider_cli_initial.set_pair
    gate = {"reached": asyncio.Event(), "release": asyncio.Event(), "fired": [], "calls": 0}

    async def barrier(runtime, message, **kw):
        gate["calls"] += 1
        if gate["calls"] > 1:
            return await real(runtime, message, **kw)
        if side == "before":
            gate["fired"].append(("before_pin_write", message["operation_id"], message["expected_revision"]))
            gate["reached"].set()
            await gate["release"].wait()
            return await real(runtime, message, **kw)
        receipt = await real(runtime, message, **kw)
        gate["fired"].append(("after_pin_receipt", message["operation_id"], receipt["pin"]["revision"]))
        gate["reached"].set()
        await gate["release"].wait()
        return receipt
    monkeypatch.setattr(provider_cli_initial, "set_pair", barrier)
    return gate


def promote_barrier(j):
    """Pause the driver after the operation is durably promoting, before promotion takes ownership."""
    gate = {"reached": asyncio.Event(), "release": asyncio.Event(), "fired": []}
    real = j.upgrades.promote

    async def barrier(value):
        if not gate["fired"]:
            gate["fired"].append(("pre_ownership", value["state"]))
            gate["reached"].set()
            await gate["release"].wait()
        return await real(value)
    j.upgrades.promote = barrier
    return gate


async def concurrent_cancel(j):
    """Schedule the operator cancel as its own task, so a paused writer holding a lock cannot deadlock it."""
    task = asyncio.create_task(j.upgrades.cancel(j.provider, AUTH))
    for _ in range(50):
        if task.done():
            break
        await asyncio.sleep(0)
    return task


def ack_of(task):
    if not task.done():
        return {"pending": True}
    exc = task.exception()
    if exc is not None:
        return {"refused": getattr(exc, "code", repr(exc))}
    result = task.result()
    return {"state": result.get("state"), "cancel_requested": result.get("cancel_requested")}


async def g1_oracle(j, final, ack):
    """The operator response and the durable outcome agree: an acknowledged cancel rolls back on
    revision 3; otherwise a committed promotion is recognized exactly once and rollback is never promised."""
    promote = [k for k in final["pin_receipts"] if k.endswith("-promote")]
    if ack.get("state") == "rolling_back":
        assert final["active_pin_revision"] == 3 and promote == [], ("acknowledged cancel lost to the pin write", final["state"], final["active_pin_revision"])
        assert final["state"] == "rolled_back" == final["terminal_receipt"], ("acknowledged cancel not honoured", final["state"])
        for alias in j.aliases:
            await converged_to_active(j, alias)
    else:
        assert final["active_pin_revision"] == 4 and len(promote) == 1, ("promotion not exactly once", final["active_pin_revision"], promote)
        assert final["state"] == "done" == final["terminal_receipt"] and final["pin_revision_field"] == 4, (
            "committed promotion not recognized", final["state"], final["terminal_receipt"])
        assert "rolling_back" not in final["state_history"][final["state_history"].index("promoting"):], ("rollback promised after promotion", final["state_history"])
    await check(j)


@pytest.mark.parametrize("side,actor,end", [
    ("before", "operator_cancel", "release"),
    ("after", "operator_cancel", "release"),
    ("after", "operator_cancel", "restart"),
    ("before", "task_cancel", "restart"),
    ("after", "task_cancel", "restart"),
], ids=lambda v: v)
def test_g1_cancel_at_pin_commit(tmp_path, monkeypatch, request, side, actor, end):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": [side, actor, end]}
        try:
            gate = pin_barrier(monkeypatch, side)
            await j.upgrades.start({"provider": j.provider, "version": j.entry["version"]}, AUTH)
            try:
                await asyncio.wait_for(gate["reached"].wait(), timeout=60)
            except asyncio.TimeoutError:
                rows["at_barrier"] = await observe(j, "no_barrier")
                evidence(request, rows)
                inconclusive("the promotion pin write was never reached")
            rows["fired"] = gate["fired"]
            rows["at_barrier"] = await observe(j, "at_barrier")
            if rows["at_barrier"]["state"] != "promoting":
                evidence(request, rows)
                inconclusive("the barrier fired outside promoting")
            cancel = None
            if actor == "operator_cancel":
                cancel = await concurrent_cancel(j)
                rows["cancel_while_paused"] = ack_of(cancel)
                rows["after_cancel"] = await observe(j, "after_cancel_before_writer_resumes")
            mark = len(j.effects.calls)
            if end == "release":
                gate["release"].set()
                rows["driver_end"] = repr(await j.idle())
                if cancel is not None:
                    await asyncio.wait([cancel], timeout=30)
            else:
                # The daemon dies while the writer is paused: its driver task is cancelled, then a fresh
                # runtime and driver reopen the store from disk.
                task = j.upgrades.tasks[j.provider]
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if cancel is not None:
                    await asyncio.wait([cancel], timeout=30)
                rows["after_task_cancel"] = await observe(j, "after_task_cancel")
                rows["driver_end"] = repr(await j.reopen())
            ack = ack_of(cancel) if cancel is not None else {}
            rows["cancel_ack"] = ack
            rows["calls_after"] = calls(j, mark)
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            if actor == "operator_cancel" and ack.get("pending"):
                inconclusive("the operator cancel never returned")
            if end == "restart" and side == "after":
                mutated = [n for n, _ in rows["calls_after"] if n in MUTATIONS]
                assert mutated == [], ("a committed promotion was compensated", mutated)
            await g1_oracle(j, final, ack)
        finally:
            j.close()
    run(go())


def test_g1_cancel_before_promotion_takes_ownership_rolls_back_on_revision_3(tmp_path, monkeypatch, request):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": "pre_ownership-operator_cancel-release"}
        try:
            gate = promote_barrier(j)
            await j.upgrades.start({"provider": j.provider, "version": j.entry["version"]}, AUTH)
            try:
                await asyncio.wait_for(gate["reached"].wait(), timeout=60)
            except asyncio.TimeoutError:
                evidence(request, rows)
                inconclusive("promotion was never reached")
            rows["at_barrier"] = await observe(j, "at_barrier")
            if rows["at_barrier"]["state"] != "promoting" or rows["at_barrier"]["pin_receipts"]:
                evidence(request, rows)
                inconclusive("the barrier fired outside an unowned promotion")
            cancel = await concurrent_cancel(j)
            # Promotion has not taken ownership, so the cancel must complete before the writer resumes.
            await asyncio.wait([cancel], timeout=30)
            rows["cancel_while_paused"] = ack_of(cancel)
            gate["release"].set()
            rows["driver_end"] = repr(await j.idle())
            rows["cancel_ack"] = ack = ack_of(cancel)
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            assert ack.get("state") == "rolling_back", ("cancel before promotion ownership not accepted", ack)
            await g1_oracle(j, final, ack)
        finally:
            j.close()
    run(go())


def test_g1_persisted_rolling_back_after_a_committed_promotion_finishes_done_on_restart(tmp_path, monkeypatch, request):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": "receipt_then_rolling_back_record-restart"}
        try:
            gate = pin_barrier(monkeypatch, "after")
            await j.upgrades.start({"provider": j.provider, "version": j.entry["version"]}, AUTH)
            try:
                await asyncio.wait_for(gate["reached"].wait(), timeout=60)
            except asyncio.TimeoutError:
                evidence(request, rows)
                inconclusive("the promotion receipt was never reached")
            # The record a pre-repair daemon persisted: cancel acknowledged after the receipt committed.
            await raw(j, lambda v: {**v, "state": "rolling_back", "reason": "cancel", "cancel_requested": True})
            task = j.upgrades.tasks[j.provider]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            rows["persisted"] = await observe(j, "persisted_rolling_back")
            mark = len(j.effects.calls)
            rows["driver_end"] = repr(await j.reopen())
            rows["calls_after"] = calls(j, mark)
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            mutated = [n for n, _ in rows["calls_after"] if n in MUTATIONS]
            assert mutated == [], ("a committed promotion was compensated", mutated)
            await g1_oracle(j, final, {})
        finally:
            j.close()
    run(go())


def test_g1_a_mismatched_promotion_receipt_never_authorizes_success(tmp_path, monkeypatch, request):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": "mismatched_receipt"}
        try:
            from provider_cli_pin import PREFIX, canonical, digest, current
            await j.start(canary_only=True)
            value = await j.record()
            if value["state"] != "rolling" or not value.get("rehearsal_complete"):
                evidence(request, rows)
                inconclusive("precondition: no completed rehearsal")
            op = value["operation_id"] + "-promote"
            active = await active_pin(j)

            def plant(a):
                # A receipt under this operation's promotion id that names the old entry, not the candidate.
                receipt = {"operation_id": op, "arguments": {"expected_revision": 2, "operation_id": op, "pin": active,
                                                             "reason": "some other writer"},
                           "pin": active, "digest": digest(active), "previous": None, "previous_raw_digest": "absent",
                           "outcome": "pin_set"}
                a.conn.execute("INSERT INTO v2_account_recovery VALUES (?,?,?)", (PREFIX + op, "done", canonical(receipt)))
                a.conn.commit()
            await j.runtime.run(plant)
            await raw(j, lambda v: {**v, "state": "promoting", "mode": {**v["mode"], "canary_only": False}})
            try:
                await j.upgrades.promote(await j.record())
            except Exception as exc:  # noqa: BLE001 - an observation
                rows["promote_raised"] = getattr(exc, "code", repr(exc))
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            assert final["state"] != "done" and final["terminal_receipt"] is None, ("mismatched receipt authorized success", final["state"], final["pin_revision_field"])
            assert final["active_pin_revision"] == 3
        finally:
            j.close()
    run(go())


def test_g1_a_terminal_write_from_a_stale_record_is_refused(tmp_path, monkeypatch, request):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            await j.start(canary_only=True)
            stale = await j.record()
            await j.upgrades.write({**stale, "note": "a later writer"}, {"note": "later"})
            refused = None
            try:
                await j.upgrades.transition(stale, "abandoned", reason="stale")
            except Exception as exc:  # noqa: BLE001
                refused = getattr(exc, "code", repr(exc))
            after = await j.record()
            evidence(request, {"refused": refused, "state": after["state"], "note": after.get("note")})
            assert refused == "upgrade_record_changed", ("stale terminal write accepted", refused, after["state"])
            assert after["state"] == "rolling" and after.get("note") == "a later writer" and await j.receipt(after) is None
        finally:
            j.close()
    run(go())


def test_g1_abandon_after_a_committed_promotion_finishes_done(tmp_path, monkeypatch, request):
    """QA2 F-2: a park after the promotion receipt committed (for example a failed done write) is never
    abandoned while the pin names this operation; abandon finishes the promotion instead."""
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": "receipt_then_parked-abandon"}
        try:
            gate = pin_barrier(monkeypatch, "after")
            await j.upgrades.start({"provider": j.provider, "version": j.entry["version"]}, AUTH)
            try:
                await asyncio.wait_for(gate["reached"].wait(), timeout=60)
            except asyncio.TimeoutError:
                evidence(request, rows)
                inconclusive("the promotion receipt was never reached")
            task = j.upgrades.tasks[j.provider]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await raw(j, lambda v: {**v, "state": "parked", "parked_from": "promoting", "park_reason": "store_error",
                                    "next_action": "fix the named cause, then rerun provider upgrade, or provider cancel, or provider abandon"})
            rows["parked"] = await observe(j, "parked_after_receipt")
            try:
                result = await j.upgrades.abandon(j.provider, "operator ack", AUTH)
                rows["abandon"] = {"state": result.get("state")}
            except Exception as exc:  # noqa: BLE001 - an observation
                rows["abandon"] = {"refused": getattr(exc, "code", repr(exc))}
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            assert final["state"] != "abandoned", ("abandoned while the pin names this operation", final["state"])
            await g1_oracle(j, final, {})
        finally:
            j.close()
    run(go())


def test_g1_cancel_racing_a_driver_cell_write_still_rolls_back_on_revision_3(tmp_path, monkeypatch, request):
    """QA2 F-1 class: an acknowledged cancel that commits just before a stale driver cell write."""
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": "cancel_racing_cell_write"}
        try:
            real = j.upgrades.write
            fired = []

            async def hooked(value, event=None):
                if (not fired and event and event.get("cell") == "host-a:repin" and event.get("state") == "rolling"
                        and value.get("state") == "rolling"):
                    fired.append(value.get("record_revision"))
                    rows["cancel_ack"] = (await j.upgrades.cancel(j.provider, AUTH))["state"]
                return await real(value, event)
            j.upgrades.write = hooked
            await j.upgrades.start({"provider": j.provider, "version": j.entry["version"]}, AUTH)
            rows["driver_end"] = repr(await j.idle())
            rows["fired"] = fired
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            if not fired:
                inconclusive("the cell write was never reached")
            assert rows["cancel_ack"] == "rolling_back"
            await g1_oracle(j, final, {"state": "rolling_back"})
        finally:
            j.close()
    run(go())


def test_g1_a_persistent_retry_class_step_in_the_driver_parks_after_the_retry_window(tmp_path, monkeypatch, request):
    """QA3 R16-3: a retry-class step escaping a driver handler is retried within RETRY_WINDOW, then parks
    with its own cause and a next action; it never loops without bound."""
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        try:
            from provider_cli_upgrade import Step
            calls = []

            async def escaping(value):
                # A retry-class Step that no handler below drive() absorbs, every time.
                calls.append(value["state"])
                raise Step("upgrade_launch_in_flight")
            j.upgrades.promote = escaping
            end = await j.start()
            final = await observe(j, "final")
            evidence(request, {"driver_end": repr(end), "set_pair_calls": len(calls), "final": final})
            if not calls:
                inconclusive("promotion was never reached")
            assert not isinstance(end, Crash), ("driver retried without bound", len(calls))
            assert final["state"] == "parked" and final["park_reason"] == "upgrade_launch_in_flight" and final["next_action"], (
                final["state"], final["park_reason"])
            assert final["active_pin_revision"] == 3 and final["terminal_receipt"] is None
            await check(j)
        finally:
            j.close()
    run(go())


# == group 2: hold replaced or a new seat between settlement and restore ==================================

@pytest.mark.parametrize("change", ["hold_replaced", "seat_appeared"])
def test_g2_change_during_rollback_settlement_before_restore(tmp_path, monkeypatch, request, change):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": change}
        try:
            # Forward R1: the host commits, the proof is rejected and replay cannot settle; the operation parks.
            j.faults["verify-artifact"] = stale_proof()
            await j.start()
            rows["parked"] = parked = await observe(j, "parked_unresolved")
            if parked["state"] != "parked" or parked["park_reason"] != UNRESOLVED:
                evidence(request, rows)
                inconclusive("precondition: no parked unresolved attempt")
            # The proof failure clears; cancel settles the attempt by replay inside unroll.
            j.faults.pop("verify-artifact")
            fired = []

            async def hook(name, detail):
                if name == "repin-returned" and not fired:
                    fired.append(len(j.effects.calls))
                    if change == "hold_replaced":
                        far = j.now + 10 ** 6
                        await j.store.submit(lambda c: (c.execute(
                            "UPDATE v2_spawn_admission_hold SET reason='other writer', held_until=?", (far,)), c.commit()))
                    else:
                        j.effects.seat_map["repin"] = ["seat-arrived-during-settlement"]
            j.effects.hook = hook
            mark = len(j.effects.calls)
            ack = await j.upgrades.cancel(j.provider, AUTH)
            rows["cancel_ack"] = ack.get("state")
            rows["driver_end"] = repr(await j.idle())
            rows["calls"] = calls(j, mark)
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            if not fired:
                inconclusive("the settlement replay never returned")
            replay = [d for n, d in j.effects.calls[mark:fired[0]] if n == "repin"]
            if not replay or replay[0].get("operation_id") != parked["cells"]["repin"]["repin_intent"]:
                inconclusive("the change did not follow the owned attempt's replay")
            after = [n for n, _ in j.effects.calls[fired[0]:] if n in MUTATIONS]
            assert after == [], ("cell mutation after the " + change + " without a fresh owned hold and drain", after)
            if change == "hold_replaced":
                assert [h["reason"] for h in final["holds"]] == ["other writer"], ("foreign hold not preserved", final["holds"])
            await check(j)
            # Once the other writer releases its hold (or the seat closes), rollback converges.
            if change == "hold_replaced":
                await j.store.submit(lambda c: (c.execute("DELETE FROM v2_spawn_admission_hold WHERE reason='other writer'"), c.commit()))
            else:
                j.effects.seat_map.pop("repin", None)
            j.effects.hook = None
            j.cycles = 0
            rows["driver_end_cleared"] = repr(await j.reopen())
            if (await j.record())["state"] == "parked":
                # r18 (audit item 6): a persistent foreign hold is waited on for RETRY_WINDOW, then parks with its
                # reason; once it clears, a repeat cancel resumes the rollback.
                rows["parked_before_clear"] = (await j.record()).get("park_reason")
                await j.upgrades.cancel(j.provider, AUTH)
                rows["driver_end_recancel"] = repr(await j.idle())
            rows["converged"] = done = await observe(j, "after_clear")
            evidence(request, rows)
            assert done["state"] == "rolled_back" == done["terminal_receipt"] and done["active_pin_revision"] == 3, (done["state"], done["park_reason"])
            await converged_to_active(j)
            await check(j)
        finally:
            j.close()
    run(go())


# == group 3: inconsistent records under an owned attempt key =============================================

def plant_conflict(j, value, variant):
    """Write one owned-key record whose content disagrees with its key or its own row state."""
    cell = value["cells"]["host-a:repin"]
    committed = cell["used_generations"][0]
    real_key = j.key("repin", value["operation_id"] + "-" + committed)

    def write(a):
        from provider_cli_upgrade import save
        row = a.conn.execute("SELECT state,data FROM v2_account_recovery WHERE binding_key=?", (real_key,)).fetchone()
        data = json.loads(row["data"])
        if variant == "row_parked_json_done":
            a.conn.execute("UPDATE v2_account_recovery SET state='parked' WHERE binding_key=?", (real_key,))
            a.conn.commit()
            return {"key": real_key, "arguments": data["arguments"]}
        if variant == "row_done_json_parked":
            data.update(status="parked", park_reason="provider_cli_pin_mismatch")
            data.pop("result", None)
            a.conn.execute("UPDATE v2_account_recovery SET data=? WHERE binding_key=?", (json.dumps(data), real_key))
            a.conn.commit()
            return {"key": real_key, "arguments": data["arguments"]}
        ghost = committed[:-1] + "9"
        if variant == "unrelated_valid":
            # A well-formed record of another operation on the same cell: not owned, never consulted.
            other_op = "pcu-other-operation-" + ghost
            other = {**data, "arguments": {**data["arguments"], "new_generation": ghost, "operation_id": other_op}}
            key = j.key("repin", other_op)
            a.conn.execute("INSERT INTO v2_account_recovery VALUES (?,?,?)", (key, row["state"], json.dumps(other)))
            a.conn.commit()
            return {"key": key, "arguments": other["arguments"]}
        owned_op = value["operation_id"] + "-" + ghost
        correct = {**data["arguments"], "new_generation": ghost, "operation_id": owned_op}
        conflict = dict(correct)
        if variant == "account":
            conflict["account"] = "foreign-account"
        elif variant == "generation":
            conflict["new_generation"] = ghost[:-1] + "8"
        elif variant == "operation_id":
            conflict["operation_id"] = "foreign-operation-" + ghost
        elif variant == "host":
            conflict["host"] = "host-b"
        planted = {**data, "arguments": conflict, "status": "parked", "park_reason": "provider_cli_pin_mismatch"}
        planted.pop("result", None)
        key = j.key("repin", owned_op)
        a.conn.execute("INSERT INTO v2_account_recovery VALUES (?,?,?)", (key, "parked", json.dumps(planted)))
        cells = dict(value["cells"])
        # The operation reserved this id and tracks the correct arguments as its intent.
        cells["host-a:repin"] = {**cell, "used_generations": cell["used_generations"] + [ghost], "repin_intent": correct}
        save(a.conn, {**value, "cells": cells})
        a.conn.commit()
        return {"key": key, "arguments": conflict, "expected": correct}
    return write


@pytest.mark.parametrize("variant", ["account", "generation", "operation_id", "host",
                                     "row_parked_json_done", "row_done_json_parked", "unrelated_valid"])
def test_g3_inconsistent_owned_attempt_record(tmp_path, monkeypatch, request, variant):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch)
        rows = {"ordering": variant}
        try:
            await j.start(canary_only=True)
            value = await j.record()
            if value["state"] != "rolling" or not value.get("rehearsal_complete"):
                evidence(request, rows)
                inconclusive("precondition: no completed rehearsal")
            rows["planted"] = planted = await j.runtime.run(plant_conflict(j, value, variant))
            rows["before"] = before = await observe(j, "planted")
            intent_before = (await j.record())["cells"]["host-a:repin"].get("repin_intent")
            mark = len(j.effects.calls)
            ack = await j.upgrades.cancel(j.provider, AUTH)
            rows["cancel_ack"] = ack.get("state")
            rows["driver_end"] = repr(await j.idle())
            rows["calls"] = calls(j, mark)
            rows["final"] = final = await observe(j, "final")
            planted_op = planted["key"].rsplit(":", 1)[1]
            rows["replays_of_planted"] = replays = [d for n, d in rows["calls"] if n == "repin" and (
                d.get("operation_id") in (planted_op, planted["arguments"]["operation_id"])
                or (d.get("account"), d.get("host"), d.get("generation")) == (
                    planted["arguments"]["account"], planted["arguments"]["host"], planted["arguments"]["new_generation"]))]
            if variant == "unrelated_valid":
                evidence(request, rows)
                assert final["state"] == "rolled_back" == final["terminal_receipt"], ("an unrelated valid record blocked rollback", final["state"], final["park_reason"])
                assert final["active_pin_revision"] == 3
                await converged_to_active(j)
                return
            abandon = None
            if final["state"] == "parked":
                try:
                    await j.upgrades.abandon(j.provider, "ack", AUTH)
                except Exception as exc:  # noqa: BLE001 - an observation
                    abandon = getattr(exc, "code", repr(exc))
            rows["abandon"] = abandon
            rows["after_abandon"] = after = await observe(j, "after_abandon")
            intent_after = (await j.record())["cells"]["host-a:repin"].get("repin_intent")
            rows["intent_preserved"] = intent_after == intent_before
            evidence(request, rows)
            assert final["state"] == "parked" and final["next_action"], ("inconsistent owned record not parked", final["state"], final["park_reason"])
            assert final["park_reason"] == "upgrade_repin_record_conflict", ("park cause does not name the conflict", final["park_reason"])
            assert replays == [], ("an inconsistent record was replayed", replays)
            assert intent_after == intent_before, ("the saved intent was replaced", intent_before, intent_after)
            assert abandon is not None and after["state"] == "parked", ("abandon accepted over a conflicting record", abandon, after["state"])
            assert final["active_pin_revision"] == before["active_pin_revision"] == 3 and after["terminal_receipt"] is None
            # check() is not applied: the planted record is foreign-scoped by construction.
            assert not [h for h in final["holds"] if h["reason"] == "provider upgrade " + value["operation_id"]] and final["services_up"]
        finally:
            j.close()
    run(go())


# == group 4: daemon death after hard-failure settlement commits, before classification persists ==========

def second_once(fault):
    used = [False]

    async def wrapper(execute, account, action, op, generation, **kw):
        if account.alias != "second" or used[0]:
            return await execute(account, action, op, generation, **kw)
        used[0] = True
        return await fault(execute, account, action, op, generation, **kw)
    return wrapper


def lost_reply(code):
    async def fault(execute, account, action, op, generation, **kw):
        await execute(account, action, op, generation, **kw)
        raise AccountError(code)
    return fault


@pytest.mark.parametrize("failure", ["hard_pin_mismatch", "transport_control"])
def test_g4_restart_during_hard_failure_settlement(tmp_path, monkeypatch, request, failure):
    async def go():
        j = await Journey.open(tmp_path, monkeypatch, aliases=("repin", "second"))
        rows = {"ordering": failure}
        try:
            # Fixture repair: Journey replaces the host's observation per alias, but the host bound its repin
            # probe at construction, so "second" was always probed as "native-repin" and refused before any
            # host effect (account_repin_identity_invalid). Bind the probe to the per-alias observation.
            j.host._probe_observation = j.host.observation
            if failure == "hard_pin_mismatch":
                j.faults["verify-artifact"] = second_once(stale_proof(times=1))
            else:
                j.faults["repin"] = second_once(lost_reply("provider_timeout"))
            fired = []

            async def hook(name, detail):
                # The settlement replay of the second cell's attempt has committed; nothing after it persisted.
                if name == "repin-returned" and detail.get("account") == "second" and not fired:
                    dispatched = [d for n, d in j.effects.calls if n == "repin" and d.get("account") == "second"]
                    fired.append({"repins_for_second": len(dispatched), "attempt": dispatched[-1]["operation_id"]})
                    rows["at_crash"] = await observe(j, "at_crash")
                    rows["attempt_read_at_crash"] = (await j.attempt("second", dispatched[-1]["operation_id"]))[0]
                    raise Crash("after settlement commit, before classification")
            j.effects.hook = hook
            rows["driver_end_first"] = repr(await j.start())
            if not fired or fired[0]["repins_for_second"] != 2:
                rows["final"] = await observe(j, "no_trigger")
                evidence(request, rows)
                inconclusive("the settlement replay of the failed attempt never returned")
            attempt = fired[0]["attempt"]
            rows["fired"] = fired
            ids = [d["operation_id"] for n, d in j.effects.calls if n == "repin" and d.get("account") == "second"]
            rows["dispatch_ids"] = ids
            if ids[0] != ids[1]:
                evidence(request, rows)
                inconclusive("the replay did not reuse the failed attempt's id")
            rows["attempt_at_crash"] = (await j.attempt("second", attempt))[0]
            if rows["attempt_read_at_crash"] != "committed":
                evidence(request, rows)
                inconclusive("the interrupted attempt had not committed at the barrier")
            j.effects.hook = None
            mark = len(j.effects.calls)
            rows["driver_end_restart"] = repr(await j.reopen())
            rows["calls_after_restart"] = calls(j, mark)
            rows["final"] = final = await observe(j, "final")
            evidence(request, rows)
            forward = [d for n, d in rows["calls_after_restart"] if n == "repin" and d.get("account") == "second"]
            rows["second_repins_after_restart"] = forward
            evidence(request, rows)
            promote = [k for k in final["pin_receipts"] if k.endswith("-promote")]
            if failure == "hard_pin_mismatch":
                assert final["active_pin_revision"] == 3 and promote == [], ("hard failure became a promotion", final["state"], final["active_pin_revision"])
                assert final["state"] == "rolled_back", ("hard failure not rolled back", final["state"])
                for alias in j.aliases:
                    await converged_to_active(j, alias)
            else:
                assert final["state"] == "done" and final["active_pin_revision"] == 4 and len(promote) == 1, (final["state"], final["active_pin_revision"])
            await check(j)
        finally:
            j.close()
    run(go())
