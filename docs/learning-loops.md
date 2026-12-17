# Private learning loops

The daemon can prepare independent memory-quality and assistant-performance reviews.
It never starts a model, publishes recommendations, changes guidance or implements a finding.
The bound desk owns those steps under the existing grants, owner and QA processes.
No loop or grant is installed by default. The existing [guidance pilot](guidance-retro.md)
continues until an approved producer switch.

## Installation and proposed settings

Leave both environment variables unset for an inactive installation. The daemon creates
additive SQLite tables and exposes an authenticated `assistant learning list` readback.
An empty result with `inactive: true` confirms that management and collection are off.
Before enabling management, save the prior release, consistent database backup,
private configuration and schedule anchor. Verify restored copies in isolation.

An authorized deployment can set `PENTACLE_LEARNING_CONFIG` to a local owner-only
regular file and `PENTACLE_LEARNING_SHA256` to its SHA256. The four JSON fields are
`stream` (private composite), `operator` (exact authenticated principal),
`repository` (absolute root of the accepted memory checkout) and `models`
(the deployment's allowed model names). Keep this file outside the checkout.
The daemon reads and pins it at boot. A missing or mismatched file fails closed.
The file cannot define loops, enable them or supply approval. No reload verb exists.

Use `agent-orch assistant learning ACTION --data-file REQUEST.json` with a private
JSON object. Small requests can use `--data`. Only the bound desk or authenticated
operator may use the management API. Reservations and implementation claims
belong exclusively to the desk. For example, on a private test installation:

```sh
agent-orch assistant learning list
agent-orch assistant learning status --data '{"id":"memory"}'
agent-orch assistant learning history --data '{"id":"memory","after":0,"after_run":0}'
agent-orch assistant learning usage --data '{"id":"memory","since":1800000000,"until":1800086400}'
```

`examples` takes `commit` (accepted first-parent lower bound, 40 hex digits),
`since` (Unix seconds), `zone` (IANA name) and `model` (authorized advisor model).
It returns two proposed definitions, each with high effort. Select the deployment's
approved Astra model before presenting them. The memory proposal reviews changes
daily at 08:00 and rotates the pinned inventory on Mondays at 08:00. The assistant
proposal reviews activity Fridays at 08:00. These are editable local times.
Copy a proposal to a fresh ID and choose a subset of registered groups to add a
third loop without a deployment.

Each definition has exactly `id`, `name`, `objective`, `prompt`, `output`, `model`,
`effort` and `groups`. The last field maps one to eight stable names to input
objects. Prompts, model, effort and output apply to the whole revision. Each input
has `source`, `filters`, `start`, `limit` (1–200 items per review), `sample` (0–200)
and `schedule`. The schedule can be an interval such as
`{"kind":"interval","seconds":1209600}` (60 seconds through ten years) or
`{"kind":"monthly","zone":"UTC","time":"09:00","day":31}`.
Weekly uses ISO Monday 1 through Sunday 7. Daily omits day. A short month uses
its last day, a missing wall time advances to the next valid minute and the first
occurrence owns a repeated time.

## Consent

1. Run `validate` and `inventory` with `{"config": ...}`. Inventory returns per-group
   counts, bytes, gaps, high-water marks, estimated batches and an input-token
   range using two to five bytes per token. This estimate never enters usage.
2. Run `stage` with `action`, `id`, current `revision` and `generation` from
   `list`. Use zeroes for `add`. Include the complete `config` for `add` or `edit`,
   including a lower bound for every expanded scope. Stage also inventories
   proposed inputs before enabling. Keep the returned request ID and ticket.
3. Send the exact `shown` string as a private prose publication with the returned
   `request_id`, following the existing publication rules. The operator must reply
   directly with the displayed approval command. A copied message, an unrelated
   request, a bare input ID, an earlier answer or a desk-authored decision cannot
   substitute for that reply.
4. Call `apply` with `ticket`, canonical `message` (`publication:` plus request ID)
   and `input` (reply identity). The writer checks the latest authenticated reply,
   digest, base revision, generation and hold before consuming one grant.
   If the reply to this RPC is lost, read `receipt` by ticket before taking any
   other action. Add creates a paused loop. Edit keeps existing runs, decisions
   and previous scopes in history.

`enable` and `cutover` also require a `safety` list. An empty list grants no
automatic disable. The optional incidents are `duplicate`, `missed`, `attribution`
and `authority`. Approval covers disabling that exact loop on the named incidents.
Record an incident with `id`, `reason` and optional `run`. Without a matching
grant, dispatch stops on a hold and the desk gets an alert. Resolve the cause
before staging `release`. An incident that paused the loop additionally requires
fresh `enable` consent. Use `disable` to pause, `enable` to resume and `retire`
to remove a paused definition from scheduling permanently. Its ID remains
reserved and history and usage remain queryable.

## What gets reviewed

The existing heartbeat chooses one due loop per pass, least recently serviced
first. It freezes all due groups into one run. It keeps group positions and review
deadlines separate and coalesces missed ticks. A failure backs off without
advancing the failed read. Empty scans need no commission. Every original
revision keeps its own ID. A run links to existing observations without claiming
their review again. Unfinished packet pages stay pending.

* `changes` reads accepted Git first-parent revisions after `start`, including
  deletions. `rotation` uses `start: "inventory"` and a finite pinned tree.
  An edit during rotation appears in the change stream and the next inventory.
  Both support `guidance`, `projects`, `abilities`, `skills` and `work`.
  Work selects substantive goals, scope, decisions, custom criteria, results
  and retros. Catalogs, logs, tracking, private records and credentials are excluded.
  Packets contain compact before/after excerpts, hashes, nearby rules and first-hop
  links within scope. Clipped or unavailable material remains visible as a gap.
* `activity` starts at Unix seconds. Include `requests` and optionally `actions`,
  `decisions` and `costs` (requires actions). Only authenticated inputs on the
  configured private composite qualify. The route archive supplies scoped prose.
  An ingestion proof preserves the event link while the group is enabled.
  Missing links remain gaps. Joins use matching dispatch, task or report IDs.
  The reader checks unquoted corrective terms anywhere in the request before
  clipping, every reply or linked feedback, incomplete or failed delivery, repeated
  operations, late obligations and failed outcomes. A task can carry several
  reasons. From the remaining ordinary successes it takes the lowest stable route
  hashes across the frozen window. Each page of 200 retains only the current
  best candidates privately. The final page reports the full denominator and
  releases the sample once.
  Revisited outcomes have a new evidence identity only when their projection changes.
  A linked seat checkpoint is context, separate from the review's token accounting.

A new reader requires reviewed code defining its allowed roots or subjects, fields,
stable revision identity, progress, redaction and gaps. There is no path, query,
executable or plugin field in a definition.

## Desk procedure

A durable due notice names the loop and run. Read `status` and `packet` (by
`run`). Keep clean reviews quiet unless a reply was requested or already owed.
Urgent matters retain their existing routes. Check current operator and model
authority, work holds and capacity before each dispatch. Use `defer` with `run`
and `reason` when unavailable.

* Prepare an unused dedicated seat or a shared seat with provable event ownership.
  Call `reserve` immediately before commissioning with `run`, current `generation`,
  `kind` (review, investigation, retry, discussion or verification), `grant`
  (receipt reference), `seat`, `seat_generation` and boolean `shared`.
  Use the returned attempt ID as the idempotency key. Deliver the pinned packet
  unchanged. Only listed evidence and linked projections are authorized. These
  are instructions with a citation audit, without OS isolation.
* Record the external send with `confirm` using `attempt` and `receipt`.
  On timeout or handoff, reconcile the existing attempt before considering a
  retry. A paused loop may still record a receipt and usage from an earlier send.
  `finish` takes `attempt`, `state` (reviewed, failed or not_sent), `reason`,
  `sources` (every cited key), `covered` (explicitly reviewed primary keys),
  `records` (native event fingerprints for shared work) and `proposals`.
  Use empty lists for absent fields. Use not_sent only after establishing
  non-delivery. A denied citation creates an incident without retaining the
  submitted payload. Request a source expansion through a separate staged edit.
* Each proposal contains `evidence` keys and `fields` with `symptom`, `change`,
  `benefit`, `downside`, `baseline`, `test`, `trigger` and `priority` (1–5).
  Matching normalized symptoms share a finding and outcome. A rejection needs
  new evidence before reconsideration. Use `preview` with `findings` (IDs),
  publish the exact priority-ordered message privately and call `show` with
  the same IDs and `message`. Use `decide` with `message` and operator `input`.
  Each line of the reply names a verb and item number, for example `approve 1`,
  `reject 2`, `discuss 3` or `withdraw 4`. The latest explicit choice applies per
  item. An ambiguous later reply blocks a claim until clarified. An existing
  claim receipt prevents reapproval, including after successful verification.
* `revise` takes `finding`, `version` and replacement `fields`. Publish the new
  version before seeking approval. `claim` takes `finding`, `version` and `owner`
  and returns the approved change and one claim receipt for the normal owner
  and QA path. A later withdrawal during implementation requires reconciliation.
  Loop settings still require their own staged consent. `settle` takes the same
  finding and version, claim `receipt`, `deployment` reference and `due` epoch.
  At the next eligible review compare the baseline to subsequent observations.
  `verify` records the completed comparison `attempt`, `finding`, `version`, `observation` and `outcome` (improved,
  regressed, unchanged or insufficient). Unresolved outcomes stay in subsequent
  packets. Shipment alone records no improvement.
* `usage` accepts `id` and optional `run`, `since` inclusive and `until` exclusive.
  For shared seats inspect event candidates, assign only uniquely attributable
  records and leave ambiguous records unassigned. Fingerprints are SHA256 of
  canonical JSON arrays of provider, native session and response or message ID.
  The ledger reconciles complete native sessions before time slicing. Codex
  totals use input including cache plus output including reasoning. Claude totals
  add uncached input, cache reads, cache writes and output. De-duplicated
  observations and cumulative remainders stay distinct. Missing coverage leaves
  a known subtotal and an unknown total. API price uses the dated local rate
  table. Missing prices remain unavailable. Use separate seats for downstream
  implementation.

## Producer switch and rollback

Keep the existing pilot on its approved settings until the exact switch is
approved. Establish desk quiescence, resolve attempted sends and outstanding
review receipts, and save the current schedule, configuration, database and
release preimages. Record the first-week assessment obligation even when the
old work hold has expired. Stage `cutover` on the paused loop with one changes
group, safety terms and a `reconciliation` object containing `first_week`,
`receipts`, `hold` and current `desk_generation`. Check the displayed snapshot,
both cursors and pending IDs. Never infer a release from an expired wake.

The writer compares the snapshot again under lock, imports the original part
and revision IDs, leaves unresolved gaps visible, and fences the legacy
scheduler, settings, queued notices and review writes. Read the original
packets with `assistant guidance read`. A separate migration hold remains
until the operator approves release. Compare status, history and packet IDs
before releasing it. For an available gap, `recover` requires the exact issue
ID, reviewed `evidence` list and recovery `proof`. Unrecoverable ranges stay open.

To reverse the switch, pause other change producers and reconcile every
post-switch receipt first. Stage `rollback` with the same reconciliation fields.
A changed preimage, unresolved attempt or partially covered legacy part
blocks rollback. The writer restores legacy scheduling at its retained position,
reconciles whole covered parts and pauses the new producer. Retain the compatible
binary and tables for deduplication. After rollback pass the current migration
ticket from guidance read as `--epoch` when recording a legacy review.
Restore an older binary only after proving it cannot duplicate or lose coverage.
Exercise both directions in a disposable installation before any approved live switch.
