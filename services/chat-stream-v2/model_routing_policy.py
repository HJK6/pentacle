"""Pure model selection and eligibility for a published routing snapshot."""

from __future__ import annotations

import re
from copy import deepcopy
from itertools import product
from math import isfinite


PROVIDERS = ("claude", "codex")
ROLES = (
    "worker", "lead", "planner", "qa", "evaluator", "coordinator",
    "advisor", "solver", "front_desk",
)
COMPLEXITIES = ("routine", "medium", "high", "very_high")
PHASES = ("spec", "qa")
QA_MODES = ("off", "prefer", "require")
DIMENSIONS = ("complexity", "phase", "requester_provider", "requester_model", "assignment")
ASSIGNMENTS = {"planner": "ux_design", "evaluator": "ux_design", "qa": "important_review",
               "coordinator": "alternate_coordinator", "advisor": "difficult_lane"}
GRANT_STATUSES = ("enabled", "desk_required", "forbidden")
TUPLE_FIELDS = ("provider", "model", "effort")
NO_ROUTE_CODES = {
    "routing_model_unavailable",
    "routing_model_forbidden",
    "routing_desk_approval_required",
}


class RoutingError(ValueError):
    """A routing refusal with a stable code and safe user-facing message."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _invalid(field: str, detail: str, *, code: str = "routing_policy_invalid"):
    raise RoutingError(code, f"{field}: {detail}.")


def _object(value, field, *, required=(), optional=(), code="routing_policy_invalid"):
    if (not isinstance(value, dict) or set(required) - value.keys()
            or value.keys() - set(required) - set(optional)):
        _invalid(field, "missing required fields or contains unknown fields", code=code)
    return value


def _text(value):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and all(character.isprintable() for character in value))


def _timestamp(value):
    return (type(value) is int and value >= 0
            or type(value) is float and value >= 0 and isfinite(value))


def _unique_list(values, allowed, *, empty=False):
    return (isinstance(values, list) and (empty or bool(values))
            and all(_text(value) and value in allowed for value in values)
            and len(set(values)) == len(values))


def _efforts(catalog, provider, model):
    entry = catalog.get("models", {}).get(provider, {}).get(model)
    if not isinstance(entry, dict) or entry.get("spawnable") is False:
        return ()
    efforts = entry.get("efforts")
    return efforts if isinstance(efforts, (list, tuple)) and all(_text(effort) for effort in efforts) else ()


def _advertised(availability, provider, model):
    if not isinstance(availability, dict):
        return False
    models = availability.get(provider)
    return isinstance(models, (list, dict)) and model in models


def _catalog_error(catalog, provider, pair):
    model, effort = pair["model"], pair["effort"]
    if effort not in _efforts(catalog, provider, model):
        return "routing_catalog_changed"
    if not _advertised(catalog.get("available_models", {}), provider, model):
        return "routing_model_unavailable"
    return None


def _validate_choices(choices, providers, catalog, field):
    if not isinstance(choices, dict) or not choices or choices.keys() - set(providers):
        _invalid(field, "choose a complete model and effort for a configured provider")
    for provider, pair in choices.items():
        _object(pair, field, required=("model", "effort"))
        if not all(_text(part) for part in pair.values()) or _catalog_error(catalog, provider, pair):
            _invalid(field, "select an available exact catalog model and effort")


def _validate_grants(grants, providers, catalog, field):
    if not isinstance(grants, dict) or grants.keys() - set(providers):
        _invalid(field, "expected grants keyed by configured provider")
    for provider, models in grants.items():
        if not isinstance(models, dict):
            _invalid(field, "expected grants keyed by exact catalog model")
        for model, grant in models.items():
            _object(grant, field, required=("status", "efforts"))
            status = grant["status"]
            efforts = _efforts(catalog, provider, model)
            if (not efforts or status not in GRANT_STATUSES
                    or not _unique_list(grant["efforts"], efforts, empty=status == "forbidden")):
                _invalid(field, "select an exact catalog model, grant status and supported efforts")


def _grant_status(grants, provider, pair):
    grant = grants.get(provider, {}).get(pair["model"])
    if grant is None or pair["effort"] not in grant["efforts"]:
        return "forbidden"
    return grant["status"]


def _exception_key(rule):
    dimension, match = rule["dimension"], rule["match"]
    if dimension == "requester_model":
        match = match["provider"], match["model"]
    return dimension, match


def _validate_exceptions(rules, role, providers, catalog, field):
    if not isinstance(rules, list):
        _invalid(field, "expected a list of exceptions")
    indexed = {}
    for rule in rules:
        _object(rule, field, required=("dimension", "match"), optional=("preferred_provider", "choices"))
        dimension, match = rule["dimension"], rule["match"]
        if dimension not in DIMENSIONS:
            _invalid(field, "unknown exception dimension")
        if dimension == "assignment" and (role not in ASSIGNMENTS or match != ASSIGNMENTS[role]):
            _invalid(field, "choose a supported assignment for this role")
        if dimension == "complexity" and match not in COMPLEXITIES:
            _invalid(field, "unknown complexity")
        if dimension == "phase" and (role != "qa" or match not in PHASES):
            _invalid(field, "phase exceptions require a QA row and a supported phase")
        if dimension == "requester_provider" and match not in PROVIDERS:
            _invalid(field, "unknown requester provider")
        if dimension == "requester_model":
            _object(match, field, required=("provider", "model"))
            if (match["provider"] not in PROVIDERS or not _text(match["model"])
                    or not _efforts(catalog, match["provider"], match["model"])):
                _invalid(field, "choose an exact catalog requester model and provider")
        if "preferred_provider" in rule and rule["preferred_provider"] not in providers:
            _invalid(field, "choose a configured preferred provider")
        if "choices" in rule:
            _validate_choices(rule["choices"], providers, catalog, field)
        elif "preferred_provider" not in rule:
            _invalid(field, "exception must change the preference or a complete pair")
        key = _exception_key(rule)
        if key in indexed:
            _invalid(field, "duplicate exception scope")
        indexed[key] = rule
    return indexed


def _preferences(policy, row, rules, complexity, phase, requester, assignment=None):
    preferred = row.get("preferred_provider") or policy["preferred_provider"]
    preference_source = "role" if row.get("preferred_provider") else "fleet"
    choices = row["choices"].copy()
    pair_sources = dict.fromkeys(choices, "role")
    for dimension, match in zip(DIMENSIONS, (complexity, phase, requester[0], requester, assignment)):
        rule = rules.get((dimension, match))
        if rule is None:
            continue
        if "preferred_provider" in rule:
            preferred = rule["preferred_provider"]
            preference_source = dimension
        replacements = rule.get("choices", {})
        choices.update(replacements)
        pair_sources.update(dict.fromkeys(replacements, dimension))
    return preferred, choices, preference_source, pair_sources


def _validate_row(policy, role, row, catalog):
    field = f"roles.{role}"
    optional = ("preferred_provider", "exceptions")
    if role == "advisor":
        optional += ("service_complexity",)
    _object(row, field, required=("choices", "grants"), optional=optional)
    if "service_complexity" in row and row["service_complexity"] not in COMPLEXITIES:
        _invalid(field, "choose a valid internal advisor complexity")
    providers = policy["providers"]
    if row.get("preferred_provider") is not None and row["preferred_provider"] not in providers:
        _invalid(field, "choose an enabled preferred provider or inherit the fleet preference")
    _validate_choices(row["choices"], providers, catalog, f"{field}.choices")
    _validate_grants(row["grants"], providers, catalog, f"{field}.grants")
    rules = _validate_exceptions(row.get("exceptions", []), role, providers, catalog, f"{field}.exceptions")

    assignment = ASSIGNMENTS.get(role)
    has_assignment = ("assignment", assignment) in rules
    if has_assignment != (assignment is not None and "assignment_rules" in policy):
        _invalid(field, "assignment rules require the matching role exception")
    # Requester-model rules only overlap requester-provider rules for the same
    # provider. Check those reachable combinations, including no requester.
    requesters = [(None, None), *((provider, None) for provider in PROVIDERS)]
    requesters.extend(match for dimension, match in rules if dimension == "requester_model")
    phases = (None, *PHASES) if role == "qa" else (None,)
    assignments = (None, assignment) if has_assignment else (None,)
    for complexity, phase, requester, case in product(COMPLEXITIES, phases, requesters, assignments):
        preferred, choices, _, _ = _preferences(policy, row, rules, complexity, phase, requester, case)
        pair = choices.get(preferred)
        if pair is None or _grant_status(row["grants"], preferred, pair) == "forbidden":
            _invalid(field, "each effective preference requires a complete pair and an exact base grant")


def _validate_restrictions(restrictions, providers, catalog):
    field = "restrictions"
    if not isinstance(restrictions, list):
        _invalid(field, "expected a list of scoped restrictions")
    scopes = set()
    for rule in restrictions:
        _object(
            rule, field, required=("role",),
            optional=("phase", "spec_id", "caller_stream_id", "caller_generation",
                      "expires_at", "providers", "grants"),
        )
        if (rule["role"] not in ROLES or ("phase" in rule and rule["phase"] not in PHASES)
                or (rule.get("phase") == "qa" and rule["role"] != "qa")):
            _invalid(field, "select a supported role and phase")
        for key in ("spec_id", "caller_stream_id", "caller_generation"):
            if key in rule and not _text(rule[key]):
                _invalid(field, "scope identities must be nonempty exact strings")
        if ("caller_stream_id" in rule) != ("caller_generation" in rule):
            _invalid(field, "caller stream and generation must be specified together")
        if "expires_at" in rule and not _timestamp(rule["expires_at"]):
            _invalid(field, "expiry must be a finite nonnegative Unix timestamp")
        if "providers" in rule and not _unique_list(rule["providers"], providers, empty=True):
            _invalid(field, "choose a unique list of enabled providers")
        if "grants" in rule:
            _validate_grants(rule["grants"], providers, catalog, field)
        elif "providers" not in rule:
            _invalid(field, "specify a provider or grant allowlist")
        scope = tuple(rule.get(key) for key in ("role", "phase", "spec_id", "caller_stream_id"))
        if scope in scopes:
            _invalid(field, "duplicate restriction scope")
        scopes.add(scope)


def validate_policy(policy: dict, catalog: dict) -> dict:
    """Validate a complete JSON snapshot against the current catalog."""
    _object(
        policy, "policy",
        required=("version", "providers", "preferred_provider", "qa_mode", "elevated_minimum", "roles"),
        optional=("spec_minimums", "restrictions", "assignment_rules"),
    )
    if type(policy["version"]) is not int or policy["version"] not in (1, 2):
        _invalid("version", "supported versions are 1 and 2")
    if policy["version"] == 2 and "assignment_rules" not in policy:
        _invalid("assignment_rules", "a focus profile requires explicit assignment rules")
    providers = policy["providers"]
    if not _unique_list(providers, PROVIDERS):
        _invalid("providers", "choose a unique nonempty list of governed providers")
    if any(not catalog.get("models", {}).get(provider) for provider in providers):
        _invalid("providers", "each governed provider must exist in the active catalog")
    if policy["preferred_provider"] not in providers:
        _invalid("preferred_provider", "choose an enabled provider")
    if policy["qa_mode"] not in QA_MODES:
        _invalid("qa_mode", "choose off, prefer or require")
    if policy["elevated_minimum"] not in COMPLEXITIES:
        _invalid("elevated_minimum", "choose routine, medium, high or very_high")
    if "assignment_rules" in policy:
        config = _object(policy["assignment_rules"], "assignment_rules",
                         required=("source_digest", "preservation", "difficult_lanes", "account"))
        account = config["account"]
        if policy["version"] == 2:
            _object(account, "account", required=("codex", "claude"))
            order = account["codex"]
            if (not isinstance(order, list) or len(order) not in (1, 2)
                    or not all(_text(a) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", a) for a in order)
                    or len(set(order)) != len(order) or account["claude"] != order[:1]):
                _invalid("account", "use the same primary and at most one distinct Codex fallback")
        elif not _text(account):
            _invalid("account", "provide an account alias")
        lanes = config["difficult_lanes"]
        if (not _text(config["source_digest"]) or not re.fullmatch("[0-9a-f]{64}", config["source_digest"])
                or type(config["preservation"]) is not bool
                or not isinstance(lanes, list) or not all(_text(lane) for lane in lanes)
                or len(set(lanes)) != len(lanes)):
            _invalid("assignment_rules", "provide a digest, preservation flag, unique lane IDs and account")
    roles = _object(policy["roles"], "roles", required=ROLES)
    for role in ROLES:
        _validate_row(policy, role, roles[role], catalog)
    spec_minimums = policy.get("spec_minimums", {})
    if not isinstance(spec_minimums, dict) or any(
        not _text(key) or value not in COMPLEXITIES for key, value in spec_minimums.items()
    ):
        _invalid("spec_minimums", "expected spec identities mapped to exact complexities")
    _validate_restrictions(policy.get("restrictions", []), providers, catalog)
    return deepcopy(policy)


def _context_error(field, detail):
    _invalid(field, detail, code="routing_context_invalid")


def _context_inputs(policy, context):
    if not isinstance(context, dict):
        _context_error("context", "expected a routing context object")
    role, complexity, phase = (context.get(key) for key in ("role", "complexity", "phase"))
    risk = context.get("risk", "normal")
    if role not in ROLES:
        _context_error("role", "choose a supported routing role")
    if complexity not in COMPLEXITIES:
        _context_error("complexity", "choose routine, medium, high or very_high")
    if phase not in (None, *PHASES) or (phase == "qa" and role != "qa"):
        _context_error("phase", "choose a supported phase for the verified role")
    if risk not in ("normal", "elevated"):
        _context_error("risk", "choose normal or elevated")
    for key in ("host", "spec_id", "caller_stream_id", "caller_generation", "caller_provider", "caller_model"):
        if context.get(key) is not None and not _text(context[key]):
            _context_error(key, "expected an exact identity or null")
    if context.get("available_models") is not None and not isinstance(context["available_models"], dict):
        _context_error("available_models", "expected a destination model map")

    producer_complexity = context.get("producer_complexity")
    if producer_complexity is not None and producer_complexity not in COMPLEXITIES:
        _context_error("producer_complexity", "expected a supported complexity")
    origins = context.get("producer_providers")
    if origins is not None and (
        not isinstance(origins, list) or any(item is not None and not _text(item) for item in origins)
    ):
        _context_error("producer_providers", "expected verified providers or null identities")

    predecessor = context.get("predecessor_minimum")
    if predecessor is not None and predecessor not in COMPLEXITIES:
        _context_error("predecessor_minimum", "expected a supported complexity")
    reasons = []
    floors = (
        (predecessor, "Verified predecessor"),
        (policy["elevated_minimum"] if risk == "elevated" else None, "Elevated risk"),
        (policy.get("spec_minimums", {}).get(context.get("spec_id")), "Verified work minimum"),
        (producer_complexity if role == "qa" else None, "Reviewed work complexity"),
    )
    for floor, source in floors:
        if floor is not None and COMPLEXITIES.index(floor) > COMPLEXITIES.index(complexity):
            complexity = floor
            reasons.append(f"{source} raised complexity to {floor}.")
    return role, complexity, phase, origins, reasons


def assignment_case(policy, context):
    """Classify only verified assignment facts. A simulated preview confers no authority."""
    if "assignment" not in context:
        return None
    role = context["role"]
    facts = context["assignment"]
    config = policy.get("assignment_rules")
    if config and isinstance(facts, dict):
        if role in ("planner", "evaluator") and facts == {"purpose": "ux_design"}:
            return "ux_design"
        if role == "qa" and context.get("phase") in PHASES and facts.keys() == {"impact"} and facts["impact"] in (*PHASES, "change"):
            phase = "qa" if facts["impact"] == "change" else facts["impact"]
            return "important_review" if phase == context.get("phase") else None
        if role == "advisor" and facts.keys() == {"lane_id"} and _text(facts["lane_id"]):
            return "difficult_lane" if facts["lane_id"] in config["difficult_lanes"] else None
        if (role == "coordinator" and facts.keys() == {"nexus_name", "unavailable_ref"}
                and all(_text(v) for v in facts.values())
                and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", facts["nexus_name"])):
            return "alternate_coordinator"
    _context_error("assignment", "use an exact verified assignment for this role")


def _assignment_limits(policy, context, complexity, provider, pair, *, preferred_match=None, explicit):
    """Apply hard work limits after floors, overrides and reviewer retention."""
    config = policy.get("assignment_rules")
    if not config:
        return
    role = context["role"]
    model, effort = pair["model"], pair["effort"]
    case = assignment_case(policy, context)
    allowed = preferred_match
    if policy["version"] == 2:
        # A retained reviewer keeps its provider across a focus switch. Use
        # that provider's effective choice for this class, phase and impact.
        if preferred_match is None:
            row = policy["roles"][role]
            rules = {_exception_key(rule): rule for rule in row.get("exceptions", [])}
            requester = context.get("caller_provider"), context.get("caller_model")
            _, choices, _, _ = _preferences(policy, row, rules, complexity, context.get("phase"), requester, case)
            allowed = choices.get(provider) == pair
        if role in ("qa", "worker") and complexity == "very_high":
            allowed = allowed and effort == "high"
    elif preferred_match is None:
        # A new preference is not a revocation. Check the review tier and
        # impact independently, then enforce current grants in _eligible.
        if case == "important_review":
            allowed = (provider, model, effort) == ("claude", "claude-opus-5-5", "medium")
        elif complexity == "routine":
            allowed = (provider, model, effort) in (
                ("codex", "gpt-6-luna", "max"), ("claude", "claude-sonnet-5-5", "high"))
        else:
            allowed = (provider, model, effort) in (
                ("codex", "gpt-6.2-sol", "medium"), ("claude", "claude-opus-5-5", "medium"))
    if policy["version"] == 1 and role == "worker" and complexity == "very_high":
        allowed = False
    if policy["version"] == 1 and role == "lead" and complexity == "routine" and model == "gpt-6.1-terra" and effort == "xhigh":
        allowed = True
    if model.startswith(("gpt-6-luna", "claude-sonnet")):
        allowed = (role in ("worker", "qa") and complexity == "routine" and allowed
                   and (provider != "claude" or not config["preservation"]))
    if policy["version"] == 1 and role == "qa" and complexity == "very_high":
        allowed = (explicit and effort == "high" and (
            (provider == "codex" and model == "gpt-6.3-astra") or
            (provider == "claude" and model == "claude-opus-5-5" and case == "important_review")))
    if config["preservation"] and provider == "claude" and not (
            case in ("ux_design", "important_review") or role == "coordinator"):
        allowed = False
    if not allowed:
        raise RoutingError("routing_model_forbidden", "Choose a model permitted for this assignment and effective class.")


def _applicable_restrictions(policy, context):
    for rule in policy.get("restrictions", []):
        if any(key in rule and context.get(key) != rule[key]
               for key in ("role", "phase", "spec_id", "caller_stream_id")):
            continue
        if "caller_generation" in rule and context.get("caller_generation") != rule["caller_generation"]:
            raise RoutingError("routing_restriction_stale", "Refresh the caller generation and scoped routing grant.")
        if "expires_at" in rule:
            now = context.get("now")
            if not _timestamp(now):
                _context_error("now", "verified time is required for expiring restrictions")
            if now >= rule["expires_at"]:
                raise RoutingError("routing_restriction_expired", "Renew or remove the expired scoped routing restriction.")
        yield rule


def _eligible(policy, context, catalog, restrictions, provider, pair, approved_tuple, *, explicit_pair=False):
    if provider not in policy["providers"]:
        raise RoutingError("routing_model_forbidden", "Choose a provider enabled by the routing policy.")
    catalog_error = _catalog_error(catalog, provider, pair)
    if catalog_error == "routing_catalog_changed":
        if explicit_pair:
            raise RoutingError(
                "routing_override_unsupported",
                "Choose an exact model and effort supported by the active catalog.",
            )
        raise RoutingError(
            catalog_error,
            "The selected model and effort differ from the active catalog. Refresh the route or repair the policy.",
        )
    if (catalog_error or (context.get("available_models") is not None
                          and not _advertised(context["available_models"], provider, pair["model"]))):
        raise RoutingError("routing_model_unavailable", "The selected model is unavailable. Check the destination and catalog.")
    grants = [policy["roles"][context["role"]]["grants"]]
    for rule in restrictions:
        if "providers" in rule and provider not in rule["providers"]:
            raise RoutingError("routing_model_forbidden", "The selected provider conflicts with a scoped routing restriction.")
        if "grants" in rule:
            grants.append(rule["grants"])
    statuses = {_grant_status(grant, provider, pair) for grant in grants}
    if "forbidden" in statuses:
        raise RoutingError("routing_model_forbidden", "The current role and scope need an exact grant for the selected model and effort.")
    frontier = (policy["version"] == 1 and "assignment_rules" in policy and context["role"] == "qa"
                and pair["model"] == "claude-opus-5-5" and pair["effort"] == "high")
    desk_required = frontier or "desk_required" in statuses
    if desk_required and approved_tuple != {"provider": provider, **pair}:
        raise RoutingError("routing_desk_approval_required", "Request desk approval for this exact routing decision.")
    return desk_required


def requires_approval(policy, context, catalog, proposed):
    """Apply the same role, scope, availability and effort checks as admission."""
    if (context.get("role") not in ROLES or context.get("phase") not in (None, *PHASES)
            or (context.get("phase") == "qa" and context.get("role") != "qa")):
        raise RoutingError("routing_approval_denied", "Choose a supported role and phase.")
    restrictions = tuple(_applicable_restrictions(policy, context))
    pair = {key: proposed[key] for key in ("model", "effort")}
    return _eligible(policy, context, catalog, restrictions, proposed["provider"], pair, proposed)


def _override(context):
    override = context.get("override")
    if override is None:
        return {}
    _object(
        override, "override", required=("reason", "authority_ref"), optional=TUPLE_FIELDS,
        code="routing_context_invalid",
    )
    if (not all(_text(value) for value in override.values())
            or not any(field in override for field in TUPLE_FIELDS)
            or ("model" in override and "provider" not in override)):
        _context_error("override", "supply a tuple change, reason and authority reference")
    if context.get("authorized_override") is not True:
        raise RoutingError("routing_override_unauthorized", "Obtain a verified routing exception for this request.")
    return override


def _approved_tuple(context):
    approval = context.get("approved_tuple")
    if approval is not None:
        _object(approval, "approved_tuple", required=TUPLE_FIELDS, code="routing_context_invalid")
        if not all(_text(value) for value in approval.values()):
            _context_error("approved_tuple", "expected a verified exact provider, model and effort")
    return approval


def _pair(choices, provider, override):
    pair = choices.get(provider, {})
    model = override.get("model", pair.get("model"))
    effort = override.get("effort", pair.get("effort"))
    if model is None or effort is None:
        raise RoutingError("routing_choice_missing", "Configure a complete pair for the selected provider.")
    return {"model": model, "effort": effort}


def _outcome(provider, pair, complexity, reasons, qa_mode, override, desk_required, provider_source, pair_source):
    return {
        "provider": provider,
        **pair,
        "complexity": complexity,
        "reasons": reasons,
        "qa_mode": qa_mode,
        "override": bool(override),
        "desk_approval_required": desk_required,
        "sources": {"provider": provider_source, "pair": pair_source},
    }


def resolve(policy: dict, context: dict, catalog: dict) -> dict:
    """Resolve a validated snapshot with daemon-verified context and catalog."""
    role, complexity, phase, origins, reasons = _context_inputs(policy, context)
    override = _override(context)
    approval = _approved_tuple(context)
    restrictions = tuple(_applicable_restrictions(policy, context))
    row = policy["roles"][role]
    rules = {_exception_key(rule): rule for rule in row.get("exceptions", [])}
    requester = context.get("caller_provider"), context.get("caller_model")
    preferred, choices, provider_source, pair_sources = _preferences(
        policy, row, rules, complexity, phase, requester, assignment_case(policy, context),
    )
    provider = override.get("provider", preferred)
    qa_mode = policy["qa_mode"] if role == "qa" else "off"
    if qa_mode != "off":
        unknown_origin = not origins or None in origins
        if "provider" in override:
            if unknown_origin or provider in origins:
                reasons.append("Authorized override waived QA provider separation.")
        else:
            opposite = [] if unknown_origin else [
                candidate for candidate in dict.fromkeys((preferred, *policy["providers"]))
                if candidate in choices and candidate not in origins
            ]
            for candidate in opposite:
                try:
                    _eligible(policy, context, catalog, restrictions, candidate, choices[candidate], approval)
                except RoutingError as exc:
                    if exc.code not in NO_ROUTE_CODES:
                        raise
                else:
                    provider = candidate
                    provider_source = "qa_independence"
                    reasons.append("Selected an eligible provider outside the verified producer set.")
                    break
            else:
                detail = ("QA producer provider is unknown." if unknown_origin
                          else "No eligible provider is outside the verified QA producer set.")
                if qa_mode == "require":
                    raise RoutingError("routing_qa_separation_required", f"{detail} Verify the producer record or request an authorized exception.")
                reasons.append(detail)

    if override:
        reasons.append("Applied an authorized model routing override.")
        if "provider" in override:
            provider_source = "override"
    if provider not in policy["providers"]:
        raise RoutingError("routing_model_forbidden", "Choose a provider enabled by the routing policy.")
    pair = _pair(choices, provider, override)
    explicit_pair = "model" in override or "effort" in override
    _assignment_limits(policy, context, complexity, provider, pair,
                       preferred_match=provider == preferred and pair == choices.get(preferred),
                       explicit=all(key in override for key in TUPLE_FIELDS))
    desk_required = _eligible(
        policy, context, catalog, restrictions, provider, pair, approval, explicit_pair=explicit_pair,
    )
    pair_source = "override" if explicit_pair else pair_sources[provider]
    return _outcome(provider, pair, complexity, reasons, qa_mode, override, desk_required, provider_source, pair_source)


def check_retained(policy: dict, context: dict, catalog: dict, *, provider: str, model: str, effort: str) -> dict:
    """Check a verified scoped QA repair against current non-preference rules."""
    role, complexity, _, origins, reasons = _context_inputs(policy, context)
    if role != "qa":
        _context_error("role", "reviewer retention requires a verified QA role")
    if not all(_text(value) for value in (provider, model, effort)):
        _context_error("retained reviewer", "expected an exact provider, model and effort")
    qa_mode = policy["qa_mode"]
    if qa_mode == "require" and (not origins or None in origins or provider in origins):
        raise RoutingError(
            "routing_qa_separation_required",
            "The retained reviewer cannot meet current QA provider separation. Select an eligible replacement.",
        )
    restrictions = tuple(_applicable_restrictions(policy, context))
    pair = {"model": model, "effort": effort}
    if "assignment_rules" in policy:
        _assignment_limits(policy, context, complexity, provider, pair, explicit=True)
    approval = _approved_tuple(context) if "assignment_rules" in policy else None
    desk_required = _eligible(policy, context, catalog, restrictions, provider, pair, approval)
    reasons.append("Retained the verified reviewer tuple for the same open repair cycle.")
    return _outcome(provider, pair, complexity, reasons, qa_mode, False, desk_required, "retained", "retained")
