# Fleet checks

Fleet checks are cheap, configurable passes that run on the desk heartbeat's existing 30-second wake. They
use no model, spawn nothing, and change no lane, item or resolver row. Every check ships with mode `off`.

## Settings

Each built-in key has a mode and an interval, stored with the persistent heartbeat settings:

| Key | Mode setting | Interval setting | Default interval |
| --- | --- | --- | --- |
| `fleet` | `check.fleet.mode` | `check.fleet.interval_s` | 300 seconds |
| `guidance` | `check.guidance.mode` | `check.guidance.interval_s` | 86400 seconds, daily at 08:55 America/Chicago |

Modes are `off`, `observe` and `on`. An interval is a whole number of seconds from 60 to 86400. The daily
default follows its local wall-clock time through daylight-saving changes; any other interval is a plain
interval. A new kind of check needs a reviewed handler and a default in `thread_tags.py`; there is no scope
registry and no dynamic code.

The operator and the desk change settings without a restart, through the existing ledger setting path:

```sh
agent-orch thread-ledger setting set check.fleet.mode observe
agent-orch thread-ledger setting set check.fleet.interval_s 600
agent-orch thread-ledger setting get check.fleet.mode
agent-orch heartbeat checks
agent-orch heartbeat check-remove fleet
```

A malformed value or an unknown key is refused and nothing is written. `check-remove` deletes the key's
override so it reads as the default off. Its state, cursor and evidence stay. `heartbeat checks` shows each
key's mode, source (`default` or `override`), last and next evaluation, outstanding reason, failure count,
last error, cursor and the latest evidence. Both verbs are limited to the operator and the desk; the read is
lock-free.

Changing a check's mode or interval, or removing it, makes it due again from the new setting. Any mode other
than `on`, and removal, withdraw that check's notices that have not been sent.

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
- An unavailable read retries with backoff of 30 seconds doubling to 10 minutes. The third failure in a row
  in `on` mode raises one persistent `fleet_check_fault` notice to the desk; observe mode records the failures
  without a notice. A successful pass clears the failure count.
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

A gap must hold for 10 minutes. Then, at dispatch, the lane is classified again. If an unattended
item-tracking notice already exists for an affected item, the gap is recorded against that notice and nothing
new is sent. Other items go in one `fleet_gap` notice per pass to the current desk, fenced on its
generation. It is sent once per item per gap occurrence, and a gap that ends starts a new occurrence if it
recurs. A desk handoff moves an unsent notice to the successor through the existing custody move.

The notice is a request for a decision. It takes no action, files no staffing request, and does not close
anything. Existing inactivity and item-tracking escalation are unchanged.

## The guidance check

The guidance key is wired to a stub that records `{"handler": "stub"}`, so enabling it checks the schedule and
the evidence path only. Merging the guidance cursor does not change that: nothing registers a real handler
automatically. The real wiring is a follow-up integration change, built and independently reviewed after the
cursor merges, against its actual API. It must pass the cursor's own configuration type, run it outside the
writer's transaction because the cursor opens its own, and keep its git reads off the writer.

`fleet_guidance.load_config` is ready for that change. It reads the owner-only JSON file named by
`PENTACLE_GUIDANCE_CHECK_CONFIG` with `repo`, `packet_dir` and a `scopes` list, returns the scopes unchanged and
has no default: a missing, unreadable or invalid file is an error. `register_handler("guidance", handler)` is
the only way a handler replaces the stub.

## Rollback

Set the check's mode to `off`, or run `agent-orch heartbeat check-remove <key>`. The tables
`v2_fleet_check_state`, `v2_fleet_check_evidence` and `v2_fleet_gap` are additive and may stay in an older
daemon's database. An older daemon ignores the settings and the `fleet_gap` and `fleet_check_fault` notices.
