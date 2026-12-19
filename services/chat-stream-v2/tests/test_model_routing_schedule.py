"""Synthetic scheduling journeys with a policy adapter and durable schedule state."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json

import pytest

from model_routing_schedule import install, schedule_dispatch
from sessions import VerbError
from store import Store
from window_schedule import WindowSchedule, due_schedules

from test_recurring_schedule import force_next, iso, occurrence_rows, operator_message
from test_window_schedule_contract import SPEC, FakeSessions, future_time, harness, message, run


HOST = FakeSessions().local_host
ACTOR = f"{HOST}:requester"
GENERATION = "owner-initial"
INTENT = {"version": 1, "complexity": "medium"}
ROUTE_A = {"provider": "codex", "model": "model-a", "effort": "medium"}
ROUTE_B = {"provider": "claude", "model": "model-b", "effort": "high"}


async def install_schema(store):
    def migrate(conn):
        install(conn)
        conn.commit()
    await store.submit(migrate)


def request(verb, **fields):
    msg = message(verb, ACTOR, **fields)
    msg["_auth_context"]["session_generation"] = GENERATION
    return msg


def one_shot(**fields):
    return request("schedule.insert", **{
        "routing": INTENT, "spec_id": SPEC, "role": "worker",
        "objective": "Run synthetic schedule", "fires_at_utc": future_time(), **fields,
    })


def recurring(**fields):
    return request("schedule.recurring.create", **{
        "routing": INTENT, "spec_id": SPEC, "role": "worker", "objective": "Run synthetic recurrence",
        "name": "Fixture recurrence", "every": "daily", "at_time": "02:00", "tz": "UTC",
        "parent": "none", "initial_prompt": "Synthetic work.", **fields,
    })


def effect_request(schedule):
    return request("schedule.run", schedule_id=schedule["schedule_id"])


async def resolve(store, intent):
    policy = json.loads(await store.get("fixture-policy"))
    if intent is None:
        raise VerbError("model_routing_schedule_legacy", "classify the legacy schedule")
    if intent.get("expected_revision", policy["revision"]) != policy["revision"]:
        raise VerbError("model_routing_revision_conflict", "the pinned revision changed")
    return policy


def publish(store, revision, route):
    run(store.put("fixture-policy", json.dumps({"revision": revision, **route})))


def seed_owner(store, generation=GENERATION):
    return run(store.open_session(
        HOST, "requester", session_generation=generation, role="worker",
        provider="codex", effective_model="model-a", effective_effort="medium",
        spec_id=SPEC, spec_binding_provenance=[{
            "spec_id": SPEC, "provenance": "spawn_explicit",
            "granting_principal": "operator:fixture", "granted_at": "2026-12-01T00:00:00Z",
        }],
    ))


@pytest.fixture
def journey(tmp_path):
    store, sessions, _, spawn, surface = harness(tmp_path)
    try:
        run(install_schema(store))
        publish(store, 1, ROUTE_A)
        sessions.rows[ACTOR] = seed_owner(store)
        original_admit, original_spawn = spawn.admit_schedule, spawn.spawn
        spawn.effects = []
        spawn.proofs = []

        async def admit(msg, host, *, admission_name):
            result = await original_admit(msg, host, admission_name=admission_name)
            if "routing" in msg:
                route = await resolve(store, msg["routing"])
                result.update({f"resolved_{key}": route[key] for key in ROUTE_A})
                result["routing"] = msg["routing"]
                if msg.get("qa_spec_id"):
                    result["qa_owner_generation"] = GENERATION
            if "account" in msg:
                result["account"] = msg["account"]
            return result

        async def fire(msg, host):
            proof = await store.read_feature(lambda conn: schedule_dispatch(conn, msg, host))
            route = await resolve(store, proof["routing"])
            spawn.proofs.append(proof)
            spawn.effects.append(route)
            response = await original_spawn(msg, host)
            return {**response, "model_routing": route,
                    "initial_prompt_delivery": {"state": "delivered" if msg.get("initial_prompt") else "not_requested"}}

        spawn.admit_schedule = admit
        spawn.spawn = fire
        yield store, spawn, surface
    finally:
        store.stop()


def test_one_shot_resolves_at_fire_and_replays_exact_receipt_after_change(journey):
    store, spawn, surface = journey
    created_request = one_shot()
    result = run(surface.schedule_insert(created_request))
    assert result["schedule"]["model"] == ROUTE_A["model"]
    assert result["schedule"]["routing"] == INTENT
    assert {"provider", "model", "effort", "spawn_profile", "schema"}.isdisjoint(spawn.admissions[0])
    dispatch = effect_request(result["schedule"])

    publish(store, 2, ROUTE_B)
    fired = run(surface.schedule_run(dispatch))
    sent = spawn.calls[0]
    assert sent["routing"] == INTENT
    assert {"provider", "model", "effort", "spawn_profile", "schema", "account"}.isdisjoint(sent)
    assert sent["_auth_context"]["stream_id"] == ACTOR
    assert sent["_auth_context"]["session_generation"] == GENERATION
    assert spawn.proofs[0]["owner"]["effective_model"] == ROUTE_A["model"]
    assert spawn.effects == [{"revision": 2, **ROUTE_B}]
    assert fired["spawn"]["model_routing"] == spawn.effects[0]

    publish(store, 3, ROUTE_A)
    assert run(surface.schedule_run(dispatch)) == fired
    assert run(surface.schedule_insert(created_request)) == result
    with pytest.raises(VerbError, match="different operation fields"):
        run(surface.schedule_insert({**created_request, "routing": {**INTENT, "complexity": "high"}}))
    assert len(spawn.calls) == len(spawn.admissions) == 1


def test_recurring_reselects_for_every_occurrence_and_carries_typed_qa(journey):
    store, spawn, surface = journey
    intent = {**INTENT, "candidate": "3" * 40,
              "producers": [{"stream_id": f"{HOST}:producer", "generation": "author-fixture"}]}
    created = run(surface.recurring_create(recurring(
        routing=intent, role="qa", phase="qa", qa_spec_id=SPEC, qa_surface="fixture", qa_cycle=2,
    )))["recurring"]
    rid = created["recurring_id"]

    times = (datetime(2026, 12, 20, 2, tzinfo=timezone.utc),
             datetime(2026, 12, 21, 2, tzinfo=timezone.utc))
    for revision, (timestamp, route) in enumerate(zip(times, (ROUTE_A, ROUTE_B)), 1):
        publish(store, revision, route)
        force_next(store, rid, iso(timestamp))
        assert run(surface.materialise_due_recurring(now=timestamp)) == 1
        assert run(surface.materialise_due_recurring(now=timestamp)) == 0
        occurrence = occurrence_rows(store)[-1]
        run(surface.schedule_run(effect_request(occurrence)))

    assert spawn.effects == [{"revision": 1, **ROUTE_A}, {"revision": 2, **ROUTE_B}]
    for msg, proof in zip(spawn.calls, spawn.proofs):
        assert (msg["qa_spec_id"], msg["qa_surface"], msg["qa_cycle"], msg["phase"]) == (SPEC, "fixture", 2, "qa")
        assert msg["_qa_owner_generation"] == GENERATION
        assert msg["routing"] == intent
        assert proof["owner"]["stream_id"] == ACTOR


def test_one_shot_stale_guard_pauses_without_consuming_due_budget(journey):
    store, spawn, surface = journey
    created = run(surface.schedule_insert(one_shot(
        routing={**INTENT, "expected_revision": 1}, fires_at_utc=future_time(-1),
    )))["schedule"]
    dispatch = effect_request(created)
    publish(store, 2, ROUTE_B)

    refused = run(surface.schedule_run(dispatch))
    assert refused["type"] == "schedule.run.deferred"
    assert refused["error_code"] == "model_routing_revision_conflict"
    paused = run(surface._schedule_target(created["schedule_id"]))
    assert paused["state"] == "pending"
    assert paused["routing_pause_code"] == "model_routing_revision_conflict"
    assert run(store.read_feature(lambda conn: due_schedules(conn, future_time()))) == ([], [])
    assert run(surface.schedule_run(dispatch)) == refused
    assert spawn.effects == []


def test_unclassified_legacy_recurring_rule_pauses_with_reason(journey):
    store, spawn, surface = journey
    payload = recurring(**ROUTE_A)
    payload.pop("routing")
    created = run(surface.recurring_create(payload))["recurring"]
    rid = created["recurring_id"]
    next_fire = datetime.fromisoformat(created["next_fire_at_utc"])
    assert run(surface.materialise_due_recurring(now=next_fire)) == 1
    msg = effect_request(occurrence_rows(store)[0])
    failed = run(surface.schedule_run(msg))
    assert failed["type"] == "schedule.run.failed"
    assert run(surface.schedule_run(msg)) == failed
    paused = run(surface._recurring_row(rid))
    assert paused["state"] == "paused"
    assert paused["routing_pause_code"] == "model_routing_schedule_legacy"
    assert spawn.effects == []


def test_replaced_owner_generation_pauses_before_spawn(journey):
    store, spawn, surface = journey
    created = run(surface.schedule_insert(one_shot()))["schedule"]
    seed_owner(store, generation="owner-replaced")
    refusal = run(surface._fire_schedule(created["schedule_id"]))
    assert refusal["error_code"] == "model_routing_schedule_owner_stale"
    assert spawn.effects == spawn.calls == []


def test_recurring_update_preserves_owner_and_replays_without_new_admission(journey):
    store, spawn, surface = journey
    created = run(surface.recurring_create(recurring()))["recurring"]
    update = operator_message(
        "schedule.recurring.update", recurring_id=created["recurring_id"],
        expected_generation=created["generation"], routing={**INTENT, "complexity": "high"},
    )
    first = run(surface.recurring_update(update))
    assert first["recurring"]["routing"]["complexity"] == "high"
    assert spawn.admissions[-1]["_routing_schedule_owner"]["stream_id"] == ACTOR
    publish(store, 2, ROUTE_B)
    assert run(surface.recurring_update(update)) == first
    with pytest.raises(VerbError, match="different operation fields"):
        run(surface.recurring_update({**update, "routing": {**INTENT, "complexity": "routine"}}))
    used = run(surface.recurring_run(request("schedule.recurring.run", recurring_id=created["recurring_id"])))
    run(surface.schedule_run(request("schedule.run", schedule_id=used["schedule_id"])))
    assert spawn.proofs[-1]["owner"]["session_generation"] == GENERATION
    assert len(spawn.admissions) == 2


def test_recurring_manual_retry_does_not_materialise_again(journey):
    store, spawn, surface = journey
    created = run(surface.recurring_create(recurring()))["recurring"]
    msg = request("schedule.recurring.run", recurring_id=created["recurring_id"])
    first = run(surface.recurring_run(msg))
    run(surface.schedule_run(request("schedule.run", schedule_id=first["schedule_id"])))
    publish(store, 2, ROUTE_B)
    assert run(surface.recurring_run(msg)) == first
    assert len(occurrence_rows(store)) == len(spawn.effects) == 1


def test_unbound_seat_cannot_pin_or_pass_a_legacy_tuple(journey):
    _, _, surface = journey
    with pytest.raises(VerbError) as exc:
        run(surface.schedule_insert(one_shot(routing={**INTENT, "override": {
            "provider": "codex", "model": "model-a", "reason": "Fixture pin", "authority_ref": "fixture",
        }})))
    assert exc.value.code == "model_routing_schedule_pin_stale"
    with pytest.raises(VerbError) as exc:
        run(surface.schedule_insert(one_shot(provider="codex")))
    assert exc.value.code == "model_routing_schedule_intent"


def test_sealed_dispatch_reconciles_original_delivery_after_restart(journey):
    store, spawn, surface = journey
    created = run(surface.schedule_insert(one_shot()))["schedule"]
    dispatch = effect_request(created)

    async def interrupted(msg, host):
        proof = await store.read_feature(lambda conn: schedule_dispatch(conn, msg, host))
        assert not proof["sealed"]
        with pytest.raises(VerbError) as exc:
            await store.read_feature(lambda conn: schedule_dispatch(
                conn, {**msg, "routing": {**INTENT, "complexity": "high"}}, host))
        assert exc.value.code == "model_routing_schedule_proof"
        await store.set_spawn_outcome(
            host, "scheduled-child", "delivered", request_id=msg["request_id"],
            idempotency_key=msg["idempotency_key"], delivery_receipt={"state": "not_requested"},
            effective_model=ROUTE_A["model"], effective_effort=ROUTE_A["effort"],
        )
        proved = await store.read_feature(lambda conn: schedule_dispatch(conn, msg, host))
        assert proved["sealed"]
        fresh_recheck = await store.read_feature(lambda conn: schedule_dispatch(conn, msg, host, recheck=True))
        assert fresh_recheck["owner"]["session_generation"] == GENERATION
        raise asyncio.CancelledError

    spawn.spawn = interrupted
    with pytest.raises(asyncio.CancelledError):
        run(surface.schedule_run(dispatch))
    publish(store, 2, ROUTE_B)
    publish(store, 3, ROUTE_A)
    restarted_store = Store(store.path)
    store.stop()
    restarted_store.start()
    try:
        run(install_schema(restarted_store))
        restarted = WindowSchedule(restarted_store, surface.sessions, surface.comms, spawn, local_host=surface.sessions.local_host)
        restarted.mark_store_ready()
        run(restarted.recover())
        replay = run(restarted.schedule_run(dispatch))
        assert replay["recovered"] is True
        assert replay["schedule"]["state"] == "fired"
        assert replay["spawn"]["effective_model"] == ROUTE_A["model"]
        assert json.loads(run(restarted_store.get("fixture-policy"))) == {"revision": 3, **ROUTE_A}
        assert spawn.effects == []
    finally:
        restarted_store.stop()


def test_bound_desk_pin_requires_the_same_binding_at_fire(tmp_path):
    from test_recurring_retirement import A, B, C, retirement_harness

    async def exercise():
        async with retirement_harness(tmp_path) as h:
            await install_schema(h.store)
            original = h.spawn.admit_schedule

            async def admit(msg, host, *, admission_name):
                result = await original(msg, host, admission_name=admission_name)
                result["routing"] = msg["routing"]
                return result

            h.spawn.admit_schedule = admit
            await h.bind(A, B)
            pin = {**INTENT, "override": {"provider": "codex", "model": "model-a",
                                        "reason": "Fixture pin", "authority_ref": "fixture"}}
            fields = {"spec_ids": [SPEC], "role": "worker", "objective": "Exercise pin",
                      "fires_at_utc": future_time(), "routing": pin}
            valid = await h.rpc("schedule.insert", B, **fields)
            assert valid["schedule"]["routing_pinned"] is True
            assert "authority_ref" not in json.dumps(valid)
            first = await h.rpc("schedule.run", B, schedule_id=valid["schedule"]["schedule_id"])
            assert first["type"] == "schedule.run.ok"
            assert h.spawn.calls[0]["routing"] == pin
            ordinary = await h.rpc("schedule.insert", B, **{**fields, "routing": INTENT})
            await h.rpc("schedule.run", B, schedule_id=ordinary["schedule"]["schedule_id"])
            assert h.spawn.calls[1]["routing"] == INTENT

            stale = await h.rpc("schedule.insert", B, **fields)
            await h.bind(B, C)
            stopped = await h.surface._fire_schedule(stale["schedule"]["schedule_id"])
            assert stopped["type"] == "schedule.run.deferred"
            assert stopped["error_code"] == "model_routing_schedule_pin_stale"
            assert len(h.spawn.calls) == 2

    run(exercise())


def test_bound_desk_can_change_account_without_replacing_routing(tmp_path):
    from test_recurring_retirement import A, B, OTHER, retirement_harness

    async def exercise():
        async with retirement_harness(tmp_path) as h:
            await install_schema(h.store)
            original = h.spawn.admit_schedule

            async def admit(msg, host, *, admission_name):
                result = await original(msg, host, admission_name=admission_name)
                result.update(routing=msg["routing"], account=msg["account"])
                return result

            h.spawn.admit_schedule = admit
            await h.bind(A, B)
            created = await h.rpc(
                "create", OTHER, name="Fixture recurrence", every="daily", at_time="02:00",
                tz="UTC", role="worker", spec_ids=[SPEC], initial_prompt="Synthetic work.",
                objective="Fixture recurrence", parent="none", routing=INTENT, account="first",
            )
            rid = created["recurring"]["recurring_id"]
            before = await h.row(rid)
            moved = await h.rpc("update", recurring_id=rid, account="second", reason="Fixture account update")
            assert moved["recurring"]["account"] == "second"
            after = await h.row(rid)
            assert after["routing_template_json"] == before["routing_template_json"]
            assert h.spawn.admissions[-1]["_routing_schedule_owner"]["stream_id"] == OTHER
            assert json.loads(after["account_owner_json"])["kind"] == "front_desk"
            refused = await h.rpc("update", recurring_id=rid, provider="claude", reason="Fixture provider change")
            assert refused["error_code"] == "model_routing_schedule_intent"

    run(exercise())
