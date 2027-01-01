# Lane display and updates

[Follow work in lanes](../web_work_lanes.md) to open a goal or answer a question.

Renderer paths and browser tests refer to [Pentacle Web](https://github.com/HJK6/pentacle-web)
at the revision in `releases/web.commit`. Python daemon fixtures and the shared
chat library remain in this repository.

The web renderer shows the daemon's first-class work lanes. The daemon owns lane identity, aggregate activity, presented state (`active`, `paused`, `blocked`), count, order and tap target. The wire contract and the shared fixture are in [work-lanes.md](../../services/chat-stream-v2/docs/work-lanes.md) and `pentacle-chat-core/tests/fixtures/work-lanes-inventory.json`.

## Lane organization

A project optionally groups the lanes of one product family. The front desk
maintains its title, symbol and ordered lanes with `agent-orch work-project`. A project
holds at least two lanes that are not finished; a parked lane counts. One lane
stands alone, without a project.

A new or changed title can have up to 20 characters for a lane or project and
32 for a goal. A longer one is refused with `work_lane_title_too_long` or
`work_project_title_too_long`. An unchanged title stays.

Every lane and project has a symbol. List them with `agent-orch work-lane icons`
and narrow the list with `--match <words>`; a write without a valid key is refused
with close matches.

Keep one lane per product area. A product area is a durable user-facing capability that groups related work, such as lanes UI or dashboards; a new seat, spec, ask, release or presentation variant does not by itself define a new area. Create a lane only for a new product area, after checking the existing lanes.

For work in an existing area, add the spec as a member of that area's lane, or track the seat under the area lane when there is no spec to add. Apply this rule at lane creation and adoption.

A lane cannot be created without a goal. Every `work_lane.adopt` names 1–16 observed goal charters (`goals`) whose `lane_id` is the lane being created or promoted; read the new lane's id with `agent-orch work-lane lane-id --adoption-key <key>` (or a new-lane preview candidate's `new_lane_id`), publish the goal charter naming that id, then adopt. A fresh absent result permits this bootstrap. Closed lanes refuse new work until the front desk deliberately reopens them. Parked lanes accept incoming work and stay Parked even when empty. Adding work never activates a lane. An eligible unparked lane completes automatically once its work is certainly finished and drained. See [work-lanes.md](../../services/chat-stream-v2/docs/work-lanes.md#nonempty-lanes-goal-required-creation-automatic-completion-and-reopening). The Lanes card shows the current inventory.

## The lanes card in the new web

Web and Mobile share the grouping and display rules below.

**What it shows.** The first page is the map, the updates tile, then the busy lanes under Working now and In progress, and the rest folded as Quiet lanes and Parked lanes (see [Screens](#screens-and-lane-updates)). Home makes no lane reads: a lane card shows its mark, title, age, one line and its bar, and lead goals only while the updates feed is on. A project heads its lanes in the section of its busiest lane; a lane with no project stands alone. The map puts the busy lanes and projects on the inner circle, the rest on the outer one and the lamp at the centre; pressing a project opens its lanes in place, pressing a lane opens its page, which says Loading lane until its members are read; a failed read shows its error and Retry in place of the page, also when an earlier read is held. The connector follows the visible lanes as they move, ending at the first and last marks. Opening a level moves the screens as on the phone (430 ms in, 340 ms back, the lane's mark flying to the head of its page in 460 ms); with reduced motion, or without animation frames, the screen is replaced at once. A live update during a move waits for it to end.

**Which ring moves.** Only the ring the opened project stands on changes. When a project on the inner ring opens, switches or closes, every place on the outer circle stays where the closed map has it. At 440 pixels wide the map measures the rendered text lines. Only crossing captions can turn the inner ring. It uses the smallest clear turn up to 45 degrees, or the least overlap within that range. The project heading stays visible. If a quiet outer name still crosses another label, only that name hides until the project closes. The outer button keeps its position, action and accessible name. Only on a narrower map do the few outer places (lanes, projects or +N) whose box would come within 3 of the opened inner ring fade out where they stand while it is open, cannot be pressed, and fade back on close. When a project on the outer circle opens, the inner ring and its radius stay as on the closed map. A switch between an inner and an outer project moves both rings, each for its own project. An opened inner ring holds at most eight places: the project's lanes first, then the other inner entries in order; any beyond eight are left out until it closes. A quiet lane of an open project is drawn muted at every ring size (the phone draws it with green rings on a ring of 52, D19, which Web does not copy). Every move of the map and of the screens also ends on its own clock: if no further animation frame comes, it sets its end state 120 ms after its length.

**Where the rules live.** The classification, counts, order, dots, grouping and map plan are the shared files below. Each app keeps its own `workLanes.ts` (wire types and normalizer) and turns its inventory into the shared input in local code; on the web that is `renderer/next/lanes_input.js`. The web's own pieces are `lanes_card.js` (home, lane, goal and item pages), `lanes_map.js` (the map), `lanes_motion.js` (the screens' movement) and `lane_glyph.js` (a symbol drawn from the shared table `lane_icons.json`, or its fallback for a missing or unknown key).

**The shared files.** These twelve paths exist in both `HJK6/pentacle` and `HJK6/pentacle-mobile` with the same bytes, under `pentacle-chat-core/`:

- `lane_icons.json`
- `src/services/laneProjects.ts`, `src/services/laneSlices.ts`, `src/services/lanesMap.ts`, `src/services/readableLanes.ts`
- `src/types/laneViewTypes.ts`
- `tests/laneProjects.test.ts`, `tests/laneSlices.test.ts`, `tests/lanesMap.test.ts`, `tests/readableLanes.test.ts`, `tests/support/lanesMapExhaustive.ts`
- `tests/sharedLanesPin.test.ts`

`tests/sharedLanesPin.test.ts` holds the expected git blob id of every shared file except itself and fails when a local byte differs. It cannot see the other repository, so a change made in one repository and repinned there passes its own test. To change a shared file: make the same change in both repositories, update the blob ids in the pin test (the same bytes in both), run `npm --prefix pentacle-chat-core test` in each, and compare the two repositories with `git ls-tree -r <commit> -- <the twelve paths>`; every path and blob id must be equal before either merges. The mobile repository also pins its core tree in `config/pentacle-chat-core-pin.json`; update it after the commit with `git rev-parse HEAD:pentacle-chat-core`.

**Plain node and the shared files.** The phone's bundler and `tsc` need the shared files to import their siblings without a suffix, which plain node cannot load for `.ts`. The web test runner therefore starts every test with a narrow resolve hook, `scripts/lib/shared-lanes-resolve.js`: it adds `.ts` to a suffixless relative import made by one of the four shared source files and fails, naming the importer and the specifier, for anything else. The served bundle needs no hook (esbuild resolves the suffix), and `test/shared_lanes_resolve.test.js` fails if the shared file starts loading without the hook, so the dependency stays explicit. Web code outside the shared files imports `.ts` files with their suffix.

**Sizes.** The card is drawn 480 wide in the 492 px it is allotted; the map is 440 wide, or as wide as the room the list has when a window or a scrollbar leaves less, and at 375 or 440 px the card fills the screen. Marks are 36 on a lane card, 26 on a folded lane and 20 on a project's heading.

**Tests.** `test/next_lanes_input.test.js`, `next_lanes_map.test.js`, `next_lanes_projects.test.js`, `next_lanes_motion.test.js`, `next_lanes_icons.test.js`, `next_lanes_slices.test.js` and `next_lane_reads_slices.test.js` in the unit run; the registered browser scenarios `next-lanes-root`, `next-lanes-drill`, `next-lanes-phone`, `next-lanes-fixed-width`, `next-lanes-stop-layout`, `next-lanes-questions`, `next-lanes-projects` (two projects, in dark, light and cosmic), `next-lanes-slices` (a lane with slices, closed, one
opened and the end of an opened slice, and a lane without slices, in dark and light) and `next-lanes-side-by-side` (the fleet in `test/e2e/lib/next_lanes_side_by_side.js`, which the phone's screenshot harness also loads, pictured in dark and light; `test/next_lanes_side_by_side_offline.test.js` walks the same journey without Chrome).

`renderer/next/entry.js` receives inventory updates. The card uses
`renderer/next/lane_reads.js` to collect paginated detail from one
revision and offers Retry on failure. See [the workspace guide](../WEB_NEXT.md).

## Screens and lane updates

**Screens.** The card keeps a stack of the screens visited: home, a lane, a goal, an item and an updates list. Back pops
the stack, so a goal opened from an updates list returns to that list. Home groups its lanes under Working now and In
progress (`next-lanes-group-<class>`) and folds the rest as Quiet lanes and Parked lanes (`next-lanes-fold-quiet`,
`next-lanes-fold-parked`). A lane page groups its goals as Working now, In progress, Blocked, Up next and Waiting
(`next-lanes-lane-group-<class>`), with folds for Parked, Finished and Finished earlier. A goal page groups its items as
Needs you, Working now, Blocked, Waiting, In progress, Not started and Done, showing three done items
(`next-lanes-goal-group-<id>`). A head's crumb is in capitals and its title runs to two lines. The lane page's
`Loading lane` and the goal page's `Loading more specs` are still words, where the phone shows an indicator. On a
blocked item, once the person's stored answer loads, its `You said` line takes the place of the Reason fact.

**While a lane is read again.** A lane, goal or item page drawn in this visit keeps what it showed while its lane is read
again, whatever starts the read: while the read holds no answer, its screen draws the answers it was drawn from, with
its slices, until the new answer replaces them in one draw, and it forgets them when the page is left; `Loading lane`
shows only before a visit's first draw. For the length of such a read a kept page shows the older answer's goals beside
the newer head. The lane's question cards are drawn in every state of these pages, and a question placed on a lane keeps
that place while the lane's members read holds no answer, so an open card keeps its typed and spoken words; its first
place still needs a current read. On the lane and item pages the cards stand above `Loading lane`, `Waiting for
connection` or the retry line (an item page that fails to read again keeps its item below the retry line); on the goal
page they stand where they stood.

**Slices.** A lane with slices shows, where its goal sections start, one heading per slice that has goals, in the order
the daemon sends them; the card never orders or names a slice itself. A heading is one button
(`next-lanes-slice-head-<slice id>`): the slice's name (two lines at most), under it the state line ("2 working · 2 in
progress · 1 blocked · 1 waiting", non-zero parts only, none when the slice has no such goal), and at the right its count
of every goal in it ("N goals", "1 goal") and a chevron; it is spoken as name, count and state line and carries
`aria-expanded`. Every heading is closed when the lane page opens. Opened, a slice shows its open goals as the lane's
goal rows in state order and road order, without state headings, then its own Parked and Finished folds, beside one
accent line from the heading to its last row. Goals in no slice, or in a slice the reply does not have, keep the state
sections and the lane's Parked and Finished folds below the headings, and Finished earlier stays last at lane level.
Open slices are keys on the lane screen's folds (`slice:<id>`, `slice:<id>:parked`, `slice:<id>:finished`): they last
over a goal and back and over a refresh and are forgotten when the page is left; closing a slice closes its folds. The
rules (`parseLaneSlices`, `laneSliceGroups`, `laneSliceStateLine`, `laneSliceCount`) are the shared
`pentacle-chat-core/src/services/laneSlices.ts`, byte-identical with the phone.

**Reading slices.** The daemon sends slices only on a full first read, so `lane_reads.js` asks for them in a read of its
own (`with_slices`, one member, no cursor or filter key), started together with the lane-level detail read wherever
that starts (the lane page, a spec page without a goal, question placement), once per pair, and never merged into it. The answer is held under the inventory's pair of `version` and `detail_revision` when it was asked; a different pair,
and the first inventory after a disconnect, read it again, and an older answer is never used again, also when the pair
comes back. The first draw of a lane page waits for the answer, at most two seconds after its detail is ready; after
that the page draws as before and a late answer for the current pair is applied when it comes. A drawn page keeps the
slices it showed until a new answer replaces them. A refused or failed read, or a reply without slices from an older
daemon, draws the page as before and is not asked again until the next pair. The host shares a slices read only while
it is in flight, never once complete.

**Lane updates.** The feed is one line per change on a lane: an item done or unblocked, blocked or waiting, a milestone,
a lane started, completed, blocked or unblocked, or a decision. Questions are never updates. The hello asks for
`work_lane_updates_v1`; only after the snapshot confirms it does `window.cc` send `workLanesUpdates` (a page of
`work_lanes.updates`) and `workLanesUpdatesSeen` (`work_lanes.updates.seen`), and only then do the inventory's
`updates_new` and `latest_update` fields arrive. `renderer/next/lanes_updates.js` keeps one feed per confirmed connection:
a reconnect gives a new one, and a reply to the old one changes nothing. Web reads every reply through the same
`parseWorkLaneUpdatesReply` as the phone, so one row of an unknown kind turns the whole page into an `invalid_reply`
error (the list says it is unavailable, a next page or a goal's holds draw nothing), an inventory `latest_update` of an
unknown kind counts as none, and an added field on a row passes through unused.

- **Tile.** Home and a lane page show one Updates tile: the heading `Updates` or `Updates · N new`, the newest line and an
  arrow. Its line opens nothing of its own; the whole tile opens the list. An empty feed reads `No updates yet.`
- **List.** All lanes or one lane, newest first, in day groups (`Today`, `Yesterday`, then the date in the viewer's zone),
  30 rows a page and the next page read 240 px before the end. A row opens its goal; in the all-lanes list a row without
  a live goal opens its lane; a row of a lane that left the inventory opens nothing. A failed read says
  `Updates are unavailable right now.`
- **Marks.** Finished is a check, blocked a struck ring, waiting a clock, a decision a diamond. A new line has a dot beside
  its time and its spoken label ends with `new`.
- **Seen.** Seen marks are shared with the phone. Opening a list sends one mark for its scope (the lane, or `all`) through
  the head of its first page, and the rows keep their dot for the visit. When a screen stops being on top its shown lines
  are sent by id (at most 100), except when it opens its own tile's list. Nothing is sent on a redraw, without the
  capability, from a stale reply or on a reconnect, and a failed mark is not retried.
- **Goal holds.** A goal page lists its newest blocks, waits and decisions, at most five; they open nothing.
- **Kept Web differences.** The list's loader is a still arc, because only live work moves in the lanes card.

**Tests.** `test/next_lanes_updates.test.js` (the phone's update cases with the same words) and
`test/work_lanes_updates_transport.test.js` in the unit run. The browser scenario `next-lanes-updates` seeds two synthetic
lanes into the gate's stopped daemon (`test/e2e/lib/lane_updates_gate_fixture.py`, which refuses any other folder), checks
the feed and seen rules through the real bridge and restores the daemon. `test/e2e/next_lanes_updates_wire.test.js` runs
the seed and the wire steps without a browser. Beside it, `test/e2e/next_lanes_slices_wire.test.js` seeds a lane with slices
(`test/e2e/lib/lane_slices_wire_fixture.py`) and reads them from the real daemon on loopback through the real client, bridge
and `lane_reads.js`. Both are outside `npm test`; run each with `node --import tsx --test <file>`, and set `PENTACLE_PYTHON`
when the default Python lacks the daemon's modules.

## Structured spec facts

Inventory lanes always carry `icon`, the stored key of a row in
`pentacle-chat-core/lane_icons.json`. The title is never read for it. A stored
key the table does not have projects null and logs one warning per value; the
next daemon start replaces it. `LANE_ICON_KEYS` in chat-core is that table's key
list, and chat-core keeps a project whose symbol it does not know, with the
fallback key. See [lane symbols](../../services/chat-stream-v2/docs/work-lanes.md#lane-icon-selection).

The inventory's existing eight inline members carry optional display facts:

- `worked`: elapsed hours, a censoring flag, active hours, seat and QA-round
  counts, and the observation time. The daemon batches all lane-member specs
  in one background usage-rollup pass per thirty minutes. The batch includes done
  lanes returned by `show`; its full lane census also runs only when the cache
  is due. A missing ledger,
  unattributed usage or a sixty-second timeout yields null. Active hours sum
  the available Claude and Codex proxies; both missing yields null. These are
  activity estimates, not billing or a live work timer.
- `lead_seat`: the first open lead (then nexus) assigned to that member spec,
  including provider, observed activity, ETA and active status-card step.
  Steps longer than 120 characters are truncated with an ellipsis.
  Workers, QA seats and planners never qualify. No qualifying seat yields null.
- `status_line` and `next_line`: the whole Status/Next action label when it
  passes the shared readable-fields contract, otherwise null. `work_lanes.show`
  adds `blocked_line` with the same meaning for Blockers. The original
  `status_text` and `next_action_text` remain available. Limits, rules and
  examples live only in `pentacle-chat-core/tests/fixtures/summary_prose_cases.json`.

`work_lanes.show` returns a cursor page of up to 32 lane members and adds
`criteria` and `transitions`; complete readers accumulate one source revision
as defined in the [wire contract](../../services/chat-stream-v2/docs/work-lanes.md#live-detail-pages).
These detail arrays are absent from inventory and list frames.
Criteria cover the whole Acceptance Criteria section, in source order, with
`open`, `done`, `waived`, `tracked` or `parked` dispositions. Titles keep
code spans; at most forty titles of 120 characters are emitted, unresolved ones
first. `checks` counts the whole section as `passed`, `waived`, `open`,
`tracked`, `parked` and `total`, with `listed` for the criteria sent. Both come
from one reading of one file, so `ac_checked` is passed plus waived. A member
without `checks` comes from an older daemon, whose criteria are the Custom rows
only and prove nothing about the rest. When the section appears twice, nobody can
say which one holds. The member then has `acceptance_error` (`repeated`), no
`checks`, empty criteria and null `ac_checked` and `ac_total`. The row rules are in
`services/_shared/acceptance.py`, with shared examples in
`pentacle-chat-core/tests/fixtures/acceptance-cases.json`. Consumers may
sort open criteria first. Transitions translate the source lifecycle's leaving
date into the next lifecycle's entry date, begin at `created_at`, and retain
the newest eight entries in chronological order.

Only criteria and transitions extend the observation's material fields.
Worked time, lead presence and icons never increment `obs_rev` or write
`item_change` events. The CLI's `agent-orch work-lane show --members` traverses the complete
member population and prints the icon and all member detail fields; `--json` preserves the wire shapes. Older daemons
and consumers may omit the additive fields.

Lane pushes use the same compact JSON encoding as snapshots and session
inventory; whitespace changes, field shapes do not. The byte-budget fixture
uses a real projection with one lead seat per member, existing title, seat and
status-card lengths at measured p95, and all new fields populated at their
caps. It guards an 800-byte per-member new-field delta, a 320 KiB frame for
16 lanes × 8 members and a 1.25 MiB stress frame for 64 × 8. These are measured
synthetic bounds, not a promise for arbitrary legacy strings or Unicode text.
The transport's hard limit is 4 MiB; inventory is a transient broadcast, not a
persisted exchange event. Detail arrays remain exclusive to `show` regardless
of size; no size-dependent field dropping occurs.

## Parked lanes

A parked lane is still `state: "paused"`. Its inventory, list and show projection
adds `parked: {at, reason}`; other lanes omit the key. `at` is the park time in
UTC to the second, while `state_at` remains the time the lane entered its state.
The stored show row also includes nullable `parked_at` and `parked_reason`.

`agent-orch work-lane set-state <lane> --expected-version <version> --request-id <key> --to paused --parked --reason "Later season"`
parks an active, blocked, done or ordinary paused lane. Read the version from
`agent-orch work-lane show <lane>` (`version=`). The trimmed reason must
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
letter per named goal in daemon order. The daemon orders unparked goals before
parked goals, with rank and goal ID order within each group. Each sent goal has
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

The goal preview keeps its existing display. The full goal list shows **Parked**
and its date from `parked_at`, and the goal detail shows the date and reason from
`selected_goal.parked`. When positions are absent, the renderer uses sent order
and keeps the default goal last. The goal detail still lists its work items.

## Expected waits

When the daemon sends `goal_view_classes` and five `goal_view_counts`, the
shared-core parser shows them in place of the raw letters, road, positions and
counts; the raw wire is unchanged. The letter `x` reads as the `waiting` class:
a dashed dot, a stop word of `waiting until <day>`, no hatch. A member with a
valid `expected_wait` sits in the goal page's **Waiting** group, after Blocked and before In progress, and its detail
shows **Waiting** beside the raw Blocked reason. A wait that is due, ended or
held by a question reads as **Review** and the item stays Blocked. A `shipped`
fact shows as **Shipped**. The lane word reads `waiting until <day>` only when
`waiting.activity` says the waits alone made the lane blocked. See
[expected waits](../../services/chat-stream-v2/docs/work-lanes.md#expected-waits).

## Later questions

A durable question carries `snoozed_until` when the daemon supports **Later**.
The Questions card groups future returns under **Later · N** and keeps them
out of its pending count and inline lane cards. **Bring back now** and the
presets send `prompt.snooze`. **Something else** sends an ordinary message to
the assistant chat. The complete open-question read refreshes the field, and
frames received after a read started take precedence over that reply.
