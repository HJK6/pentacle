# Fleet checks

Fleet checks are cheap, configurable passes that run on the desk heartbeat's existing 30-second wake. They
use no model, spawn nothing, and change no lane, item or resolver row. The `fleet` check defaults
to `on` and waits for a bound desk before running. The separate `guidance` check defaults to `off`.
Upgrades keep saved modes, including `observe` and `off`. A damaged mode disables that check.

## Settings

Each built-in key has a mode and an interval, stored with the persistent heartbeat settings:

| Key | Mode setting | Interval setting | Default interval |
| --- | --- | --- | --- |
| `fleet` | `check.fleet.mode` | `check.fleet.interval_s` | 300 seconds |
| `guidance` | `check.guidance.mode` | `check.guidance.interval_s` | 86400 seconds, once a day |

Modes are `off`, `observe` and `on`. An interval is a whole number of seconds from 60 to 86400. A daily
default can follow a local wall-clock time, supplied only by deployment configuration (below); any other
interval is a plain interval. A new kind of check needs a reviewed handler and a default in `thread_tags.py`; there is no scope
registry and no dynamic code.

The operator and the desk change settings without a restart, through the existing ledger setting path:

```sh
agent-orch thread-ledger setting set check.fleet.mode observe
agent-orch thread-ledger setting set check.fleet.interval_s 600
agent-orch thread-ledger setting get check.fleet.mode
agent-orch heartbeat checks
agent-orch heartbeat check-remove fleet
```

A malformed value or an unknown key is refused and nothing is written. `check-remove` stops the check
and resets the interval. For `fleet` it saves `off` so a restart cannot switch it back on.
Its state, cursor and evidence stay. `heartbeat checks` shows each
key's mode, source (`default` or `override`), last and next evaluation, outstanding reason, failure count,
last error, cursor and the latest evidence. Both verbs are limited to the operator and the desk; the read is
lock-free.

Changing a check's mode or interval, or removing it, makes it due again from the new setting. Any mode other
than `on`, and removal, withdraw that check's notices that have not been sent.

## Deployment config

The daily time lives in private deployment config, never in code. `PENTACLE_FLEET_CHECKS_CONFIG` names an
owner-only JSON file:

```json
{"anchors": {"guidance": {"time": "09:00", "timezone": "America/Chicago"}}}
```

With no file there is no anchor, and a daily check first runs when it is enabled and then every interval. The
approved pilot supplies `09:00` `America/Chicago` here. The anchor follows the local clock through
daylight-saving changes. An unreadable or invalid file is reported as `config_error` in
`agent-orch heartbeat checks` and treated as no anchor; it is never guessed.

## Operation

Each wake compares the current time with each enabled check's next due time. A due check reads its source
outside the writer, then one short writer transaction rechecks its mode, owner, source state and identity
before recording evidence or raising a notice. Missed ticks coalesce into one pass: the next due time is
computed from the time of the pass. Evidence is appended only when it changes, so a steady day records one row.

- `observe` records what it would send and never sends, spawns or consumes. A gap seen in observe mode is
  still pending when the check is turned on.
- A disable queued behind a running pass wins at dispatch.
- An uncertain receipt is kept. A notice with an attempt but no receipt is never resent; one that ended
  without a receipt marks its items `unconfirmed` and stays visible in the outstanding reason.
- An unavailable read, including an unavailable work index, retries with backoff of 30 seconds doubling to 10
  minutes. The third failure in a row in `on` mode raises one persistent `fleet_check_fault` notice to the
  desk; observe mode records the failures without a notice. A successful pass clears the failure count and
  ends the fault episode, so a later run of three failures raises a new fault.
- Scans are bounded: at most 500 lanes per pass (more is reported as `lanes_unscanned` in the evidence and the
  outstanding reason, and an open lane that was not reached keeps its episode), keyed observation reads for their items, and at most 500
  evidence rows kept per check. The full scan runs on a reader. The writer only rechecks the few lanes about
  to be notified, with keyed reads of their items and of the seats that may claim them. A keyed recheck judges
  at most 200 items. Items past that are never inferred unowned: they are not notified, they stay pending,
  the pass records them as `unchecked` in its evidence and in the outstanding reason, and the next pass takes
  them.
- A fault in a check is logged and never stops the heartbeat's ping and silence handling.

## The fleet check

It looks at open lanes whose work state is `active`. A lane is a gap when it has working items (status
`analysis` or `in_progress`, observed fresh) and no eligible bound routing owner. It is classified as:

- `healthy`: the lane has a qualified bound lead.
- `covered`: no lane lead, but every working item has a live assigned lead or Nexus. This is routing
  evidence only; the stale lane binding alone never produces a notice.
- `gap`: items with no lane lead and no assigned owner.
- `unknown`: the work index is unavailable or not fresh, the desk is unknown, a lead's liveness is unverified,
  the bound seat is unrecorded or an item sits in two active lanes. Unknown never notifies and restarts a
  pending gap's ten minutes.
- `excluded`: an item with a future deferral (a scheduled wait), a future ETA on a live seat for the item or an
  unexpired host transfer involving its seat. When the wait or ETA passes, the item counts again.
- `idle`: no working items. Paused, blocked and done lanes are not examined.

A gap must hold for 10 minutes. Then, at dispatch, the lane is rechecked. If an unattended
item-tracking notice already exists for an affected item, the gap is recorded against that notice and nothing
new is sent. Other items go in one `fleet_gap` notice per pass to the current desk, fenced on its
generation. It is sent once per item per gap occurrence, and a gap that ends starts a new occurrence if it
recurs. A desk handoff moves an unsent notice to the successor through the existing custody move.

## Delivery guards

The daemon registers a guard for `fleet_gap` and `fleet_check_fault` with the outbound queue. At delivery, a
notice is refused unless it is still true: the check is `on`, the recipient is the current desk at its recorded
generation, and, for a gap, each item is still a gap of its original occurrence with no unattended
item-tracking notice. Lane membership, the owner and the lane's lead are recomputed at that moment, not read
from the notice, so an item that moved to another lane, became ambiguous between two lanes or gained an owner
is withdrawn, and an item the guard cannot fully recheck is released, never delivered. A notice that fails is withdrawn unsent as `fleet_check_off` or `fleet_gap_released`,
and its still-valid items go out in a fresh notice on the next wake; stale items are dropped. A fault notice
is refused once its check recovers. A notice with a recorded delivery attempt is never withdrawn: the queue's
own receipt recovery keeps it.

The notice is a request for a decision. It takes no action, files no staffing request, and does not close
anything. Existing inactivity and item-tracking escalation are unchanged.

## The guidance check

The `guidance` key runs the guidance cursor (`guidance_cursor`) on the same scheduler. It ships `off`.

Private deployment config is one owner-only JSON file named by `PENTACLE_GUIDANCE_CHECK_CONFIG`, read at each
pass: `repo`, `packet_dir` and `scopes` (every scope the deployment wants read, passed to the selector's
`Config` unchanged; there is no default, and a missing, unreadable or invalid file is a counted failure with its
own code, never a silent pass). Optional, type-checked: `ref`, `exclude`, `max_commits`, `max_part_bytes`,
`initial_since`, `initial_from`, `fallback_since`. `max_commits` and `max_part_bytes` must be at least 1,
`exclude` entries must be strings, a scope names a file or a directory with or without a trailing slash, and an
`initial_from` that does not resolve is a counted failure (`guidance_initial_from_missing`), never a read of the
whole history. The daily time is the `guidance` anchor in
`PENTACLE_FLEET_CHECKS_CONFIG` (see above), kept in local time across both daylight transitions.

A pass is two halves. On a reader, `collect` plans the pass: every git read, the batch and the staged packet file.
In the writer, `apply` writes that plan inside the heartbeat's one transaction. The cursor opens no transaction
of its own and the writer runs no git. If the read cursor moved between the halves, nothing is written and the
pass runs again in five minutes; the same retry follows a missing desk (the batch is kept) and a mode that
changed during the read.

- `off`: nothing runs.
- `observe`: the pass records what it would do (`status: observe` and `would`: the batch, the new read position,
  retries, gaps, unpublished paths) as evidence and changes nothing: no cursor, batch, notice or packet file.
- `on`: the pass advances the read cursor, stores the batch and queues one `guidance_batch` notice for the current
  desk, fenced on its generation. `assistant.guidance.read` and `assistant.guidance.review` then work on the
  stored packet unchanged. The outstanding reason counts unreviewed batches and open gaps.

Setting the check to `off` or `observe`, or removing it, withdraws queued, unsent `guidance_batch` notices as
`fleet_check_off` and returns their batches to failed, so a later `on` pass re-queues them under the next
attempt. The queue's guard also refuses a notice at delivery when its batch is already reviewed or superseded,
when the check is no longer `on` (this covers a notice leased at the moment of the change), or when the desk is
bound elsewhere: another stream, or the same stream under a new session generation. A moved notice is retired
unsent as `guidance_batch_moved`, its batch goes back to failed and the guidance check is made due on the next
wake, which queues the same stored batch (same id, same packet) for the desk bound then. With no bound desk the
notice waits and, once retired, the pass holds the batch and retries every five minutes; nothing is lost. A
notice with a recorded delivery attempt is never retired: the queue's own receipt recovery keeps it. The notice
goes out with the front-desk wake token and the desk's session generation, like the fleet notices.

## The writer's membership read

Both checks read lane membership ids across all lanes in the writer (`effective_membership_ids_conn`, the store's
own writer-safe form). It was timed at 500 active lanes of 20 items each in about 1 ms with no goal
observations (`tests/test_fleet_checks_budget.py` fails above 0.5 s). The scan is bounded at 500 lanes: flag it
for review before the fleet has 500 active lanes, and re-measure with goal observations present.

## Rollback

Set the check's mode to `off`, or run `agent-orch heartbeat check-remove <key>`. The tables
`v2_fleet_check_state`, `v2_fleet_check_evidence` and `v2_fleet_gap` (and, for guidance, `v2_guidance_cursor`,
`v2_guidance_batch` and `v2_guidance_gap`) are additive and may stay in an older daemon's database. An older
daemon ignores the settings and the `fleet_gap`, `fleet_check_fault` and `guidance_batch` notices. Set the checks
`off` first so no such notice is queued when the older daemon starts.
