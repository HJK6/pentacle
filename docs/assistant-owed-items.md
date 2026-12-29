# Assistant owed items

The daemon keeps a composite-owned record of explicit follow-up work. It does not infer promises from prose. Records survive front-desk rebinds. Only the current verified front desk and an operator credential may write; the current ruling advisor may also read.

## Direct promise posts

The direct writer uses `PENTACLE_THREAD_PROMISES_ENABLED`, which defaults off.
It requires an applied inventory, strict publication, the ordinary thread
registry and reply mode, and the primary assistant's verified home writer. A promise belongs
to one thread and its original audience. The current visible owner posts
the commitment, a delay, or the result separately from any answer. The
current desk uses a proactive prose result in the assistant's protected home.

```sh
agent-orch thread-ledger thread post '<thread-id>' --key build-promise \
  --message "I will send the map export build when it ships." --owes "Map export build" --owes-due +2h \
  --owes-shipped spec_fixture__map_export --owes-candidate spec_fixture__map_export=map-export-2.4.0
agent-orch thread-ledger thread post '<thread-id>' --key build-delay \
  --message "The device checks are still running." --updates '<owed-id>' --expected-revision 1 --owes-due +3h
agent-orch thread-ledger thread post '<thread-id>' --key build-result \
  --message "The validated build is at https://downloads.example.org/map-export/2.4.0." \
  --closes '<owed-id>' --expected-revision 2 --shipment-report spec_fixture__map_export=report-map-export-2-4-0
```

In this example, the shipment report records deployment of `map-export-2.4.0`
for `spec_fixture__map_export`. Use the owed ID returned by the opening post.

For the primary assistant, use `agent-orch assistant publish --proactive --publish-kind prose
--note-type result --tag thread:<verified-home-id> --request-id <stable-key>`.
Include `--ref message:<home-input-id>` for an opening or
`--ref owed:<owed-id>` for a delay or result. Supply the same promise flags
as the examples. The visible message records the UTC check-in. History
renders it in the reader's time zone. Exact retries return the saved result
under current authority. Reuse the same key and fields for a retry.

For linked work, use `--owes-spec <spec-id>` for acceptance and
`--owes-shipped <spec-id> --owes-candidate <spec-id>=<build>` for shipment.
On a fresh shipment result include `--shipment-report <spec-id>=<report-id>`.
The daemon verifies the original build, current requirement, exact installed
deployment receipt and audience. Past publications, automated posts, delegated
answers, silent changes and ambiguous deployment evidence leave the promise
open. The caller gets a refusal and the current desk gets one private notice.

The existing due scan delivers one private reminder per open check-in revision.
If a delivery is uncertain, the daemon holds the original receipt and alerts
the desk privately. Reassignment preserves due state and confirmed delivery.
An ordinary scheduled deferral with retained staffing preserves the original
destination and time. Reopen it through the authorized thread operation before
posting. Finishing a thread or relinquishing custody through a managed return
requires resolving its open promises. The ordinary history owns its receipts.
The registered Chat in Threads displays them in the thread's view of Chat.

### Review and import legacy rows

Keep direct writes paused during review. The current verified desk can
preview a private mapping with `agent-orch assistant owed reconcile
--home-thread-id <verified-home-id> --mapping-file <path>`. Each map entry
uses a legacy owed ID and has `thread_id`, `opening`, `publication` and
`due`. Supply the opening key and the visible receipt that stated the time.
The receipt for an undated item must contain a line with the owed ID and the
offset-bearing UTC time, separated by a space. A linked shipment also needs
a `candidates` map from spec to build, with a visible line containing the
owed ID, spec ID and candidate.

The preview returns counts for open, closed and task rows, blocking owed IDs,
the home and a digest. The digest binds the owed preimages, sources, receipts,
work links, notice state and authoritative send evidence. A separately approved
apply supplies the same map and `--apply-digest`. Apply imports only open
promises in the verified home, preserves the original IDs and delivery markers,
and fences the earlier writers and repeat schedules. A changed row or receipt
requires a fresh review. An identical apply returns its existing receipt.

For rollback, pause the direct writer and keep the compatible reader on the
current store. Retain the prior inventory, accepted map and new receipts.
The cutover fence holds legacy promise mutations after pausing. Keep private
task reminders on their existing path. Restore mutation and reminder dispatch
only after the compatible candidate verifies the saved revisions and receipts.

## Legacy publication and recognition

These commands apply to the legacy writer before the direct cutover.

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

## Legacy work links

`PENTACLE_ASSISTANT_WORK_LINKS_ENABLED` (default off) is the single rollout
setting for work links. It is independent of `PENTACLE_ASSISTANT_OWES_REQUIRED`.
The readers below run either way; only the writes, refusals and prompts
described here need it.

**Declaring at opening.** With the setting on, every new promise is classified
once and the choice is kept beside it in `v2_assistant_owed_work`. It is work
unless the desk declares otherwise:

- `--owes-spec <spec-id>` (repeatable) links a spec that must be accepted.
- `--owes-shipped <spec-id>` (repeatable) links a spec that needs only its
  verified shipment.
- `--owes-message-only` declares a promise that needs no work. It cannot carry
  links.

The same choices apply to a single final, a reply-set final of any size, a
proactive result note, `send-file`, and a recovered opening with
`agent-orch assistant owed open --spec-id … --shipped-spec-id … | --message-only`,
including on an acknowledgment key. Links are canonical spec IDs, each named
once, up to 20. A malformed or repeated ID refuses the whole publication. A
well-formed ID that the work index does not know is kept and shown as missing
so the reply is never delayed. A work promise without links, including one
given only `--owes-lane`, opens as an **unlinked exception** that the brief
shows as needing links. The lane is kept on the row for audit; it is never a
link. Acknowledgments, `--owes none` and private task reminders never create
work.

The opening declaration is immutable. An identical retry of a publication
replays. A recovered `owed open` on the same source and label is compared with
the classified opening even with the setting off, and a changed target
conflicts. A retry with a changed link set or declaration conflicts and rolls
back. A publication made before the setting existed replays with its original
single `--owes-spec` and no conflict. With the setting off, one spec behaves as
before, and multiple specs, `--owes-shipped` or `--owes-message-only` refuse
with `assistant_owed_links_disabled`. The command line sends one spec as a
string so an older daemon reads it unchanged.

**Progress is derived on read.** Each active link reads the work index on
every request: `met` (completed, or for a shipped link a verified deployment in
the handoff change's release outcomes), `open`, `parked`, `dropped`
(deprecated), `missing` (unknown, missing or ambiguous) or `unknown` (stale
observation, unavailable index or unavailable release record). Uncertain data
is never met. The promise is `met` when every active link is met, `attention`
when any link is dropped or missing, `unknown`, `parked` when every unmet link
is parked, otherwise `open`; message-only promises read `message` and links-less
work `unlinked`. `show` and `list` add `commitment`, `links`, `progress` and
`met` to classified items; unclassified legacy items are unchanged.

**Parking.** An item is parked by the blocked item's `parked:` Tracking
declaration, a `backlog` Status beginning “Set aside” (work/README.md), or an
explicit park of its goal or lanes within that scope. A goal park covers its own
registered lane's membership, so a member with no lane, or only done lanes, is not
goal-parked; a lane park covers that lane. An item with another active
lane membership stays visible there unless it is set aside at item level. A
`done` lane is neither active nor a park, so an unfinished member shows by its
own status. Ordinary backlog and free text never park. One derivation serves
the queue row, the promise progress and the brief, so they always agree.
Settlement, prompt eligibility and the dispatch guard skip it: parked and open
are equally unmet there, so they read only the named specs and never the whole
membership. A
parked link leaves the active list without cancelling the promise; an unpark is
just a new observation.

**Settlement.** The rules hold for classified work whatever the setting, so a
rollback keeps its protection. A work promise, linked or not, refuses `--void`
(`assistant_owed_void_refused`). A delivered close, by `--closes` on a final or
result note or by `owed close --delivered-by`, needs every active link met
(`assistant_owed_work_unmet` lists each link). A prior verified publication may
be cited without sending again, under the same evidence rule as `--closes`: a
later final reply or a proactive result note. The publication that opened the
promise, any other key of that same event (a batched final stores one per
answered input), and an acknowledgment never prove delivery
(`assistant_owed_evidence_invalid`). An operator withdrawal or supersession settles
it as before. Message-only and legacy items keep the earlier rules.

**Corrections.** `agent-orch assistant owed relink <id> --reason "<20-300
characters>" [--by-message <id>]` records a correction in
`v2_assistant_owed_link_events` with the before and after link sets, actor and
reason. `--add-spec-id`/`--add-shipped-spec-id` add links and `--drop-spec-id`
ends one; dropping and adding together marks the old link `replaced`. The
result may hold at most 20 active links. An exact
replay is a no-op. An unclassified legacy item is reconciled explicitly with
`--work` (and links) or `--message-only`; nothing is reclassified
automatically. A classified commitment cannot change; withdraw or supersede it
with operator evidence instead. Relinking needs the setting.

**Prompts.** With the setting on, the existing outbox pass sends the bound desk
one **result** prompt through the `owed_due` kind when the last link requirement
is met, and one **relink** prompt when a link becomes dropped or missing, even
while sibling links are unfinished. Each prompt has its own episode
(`link:<owed-id>:<kind>:<signature>`), so a delivered deadline notice never
swallows it and it never marks the deadline delivered. The signature is the
link set, so a delivered prompt is not repeated after a reopen, a restart, a
rebind or a handoff; a handoff carries a pending prompt under its original id.
A lost delivery callback is reconciled from the outbox. The desk delivers the
result itself and closes the promise with `--closes`.

Each pass reads one page of whole open work promises (100 by default) after a
cursor and evaluates every active link of each together, so a promise is never
split and every promise is reached in turn. At dispatch the guard checks again:
the setting must be on and the promise's full current link set must still call
for the same prompt and signature. A replacement, a withdrawn shipment or a
rollback before dispatch retires the queued prompt without recording a
delivery; if the same condition returns, a fresh notice is queued and delivered
once.

**The generated queue.** `agent-orch assistant owed queue [--group G]` returns
every nonterminal spec in the work index once, in the groups attention,
active, ready, backlog, waiting and parked, with its lanes, live assigned
leads, priority rank, open questions, expected wait and linked promises. The
counts cover every row before any preview, `unmapped` counts specs in no lane,
and `promises` lists every open item with its progress. Attention holds
unknown or missing observations, open operator questions, expected waits that
are due, ended or unverified, and shipped items awaiting closure without a valid
wait. Waiting holds valid expected waits; a shipped item under one stays Waiting
with `shipped: true` until the review. Each row's `wait` carries the wait's own
`state`, `until` and `reason`, separate from the row's attention `reason`. Open
questions come from the same reader as the brief: current producers only, plus
held questions. An unavailable question reader is reported as
`questions_available: false` (and in the brief's Work line), never as zero
questions. The read runs on the
feature reader and does not take the writer.

## Legacy due delivery and switch

Each outbox pass queues an overdue open item for the currently bound desk. The durable notice identity includes item, recipient and generation. Its guard retires stale recipients and closed items. Successful delivery records `due_notice_at`; tick also reconciles durable outbox completions if a process stopped before the delivery callback. With no binding, nothing is queued. These notices bypass the digest but retain normal outbox delivery safety.

With a bound desk and the updated CLI, a final prose reply to an operator-written dispatch needs `--owes none` or `--owes "label"`. This also applies after an upgrade. Older clients can still reply. The updated CLI advertises `assistant_owes_v1` during connection setup. Set `PENTACLE_ASSISTANT_OWES_REQUIRED=0` to pause this check or `1` to require it even for older clients. All batch members must be operator-written for this requirement. Desk dispatches, scoped or outside-assistant input, status acknowledgments, questions, other reply kinds and proactive notes do not trigger it. Other owed features work with the switch off. Existing-key retries are compared before this requirement is evaluated.

## Per-reminder follow-up

A **private task reminder** stays open until the user marks it done or cancels it; sending or reading a nudge never completes it, and `--closes`, `--delivered-by`, `--withdrawn-by`, `--superseded-by` and a desk `--void` all refuse a task (`assistant_owed_task_close_invalid`); only the user's `done` or `cancel` closes one. A record with no follow-up row is the legacy one-shot and behaves exactly as before.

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

`tests/test_assistant_owed_links.py` covers declarations, the rollout setting
and rollback, settlement, prompts across handoff, rebind and a lost callback,
each parking signal, the queue and a sanitized replay of the four incidents
that motivated it. `tests/test_assistant_owed_links_socket.py` runs an isolated
daemon for a group above 16 inputs across restart, an acknowledgment recovered
once with links, partial finals, a concurrent arrival, a ledger outage and one
synthetic result delivered to the bound desk.

This source change does not enable the switch, create or change a live reminder or setting, publish guidelines, migrate live records or authorize deployment. The new tables are created empty on start. Rollback leaves the additive table unread and preserves all existing row shapes; disabling the switch removes its sole new mandatory-field refusal.
