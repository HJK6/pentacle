"""Acceptance cases for the preservation policy. All assignment identities are synthetic."""
import json
from pathlib import Path

import pytest

from _shared.spawn_profiles import catalog
from model_routing_policy import (
    COMPLEXITIES, RoutingError, check_retained, requires_approval, resolve, validate_policy,
)


def route(model, effort):
    return dict(provider="claude" if model.startswith("claude-") else "codex", model=model, effort=effort)


LUNA = route("gpt-6-luna", "max")
TERRA = route("gpt-6.1-terra", "high")
ESCALATED = route("gpt-6.1-terra", "xhigh")
SOL = route("gpt-6.2-sol", "medium")
HARD = route("gpt-6.2-sol", "high")
ADVISOR = route("gpt-6.3-astra", "medium")
ASTRA = route("gpt-6.3-astra", "high")
OPUS = route("claude-opus-5-5", "high")
REVIEW = route("claude-opus-5-5", "medium")
FABLE = route("claude-fable-5-2", "high")
SONNET = route("claude-sonnet-5-5", "high")
CATALOG = catalog()


@pytest.fixture
def policy():
    path = Path(__file__).parent / "fixtures" / "model_routing_approved.json"
    return validate_policy(json.loads(path.read_text()), CATALOG)


def request(role, complexity="medium", **fields):
    return dict(role=role, complexity=complexity, **fields)


def review(phase, complexity="medium", **fields):
    return request("qa", complexity, phase=phase, producer_providers=["codex", "claude"], **fields)


def override(target):
    return dict(authorized_override=True, override=dict(
        **target, reason="Exercise authorized selection", authority_ref="example-decision"))


def selected(policy, context, expected):
    result = resolve(policy, context, CATALOG)
    assert {key: result[key] for key in expected} == expected
    return result


def granted(policy, context, expected):
    with pytest.raises(RoutingError) as error:
        resolve(policy, context, CATALOG)
    assert error.value.code == "routing_desk_approval_required"
    assert requires_approval(policy, context, CATALOG, expected)
    result = selected(policy, dict(context, approved_tuple=expected), expected)
    assert result["desk_approval_required"]


def denied(policy, context, target):
    # Even a verified override and matching approval cannot bypass hard limits.
    with pytest.raises(RoutingError):
        resolve(policy, dict(context, **override(target), approved_tuple=target), CATALOG)


def test_preservation_header_and_fresh_desk_hold(policy):
    assert policy["preferred_provider"] == "codex"
    assert policy["qa_mode"] == "off"
    assert policy["assignment_rules"] == {
        "preservation": True, "source_digest": "a" * 64,
        "account": "example", "difficult_lanes": ["example-complex-lane"],
    }
    with pytest.raises(RoutingError):
        resolve(policy, request("front_desk"), CATALOG)
    denied(policy, request("front_desk"), OPUS)


def test_worker_tiers_and_separate_exceptional_commission(policy):
    selected(policy, request("worker", "routine"), LUNA)
    selected(policy, request("worker"), TERRA)
    granted(policy, request("worker", "high"), HARD)
    with pytest.raises(RoutingError):
        resolve(policy, request("worker", "very_high"), CATALOG)
    denied(policy, request("worker", "very_high"), ASTRA)
    denied(policy, request("worker", "routine"), SONNET)
    denied(policy, request("worker", "routine", risk="elevated"), LUNA)
    denied(policy, request("worker"), LUNA)
    denied(policy, request("worker", "high"), TERRA)


@pytest.mark.parametrize("level,expected", [
    ("routine", TERRA), ("medium", SOL), ("high", HARD), ("very_high", ASTRA),
])
def test_lead_levels_and_bounded_escalation(policy, level, expected):
    ctx = request("lead", level)
    if level == "routine":
        selected(policy, ctx, expected)
        selected(policy, dict(ctx, **override(ESCALATED)), ESCALATED)
    else:
        granted(policy, ctx, expected)
        denied(policy, ctx, ESCALATED)
    for target in (LUNA, SONNET, OPUS):
        denied(policy, ctx, target)


@pytest.mark.parametrize("role", ["planner", "evaluator"])
def test_design_is_assignment_specific(policy, role):
    ordinary = request(role, spec_id="example-work")
    design = dict(ordinary, assignment={"purpose": "ux_design"})
    granted(policy, ordinary, ASTRA)
    selected(policy, design, FABLE)
    denied(policy, ordinary, FABLE)
    denied(policy, design, ASTRA)
    selected(policy, request("worker", spec_id="example-work"), TERRA)


@pytest.mark.parametrize("level", COMPLEXITIES)
def test_coordinator_pin_and_explicit_alternate(policy, level):
    ctx = request("coordinator", level, caller_provider="codex")
    selected(policy, ctx, OPUS)
    denied(policy, ctx, ASTRA)
    denied(policy, ctx, HARD)
    with pytest.raises(RoutingError) as error:
        resolve(policy, dict(ctx, available_models={"codex": [ASTRA["model"]]}), CATALOG)
    assert error.value.code == "routing_model_unavailable"
    proof = dict(nexus_name="example-coordinator", unavailable_ref="example-outage")
    granted(policy, dict(ctx, assignment=proof), ASTRA)
    for key in proof:
        denied(policy, dict(ctx, assignment={key: proof[key]}), ASTRA)


def test_standing_and_dedicated_advisors_are_scoped(policy):
    service_class = policy["roles"]["advisor"]["service_complexity"]
    assert service_class == "medium"
    granted(policy, request("advisor", service_class), ADVISOR)
    ordinary = request("advisor", "high", assignment={"lane_id": "example-other-lane"})
    difficult = request("advisor", "routine", assignment={"lane_id": "example-complex-lane"})
    granted(policy, ordinary, ADVISOR)
    granted(policy, difficult, ASTRA)
    for ctx, wrong in ((ordinary, ASTRA), (difficult, ADVISOR)):
        denied(policy, ctx, wrong)
        with pytest.raises(RoutingError):
            resolve(policy, dict(ctx, approved_tuple=wrong), CATALOG)
    granted(policy, request("solver", "routine"), ASTRA)


@pytest.mark.parametrize("phase", ["spec", "qa"])
@pytest.mark.parametrize("providers", [["codex"], ["claude"], ["claude", "codex"]])
def test_ordinary_review_is_independent_of_provider(policy, phase, providers):
    ctx = request("qa", "routine", phase=phase, producer_providers=providers)
    selected(policy, ctx, LUNA)
    granted(policy, dict(ctx, complexity="medium"), SOL)
    denied(policy, ctx, REVIEW)
    denied(policy, ctx, TERRA)


@pytest.mark.parametrize("phase,impact,flagged", [
    ("spec", "change", False), ("qa", "change", True),
    ("spec", "spec", True), ("qa", "spec", False),
    ("spec", "qa", False), ("qa", "qa", True),
])
@pytest.mark.parametrize("level", ["routine", "medium", "high"])
def test_impact_targets_only_the_selected_review(policy, phase, impact, flagged, level):
    ctx = review(phase, level, assignment={"impact": impact})
    if flagged:
        selected(policy, ctx, REVIEW)
    elif level == "routine":
        selected(policy, ctx, LUNA)
    else:
        granted(policy, ctx, SOL)


@pytest.mark.parametrize("phase", ["spec", "qa"])
@pytest.mark.parametrize("floor", [{"producer_complexity": "high"}, {"risk": "elevated"}])
def test_qa_floors_apply_to_overrides_and_repairs(policy, phase, floor):
    ctx = review(phase, "routine", **floor)
    granted(policy, ctx, SOL)
    denied(policy, ctx, LUNA)
    denied(policy, ctx, REVIEW)
    with pytest.raises(RoutingError):
        check_retained(policy, ctx, CATALOG, **LUNA)
    with pytest.raises(RoutingError):
        check_retained(policy, ctx, CATALOG, **SOL)
    repaired = check_retained(policy, dict(ctx, approved_tuple=SOL), CATALOG, **SOL)
    assert repaired["complexity"] == "high"
    assert {key: repaired[key] for key in SOL} == SOL


@pytest.mark.parametrize("phase", ["spec", "qa"])
def test_frontier_requires_explicit_selection_and_exact_grant(policy, phase):
    ordinary = review(phase, producer_complexity="very_high")
    flagged = dict(ordinary, assignment={"impact": phase})
    denied(policy, ordinary, OPUS)
    for ctx, target in ((ordinary, ASTRA), (flagged, OPUS)):
        with pytest.raises(RoutingError):
            resolve(policy, ctx, CATALOG)
        with pytest.raises(RoutingError):
            resolve(policy, dict(ctx, approved_tuple=target), CATALOG)
        explicit = dict(ctx, **override(target))
        granted(policy, explicit, target)
        with pytest.raises(RoutingError):
            resolve(policy, dict(explicit, approved_tuple=SOL), CATALOG)
