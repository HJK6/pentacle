# Assistant owed items

The daemon keeps a composite-owned record of explicit follow-up work. It does not infer promises from prose. Records survive front-desk rebinds. Only the current verified front desk and an operator credential may write; the current ruling advisor may also read.

## Publish or recognize work

Both `agent-orch assistant publish` and `agent-orch send-file` accept:

- `--owes none`, or `--owes "a short label"`
- `--owes-due +2h` (also minutes/days, or an offset-bearing ISO-8601 timestamp)
- `--owes-spec <id>` or `--owes-lane <id>`
- Repeatable `--closes <owed-id>`

A label opens one item in the same transaction as the publication. A final prose reply can close open items as delivered; a proactive result note can do so too. No flags are added to stored publication payloads or route rows. The new `v2_assistant_owed` table holds all links. Repeating a publication key with the same flags or neither flag returns the original IDs without repeating effects. Conflicting effects refuse and roll back the entire publication.

Only assistant publish supports a batch reply. Its item references the head message and records every member. Send-file remains single-reply only.

For work recognized later:

```sh
agent-orch assistant owed open --label "return the result" --message-id <id> --due +2h
agent-orch assistant owed list
agent-orch assistant owed show <owed-id>
agent-orch assistant owed close <owed-id> --delivered-by <publication-key>
agent-orch assistant owed close <owed-id> --withdrawn-by <later-operator-message-id>
agent-orch assistant owed close <owed-id> --superseded-by <later-operator-message-id>
agent-orch assistant owed close <owed-id> --void --reason "This item was opened in error"
```

The primary composite is the default; `--composite-stream-id` selects another. Open also accepts `--publication-key` instead of `--message-id`. Repeated explicit opens with the same source and label return the original item, even after its due time. Labels are trimmed plain text, 1–160 characters; control characters are refused. A void reason requires 20–300 characters. Times normalize to UTC; a newly assigned deadline must be future. Spec and lane IDs are labels, not authority grants or external-system lookups.

Delivered evidence must be a publication of the same composite newer than the source. Withdrawal/supersession must cite a later operator-written message of that composite. Source and evidence messages are read through the retention history reader. Show returns their original stored text, never a retyped copy. `list` shows open items by deadline (overdue first), then oldest; undated items follow dated items. `--closed --since <offset-bearing-time>` excludes voids; `--void` lists voids separately.

An `owed:<id>` proactive reference is allowed on result, problem, reminder and other notes. A reference alone does not close anything.

## Due delivery and switch

Each outbox pass queues an overdue open item for the currently bound desk. The durable notice identity includes item, recipient and generation. Its guard retires stale recipients and closed items. Successful delivery records `due_notice_at`; tick also reconciles durable outbox completions if a process stopped before the delivery callback. With no binding, nothing is queued. These notices bypass the digest but retain normal outbox delivery safety.

`PENTACLE_ASSISTANT_OWES_REQUIRED` defaults off. When enabled, a final prose reply to an operator-written dispatch must provide `--owes`. All batch members must be operator-written for this requirement. Desk dispatches, scoped or outside-assistant input, status acknowledgments, questions, other reply kinds and proactive notes do not trigger it. Other owed features work with the switch off. Existing-key retries are compared before this requirement is evaluated.

## Per-reminder follow-up

Two outcomes stay separate. A **desk promise** closes on delivery evidence or a valid operator change, as above. A **private task reminder** stays open until the user marks it done or cancels it; sending or reading a nudge never completes it, and `--closes`, `--delivered-by`, `--withdrawn-by`, `--superseded-by` and a desk `--void` all refuse a task (`assistant_owed_task_close_invalid`); only the user's `done` or `cancel` closes one. A record with no follow-up row is the legacy one-shot and behaves exactly as before.

### Setting

One setting per reminder: an interval, an optional daily local time with an IANA timezone, and extra notices of `0`, a count (up to 1000) or `unlimited`. That covers three choices: once (`0`), bounded (`N` extra at an interval) and until done (`unlimited`, usually a daily local time). Intervals are 60 seconds to 366 days; a local time needs a whole number of days. Invalid values refuse atomically (`assistant_owed_followup_invalid`).

Additive side tables hold it; `v2_assistant_owed` keeps its shape:

- `v2_assistant_owed_followup`: kind (`promise` or `task`), the task text, the immutable request key (a hash of the text first asked for), the setting, schedule `revision`, state (`active` or `paused`), `next_at`, `sent`, and the last accepted operator message.
- `v2_assistant_owed_receipt`: one row per delivered notice, keyed `<owed-id>:<revision>:<occurrence>`, with the publication key of a task nudge, the slot's original `due_at` next to `delivered_at`, a `stale` state for a late callback after an edit, and the count of collapsed slots. `show` returns the latest receipts with `late_s`, so lateness is observable.

### Task reminders

```sh
agent-orch assistant owed remind --message-id <operator-message> --text "<approved text>" \
  --local-time 09:00 --tz America/Chicago --extra unlimited
agent-orch assistant owed remind --message-id <id> --text "..." --at +2h --every 1d --extra 2
```

`--message-id` is the user's message that asked for it. The request identity is that message plus the text first asked for; a retry after the text was edited returns the original reminder, while a different text from the same message is a second reminder. A task takes no spec or lane. Its text lives only in the follow-up table: the owed `label` is the generic `private task reminder`, so briefs, lane summaries and outbox notices never carry it. `show` and `list` return it to the operator and current desk only.

A nudge is one proactive prose publication in the private primary-assistant chat (note type `reminder`, ref `owed:<id>`, key `reminder:<id>:r<revision>:o<occurrence>`), written by the daemon as the bound desk. No model runs and nothing goes to a lane or the outbox. The guard, receipt, publication and next time commit in one `BEGIN IMMEDIATE`, so an edit, pause, snooze or completion either lands first and voids the send, or lands after it; there is no uncertain attempt to retry. Live fan-out runs after the commit and is best-effort with no duplicate on retry; the durable event is the delivery. This change adds no mobile push for the primary assistant composite; a push hook is used only where the composite has one. The event carries `origin: daemon_reminder` and no `actor_generation`, so the desk's turn mirror and any desk-activity reader can tell it from a model turn, and it never changes desk activity. The current bound desk is only the authorized publisher.

Only a refusal that means the desk cannot publish now (provenance or projection unavailable) holds a reminder silently; it stays due, never goes to a lane, and once the desk is back the next pass sends one nudge that keeps the original due time. Any other error rolls back that reminder alone, is logged once per schedule revision and listed in `OwedItems.faults`, and the other reminders in the pass carry on.

### Desk promises

A promise with a setting gets internal follow-ups to the current desk through the existing `owed_due` outbox kind (id `owed_due:<id>:r<revision>:o<n>:<desk>:<generation>`, generation-fenced, so handoff follows the current desk). The first follow-up is armed from the first delivered due notice. Its guard retires a stale revision, a closed item or a changed binding; the delivered callback, or the tick if the callback was lost, writes the receipt and arms the next one. Only a current-revision receipt advances the schedule. One occurrence has one live notice: a handoff carries the pending notice to the new desk under its original id and the tick reuses it, and a notice already attempted stays until the outbox reconciles it, so neither is answered with a second notice. An ignored promise stays open and visible; only the desk judges it.

```sh
agent-orch assistant owed open --label "result" --message-id <id> --due +2h --followup-interval 30m --followup-extra 1
agent-orch assistant owed edit <owed-id> --by-message <operator-message> --followup-interval 1h
```

The reviewed default is one extra notice 30 minutes after the first delivered due notice. It is **off** and needs operator approval to turn on: it applies only to promises opened while `PENTACLE_ASSISTANT_OWED_PROMISE_FOLLOWUP_DEFAULT` is `1`, `true`, `yes` or `on`. An explicit `--followup-interval` always works. Nothing in this change sets that switch. The follow-up is chosen when the promise is opened; a promise opened without one stays one-shot, and `edit` refuses it with `assistant_owed_followup_absent`. A null extra count means the default (none for a task, one for a promise), never `unlimited`.

### Schedule, restart and clock

The existing five-second outbox pass runs the due check from `next_at` with a read-only probe; nothing waits on the heartbeat. The probe sees only open items, and a promise only once its due notice is delivered, so a waiting promise or a closed reminder never takes the writer. After every send, resume or edit, `next_at` is computed after the current time, so a long outage collapses to one nudge (the receipt records how many slots were skipped) and a restart cannot flood. Interval repeats keep their cadence from the scheduled time (stored as `cadence_at`), and a snooze never moves it: after the snoozed nudge the original slots resume, across a restart too. A local time that does not exist on a spring-forward day fires at the next valid local minute; a repeated one fires once, on its first pass, because each daily slot is keyed by its local date.

### Changes and replies

`done`, `cancel`, `snooze --until`, `pause`, `resume` and `edit` each require `--by-message <the user's message>`, which must be a later operator-written message and is never reused for a different change: an exact replay is a no-op, and the same message with another action or value is refused with `assistant_owed_evidence_invalid`. Every change bumps the schedule revision, which retires any queued notice for the old one. A snooze moves the next occurrence only, with no repeats before it expires, then the normal slots resume; pause, resume, edit and cancel affect that reminder alone. Resume keeps a first notice that was never sent and any future time (a snooze included); it only skips a repeat that came due while paused.

The reminder is resolved from the message's reply target: a reply to a nudge maps through the receipt table, scoped to this conversation, to exactly one reminder. Only a message with no reply target at all may fall back to the one open task that has been nudged, or to an id the desk names. A reply target that is not a nudge of this conversation is refused with `assistant_owed_reminder_ambiguous` and the candidate ids, and nothing changes. An explicit id that disagrees with the reply target is refused. A reply to a nudge is admitted even though a nudge is a proactive note (other proactive notes still refuse with `assistant_explicit_reply_unresolved`), and its dispatch carries `reminder_ref: <owed-id>` so the desk runs the verb without guessing. A reply to an ended reminder is admitted; the verb reports it is already closed and nothing re-arms. The desk handles the reply; the daemon does not parse a bare "done".

## Validation and release boundary

Unit tests cover transactional open/close, replay, authorization, evidence, archived messages, refs, due state and a prior-release reader. `tests/test_owed_followup.py` runs the follow-up cases on a virtual clock over 30 days: all three choices, restart collapse, handoff, edits, pause, snooze, cancellation at dispatch, both daylight-saving transitions, stale receipts, callback loss, wrong-recipient and private-text checks, and a reply of done to the actual nudge that stops the next day's send. Socket smoke tests run an isolated daemon child with the actual server/store/outbox/CLI and a synthetic provider, covering publish and send-file. They require the repository's isolated tmux test namespace even though no model is invoked.

This source change does not enable the switch, create or change a live reminder or setting, publish guidelines, migrate live records or authorize deployment. The new tables are created empty on start. Rollback leaves the additive table unread and preserves all existing row shapes; disabling the switch removes its sole new mandatory-field refusal.
