# Sealed release packets

A release packet binds one landed commit and tree to gate evidence, host and
activation choices, staging, the serving prior and one or two UTC windows.
Retarget by preparing and approving a new packet. Keep the reviewed runner and
site adapter at their accepted versions.

## Prepare the packet

Create a directory containing `release-pin.json` and the receipts it names.
Supply the pin's SHA256 through the authenticated release handoff. The launcher
takes the expected digest as an explicit argument before it loads the packet.

The `pentacle.release-pin.v1` object has these fields.

| Field | Contents |
| --- | --- |
| `prior` | Serving commit, tree, PID, activation time and effective mode from the prior readback |
| `candidate` | Landed commit, tree and ordered Git parents |
| `gating` | Gate mode, tested commit, comparison base and original lease ID |
| `hosts`, `activation`, `items` | Staged hosts, boolean activation dispositions and item commits with their evidence digests |
| `windows`, `sealed_at` | Stage-open time, primary and optional fallback bounds, and seal time, all in UTC |
| `schema_steps`, `schema_timing_sha256` | Ordered reviewed schema inventory and canonical timing receipt digest |
| `artifacts` | Receipts keyed by kind, with a relative `path` and SHA256 of the exact file bytes |

Include `stage`, `prior`, `helper`, `gate`, `terminal`, `lease` and
`schema_timing` receipts, plus the reviewed `schema_section` and the receipt for
each named item. Build `schema_section` with the shared timing verifier using the
exact receipt bytes. When prebuilding a step, include a `schema_prebuild` object
mapping each step ID to the raw UTF-8 JSON text of its `retiming` and
`prior_compatibility` receipts.
Stage and record schema timing before sealing. The stage receipt names the
candidate commit, tree, completion time and authorized hosts. The prior
receipt records the exact identity and mode expected at apply time.

Use `exact_landed` for a passing merge gate on the landed commit. Use
`same_tree` with an explicit owner approval bound to the exact candidate, tested
head, tree and digests of all three gate receipts. Both modes require the
original lease and a terminal PASS that binds the gate evidence digest.
The pre-merge combined-gate shape is unsupported by design.

Each primary or fallback window carries `start`, `cutoff` and
`rollback_until`. Apply admits in the half-open interval from start to cutoff.
Verify and rollback use the recorded admission and end at its rollback deadline.

## Invoke the reviewed launcher

The site launcher imports its adapter directly and passes a configured
`ReleaseRunner` to `deploy.packet.release_runner.main`. Keep the source checkout,
authoritative remote, private attempt directory and implementation bindings
in that reviewed launcher. Every invocation supplies the same pin path and
approved digest.

```text
run-release check packet/release-pin.json --expected-pin-sha256 APPROVED_DIGEST
run-release apply packet/release-pin.json --expected-pin-sha256 APPROVED_DIGEST
run-release verify packet/release-pin.json --expected-pin-sha256 APPROVED_DIGEST
run-release rollback packet/release-pin.json --expected-pin-sha256 APPROVED_DIGEST
```

The adapter checks staged artifacts and helper identities against locally
configured hosts and proofs. It supplies the reviewed schema inventory and
two read-only fingerprints in order. The first binds the retained rehearsal
rollback preimage using the timing module's file state. The second binds the
serving schema and versions using its readback function. The common runner
passes the sealed section, the original receipt bytes and those readbacks to
the shared schema verifier.
The adapter owns runtime observation, preimage capture and verification,
installation, functional readbacks and put-back. Route the existing plain
release and helper operations through those methods. Bind subscription
capture, compare and exact raw restoration through
`deploy.packet.subscription_rows` when the registered release needs them.
The site adapter must establish writer custody before restoration.

Apply claims one attempt per pin digest before capturing preimages or
performing write-side actions. Preserve the attempt directory when an apply
fails. Fallback is available only if the digest has no prior attempt. Verify
checks the installed identity and PID against the applied receipt. Put-back
uses that attempt's immutable preimage and checks the restored prior SHA,
tree and mode.
