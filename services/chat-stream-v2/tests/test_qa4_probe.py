"""QA4 r18 probes on da32899f (test-owned fixture only): new cases from reading the repair delta.

P1: a cancel that commits after `forward_ok` read the record but before the forward journal write and dispatch.
P2: the provider-keyed rollback retry clock survives a park, so a later acknowledged cancel parks on its first
    transient obstacle instead of retrying for RETRY_WINDOW.
"""
import inspect

import pytest

import provider_cli_upgrade as p
from test_provider_cli_upgrade_race_class import (FORWARD, assert_rolled_back, begin, finish, open_j, operator_cancel,
                                                   settle_driver)
from test_provider_cli_upgrade_settlement import run


@pytest.mark.parametrize("nth", [1, 2, 3, 4])  # forward_ok before stop, select, repin, canary
def test_p1_cancel_right_after_the_forward_fence_read(tmp_path, monkeypatch, request, nth):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"nth": nth, "seen": 0}
        u = j.upgrades
        try:
            real = u.forward_ok

            async def fenced(provider, operation_id):
                value = await real(provider, operation_id)
                d["seen"] += 1
                if d["seen"] == nth and "fired" not in d:
                    d["fired"] = True
                    await operator_cancel(j, d)  # commits after the fence read, before the forward write
                return value
            u.forward_ok = fenced
            # Lead amendment (r19): count only dispatches made by the forward roll. Rollback's own reverse
            # services-stop and repin of a touched cell are compensation, which the original oracle also counted.
            d["forward_after_ack"] = []

            async def hook(name, info):
                if d.get("ack") and name in FORWARD and any(f.function == "roll_once" for f in inspect.stack()):
                    d["forward_after_ack"].append(name)
            j.effects.hook = hook
            await begin(j, "normal")
            await settle_driver(j, d)
            final = await finish(j, d, request)
            assert "fired" in d, "trigger did not fire"
            forward = d["forward_after_ack"]
            assert forward == [], ("forward dispatch after the acknowledged cancel", forward, d["calls_after_ack"])
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


def test_p2_a_parked_rollback_leaves_its_retry_clock_for_the_next_cancel(tmp_path, monkeypatch, request):
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"holds": 0}
        u = j.upgrades
        try:
            real_write = u.write

            async def write(value, event=None):
                result = await real_write(value, event)
                if event and event.get("state") == "rolled" and "fired" not in d:
                    d["fired"] = True
                    await operator_cancel(j, d)
                return result
            u.write = write
            take = u.take_hold

            async def held(value, host):
                if (await j.record())["state"] == "rolling_back":
                    d["holds"] += 1
                    if d["holds"] in (1, 3):
                        raise p.Step("account_host_unreachable")  # one transient reverse obstacle
                    if d["holds"] == 2:
                        raise p.Step("maintenance_service_busy")  # a park-class reverse failure
                return await take(value, host)
            u.take_hold = held
            await begin(j, "normal")
            await settle_driver(j, d)
            first = await j.record()
            d["first_park"] = (first["state"], first.get("park_reason"), dict(u.rollback_retry))
            assert first["state"] == "parked" and first.get("park_reason") == "maintenance_service_busy", d["first_park"]
            j.now += 3600  # the operator fixes the cause an hour later and cancels again
            await operator_cancel(j, d)
            await settle_driver(j, d)
            final = await finish(j, d, request)
            # One transient obstacle on the new attempt must be retried, not parked at once.
            assert final["state"] == "rolled_back", ("re-cancel parked on its first transient obstacle",
                                                     final["state"], final["park_reason"], d["first_park"])
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("nth,effect", [(1, "services-stop"), (2, "select"), (3, "repin"), (4, "canary")])
def test_p1b_a_leaked_forward_effect_that_fails_cannot_park_the_cancel(tmp_path, monkeypatch, request, nth, effect):
    """R16-2 consequence: the forward effect leaked past the fence fails park-class; rollback must still finish."""
    async def go():
        j = await open_j(tmp_path, monkeypatch)
        d = {"nth": nth, "seen": 0}
        u = j.upgrades
        try:
            real = u.forward_ok

            async def fenced(provider, operation_id):
                value = await real(provider, operation_id)
                d["seen"] += 1
                if d["seen"] == nth and "fired" not in d:
                    d["fired"] = True
                    await operator_cancel(j, d)
                return value
            u.forward_ok = fenced

            async def hook(name, detail):
                if "fired" in d and name == effect and not d.get("injected"):
                    d["injected"] = name
                    raise p.Step("maintenance_service_busy")
            j.effects.hook = hook
            await begin(j, "normal")
            await settle_driver(j, d)
            final = await finish(j, d, request)
            # Lead amendment (r19): the forward write fence (L2) means no forward effect leaks, so nothing may be
            # injected; when one is, rollback must still finish.
            assert d.get("injected") in (None, effect), d.get("injected")
            await assert_rolled_back(j, d, final)
        finally:
            j.close()
    run(go())


@pytest.mark.parametrize("then_cancel", [False, True], ids=["no_cancel", "then_cancel"])
def test_p3_a_rehearsal_never_mutates_a_second_cell(tmp_path, monkeypatch, request, then_cancel):
    """No cancel. Cell A's select lands, its hold is replaced and a seat appears after the retry window, so A keeps
    its journal and roll() returns waiting_for_drain. The replacement hold then clears. The rehearsal must not go on
    to roll another cell while A still holds candidate work."""
    async def go():
        j = await open_j(tmp_path, monkeypatch, two=True)
        d = {}
        u = j.upgrades
        try:
            take = u.take_hold

            async def held(value, host):
                if "began" not in d:
                    d["began"] = j.clock()
                    await j.store.set_spawn_admission_hold(host, held_until=j.clock() + 600, reason="fixture wait")
                return await take(value, host)
            u.take_hold = held

            async def effect(name, detail):
                if name == "selected" and "a" not in d:
                    d["a"] = detail.get("account")
                    await j.store.set_spawn_admission_hold("host-a", held_until=j.clock() + 10 ** 5, reason="replacement")
                    j.effects.seat_map[d["a"]] = ["late"]
            j.effects.hook = effect
            real_write = u.write

            async def write(value, event=None):
                result = await real_write(value, event)
                if (event and "a" in d and event.get("cell") == "host-a:" + d["a"] and event.get("seats")
                        and "fired" not in d):
                    d["fired"] = True
                    await j.store.clear_spawn_admission_hold("host-a")  # the replacement owner finishes
                return result
            u.write = write
            await begin(j, "rehearsal")
            await settle_driver(j, d)
            final = await finish(j, d, request)
            value = await j.record()
            d["cell_states"] = {c["account"]: (c["state"], (c.get("release_select") or {}).get("confirmed"))
                                for c in value["cells"].values() if c["account"] in j.aliases}
            d["selects"] = [x.get("account") for n, x in j.effects.calls if n == "select"]
            assert "fired" in d, ("trigger did not fire", d)
            if request.node.get_closest_marker("qa4_then_cancel") or "then_cancel" in request.node.name:
                j.effects.seat_map.clear()
                await operator_cancel(j, d)
                await settle_driver(j, d)
                final = await finish(j, d, request)
                await assert_rolled_back(j, d, final)
                return
            touched = {a for a in d["selects"]}
            assert len(touched) <= 1, ("rehearsal selected a second cell", d["selects"], d["cell_states"],
                                       final["state"], value.get("rehearsal_complete"))
        finally:
            j.close()
    run(go())
