# Work lanes wire contract (v1)

Fixture: `pentacle-chat-core/tests/fixtures/work-lanes-inventory.json` (`schema: work_lanes_inventory_v2`). The daemon projection test and both chat-core TypeScript suites assert against that file; it is the contract.

Assigned-lead close guards, owed dispositions and `work owed` use the existing
index and digest paths; see [Lead disposition and close](lead-dispositions.md).

## Capability

Clients send `capabilities.work_lanes_v1: true` in `hello`. Only such non-scoped clients receive lane data. Scoped clients never do.

## Inventory

- Push frame `{"type":"work_lanes.inventory","lanes":[…],"counts":{"open","active","paused","blocked"},"truncated":bool,"generated_at"}`. It is signature-deduped and re-sent on any lane write and on every session-inventory recompute.
- The `hello` and `list_sessions` replies carry the same frame object as `work_lanes`.
- `lanes[]` is in server order: `blocked`, then `active`, then `paused`; within a group by `updated_at` desc, then `lane_id`. Clients must not reorder it.
- `lanes[]` never contains `done` lanes. It holds at most 64 lanes and sets `truncated:true` when more exist.
- The header count is `counts.open` (active + paused + blocked). Never derive it from sessions.
- `state` is the presented state. Unexpected owner loss is a fault, not a pause. A stored `active` lane whose bound lead no longer qualifies and has neither a work seat nor external work presents `state:"active"` with `state_reason:"lead_lost"` and `lead.qualifies:false`. So does a legacy row the former reconciler stored as `paused`/`lead_lost` while its lead still does not qualify and no work is in hand. Both count as active. See [Owner loss](#owner-loss-lead_lost-fault).
- `lead` is null or `{stream_id, generation, qualifies, status, visibility, presence{online,working,capture_liveness,last_activity}, status_card{goal,active_step,update,eta_at,eta_set_at,updated_at}, eta_stale}`. When `eta_stale` is true, render "ETA stale" instead of `late Xm`.
- `visible_chat` is `{stream_id, generation|null, kind: composite|session, available: open|history|unavailable}`.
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

Each update is a composite `chat.event` with `publish_kind:"lane_update"` and `message_id:"publication:"+update_id`, where `update_id = "lane-update:<lane_id>:<source_id>"`. `text` is the summary, so older clients render it as prose.

`raw.lane_update` is `{update_id, lane_id, kind, summary, source{type, id, grouped_ids?}, state, prior_state, owner_kind, title, ts}`, where:

- `kind` is one of `major_decision`, `lane_started`, `lane_completed`, `lane_blocked`, `lane_unblocked`, `milestone`.
- `source.type` is one of `transition`, `decision`, `milestone`, `adoption`.

Updates arrive both live (as a `chat.event` broadcast) and through history (`request_stream_events` on the composite). Deduplicate by `message_id`.

## Daemon model (for operators of the store)

- Lanes are rows of `v2_assistant_composite_lanes` with `work_state` set. All product columns are nullable, so routing-only lanes are unchanged. Product and routing operations share `version`.
- `v2_work_lane_events` is the audit and update linkage. `event_id` is the request id and `UNIQUE(lane_id, source_id)` deduplicates updates. The partial UNIQUE index on `consumed_question_id` makes each operator confirmation single-use.
- Each `assistant.operation` with `operation: work_lane.<adopt|set_state|set_lead|set_chat|set_text|set_owner|update>` and `dispatch_id: "none"` writes the lane row, the event row and the `lane_update` publication in one `BEGIN IMMEDIATE` transaction. Only the current direct-primary binding (stream + generation) may submit one; other actors get `work_lane_actor_unverified`.
- An active lane requires an exact generation-bound live dedicated `lead` or `nexus`, a work seat, or current external work. Adopting an active lane still requires a qualifying lead. Hidden leads qualify for either management owner kind. Closed, offline/presumed-dead, stale-generation, protected, composite and current authenticated assistant backends do not qualify. `owner_kind: fd` grants management, never execution ownership. Visible-chat eligibility remains separate and unchanged.
- Error codes keep their wire names. `work_lane_visible_lead_required` means `set_state active` (or an `active` adopt) found no qualifying lead, work seat or external work; active adoption still requires a qualifying lead. `work_lane_lead_ineligible` means that seat cannot lead this lane.

A paused, unparked lane resumes on refresh with reason `work_started` when the daemon verifies that an assigned seat or external packet is working. See the [execution checks for pause and resume](#external-packet-work). A live assigned work seat or current external packet still suppresses lead-lost and permits explicit activation. A parked lane stays parked.

The existing display-only `lead.presence.working` ORs actual working/background activity across every effectively assigned member seat, before member/seat/page caps, plus the bound lead's existing busy descendants. Lead identity, generation, qualification, status, online and card still describe the bound lead. Historical bindings remain available for fault display. Terminal/unresolved residual execution remains observable and grants no new execution. Existing client paused/blocked/done/needs-you motion gates remain; when all question-bearing members are beyond the eight-row preview, its final row is replaced with one such member.

Lane state and lead presence do not gate spawn, send, close or assignment
changes. New front desk work commissions require lane membership at admission,
as described below; a done lane still satisfies that membership check.
Accepted idempotent replays retain their existing outcome without new execution.
Authentication, routing integrity, receipts, readiness and advisor judgments remain.

Pause, block and DONE no longer drain assigned seats or pending deliveries first.
Pause/block still require `reason` and `next_action`; block requires `blocker`,
and resuming a blocked lane requires `resolution`. Explicit activation/adoption
still requires a qualifying lead for the display binding. Departing a seat does
not rewrite that historical binding. Member replacement retains its explicit
in-use reason and source-epic checks, but does not stop work.

- Lead loss: a coalesced refresh runs on every session-inventory recompute and every 60 s. Passes start at least `WORK_LANES_REFRESH_MIN_S` apart (default 2 seconds; `0` disables the spacing). The first refresh after a quiet interval runs at once; a request during the wait is served by the next pass, which reads current state. A pushed `work_lanes.inventory` frame therefore lags a change by at most the interval plus one pass while a pass is shorter than the interval (in general, the larger of the two plus one pass). Direct reads are not delayed. A refresh resumes an unparked paused lane only on confirmed execution, incrementing its version once; lead loss never posts an update; it opens the `lead_lost` episode below. A handoff moves the lead (and a visible chat that pointed at the predecessor) to the successor before the predecessor closes, with one `lead_handoff` event and no state change.
- Recovery of a lost binding is explicit; see [Owner loss](#owner-loss-lead_lost-fault). No migration silently rewrites legacy ownership/state.
- The verified, generation-bound FD may change an operator-owned lane’s state (including `done`) or re-own it to `fd` without a confirmation, using a non-empty `reason` (up to 280 characters). The existing mutation event carries `payload.override = {schema: WorkLaneOverrideV1, actor_stream_id, actor_generation, action, from, to, reason}`; no confirmation is consumed. This grants no authority to another actor and leaves adoption/lead eligibility unchanged.
- Routing `lane.close` and routing `lane.decision` with `transition=cancel` on operator lanes still need a confirmation. A supplied confirmation on a product mutation also retains all checks. The confirmation is the id of a question that:
  - was asked with `agent-orch work-lane request-confirmation <lane> --action <set_state:done|set_owner:fd|lane.close|lane.decision:cancel>`, which stores `context = {schema: WorkLaneConfirmationV1, lane_id, action}`;
  - was produced by the FD seat;
  - was answered `Confirm` by a direct operator (an agent-relayed answer does not count); accompanying text is recorded as a comment and does not change the selected decision;
  - is `answered` or `consumed` by answer-notice delivery;
  - has not been used for a lane mutation before (the lane event store consumes it separately, once).

## Front desk spawn rule

A new token-authenticated commission from the current direct-primary front desk
(stream and generation) must explicitly name its own work item with `--spec-id`.
At admission, effective membership in any active, paused, blocked or done lane qualifies. The direct spawn path returns `work_assignment_required` for a
missing explicit assignment, or `work_lane_membership_required` for no lane.
The held advisor path reports these as `spawn_preflight_failed` corrections on
`spec_id`, without creating a ruling. Only an unavailable work index skips the
membership check, with one log line naming the item; stale or errored available
observations remain authoritative. Spec resolution/readability still applies.

For a prompted execution commission on fresh ready or in-progress work, a sole
roleless seat receives `work_owner_required` before the advisor ruling or spawn
reservation. Resubmit the commission with `--role lead --spec-id ITEM`. Use
the same role on the single execution seat for a small item. A helper can serve
an item with a live implementation owner. Uncertain ownership admits with a
recorded cause. The original admission decision carries through held release.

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

Before creating or adopting a lane, follow [Lane organization](../../../docs/web_work_lanes.md#lane-organization).

`set-state` and `set-owner` accept `--reason`; the daemon requires a non-empty value when the bound FD overrides operator ownership without `--confirmation-question-id`. Explicit confirmation remains supported.

`agent-orch work-lane list [--include-done] [--json]`, `show <lane_id> [--json]`, `adopt --preview | --apply <json-file>`, `lane-id --adoption-key <key>`, and the FD-only commands `set-state | set-lead | set-chat | set-text | set-owner | update <lane_id> --expected-version N --request-id <stable id>`, plus `request-confirmation`. Retry with the same `--request-id`: a replay returns `duplicate:true` and has no second effect. `adopt --apply` uses `request_id = "adopt:" + adoption_key`, and each entry must carry an explicit `owner_kind`. `owner_kind: fd` needs FD lineage evidence; when lineage is unclear, adopt the lane as `operator`. Preview keys are `stream:<stream_id>` for open seats and `request:<request_message_id>:<lane_id>` for routing lanes (one operator request may admit several lanes, so the lane id keeps each key unique). Preview titles are derived within the 120-char bound: the whole subject when it fits, else its first sentence, else a word-boundary cut with an ellipsis; the full subject stays in `summary`.

## Nonempty lanes: goal-required creation, automatic completion and reopening

**A lane is open only while it has unfinished work.** Unfinished work means an open item (a member, under a goal or unplaced, that is neither completed nor deprecated) or an empty goal (a goal with no counted item). The daemon acts on this rule only when it is certain: the work index is available, every goal record scoped to the lane is fresh and every member observation is fresh. Uncertain data changes nothing in either direction.

**Creation.** `work_lane.adopt` requires a payload key `goals`: a list of 1–16 distinct epic ids. This applies to both adopt shapes (a new lane and a promoted routing row). The daemon accepts only when, for every named epic, the work index holds a valid, unique charter observation whose `lane_id` equals the id of the lane this adoption creates or promotes, and the index is available; it then marks those charters accepted in the same transaction, so `show` straight after a successful adopt returns `goals_total` equal to the number of named goals. Refusals write nothing: `work_lane_goal_required` when `goals` is missing or empty; `work_lane_payload_invalid` for a wrong shape; `work_lane_goal_unresolved` naming the first epic that is not observed, not valid, names another lane, or when the index is unavailable.

The lane id the charter must name depends on the shape. For a promotion it is the existing routing row's `lane_id` (the promotion selector, unchanged). For a new lane it is derived from the adoption key by one shared function; `agent-orch work-lane lane-id --adoption-key <key>` prints it without writing, and each new-lane preview candidate shows it under the display-only key `new_lane_id`. `adopt --apply` passes `goals` through and drops `new_lane_id`; a new-lane entry still carries no `lane_id`. The front desk's procedure: read the lane id, publish the goal charter naming that `lane_id`, then adopt naming the charter in `goals`. Adopt refuses with `work_lane_goal_unresolved` until the daemon has observed the charter; retry the same request.

**Automatic completion.** In every refresh, after the work index is reconciled and before the inventory frame is built, the daemon completes each open lane (in any open state, including parked) that certainly has no unfinished work. The transition has the same stored effects as `set-state --to done`, but the actor is `daemon:reconciler`, `work_state_reason` is `goals_done`, the event payload is `{"to":"done","auto":"goals_done","goals":[<epic ids>]}`, and no `lane_update` is published. The same refresh opens one `completed` episode, so the front desk still gets the `lane_completed` alert once per completion (now meaning "completed", not "ready to close"). No confirmation is asked, on operator-owned lanes too. Reopening by hand from `done` refuses with `work_lane_goal_required` unless the lane certainly has unfinished work, and `work_lane_goal_unresolved` when that is uncertain.

**Manual closure.** After authority, confirmation and version checks, a manual `set-state --to done` requires the same certain, finished goals and members as automatic completion. This includes members beyond the preview and empty goals. The close transaction writes the settled marker, the manual event with the actor and outcome, and the ordinary publication. A confirmed close keeps its consumed question ID. A front desk override keeps its reason and actor in the event. Routed `lane.close` and `lane.decision` cancel apply the content check on an adopted lane before changing its routing phase. Routing-only lanes continue through their existing checks.

The CLI returns `work_lane_close_unfinished` for fresh unfinished work and `work_lane_close_uncertain` for an unavailable index or unresolved observations. The response includes the lane version, affected member and goal counts, IDs, membership sources and observation quality. Read `agent-orch work-lane show <lane> --members --json` for the full membership. Its `lane.explicit_members` lists effective explicit entries in stored order, including across cursor pages. Each daemon page exposes the zero-based stored positions of its explicit entries in `explicit_member_positions`. Move continuing work to its visible destination and verify it has left the old lane’s effective membership. For a goal-derived member, publish the corrected spec/summary epic pair. To move a whole goal, publish its corrected charter. If the work belongs here, use `agent-orch work-lane set-state <lane> --to paused --parked --reason "<why>" --expected-version <version> --request-id <id>`.

For an explicit ID typo, compare the exact declared source ID, including hyphens and underscores. For example, if `spec_demo-mobile__duplicate_banners` is missing and the source declares `spec_demo_mobile__duplicate_banners`, replace that one entry in the full ordered list. Run `agent-orch work-lane set-members <lane> --expected-version <version> --request-id <stable-id>` with one `--member` per corrected explicit entry in stored order, followed by any remaining goal-derived members. Supply `--reason` if a live assignment is affected. During a read outage, retain the membership and retry after a fresh sweep. Verify the missing observation clears in full detail before retrying the close.

**Automatic reopening (option A).** A completed lane is **settled** when its `work_state_reason` is `goals_done`; automatic completion and a clean manual close both store it in the transition. A legacy lane closed by hand without that marker is settled at the first later refresh at which it certainly has no unfinished work (reason `goals_done`, one `{"to":"done","auto":"settled"}` event, no alert). A settled lane that certainly gains unfinished work moves from `done` to `paused` with reason `reopened` (event `{"to":"paused","auto":"work_added"}`, nothing published); a new empty goal, a new open item under a done goal, and an open unplaced item all count. The lane is never reopened as active or parked. A lane that is not settled (closed on purpose with work outstanding) is never reopened by the daemon. If the reopen membership check finds one of the lane's members in another open lane, the lane stays done and the daemon logs it. A lane with a Spec F `archived_at` mark is skipped by settling and reopening.

The release is additive: a `pending` key inside the existing work-index state and one new `work_state_reason` value (`goals_done`). A daemon rolled back to the prior release ignores both; lanes it completed stay done, lanes it reopened stay paused.

## File-derived work (increment 1)

The `work_lanes_v1` capability carries additive member facts; the shared golden
fixture has version 2. Existing keys, lane order, counts, authentication,
lead-loss rules and status cards keep their prior behavior. A paused lane with
no lead reads the same work facts as an active lane.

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
revision; the paging contract below applies to source-derived lanes of any size. Increment 1 omits `completion_pending`, `lead_reported_done` and
`stale`; these arrive together with their semantics and delivery in increment 2.
No completion is inferred from report prose.

### Membership and persistence

Use `work-lane set-members <lane> --member spec_demo__bridge [--member ...]
--expected-version N --request-id ID` for ordered full replacement. Only the
authenticated current FD binding can write it. IDs are canonical, unique
`spec_...` values; explicit and source-derived membership are uncapped. Source-derived
membership moves only through the spec/summary epic reference;
contradictory manual mutations fail with `work_lane_members_source_epic_required`. Empty membership requires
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

## Completion and stale facts (increment 2, M1)

Inventory, `hello`/`list_sessions`, list and `show --members` now add three keys
through the same lane-progress computation. Capability `work_lanes_v1`, fixture
version 2, existing fields, member caps, lane ordering and human CLI text are
unchanged. JSON list/show passes through the keys. The fixture retains its eight
existing `progress_v2` cells and appends `stale_observation_completed`,
`completion_pending` and `stale_lane`; older consumers can ignore the additions.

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
  and lead-loss reconciliation do not renew freshness. Paused, blocked, done and
  active lanes without a qualifying bound lead are not stale.

### Lane-owned episodes and async sink

The existing coalesced inventory drain evaluates episodes after index and
lead-loss reconciliation. Session-inventory emits, lane writes and the existing
periodic pass still call the synchronous, non-blocking `refresh()` method. No
new loop, wake cadence, transport engine or agent duty is introduced.

`v2_work_lane_episodes` is additive and stores each lane/kind episode with
`episode_id = <lane_id>:<completed|stale|estimate_missing>:<n>`, sequence starting at 1, `opened_at`,
`cleared_at`, `emitted_ref` and an immutable serialized opening fact. A unique
partial index permits at most one open episode per lane and kind. Episode and
correlation maintenance never changes the lane's lifecycle version or timestamps;
no event kinds or event CHECK constraints change.

For unchanged membership, completion true opens, null holds without opening or
clearing, and false clears. An actual committed membership replacement clears
the old completion episode silently in the same transaction as `set_members`,
even when the new set is true or unknown. The next drain opens sequence n+1 only
when the new set is true. Unchanged-request refusal and duplicate request replay
do not clear or emit. Evaluation re-reads members inside the serialized Store
transaction, so a captured old set cannot reopen an episode after replacement.

Leaving presented active or renewing freshness clears stale. Re-entering active
already beyond the threshold opens n+1 immediately. All clears are silent;
there is no recovered fact. Completion never sets the lane to done, and leadless
lanes participate in completion episodes.

`LaneEpisodeSink` is a one-method async protocol: `emit(fact)` returns a durable
reference or null when unavailable. The stored M1 fact carries the historical
producer label `daemon:work-lanes`; the real-core binding below consistently uses
`system:work-lanes`. Both are independent of the current front-desk generation.
The stable fact carries lane ID, kind, opening timestamp
and active condition; its code is `lane_completed` or `lane_stale`.

1. One Store transaction persists the opening and its exact fact with null ref
2. The drain awaits the sink outside every Store transaction, including when the
   sink itself uses the same writer
3. A separate guarded write latches a returned reference to that exact episode

A missing sink, null return, exception or uncertain outcome leaves the fact
pending. The next existing drain re-hands the identical identity and payload;
the sink must commit idempotently and return the same reference. There is no
timer, backoff or transport retry state in lane code. A clear or recurrence
during the await retains the original pending opening; its reference cannot be
attached to a newer episode. Restart and front-desk rebind therefore do not
create a second line in an idempotent sink.

M1 ships the computation, storage and sink interface, tested with a synthetic
async idempotent recording sink. In an M1-only installation the sink is absent
and openings remain pending. M2 binds these same persisted episodes to the real
digest-only alert family as described below.

### Increment-2 validation and rollback

`test_work_lane_episodes.py` covers tri-state predicates, membership precedence,
concurrent/replayed drains, restart, pending openings, commit-then-raise, crashes
on both sides of the sink handoff, same-writer deadlock, silent clears and
recurrence. `test_work_lane_completion.py` and the retained four Q3 cells cover
report correlation, atomic report/handoff, routing reopen and old-report replay.
The socket/CLI and shared v1 fixture tests verify additive wire compatibility.
All source acceptance uses synthetic observations and disposable SQLite.

Store initialization adds the nullable `lead_reported_done` lane column and
episode table/index idempotently. A source rollback to increment 1 may leave
these additive structures intact; it ignores them and does not emit episodes.
Do not drop the episode rows or restore an older whole database: stable IDs,
pending opening facts and latched references must survive re-upgrade. Retain an
owned DB preimage and source/configuration receipt before any fleet-authorized
deployment. Real inventory, CLI and digest readback after deployment remains
separate fleet acceptance.

### Shared digest binding (M2)

The daemon constructs `WorkLaneAlertSink` with its existing `Alerts(store)`
instance and supplies it to `WorkLanesInventory`. The adapter awaits
`alerts.error(ErrorFact(family="work_lane.v1", code="lane_completed" | "lane_stale" | "lane_estimate_missing",
episode_id=..., condition="active"), principal="system:work-lanes")` outside
every Store transaction. The returned notification ID is latched by the existing
guarded episode write. No core file, schema, episode ID or clear/recur rule changes.

The canonical core identity is family + `system:work-lanes` + episode ID for
both newly opened episodes and previously pending M1 openings. The adapter does
not rewrite historical `fact_json` or derive a producer from the current FD.
Retries therefore reach the same notification even after restart or rebind.

Inventory starts before alert-core setup during daemon boot. The adapter retains
the `Alerts` object, so a pre-setup call returns null and keeps its opening pending.
After `server.configure_error_alerts` attaches the real sink, main requests one
existing coalesced refresh. Subsequent retries use the existing periodic drain;
there is no additional timer, outbox or transport retry state.

The shared core alone owns delivery policy and proof: lane facts are digest-only,
use the neutral `Work update` line, and ignore error/voice mode switches. A clear
does not invoke the sink or send a recovered line. A recurrence has a new episode
ID and notification. A cleared pending opening still retains its delivery fact.
Completion settles only after the core verifies digest delivery; creation,
folding and the returned notification ID are not delivery proof.

`test_work_lane_alert_sink.py` exercises the actual main composition expression,
real `Alerts`/`ErrorAlerts`, notification storage, digest, outbox and proof path
with disposable SQLite and a synthetic external provider. It covers both codes
in off/record-only/on error modes, leadless completion, unavailable startup,
legacy M1 pending facts, FD rebind, full store/core restart, the post-commit
pre-latch crash gap, silent clear, recurrence and clear/recur during an awaited
sink return. The existing lane-family control suite is also retained unchanged.

Rollback of M2 to M1 removes only the real sink wiring; preserve episode rows,
references, notification records and outbox proof. Previously handed facts remain
owned by the shared core; null-ref openings wait for re-upgrade. Runtime activation
and real FD readback remain separate fleet deployment acceptance.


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
events, publications and confirmation consumption unchanged. The wire code is
exactly `work_lane_member_conflict`; the message names the conflicting lane.
Other errors retain their prior code/message mapping. Routing `lane.decision`
`reopen` changes phase only and never opens a done product lane.

Every adoption preview candidate adds `member_conflicts: [{spec_id,lane_id}]`,
ordered by lane ID then spec ID, or an empty array. Flags are recomputed after
any epic substitution, including an empty final list. They describe current
inventory, grant no apply authority and may become outdated: apply rechecks
atomically. CLI JSON retains the flags; `adopt --apply` strips this display-only
metadata, just as it strips provenance/evidence.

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

## Owner loss (`lead_lost` fault)

- The existing episode drain opens one `lead_lost` episode (`<lane_id>:lead_lost:<n>`) for a non-done lane in either of two states: stored `active` without a qualifying lead, or stored `paused` with reason `lead_lost` (legacy rows) while its lead does not qualify. An eligible live work seat or current external packet suppresses the fault.
- It is delivered through the same `work_lane.v1` sink with code `lane_lead_lost` as a direct FD alert, not in the Work update digest, because a lost lead needs repair before the lane looks idle. It also wakes the front desk past its routine-ingress hold: the notice queue marks it with an in-process wake token that no wire input can carry. The other work-lane kinds stay on the digest. The existing storm guard can still hold a repeat or a burst for the digest. Detection takes ≤ the 60 s pass plus one pass. The alert names the lost lead and generation and the repair commands.
- The same episode and notification survive a restart and an FD rebind. Delivery or acknowledgement never clears it.
- It clears only when one of these holds:
  - a qualifying dedicated non-FD lead is bound again (`set-lead` or handoff), or a work seat or current packet is present;
  - the lane is deliberately set `paused` after drain with non-empty `--reason` and `--next-action`;
  - the lane is set `blocked` after drain with reason, next action and blocker;
  - the lane is set `done` after drain with its outcome and existing closure checks.
- A faulted legacy stored `paused`/`lead_lost` lane may be restated `paused` with a reason; its stored reason becomes `fd`. Every other same-state request is still `work_lane_state_unchanged`.
- Lane code restarts nothing; it resumes an unparked paused lane with confirmed execution on refresh and leaves blocked and parked lanes unchanged. Restart goes through existing spawn idempotency after the FD verifies the prior execution is gone.
- `work-lane list/show` human text shows `LEAD LOST — repair: …`.
- Startup widens the episode kind CHECK in place, keyed on `'lead_lost'`, preserving every row. A rollback keeps the widened CHECK, episode rows and the `lane_lead_lost` adapter vocabulary. The supported rollback artifact removes only `lead_lost` from the reconciliation tuple: no new episode opens, pending ones still deliver, and nothing stores a pause. Do not run an older binary, which would retry pending `lead_lost` deliveries it cannot map.

## Work assignment and checkpoints

- **Assignment.** Sessions carry a nullable `assigned_spec_id`: the seat's one work assignment. Spec tags keep their authority meaning (QA, schedules) and are never stripped.
  - The *effective* assignment is the persisted value. An explicit unassignment (stored as an empty value) is none. For a legacy row (NULL) with a single spec it is that spec; a multi-spec legacy row has none.
  - New commissions persist the assignment they resolved. Handoff, resume and host transfer carry it.
  - Store startup backfills open single-spec rows idempotently.
- **New commissions.** A spawn from a token-verified agent stream that is not a handoff, resume, daemon fire or ruled release is a new commission. Seat operator elevation does not exempt it. Message text is never inspected.
  - It resolves its assignment from the first `--spec-id`, else from the source seat's effective assignment. Otherwise it is refused with `work_assignment_required`.
  - Lane membership and state are not execution permission.
  - An admitted idempotent retry replays.
  - Operator-authenticated callers without a seat token are exempt, as are anonymous loopback spawns (a known local bypass), daemon fires, host transfer and recovery.
  - `schedule.insert` checks a non-handoff seat schedule at insert and stores its assignment first among the spec ids. A lane-ruling spawn is checked when its ruling request is admitted, not at release.
- **Existing seats.** `agent-orch spec assign <stream> <spec>` attaches the spec when it is absent and sets the assignment. Assignment changes do not require an active lane. `spec unassign <stream>` clears it and keeps tags. Detaching the assigned spec clears it. Both store an explicit unassignment, which a handoff successor inherits; the single-spec fallback never reassigns that seat. The FD's own direct work is `spec assign` on the FD seat.
- **Member removal.** `set-members` that removes a spec an open seat is assigned to is refused with `work_lane_member_in_use`, naming the seats. `--reason` proceeds and records the reason and seats on the event.
- **Checkpoint.** `_shared/work_checkpoint.py` reads the current spec/summary with the existing parser.
  - Unrelated spec body publication is allowed only when a fresh seal proves the same declared identity. Board membership, aliases and uniqueness remain checked; the reported spec and summary are bound to their captured bytes. Membership changes and writes during a bounded read still return unverifiable. Other identity and WIP consumers keep the full byte seal.
  - It reports missing `## Acceptance Criteria`, missing `**Status** —`, and, for open specs, missing `**Next action** —`. It also reports a last `remaining_work_h` declaration that is not numeric, not `n/a — umbrella|coordination` and not `unknown — <reason>`. Each finding carries its exact fix.
  - `unknown — <reason>` stays a null estimate on the wire, so the `estimate_missing` FLAG keeps it visible.
  - A new commission's reply and `spec assign` carry the result as a warning, never a refusal.
  - Reports from an open lead with a persisted assignment carry `work_checkpoint` (state, facts, deficiencies) as diagnostic information and store it in `extras`, outside the replay identity. Invalid formatting does not prevent report ingestion; an unreadable memory root returns `unverifiable`. Replays and other seats are unchanged.

## Member attribution

Spec: lane tracking minimal (D1–D2).

Each projected member (inventory, list and `show --members`) adds:

- `seats` (≤ 8, ordered lead, nexus, planner, worker, qa, other, then by stream), each `{stream_id, role, host, visibility, parent_stream_id, activity: working|idle|offline|unknown, last_activity}`, and `seats_total`. Only open seats whose effective assignment (above) is the member spec attribute; inherited or attached tags never attribute a seat (`store_specs.effective_assignment`).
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

Inventory budgets are unchanged: at most 800 added bytes per member over the existing pre-fields baseline, 2624 bytes per lane goal envelope, 327680 bytes at 16x8 and 1310720 at 64x8. No new checkpoint/prose metadata appears in inventory. A detail member adds at most 49152 encoded JSON bytes and selected-goal additions at most 65536; actual paginated responses remain at most 4194304 bytes with at most 32 members. New detail fields appear once in top-level `members`; `projection.members` retains its legacy fields for the same page. Normalizers preserve optional/retired policy fields; no duplicate checkpoint object or lane/goal narrative is created.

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

**Goal classes.** Each goal, and the default goal when it has members, has one
class, evaluated in order: done `d` (at least one counted member, all completed),
working `w` (a seat effectively assigned to an unfinished member in any stage
is working now, measured over all sessions before caps), moving
`m` (a member in analysis, in_progress or needs_qa), blocked `b` (a member in
blocked), queued `q` (everything else, including a goal with no members).
Deprecated members are not counted. Clients read the letters only through
chat-core `workLaneGoalClasses`.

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
line replaced by a different valid line), `checks` (`count`, the checked rise),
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
The command retains version, request replay, owner confirmation/FD override and
reopen membership checks. Parking twice refuses as an unchanged state.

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

Classes are evaluated in order: all completed (`d`); a working seat on any
unfinished, non-deprecated member, in any stage (`w`); an analysis, in-progress
or needs-QA member (`m`); a blocked member (`b`); otherwise queued (`q`). Working
on a completed member cannot make a goal working. The same rule governs default
goals, detail `working`, selection and counts; working counts as moving.

The goal envelope limit is 2624 bytes to include eight `pos` fields and the
nine-character icon key. The 64-letter road adds at most 79 bytes. Frame limits
remain 327680 bytes at 16 lanes and 1310720 at 64 lanes, including parked reasons.
The shared core accepts road alignment only when the length matches the total,
letters are valid, and every raw goal has a distinct integer position inside
the road. Otherwise it keeps the lane/goals with a null road and no positions.
`workLaneGoalRoad` decodes a valid road to named classes for clients.

## Lane icon selection

The canonical palette appends `briefcase` (acquisition/business), `headset`
(crm/support), `film` (animation/film), and `server` (host/server). Existing
keyword matches retain their precedence. `work-lane set-text <lane> --icon <key>`
sets an explicit icon; `--clear-icon` sends null and restores title fallback.
These flags are mutually exclusive and may accompany `--title` or `--summary`.
At least one text/icon flag is required. The daemon validates unknown keys as
`work_lane_icon_invalid`; expected-version and request-id semantics are unchanged.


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
Queued/review packets do not make an item working or resume a paused lane. They still suppress lead-lost under the existing lead-lost rule. Older clients may ignore these optional facts.

An ordinary pause and automatic resume use the same execution set, over all effective members before the inventory preview cap. A current-generation seat that is working (including provider-reported background work) or an external working packet refuses an ordinary pause with the affected spec IDs and packet references (`work_lane_pause_working`). A known idle or disconnected seat, a waiting question, and queued/review packets alone permit a pause. If membership, presence, or external-work inputs cannot be verified, the pause is side-effect free and retryable (`work_lane_pause_activity_unavailable`), and automatic resume defers. Idle capture freshness follows the configured bounded presence rotation and list timeout, not a single sweep. Stale or different-generation captures and stale member placement defer both transitions. Work that starts after a committed pause is picked up by the next ordinary reconciliation. Parked and Done behavior are unchanged.

Open, unparked lanes carry `activity`: `working`, `waiting_on_dot`, `waiting_on_you`, `blocked`, or `idle`, in that precedence order. It is null when session or question inputs are unavailable; done and parked lanes omit it.

### Item tracking notices

A release-qualified deployment opts in with `PENTACLE_ITEM_TRACKING_RELEASE=1`.
Before 2026-11-23 19:00 UTC the release owner also supplies
`PENTACLE_ITEM_TRACKING_CLEARANCE_SHA256`, the SHA-256 of the cleanup lead's
verified clearance receipt for status behind, unattended work and owed
dispositions. The digest is the deployment's attestation of that external
verification. At or after the deadline the qualified deployment may activate
without the receipt. The first eligible inventory sweep records its UTC time,
basis and receipt digest in the singleton `v2_item_tracking_activation` row.
The sweep evaluates the current board, including surviving legacy items.

A fresh unfinished lane member behind a qualifying report by at least 30
minutes, an unattended in-progress item, or a still-owed disposition opens an
item occurrence. Attendance and disposition cover the whole board. A known debt
with unavailable source evidence names the verification needed. Unknown index
reads hold the occurrence open. Repair the source Status, restore a live owner
or record the disposition named in the notice. A verified clear closes the
occurrence and cancels unattempted delivery. A later recurrence opens a new one.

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

The ordinary outbox delivers each item to the current front desk. A new cause
can prompt an update. Continuing causes repeat every `WORK_ALERT_REPEAT_S`
(3600 seconds by default) from successful dispatch. Missed intervals coalesce. Retries use the original
tell ID and possible input stays bound to its original generation for proof.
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
