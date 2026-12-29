"""Build routing intent and call the daemon's model routing RPC."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from pathlib import Path
import re
import sys
import uuid

from .send_boundary import SeatCredentialUnavailable, ServiceCredentialUnavailable
from .wsclient import model_routing_once


COMPLEXITIES = ("routine", "medium", "high", "very_high")
RISKS = ("normal", "elevated")
ROLES = ("worker", "lead", "planner", "qa", "evaluator", "coordinator", "advisor", "solver", "front_desk")
PROVIDERS = ("claude", "codex")


def nonblank(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("value must not be blank")
    return value.strip()


def _revision(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError("revision must be a nonnegative integer")
    return number


def _timeout(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = 0
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds")
    return number


def _digest(value: str, *, lengths: tuple[int, ...]) -> str:
    if len(value) not in lengths or not re.fullmatch(r"[0-9a-fA-F]+", value):
        length = " or ".join(str(size) for size in lengths)
        raise argparse.ArgumentTypeError(f"expected a {length}-character hex digest")
    return value.lower()


def _candidate(value: str) -> str:
    return _digest(value, lengths=(40, 64))


def _policy_digest(value: str) -> str:
    return _digest(value, lengths=(64,))


def _stream_id(value: str) -> str:
    if not re.fullmatch(r"[^:@\s]+:[^:@\s]+", value):
        raise argparse.ArgumentTypeError("expected a canonical HOST:SESSION stream ID")
    return value


def _producer(value: str) -> tuple[str, str]:
    stream_id, separator, generation = value.rpartition("@")
    if not separator or not re.fullmatch(r"[^@\s]+", generation):
        raise argparse.ArgumentTypeError("expected HOST:SESSION@GENERATION")
    return _stream_id(stream_id), generation


def _assignment(value: str) -> dict:
    def unique_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate fields")
        return result

    try:
        assignment = json.loads(value, object_pairs_hook=unique_pairs)
        if not isinstance(assignment, dict):
            raise ValueError("expected an object")
        keys = set(assignment)
        if keys == {"purpose"}:
            valid = assignment["purpose"] == "ux_design"
        elif keys == {"impact"}:
            valid = assignment["impact"] in ("spec", "qa", "change")
        elif keys in ({"lane_id"}, {"nexus_name", "unavailable_ref"}):
            valid = all(isinstance(v, str) and bool(v.strip()) for v in assignment.values())
        else:
            valid = False
        if not valid:
            raise ValueError("expected one supported assignment form")
        return assignment
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(f"invalid routing assignment: {exc}") from exc


def add_intent_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--routing-assignment", type=_assignment, metavar="JSON",
                        help="Assignment verified by the daemon against operator or desk authority.")
    parser.add_argument("--complexity", choices=COMPLEXITIES, help="Use daemon model routing for this work.")
    parser.add_argument("--work-function", choices=("advisor", "solver"),
                        help="Commission this work function without granting a new seat role.")
    parser.add_argument("--risk", choices=RISKS, help="Declared routing risk (default normal).")
    parser.add_argument("--routing-revision", type=_revision, metavar="N", help="Require this routing policy revision.")
    parser.add_argument("--model-reason", type=nonblank, help="Reason for an explicit routing override.")
    parser.add_argument("--model-authority-ref", type=nonblank, help="Authority reference for an explicit routing override.")
    parser.add_argument("--review-candidate", type=_candidate, metavar="DIGEST", help="Exact candidate digest for typed QA.")
    parser.add_argument("--producer", type=_producer, action="append", metavar="STREAM@GENERATION",
                        help="Contributor to the review candidate (repeatable).")
    parser.add_argument("--dry-run", action="store_true", help="Preview model routing without dispatching work.")


def intent(args: argparse.Namespace, *, qa_send: bool = False) -> dict[str, object] | None:
    """Build a wire intent from explicit arguments, or retain the legacy path."""
    complexity = getattr(args, "complexity", None)
    risk = getattr(args, "risk", None)
    assignment = getattr(args, "routing_assignment", None)
    function = getattr(args, "work_function", None)
    revision = getattr(args, "routing_revision", None)
    reason = getattr(args, "model_reason", None)
    authority = getattr(args, "model_authority_ref", None)
    candidate = getattr(args, "review_candidate", None)
    producers = getattr(args, "producer", None)
    model_fields = {key: getattr(args, key) for key in ("provider", "model", "effort")
                    if getattr(args, key, None) is not None}
    if complexity is None:
        if any(value is not None for value in (risk, function, revision, reason, authority, candidate, producers, assignment)) or (
            getattr(args, "dry_run", False) or (qa_send and model_fields)
        ):
            raise ValueError(f"routing flags require --complexity ({', '.join(COMPLEXITIES)})")
        return None
    if getattr(args, "resume", None) is not None:
        raise ValueError("--resume preserves its recorded model identity and cannot use --complexity")

    routing: dict[str, object] = {"version": 1, "complexity": complexity}
    if assignment is not None:
        routing["assignment"] = assignment
    if function is not None:
        if qa_send or getattr(args, "role", None) not in (None, "worker"):
            raise ValueError("work functions require a general worker")
        routing["work_function"] = function
    if risk is not None:
        routing["risk"] = risk
    if revision is not None:
        routing["expected_revision"] = revision
    if model_fields:
        for key, value in model_fields.items():
            if not re.fullmatch(r"[^\s]+", value):
                raise ValueError(f"--{key} must be a nonempty identifier")
        if model_fields.get("provider") not in (*PROVIDERS, None):
            raise ValueError(f"routing overrides require --provider {' or '.join(PROVIDERS)}")
        if "model" in model_fields and "provider" not in model_fields:
            raise ValueError("--model requires an explicit --provider with --complexity")
        if not reason or not authority:
            raise ValueError("explicit routing overrides require --model-reason and --model-authority-ref")
        routing["override"] = {**model_fields, "reason": reason, "authority_ref": authority}
    elif reason is not None or authority is not None:
        raise ValueError("override metadata requires --provider, --model or --effort")

    qa_fields = [getattr(args, key, None) for key in ("qa_spec_id", "qa_surface", "qa_cycle")]
    typed_qa = any(value is not None for value in qa_fields) or any(
        str(getattr(args, key, "")).lower() == "qa" for key in ("role", "phase")
    )
    if qa_send or typed_qa:
        spec, surface, cycle = qa_fields
        if not spec or not (surface and surface.strip()) or not (cycle and cycle >= 1):
            raise ValueError("routed QA requires --qa-spec-id, --qa-surface and a positive --qa-cycle")
        if not candidate or not producers:
            raise ValueError("routed QA requires --review-candidate and at least one --producer")
        if len(set(producers)) != len(producers):
            raise ValueError("each --producer STREAM@GENERATION must be unique")
        routing["candidate"] = candidate
        routing["producers"] = [{"stream_id": stream, "generation": generation}
                                for stream, generation in sorted(producers)]
    elif candidate is not None or producers is not None:
        raise ValueError("candidate and producer flags require a typed QA commission")
    return routing


def _call(config, payload: dict, timeout: float) -> int:
    from .cli import _direct_rpc_transport_error, _print_response

    payload = {"type": "model_routing", "request_id": f"model-routing-{uuid.uuid4()}", **payload}
    try:
        response = asyncio.run(model_routing_once(config, payload, timeout=timeout))
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        if isinstance(exc, SeatCredentialUnavailable):
            exc = PermissionError("seat credential unavailable")
        response, exit_code, message = _direct_rpc_transport_error(
            "model_routing", payload["request_id"], exc,
        )
        _print_response(response)
        print(f"agent-orch model-routing: {message}", file=sys.stderr)
        return exit_code
    if payload["action"] in {"authorize_focus", "focus", "publish", "rollback", "approve", "qa_attest_legacy"}:
        response.setdefault("request_id", payload["request_id"])
    _print_response(response)
    return 0 if response.get("type") == "model_routing.ok" and response.get("ok") is not False else 1


def preview_intent(config, args: argparse.Namespace, routing: dict, *, host: str,
                   handoff_from: str | None = None) -> int:
    """Simulate a policy case from launch flags without preparing dispatch."""
    qa_spec = getattr(args, "qa_spec_id", None)
    spec_ids = getattr(args, "spec_id", None) or []
    role = "qa" if qa_spec else (getattr(args, "role", None) or "worker")
    role = routing.get("work_function") or {"nexus": "coordinator"}.get(role, role)
    case = {"host": host, "role": role, "complexity": routing["complexity"]}
    for key, value in (
        ("spawn_key", getattr(args, "idempotency_key", None) or getattr(args, "request_id", None)),
        ("phase", getattr(args, "phase", None)),
        ("spec_id", qa_spec or (spec_ids if isinstance(spec_ids, str) else next(iter(spec_ids), None))),
        ("risk", routing.get("risk")),
        ("override", routing.get("override")),
        ("assignment", routing.get("assignment")),
        ("surface", getattr(args, "qa_surface", None)),
        ("cycle", getattr(args, "qa_cycle", None)),
        ("candidate", routing.get("candidate")),
        ("producers", routing.get("producers")),
    ):
        if value is not None:
            case[key] = value
    if handoff_from:
        # An omitted handoff role inherits from the verified source.
        case.update(handoff_from_stream_id=handoff_from, role=args.role)
        for key in ("work_function", "expected_revision"):
            if key in routing:
                case[key] = routing[key]
    return _call(config, {"action": "preview", "use_requester": True, "cases": [case]}, args.timeout or 30.0)


def _read_json(path: Path) -> object:
    def object_from_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("JSON objects must have unique field names")
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=object_from_pairs)


def _execute(args: argparse.Namespace) -> int:
    from .config import load_config

    fields = vars(args)
    action = args.routing_action.replace("-", "_")
    payload = {"action": action}
    for key in ("expected_revision", "target_revision", "mode", "reason", "request_id",
                "decision_id", "confirm_policy", "confirm_source", "provider", "model", "effort",
                "stream_id", "generation", "authority_ref", "spawn_key", "expires_at"):
        if fields.get(key) is not None:
            payload[key] = fields[key]

    try:
        if fields.get("policy_file") is not None:
            payload["policy"] = _read_json(args.policy_file)
            if not isinstance(payload["policy"], dict):
                raise ValueError("--policy-file must contain a JSON object")
        if action == "publish" and args.mode == "enforce" and args.confirm_policy is None:
            raise ValueError("publishing enforcement requires --confirm-policy from a policy preview")
        if (action == "publish" and args.mode == "enforce"
                and "assignment_rules" in payload["policy"] and args.confirm_source is None):
            raise ValueError("enforcing assignment rules requires --confirm-source from a policy preview")
        if action == "preview":
            if args.target_revision is not None and (args.policy_file is not None or args.mode is not None):
                raise ValueError("--target-revision cannot be combined with --policy-file or --mode")
            case = {key: fields[key] for key in ("role", "phase", "complexity", "risk", "host", "spec_id")
                    if fields.get(key) is not None}
            if args.routing_assignment is not None:
                case["assignment"] = args.routing_assignment
            if args.cases_file is not None:
                if case:
                    raise ValueError("--cases-file cannot be combined with single-case flags")
                cases = _read_json(args.cases_file)
                if (not isinstance(cases, list) or len(cases) > 256
                        or not all(isinstance(item, dict) for item in cases)):
                    raise ValueError("--cases-file must contain a JSON array of up to 256 case objects")
                payload["cases"] = cases
            elif case:
                if "complexity" not in case:
                    raise ValueError("single-case flags require --complexity")
                case.setdefault("role", "worker")
                payload.update(cases=[case], use_requester=True)
        elif action == "qa_attest_legacy":
            producers = [dict(stream_id=s, generation=g) for s, g in args.producer]
            payload.update(phase=args.phase, qa_spec_id=args.qa_spec_id, qa_surface=args.qa_surface,
                           qa_cycle=args.qa_cycle, evidence_ref=args.evidence_ref,
                           routing=dict(version=1, candidate=args.review_candidate, producers=producers))
            if args.external_packets_file:
                packets = _read_json(args.external_packets_file)
                if not isinstance(packets, list):
                    raise ValueError("external packets must be a JSON array")
                payload["external_packets"] = packets
        elif action == "approve":
            payload.update(host=args.host, spec_id=args.spec_id, role=args.role)
            if args.phase:
                payload["phase"] = args.phase
            for source, target in (("routing_assignment", "assignment"), ("complexity", "complexity"),
                                   ("review_surface", "surface"), ("review_cycle", "cycle"),
                                   ("review_candidate", "candidate")):
                if fields.get(source) is not None:
                    payload[target] = fields[source]
    except (OSError, ValueError) as exc:
        print(f"agent-orch model-routing {action}: {exc}", file=sys.stderr)
        return 2
    return _call(load_config(), payload, args.timeout)


def register(subparsers) -> None:
    from .cli import _positive_int_arg, _spec_id_arg

    parser = subparsers.add_parser("model-routing", help="Inspect and manage daemon model routing.")
    commands = parser.add_subparsers(dest="routing_action", required=True)
    for action, help_text in (
        ("get", "Show active mode, revision, policy and catalog."),
        ("preview", "Compare current and proposed decisions without dispatch."),
        ("publish", "Publish a complete policy at the expected revision."),
        ("authorize-focus", "Confirm an exact off or compare preview for the desk as direct operator."),
        ("focus", "Apply the operator-approved focus as the current desk."),
        ("history", "Show policy revision history."),
        ("differences", "List the last 100 decisions where comparison differed from actual work."),
        ("rollback", "Restore a previous snapshot as a new revision."),
        ("decision", "Look up a saved routing decision."),
        ("qa-attest-legacy", "Confirm the contributors to a legacy review candidate."),
        ("approve", "Record authority for a desk-required model on one spawn."),
    ):
        command = commands.add_parser(action, help=help_text)
        command.add_argument("--timeout", type=_timeout, default=30.0)
        command.set_defaults(func=_execute)
        if action == "qa-attest-legacy":
            action = "qa_attest_legacy"
            command.add_argument("--qa-spec-id", type=_spec_id_arg, required=True)
            command.add_argument("--qa-surface", type=nonblank, required=True)
            command.add_argument("--qa-cycle", type=_positive_int_arg, required=True)
            command.add_argument("--phase", choices=("spec", "qa"), required=True)
            command.add_argument("--review-candidate", type=_candidate, required=True)
            command.add_argument("--producer", action="append", type=_producer, required=True)
            command.add_argument("--evidence-ref", type=nonblank, required=True)
            command.add_argument("--external-packets-file", type=Path)
        if action == "focus":
            command.add_argument("provider", choices=PROVIDERS)
            command.add_argument("--request-id", type=nonblank)
            command.add_argument("--confirm-policy", type=_policy_digest)
        if action == "authorize-focus":
            command.add_argument("--mode", choices=("off", "compare"), required=True)
            command.add_argument("--policy-file", type=Path, required=True)
            command.add_argument("--confirm-policy", type=_policy_digest, required=True)
            command.add_argument("--confirm-source", type=_policy_digest, required=True)
        if action in {"authorize-focus", "publish", "rollback", "approve", "qa_attest_legacy"}:
            command.add_argument("--expected-revision", required=True, type=_revision)
            command.add_argument("--reason", required=True, type=nonblank)
            command.add_argument("--request-id", type=nonblank, help="Reuse this ID to retry the same mutation.")
        if action in {"publish", "rollback"}:
            command.add_argument("--confirm-policy", type=_policy_digest, metavar="DIGEST",
                                 help="Confirmation digest from preview for an enforcement change.")
            command.add_argument("--confirm-source", type=_policy_digest, metavar="DIGEST",
                                 help="Source confirmation digest from preview when enforcing assignment rules.")
        if action in {"preview", "approve"}:
            command.add_argument("--routing-assignment", type=_assignment, metavar="JSON")
        if action in {"preview", "publish"}:
            command.add_argument("--policy-file", type=Path, required=action == "publish", metavar="JSON")
        if action == "preview":
            command.add_argument("--cases-file", type=Path, metavar="JSON")
            command.add_argument("--mode", choices=("off", "compare", "enforce"))
            command.add_argument("--target-revision", type=_revision)
            command.add_argument("--role", choices=ROLES)
            command.add_argument("--phase", choices=("spec", "qa"))
            command.add_argument("--complexity", choices=COMPLEXITIES)
            command.add_argument("--risk", choices=RISKS)
            command.add_argument("--host", type=nonblank)
            command.add_argument("--spec-id", type=_spec_id_arg)
        elif action == "publish":
            command.add_argument("--mode", choices=("off", "compare", "enforce"), required=True)
        elif action == "rollback":
            command.add_argument("--target-revision", required=True, type=_revision)
        elif action == "decision":
            command.add_argument("decision_id", type=nonblank)
        elif action == "approve":
            command.add_argument("--complexity", choices=COMPLEXITIES)
            command.add_argument("--review-surface", type=nonblank)
            command.add_argument("--review-cycle", type=_positive_int_arg)
            command.add_argument("--review-candidate", type=_candidate)
            command.add_argument("--host", required=True, type=nonblank)
            command.add_argument("--spec-id", required=True, type=_spec_id_arg)
            command.add_argument("--role", required=True, choices=ROLES)
            command.add_argument("--phase", choices=("qa", "spec"))
            command.add_argument("--provider", required=True, choices=PROVIDERS)
            command.add_argument("--stream-id", required=True, type=_stream_id)
            command.add_argument("--expires-at", required=True, type=_positive_int_arg, metavar="UNIX_SECONDS")
            for key in ("model", "effort", "generation", "authority-ref", "spawn-key"):
                command.add_argument(f"--{key}", required=True, type=nonblank)
