# Guidance review batches and retro proposals

Two mechanisms, both deterministic and both inert until a scheduler or the desk
calls them. Neither calls a model, writes to the memory repository, or changes
an instruction.

## Guidance batches (`guidance_selector.py`, `guidance_cursor.py`)

`guidance_cursor.run_check(conn, now, mode, cfg=..., desk=..., packet_dir=...)`
is the single entry point a due-check calls. It is shipped unregistered.

| Mode | Effect |
| --- | --- |
| `off` | Nothing. |
| `observe` | Computes the plan and returns what would happen. No batch, cursor, gap or notice is written. |
| `on` | In one transaction: store the batch, move the read cursor, reconcile gaps, queue one `guidance_batch` outbound notice to the current desk. |

Selection reads accepted first-parent history of `cfg.ref` with read-only Git
(`--no-optional-locks`; it never fetches, pulls, writes the index or a ref). It
keeps commits touching `AGENTS.md`, `work/README.md`, `agents/`, `docs/agents/`,
`docs/config/` and `docs/reference/assistant_bart_context.md`, and drops
catalog, personal-record and log paths. Per changed section it keeps the
original revisions (sha, time, subject), before and after text, the neighbouring
sections, and the operator source (an `operator instruction <id>` mention or an
`Operator-Source`, `Memory-Request-Id` or `Memory-Principal` trailer). Exact
repeats of one edit are dropped and counted; edits to the same rule group into
one case. Missing context is flagged on the case rather than filled in:
`operator_source_missing`, `section_ambiguous` (no heading to anchor a rule),
`file_added`, `file_deleted`, `blob_too_large`, `not_text`, `blob_missing`.

A packet is canonical JSON split into parts at natural boundaries: scope, then path, then
section. A path that fits a part stays whole; one that does not splits between its cases in order. A
single case still over `max_part_bytes` stays whole in a part of its own and is flagged
`oversize_case`; nothing is dropped or truncated. `render_commission(packet, part)` builds the
reviewer brief from the stored packet alone, so the desk needs neither the
repository nor the notice text. The notice carries the batch id, part count and
an optional packet file path (`packet_dir`), never the packet text.

Durable state, all additive (`CREATE ... IF NOT EXISTS`, created by
`store.py` init):

- `v2_guidance_cursor` holds separate `read_sha` and `reviewed_sha`.
- `v2_guidance_batch` holds the packet, `packet_sha`, state and attempt. The id
  is a hash of the ranges and revisions, so a rerun after a crash recreates the
  same batch.
- `v2_guidance_gap` tracks `missing_range`, `deferred`, `unpublished`, `truncated` and
  `carry_incomplete` work. A deferred gap records the full span of the packet it came from, so a case
  deferred more than once is still found.

Rules the tests pin:

- The read cursor moves only in the transaction that stores the batch and
  notice. A crash before it commits leaves nothing, and a rerun covers the same
  range once.
- The reviewed cursor moves only in `record_review`. It stops at the first batch
  that is unreviewed, failed or has a deferred remainder.
- A reviewer failure keeps coverage pending; the next `on` check reissues the
  same batch as attempt N+1. Parts the reviewer did not cover become `deferred`
  gaps and return in the next batch with their original context.
- Working-tree changes to guidance paths are `unpublished` gaps. They never
  enter a batch until the publisher commits them, then they are selected once.
- A cursor sha missing from history records a `missing_range` gap and reads a
  bounded fallback window. The gap is always recorded, even when the fallback window holds no guidance edits, and every
  later packet shows every still-open `missing_range` and `carry_incomplete` gap. It closes only when
  a batch whose packet showed it is reviewed.
- A carried gap whose re-selection returns fewer revisions than it recorded is never carried or
  closed: it stays open and a `carry_incomplete` gap flags it. An open `carry_incomplete` gap keeps
  the reviewed cursor where it is until someone resolves it explicitly; nothing closes it
  automatically, and this change adds no resolve API. A `truncated` note (a read cut at
  `max_commits`) is informational, is never carried, and clears when a check reads to the head.
- No desk binding holds the whole check (`held_no_desk`) without moving a cursor.

`max_commits` bounds one read (oldest first, contiguous); the synthetic 5,467-commit sample drains in
three reads (2,000, 2,000, 1,467) with every part reviewed and `reviewed_sha` at the head. The 47/65/13 baseline
is reproduced by a synthetic 5,467-commit history in the test suite and, when
`GUIDANCE_LIVE_RANGE=<repo>:<from>..<to>` is set, on a pinned live range.

## Retro proposals (`retro_proposals.py`)

One numbered report in the private Bart conversation holds versioned proposals,
each with the observed problem, the exact change, benefit, downside and test.

- `open_report` records a report keyed by the report publication's message id
  (`publication:<key>`). No proposals writes nothing. Duplicate changes merge, a
  change an earlier report rejected is suppressed unless it brings new evidence.
- `route_reply(conn, stream, input_identity)` binds a real operator composite
  input to a report through its `reply_to_message_id`. A reply to a recorded
  discussion message (`note_message`) returns to that proposal. Anything else is
  `unrelated` and changes nothing.
- `decide(conn, stream=, input_identity=, decisions=, now=)` applies structured
  `{ordinal, version, verb}` items where verb is `approve`, `reject` or `discuss`. The desk supplies
  them from the operator's words; the daemon never infers assent. It binds through `route_reply`
  itself, so a desk dispatch, a non-operator or unknown input, another conversation, or a reply to
  something else records nothing. Each operator input binds once per proposal: a replay returns what
  was recorded and changes nothing, an input older than the proposal's latest applied decision is
  `out_of_order`, and a version created after the input was sent is `version_after_input`, so an old
  approval can neither overwrite a later rejection nor authorize a revision it never saw. A missing ordinal, version or verb is
  `clarify`; a version other than the current one is `stale_version`.
- `revise` creates version N+1 and returns the proposal to `pending`, voiding
  any earlier approval. `withdraw` stops undispatched work for a proposal or
  the report; work already dispatched is not recalled.
- `claim_approved` (the desk verb) claims each approved current version and returns it; the desk
  does the work and `settle`s it. `dispatch_approved` does the same with a callback.
- `dispatch_approved` hands each approved current version to a callback once.
  The claim commits before the callback; after a crash the claim shows as
  `uncertain` until `settle` marks it `done` or `not_sent`.
- `snapshot` returns approved, pending, discussing, rejected and withdrawn from
  the tables alone, for desk or advisor handoff. `context_packet` returns only
  the report message id, the reply, its exact feedback, the discussed
  proposals' current versions and evidence, their prior decisions and the
  recorded usefulness feedback; other proposals appear only as ordinal, state
  and version.
- `record_feedback` stores "this was useless" against a version. It changes no
  state and appears in later `context_packet` and `selection_feedback` output.
  Changing the selection prompt remains an approved, separate step.

Every writer runs in `txn()`: it owns a transaction when the connection has none, or joins the
caller's as a savepoint and leaves the commit to the caller. `dispatch_approved` commits its claim
before the callback, so it refuses to run inside a caller's transaction.

## Desk verbs

`retro_guidance_rpc.py` serves twelve daemon verbs with matching `agent-orch assistant` commands, under
the authorization `assistant.owed` uses (the current desk binding or an authenticated operator;
reads also admit the ready advisor binding):

| Verb | Command | Does |
| --- | --- | --- |
| `assistant.guidance.read` | `guidance read BATCH [--part N] [--packet]` | The commission brief (and packet) from the stored batch |
| `assistant.guidance.review` | `guidance review BATCH --status reviewed\|failed [--covered-parts 1,2]` | `record_review` |
| `assistant.retro.open` | `retro open --report-message-id ID --proposals JSON` | `open_report` |
| `assistant.retro.show` | `retro show REPORT` | `snapshot` |
| `assistant.retro.decide` | `retro decide --input-identity ID --decisions JSON` | `decide` |
| `assistant.retro.revise` | `retro revise REPORT ORDINAL --proposal JSON` | `revise` |
| `assistant.retro.withdraw` | `retro withdraw REPORT [--ordinal N]` | `withdraw` |
| `assistant.retro.dispatch` | `retro dispatch REPORT` | `claim_approved` |
| `assistant.retro.settle` | `retro settle PROPOSAL VERSION --outcome done\|not_sent` | `settle` |
| `assistant.retro.note` | `retro note REPORT --message-id ID [--ordinal N]` | `note_message`: records a discussion message so a later reply to it returns to that proposal |
| `assistant.retro.feedback` | `retro feedback REPORT ORDINAL --kind useless\|duplicate\|wrong\|other --note TEXT --input-identity ID` | `record_feedback`; the input must be a real operator reply to this report; changes no proposal state |
| `assistant.retro.context` | `retro context REPORT --input-identity ID --feedback TEXT [--ordinals 1,2]` | Read-only `context_packet` for the retro advisor |

A real operator reply to a proactive retro report is admitted by
`AssistantComposite._explicit_reply_target` only when its `reply_to_message_id` is a recorded retro
report (or discussion message) of that composite stream; any other reply to a publication with no
source route still raises `assistant_explicit_reply_unresolved`.

## Delivery

`guidance_batch` is an outbound notice kind fenced on `recipient_generation`.
`guidance_cursor.attach(outbound)` registers a guard that refuses a queued
notice whose batch was reviewed or superseded; the wiring calls it.
