# Work lanes wire contract (v1)

Fixture: `pentacle-chat-core/tests/fixtures/work-lanes-inventory.json` (`schema: work_lanes_inventory_v2`). The daemon projection test and both chat-core TypeScript suites assert against that file; it is the contract.

Assigned-lead close guards, owed dispositions and `work owed` use the existing
index and digest paths; see [Lead disposition and close](lead-dispositions.md).

## Capability

Clients send `capabilities.work_lanes_v1: true` in `hello`. Only such non-scoped clients receive lane data. Scoped clients never do.

## Inventory

- Push frame `{"type":"work_lanes.inventory","lanes":[…],"counts":{"open","active","paused","blocked"},"truncated":bool,"generated_at"}`. It is signature-deduped and re-sent on any lane write and on every session-inventory recompute.
- The `hello` and `list_sessions` replies carry the same frame object as `work_lanes`.
- `question_places` says where each item with an open question is, Later included: `{spec_id: {lane_id, goal_id, goal_title, title}}`, from the full membership, not only the previewed members. An item in several lanes has the first one in frame order. An item in no open lane, or only in lanes beyond the 64, has no entry. `null` means that the question store is not open yet; keep the last places until the next frame. A question that opens, closes, or goes to Later or back sends a new frame, at most one every two seconds. A question of a private direct chat is named only to the person who has that chat, one of a thread only to signed-in operators.
- `lanes[]` is in server order: `blocked`, then `active`, then `paused`; within a group by `updated_at` desc, then `lane_id`. Clients must not reorder it.
- `lanes[]` never contains `done` lanes. It holds at most 64 lanes and sets `truncated:true` when more exist.
- The header count is `counts.open` (active + paused + blocked). Never derive it from sessions.
- `state` is the stored lane state. The labels are In progress (`active`), Paused (`paused`), Blocked (`blocked`), Parked (`paused` with a `parked` record), and Done (`done`, in detail and history). Clients use the stored state and park record for the label. Lead qualification and activity are separate observations.
- `lead` is null or `{stream_id, generation, qualifies, status, visibility, presence{online,working,capture_liveness,last_activity}, status_card{goal,active_step,update,eta_at,eta_set_at,updated_at}, eta_stale}`. When `eta_stale` is true, render "ETA stale" instead of `late Xm`.
- `visible_chat` is `{stream_id, generation|null, kind: composite|session, available: open|history|unavailable}`.
- Use `activity` for lane activity before looking at the lead, cached detail, goal letters or preview seats. Older services can omit it. The live inventory takes priority over a cached detail. Parked and paused lanes keep their own display.
- `last_update` is `{update_id, kind, event_id, ts}` or null.

## List RPC

Request: `{"type":"work_lanes.list","include_done":bool,"limit":<=200,"before_updated_at":<iso>|null,"before_lane_id":<id>|null}`.

Reply: `{"type":"work_lanes.list.ok","include_done","lanes":[…same lane shape…],"next_before_updated_at","next_before_lane_id"}`.

Paging uses the compound key (`updated_at`, `lane_id`), descending, so lanes with the same `updated_at` are never dropped. To fetch the next page, pass both `next_before_*` values back as `before_updated_at` and `before_lane_id`. Both are null on the last page. Within a page, lanes come in server order.

## Tap target (per `visible_chat.available`)

- `open`: open the chat. For a session, use `stream_id`; for the composite, open the assistant composite's chat.
- `history`: show a read-only transcript. Fetch it with `{"type":"request_stream_events","stream_id":…,"generation":…,…}` using the existing limits and paging. Scoped clients stay confined to their scope stream. The lane exception admits an operator-authenticated, non-scoped client when `(stream_id, generation)` is the visible chat of a first-class lane and the pointer still validates. Note that the inherited `request_stream_events` gate already serves a stream that is absent from the open inventory to non-scoped clients, so the lane check is not the only path to a closed tail.
- The projection re-applies the pointer validator on every read. A visible chat that has since become hidden, protected, composite or a direct-primary binding presents `available: "unavailable"`.
- `unavailable`: render an explicit "Chat unavailable" state and keep the lane visible. Never fall back to the assistant composite, a hidden worker or a new generation.

## Lane updates

Each lane-level update is a composite `chat.event` with `publish_kind:"lane_update"` and `message_id:"publication:"+update_id`, where `update_id = "lane-update:<lane_id>:<source_id>"`. `text` is the summary, so older clients render it as prose.

`raw.lane_update` is `{update_id, lane_id, kind, summary, source{type, id, grouped_ids?}, state, prior_state, owner_kind, title, ts}`, where:

- `kind` is one of `major_decision`, `lane_started`, `lane_completed`, `lane_blocked`, `lane_unblocked`, `milestone`.
- `source.type` is one of `transition`, `decision`, `milestone`, `adoption`.

Lane-level updates arrive both live (as a `chat.event` broadcast) and through history (`request_stream_events` on the composite). Deduplicate by `message_id`. For item updates and shared seen marks, see [the feed](#lane-updates-and-shared-seen-marks).

## Lane lifecycle and authority

Product lanes are rows of `v2_assistant_composite_lanes` with `work_state` set.
Routing and product operations share the lane version. Product writes use
`assistant.operation` with a `work_lane.*` operation and `dispatch_id: "none"`.
Only the current direct-primary front desk binding, at the matching generation,
may submit them. A write records its lane event in the same transaction.
`owner_kind` remains on records for compatibility. Adopt defaults it to `fd`.
It confers no authority and supplies no display label.

Adopt new lanes paused. A product lane has one lead slot, and a seat generation
can lead at most one open lane. Exact-generation, live lead or nexus seats can
qualify. Assistant backends cannot lead product lanes. When moving a lead to
another lane, clear its current slot first. Conflicting binds refuse with
`work_lane_lead_already_bound`. Handoff moves matching open-lane bindings to the
successor and retains done-lane pointers as history. Reopen clears the lead
pointer when the seat already leads another open lane. At startup, existing
duplicate bindings are repaired by keeping the most recently updated open lane
and recording each cleared binding in an event.

Per refresh, the daemon first [completes finished lanes](#nonempty-lanes-goal-required-creation-automatic-completion-and-reopening).
For pause and resume, count fresh work by an agent on an explicitly attached
or assigned item in `analysis` or `in_progress`. Include background work and
helpers across accounts. A child counts for its own work. A current scoped
review takes priority over the assignment. Otherwise prefer a valid assignment,
then a single eligible item. If several possible items share a lane, count that
lane once and leave the item counts alone. Ambiguous work across lanes cannot
wake any of them or prove the lane is empty.

An idle assigned agent or a queued external packet still provides presence.
A paused, unparked lane resumes on verified work by an agent or an external
packet (`work_started`). An active lane pauses only when presence is certainly
absent (`work_stopped`). An incomplete read alone cannot change the state.
These steps leave parked and blocked lanes alone. An exact lane lead contributes
when it is on a member. The lane lead slot by itself contributes no presence.

Manual state changes require a reason. Ordinary pause or block also needs a
next action, block needs a blocker, and resuming a blocked lane needs a
resolution. A manual transition to done needs an outcome. [Manual pause checks](#external-packet-work) apply before committing.
Manual activation and active adoption retain their eligibility checks; an active
lane with no qualifying presence can pause again on refresh. Session closure
preserves its historical lane pointer as applicable.

For closing seats and handing off inherited children, see
[front desk lifecycle authority](../../../docs/reference/assistant.md#fleet-lifecycle-authority).
The front desk commissions work and handles inherited seats. A lane lead
carries the lane's execution authority.

### Accountable threads

Mapped lane inventory and detail include `accountable_thread_id` and an
`executor` object with `stream_id` and `generation`, or null during a
vacancy. Legacy rows omit both fields. The lane keeps its thread through
staffing changes and completion. Assign and clear the executor on the thread.

The operator setting `thread.lane.ownership` defaults to `off`. In
`prepare`, the front desk can bind an existing open lane with
`agent-orch work-lane bind-thread <lane-id> <thread-id> --expected-version <version> --request-id <id>`.
The thread must be eligible in the same composite and any existing staffing
must agree. Switching to `on` checks all open lanes in the setting
transaction. In `on`, include `accountable_thread_id` in an adoption or
an unmapped reopen. A promotion also uses the preview's
`expected_lane_version`. To reopen from the CLI, use
`work-lane set-state --accountable-thread-id <thread-id>`.

Switching to `off` disables new mappings. Existing mappings, staffing
readbacks and source protections remain in force.

## Front desk spawn rule

A new token-authenticated commission from the current direct-primary front desk
(stream and generation) must explicitly name its own work item with `--spec-id`.
The named item must already be in `analysis` or `in_progress`. Membership establishes placement. Closed and Parked reject execution, including support, resume and handoff, with `work_lane_closed` or `work_lane_parked`. The daemon checks the effective assignment again when claiming the start. Portfolio tags alone do not authorize execution. The direct spawn path returns `work_assignment_required` for a
missing explicit assignment, or `work_lane_membership_required` for no lane.
The held advisor path reports these as `spawn_preflight_failed` corrections on
`spec_id`, without creating a ruling. Only an unavailable work index skips the
membership check, with one log line naming the item; stale or errored available
observations remain authoritative. Spec resolution/readability still applies.

A new direct commission on a stopped item such as `ready_for_dev` returns
`work_item_not_started`. Move it to the applicable working status before
retrying. After that status check, a prompted execution commission on fresh
in-progress work without a qualifying owner may return `work_owner_required`
for a roleless request. Use `--role lead --spec-id ITEM` for the lead, including
the single execution seat for a small item. A helper can serve an item with a
live implementation owner. Uncertain ownership admits with a recorded cause.
The original admission decision carries through held release.

Planners and requests with neither an initial prompt nor a command are exempt.
Without an explicit item they keep inherited authority/usage tags but store an
explicitly unassigned work assignment, so they appear under no lane member.
An explicit item still binds an exempt seat. The daemon freezes an exempt
request's decision in its held intent and restores it on retries; callers cannot
supply that decision. Previously held requests retain their original behavior.

A spec whose frontmatter `tags` list includes `small` gets one seat and no QA
round. Every new token-authenticated commission checks this, including a lead's
supporting children. QA is classified by role, phase or QA flags; either a small
QA target or a small assignment refuses with `work_small_item_limit`. Open and
closed assigned sessions, and retained intent-bearing spawn reservations even
past expiry, consume the one seat. Remove the small tag and fill the full spec
to add seats. Handoffs, resumes and admitted replays keep continuity.

The tag is read once per commission, from the target spec file only, bound to
the same identity snapshot the commission's binding resolved from; no second
board scan runs and nothing is read under the graph lock. A change to the file
after that read (a Syncthing delivery) applies from the next commission, so
staleness is bounded by one commission's admission-to-intent interval; the seat
claim itself stays atomic in the store. A registry with no memory root refuses
with `spec_unavailable`; it never reads the process-wide memory root. A
scheduled seat commission is checked at insert with the spec ids the request
named, which count as explicit; an assignment inherited from the owner's seat
does not.

Explicit assignment and membership are checked when requested, not again when
an approved held request releases. The small-item seat claim commits atomically
with the first spawn intent, so racing callers or two approved held requests
cannot launch two seats. Recovery keeps its existing claim until ordinary
terminalization or confirmed cleanup releases the reservation.

The advisor's work item includes `lane_titles` in the order of its non-done
`lane_ids`, plus `small`. An exempt request without an explicit item has
`work_item: null` and `exempt: planner | promptless`; its brief carries the
objective, role and provider/model/effort tuple. Holding and ruling states do
not change.

Operator spawns without a seat token and existing seats are unchanged. Ordinary
lead children still inherit their assignment. Covered `send` commissions still
require an assigned target: assign an unassigned planner with `agent-orch spec
assign` or start a new planner. Usage continues to charge the first inherited
`spec_ids` entry, even when the work assignment is explicitly empty.

## CLI

Before adopting a lane, follow [Lane organization](../../../docs/reference/web_work_lanes.md#lane-organization).

- Read with `agent-orch work-lane list [--include-done] [--json]` and
  `agent-orch work-lane show <lane> [--members] [--json]`.
- Derive a new lane ID with `lane-id --adoption-key <key>`, publish its goal
  charter, then `adopt --preview` or `adopt --apply <json-file>` with the observed
  charter IDs and an `icon` for each entry. An adoption that would duplicate
  another open lane's title refuses with `work_lane_title_conflict`.
- Choose a symbol with `agent-orch work-lane icons [--match <words>]`; see
  [Lane icon selection](#lane-icon-selection).
- The front desk moves the item to a working status and spawns a lead on it.
  If the lane's slot lacks a qualifying lead, bind the new one with
  `agent-orch work-lane set-lead <lane> --lead-stream-id <seat> --lead-generation <generation> --expected-version <version> --request-id <stable-id>`.
- Versioned mutations require `--expected-version` and `--request-id`. Use
  the current lane version and a stable retry identity.
  A successful replay returns the prior result. Adoption derives its request ID
  from the adoption key.

## Nonempty lanes: goal-required creation, automatic completion and reopening

**Unfinished work** includes any member outside completed or deprecated, plus any goal with no counted item. A lane can retain this work when closed. Closing or parking never moves a member or terminates a seat.

**Creation.** `work_lane.adopt` requires a payload key `goals`: a list of 1–16 distinct epic ids. This applies to both adopt shapes (a new lane and a promoted routing row). The daemon accepts only when, for every named epic, the work index holds a valid, unique charter observation whose `lane_id` equals the id of the lane this adoption creates or promotes, and the index is available; it then marks those charters accepted in the same transaction, so `show` straight after a successful adopt returns `goals_total` equal to the number of named goals. Refusals write nothing: `work_lane_goal_required` when `goals` is missing or empty; `work_lane_payload_invalid` for a wrong shape; `work_lane_goal_unresolved` naming the first epic that is not observed, not valid, names another lane, or when the index is unavailable.

The lane id the charter must name depends on the shape. For a promotion it is the existing routing row's `lane_id` (the promotion selector, unchanged). For a new lane it is derived from the adoption key by one shared function; `agent-orch work-lane lane-id --adoption-key <key>` prints it without writing, and each new-lane preview candidate shows it under the display-only key `new_lane_id`. `adopt --apply` passes `goals` through and drops `new_lane_id`; a new-lane entry still carries no `lane_id`. The front desk's procedure: read the lane id, publish the goal charter naming that `lane_id`, then adopt naming the charter in `goals`. Adopt refuses with `work_lane_goal_unresolved` until the daemon has observed the charter; retry the same request.

**Automatic completion.** During refresh the daemon closes an unarchived, unparked open lane when the index, every charter and every member are fresh, work is finished and execution has drained. The reason is `goals_done`, the actor is `daemon:reconciler` and the front desk receives one completion alert. Empty Parked lanes stay Parked.

**Manual closure.** Use `set-state --to done` with a reason, outcome and current version after drain. The lane retains its goals, members, order and history with reason `fd`. Adopted routing close and cancel also require drain and keep their phase checks. Parking and closing refuse running seats, outstanding start claims, firing schedules and working or queued executable packets. A verified idle attachment, a waiting question or an unclaimed pending schedule alone permits drain.

Read `agent-orch work-lane show <lane> --members --json` for the full membership. Retry `work_lane_close_uncertain` or `work_lane_pause_activity_unavailable` after a fresh sweep. For `work_lane_pause_working`, wait for the named work to drain. Publishing and closing share the publisher lock. The daemon defers a conflicting decision until a sweep matches the accepted charter and work revisions.

For an explicit ID typo, compare the exact declared source ID, including hyphens and underscores. For example, if `spec_demo-mobile__duplicate_banners` is missing and the source declares `spec_demo_mobile__duplicate_banners`, replace that one entry in the full ordered list. Run `agent-orch work-lane set-members <lane> --expected-version <version> --request-id <stable-id>` with one `--member` per corrected explicit entry in stored order, followed by any remaining goal-derived members. Supply `--reason` if a live assignment is affected. During a read outage, retain the membership and retry after a fresh sweep. Verify the missing observation clears in full detail before retrying the close.

**Placement and reopening.** Closed lanes reject new explicit entries, goal charters and derived placements, including terminal items and whole goals. Retained work can still receive status and evidence updates. Choose an eligible destination or ask the front desk to reopen into Parked with `set-state --to paused --parked --reason <why>`, even when empty. Only a deliberate transition can lift the hold. A plain Paused lane resumes once on verified work. Adding or assigning work and scheduling a start leave it paused.

The publisher reader uses `agent-orch work lane-state <lane_id>` for a fresh single-lane lookup. A definite absent result permits publishing the bootstrap charter. Failed or stale reads require a retry. For analysis, keep an accountable desk or current receiver, or put a return plan in the summary, such as “**Next action** — When the reviewer replies, front desk will record the decision.”

**Publisher availability.** A busy publisher or an unverified source revision
defers automatic completion. Verified activity still resumes a plain Paused lane
and the existing idle rule still pauses an active lane. After three consecutive
full sweeps without a verified publisher revision, the front desk digest shows
`publisher_revision_unavailable`. Check the publisher lock, unfinished recovery
and local drafts under the goals and work items. A verified scan clears the alert.

After a full sweep misses a publisher revision, the running inventory requests
one more check after 15 seconds or half the sweep interval, whichever is shorter.
A verified intervening scan cancels it. The follow-up scans only if the publisher
is available and applies the result only if the same clean revision still holds.
It does not count another missed sweep or reset the regular sweep deadline.
Automatic completion still checks the publisher again in the lifecycle transaction.

**Cross-store test.** From this service directory, point `PUBLISHER` at an isolated
checkout of the companion memory publisher with its test fixtures. Run this
explicit integration suite with the service interpreter and publisher test
dependencies. The test creates disposable Git repositories and a loopback
daemon. It covers both save and close orderings, transfers, replay and recovery.

```sh
PYTHONPATH="$PWD:$PWD/tests:$PWD/..:$PWD/../agent-orch:$PWD/../_shared:$PUBLISHER/scripts/tests:$PUBLISHER/scripts" \
  python3 -m pytest -q -rA --import-mode=importlib tools/lane_publication_integration.py
```

**Rollback.** Freeze placement and state changes. Keep a reviewed fallback with reconciliation suspended at startup and on every refresh. Retain execution guards at claim and defer Closed and Parked schedules before dispatch, including retries and manual runs. A global spawn freeze may cause terminal failures. Restore the publisher first while the enforcing daemon stays in place. Verify lane state, history and pending schedules before reverting the reader and client pointers and selecting the guarded fallback. Keep the enforcing daemon if these protections cannot be verified.

## File-derived work (increment 1)

The `work_lanes_v1` capability carries additive member facts; the shared golden
fixture has version 2. The same projection supplies member facts for paused
and active lanes.

The daemon reuses the shared specs subsystem and its watcher/debounce.
`PENTACLE_MEMORY_ROOT` names the root containing `work/<status>/<item>/spec.md`
and `summary.md`. A bounded sweep reads those files at that depth, excluding
artifact directories, conflict copies and symlinks. `WORK_INDEX_SWEEP_S`
defaults to 60 seconds. The existing inventory loop owns the sweep; there is
no new service, database file, catalog publisher or agent duty.

Standard installs run in polling mode. If the optional top-level `watchdog`
module is absent, the subsystem logs one informational fallback and does not
retry attachment until it is recreated. Root health checks, periodic sweeps,
and on-demand reads continue. When a watcher attaches, it schedules debounced
refreshes for recognized edits; the same periodic sweep catches missed events.
Transient attach errors still warn and retry. A missing configured root is
disabled until the root becomes available again.

Members resolve by declared YAML `id`, including after folder moves; the
physical directory supplies status. The shared loader handles quoted and
multiline YAML. Acceptance counts include only boxes in `## Acceptance Criteria`,
ignore fenced examples and count `(waived: reason)` as checked. Estimates parse
remaining agent-work hours for open acceptance items from `remaining_work_h`
in `## Estimate` (the exact A1 grammar is below). Missing fields are null. Summary `**Status** — ...` and
`**Next action** — ...` text is limited to 280 characters. Public golden inputs
are invented examples.

Each member has `spec_id`, `title`, `status`, `terminal`, `ac_checked`, `ac_total`,
`estimate {p25,p75,median,as_of,provisional}` or null, `estimate_exempt` (default
false for legacy or unresolved members), `status_text`, `next_action_text`,
`source_changed_at`, `observation {quality,observed_at,error}`, `obs_rev`, and the additive
`seats`, `seats_total` and `open_questions` described in [Member attribution](#member-attribution).
`terminal` is `completed`, `deprecated` or null. Quality is `fresh`, `stale`,
`error`, `missing` or `ambiguous`; it does not describe lane activity.
Transient loss or split writes retain last-good facts as stale. Malformed YAML
or read errors retain them as error. Missing files and duplicates converge
after `WORK_INDEX_SETTLE_S` (default 300 seconds) and at least two periodic
sweeps; callbacks cannot accelerate the sweep count. Coherent reads restore
fresh facts. Root loss retains the durable snapshot with index availability false.

Each scan reads both current source files. Parsed facts are reused only when
their captured contents and status match; equal file timestamps alone do not
hide completed edits. Quiet-window and coherent-read checks still apply.

Lane additions are `members` (first 8, in membership order), `members_total`,
`no_spec_reason`, `items_total`, `items_completed`, `items_dropped`, `items_open`,
`items_unresolved`, `ac_checked`, `ac_total`, `ac_members`, `open_estimate_h`,
`open_estimated`, `estimate_complete` and `freshness_at`. Item counts form a
partition. AC totals sum resolved members with AC data; `ac_members` exposes
coverage and totals are null without coverage. Estimates sum only estimated
open members, with null when none are estimated. `estimate_complete` means
every non-exempt open member has an estimate. Umbrella/coordination members
still count in `items_open`, but do not contribute to the estimate sum or
`open_estimated` coverage. An all-exempt or no-open lane has a null estimate,
zero estimated members and complete coverage. `freshness_at` uses source changes and lane
operations, never sweep time. It is not a forecast.

Inventory and list replies add `work_index {available,root_configured,
snapshot_at,last_sweep_at,error}`. Show returns a cursor page of at most 32
members beside events and updates. CLI `show --members` accumulates a complete
revision; the paging contract below applies to source-derived lanes of any size. See the [completion fields](#completion-and-freshness-fields).
No completion is inferred from report prose.

### Membership and persistence

Use `work-lane set-members <lane> --member spec_demo__bridge [--member ...]
--expected-version N --request-id ID` for ordered full replacement. Only the
authenticated current FD binding can write it. IDs are canonical, unique
`spec_...` values; explicit and source-derived membership are uncapped. Source-derived
membership moves only through the spec/summary epic reference;
omitting a current goal-derived item fails with `work_lane_members_source_epic_required`. Membership in another open lane fails with `work_lane_member_conflict`. Empty membership requires
`--no-spec-reason` (at most 280 characters). The daemon refuses newly added
unresolved IDs with `work_lane_member_unresolved`; existing members are not
rechecked, so a missing historical member can remain while another is added.

For one addition, use `agent-orch work-lane add-member <lane_id> <spec_id>
[--request-id ID]`. It reads the lane version and sends `work_lane.set_members`
with the exclusive payload `{"append_member":"spec_demo__bridge"}`. The daemon
checks current effective membership in the write transaction and appends the new
ID after the last stored explicit member. Existing positions and goal assignments
are preserved. A repeat returns `work_lane_members_unchanged` and retains the
lane version, event history and completion episode. A successful addition clears
the empty-lane explanation and records the effective members in the usual event.
One version conflict triggers a fresh read and one retry. The default request ID
hashes the lane ID, spec ID and observed version. A caller-supplied ID survives
the retry.

Deploy the accepting daemon before upgrading active CLI installations. An older
daemon refuses the additive payload, and the CLI returns the error without a
replacement write. During rollback, restore the CLI before the daemon.

New adoption supplies members or a reason; legacy lanes retain their lifecycle
behavior. `adopt --preview --epic <id>` expands catalog members once, filters
to specs and deduplicates. The FD edits and confirms the list. Qualified lead
spec suggestions appear only in preview with provenance. Preview writes nothing.

Membership retains request-keyed receipts, digest conflicts and replay-before-CAS.
An identical new request is refused as `work_lane_members_unchanged`; an exact
retry of the original request replays. Title writes reject the narrow identifier
pattern in `work_lane_members.py`; unrelated writes on legacy titles are allowed.

Last-good observations and quality/settle state live in the existing Store's
`v2_work_item_observations` table. `v2_work_index_state` holds one metadata row.
Both use the same SQLite file and single writer as lanes. Separate observation
rows keep file-derived writes from incrementing the shared lifecycle version
or overwriting concurrent membership. The transaction re-reads lane membership.

`obs_rev` starts at 1 and advances only for material fresh changes in status,
AC counts, estimate (including its `as_of`), exemption, status text or next action. Snapshots and holding lanes'
`item_change` events commit atomically. IDs are
`item:<lane_id>:<spec_id>:<obs_rev>`; baseline observations emit nothing.
A→B→A→B yields revisions 2, 3, 4; restart, stale reads and repeated sweeps emit
nothing. Item changes remain lane history and never publish chat updates.

### Lane updates and shared seen marks

Send both capabilities in the initial hello. The daemon confirms
`work_lane_updates_v1` in the hello and snapshot, or in `ready` for an RPC
connection. Wait for confirmation before sending either request. Connections
without the opt-in keep the original snapshot, inventory pushes, list, show,
delta and reconnect frames. Scoped and Dot clients cannot use the feed.

```json
{"type":"hello","capabilities":{"work_lanes_v1":true,"work_lane_updates_v1":true}}
{"type":"work_lanes.updates","request_id":"page-1","lane_id":"wl-example","kinds":["item_done"],"limit":30}
{"type":"work_lanes.updates.ok","request_id":"page-1","head":43,"new_total":2,"next":null,"rows":[{"seq":42,"update_id":"item:wl-example:spec_demo__bridge:2","lane_id":"wl-example","lane_title":"Crossing","goal_id":"g_1234567890abcdef12345678","goal_title":"Open the bridge","spec_id":"spec_demo__bridge","kind":"item_done","text":"Traffic crosses the bridge.","ts":"2027-01-15T08:00:01.000Z","until":null,"seen_mark":null}]}
```

A row for a finished thread also has `thread_id`. Its kind is `milestone`. See
[the close notice](../../../docs/reference/thread-ledger.md#the-desks-review-and-the-close-check).

The optional selectors are `lane_id`, projected `goal_id` (requires a lane),
`kinds` (up to ten kinds), exclusive `before` (positive sequence number), and
`limit` (1–50, default 30). Omit the lane to include every lane, even a parked,
paused, completed or off-screen lane. Read newest first. Pass `next` as
`before` for the next page until it is null. The newest sequence `head` (zero
when empty) and unseen count `new_total` cover the whole lane or all lanes,
regardless of filters and page. Titles are current. A missing goal has a null
title. The original goal id stays with the row after a move.

The CLI read never marks anything seen. Use
`agent-orch work-lane updates [LANE] [--goal-id ID] [--limit N] [--before SEQ] --json`.
A front desk `work-lane update` accepts `--goal-id` for a goal belonging to
that lane. The six publication kinds are `lane_started`, `lane_completed`,
`lane_blocked`, `lane_unblocked`, `major_decision` and `milestone`. Their chat
cards keep the existing text limit of 280 characters and the existing format.

For whoever produces updates: the ten row kinds are a closed set for released
clients. One row of an unknown kind makes the phone reject the whole page,
because `parseWorkLaneUpdatesReply` requires every row to pass
`parseWorkLaneFeedRow`, so a new kind needs the daemon to hold it back per
client capability, or the clients to ship first. A new fact about an existing
event goes out as an added field on a row, which clients pass through, or as
an existing kind, for example as `milestone`.

The additive table `v2_work_lane_updates` starts empty. The same transaction
as the source change assigns an increasing integer `seq` and a unique
`update_id` from the event or wait registration. It stores the fields shown
above except the two titles, plus a `superseded` flag. Keep this table and
the `work_lane_updates.mark` counter in `kv` together on restore. Historical
events are never backfilled. Counts and latest rows are read from the table,
so there is no separate index to rebuild.

An observed stage change for an item with a lane goal can produce one row.
Completion uses the Status line or title (`item_done`). Becoming blocked uses
the Blockers line or the title followed by “is blocked” (`item_blocked`).
Leaving blocked for a nonterminal stage gives `item_unblocked`. First
observations, unchanged stages and deprecation are silent. A new expected
wait creates `item_waiting` with the plain reason or the title followed by
“is waiting”, and the UTC review date in `until`. It supersedes the item's
newest row if that row was a block. Superseded rows disappear from pages,
counts and latest rows. Renewal only changes the date. A renewal of a wait
from before migration, clearing and expiry create no row. Item text is cut
at a word boundary with an ellipsis to fit 160 characters. Item rows never
create chat cards or appear in legacy lane updates.

Only an authenticated operator without a verified seat identity can mark
rows. On the home screen send the ids actually seen (1–100, unknown ids are
ignored). On opening a list send its lane id or `all` and the first page's
`head` as inclusive `through`. A higher value stops at the current head.

```json
{"type":"work_lanes.updates.seen","request_id":"home","update_ids":["item:wl-example:spec_demo__bridge:2"]}
{"type":"work_lanes.updates.seen.ok","request_id":"home","mark":7,"marked":1}
{"type":"work_lanes.updates.seen","request_id":"visit","scope":"all","through":43}
{"type":"work_lanes.updates.seen.ok","request_id":"visit","mark":8,"marked":1}
```

Every accepted transaction gets a fresh mark, including a replay that changes
zero rows. Only unseen rows take that mark. Keep the visit's mark across all
pages and show a dot for a null or matching `seen_mark`. The transaction
defines visit membership. A different session that marked a row first keeps
its own mark on that row. Later arrivals stay unseen. The daemon pushes the
new inventory to opted-in clients only when at least one mark changed.
Invalid selectors, mixed mark forms and a foreign decision goal yield
`work_lanes_invalid`. Unauthorized marks yield `work_lanes_unauthorized`.

Inventory and list include `updates_new` and `latest_update` globally and per
lane. The show projection and delta carry the lane values. A latest update
has the same fields as a page row, or is null. Goal previews and show goals
carry `left_h` (null for incomplete estimates), `moving`, `blocked`, `waiting`
and `eta_at`. Only parked previews include `parked_at`. ETA is the latest UTC
ETA among all in-progress members with a lead, even beyond the first page.
It is null if there are none or any such ETA is missing or past. Show goals
also include `latest_update` and `done_when`, the Goal section from the
paragraph starting “Done when” through the end of that section, limited to
280 characters or null when absent. Inventory goal previews omit both.

### Release preparation and rollback

Migration extends the event CHECK with `set_members` and `item_change`,
preserving rows, request receipts, indexes and publication references. The
one-off rollback utility is retired; git history retains its implementation.
Forward migration still runs through the existing Store schema initialization.
Any future reverse migration needs a separately reviewed stopped-writer plan;
never restore an old whole-database image over concurrent data.

At release the FD refreshes the census, reviews the title/member/estimate
manifest, applies CAS mutations and reads each open lane back. Source validation
uses disposable synthetic memory and a file database. Production acceptance
separately binds the candidate/live PID to configured roots and proves a paused
leadless lane changes within one sweep using an owned temporary item, then
cleans it up. Never use a real item's checkbox as a fixture. A source or fixture
pass does not establish deployment.

## Completion and freshness fields

Inventory, list and detail share the lane progress computation.

- `completion_pending` follows the one certain lane-work rule for every non-done
  lane (goal-bearing or goal-less). It is true only when the daemon is certain the
  lane has no unfinished work: the index is available, every goal record and every
  member observation is freshly observed, every goal is done (non-empty with all its
  placed members completed), and no open unplaced item remains. It is null when the
  daemon cannot be certain — the index is unavailable, or any goal record or member
  observation is stale/missing/ambiguous/error — so uncertain data holds rather than
  clearing a recorded completion. It is false when the lane is certainly still open:
  an empty or not-done goal, or an open unplaced item, keeps it open even when every
  member spec is terminal. A done lane always reports false.
- `lead_reported_done` is independent of member completion. A resolved dispatch
  related to this lane by its route or admission receipt establishes routing
  correlation. Without correlation the value is null; with correlation but no
  terminal-report pointer it is false. An exact correlated terminal report from
  the currently bound lead generation makes it true. The accepted report
  transaction persists that fact before a handoff can occur. Stale generations
  and handoffs retain the persisted prior value. Routing decision reopen clears
  the pointer and persists false; historical report replay cannot restore it.
  Generic reports, status-card text and a shared lead do not establish completion.
- `stale` is a boolean. Only presented active lanes can be stale. Their
  `freshness_at` must be strictly older than `WORK_LANE_STALE_H` hours (default
  24; configured values must be finite and positive). Sweep time, derived writes
  and reconciliation do not renew freshness. Paused, blocked, done and
  active lanes without a qualifying bound lead are not stale.

### Lane notices

The coalesced inventory drain evaluates lane episodes after refreshing the work
index and reconciling lane states. Completion and missing-estimate openings
remain in `v2_work_lane_episodes` and use the existing digest sink.
`v2_work_lane_episodes` retains historical stale and lead-loss rows. At first
start with the current rules, the daemon clears open episodes of both retired
kinds and discards their undelivered notices, preserving other digest members.
The wire `stale` flag remains for readers.

## Remaining-work estimates (A1)

The consumed estimate is remaining **agent work hours for open acceptance
items**, not calendar delivery, machine time or waiting. Under `## Estimate`:

```text
- estimated_at: 2020-01-01
- elapsed_delivery_h: 5–9 (median 7)
- remaining_work_h: 2–4 (median 3) as_of 2026-10-09 provisional
```

The elapsed line remains the immutable delivery baseline; it is recognized but
never supplies a lane estimate, provisional flag or date. A remaining numeric
line requires positive finite integer/decimal numbers with
`0 < p25 <= median <= p75`, a hyphen/en dash/em dash range separator and a real
zero-padded `YYYY-MM-DD` calendar date. `estimate.as_of` is that line's date;
`estimated_at` is never substituted. Optional `provisional` is line-local.

The **last physical remaining declaration** outside fences wins, even when
invalid. Append a new declaration to re-estimate; leave earlier declarations
as history. A malformed range, invalid/missing date, empty or skeleton last
line yields `estimate: null, estimate_exempt: false`, without reviving an older
numeric value or exemption. Provisional text in a basis, elapsed line, earlier
remaining line or another section cannot affect the selected declaration.

`remaining_work_h: n/a — umbrella` and `remaining_work_h: n/a — coordination`
select `estimate: null, estimate_exempt: true`. Numeric and exemption
redeclarations supersede each other in either direction. Exemption-only
changes advance the observation revision and item-change history exactly once;
last-good stale/error observations retain their stored exemption and date.

### Single open product lane per composite

A canonical spec can belong to at most one non-done product lane in a composite.
Active, paused and blocked all reserve membership, including unknown spec IDs.
Another composite, the target itself, done history and routing-only rows do not
conflict. Done lanes may retain or replace historical membership; clear/replace
it or close the conflicting lane before reopening.

Adoption, open-lane `set_members` and every done-to-active/paused/blocked
`set_state` use the same conflict helper in the existing `BEGIN IMMEDIATE`
transaction. Actor/generation validation and request replay/digest checks precede
it; for valid requests it precedes version CAS. Refusal leaves rows, versions,
events and publications unchanged. The wire code is
exactly `work_lane_member_conflict`; the message names the conflicting lane.
Other errors retain their prior code/message mapping. Routing `lane.decision`
`reopen` changes phase only and never opens a done product lane.

Every adoption preview candidate adds `member_conflicts: [{spec_id,lane_id}]`,
ordered by lane ID then spec ID, or an empty array. Flags are recomputed after
any epic substitution, including an empty final list. They describe current
inventory, grant no apply authority and may become outdated: apply rechecks
atomically. CLI JSON retains the flags; `adopt --apply` strips this display-only
metadata, just as it strips provenance/evidence. It also strips `suggested_icon`,
the best title match or null: the front desk writes the chosen key as `icon`.

### Read-only offline estimate preview

From a checkout with the normal Python dependencies installed:

```sh
export PYTHONPATH="$PWD/services:$PWD/services/agent-orch"
python -B -m agent_orch.cli work-lane estimate-preview \
  --memory-root "$FIXTURE_ROOT" --lanes-json - < "$FIXTURE_MANIFEST"
```

Both options are required; `--lanes-json` accepts only `-` (stdin). Python `-B`
suppresses interpreter bytecode writes. The command starts no Store, database,
socket or watcher and loads no daemon/user configuration. It does not write
files. It reuses the shared bounded observation scanner/parser and the daemon's
`aggregate_members`, with no last-good snapshot. Explicit roots never fall back
to environment roots. The scanner reads status configuration,
`work/<configured-status>/<folder>/{spec.md,summary.md}` and bounded
`epics/*.md` or `epics/*/epic.md` charter facts; absent status config
uses the standard status list. Malformed config, escaping status names and
symlinked root/ancestor, work, status, config, item or source paths are refused.
Artifact/hidden/conflict directories and deeper trees are excluded. Coherent
source signatures and sync-conflict detection reject unsettled input.

Input has exactly these required keys:

```json
{"schema":"work_lane_estimate_manifest_v1","lanes":[{"composite_stream_id":"example:assistant","lane_id":"wl-demo","state":"paused","members_total":3,"members":["spec_demo__bridge","spec_demo__deck","spec_demo__umbrella"]}]}
```

`lanes` is the complete product inventory, including done history, never routing
rows. Composite/lane IDs are nonempty strings; state is active/paused/blocked/done.
`members_total` is a nonnegative integer matching the complete ordered list of unique canonical
spec IDs. Lane identity is unique within a composite. Empty inventories and
memberless lanes are valid. Extra/missing keys, duplicate JSON keys, nonfinite
JSON numbers, malformed JSON, duplicate identities and count mismatches fail.
There are no inline-member or page caps in the output; inventory completeness
remains the capturing operator's responsibility.

For separate open specs with remaining lines `2–4 (median 3) as_of 2026-10-09`,
`1–3 (median 2) as_of 2026-10-09 provisional` and `n/a — umbrella`, respectively,
stdout is exactly this JSON plus a newline:

```json
{"errors":[],"lanes":[{"composite_stream_id":"example:assistant","estimate_complete":true,"lane_id":"wl-demo","members":[{"estimate":{"as_of":"2026-10-09","median":3.0,"p25":2.0,"p75":4.0,"provisional":false},"estimate_exempt":false,"spec_id":"spec_demo__bridge","status":"in_progress"},{"estimate":{"as_of":"2026-10-09","median":2.0,"p25":1.0,"p75":3.0,"provisional":true},"estimate_exempt":false,"spec_id":"spec_demo__deck","status":"in_progress"},{"estimate":null,"estimate_exempt":true,"spec_id":"spec_demo__umbrella","status":"in_progress"}],"members_total":3,"open_estimate_h":{"median":5.0,"p25":3.0,"p75":7.0},"open_estimated":2,"state":"paused"}],"schema":"work_lane_estimate_projection_v1"}
```

Output object keys are sorted; lanes sort by `(composite_stream_id,lane_id)`;
members keep manifest order. No clock-dependent fields are emitted. Error
entries have only `{spec_id: string|null, code: string}`, sorted and deduplicated,
with no paths or source text. Missing/ambiguous/unsettled members retain their
place with null estimates and false exemption. Unavailable roots, malformed
source/config, duplicate declared IDs, source read errors and open-membership
conflicts fail closed. Nonfinite aggregate sums also fail with finite JSON.
An invalid remaining declaration in an otherwise coherent spec is normal null
estimate output, not a command error.

Exit 0 means a valid manifest and fully coherent projection with `errors: []`.
Exit 1 emits the projection and source/membership errors on stdout; the result
must not pass a parity gate. Exit 2 reports invalid arguments/manifest on stderr
with no projection. A valid result cannot detect omitted lanes: capture all
pages and every lane's full members before constructing the manifest.

### Fleet-owned data-first activation and rollback

This source change adds no daemon switch or schema migration. Before merge, the
fleet appends remaining declarations to currently estimated members with the
current numeric values, real as-of dates and the old parser's provisional flags;
immutable elapsed baselines stay untouched. Convention/template changes and all
real data edits belong to the fleet.

Gate 1 compares the candidate parser **and aggregate**, and pinned old parser
`68329b316ea3945c551e7d560b71266875410164`, on the same settled snapshot against
live full-member reads. Every product lane/member identity and count, member
p25/p75/median and nullness, and aggregate numeric/null values must match exactly.
Capture list pages through both cursors and use full-member show for every lane;
default inventory/inline caps are incomplete. A1 as-of/provisional/exemption/
completeness metadata is tested separately, as is non-exempt `open_estimated`
coverage. Any error, omission or mismatch blocks merge.

Bind proof to candidate commit, membership manifest and each member's Estimate
section SHA-256. Immediately before the **first deployment containing A1**,
repeat gate 1 on fresh settled inputs or prove that tuple unchanged. Freeze all
member Estimate sections and membership through comparison, restart and live
numeric/null readback. A moved input aborts activation; a merge-time check alone
cannot authorize a later restart. Only after live parity passes may the fleet
restore the four corrected immutable baselines and remove the fabricated fifth
baseline, retaining audit notes outside parsed lines and proving unchanged live
projection plus the old parser's intended baseline denominators/no-estimate.

Rollback requires a separately authorized and reviewed **field-scoped reverse
migration** of elapsed lines across all current projected members and serving
roots, preserving unrelated edits/history. Prove the old parser matches captured
current new-parser numbers/nullness, apply and read back Estimate hashes and
complete membership, then hold the same freeze through old-code restart and
live readback. Never restore whole-file preimages. If old code cannot represent
an exemption/null case, stop for the owner; source rollback alone is unsafe.

### Work index during daemon boot

Core adoption, bindings and runtime SHA complete before the first usable
welcome. The observation index is marked unavailable with a single metadata
write; cached lanes, observations, history and prior scan timestamps are kept.
Nonterminal completion is unknown until the existing full background refresh
finishes. Done lanes retain their terminal state. Fresh spec ownership checks
remain independent of these cached presentation facts.

The initial scan and watcher attachment start after core readiness. Changes
during scanning coalesce into another refresh; watcher failure retains periodic
polling. Scan and apply durations use `work index phase=...` log labels because
they no longer belong to the startup critical path. A scan failure keeps work
data unavailable until the next successful refresh.

### Missing remaining estimates (FLAG)

The existing reconciliation opens one `estimate_missing` episode for a non-done
lane when every indexed member observation is fresh and uniquely resolved and
any unfinished, non-exempt member has no parseable `remaining_work_h`. Partial
coverage, paused lanes and lanes without a lead qualify. A done lane clears
regardless of index availability. Empty, all-terminal, all-exempt and fully
estimated fresh memberships are quiet. Unavailable indexes and stale, error,
missing or ambiguous observations hold the prior episode, without opening or
clearing it. `estimate_complete` alone cannot establish this predicate.

The condition is a FLAG through the existing `work_lane.v1` work-update digest,
with code `lane_estimate_missing`, lane id and
`agent-orch work-lane show <lane_id> --members` for current deficient members and
state. It never blocks admission, edits, spawn, lane completion or session close.
The notice describes the recorded opening; a pending opening still delivers if
the condition clears first. Current details come from the lane projection.
Membership edits, numeric changes that leave a deficiency, pause/resume, lead
replacement, restart and FD handoff retain the same episode. Correcting all
members clears silently; a later recurrence opens the next sequence. Completed
membership reset semantics remain unchanged. No timer, scan or delivery channel
is added.

Parsing is unchanged: the last physical declaration wins, including an invalid
one. A numeric line ends after its real `as_of YYYY-MM-DD` date or optional
`provisional`. Trailing explanatory prose invalidates it; put explanation on a
separate line. Historical delivery hours and lead ETAs do not supply estimates.

Startup atomically widens the existing episode kind CHECK in place, preserving
all rows, ids, sequences, timestamps, facts, refs and explicit indexes/triggers.
Reopen is idempotent; older fact payloads retain their reader defaults. A rollback
must retain this compatible schema, reader and adapter vocabulary. The supported
rollback artifact removes only the `estimate_missing` entry from the production
reconciliation tuple, retaining pending delivery and proofs. Do not run an older
binary that rejects this kind, narrow the CHECK, delete rows or restore the whole
DB. Review the concrete rollback artifact before activation.

<a id="owner-loss-lead_lost-fault"></a>

## Lane and item tracking

Follow the [hourly item notices](#hourly-item-notices) to repair unattended work
or seats left on stopped items. Legacy lanes stored as paused with reason
`lead_lost` display as Paused.

## Work assignment and checkpoints

- **Assignment.** Sessions carry a nullable `assigned_spec_id`: the seat's one work assignment. Spec tags keep their authority meaning (QA, schedules) and are never stripped.
  - The *effective* assignment is the persisted value. An explicit unassignment (stored as an empty value) is none. For a legacy row (NULL) with a single spec it is that spec; a multi-spec legacy row has none.
  - New commissions persist the assignment they resolved. Handoff, resume and host transfer carry it.
  - Store startup backfills open single-spec rows idempotently.
  - A fresh completed or deprecated record clears the matching assignment. The daemon preserves its execution guard through cleanup until verified idle or closure.
  - The fleet check and Atlas include a live planner for their assigned item. This leaves the lane lead, release authority and assignment permissions unchanged.
- **Unclear assignments.** Run `pentacle doctor` for current busy agents with a missing or ambiguous item and the observed duration. An itemless planner leading the Home idea it was started for is omitted from both the list and the notice. The daemon tells the front desk on the first pass after three minutes of confirmed work, once per agent generation across restarts. A missing reading cannot trigger a notice. This check runs by default and never blocks work.
- **New commissions.** A spawn from a token-verified agent stream that is not a handoff, resume, daemon fire or ruled release is a new commission. Seat operator elevation does not exempt it. Message text is never inspected.
  - It resolves its assignment from the first `--spec-id`, else from the source seat's effective assignment. Otherwise it is refused with `work_assignment_required`.
  - Lane membership and state are not execution permission.
  - For a direct commission, the effective assignment and each explicitly commissioned item must resolve to `analysis` or `in_progress`. A stopped item refuses with `work_item_not_started` and a move hint. An admitted idempotent retry replays.
  - Operator-authenticated callers without a seat token are exempt, as are anonymous loopback spawns (a known local bypass), daemon fires, host transfer and recovery.
  - Schedule admission and daemon fires are exempt from the status check. At a scheduled start, a lead or nexus moves a not-started item to `in_progress` and a planner moves it to `analysis` before working. Other roles leave it alone and tell the parent or front desk. All roles follow that same skip procedure for items stopped on purpose. A lane-ruling spawn is checked when its ruling request is admitted.
- **Existing seats.** `agent-orch spec assign <stream> <spec>` attaches the spec when it is absent and sets the assignment. Assignment changes do not require an active lane. `spec assign` and `spec attach` refuse an added item in a stopped status, except when the target is the front desk. `spec unassign <stream>` clears it and keeps tags. Detaching the assigned spec clears it. Both store an explicit unassignment, which a handoff successor inherits; the single-spec fallback never reassigns that seat. A handoff that continues multiple items names every item individually with `--spec-id`.
- **Member removal.** `set-members` that removes a spec an open seat is assigned to is refused with `work_lane_member_in_use`, naming the seats. `--reason` proceeds and records the reason and seats on the event.
- **Checkpoint.** `_shared/work_checkpoint.py` reads the current spec/summary with the existing parser.
  - Unrelated spec body publication is allowed only when a fresh seal proves the same declared identity. Board membership, aliases and uniqueness remain checked; the reported spec and summary are bound to their captured bytes. Membership changes and writes during a bounded read still return unverifiable. Other identity and WIP consumers keep the full byte seal.
  - It reports missing `## Acceptance Criteria`, missing `**Status** —`, and, for open specs, missing `**Next action** —`. It also reports a last `remaining_work_h` declaration that is not numeric, not `n/a — umbrella|coordination` and not `unknown — <reason>`. Each finding carries its exact fix.
  - A completed item with unresolved acceptance checks is a finding (`acceptance_unresolved`) from the day the rule starts, by `completed_at`. An older one appears under `warnings` only. See [completing an item](../../../process/README.md#create-a-spec). `PENTACLE_COMPLETION_CHECKS=off` in the daemon's environment turns this off.
  - `unknown — <reason>` stays a null estimate on the wire, so the `estimate_missing` FLAG keeps it visible.
  - A new commission's reply and `spec assign` carry the result as a warning, never a refusal.
  - Reports from an open lead with a persisted assignment carry `work_checkpoint` (state, facts, deficiencies) as diagnostic information and store it in `extras`, outside the replay identity. Invalid formatting does not prevent report ingestion; an unreadable memory root returns `unverifiable`. Replays and other seats are unchanged.

## Member attribution

Spec: lane tracking minimal (D1–D2).

Each projected member (inventory, list and `show --members`) adds:

- `seats` lists up to eight agents, working agents first. Within each group, seats are ordered by role (lead, nexus, planner, worker, qa, other), then by stream. Each seat has `{stream_id, role, host, visibility, parent_stream_id, activity: working|idle|offline|unknown, last_activity}`. `seats_total` counts all attributed seats. Attribution requires a qualifying open seat on the item through its effective assignment or an explicit grant. Context tags alone confer no attendance.
- `lead_seat` identifies the qualifying live lead or nexus on the item, or is null. The front desk is excluded from item attendance and ownership. Clients show the item's own stored stage, with or without a lead. Without `seats_total` the number of seats is unknown, not zero.
- `open_questions {count, first_question_id}` counts matching open operator cards that are due for an answer. The oldest due question supplies `first_question_id`. When every question for an item is snoozed, the count is zero and the ID is null. The underlying question snapshot still includes the item while any question for it is open. Counts may lag by one refresh pass.

`prompt ask` without a `spec_id` defaults it to the asker's effective assignment; an explicit `spec_id` wins. Activity is an observation, never progress, intent or a pause: idle does not mean paused or waiting on the operator. `last_activity` is excluded from the frame signature. A client of an older daemon reads the fields as empty/zero.

## Spec attribution and completion

Spec attribution and lane membership support tracking and display. A new
managed commission requires its assignment to have membership in any lane state (above);
handoffs, resumes and independent operator chats do not. Existing spawn
authorization, idempotency and optional lead WIP policy still apply.

Lane `done` and session close do not parse spec acceptance Markdown or follow-up
receipts and do not check source-file fingerprints. Owners record honest
completion and remaining work in specs. Actor authorization, generation identity,
lane version/CAS, ownership, idle/safety and child/report checks remain enforced.

## Source-derived lane goals

The epic charter owns goal identity/title, `lane_id`, optional rank, target date, icon, park fields and
observable done condition. The canonical spec's `epic` owns membership; its
summary mirrors it. Flat `epics/*.md` (except README) and one-level
`epics/*/epic.md` are scanned with coherent signatures and bounded no-symlink
reads, never their artifact subtrees. Goal facts and last-good source hashes
persist inside the existing work-index state. A missing root, invalid charter,
unknown lane, duplicate identity or partial pair retains last-good organization
and exposes uncertain quality. Legacy unscoped work keeps its explicit lane
until the reviewed migration; no title inference or permanent catch-all is made.

Every membership reader uses the same indexed resolver, including assignment,
attendance, completion, episodes and report context. A valid scoped epic overrides
stale explicit lane copies without changing execution owner or stored lane state.
Changing a spec/summary epic pair moves that work; changing a charter lane moves
its members. Such edits do not emit status/AC `item_change` events or advance
work-progress freshness. Actual member-set replacement clears the former lane
completion episode atomically, including replacement by already terminal work.

`WorkLane.goals` contains at most eight records in inventory/list, with
`goals_total` counting all named goals. Selection takes unparked goals before
parked goals. Within each group it selects working and moving goals first, then
blocked, then the rest, by rank and goal ID (see [Derived lane progress](#derived-lane-progress)).
Selected records display in the same order as the full list, by park status,
then rank, then goal ID. Show includes every named goal. Each record has
`goal_id`, title, state, done, total,
rank and optional target_date/icon. `goal_id` is `g_` plus the first 24 lowercase
SHA256 hex characters of the epic ID; collisions are typed diagnostics. Title
is the longest Unicode-code-point prefix whose compact JSON string occupies at
most 120 UTF-8 bytes; source text remains whole. Date is informational. Icon
uses the existing `lane_icons.json` keys; omitted/null uses the consumer target
glyph, with no title inference.

A parked goal has both `parked_at` (a calendar date in `YYYY-MM-DD` form)
and `parked_reason` (one line of 1 to 280 characters) on its charter. A malformed
pair follows the existing invalid charter path. The all-goals list includes the
date as `parked_at`. A goal-filtered show includes `selected_goal.parked` with
`at` and `reason`. Parking leaves goal classes, progress, counts, items,
lane state and lane completion unchanged.
Previews retain their existing fields and byte budget.

Completed specs count as done and deprecated specs leave the denominator.
Empty/all-deprecated goals are 0/0 not_started; fresh backlog-only goals are
not_started; fresh positive all-completed goals are done; other or uncertain
nonempty goals are in_progress. A transitional `default_goal` progress record
covers only legacy unassigned members carried by this lane and is omitted when
empty. No stored goal progress or extra goal registry exists.

`detail_revision` is the full 64 lowercase SHA256 hex digest of canonical compact
UTF-8 JSON: format version, ALL effective members' source IDs/epic/goal/hash and
normalized quality/error, ALL lane epics' source IDs/hash/quality/error, and
source availability. Sort inputs by source ID before hashing and compute before
any page, goal selection or preview cap. It excludes scan clocks, presence,
seats, lane versions and worked time. Equal-count off-preview source replacement
changes it; no-op scans and display-only hue allocation do not.

### Live detail pages

`work_lanes.show` accepts `members_limit` integer1..32 (default32), optional
`members_after` canonical spec-ID cursor and optional named `goal_id` filter.
Members sort by spec ID; `members_total` counts the full filtered population and
`members_next` is the last emitted ID when another page exists, otherwise null.
Top-level members, projection members and raw lane member IDs contain the SAME
page. Raw `members_json` is not duplicated. All aggregates, named goals and the
source revision are computed from the uncapped same Store snapshot before
filtering. An unknown goal or malformed cursor/limit fails explicitly. Show
refuses an encoded response above the 4 MiB ceiling rather than truncating facts.

Top-level and projected `detail_revision` agree. Accumulate only pages sharing
one revision; changed revisions restart once from page one, and further churn
requires Retry. There is no server snapshot session. CLI `show --members
[--goal-id ID]` follows this rule and checks exact count/uniqueness; older
nonpaged replies remain unchanged. Offline estimate manifests likewise require
a complete unique list/count and have no 32-member restriction. Mobile paging
is a separately shipped consumer prerequisite for broad migration.

### Persisted lane hue

Optional `WorkLane.hue` uses the single ordered 16-key `lane_hues.json` palette.
Store writes assign the least-used key among all open first-class lanes,
palette-order ties. Done/routing lanes do not reserve colours. Hue is never
hand-set; invalid legacy values project null. Missing old values are assigned
lazily to requested rows, in lane-ID order, inside the SQLite writer transaction.
Concurrent first reads retain the persisted winner; two Store connections cannot
both claim the final unused key.

On any open-set change, duplicate hues are allowed only when all16 keys are used
by open lanes. Otherwise only the most recent open entrant sharing a key moves
to the least-used key, ties by palette order; repeat at most15 times. Creation,
reopen and closure perform this repair atomically with state. Other changes
preserve colour. Internal entry order is initialized globally for ALL historical
lanes before new admission, by last genuine entry timestamp/lane ID, then each
new entry gets MAX+1. Reads never become an entry. Restart and host transfer
preserve hue/order. Allocation/repair adds no work events, CAS/freshness changes,
source observation or goal digest input.

Combined bounds remain <=800bytes/member added over the pre-fields baseline,
<=2624bytes for the per-lane goal envelope (eight max records plus total/default/
revision/key overhead), <=320KiB for16x8 and <=1.25MiB for64x8 correlated frames.
These include goal icons, hue, Unicode/escaping and all previous fields. The
4MiB show ceiling is separate; no field dropping or budget increase is allowed.

## Source-backed checkpoint detail

The released `services/_shared/checkpoint_policy.py` is the single field definition for parsing, diagnostics, detail and CLI authoring-field display; it takes each field's limit, rules and requirement from the shared readable-fields contract `pentacle-chat-core/tests/fixtures/summary_prose_cases.json` (`fields`), which memory copies byte for byte. The unfenced summary labels are Status, Next action and Blockers. Structural validation diagnoses missing, duplicate, empty and overlength values, and the contract rules `placeholder`, `stage_lead` (Status only) and `plain` (`<field>_placeholder`, `status_stage_lead`, `<field>_not_plain`). A Progress label is no longer read. This is not semantic truth validation.

Existing `status_text`/`next_action_text` keep their raw values. `status_line`/`next_line` carry the whole label when it passes the contract, otherwise null. Paginated show alone adds `blocked_line`, optional policy-defined detail fields (`blockers_text`), `checkpoint_state` (`valid|invalid|unverifiable`), field-keyed `checkpoint_deficiencies` (`field,code,fix`), `checkpoint_revision`, `checkpoint_policy_revision`, `checkpoint_changed_at` and `checkpoint_first_observed_at`. Diagnostics contain at most eight fixed actionable entries, identifiers at most 64 ASCII bytes and repair text at most 256 ASCII bytes. The checkpoint/source-policy digests are fixed SHA256; the policy digest includes the loaded contract bytes, so a contract-only change re-evaluates cached facts. Changed-at starts null and changes only after an observed authored checkpoint/lifecycle change. Scans, file touches, unrelated history/criteria/estimate edits, activity, restart and policy- or contract-only changes do not manufacture progress age. Unavailable source is unverifiable even when last-good text survives.

Spec `goal_text` is detail-only, normalized paragraph prose capped at 2000 code points, with `goal_text_truncated` and `goal_source` (`spec_id,revision`). A goal-filtered page adds one `projection.selected_goal` containing its summary/Goal prose (`summary_text`, `goal_text`, corresponding truncated flags and `source` canonical epic/revision), also capped at 2000 code points each. Goal previews carry no new prose. Detail-only `visibility_counts` on the lane and selected goal count distinct items over the full membership: unfinished, working, blocked, needs_answer and checkpoint_deficient. Unknown counts are null; `complete` discloses source/presence/questions availability. Counts never derive from capped seat/member arrays.

For clients without `work_lane_updates_v1`, inventory budgets are unchanged. The limits are at most 800 added bytes per member over the existing pre-fields baseline, 2624 bytes per lane goal envelope, 327680 bytes at 16x8 and 1310720 at 64x8. No new checkpoint/prose metadata appears in inventory. A detail member adds at most 49152 encoded JSON bytes and selected-goal additions at most 65536; actual paginated responses remain at most 4194304 bytes with at most 32 members. New detail fields appear once in top-level `members`; `projection.members` retains its legacy fields for the same page. Normalizers preserve optional/retired policy fields; no duplicate checkpoint object or lane/goal narrative is created.

For negotiated `work_lane_updates_v1` inventory, the correlated frame limits
are **447 KiB at 16×8** and **1778 KiB at 64×8**. The measured frames with
the narrower previews were 365730 and 1456098 bytes. Each budget includes
25% headroom rounded up to a whole KiB. The 4 MiB transport ceiling remains
separate. See [lane updates](#lane-updates-and-shared-seen-marks).

A NEW open assigned execution lead's `implementation_ready` assertion requires a valid current coherently read checkpoint in addition to existing verified-QA requirements. Invalid/unverifiable source returns `work_checkpoint_invalid`/`work_checkpoint_unverifiable` and field repairs before the readiness row is stored. Ordinary progress/error/recovery/QA reports remain usable. Accepted report replay retains its original policy/source snapshot and payload identity even after source deletion or policy change; new assertions use current policy. These checks certify the recorded snapshot, never shipment or arbitrary prose truth.

### Completion reports and Status

An assigned seat making an item-level done claim needs a valid Status with a
change since assignment or its preceding accepted item report. The daemon
stores the report, generation, source revision and freshness decision together.
An unchanged, missing or invalid line gets a repair command. Missing historical
proof or an unreadable source admits an ordinary report with its diagnostic.
Authenticated QA verdicts keep the owner's usual reflection obligation. A
verified Status publication less than 30 minutes old covers only its own
report. Later events each receive their own grace period.

A non-owner can submit `agent-orch report --status done --completion-kind seat_only
--result-file report.json` when another live seat attends or is assigned that
item. The parent receipt retains the witness generation. Only item reports can
advance the milestone or authorize source closure. Use
`sqlite3 -readonly "$store" < services/chat-stream-v2/tools/work_tracking_counts.sql`
to count distinct accepted helper reports per item and delivered tracking
notices by cause and delivery type.

### Lead provisioning and rollout

The authenticated current FD can use `agent-orch spawn --role lead --spec-id SPEC --provision-only [--lane-id LANE]` to create an ordinary promptless lead. The CLI sends neither task nor baseline input. The daemon verifies FD identity and role/input constraints again at commit. Explicit lane targeting resolves ambiguous membership. Then use existing `work-lane set-lead`, explicit `set-state --to active` (including blocked resolution), and ordinary admitted `send`. Binding alone never activates; a failed/spoofed provision delivers no task. Provisioning is control work; ordinary execution still follows existing commissioning rules.

## Derived lane progress

The daemon derives these facts from observations it already keeps; nothing is
authored. All are additive and optional for older clients. Times are UTC to the
second (`YYYY-MM-DDTHH:MM:SSZ`); null means unknown, never "now".

**Goal classes.** Each goal, including the default goal when it has members,
has one class. Deprecated members are excluded. The daemon checks these
conditions in order.

| Class | Condition |
| --- | --- |
| Done (`d`) | At least one counted member, all completed. |
| Working (`w`) | An unfinished member is working through a seat or external packet, before preview caps. |
| Moving (`m`) | A member is `in_progress` or `needs_qa`, with or without a lead, or an `analysis` member has an attending seat. When the session inventory is unavailable, `analysis` counts without a seat. |
| Blocked (`b`) | A member is blocked. |
| Queued (`q`) | Everything else, including goals with no members. |

Clients read these letters through chat-core `workLaneGoalClasses`.

**Lane record (inventory, list and show).** `goal_classes` has one letter per
record in `goals`, in order, then the default goal's letter or `-`.
`goal_counts` is `[moving, blocked, queued, done]` over every goal and the
default goal; working counts as moving. `progress_at` is the newest member
`progress_at` over the full membership. `state_at` is the newest stored lane
event whose next state differs from its prior state; a rename or membership
edit does not move it. `freshness_at` and `updated_at` keep their meaning. At
worst-case values the four keys add 158 bytes per lane; the goal envelope and
frame limits are unchanged by these four keys. See [Complete goal road](#complete-goal-road)
for the separate road and position bounds.

**Detail goals.** Show goal records and `default_goal` add `moving`, `blocked`
(member counts), `working` (class is working), `left_h` and `progress_at` over
full membership. `left_h` sums estimate medians over members that are not
completed, deprecated, missing or ambiguous and not estimate-exempt (the lane
`open_estimate_h` population), rounded to one decimal and capped at 99999.9; it
is null when that population is empty, any member has no estimate, or any is
not fresh. Inventory goal records and `default_goal` omit these detail-only facts. A
goal-filtered page's `selected_goal` adds `summary_line` (the epic `summary`
when it passes `goal_summary`) and `recent`. The goal filter is unchanged; the
default goal is its unplaced members in the unfiltered pages and has no
`summary_line` or `recent`.

**Member progress time.** The observation record keeps `progress_at`: the scan
time of the newest stage change, checked-criteria rise, or change of a valid
`status_line` to a different valid one under the same checkpoint policy
revision. Null-to-valid lines and policy- or contract-only re-parses set a
baseline. File touches, estimate edits, criteria rewording, goal moves and lane
state changes are not progress. Records written before this field are filled
once from stored `item_change` events showing a stage change or checked rise,
else null.

**Detail members.** Show members add `progress_at`, `summary_line` (spec.md
`summary` when it passes `spec_summary`), `estimate_first` (the first valid
`remaining_work_h` declaration as `p25,p75,median`), `unblocks` (up to four
`spec_id,title` of work currently in blocked whose summary.md `blocked_by` names
this spec, by spec id, repeated ids counted once, titles clipped like goal titles
to 120 JSON bytes) and `recent`. `blocked_by` is parsed but never sent.

**Progress trail.** `item_change` payload `prior`/`next` gain `status_line` and
`blocked_line`; `prior.status_line` is null when the policy revision changed.
`recent` lists at most six newest-first entries: `note` (`text`, a valid Status
line replaced by a different valid line), `checks` (`count`, the rise in passes,
and `waived`, the rise in waivers; without `waived` the entry is from an older
reading and `count` covers both), a new parser on an unchanged file adds none,
`done` (stage became completed) and `blocked` (`text`, the `blocked_line` then,
or null). Every entry has `at`, `spec_id` and `kind`. It appears on
`projection.recent` for the whole lane, on `selected_goal` for that goal's
current members and on each detail member. Events of specs no longer in the lane
or goal are skipped before the cap. The read walks at most the lane's 500 newest
`item_change` events (by `created_at`, then `event_id`, on
`idx_v2_work_lane_events_trail`). Events written before this change yield only
`checks`, `done` and `blocked` entries with null text.

Rollback is a revert: the previous daemon ignores the observation `progress_at`
and the added payload keys, and the added index is unused.

## Parked lanes

A parked lane is still `state: "paused"`. Its inventory, list and show projection
adds `parked: {at, reason}`; other lanes omit the key. `at` is the park time in
UTC to the second, while `state_at` remains the time the lane entered its state.
The stored show row also includes nullable `parked_at` and `parked_reason`.

`agent-orch work-lane set-state <lane> --to paused --parked --reason "Later season"`
parks an active, blocked, done or ordinary paused lane. The trimmed reason must
contain 1–160 characters, without control characters. No next action is needed.
The command retains version, request replay and reopen membership checks. Parking twice refuses as an unchanged state.

Any accepted state change clears the park record. A plain pause (including
`parked: false`) unparks and requires the usual reason and next action. Other
operations preserve the record. Paused ordering, hue, counts, membership and
transition publications stay unchanged. Parked lanes suppress estimate-missing
episodes; the next reconcile clears any existing episode. The web label and CLI
list/show identify them as PARKED; older clients continue to display PAUSED.

## Complete goal road

Lane inventory, list and show projections include `goal_road`: one `d/w/m/b/q`
letter per named goal in the full list order (unparked first, then rank and goal ID).
Each sent goal has
`pos`, its zero-based index in that road. The road length equals `goals_total`;
zero goals produces `""`. The default goal contributes no road letter. Above
64 named goals, both `goal_road` and every `pos` are omitted. The existing eight
record selection and `goal_classes`/`goal_counts` shapes remain unchanged.

Road letters, detail and counts use the [goal class rules](#derived-lane-progress).
Working counts toward the combined working-or-moving total.

The goal envelope limit is 2624 bytes to include eight `pos` fields and the
nine-character icon key. The 64-letter road adds at most 79 bytes. Frame limits
remain 327680 bytes at 16 lanes and 1310720 at 64 lanes, including parked reasons.
The shared core accepts road alignment only when the length matches the total,
letters are valid, and every raw goal has a distinct integer position inside
the road. Otherwise it keeps the lane/goals with a null road and no positions.
`workLaneGoalRoad` decodes a valid road to named classes for clients.

## Lane icon selection

Every lane with a work state carries a symbol: a key of
`pentacle-chat-core/lane_icons.json`, the one table that defines keys, drawings,
groups and keywords. `services/_shared/lane_icons.py` owns matching and refusal.
Goals may omit an icon or set it to null.

- `agent-orch work-lane icons [--match <words>] [--json]` lists the table, or the
  keys whose key or keywords match a whole word. It reads the file, not the daemon.
- Every `work_lane.adopt` entry needs a valid `icon`, for a new lane and for a
  promoted routing row. `adopt --preview` adds `suggested_icon` to help the choice.
  A routing-only row has no symbol until it is adopted.
- `work-lane set-text <lane> --icon <key>` changes it, alone or with `--title` or
  `--summary`. A null icon is refused, and so is any `set_text` that would leave the
  lane without a valid symbol.

A refusal has `error_code`, `error` (one sentence that names the title being written
and close matches) and `suggestions` (at most five keys). Lanes use
`work_lane_icon_required` for a null, missing or blank value and
`work_lane_icon_invalid` for any other value that is not a key. Projects use
`work_project_icon_invalid` for both. The CLI prints the reply as JSON, with exit code 1.
For these three codes and `work_project_needs_two_lanes`, and for no other refusal, it
also prints the sentence on stderr.

At every start the daemon gives each lane that has a work state but no valid symbol,
closed lanes included, the best whole-word title match, or `flag`. Only the column
changes: no version, event or timestamp. There is no one-time marker, so a lane
written without a symbol by an older service is repaired at the next start.
Reading returns the stored key and never guesses from the title.

A detail member's `latest_event` is its latest attributed done report (`review_passed`,
`review_failed`, or `reported_done`), or null. `status_behind` is true when a fresh,
unfinished item has a passing review or done report at least 30 minutes old and newer
than its last observed progress. An unavailable index cannot establish this flag. The
`lane_status_behind` episode reports up to three items captured at its opening.

Before rolling back to a release without this episode kind, run against the daemon
SQLite database before starting the older release:

```sql
UPDATE v2_work_lane_episodes SET cleared_at=COALESCE(cleared_at, datetime('now')),
  emitted_ref=COALESCE(emitted_ref, 'rollback') WHERE kind='status_behind';
```

## External packet work

Inventory, list and show add optional lane `external`:

```json
{"label":"Dot","working":1,"queued":0,"review":1,"verified_at":"2026-11-15T17:08:01Z"}
```

Counts cover current packets on effective lane members, not distinct items.
`verified_at` is their latest evidence timestamp, UTC to the second. No current
packets means no key. A done lane receives the key when the call projects that
lane; inventory still excludes done lanes.

Show with members adds optional member `external`, a list of at most four
`{label, ref, state, verified_at}` records, ordered working, review, queued.
`ref` is the packet tag. Inventory member previews omit it.

Current means enabled-watch open packets excluding indexed completed/deprecated
items, with no age expiry. Working packets contribute to the same distinct-item
working set as seats, including goal classes, lead working presence and
lane/selected-goal working counts. A seat and packet on one item count once.
Queued and review packets count as presence for automatic pause. A working packet can resume a paused lane. Older clients may ignore these optional facts.

Manual pause checks cover all effective members before the inventory preview cap. A current-generation seat that is working (including provider-reported background work) or an external working packet refuses an ordinary pause with the affected spec IDs and packet references (`work_lane_pause_working`). A known idle or disconnected seat, a waiting question, and queued/review packets alone permit a pause. If membership, presence, or external-work inputs cannot be verified, the pause is side-effect free and retryable (`work_lane_pause_activity_unavailable`), and automatic resume defers. Idle capture freshness follows the configured bounded presence rotation and list timeout, not a single sweep. Stale or different-generation captures and stale member placement defer the ordinary pause check. Work that starts after a committed pause is picked up by the next ordinary reconciliation. Parking and closing also check outstanding executable claims and queued packets.

Open, unparked lanes carry `activity`: `working`, `waiting_on_dot`, `waiting_on_you`, `blocked`, or `idle`, in that precedence order. It is null when session or question inputs are unavailable; done and parked lanes omit it.

<a id="item-tracking-notices"></a>

### Hourly item notices

Per-item tracking is on by default. Set `PENTACLE_ITEM_TRACKING_RELEASE=0`
to disable item notices and reminders for goals with only deprecated items.
The service honors existing settings on upgrade. Notices reach the current
front desk after the condition qualifies.
An unchanged cause repeats from its last delivered notice at
`WORK_ALERT_REPEAT_S` (default 3,600 seconds).

| Cause | Condition | Repair |
| --- | --- | --- |
| `unattended` | A fresh `in_progress` item has no qualifying lead, and no live current lead of an open thread has it as its assignment. | Assign a lead or move the item to its real status. |
| `seats_on_stopped_item` | A fresh item outside `analysis` and `in_progress` has at least one seat. | Close or detach the seats, or move the item to a working status if work is starting. |
| `no_progress` | A working-status item has a seat, or an unfinished member of an open lane has a nonterminal packet, and its progress clock exceeds `WORK_LANE_STALE_H` (default 24 hours). | Update the item's Status with progress or move it to its real status. |

The progress clock uses `progress_at`, then `checkpoint_first_observed_at` if
there is no recorded progress. Unattended and stopped-item notices wait for
`WORK_ALERT_GRACE_S` (default 600 seconds), independently for each cause.
The existing `owed` and `status_behind` conditions still apply. Notices coalesce
by item, recheck before delivery and clear on fresh evidence. Item and seat
checks also cover items outside open lanes.

A fresh blocked item with no open question starts a `blocked_idle` cause when
its progress clock is older than `WORK_LANE_STALE_H` (24 hours by default).
The clock uses the first observed checkpoint until progress is recorded.
The rule applies across the board, including items outside lanes and items
with seats. A parked lane, goal or item Tracking declaration has no effect.
A Status-line update, an increase in checked criteria, a move out of blocked
or an open question for the item clears this cause. An unknown question set,
unavailable index, stale observation or unknown clock holds the cause. The
daemon checks the question snapshot kept by its last pass before delivery and omits an
unverified blocked cause from any notice it rebuilds for another verified cause.

Missed intervals coalesce. Retries retain the original tell ID, and possible
input stays bound to its original generation for delivery proof.

### Expected waits

An expected wait is a scheduled observation on a blocked item, such as a
30-day comparison. It reuses the item's `v2_work_item_deferrals` row with the
nullable columns `wait_kind='expected'`, `registered_at`, `blocked_by_open`,
`ended_at` and `ended_reason`. Rows without `wait_kind` stay ordinary reminder
deferrals with their 14-day cap; nothing infers a wait from prose or migrates
old rows. `work_expected_waits.py` holds the one validity verdict that item
tracking, the lane projection, fleet checks, the brief and the CLI read.

Register with `agent-orch work defer <spec> --until <time> --reason <text>
--expected-wait`. The operator, the bound desk or the item's bound lane lead may
register. The item must be a fresh blocked observation with a nonempty Next
action (the next check) and a recipient: its lane lead, or the desk. The time
must carry an offset and fall within 60 days. Plain `defer` refuses to replace
an expected wait (`work_deferral_expected_wait`). `--renew` replaces it after
the registrant reviews the evidence and records the new reason and date in
Tracking. Once the time has passed, renewal is refused
(`work_deferral_review_pending`) until the due review for that exact occurrence
has a delivered notice, and the original row stays unchanged. `--clear` and a
move out of blocked delete the row as before, so a reopened item never
resurrects an old wait. A failed registration leaves the item Blocked and the
CLI prints the retry command.

While valid, the wait holds `blocked_idle` like a reminder and needs no seat.
At the due time the existing cause returns the item to its lane lead, or the
desk, with the reason and the renew command, then repeats as any unresolved
reminder. An early end keeps the row, sets `ended_at`, `ended_reason` and moves
`until_at` to the end time, so the same path returns the item at once:

| Early end | Written by |
| --- | --- |
| An accepted `error` or `aborted` report scoped to the item (exclusive attribution or one qualified spec), created after registration | Report ingest |
| An open operator question for the item | Item tracking pass |
| A `blocked_by` item open at registration is now completed or deprecated | Item tracking pass |
| The Next action is empty | Item tracking pass |

An unavailable index or stale observation never ends or validates a wait, and a
wait on an item that is not blocked holds nothing: tracking, fleet checks and the
brief defer or count it only while the shared verdict reads `waiting`.

The lane projection derives each member's `expected_wait` (`state` is
`waiting`, `due`, `ended`, `question` or `unverified`; `until` and
`registered_at` are whole-second UTC with `Z`). Only `waiting` counts. While a
lane has a valid wait the projection adds parallel fields and leaves every
existing field raw: a goal `wait` (`items`, `next_check`) and detail `waiting`
count, `view_pos`, `goal_view_classes` and `goal_view_road` with the letter `x`
for a goal whose unfinished members all wait, five `goal_view_counts` (moving,
blocked, queued, done, waiting), a lane `waiting` object (`items`, `next_check`,
and `activity`: `waiting` when every unfinished member waits and nothing else
blocks the lane, the ordinary activity for mixed work, otherwise the raw one)
and `visibility_counts.waiting`. Clients read a blocked lane whose `waiting`
activity is not `blocked` as waiting until its next check. A valid wait is never a blocker in
the view class; a mixed goal keeps its place and shows its breakdown. View
order keeps active goals in operator order, then all-waiting goals by earliest
review, rank and ID, then finished and parked goals; `view_pos` and
`goal_view_road` cover every goal, past the 64-goal cap of the raw road. Preview
selection keeps actionable goals, then all-waiting goals by earliest review,
then finished goals, and counts full membership before the cap. The wait states
are detail-revision inputs, so inventory and detail read at one instant share a
revision and an expiry changes it.
Older readers keep `goal_classes`, `goal_road`, four `goal_counts`, `activity`
and the raw blocked counts. A member's `shipped` fact passes through unchanged
when the release item supplies it. The brief adds the expected-wait count, the
next check, the waits returned for review and those it cannot verify.

Rollback: an older daemon reads expected rows as ordinary deferrals, so a due
date stays actionable at its time. Restore older clients first, keep the rows,
and keep the legacy blocked fields until every accepted review has a reader.

For diagnosis, read `tools/work_tracking_counts.sql` on a read-only connection
to the daemon store. Each alert row counts distinct delivered notice IDs in
one condition, event, role, gate outcome and delivery-type group. Use
`initial` for new occurrences, `changed` for updates and `repeat` for reminders.
An item with several causes contributes to several groups. The query also
returns the independent seat-only report metric. Missing event-time proof
appears as `legacy/unknown`.

For rollback on the candidate, turn off the release setting and restart through
the release owner. This holds pending tracking notices at claim. Before restoring
an older generic queue consumer, stop its predecessor, save the store preimage
and dispose of pending tracking rows in the stopped store. Terminalize only
proven-unsent rows. Settle any possible input through its original tell proof
before switching consumers. Retain the activation cursor, incident rows,
report history and outbound receipts for recovery. A fixture may inject a shorter Store interval
for its own sweep.

### Publisher seat check

The optional work-report reader exposes `work seats` backed by
`work.item.seats` for memory publishers. The read returns the seats on one item
and indicates when the inventory is unknown. The publisher refuses a move from
a working status to a stopped status when a seat other than the requesting seat
remains. Close or detach the other seats and retry the same request. The moving
lead then closes, or detaches from the item if it has continuing work. An
unavailable check is recorded in the receipt and the hourly notices cover any
remaining seats.

## Lane slices

A slice groups named goals in one lane. It has a stable opaque ID, a lane ID
and a name. A direct goal has no slice link. Only goals can join a slice.
Work items keep their existing source assignments. Use one short subject per
name, such as Chat or Stabilization. A name may contain 1–120 characters
after trimming. Line breaks, controls and format characters are invalid.
Names must be unique within a lane after trimming and Unicode case folding.

### Read and edit

Use the normal lane reader credentials. Set
`PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID` or pass `--composite-stream-id`.
Read the version and goal IDs from the lane before editing. Only the bound
front desk can edit slices on an open lane, including a paused or parked lane.
For example, with `LANE` set to its ID and `GOAL` set to a goal ID in that lane,
the following sequence starts at version 7. Substitute the current version
at each step and use a fresh request ID for each new edit.

```sh
agent-orch work-lane slices "$LANE"
agent-orch work-lane slices "$LANE" --json
agent-orch work-lane slice-create "$LANE" Chat --expected-version 7 --request-id group-1
# Set SLICE to event.payload.slice_id from the creation receipt.
agent-orch work-lane set-slice "$LANE" "$GOAL" --slice-id "$SLICE" --expected-version 8 --request-id group-2
agent-orch work-lane slice-rename "$LANE" "$SLICE" Messages --expected-version 9 --request-id group-3
agent-orch work-lane set-slice "$LANE" "$GOAL" --clear --expected-version 10 --request-id group-4
agent-orch work-lane slice-remove "$LANE" "$SLICE" --expected-version 11 --request-id group-5
agent-orch work-lane slices "$LANE" --json
```

Setting another slice transfers the goal in one edit. Rename preserves the ID.
Removing a populated slice makes all its goals direct in one transaction.
Reusing the name creates a new empty slice. Each edit increments the lane version
and records a receipt without changing progress, freshness, status or work history.
On a lost reply, retry the identical command from the same front desk generation.
A replay returns the original event and current lane. Changed reuse fails with
`work_lane_idempotency_conflict`. On `assistant_lane_version_conflict`, read
the lane again before choosing a new request ID and version.

The CLI uses one fresh `work_lanes.show` with `with_slices: true`. This full
detail request takes no delta, event or member cursor or goal filter. It adds
`slices` (records with `slice_id`, `lane_id`, `name`) and `slice_links` (goal
ID to slice ID) to the ordinary response. Member paging and the eight-goal
inventory preview do not limit this read. Grouped CLI JSON has `lane_id`,
`version`, `direct` and `slices`. Each slice includes its `goals`, possibly empty.
Slices come in the order they were created; a renamed slice keeps its place. Goals retain full detail order and fields including
parking and waits. Older daemons lack the extension. Use `work-lane show` for
ordinary detail until both components are upgraded.

Edits use `assistant.operation` with operation `work_lane.slice`, the lane ID,
expected lane version, request ID and no dispatch. Payloads use `action` with
one of `create` (name), `rename` (slice_id and name), `remove` (slice_id) or
`set` (goal_id and slice_id, null to clear). The writer checks the full goal
index at commit. Ambiguous, missing, stale or foreign goals cannot be assigned.
A transient source failure preserves existing links. A confirmed departure
or deletion removes the link even if the goal later returns. Completing work
leaves its charter and grouping intact.

### Upgrade and rollback

Upgrade the daemon before the CLI. Startup adds slice, link and receipt tables
and index write guards. Existing lanes start with every goal direct. No source
edits or data import are required. Verify ordinary detail and grouped reads.

For a planned downgrade, stop writers, take a consistent database backup and
keep both binaries. With `DB` pointing to the existing stopped database,
mark retained links unverified before switching to the previous daemon and CLI.

```sh
sqlite3 -bail "$DB" 'BEGIN IMMEDIATE; UPDATE v2_work_slice_links SET verified=0; COMMIT;'
sqlite3 -readonly "$DB" 'SELECT count(*) FROM v2_work_slice_links WHERE verified=1;'
```

Verify a zero count. Leave the additive tables and triggers in place.
An older writer updating the index also invalidates retained links, even if
the final snapshot looks identical. After re-upgrade those goals appear direct.
A scan or restart cannot restore the links. Review the previous assignments
with the read-only query below, check current placement with `work-lane slices`,
then issue a fresh `set-slice` with the current version for each confirmed
assignment. Use `--clear` to discard a retained assignment.

```sh
sqlite3 -readonly "$DB" 'SELECT lane_id,goal_id,slice_id FROM v2_work_slice_links WHERE verified=0;'
```

## Projects

Projects are optional, versioned records owned by an assistant. Each has a stable
`project_id`, a title, a required lane-palette icon and an ordered list of up to
64 first-class lanes. A lane belongs to at most one non-removed project. Removed
projects retain their row and event history; their lanes become available again.
Project writes do not alter lane rows or events. The two project tables are the
source of truth; each lane snapshot and show read derives its project references
and the frame from them, so no derived store needs a rebuild.

The front desk sends `work_project.create`, `work_project.set_text`,
`work_project.set_lanes` and `work_project.remove` through `assistant.operation`.
Existing-project writes carry `project_id` and `expected_project_version`;
all writes carry a request id. A matching replay returns the original event and
current row. A conflicting reuse is `work_project_idempotency_conflict`.
Other refusals include `work_project_operation_invalid`,
`work_project_actor_unverified`, `work_project_not_found`,
`work_project_version_conflict`, `work_project_payload_invalid`,
`work_project_title_invalid`, `work_project_title_conflict`,
`work_project_icon_invalid`, `work_project_lane_not_found`,
`work_project_needs_two_lanes` and `work_project_lane_conflict` (the message identifies the other project).

`work_projects.list` pages full records by creation time and id, including
removed rows when requested. `work_projects.show` returns the full row and the
newest 100 events with a total count. The encoded project row and events stay
below the daemon reply ceiling; the echoed read request id is outside that claim.
A project needs at least two lanes that are not finished. A parked lane counts; a
finished one does not. `create` and `set_lanes` refuse fewer with
`work_project_needs_two_lanes`; use `remove` to end a project. Closing a lane is never
refused because of its project. A project that drops below two is hidden: it leaves the
inventory, and its lanes carry no `project_id` in the inventory, the lane list and lane
show, so they stand alone. The count is taken over all its lanes before the frame cap.
Its row does not change, and reopening the lane shows it again. `work_projects.list` and
`show` add `open_lanes`, the number of its lanes that are not finished, and the CLI list
marks such a row `(hidden: fewer than two unfinished lanes)`. A hidden project still owns
its lanes and its title: putting one of its lanes into another project is refused with
`work_project_lane_conflict` until the hidden project is removed.

The inventory frame carries `projects` for projects with lanes in that frame,
with only in-frame lane ids in stored order; each member lane carries
`project_id`. Hidden and entirely off-frame projects remain available in list.
