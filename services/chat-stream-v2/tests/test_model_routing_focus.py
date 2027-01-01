"""Exercise profile selection and comparison with synthetic stores."""
import asyncio

import pytest
import pytest_asyncio

import model_routing_store as db
from _shared.spawn_profiles import catalog
from model_routing_policy import ASSIGNMENTS, RoutingError, check_retained, resolve, validate_policy
from sessions import VerbError
from tests.test_model_routing_integration import HOST, OP, WIRE, call, draft, instance, publish, seat


def profile(provider="codex"):
    data = draft("high")
    for row in data["roles"].values():
        row["preferred_provider"] = provider
    for role, case in ASSIGNMENTS.items():
        data["roles"][role]["exceptions"] = [dict(dimension="assignment", match=case, preferred_provider=provider)]
    data.update(version=2, preferred_provider=provider, assignment_rules=dict(
        source_digest="b" * 64, preservation=False, difficult_lanes=[],
        account={"codex": ["primary", "spare"], "claude": ["primary"]}))
    return data


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_profile_follows_choices_and_current_grants(provider):
    data = profile(provider)
    other = "claude" if provider == "codex" else "codex"
    qa = data["roles"]["qa"]
    qa["exceptions"] = [dict(dimension="assignment", match="important_review", preferred_provider=other)]
    validate_policy(data, catalog())
    ctx = dict(role="qa", phase="spec", complexity="very_high", producer_providers=[provider])
    assert resolve(data, ctx, catalog())["provider"] == provider
    assert resolve(data, dict(ctx, role="worker"), catalog())["complexity"] == "very_high"
    assert resolve(data, dict(ctx, assignment=dict(impact="spec")), catalog())["provider"] == other
    kept = dict(provider=other, **qa["choices"][other])
    assert check_retained(data, ctx, catalog(), **kept)["provider"] == other
    with pytest.raises(RoutingError):
        check_retained(data, ctx, catalog(), **dict(kept, effort="medium"))
    qa["grants"].pop(other)
    with pytest.raises(RoutingError):
        check_retained(data, ctx, catalog(), **kept)


@pytest.mark.parametrize("provider,aliases", [("codex", []), ("codex", ["primary"] * 2),
    ("codex", ["primary", "other", "third"]), ("codex", ["primary", "bad/path"]),
    ("claude", ["primary", "spare"]), ("claude", ["spare"]), ("claude", "primary")])
def test_invalid_account_order(provider, aliases):
    data = profile()
    data["assignment_rules"]["account"][provider] = aliases
    with pytest.raises(RoutingError):
        validate_policy(data, catalog())


@pytest.mark.asyncio
async def test_failed_comparison_write_cannot_block_launch(instance, monkeypatch):
    ctl, pane = instance
    await publish(ctl, draft("high"), mode="compare")
    def broken(*args, **kwargs):
        raise RuntimeError("synthetic comparison failure")
    monkeypatch.setattr(db, "record", broken)
    msg = {k: v for k, v in WIRE.items() if k not in ("routing", "role")}
    response = await ctl.spawn(dict(msg, provider="claude", **draft()["roles"]["worker"]["choices"]["claude"]), HOST)
    assert pane.created == 1
    assert response["model_routing"]["actual"]["effort"] == "medium"


def pool(accounts, alias, pct, limit, *, revision=1, age=0, blocked=False):
    from test_account_rotation import binding, observation, NOW
    from account_pool_control import pool_key, write

    cell = binding(alias)
    reading = observation(cell, NOW - age)
    reading["windows"]["weekly"]["pct"] = pct
    accounts.observe(cell.key, reading, now=NOW)
    with accounts.conn:
        write(accounts, pool_key(cell.provider, cell.pool_id), dict(
            revision=revision, stop_pct=limit, window="weekly", blocked=blocked))


def choose(accounts, **kwargs):
    from test_account_rotation import NOW
    from model_routing import ordered_account

    return ordered_account(accounts.conn, profile(), "host-a", "codex", now=NOW, **kwargs)


def test_limit_change_between_starts_and_before_effect():
    from test_account_rotation import inventory, binding
    from model_routing import _check_account

    accounts = inventory()
    pool(accounts, "primary", 72, 70)
    pool(accounts, "spare", 40, 100)
    first = choose(accounts)
    assert first["alias"] == "spare"
    assert accounts.defaults() == []
    row = dict(provider="codex", account_binding=binding("spare").public())
    _check_account(dict(policy=profile()), row, first)
    for key in ("host", "provider", "generation", "pool_id", "alias"):
        with pytest.raises(VerbError):
            _check_account(dict(policy=profile()), dict(row, account_binding={**row["account_binding"], key: "changed"}), first)
    pool(accounts, "spare", 40, 20, revision=2)
    with pytest.raises(VerbError) as err:
        choose(accounts)
    assert err.value.code == "account_pool_cap_reached"
    pool(accounts, "primary", 72, 80, revision=2)
    assert choose(accounts)["alias"] == "primary"


@pytest.mark.parametrize("alias", ["primary", "spare"])
@pytest.mark.parametrize("change", [dict(limit=None), dict(blocked=True), dict(age=700)])
def test_fallback_requires_both_current_controls_and_fresh_pools(alias, change):
    from test_account_rotation import inventory
    accounts = inventory()
    for name in ("primary", "spare"):
        options = dict(limit=50)
        if name == alias:
            options.update(change)
        pool(accounts, name, 50 if name == "primary" else 49, **options)
    with pytest.raises(VerbError):
        choose(accounts)


def test_pinned_account_never_substituted():
    from test_account_rotation import inventory
    accounts = inventory()
    pool(accounts, "primary", 51, 50)
    pool(accounts, "spare", 30, 50)
    with pytest.raises(VerbError):
        choose(accounts, requested="primary")
    pool(accounts, "primary", 51, 90, revision=2)
    with pytest.raises(VerbError):
        choose(accounts, requested="spare")


@pytest.mark.asyncio
async def test_differences_only_and_actual_refusal(instance, monkeypatch):
    ctl, pane = instance
    await publish(ctl, draft("high"), mode="compare")
    legacy = {k: v for k, v in WIRE.items() if k not in ("routing", "role")}
    def request(name, effort):
        return dict(legacy, session_name=name, request_id=name, idempotency_key=name,
                    provider="claude", **draft(effort)["roles"]["worker"]["choices"]["claude"])
    await ctl.spawn(request("same", "high"), HOST)
    await ctl.spawn(request("different", "medium"), HOST)
    async def refuse(*args, **kwargs):
        raise VerbError("fixture_refusal", "original refusal")
    monkeypatch.setattr(ctl, "_resolve_launch", refuse)
    with pytest.raises(VerbError) as denied:
        await ctl.spawn(request("blocked", "medium"), HOST)
    assert denied.value.code == "fixture_refusal" and denied.value.extra == {}
    assert pane.created == 2
    rows = (await call(ctl, "differences"))["differences"]
    assert [r["differences"] for r in rows] == [["refusal"], ["effort"]]
    assert rows[0]["actual"]["error_code"] == "fixture_refusal"
    assert rows[1]["actual"]["effort"] == "medium" and rows[1]["proposed"]["effort"] == "high"
    assert await ctl.store.submit(lambda c: c.execute(
        "SELECT count(*) FROM routing_decisions WHERE generation IS NOT NULL").fetchone()[0]) == 0


@pytest.mark.asyncio
async def test_focus_only_current_desk_and_exact_operator_preview(instance, monkeypatch):
    import model_routing_rpc as rpc
    ctl, _ = instance
    auth, _ = await seat(ctl)
    data = profile()
    preview = await call(ctl, "preview", policy=data, mode="compare")
    grant = dict(request_id="grant", mode="compare", policy=data, expected_revision=0,
                 confirm_source=preview["confirm_source"], confirm_policy=preview["confirm_policy"],
                 reason="Fixture decision")
    use = dict(provider="codex", request_id="apply", _auth_context=auth)
    with pytest.raises(VerbError):
        await call(ctl, "focus", **use)
    monkeypatch.setattr(rpc.authority, "configured", lambda conn: True)
    monkeypatch.setattr(rpc.authority, "holder_is", lambda conn, sid, gen:
                        (sid, gen) == (auth["stream_id"], auth["session_generation"]))
    for changes in (dict(_auth_context=auth), dict(confirm_source="0"*64), dict(mode="off"),
                    dict(confirm_policy="0"*64), dict(policy=profile("claude"))):
        with pytest.raises(VerbError):
            await call(ctl, "authorize_focus", **{**grant, **changes})
    with pytest.raises(VerbError):
        await call(ctl, "focus", **use)
    receipt = await call(ctl, "authorize_focus", **grant)
    assert receipt["confirm_policy"] == preview["confirm_policy"]
    assert (await call(ctl, "get"))["revision"] == 0
    for changes in (dict(provider="claude"), dict(mode="enforce"), dict(policy=profile("claude")),
                    dict(_auth_context=OP), dict(_auth_context=dict(auth, session_generation="old"))):
        with pytest.raises(VerbError):
            await call(ctl, "focus", **{**use, **changes})
    with pytest.raises(VerbError):
        await call(ctl, "publish", **grant, _auth_context=auth)
    result = await call(ctl, "focus", **use)
    assert result["revision"] == 1 and result["mode"] == "compare"
    assert await call(ctl, "focus", **use) == result
    with pytest.raises(VerbError):
        await call(ctl, "focus", **dict(use, request_id="repeat"))
    other = profile("claude")
    view = await call(ctl, "preview", policy=other, mode="compare")
    await call(ctl, "authorize_focus", **dict(grant, request_id="other", policy=other, expected_revision=1,
                                              confirm_policy=view["confirm_policy"]))
    changed = await call(ctl, "focus", **dict(use, request_id="switch", provider="claude"))
    assert changed["revision"] == 2 and changed["mode"] == "compare"
    assert (await call(ctl, "get"))["policy"] == other
    forbidden = await call(ctl, "preview", policy=data, mode="enforce")
    with pytest.raises(VerbError):
        await call(ctl, "authorize_focus", **dict(grant, expected_revision=2, request_id="enforce",
            mode="enforce", confirm_policy=forbidden["confirm_policy"]))


async def seed_order(runtime, *, primary=80, spare=40, spare_limit=50):
    from test_account_rotation import binding, observation
    from test_account_pool_control import OPERATOR
    for alias, pct, limit in [("primary", primary, 80), ("spare", spare, spare_limit)]:
        cell = await runtime.run(lambda a: a.bound(binding(alias, host=HOST).key))
        now = runtime.clock()
        usage = observation(cell, now)
        usage["windows"]["weekly"].update(pct=pct, reset_at=now + 1000)
        await runtime.record_observation(cell, usage)
        await runtime.operation(dict(action="pool-control-set", provider="codex", pool_id=cell.pool_id,
            expected_revision=0, operation_id="fixture-" + alias, blocked=False, stop_pct=limit, window="weekly",
            reason="Owned order exercise", authority_ref="fixture-order", _auth_context=OPERATOR))


async def synthetic_policy(ctl, mode):
    data = profile()
    def write(conn):
        with conn:
            db.publish(conn, db.current(conn), dict(policy=data, mode=mode), "fixture", "synthetic setup", None)
    await ctl.store.submit(write)
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "compare"])
async def test_handoff_and_schedule_keep_literal_choice(instance, mode):
    ctl, pane = instance
    await publish(ctl, draft("high"), mode=mode)
    legacy = {k: v for k, v in WIRE.items() if k not in ("routing", "role")}
    literal = dict(legacy, provider="claude", **draft()["roles"]["worker"]["choices"]["claude"])
    admission = await ctl.admit_schedule(literal, HOST, admission_name="planned")
    assert admission["resolved_effort"] == "medium" and "routing" not in admission
    first = await ctl.spawn(literal, HOST)
    source = first["stream_id"]
    result = await ctl.spawn(dict(type="spawn", objective="Continue work", ready_marker="READY", handoff=True,
        handoff_from_stream_id=source, from_stream_id=source, caller_stream_id=source,
        session_name="next", request_id="handoff", idempotency_key="handoff",
        _auth_context=dict(token_verified=True, stream_id=source,
                           session_generation=first["session"]["session_generation"])), HOST)
    assert pane.created == 2 and result["handoff"]["state"] == "complete"
    assert result["session"]["effective_effort"] == "medium"
    assert len((await call(ctl, "differences"))["differences"]) == (2 if mode == "compare" else 0)


@pytest_asyncio.fixture
async def journey(tmp_path):
    from test_account_schedule_journey import fixture
    context = await fixture(tmp_path)
    store, _, _, ctl, _, _ = context
    try:
        yield context
    finally:
        for task in tuple(ctl._background_spawns):
            task.cancel()
        await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
        store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "compare", "enforce"])
async def test_account_order_real_selection_and_replay(journey, mode):
    from test_account_schedule_journey import SPEC
    from test_account_pool_control import OPERATOR
    store, runtime, pane, ctl, _, message = journey
    await seed_order(runtime)
    data = await synthetic_policy(ctl, mode)
    fields = (dict(routing=dict(version=1, complexity="medium")) if mode == "enforce" else
              dict(provider="codex", **data["roles"]["worker"]["choices"]["codex"]))
    msg = message("spawn", spec_id=SPEC, initial_prompt="native user prompt", objective="Check order",
                  idempotency_key="ordered", **fields)
    if mode != "enforce":
        with pytest.raises(VerbError) as err:
            await ctl._spawn_guarded(dict(msg), HOST)
        assert err.value.code == "account_pool_cap_reached" and pane.launches == 0
        rows = (await call(ctl, "differences"))["differences"]
        if mode == "compare":
            assert rows[0]["proposed"]["account"] == "spare"
            assert rows[0]["actual"]["error_code"] == err.value.code
        else:
            assert not rows
        return
    first = await ctl._spawn_guarded(dict(msg), HOST)
    assert first["model_routing"]["account"]["alias"] == "spare"
    assert pane.launches == 1
    await runtime.operation(dict(action="pool-control-set", provider="codex", pool_id="pool-spare",
        expected_revision=1, operation_id="lower", blocked=False, stop_pct=20, window="weekly",
        reason="Change between starts", authority_ref="fixture-order", _auth_context=OPERATOR))
    replay = await ctl._spawn_guarded(dict(msg), HOST)
    assert replay["stream_id"] == first["stream_id"]
    with pytest.raises(VerbError) as err:
        await ctl._spawn_guarded(dict(msg, request_id="new", idempotency_key="new"), HOST)
    assert err.value.code == "account_pool_cap_reached" and pane.launches == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["selection", "effect"])
async def test_changed_order_cannot_pass_admission_or_effect(journey, monkeypatch, point):
    import model_routing
    from test_account_schedule_journey import SPEC
    from test_account_pool_control import OPERATOR
    store, runtime, pane, ctl, _, message = journey
    await seed_order(runtime)
    await synthetic_policy(ctl, "enforce")
    async def change():
        await runtime.operation(dict(action="pool-control-set", provider="codex", pool_id="pool-primary",
            expected_revision=1, operation_id="raise", blocked=False, stop_pct=90, window="weekly",
            reason="Primary available again", authority_ref="changed-order", supersedes_authority_ref="fixture-order", _auth_context=OPERATOR))
    if point == "selection":
        select = runtime.choose_launch
        async def before_admission(**kwargs):
            selected = await select(**kwargs)
            await change()
            return selected
        monkeypatch.setattr(runtime, "choose_launch", before_admission)
    else:
        effect = model_routing.effect
        async def before_process(*args, **kwargs):
            await change()
            return await effect(*args, **kwargs)
        monkeypatch.setattr(model_routing, "effect", before_process)
    msg = message("spawn", spec_id=SPEC, objective="Check ordering again",
                  initial_prompt="native user prompt", routing=dict(version=1, complexity="medium"))
    with pytest.raises(VerbError) as err:
        await ctl._spawn_guarded(msg, HOST)
    assert err.value.code == "routing_context_changed" and pane.launches == 0


@pytest.mark.asyncio
async def test_retained_review_rechecks_binding_and_control_revision(journey):
    from test_account_pool_control import OPERATOR
    from test_model_routing_qa import assign, intent, send_msg
    from model_routing import check_reviewer
    store, runtime, _, ctl, _, _ = journey
    await seed_order(runtime)
    data = await synthetic_policy(ctl, "enforce")
    producer = await assign(store, ctl.sessions, runtime.comms, "builder")
    actor = await store.fetch_session(HOST, "lead")
    target = await store.fetch_session(HOST, "qa1")
    pair = data["roles"]["qa"]["choices"]["codex"]
    binding = await runtime.run(lambda a: a.select(host=HOST, provider="codex", alias="spare"))
    row = dict(target, provider="codex", effective_model=pair["model"], effective_effort=pair["effort"],
               account_binding=binding.public())
    msg = send_msg("qa1", 5, routing=intent(producer), phase="qa")
    def check(conn, target=row):
        with conn:
            return check_reviewer(conn, msg, target, actor, repair=True)
    assert (await store.submit(check))["proposed_account"]["alias"] == "spare"
    changed = dict(row, account_binding=dict(row["account_binding"], generation="different"))
    with pytest.raises(VerbError) as err:
        await store.submit(lambda conn: check(conn, changed))
    assert err.value.code == "routing_account_forbidden"
    await runtime.operation(dict(action="pool-control-set", provider="codex", pool_id="pool-spare",
        expected_revision=1, operation_id="revision", blocked=False, stop_pct=60, window="weekly",
        reason="New control", authority_ref="changed-order", supersedes_authority_ref="fixture-order", _auth_context=OPERATOR))
    with pytest.raises(VerbError) as err:
        await store.submit(check)
    assert err.value.code == "routing_context_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "compare"])
async def test_actual_default_and_schedule_fire_are_unchanged(journey, mode):
    from datetime import datetime, timedelta, timezone
    from test_account_schedule_journey import SPEC
    from model_routing_qa import PRODUCERS

    store, runtime, pane, ctl, surface, message = journey
    await seed_order(runtime, primary=45)
    await runtime.run(lambda a: a.set_default(host=HOST, provider="codex", alias="spare"))
    data = await synthetic_policy(ctl, mode)
    template = dict(provider="codex", **data["roles"]["worker"]["choices"]["codex"],
                    spec_ids=[SPEC], initial_prompt="native user prompt", objective="Keep literal settings")
    await ctl._spawn_guarded(message("spawn", **template), HOST)
    pane.alive = False  # The single-pane test double has no per-name state.
    created = await surface.schedule_insert(message("schedule.insert", target_host=HOST,
        fires_at_utc=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), **template))
    await surface._fire_schedule(created["schedule"]["schedule_id"])
    assert pane.launches == 2
    rows = [row for row in await store.list_sessions() if row.get("account_binding")]
    assert [r["account_binding"]["alias"] for r in rows] == ["spare", "spare"]
    for row in rows:
        assert await store.submit(lambda c: c.execute(
            f"SELECT 1 FROM {PRODUCERS} WHERE stream_id=? AND generation=? AND spec_id=?",
            (row["stream_id"], row["session_generation"], SPEC)).fetchone())
    results = (await call(ctl, "differences"))["differences"]
    if mode == "compare":
        scheduled, ordinary = results
        assert scheduled["proposed"]["error_code"] == "model_routing_schedule_intent"
        assert ordinary["differences"] == ["account"]
        assert ordinary["proposed"]["account"] == "primary" and ordinary["account"]["alias"] == "spare"
    else:
        assert not results


@pytest.mark.asyncio
async def test_same_refusal_on_different_pools_is_a_difference(journey):
    from test_account_schedule_journey import SPEC
    _, runtime, pane, ctl, _, message = journey
    await seed_order(runtime, spare=50)
    data = await synthetic_policy(ctl, "compare")
    choice = data["roles"]["worker"]["choices"]["codex"]
    msg = message("spawn", spec_id=SPEC, provider="codex", **choice, initial_prompt="native user prompt",
                  objective="Compare two capped pools", idempotency_key="both-capped")
    with pytest.raises(VerbError) as err:
        await ctl._spawn_guarded(msg, HOST)
    assert err.value.code == "account_pool_cap_reached" and pane.launches == 0
    [entry] = (await call(ctl, "differences"))["differences"]
    assert entry["differences"] == ["account"]
    for side, alias in (("actual", "primary"), ("proposed", "spare")):
        assert entry[side] == dict(**choice, provider="codex", error_code=err.value.code,
                                   account=alias, pool_id="pool-" + alias)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["account_unavailable", "provider_cli_pin_mismatch"])
@pytest.mark.parametrize("mode,default", [("off", "spare"), ("compare", "primary"), ("compare", "spare")])
async def test_refusal_before_quota_check_compares_the_attempted_accounts(journey, code, mode, default):
    from provider_cli_fixtures import release_pair, seed_pin
    from test_account_rotation import binding
    from test_account_schedule_journey import SPEC

    _, runtime, pane, ctl, _, message = journey
    await seed_order(runtime, primary=45)
    if default != "primary":
        await runtime.run(lambda a: a.set_default(host=HOST, provider="codex", alias=default))
    data = await synthetic_policy(ctl, mode)
    if code == "account_unavailable":
        for alias in ("primary", "spare"):
            key = binding(alias, host=HOST).key
            await runtime.run(lambda a: a.failure(key, "identity", now=runtime.clock()))
    else:
        pin = release_pair()
        pin["providers"]["codex"]["version"] = "0.161.0"
        await seed_pin(runtime, pin)

    choice = data["roles"]["worker"]["choices"]["codex"]
    msg = message("spawn", spec_id=SPEC, provider="codex", **choice, initial_prompt="native user prompt",
                  objective="Compare refused starts", idempotency_key="before-quota")
    with pytest.raises(VerbError) as err:
        await ctl._spawn_guarded(msg, HOST)
    assert err.value.code == code and err.value.extra["account"] == default
    assert "pool_id" not in err.value.extra and pane.launches == 0
    rows = (await call(ctl, "differences"))["differences"]
    if mode == "off" or default == "primary":
        assert rows == []
        return
    [entry] = rows
    assert entry["differences"] == ["account"]
    for side, alias in (("actual", default), ("proposed", "primary")):
        assert entry[side] == dict(**choice, provider="codex", error_code=code,
                                   account=alias, pool_id="pool-" + alias)


@pytest.mark.parametrize("mode", ["off", "compare"])
def test_assistant_model_change_keeps_the_requested_choice(tmp_path, monkeypatch, mode):
    from test_assistant_model import SECOND, SEAT_A, journey as assistant_journey, open_assistants, settled

    async def change(h):
        ctl = h.server.spawnctl
        await synthetic_policy(ctl, mode)
        done = await settled(h, SECOND)
        assert done["change"]["state"] == "complete"
        assert [done[k] for k in ("provider", "model", "effort")] == SECOND.split("/")
        assert done["stream_id"] != SEAT_A
        assert await open_assistants(h) == [done["stream_id"]]
        rows = (await call(ctl, "differences"))["differences"]
        if mode == "compare":
            [entry] = rows
            assert [entry["actual"][k] for k in ("provider", "model", "effort")] == SECOND.split("/")
        else:
            assert rows == []

    assistant_journey(tmp_path, monkeypatch, change)


def test_missing_fallback_does_not_inherit_the_primary_pool():
    from model_routing import ordered_account
    from test_account_rotation import NOW, inventory

    accounts = inventory()
    pool(accounts, "primary", 50, 50)
    policy = profile()
    policy["assignment_rules"]["account"]["codex"] = ["primary", "absent"]
    attempt = {}
    with pytest.raises(VerbError) as err:
        ordered_account(accounts.conn, policy, "host-a", "codex", now=NOW, attempt=attempt)
    assert err.value.code == "account_unconfigured"
    assert attempt == dict(alias="absent", pool_id=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,write_error", [("off", False), ("compare", False), ("compare", True)])
@pytest.mark.parametrize("point,code", [
    ("claim", "stream_id_unavailable"),
    ("admit", "account_pool_cap_reached"),
    ("default", "account_default_stale"),
])
async def test_refusal_after_selection_keeps_the_original_binding(journey, monkeypatch, mode, write_error, point, code):
    from test_account_schedule_journey import SPEC, cap_fixture_pool

    store, runtime, pane, ctl, _, message = journey
    await seed_order(runtime, primary=45)
    await runtime.run(lambda a: a.set_default(host=HOST, provider="codex", alias="spare"))
    data = await synthetic_policy(ctl, mode)
    choose = runtime.choose_launch

    async def change_before_admission(**kwargs):
        selected = await choose(**kwargs)
        assert selected.alias == "spare"
        if point == "default":
            await runtime.run(lambda a: a.set_default(host=HOST, provider="codex", alias="primary"))
        elif point == "claim":
            assert await store.reserve_stream_id(HOST, "later", ttl_s=60, request_id="another", nonce="other")
        else:
            await cap_fixture_pool(runtime, pct=50, revision=1)
        return selected

    monkeypatch.setattr(runtime, "choose_launch", change_before_admission)
    writes = []
    if write_error:
        def fail(conn, receipt):
            writes.append(receipt["actual"]["error_code"])
            raise RuntimeError("unavailable comparison store")
        monkeypatch.setattr(db, "record", fail)
    choice = data["roles"]["worker"]["choices"]["codex"]
    msg = message("spawn", session_name="later", spec_id=SPEC, provider="codex", **choice,
                  initial_prompt="native user prompt", objective="Compare the final admission", idempotency_key="late-limit")
    with pytest.raises(VerbError) as err:
        await ctl._spawn_guarded(msg, HOST)
    assert err.value.code == code and pane.launches == 0
    assert "model_routing" not in err.value.extra
    rows = (await call(ctl, "differences"))["differences"]
    assert writes == ([code] if write_error else [])
    if mode == "off" or write_error:
        assert not rows
        return
    [entry] = rows
    assert entry["stream_id"] == f"{HOST}:later"
    assert entry["actual"] == dict(**choice, provider="codex", account="spare",
                                   pool_id="pool-spare", error_code=err.value.code)
    decision = (await call(ctl, "decision", decision_id=entry["decision_id"]))["decision"]
    assert "native user prompt" not in str(decision)
    assert not {"home", "observer", "token_hash", "jsonl_path"} & decision.keys()
    assert entry["proposed"]["account"] == "primary"
    assert entry["differences"] == ["refusal", "account"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["claim", "success", "review"])
async def test_answer_precedes_a_slow_comparison(journey, monkeypatch, kind):
    import threading
    from test_account_schedule_journey import SPEC

    store, runtime, pane, ctl, _, message = journey
    await seed_order(runtime, primary=45)
    await runtime.run(lambda a: a.set_default(host=HOST, provider="codex", alias="spare"))
    policy = await synthetic_policy(ctl, "compare")
    entered, release = threading.Event(), threading.Event()
    if kind == "claim":
        assert await store.reserve_stream_id(HOST, "first", ttl_s=60, request_id="other", nonce="taken")

    def slow(conn, receipt, *args, **kwargs):
        entered.set()
        release.wait(8)
        raise RuntimeError("slow observation failure")

    monkeypatch.setattr(db, "record", slow)
    msg = message("spawn", session_name="first", spec_id=SPEC, idempotency_key="first", provider="codex",
                  initial_prompt="native user prompt", objective="Check admission",
                  **policy["roles"]["worker"]["choices"]["codex"])
    if kind == "review":
        from test_qa_dispatch_counter import send_msg
        first = asyncio.create_task(runtime.comms.send(send_msg("qa2", 9)))
    else:
        first = asyncio.create_task(ctl.spawn(msg, HOST))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert first.done()
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
    if kind == "claim":
        assert isinstance(first.exception(), VerbError) and first.exception().code == "stream_id_unavailable"
    elif kind == "review":
        assert first.result()["delivery"] == "landed"
    else:
        assert first.result()["stream_id"] == f"{HOST}:first"
    assert pane.launches == int(kind == "success")
    assert not (await call(ctl, "differences"))["differences"]
    assert store.model_routing.comparisons.dropped == 1


@pytest.mark.asyncio
async def test_comparison_queue_counts_overflow_and_expired_writes(instance, monkeypatch):
    from types import SimpleNamespace

    ctl, _ = instance
    hooks = ctl.store.model_routing
    samples = hooks.comparisons
    monkeypatch.setattr(samples, "limit", 2)
    monkeypatch.setattr(samples, "lifetime", 0)
    for _ in range(3):
        samples.offer({})
    assert len(samples.queue) == 2 and samples.dropped == 1
    await samples.worker
    assert not samples.queue and samples.dropped == 3
    registry = SimpleNamespace(load=lambda: SimpleNamespace(credentials={OP["credential_id"]: {"active": True}}))
    result = await hooks.settings(dict(action="differences", _auth_context=OP), registry)
    assert result["dropped"] == 3 and result["differences"] == []

    # A slow insert that passes its deadline before commit rolls back.
    await publish(ctl, draft("high"), mode="compare")
    clock = SimpleNamespace(monotonic=lambda: 1, time=lambda: 100)
    monkeypatch.setattr(db, "time", clock)
    monkeypatch.setattr(samples, "lifetime", 1)
    record = db.record

    def slow(conn, row):
        record(conn, row)
        clock.monotonic = lambda: 3

    monkeypatch.setattr(db, "record", slow)
    samples.offer(dict(decision_id="late", revision=1, differences=["account"]))
    await samples.worker
    assert clock.monotonic() == 3
    assert samples.dropped == 4
    assert not await ctl.store.submit(lambda c: c.execute(
        "SELECT 1 FROM routing_decisions WHERE decision_id='late'").fetchone())


def hold_comparison(store, monkeypatch):
    samples = store.model_routing.comparisons
    waiting, release = asyncio.Event(), asyncio.Event()
    submit = store.submit

    async def delayed(fn, **kwargs):
        if asyncio.current_task() is samples.worker:
            waiting.set()
            await release.wait()
        return await submit(fn, **kwargs)

    monkeypatch.setattr(store, "submit", delayed)
    return waiting, release


@pytest.mark.asyncio
async def test_second_launch_passes_a_waiting_comparison(journey, monkeypatch):
    from types import SimpleNamespace
    from test_account_schedule_journey import SPEC

    store, runtime, pane, ctl, _, message = journey
    await seed_order(runtime, primary=45)
    await runtime.run(lambda a: a.set_default(host=HOST, provider="codex", alias="spare"))
    policy = await synthetic_policy(ctl, "compare")
    assert await store.reserve_stream_id(HOST, "taken", ttl_s=60, request_id="other", nonce="taken")
    samples = store.model_routing.comparisons
    clock = SimpleNamespace(monotonic=lambda: 1, time=db.time.time)
    monkeypatch.setattr(db, "time", clock)
    waiting, release = hold_comparison(store, monkeypatch)

    def launch(name):
        return ctl.spawn(message("spawn", session_name=name, spec_id=SPEC, idempotency_key=name,
                                 provider="codex", initial_prompt="native user prompt", objective="Check admission",
                                 **policy["roles"]["worker"]["choices"]["codex"]), HOST)

    try:
        with pytest.raises(VerbError) as err:
            await launch("taken")
        assert err.value.code == "stream_id_unavailable"
        await asyncio.wait_for(waiting.wait(), 3)
        assert (await asyncio.wait_for(launch("next"), 3))["stream_id"] == f"{HOST}:next"
        assert pane.launches == 1 and len(samples.queue) == 1
    finally:
        clock.monotonic = lambda: 3
        release.set()
    await samples.worker
    assert samples.dropped == 2
    assert not await store.submit(lambda c: c.execute("SELECT 1 FROM routing_decisions").fetchone())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "compare"])
async def test_comparison_drops_a_replaced_revision(instance, monkeypatch, mode):
    ctl, pane = instance
    await publish(ctl, draft("high"), mode="compare")
    samples = ctl.store.model_routing.comparisons
    waiting, release = hold_comparison(ctl.store, monkeypatch)
    msg = {k: v for k, v in WIRE.items() if k not in ("routing", "role")}
    try:
        await ctl.spawn(dict(msg, provider="claude", **draft()["roles"]["worker"]["choices"]["claude"]), HOST)
        await asyncio.wait_for(waiting.wait(), 3)
        await publish(ctl, draft(), rev=1, mode=mode)
    finally:
        release.set()
    await samples.worker
    assert pane.created == 1
    assert not await ctl.store.submit(lambda c: c.execute("SELECT 1 FROM routing_decisions").fetchone())
    assert samples.dropped == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("abort", [True, False])
async def test_comparison_never_claims_final_delivery(journey, abort):
    import sqlite3
    from test_account_schedule_journey import SPEC

    store, runtime, pane, ctl, _, message = journey
    await seed_order(runtime, primary=45)
    await runtime.run(lambda a: a.set_default(host=HOST, provider="codex", alias="spare"))
    policy = await synthetic_policy(ctl, "compare")
    msg = message("spawn", session_name="target", spec_id=SPEC, idempotency_key="proof", provider="codex",
                  initial_prompt="native user prompt", objective="Final outcome",
                  **policy["roles"]["worker"]["choices"]["codex"])
    if abort:
        def fail_delivery(conn):
            conn.execute("""CREATE TEMP TRIGGER fail_delivery BEFORE INSERT ON v2_spawn_outcomes
                WHEN NEW.state='delivered' BEGIN SELECT RAISE(ABORT, 'synthetic delivery failure'); END""")
            conn.commit()
        await store.submit(fail_delivery)
        with pytest.raises(sqlite3.IntegrityError, match="synthetic delivery failure"):
            await ctl.spawn(msg, HOST)
    else:
        reply = await ctl.spawn(msg, HOST)
    outcome = await store.get_spawn_outcome(HOST, "target")
    assert outcome["state"] == ("failed" if abort else "delivered")
    assert pane.launches == 1 and pane.alive == (not abort)
    [entry] = (await call(ctl, "differences"))["differences"]
    saved = (await call(ctl, "decision", decision_id=entry["decision_id"]))["decision"]
    raw = await store.submit(lambda c: c.execute(
        "SELECT json_extract(receipt, '$.delivery_outcome') FROM routing_decisions").fetchone()[0])
    assert raw == "outcome not recorded" and saved["outcome"] == "comparison"
    assert entry["actual"]["account"] == "spare" and entry["proposed"]["account"] == "primary"
    assert entry["delivery_outcome"] == saved["delivery_outcome"] == "outcome not recorded"
    if not abort:
        assert reply["model_routing"]["delivery_outcome"] == "outcome not recorded"
