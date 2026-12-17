# Work lanes in the web renderer

The web renderer shows the daemon's first-class work lanes. The daemon owns lane identity, aggregate activity, presented state (`active`, `paused`, `blocked`), count, order and tap target. The wire contract and the shared fixture are in [work-lanes.md](../services/chat-stream-v2/docs/work-lanes.md) and `pentacle-chat-core/tests/fixtures/work-lanes-inventory.json`.

## Lane organization

A project optionally groups the lanes of one product family. The front desk
maintains its title, palette icon and ordered lanes with `agent-orch work-project`.

Keep one lane per product area. A product area is a durable user-facing capability that groups related work, such as lanes UI or dashboards; a new seat, spec, ask, release or presentation variant does not by itself define a new area. Create a lane only for a new product area, after checking the existing lanes.

For work in an existing area, add the spec as a member of that area's lane, or track the seat under the area lane when there is no spec to add. Apply this rule at lane creation and adoption.

A lane cannot be created without a goal. Every `work_lane.adopt` names 1–16 observed goal charters (`goals`) whose `lane_id` is the lane being created or promoted; read the new lane's id with `agent-orch work-lane lane-id --adoption-key <key>` (or a new-lane preview candidate's `new_lane_id`), publish the goal charter naming that id, then adopt. A fresh absent result permits this bootstrap. Closed lanes refuse new work until the front desk deliberately reopens them. Parked lanes accept incoming work and stay Parked even when empty. Adding work never activates a lane. An eligible unparked lane completes automatically once its work is certainly finished and drained. See [work-lanes.md](../services/chat-stream-v2/docs/work-lanes.md#nonempty-lanes-goal-required-creation-automatic-completion-and-reopening). On the web, the lane's row and the open-lane count leave the sidebar lanes section when it completes; an already-open lane chat or read-only history slot stays readable.

## The lanes card in the new web

The Lanes card at `/` draws the same view as the phone's lanes screen, from the same rules.

**What it shows.** The first page is a line of counts (`1 working · 2 in progress · 3 quiet`), the map, then sections of lane cards (Working now, In progress, Idle, Paused) and a folded Parked list. A project heads its lanes in the section of its busiest lane; a lane with no project stands alone. The map puts the busy lanes and projects on the inner circle, the rest on the outer one and the lamp at the centre; pressing a project opens its lanes in place, pressing a lane opens its page. The connector follows the visible lanes as they move, ending at the first and last marks. Lead goals have a 36 ring, a bar and the items in hand. Other goals have a 26 ring and one line each. Finished goals open in a separate group at the bottom. Blocked rows show the reason directly. Opening a level moves the screens as on the phone (430 ms in, 340 ms back, the lane's mark flying to the head of its page in 460 ms); with reduced motion, or without animation frames, the screen is replaced at once. A live update during a move waits for it to end.

**Where the rules live.** The classification, counts, order, dots, grouping and map plan are the shared files below. Each app keeps its own `workLanes.ts` (wire types and normalizer) and turns its inventory into the shared input in local code; on the web that is `renderer/next/lanes_input.js`. The web's own pieces are `lanes_card.js` (cards, groups, road), `lanes_map.js` (the map), `lanes_motion.js` (the screens' movement) and `lane_icon_words.js` (the phone's keyword rows for a lane with no stored icon).

**The shared files.** These nine paths exist in both `HJK6/pentacle` and `HJK6/pentacle-mobile` with the same bytes, under `pentacle-chat-core/`:

- `src/services/laneProjects.ts`, `src/services/lanesMap.ts`, `src/services/readableLanes.ts`
- `src/types/laneViewTypes.ts`
- `tests/laneProjects.test.ts`, `tests/lanesMap.test.ts`, `tests/readableLanes.test.ts`, `tests/support/lanesMapExhaustive.ts`
- `tests/sharedLanesPin.test.ts`

`tests/sharedLanesPin.test.ts` holds the expected git blob id of every shared file except itself and fails when a local byte differs. It cannot see the other repository, so a change made in one repository and repinned there passes its own test. To change a shared file: make the same change in both repositories, update the blob ids in the pin test (the same bytes in both), run `npm --prefix pentacle-chat-core test` in each, and compare the two repositories with `git ls-tree -r <commit> -- <the nine paths>`; every path and blob id must be equal before either merges. The mobile repository also pins its core tree in `config/pentacle-chat-core-pin.json`; update it after the commit with `git rev-parse HEAD:pentacle-chat-core`.

**Plain node and the shared files.** The phone's bundler and `tsc` need the shared files to import their siblings without a suffix, which plain node cannot load for `.ts`. The web test runner therefore starts every test with a narrow resolve hook, `scripts/lib/shared-lanes-resolve.js`: it adds `.ts` to a suffixless relative import made by one of the four shared source files and fails, naming the importer and the specifier, for anything else. The served bundle needs no hook (esbuild resolves the suffix), and `test/shared_lanes_resolve.test.js` fails if the shared file starts loading without the hook, so the dependency stays explicit. Web code outside the shared files imports `.ts` files with their suffix.

**Sizes.** The card is drawn 480 wide in the 492 px it is allotted; the map is 440 wide, or as wide as the room the list has when a window or a scrollbar leaves less, and at 375 or 440 px the card fills the screen. Rings are 36 on the road's lead goals and on a lane card's mark, 34 in a lane page's head, 26 on the other stops, 20 on a project's heading and 18 on a card's goal lines.

**Tests.** `test/next_lanes_input.test.js`, `next_lanes_map.test.js`, `next_lanes_projects.test.js`, `next_lanes_motion.test.js` and `next_lanes_icons.test.js` in the unit run; the registered browser scenarios `next-lanes-root`, `next-lanes-drill`, `next-lanes-phone`, `next-lanes-fixed-width`, `next-lanes-stop-layout`, `next-lanes-questions` and `next-lanes-projects` (two projects, in dark, light and cosmic).

## Status: the sidebar view is off

The sidebar lanes view (the header lane count and the **Lanes (N)** section) is switched off by default, pending a rebuild. The renderer still ingests lane frames and the daemon, wire contract and lane-update cards are unchanged; nothing in the sidebar shows lanes, so the tap routes below are unreachable. `workLanesSidebarEnabled()` in `renderer/app.js` turns the view on only when `window.__PENTACLE_WORK_LANES_SIDEBAR__ === true`, which the tests set. The rest of this page describes the view when it is on.

## What the operator sees

The classic sidebar uses these activity labels. A row can show **Working now** or **Waiting on you**. The Lanes card in the new web at `/` is the phone's view and says what the phone says (see [the lanes card](#the-lanes-card-in-the-new-web)). Parked or paused rows keep their lifecycle label and show known active work or waits below it. A blocked row keeps its blocker. The classic row offers **Open lane questions** separately from its ordinary chat action.

After a connection drops, both views show **Connection lost** and label the retained lifecycle state **Last known**. Current activity and question routes return after the client receives a fresh connected inventory.

- **Header.** `#stats` leads with the open-lane count: `4 lanes | 6 sessions | 1 need answer | 2 working`. The lane number is the daemon's `counts.open` (active + paused + blocked), never a session count. Until a lane-aware daemon sends its first inventory, the line is the previous session-only line. `done` lanes are never counted or listed.
- **Lanes (N) section.** Above the session tiers, in the daemon's order (blocked, active, paused; the renderer never reorders). Each row shows the lane title, state badge and aggregate activity. An active row reads **In progress**, a paused row reads **Paused** or **Parked**, and a blocked row reads **Blocked**. The row also shows the blocker for a blocked lane, the lead's status card, and the ETA. A stale ETA reads `ETA stale`.
- **Tap.** The row opens the lane's `visible_chat` according to `available`:
  - `open`: the chat opens in a slot through the same path as a sidebar row (a session, or the composite). A chat that is not in this window's roster shows a toast; nothing else opens.
  - `history`: a read-only slot for the closed chat. The transcript is read with `request_stream_events {stream_id, generation}` using the lane's generation, shown under a "Read-only history" banner, with no composer, no send and no terminal. The slot is named `lane-history:<lane_id>`, so an open session of the same name (a newer generation) is never mistaken for it. A failed or empty read says so ("Messages could not be loaded." / "No retained messages.").
  - `unavailable`: a slot with an explicit "Chat unavailable" card. No chat is read or opened, and the lane stays in the panel.
- **Ordering.** Lane pushes and the `work_lanes` field of a snapshot go through the same connection state-version gate as the rest of the daemon state, so a stale frame never rolls the panel back. The lane generation is passed only by the lane-history slot's own reads (initial, paging, retry, reconnect refetch); another slot reading the same stream id never sends it.
- **Lane update cards.** The assistant's chat renders a typed card for every `publish_kind: "lane_update"` publication (`lane_started`, `lane_completed`, `lane_blocked`, `lane_unblocked`, `major_decision`, `milestone`) from `raw.lane_update`. A client that does not branch on the kind shows the summary as ordinary assistant text.

## Structured spec facts

Inventory lanes always carry `icon` (a key or null). Explicit icons are stored
on the lane through the existing `set_text` operation's optional `icon` key;
null clears the override. Invalid keys are refused. Without an override, the
daemon matches the title against the ordered keyword table in
`pentacle-chat-core/lane_icons.json`. Unknown legacy overrides project null
and log one warning per unknown value. `LANE_ICON_KEYS` and `LaneIconKey` are
exported by chat-core for consumers.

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
as defined in the [wire contract](../services/chat-stream-v2/docs/work-lanes.md#live-detail-pages).
These detail arrays are absent from inventory and list frames.
Criteria include only the spec's Custom acceptance criteria, in source order,
with `open`, `done`, `waived`, `tracked` or `parked` dispositions. Titles keep
code spans; at most forty titles of 120 characters are emitted. Consumers may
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

## Where it lives

| Concern | File |
|---|---|
| Wire validation, selectors, tap target, ETA label, `lane_update` parsing (named slice "work_lanes projection v1") | `pentacle-chat-core/src/services/workLanes.ts` |
| Transcript row carries `laneUpdate` | `pentacle-chat-core/src/services/pentacleChatModel.ts` |
| Stats line and panel markup | `renderer/work_lanes_panel.js` |
| Frame ingestion, tap routing, history slot | `renderer/app.js` (`applyWorkLanesPayload`, `openWorkLane`, `openLaneHistorySlot`, `loadLaneHistory`) |
| `lane_update` card | `renderer/src/shared_transcript_view.ts` |
| `work_lanes_v1` capability, snapshot cache, `generation` on history reads | `main/chat_stream_client.js` |
| Generation on paged history | `renderer/chat_events_lazy.js` |

## Validation

`pentacle-chat-core/tests/workLanes.test.ts` (fixture parity), `test/work_lanes_panel.test.ts`, `test/work_lanes_transcript.test.ts`, `test/work_lanes_client.test.js`, `test/work_lanes_web.test.js` (real `renderer/app.js` in jsdom), and the `web-work-lanes` scenario of `node test/e2e/web_gate.js` (real Chrome and stylesheet; the lane frames are the frozen fixture injected through the renderer's frame listener, because the seeded gate daemon owns no lanes or closed chats).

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
valid `expected_wait` sits in the **Waiting** section after Later, and its detail
shows **Waiting** beside the raw Blocked reason. A wait that is due, ended or
held by a question reads as **Review** and the item stays Blocked. A `shipped`
fact shows as **Shipped**. The lane word reads `waiting until <day>` only when
`waiting.activity` says the waits alone made the lane blocked. See
[expected waits](../services/chat-stream-v2/docs/work-lanes.md#expected-waits).

## Later questions

A durable question carries `snoozed_until` when the daemon supports **Later**.
The Questions popover groups future returns under **Later · N** and keeps them
out of its pending count and inline lane cards. **Bring back now** and the
presets send `prompt.snooze`. **Something else** sends an ordinary message to
the assistant chat. The complete open-question read refreshes the field, and
frames received after a read started take precedence over that reply.
