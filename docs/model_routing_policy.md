# Model routing policy v1

The policy is a complete JSON snapshot. The daemon stores the revision and mode outside the policy. The example and catalog fixtures are synthetic. The command is `agent-orch model-routing`. Its actions include `get`, `preview`, `publish`, `history` and `rollback`; `agent-orch model-routing --help` lists them all.

## Deployment and authority

A fresh store has revision zero, mode `off` and no seed. Use `preview` to
simulate a draft without creating a session or spending an approval. In
`compare` the daemon records differences on legacy launches and retains
their original launch behavior. Intent-only requests require `enforce`.
Inspect the complete proposed snapshot and the current revision before
changing enforcement. A direct operator confirms the digest for that exact
pair. Every publication and rollback creates a new revision.

The operator or bound desk can manage comparisons and approve an exact
one-use restricted launch. A seat token, role, or reason alone cannot grant
an exception. The stored model approval does not affect account selection,
provider limits, or eligibility. Restore an earlier compatible snapshot
with `rollback` after previewing it against the current catalog. Running
seats retain their existing identity.

## Policy schema

| Object | Required fields | Optional fields |
|---|---|---|
| Policy | `version: 1`, `providers: Provider[]`, `preferred_provider: Provider`, `qa_mode: QAMode`, `elevated_minimum: Complexity`, `roles: { Role: RoleRow }` | `spec_minimums: { SpecID: Complexity }`, `restrictions: Restriction[]`, `assignment_rules` |
| RoleRow | `choices: { Provider: Pair }`, `grants: Grants` | `preferred_provider: Provider or null`, `exceptions: Exception[]` |
| Pair | `model: ModelID`, `effort: Effort` | |
| Exception | `dimension: Dimension`, `match: Match` | `preferred_provider: Provider`, `choices: { Provider: Pair }` |
| Restriction | `role: Role` | `phase: Phase`, `spec_id: SpecID`, `caller_stream_id: StreamID` and `caller_generation: Generation`, `expires_at: UnixSeconds`, `providers: Provider[]`, `grants: Grants` |
| Grants | `{ Provider: { ModelID: Grant } }` | |
| Grant | `status: enabled or desk_required or forbidden`, `efforts: Effort[]` | |

- `Provider` is `claude` or `codex`. The nonempty unique policy provider list is the fleet allowlist and tie order. A role inherits the fleet preference if its preference is absent or null.
- `Role` is `worker`, `lead`, `planner`, `qa`, `evaluator`, `coordinator`, `advisor`, `solver`, or `front_desk`. Each appears exactly once. A role's nonempty choices map may omit a fleet provider for which it has no configured pair. A preference must resolve to a configured pair with a base grant of `enabled` or `desk_required` for that exact effort.
- The advisor row alone accepts optional `service_complexity`. Automated advisor sessions require that explicit class under enforcement. The service rechecks its durable commissioning generation. The legacy advisor model and account template stays inactive for governed launches.
- `Complexity` is `routine`, `medium`, `high`, or `very_high` in ascending order. `Phase` is `spec` or `qa`. `QAMode` is `off`, `prefer`, or `require`.
- `Dimension` takes these values in order of increasing priority.

| Dimension | Match |
|---|---|
| `complexity` | A Complexity value |
| `phase` | A Phase value, on the `qa` row only |
| `requester_provider` | A Provider value |
| `requester_model` | `{"provider": Provider, "model": ModelID}` for the exact verified requester tuple |
| `assignment` | A verified design purpose, review mark, dedicated lane or separate coordinator commission |

- An exception must set a preference, a nonempty choices map, or both. It can replace the complete pair of an existing provider or add a complete pair. Duplicate dimension and match keys within a role are invalid. The preferred provider and its pair must resolve across all matching combinations. The exact catalog determines valid model IDs and efforts. Aliases, unknown fields, and coerced values are rejected.
- Spec IDs, stream IDs and generation identifiers are nonempty strings without surrounding whitespace. `expires_at` is a finite nonnegative Unix time in seconds. A restriction must include at least one of `providers` or `grants`. Presence of a restriction's provider list or grants map makes that field an allowlist. Empty lists/maps deny all. Caller stream and generation must be specified together. The `qa` phase is valid only for the QA role. Restriction scopes are unique by role, phase, spec and stream. A stream scope pins one generation. All matching restrictions intersect with base grants. A matching expired restriction refuses the affected request until the snapshot is updated. A restriction with a pinned stream and a different generation refuses requests in that stream within the other scope fields.
- Missing grants deny. A forbidden grant denies the model regardless of effort. Non-forbidden grants use nonempty exact effort lists. A forbidden grant may use an empty effort list. Desk approval cannot bypass a forbidden grant, a missing effort, or a scope restriction. Model availability is validated against the fleet catalog at publication and against the current catalog and destination map at resolution.

## Assignment rules

The optional `assignment_rules` object contains a lowercase SHA-256 `source_digest` for the reviewed rules, a boolean `preservation`, a list of unique `difficult_lanes` IDs and the permitted `account` alias. Confirm both the preview's `confirm_source` and revision-bound `confirm_policy` when enforcing this snapshot. The source digest identifies the human decision. The policy digest covers the entire configuration. Existing policies without this extension retain their original interface.

Supply one `routing.assignment` object on the commission. The operator or current desk can classify work. A seat requires an exact grant or a recorded predecessor assignment. Simulated preview cases cannot commission work.

| Verified assignment | Exception and effect |
|---|---|
| Planner or evaluator with `{"purpose":"ux_design"}` | `ux_design` follows the design assignment through handoff. Implementation under the same spec uses the worker row. |
| QA with `{"impact":"spec"}`, `{"impact":"qa"}` or `{"impact":"change"}` | `important_review` applies only to the selected phase. A whole-change mark selects final QA. Risk and producer floors apply independently. Frontier review requires explicit selection and a matching grant. |
| Dedicated advisor with `{"lane_id":"example-lane"}` | `difficult_lane` applies only to named difficult lanes. Recheck active lane membership at effect. The standing service uses its own class. |
| Coordinator with `{"nexus_name":"example","unavailable_ref":"decision-id"}` | `alternate_coordinator` needs a separate named grant attesting provider unavailability. Stop the original request on refusal. |

An approval binds the caller generation, work, role, destination, revision, request key, complexity, assignment and exact tuple. For QA include the surface, cycle and candidate. Use the send request ID as the key when assigning an existing reviewer. A new repair needs a fresh restricted grant. Same-provider eligibility leaves all identity and lineage checks in force. The daemon checks the actual account before launch and existing reviewer input. See the synthetic policy in `services/chat-stream-v2/tests/fixtures/model_routing_approved.json`.

## Pure Python interface

`validate_policy(policy, catalog) -> dict` validates and returns a detached JSON snapshot. Supply parsed JSON with duplicate object keys rejected by the transport/parser if raw duplicate detection is required. `resolve(policy, context, catalog) -> dict` evaluates a validated snapshot using the current catalog. `check_retained(policy, context, catalog, *, provider, model, effort) -> dict` checks the exact tuple of an already verified scoped QA repair against current eligibility and required provider separation. The integration owns sender/reviewer identity, producer and candidate evidence, repair scope, account admission and state changes. All three functions raise `RoutingError` with a stable `.code` and safe user-facing text.

The catalog uses `models[provider][id].efforts` and `available_models[provider]` as a model-ID list or a map keyed by model ID. An optional daemon-built `context.available_models` applies a destination allowlist with the same shape. Context requires `role` and `complexity`. It also accepts `phase`, `risk` (default `normal`), `host`, `spec_id`, caller identifiers and caller provider/model. QA takes verified `producer_providers` and `producer_complexity`. The highest of requested complexity, elevated minimum, spec minimum and QA producer complexity controls lookup.

`context.override` has optional `provider`, `model`, `effort` and required nonempty `reason`, `authority_ref`. At least one tuple field is required. A model requires the provider. An unspecified model or effort is inherited from the selected provider's resolved pair. The daemon sets `authorized_override: true` only after validating the explicit exception. A provider-named authorized override can waive cross-provider separation, subject to every hard eligibility rule. Retained repairs still require current mandatory provider separation and cannot reuse a prior launch exception.

`context.approved_tuple: {provider, model, effort}` carries a separate exact, daemon-verified desk grant. Pass it only after verifying actor, request, work, role, revision, expiry and single-use admission. The integration constructs this context from verified server-side facts and rechecks and consumes approvals at the protected effect. `context.now` supplies Unix seconds when any matching restriction has an expiry.

Results include `provider`, `model`, `effort`, `complexity`, `reasons: string[]`, `qa_mode`, `override: boolean`, `desk_approval_required: boolean`, and `sources: {provider: string, pair: string}`. A surviving preference can be explained by `fleet`, `role`, an exception dimension, `qa_independence`, `override`, or `retained`. The daemon owns revision, decision, account and audit metadata.

## Refusal codes

| Code | Meaning |
|---|---|
| `routing_policy_invalid` | The proposed snapshot contains an invalid field, missing grant, or unresolved preference. |
| `routing_context_invalid` | A required context value, override, or verified approval tuple has an invalid shape. |
| `routing_catalog_changed` | An affected published or retained model and effort is absent from the active catalog. |
| `routing_model_unavailable` | The fleet or host availability map excludes the exact model. |
| `routing_model_forbidden` | The provider or exact model and effort conflicts with current grants. |
| `routing_desk_approval_required` | An exact desk-approved tuple is required for this route. |
| `routing_restriction_stale` | The verified caller generation conflicts with a scoped restriction. |
| `routing_restriction_expired` | The snapshot still contains an expired restriction in the request scope. |
| `routing_qa_separation_required` | The request or retained reviewer cannot establish mandatory provider separation. |
| `routing_override_unauthorized` | The server has no verified authority for the explicit model exception. |
| `routing_override_unsupported` | The explicit model or effort conflicts with the active catalog. |
| `routing_choice_missing` | An explicit provider selection leaves the model or effort unspecified. |

## Synthetic fixture

The [minimal policy fixture](../services/chat-stream-v2/tests/fixtures/model_routing_policy_minimal.json) uses a synthetic catalog with `codex/example-model` and the `medium` effort. Deployments begin with routing disabled. An authorized publication supplies the initial policy.
