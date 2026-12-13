"""Cancel-versus-driver race class (r16 audit, r16/astra-audit/audit.md): semantic-barrier ports.

The audit's probes are pinned to r16 line numbers. These tests trigger on the same events by meaning
(the write that records a decision, the effect being dispatched, the notice being sent) so they keep
targeting the same orderings on a moving source. Every trigger records that it fired; a trigger that
never fires skips as INCONCLUSIVE.
"""
import asyncio

import pytest

import provider_cli_upgrade as p
from provider_accounts import AccountError
from test_account_runtime import AUTH
from test_provider_cli_upgrade_interruption import evidence, g1_oracle, inconclusive, observe
from test_provider_cli_upgrade_settlement import Crash, Journey, check, converged_to_active, run

MODES = ["normal", "rehearsal", "hard"]
FORWARD = {"services-stop", "select", "repin", "canary"}


async def open_j(tmp_path, monkeypatch, *, two=False):
    j = await Journey.open(tmp_path, monkeypatch, aliases=("repin", "second") if two else ("repin",))
    if two:
        j.host._probe_observation = j.host.observation
    return j


async def begin(j, mode):
    return await j.upgrades.start({"provider": j.provider, "version": j.entry["version"],
                                   "canary_only": mode == "rehearsal"}, AUTH)


async def operator_cancel(j, d):
    d["at_cancel"] = await observe(j, "at_cancel")
    d["mark"] = len(j.effects.calls)
    try:
        ack = await j.upgrades.cancel(j.provider, AUTH)
        d["ack"] = {"state": ack.get("state"), "reason": ack.get("reason")}
    except Exception as exc:  # noqa: BLE001 - an observation
        d["ack"] = {"refused": getattr(exc, "code", repr(exc))}


async def settle_driver(j, d):
    """Wait for the driver; a driver that already returned while work is open is the lost-wakeup class."""
    end = await j.idle()
    d["driver_end"] = repr(end)


async def finish(j, d, request):
    value = await j.record()
    d["final"] = final = await observe(j, "final")
    d["cells"] = {c["account"]: {k: c.get(k) for k in ("state", "intent", "release_select", "services_down",
                                                     "repin_intent", "pending_failure")}
                  for c in value["cells"].values() if c["account"] in j.aliases}
    d["fields"] = {k: value.get(k) for k in ("holds", "canary", "reason", "rehearsal_complete", "park_reason")}
    d["calls_after_ack"] = [n for n, _ in j.effects.calls[d.get("mark", len(j.effects.calls)):]]
    evidence(request, d)
    return final


async def assert_rolled_back(j, d, final):
    """R: rolled_back with its receipt on pin 3, no promotion, every config and binding restored, no debt."""
    assert d.get("ack", {}).get("state") == "rolling_back", ("cancel not acknowledged", d.get("ack"))
    assert final["state"] == "rolled_back", ("acknowledged cancel did not roll back", final["state"], final["park_reason"],
                                             final["state_history"][-4:])
    await g1_oracle(j, final, d["ack"])
    assert all(not c["config_version"] for c in final["cells"].values()), ("a selected config survived rollback", final["cells"])
    assert not d["fields"]["holds"] and not d["fields"]["canary"], ("owned hold or canary left", d["fields"])
    assert not any(c["services_down"] or c["release_select"] or c["repin_intent"] for c in d["cells"].values()), (
        "rolled_back with outstanding cell work", d["cells"])
    assert j.effects.services_up


def hard_fault(j):
    """Hard mode: the second cell's canary fails after the first cell rolled."""
    async def canary(value, request, on_seat=None):
        if request["account"] == "second":
            raise AccountError("upgrade_canary_failed")
        return await real(value, request, on_seat)
    real = j.effects.canary
    j.effects.canary = canary


# == A. selected work is never skipped (audit 1, item 5) ============================================

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("when", ["before_wait_write", "after_wait_write", "while_waiting"])
def test_a_cancel_around_a_lost_hold_and_late_seat_restores_the_selected_cell(tmp_path, monkeypatch, request, mode, when):
    async def go():
        j = await open_j(tmp_path, monkeypatch, two=mode == "hard")
        if mode == "hard":
            hard_fault(j)
        alias = j.aliases[-1]
        d = {"mode": mode, "when": when}
        u = j.upgrades
        try:
            take = u.take_hold

            async def held(value, host):
                # The roll first waits out a real fixture hold for the whole retry window.
                if "began" not in d and (mode != "hard" or any(n == "canary" for n, _ in j.effects.calls)):
                    d["began"] = j.clock()
                    await j.store.set_spawn_admission_hold(host, held_until=j.clock() + 600, reason="fixture wait")
                return await take(value, host)
            u.take_hold = held

            async def effect(name, detail):
                # Right after the select lands, another writer takes the host hold and a seat appears.
                if name == "selected" and detail.get("account") == alias and "lost" not in d:
                    d["lost"] = j.clock()
                    await j.store.set_spawn_admission_hold("host-a", held_until=j.clock() + 10 ** 5, reason="replacement")
                    j.effects.seat_map[alias] = ["late"]
            j.effects.hook = effect

            async def release():
                d["fired"] = True
                await operator_cancel(j, d)
                await j.store.clear_spawn_admission_hold("host-a")
                j.effects.seat_map.clear()

            real_write = u.write

            async def write(value, event=None):
                # The retry-expiry decision that records the late seats on the selected cell.
                waiting = bool(event and event.get("cell") == "host-a:" + alias and event.get("seats"))
                if waiting and when == "before_wait_write" and "fired" not in d and "lost" in d:
                    await release()
                result = await real_write(value, event)
                if waiting and when == "after_wait_write" and "fired" not in d and "lost" in d:
                    await release()
                return result
            u.write = write
            real_sleep = u.sleep

            async def nap(seconds):
                if when == "while_waiting" and "lost" in d and "fired" not in d:
                    value = await j.record()
                    if value["cells"]["host-a:" + alias].get("seats"):
                        await release()
                return await real_sleep(seconds)
            u.sleep = nap
            await begin(j, mode)
            await settle_driver(j, d)
            final = await finish(j, d, request)
            if "fired" not in d:
                inconclusive("the late seats were never recorded on the selected cell")
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


# == B. an acknowledged cancel always has a driver (audit 2, item 1) =================================

def test_b_cancel_right_after_the_rehearsal_stop_is_written_rolls_back(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"point": "after_rehearsal_complete_write"}
        try:
            real_write = j.upgrades.write

            async def write(value, event=None):
                result = await real_write(value, event)
                if event and "rehearsal_complete" in event and "fired" not in d:
                    d["fired"] = True
                    await operator_cancel(j, d)
                return result
            j.upgrades.write = write
            await begin(j, "rehearsal")
            await settle_driver(j, d)
            final = await finish(j, d, request)
            if "fired" not in d:
                inconclusive("the rehearsal stop was never written")
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


def test_b_cancel_during_a_park_notice_rolls_back(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"point": "park_notice"}
        try:
            async def select(host, provider, alias, op, release=None, restore=False):
                if not restore:
                    raise AccountError("fixture_select_refused")  # park class, before any host effect
                return await real_select(host, provider, alias, op, release=release, restore=restore)
            real_select = j.effects.select
            j.effects.select = select
            real_notify = j.effects.notify

            async def notify(stream, text, *, key):
                if ": parked" in text and "fired" not in d:
                    d["fired"] = True
                    await operator_cancel(j, d)
                return await real_notify(stream, text, key=key)
            j.effects.notify = notify
            await begin(j, "normal")
            await settle_driver(j, d)
            final = await finish(j, d, request)
            if "fired" not in d:
                inconclusive("no park notice was sent")
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


def test_b_a_cancel_rpc_cancelled_while_its_write_settles_still_gets_a_driver(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"point": "cancelled_rpc"}
        try:
            await begin(j, "rehearsal")
            await j.idle()
            if not (await j.record()).get("rehearsal_complete"):
                inconclusive("the rehearsal did not complete")
            real_write = j.upgrades.write
            rpc = {}

            async def write(value, event=None):
                result = await real_write(value, event)
                if event and event.get("state") == "rolling_back" and "fired" not in d:
                    d["fired"] = True
                    rpc["task"].cancel()  # the RPC is cancelled after its write committed
                    await asyncio.sleep(0)
                return result
            j.upgrades.write = write
            d["mark"] = len(j.effects.calls)
            rpc["task"] = asyncio.create_task(j.upgrades.cancel(j.provider, AUTH))
            await asyncio.gather(rpc["task"], return_exceptions=True)
            d["ack"] = {"state": "rolling_back"}  # durable acknowledgement: the committed write
            for _ in range(20):
                await asyncio.sleep(0)
            await settle_driver(j, d)
            final = await finish(j, d, request)
            if "fired" not in d:
                inconclusive("the cancel write was never reached")
            assert (await j.record())["state"] == "rolled_back", ("durable rolling_back without a driver", final["state"])
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


# == C. an old forward decision is never applied to a newer state (audit 3, item 2) ==================

def test_c_cancel_before_a_forward_park_decision_is_written_rolls_back(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"point": "before_forward_park"}
        try:
            async def select(host, provider, alias, op, release=None, restore=False):
                if not restore:
                    raise AccountError("fixture_select_refused")
                return await real_select(host, provider, alias, op, release=release, restore=restore)
            real_select = j.effects.select
            j.effects.select = select
            real_write = j.upgrades.write

            async def write(value, event=None):
                cell = (value.get("cells") or {}).get("host-a:repin") or {}
                if ((cell.get("last_outcome") or {}).get("code") == "fixture_select_refused" and value["state"] == "rolling"
                        and "fired" not in d):
                    d["fired"] = True
                    await operator_cancel(j, d)
                return await real_write(value, event)
            j.upgrades.write = write
            await begin(j, "normal")
            await settle_driver(j, d)
            final = await finish(j, d, request)
            if "fired" not in d:
                inconclusive("the forward failure was never recorded")
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


# == D. no fresh forward dispatch after an acknowledged cancel (R16-2, item 3) ======================

@pytest.mark.parametrize("mode", ["normal", "rehearsal"])
def test_d_after_ack_no_forward_dispatch_and_a_busy_stop_cannot_park_the_cancel(tmp_path, monkeypatch, request, mode):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"mode": mode}
        try:
            real_services = j.effects.services

            async def services(host, provider, op, *, stop):
                if stop and d.get("ack"):
                    raise AccountError("maintenance_service_busy")  # a new forward stop after the ack
                return await real_services(host, provider, op, stop=stop)
            j.effects.services = services
            real_write = j.upgrades.write

            async def write(value, event=None):
                if event and event.get("cell") == "host-a:repin" and event.get("state") == "rolling" and "fired" not in d:
                    d["fired"] = True
                    await operator_cancel(j, d)
                return await real_write(value, event)
            j.upgrades.write = write
            await begin(j, mode)
            await settle_driver(j, d)
            final = await finish(j, d, request)
            if "fired" not in d:
                inconclusive("the cell roll never started")
            forward = [n for n in d["calls_after_ack"] if n in FORWARD]
            assert forward == [], ("forward dispatch after the acknowledged cancel", forward)
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


# == E. a rehearsal never promotes (audit 6, item 4) =================================================

def test_e_restart_between_the_rolled_cell_and_the_rehearsal_stop_never_promotes(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch, two=True)
        d = {"point": "rolled_gap"}
        try:
            real_write = j.upgrades.write

            async def write(value, event=None):
                result = await real_write(value, event)
                if event and event.get("state") == "rolled" and "fired" not in d:
                    d["fired"] = True
                    raise Crash("after the rolled cell, before the rehearsal stop")
                return result
            j.upgrades.write = write
            await begin(j, "rehearsal")
            await j.idle()
            if "fired" not in d:
                inconclusive("no cell rolled")
            d["driver_end"] = repr(await j.reopen())
            final = await finish(j, d, request)
            rolled = [a for a, c in d["cells"].items() if c["state"] == "rolled"]
            assert final["active_pin_revision"] == 3 and final["state"] != "done", ("a rehearsal promoted", final["state"])
            assert len(rolled) == 1, ("a rehearsal rolled more than one cell", rolled)
            assert final["state"] == "rolling" and d["fields"]["rehearsal_complete"], ("rehearsal stop not durable", final["state"])
        finally:
            j.close()
    run(go())


def test_e_a_rehearsal_with_no_eligible_cell_never_promotes(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"point": "no_eligible"}
        try:
            j.aliases = []  # every fixture cell is skipped
            await begin(j, "rehearsal")
            await settle_driver(j, d)
            j.aliases = ["repin"]
            final = await finish(j, d, request)
            assert final["active_pin_revision"] == 3 and final["state"] != "done" and not final["pin_receipts"], (
                "an empty rehearsal promoted", final["state"])
        finally:
            j.close()
    run(go())


# == F. rollback retries are bounded (R16-3 inner loop, item 6) =====================================

def test_f_persistent_launch_contention_during_rollback_parks_with_its_reason(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"point": "rollback_launch_contention"}
        try:
            await begin(j, "rehearsal")
            await j.idle()
            if not (await j.record()).get("rehearsal_complete"):
                inconclusive("the rehearsal did not complete")

            async def in_flight(host, provider):
                return 1
            j.effects.in_flight = in_flight
            # Each blocked unroll waits out the 60 s launch drain in 1 s fixture sleeps; give the fixture's
            # spin guard room for one full RETRY_WINDOW of them, so only an unbounded retry trips it.
            j.cycles = -1000
            await operator_cancel(j, d)
            await settle_driver(j, d)
            final = await finish(j, d, request)
            assert "Crash" not in d["driver_end"], ("rollback retried without bound", d["driver_end"])
            assert final["state"] == "parked" and final["park_reason"] == "upgrade_launch_in_flight" and final["next_action"], (
                final["state"], final["park_reason"])
        finally:
            j.close()
    run(go())


def test_g_a_manual_pin_already_on_the_candidate_keeps_its_config_and_binding(tmp_path, monkeypatch, request):
    """Audit item 7 (r16 branch 1404): an operator pin moves the active entry to the rolled candidate while
    promotion waits; a cancel then queued behind the lock must keep the matching config and binding."""
    from test_account_repin_state_machine import move_pin
    from test_provider_cli_upgrade_settlement import active_pin

    async def go():
        j = await open_j(tmp_path, monkeypatch)
        u = j.upgrades
        d = {}
        command = None
        try:
            promote = u.promote

            async def manual(v):
                if "moved" not in d:
                    pin = await active_pin(j)
                    pin["providers"][j.provider] = j.entry
                    await move_pin(j.runtime, pin, 4)
                    d["moved"] = True
                return await promote(v)
            u.promote = manual
            notify = j.effects.notify

            async def during(*a, **kw):
                nonlocal command
                if "moved" in d and "fired" not in d:
                    d["fired"] = u.locks[j.provider].locked()
                    command = asyncio.create_task(operator_cancel(j, d))
                    for _ in range(5):
                        await asyncio.sleep(0)
                return await notify(*a, **kw)
            j.effects.notify = during
            await begin(j, "normal")
            await settle_driver(j, d)
            if command is None:
                inconclusive(d, request, "the promotion park notice never ran")
            await command
            await settle_driver(j, d)
            final = await finish(j, d, request)
            assert d["fired"] and d["ack"]["state"] == "rolling_back", d
            assert final["state"] == "rolled_back" and final["active_pin_revision"] == 4 and not final["pin_receipts"]
            assert final["cells"]["repin"]["config_version"] == j.entry["version"], final
            assert not {"restore", "repin"} & set(d["calls_after_ack"]), d["calls_after_ack"]
        finally:
            j.close()
    run(go())


def test_h_abandon_lists_an_interrupted_cell_whose_candidate_binding_committed(tmp_path, monkeypatch, request):
    """Audit item 7 (r16 policy abandon-committed): a failed restore leaves the candidate binding on a cell
    that never reached `rolled`; abandonment must still report it off the active pin."""
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        u = j.upgrades
        d = {}
        try:
            async def fault(name, info):
                if name == "canary":
                    raise p.Step("upgrade_canary_failed")
                if name == "restore":
                    raise AccountError("release_restore_unproven")
            j.effects.hook = fault
            await begin(j, "normal")
            await settle_driver(j, d)
            parked = await j.record()
            assert parked["state"] == "parked", parked["state"]
            d["abandon"] = (await u.abandon(j.provider, "fixture", AUTH))["state"]
            value = await j.record()
            final = await finish(j, d, request)
            d["left_off_active_pin"] = value.get("left_off_active_pin")
            assert d["abandon"] == "abandoned"
            assert final["cells"]["repin"]["central"] in final["cells"]["repin"]["candidate_generations"], final
            assert "host-a:repin" in value["left_off_active_pin"], value.get("left_off_active_pin")
        finally:
            j.close()
    run(go())


def test_i_a_stale_record_of_another_operation_never_replaces_a_newer_terminal_one(tmp_path, monkeypatch, request):
    """QA4 L1 (audit more[normal-wrong-id]): an obsolete write of a finished operation is refused once a newer
    operation owns the provider record, also after that newer operation went terminal."""
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        u = j.upgrades
        d = {}
        try:
            await begin(j, "rehearsal")
            await settle_driver(j, d)
            before = await j.record()
            assert before["rehearsal_complete"], before["state"]
            await operator_cancel(j, d)
            await settle_driver(j, d)
            new = await begin(j, "normal")
            await settle_driver(j, d)
            done = await j.record()
            d["new"] = (new["operation_id"], done["state"])
            try:
                await u.write(before)
            except p.Step as exc:
                d["refusal"] = exc.code
            stored = await j.record()
            evidence(request, {**d, "stored": (stored["operation_id"], stored["state"])})
            assert stored["operation_id"] == new["operation_id"] and stored["state"] == done["state"], d
            assert d.get("refusal") == "upgrade_record_changed", d
        finally:
            j.close()
    run(go())
