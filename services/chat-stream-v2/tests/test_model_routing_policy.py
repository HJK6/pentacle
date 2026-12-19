from copy import deepcopy
import json
from pathlib import Path

import pytest

from model_routing_policy import (
    COMPLEXITIES,
    ROLES,
    RoutingError,
    check_retained,
    resolve,
    validate_policy,
)


DIALOG = "example-dialog-standard"
ECONOMY = "example-dialog-economy"
CODE = "example-code-standard"
PREMIUM = "example-code-premium"


def pair(model, effort="medium"):
    return {"model": model, "effort": effort}


def grant(status, *efforts):
    return {"status": status, "efforts": list(efforts)}


@pytest.fixture
def catalog():
    models = {
        "claude": {
            DIALOG: {"efforts": ["medium", "high"]},
            ECONOMY: {"efforts": ["medium"]},
        },
        "codex": {
            CODE: {"efforts": ["low", "medium", "high"]},
            PREMIUM: {"efforts": ["high", "xhigh"]},
        },
    }
    return {"models": models, "available_models": deepcopy(models)}


@pytest.fixture
def policy(catalog):
    row = {
        "choices": {"claude": pair(DIALOG), "codex": pair(CODE, "high")},
        "grants": {
            "claude": {DIALOG: grant("enabled", "medium", "high"),
                       ECONOMY: grant("forbidden")},
            "codex": {CODE: grant("enabled", "low", "medium", "high"),
                      PREMIUM: grant("desk_required", "high", "xhigh")},
        },
    }
    snapshot = {
        "version": 1,
        "providers": ["claude", "codex"],
        "preferred_provider": "claude",
        "qa_mode": "off",
        "elevated_minimum": "high",
        "roles": {role: deepcopy(row) for role in ROLES},
    }
    snapshot["roles"]["coordinator"].update(
        preferred_provider="claude",
        choices={"claude": pair(DIALOG, "high"), "codex": pair(CODE, "high")},
    )
    return validate_policy(snapshot, catalog)


def context(role="worker", complexity="medium", **extras):
    return {"role": role, "complexity": complexity, **extras}


def selection(result):
    return result["provider"], result["model"], result["effort"]


def refusal(code, action, *args, **kwargs):
    with pytest.raises(RoutingError) as exc:
        action(*args, **kwargs)
    assert exc.value.code == code
    return str(exc.value)


def test_minimal_example_valid_with_synthetic_catalog():
    fixture = Path(__file__).parent / "fixtures" / "model_routing_policy_minimal.json"
    policy = json.loads(fixture.read_text())
    models = {"codex": {"example-model": {"efforts": ["medium"]}}}
    catalog = {"models": models, "available_models": {"codex": ["example-model"]}}
    assert selection(resolve(validate_policy(policy, catalog), context(), catalog)) == (
        "codex", "example-model", "medium",
    )


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("complexity", COMPLEXITIES)
def test_every_role_and_class(policy, catalog, role, complexity):
    expected = "high" if role == "coordinator" else "medium"
    outcome = resolve(policy, context(role, complexity), catalog)
    assert selection(outcome) == ("claude", DIALOG, expected)
    assert outcome["complexity"] == complexity
    assert outcome["sources"]["provider"] == ("role" if role == "coordinator" else "fleet")


def test_qa_preference_changes_are_local_and_pins_survive_fleet_change(policy, catalog):
    qa, coordinator = context("qa", phase="qa"), context("coordinator")

    def outcomes():
        checked = validate_policy(policy, catalog)
        return selection(resolve(checked, qa, catalog)), selection(resolve(checked, coordinator, catalog))

    assert outcomes() == (("claude", DIALOG, "medium"), ("claude", DIALOG, "high"))
    policy["roles"]["qa"]["choices"]["claude"]["effort"] = "high"
    assert outcomes() == (("claude", DIALOG, "high"), ("claude", DIALOG, "high"))
    policy["roles"]["qa"]["preferred_provider"] = "codex"
    assert outcomes() == (("codex", CODE, "high"), ("claude", DIALOG, "high"))
    policy["preferred_provider"] = "codex"
    policy["roles"]["worker"]["preferred_provider"] = None
    checked = validate_policy(policy, catalog)
    assert selection(resolve(checked, context(), catalog)) == ("codex", CODE, "high")
    assert outcomes() == (("codex", CODE, "high"), ("claude", DIALOG, "high"))


def test_exception_precedence_and_exact_requester_identity(policy, catalog):
    policy["roles"]["qa"]["exceptions"] = [
        {"dimension": "requester_model", "match": {"provider": "codex", "model": CODE},
         "preferred_provider": "claude", "choices": {"claude": pair(DIALOG, "medium")}},
        {"dimension": "requester_provider", "match": "codex",
         "choices": {"claude": pair(DIALOG, "high"), "codex": pair(CODE, "medium")}},
        {"dimension": "phase", "match": "spec",
         "preferred_provider": "codex", "choices": {"codex": pair(CODE, "low")}},
        {"dimension": "complexity", "match": "high",
         "preferred_provider": "codex", "choices": {"codex": pair(CODE, "high")}},
    ]
    checked = validate_policy(policy, catalog)
    base = context("qa", "high")
    class_only = resolve(checked, base, catalog)
    assert selection(class_only) == ("codex", CODE, "high")
    assert class_only["sources"] == {"provider": "complexity", "pair": "complexity"}
    phase = resolve(checked, {**base, "phase": "spec"}, catalog)
    assert selection(phase) == ("codex", CODE, "low")
    assert phase["sources"] == {"provider": "phase", "pair": "phase"}
    by_provider = resolve(checked, {**base, "phase": "spec", "caller_provider": "codex",
                                    "caller_model": PREMIUM}, catalog)
    assert selection(by_provider) == ("codex", CODE, "medium")
    assert by_provider["sources"] == {"provider": "phase", "pair": "requester_provider"}
    by_model = resolve(checked, {**base, "phase": "spec", "caller_provider": "codex",
                                 "caller_model": CODE}, catalog)
    assert selection(by_model) == ("claude", DIALOG, "medium")
    assert by_model["sources"] == {"provider": "requester_model", "pair": "requester_model"}
    different_provider = resolve(checked, {**base, "phase": "spec", "caller_provider": "claude",
                                            "caller_model": CODE}, catalog)
    assert selection(different_provider) == ("codex", CODE, "low")
    assert selection(resolve(checked, context(caller_provider="codex", caller_model=CODE), catalog)) == (
        "claude", DIALOG, "medium",
    )


def test_floors_take_the_maximum_before_lookup(policy, catalog):
    policy["spec_minimums"] = {"fixture-spec": "very_high"}
    policy["roles"]["qa"]["exceptions"] = [
        {"dimension": "complexity", "match": "very_high", "preferred_provider": "codex"},
    ]
    checked = validate_policy(policy, catalog)
    risk = resolve(checked, context("qa", "routine", risk="elevated"), catalog)
    assert risk["complexity"] == "high"
    assert risk["reasons"] == ["Elevated risk raised complexity to high."]
    spec = resolve(checked, context("qa", "routine", risk="elevated", spec_id="fixture-spec"), catalog)
    assert spec["complexity"] == "very_high"
    assert spec["provider"] == "codex"
    producer = resolve(checked, context("qa", "routine", producer_complexity="very_high"), catalog)
    assert producer["complexity"] == "very_high"
    assert producer["provider"] == "codex"
    no_drop = resolve(checked, context("qa", "very_high", producer_complexity="routine"), catalog)
    assert no_drop["complexity"] == "very_high"
    assert no_drop["reasons"] == []


@pytest.mark.parametrize("updates", [
    {"version": True}, {"version": 2}, {"providers": []}, {"providers": ["codex", "codex"]},
    {"providers": ["cursor"]}, {"preferred_provider": "cursor"}, {"qa_mode": []},
    {"elevated_minimum": None}, {"unknown": {}}, {"roles": {}},
    {"spec_minimums": {"": "high"}}, {"spec_minimums": {"spec": []}}, {"restrictions": {}},
])
def test_strict_policy_fields(policy, catalog, updates):
    refusal("routing_policy_invalid", validate_policy, {**policy, **updates}, catalog)


@pytest.mark.parametrize("updates", [
    {"preferrred_provider": "claude"},
    {"preferred_provider": ""},
    {"choices": {"claude": {"model": DIALOG}}},
    {"choices": {"claude": pair("alias")}},
    {"choices": {"claude": pair(DIALOG, "low")}},
    {"choices": {"claude": pair(DIALOG, [])}},
    {"choices": {"codex": pair(CODE)}},
    {"grants": {}},
    {"grants": {"claude": {DIALOG: grant("enabled", "medium", "medium")}}},
    {"grants": {"claude": {DIALOG: grant("enabled")}}},
    {"grants": {"claude": {DIALOG: grant("seat_approved", "medium")}}},
    {"exceptions": [{"dimension": "phase", "match": "qa", "preferred_provider": "claude"}]},
    {"exceptions": [{"dimension": "requester_model", "match": CODE, "preferred_provider": "codex"}]},
    {"exceptions": [{"dimension": "requester_model", "match": {"provider": "claude", "model": CODE},
                     "preferred_provider": "codex"}]},
    {"exceptions": [{"dimension": "complexity", "match": "medium"}]},
    {"exceptions": [{"dimension": "complexity", "match": "medium", "choices": {"claude": pair(ECONOMY)}}]},
    {"exceptions": [{"dimension": "complexity", "match": "medium", "preferred_provider": "claude"}] * 2},
])
def test_strict_row_and_exception_validation(policy, catalog, updates):
    policy["roles"]["worker"].update(updates)
    refusal("routing_policy_invalid", validate_policy, policy, catalog)


def test_publication_detects_conflicting_combination(policy, catalog):
    # The phase switches to Codex and is valid alone. The model-specific change
    # is valid alone when Claude wins, but would set a forbidden Codex effort.
    policy["roles"]["qa"]["grants"]["codex"][CODE]["efforts"] = ["high"]
    policy["roles"]["qa"]["exceptions"] = [
        {"dimension": "phase", "match": "spec", "preferred_provider": "codex"},
        {"dimension": "requester_model", "match": {"provider": "codex", "model": CODE},
         "choices": {"codex": pair(CODE, "medium")}},
    ]
    refusal("routing_policy_invalid", validate_policy, policy, catalog)


def test_resolve_and_validation_leave_snapshot_and_context_unchanged(policy, catalog):
    original = deepcopy(policy)
    source = context(caller_provider="codex", caller_model=CODE)
    saved = validate_policy(policy, catalog)
    saved["roles"]["worker"]["choices"]["claude"]["effort"] = "high"
    first = resolve(policy, source, catalog)
    second = resolve(policy, source, catalog)
    assert first == second
    first["reasons"].append("outside")
    assert resolve(policy, source, catalog) == second
    assert policy == original
    assert source == context(caller_provider="codex", caller_model=CODE)


@pytest.mark.parametrize("routing_context", [
    None, {"role": "worker"}, {"complexity": "medium"}, context(role="nexus"),
    context(complexity=[]), context(risk="extreme"), context(phase="qa"), context(phase="final"),
    context(caller_model="\ninvalid"), context(available_models=[]),
    context("qa", producer_providers="claude"), context("qa", producer_providers=[False]),
])
def test_invalid_context_is_a_safe_refusal(policy, catalog, routing_context):
    refusal("routing_context_invalid", resolve, policy, routing_context, catalog)


def test_current_catalog_drift_stops_affected_route_and_publication(policy, catalog):
    policy["roles"]["coordinator"]["preferred_provider"] = "codex"
    assert selection(resolve(policy, context(), catalog)) == ("claude", DIALOG, "medium")
    del catalog["models"]["claude"][DIALOG]
    message = refusal("routing_catalog_changed", resolve, policy, context(), catalog)
    assert "Refresh" in message
    refusal("routing_policy_invalid", validate_policy, policy, catalog)
    assert selection(resolve(policy, context("coordinator"), catalog)) == ("codex", CODE, "high")


def test_catalog_retirement_and_advertisement_are_checked_separately(policy, catalog):
    catalog["available_models"]["claude"].pop(DIALOG)
    refusal("routing_model_unavailable", resolve, policy, context(), catalog)
    refusal("routing_policy_invalid", validate_policy, policy, catalog)
    catalog["models"]["claude"][DIALOG]["spawnable"] = False
    refusal("routing_catalog_changed", resolve, policy, context(), catalog)


def test_malformed_catalog_effort_cannot_match_by_substring(policy, catalog):
    catalog["models"]["claude"][DIALOG]["efforts"] = "medium-and-high"
    refusal("routing_catalog_changed", resolve, policy, context(), catalog)
    refusal("routing_policy_invalid", validate_policy, policy, catalog)


@pytest.mark.parametrize("availability", [{"codex": [CODE]}, {"codex": {CODE: {}}}, {}])
def test_destination_denies_configured_model_without_ordinary_fallback(policy, catalog, availability):
    request = context(available_models=availability)
    refusal("routing_model_unavailable", resolve, policy, request, catalog)


@pytest.mark.parametrize("origin,coordinator,expected", [
    ("codex", "claude", ("claude", DIALOG, "medium")),
    ("claude", "codex", ("codex", CODE, "high")),
])
@pytest.mark.parametrize("phase", ["spec", "qa"])
def test_strict_qa_uses_producer_provider_instead_of_requester(policy, catalog, origin, coordinator, expected, phase):
    policy["qa_mode"] = "require"
    request = context("qa", phase=phase, producer_providers=[origin], caller_provider=coordinator)
    outcome = resolve(validate_policy(policy, catalog), request, catalog)
    assert selection(outcome) == expected
    assert outcome["sources"]["provider"] == "qa_independence"


@pytest.mark.parametrize("origins", [[], None, ["codex", None], ["claude", "codex"]])
def test_unknown_or_multiple_origins_require_refusal_or_prefer_warning(policy, catalog, origins):
    request = context("qa", producer_providers=origins)
    policy["qa_mode"] = "require"
    refusal("routing_qa_separation_required", resolve, policy, request, catalog)
    policy["qa_mode"] = "prefer"
    outcome = resolve(policy, request, catalog)
    assert selection(outcome) == ("claude", DIALOG, "medium")
    assert outcome["reasons"]
    policy["qa_mode"] = "off"
    assert resolve(policy, request, catalog)["reasons"] == []


def test_qa_prefers_eligible_opposite_and_explains_fallback(policy, catalog):
    policy["qa_mode"] = "prefer"
    request = context("qa", producer_providers=["claude"])
    assert resolve(policy, request, catalog)["provider"] == "codex"
    request["available_models"] = {"claude": [DIALOG]}
    outcome = resolve(policy, request, catalog)
    assert outcome["provider"] == "claude"
    assert "No eligible provider" in outcome["reasons"][0]
    policy["qa_mode"] = "require"
    refusal("routing_qa_separation_required", resolve, policy, request, catalog)


def test_qa_selects_preferred_opposite_then_available_opposite(policy, catalog):
    policy["qa_mode"] = "require"
    policy["roles"]["qa"]["preferred_provider"] = "codex"
    request = context("qa", producer_providers=["example-legacy-provider"])
    assert resolve(policy, request, catalog)["provider"] == "codex"
    request["available_models"] = {"claude": [DIALOG]}
    assert resolve(policy, request, catalog)["provider"] == "claude"


def override(**parts):
    return {"reason": "Fixture authorized choice", "authority_ref": "approval-1", **parts}


@pytest.mark.parametrize("wire_override", [
    {}, {"reason": "stated"}, override(), override(model=CODE), override(provider="codex", effort=[]),
    override(provider="codex", authorized_override=True), override(provider="", effort="high"),
])
def test_override_shape_is_strict(policy, catalog, wire_override):
    refusal("routing_context_invalid", resolve, policy, context(override=wire_override), catalog)


def test_override_requires_verified_authority_and_applies_exact_pair(policy, catalog):
    request = context(override=override(provider="codex", model=CODE, effort="low"))
    for claimed in (False, 1, "true"):
        refusal("routing_override_unauthorized", resolve, policy,
                {**request, "authorized_override": claimed}, catalog)
    authorized = resolve(policy, {**request, "authorized_override": True}, catalog)
    assert selection(authorized) == ("codex", CODE, "low")
    assert authorized["override"] is True
    assert authorized["sources"] == {"provider": "override", "pair": "override"}
    effort_only = context(override=override(effort="high"), authorized_override=True)
    assert selection(resolve(policy, effort_only, catalog)) == ("claude", DIALOG, "high")
    provider_only = context(override=override(provider="codex"), authorized_override=True)
    assert selection(resolve(policy, provider_only, catalog)) == ("codex", CODE, "high")
    model_with_row_effort = context(override=override(provider="claude", model=DIALOG),
                                    authorized_override=True)
    assert selection(resolve(policy, model_with_row_effort, catalog)) == ("claude", DIALOG, "medium")


def test_qa_override_is_deliberate_and_cannot_bypass_eligibility(policy, catalog):
    policy["qa_mode"] = "require"
    origins = ["claude", "codex"]
    request = context("qa", producer_providers=origins, authorized_override=True,
                      override=override(provider="claude"))
    outcome = resolve(policy, request, catalog)
    assert selection(outcome) == ("claude", DIALOG, "medium")
    assert "waived QA provider separation" in outcome["reasons"][0]
    refusal("routing_qa_separation_required", resolve, policy,
            {**request, "override": override(effort="high")}, catalog)
    refusal("routing_model_forbidden", resolve, policy,
            {**request, "override": override(provider="claude", model=ECONOMY)}, catalog)
    refusal("routing_model_forbidden", resolve, policy,
            {**request, "override": override(provider="cursor", model="example", effort="high")}, catalog)


def test_qa_effort_override_never_changes_the_independence_provider(policy, catalog):
    policy["qa_mode"] = "prefer"
    request = context("qa", producer_providers=["claude"], authorized_override=True,
                      override=override(effort="low"))
    assert selection(resolve(policy, request, catalog)) == ("codex", CODE, "low")
    request["producer_providers"] = ["example-legacy-provider"]
    refusal("routing_override_unsupported", resolve, policy, request, catalog)


def test_desk_grant_is_exact_and_separate_from_preference_override(policy, catalog):
    policy["roles"]["worker"]["exceptions"] = [
        {"dimension": "complexity", "match": "very_high", "preferred_provider": "codex",
         "choices": {"codex": pair(PREMIUM, "xhigh")}},
    ]
    checked = validate_policy(policy, catalog)
    request = context(complexity="very_high", authorized_override=True)
    refusal("routing_desk_approval_required", resolve, checked, request, catalog)
    exact = {"provider": "codex", **pair(PREMIUM, "xhigh")}
    for mismatch in (
        {"provider": "claude"}, {"model": CODE}, {"effort": "high"},
    ):
        refusal("routing_desk_approval_required", resolve, checked,
                {**request, "approved_tuple": {**exact, **mismatch}}, catalog)
    decision = resolve(checked, {**request, "approved_tuple": exact}, catalog)
    assert selection(decision) == ("codex", PREMIUM, "xhigh")
    assert decision["desk_approval_required"] is True
    assert decision["override"] is False


def test_desk_approval_cannot_reinstate_a_forbidden_tier(policy, catalog):
    request = context(
        override=override(provider="claude", model=ECONOMY),
        authorized_override=True,
        approved_tuple={"provider": "claude", **pair(ECONOMY)},
    )
    refusal("routing_model_forbidden", resolve, policy, request, catalog)


@pytest.mark.parametrize("approval", [
    True, {}, {"provider": "claude", "model": DIALOG},
    {"provider": "claude", **pair(DIALOG), "expires_at": 1000},
])
def test_approved_tuple_accepts_only_exact_verified_shape(policy, catalog, approval):
    refusal("routing_context_invalid", resolve, policy, context(approved_tuple=approval), catalog)


def test_eligibility_intersects_grants_and_scope(policy, catalog):
    policy["restrictions"] = [
        {"role": "qa", "phase": "qa", "providers": ["claude"]},
        {"role": "qa", "spec_id": "fixture-spec", "grants": {
            "claude": {DIALOG: grant("desk_required", "medium")},
        }},
        {"role": "qa", "caller_stream_id": "fixture:seat", "caller_generation": "generation-1",
         "expires_at": 1000, "grants": {"claude": {DIALOG: grant("enabled", "medium")}}},
    ]
    checked = validate_policy(policy, catalog)
    request = context(
        "qa", phase="qa", spec_id="fixture-spec", caller_stream_id="fixture:seat",
        caller_generation="generation-1", now=999,
    )
    approval = {"provider": "claude", **pair(DIALOG)}
    refusal("routing_desk_approval_required", resolve, checked, request, catalog)
    decision = resolve(checked, {**request, "approved_tuple": approval}, catalog)
    assert decision["desk_approval_required"]
    assert selection(resolve(checked, {**request, "now": 0, "approved_tuple": approval}, catalog)) == (
        "claude", DIALOG, "medium",
    )
    refusal("routing_restriction_expired", resolve, checked, {**request, "now": 1000}, catalog)
    refusal("routing_restriction_stale", resolve, checked,
            {**request, "caller_generation": "generation-2"}, catalog)
    refusal("routing_context_invalid", resolve, checked, {**request, "now": True}, catalog)
    changed_effort = {**request, "override": override(effort="high"), "authorized_override": True,
                      "approved_tuple": {**approval, "effort": "high"}}
    refusal("routing_model_forbidden", resolve, checked, changed_effort, catalog)
    changed_provider = {**request, "override": override(provider="codex"), "authorized_override": True}
    refusal("routing_model_forbidden", resolve, checked, changed_provider, catalog)
    unrelated = context("qa", phase="spec", spec_id="other-spec", caller_stream_id="other:seat")
    assert selection(resolve(checked, unrelated, catalog)) == ("claude", DIALOG, "medium")


@pytest.mark.parametrize("restrictions", [
    [{"role": "qa"}], [{"role": "qa", "expires_at": float("inf"), "providers": []}],
    [{"role": "worker", "phase": "qa", "providers": []}],
    [{"role": "qa", "caller_stream_id": "fixture:seat", "providers": []}],
    [{"role": "qa", "caller_generation": "generation-1", "providers": []}],
    [{"role": "qa", "providers": []}, {"role": "qa", "providers": ["claude"]}],
    [{"role": "qa", "providers": ["cursor"]}], [{"role": "qa", "grants": None}],
])
def test_restriction_validation(policy, catalog, restrictions):
    refusal("routing_policy_invalid", validate_policy, {**policy, "restrictions": restrictions}, catalog)


def test_explicit_scope_denial_does_not_widen_base_grants(policy, catalog):
    policy["restrictions"] = [{"role": "worker", "spec_id": "fixture-spec", "grants": {}}]
    checked = validate_policy(policy, catalog)
    refusal("routing_model_forbidden", resolve, checked, context(spec_id="fixture-spec"), catalog)
    assert resolve(checked, context(spec_id="unrelated-spec"), catalog)["provider"] == "claude"


def retained(policy, request, catalog, *, provider="claude", model=DIALOG, effort="medium"):
    return check_retained(policy, request, catalog, provider=provider, model=model, effort=effort)


def test_retains_repair_tuple_across_preference_changes_and_refuses_new_producer(policy, catalog):
    request = context("qa", phase="qa", producer_providers=["codex"])
    assert selection(resolve(policy, request, catalog)) == ("claude", DIALOG, "medium")
    policy["roles"]["qa"]["preferred_provider"] = "codex"
    changed = validate_policy(policy, catalog)
    assert selection(retained(changed, request, catalog)) == ("claude", DIALOG, "medium")
    assert selection(resolve(changed, request, catalog)) == ("codex", CODE, "high")
    policy["qa_mode"] = "require"
    changed = validate_policy(policy, catalog)
    assert selection(retained(changed, request, catalog)) == ("claude", DIALOG, "medium")
    refusal("routing_qa_separation_required", retained, changed,
            {**request, "producer_providers": ["codex", "claude"],
             "override": override(provider="claude"), "authorized_override": True}, catalog)


def test_retained_tuple_rechecks_catalog_and_hard_grants(policy, catalog):
    request = context("qa", producer_providers=["codex"])
    policy["roles"]["qa"]["grants"]["claude"][DIALOG]["efforts"] = ["high"]
    policy["roles"]["qa"]["choices"]["claude"]["effort"] = "high"
    checked = validate_policy(policy, catalog)
    refusal("routing_model_forbidden", retained, checked, request, catalog)
    refusal("routing_model_unavailable", retained, checked,
            {**request, "available_models": {"codex": [CODE]}}, catalog, effort="high")
    refusal("routing_desk_approval_required", retained, checked,
            {**request, "approved_tuple": {"provider": "codex", **pair(PREMIUM, "high")}},
            catalog, provider="codex", model=PREMIUM, effort="high")
    del catalog["models"]["claude"][DIALOG]
    refusal("routing_catalog_changed", retained, checked, request, catalog, effort="high")
