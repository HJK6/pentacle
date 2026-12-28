# Recurring reviews

A review is an opt-in contract on one existing recurring schedule. The scheduler
remains the sole launcher. The recurring ID identifies the review across edits
and desk changes. The daemon stores private evidence in additive SQLite tables.
Ordinary schedules continue using the existing transport fields.

| Run state | What the daemon knows |
| --- | --- |
| Scheduled | An occurrence exists and awaits admission or one bounded retry. |
| Running | The original desk and worker generations match the delivered brief. |
| Completed | The daemon accepted coverage from a matching done report and saved the result with its required receipt. |
| Failed | A launch, coverage or result requirement failed. The last accepted checkpoint stays available. |

The Scheduled view and recurring list prefer the last review state. The old
`fired` field records materialization and `missed_count` counts scheduler
skips. Neither establishes completion. Read private history for all occurrences.

## Enroll an existing review

Only the operator or current primary desk can manage review evidence. Ordinary
rule permissions still govern editing, pausing, deleting and requesting a run.
Use a schedule with the assistant parent, a named account held by the current
desk binding, and an inline prompt. Leave routed templates out of this pilot.

1. Pause at a known boundary. Save the rule, next occurrence, recipients, last
   report, database backup and installed artifact. Account for any open worker.
2. Match the last report to its source log. Stop on disagreement. Choose the
   audience at enrollment. Keep the schedule paused throughout this change.
3. Use a fresh UUID per mutation. Keep it for transport retries. For example,
   with shell variables set to a disposable rule and request ID, run

```sh
agent-orch schedule recurring review "$rule" enroll --request-id "$request" \
  --data '{"position":"source-revision","checks":["first-parent"],"monday":"rotation","evidence":"verified report and source log"}'
agent-orch schedule recurring review "$rule" history
```

4. After enrollment, have the authenticated operator edit only the inline
   prompt while paused. Replace instructions to write progress or publish with
   a read-only review and one normal report. This preserves the desk account
   only for paused, enrolled reviews. Check the account and binding again.
5. Resume only after the release owner authorizes the switch. Compare the
   first unattended run with its source range, dispatch, report receipt and
   output. Keep one producer per result.

Position is an opaque token of up to 512 characters. Use a source revision or a
timestamp with an offset. Define the named checks in the rule prompt. A change
review covers the first-parent range after the previous revision through the
new revision, inclusive. The optional Monday check uses the recurrence zone.
A missed rotation remains due. A fleet review covers priorities, active work,
changes after the prior position and bounded desk history. Record limitations,
optional omissions and references in the authorized report. Never put private
findings into a shared conversation.

## Evidence and recovery

Use the normal completion report. A quiet example of its `details` field follows.
Use the run and previous position from the delivered brief.

```json
{"review":{"run":"<run UUID>","previous":"source-revision","position":"next-revision",
  "checked":["first-parent","rotation"],"missing":[],"clean":true,"items":[]}}
```

For a nonempty result set `clean` to false and supply up to 100 items with
distinct `key`, `summary` and `evidence` strings. List all required gaps in
`missing`. Gaps leave the last accepted position in force. The daemon binds the
report to the dispatch, generation, parent and initial message. A log entry alone
cannot advance the review. The report author remains responsible for the truth
of the stated coverage. Ordinary child report routing continues.

Automatic identity uses the rule and UTC due instant. Supply `--request-id` on
manual runs and reuse it after a lost reply. The ID is scoped to the rule and
authenticated principal. Existing receipts survive enrollment and retirement.
A refusal includes the failed run and consumes the
invocation. Even after deletion the same caller can replay the original reply.
A fresh ID requests new work. Only proven capacity refusal without an admitted
child gets one retry after 60 seconds. Default `launch_s` is 300 and `finish_s`
is 1800 from delivery. Both accept 60 through 86400. Inspect uncertain launches
before any reissue. Dismissing a reminder does not clear an uncertain
attempt. Record recovery with evidence and `no_worker` set to true only after
confirming absence. Never kill a worker to clear a review.

Progress reports leave the run open. The delivery acknowledgement starts
the finish interval. The ledger writer must accept the report before the
deadline. The earlier queue timestamp is insufficient. Decision deadlines
also use writer acceptance and the recurrence saved at launch.
If polling was interrupted, the daemon uses the original delivery, report
and publication times. Conflicting terminal reports require investigation.

Each reconciliation pass checks the active due pointer independently of launch,
including after restart. A mutation preserves elapsed dues under the old revision.
Long gaps expand in bounded batches and share a private reminder. Paused time
creates no obligations. The on-duty desk receives outstanding conditions through
the existing outbound queue. A handoff rechecks the destination generation.

History returns up to 50 runs and outstanding conditions at a time. Pass the
returned `before` or `after_issue` in `--data` to continue. A `subject` lookup
also returns a closed condition. Compare `position` and `covered_through`
for each range. Inspect the original report by its `report` ID for source
proof, checks and limitations. Check names and positions are worker
declarations. Verify ancestry, rotation and time boundaries against the
actual sources before cutover. To record a disposition, use the current revision.

```sh
agent-orch schedule recurring review "$rule" address --request-id "$request" \
  --data '{"subject":"<subject>","revision":1,"decision":"recheck","due":"2030-01-01T12:00:00Z","evidence":"capacity check scheduled"}'
```

Use `recovered` with proof or `dismissed` with a reason to end a reminder.
A dated recheck creates one new alert when due. A late report can be supplied
as `report` on recovery. It must still match the original generation and
checkpoint with no intervening accepted or active run. Preserve the failed
occurrence and its recovery evidence. Delivery alone never clears an issue.

## Rollback

Pause the affected rule. Reconcile existing attempts, accepted positions and
any pending output. Save that evidence. Restore the earlier inline prompt
while still enrolled and paused. Check the binding, then use
`review "$rule" retire` with a fresh request ID. Removal is refused with
running, uncertain or pending work.
Before restoring an older daemon, drain review reminders through the current
guarded queue. Stop the writer and confirm zero rows in `v2_outbound_notices`
with `kind='review_due' AND delivered_at IS NULL AND terminal_at IS NULL`,
including leased rows. If any remain, retain the guarded version and resolve
custody first. Restore the previous settings at the reconciled
source boundary before restoring the previous artifact. Keep the additive
tables and all newer data. Verify history, authority, one active producer and
the next due instant. Never resume from a newer unconfirmed log entry.

## Findings and decisions

Use the same `agent-orch schedule recurring review "$rule" ACTION --data JSON`
command. Supply a new `--request-id` UUID for a new mutation and keep it through
retries. The authorized desk or operator reads `findings` with an optional
`after` cursor or `overdue` boolean. Supply `finding` for one decision history
with its latest 100 observations and changes. Read `history` for the source run
and report. A desk change transfers access to the current primary.

Every new finding starts open, owned by the desk, with a decision due at the
next recurrence even if the schedule is paused. Use `prior` on a report item
only for an identified earlier finding in the same review. An unchanged
observation creates no new decision or notification. If uncertain, keep the
items separate until the desk can reconcile them.

Every decision needs the current `finding`, integer `revision` and an
`evidence` reference. Stale writes fail. Retain the underlying proof for audit.

| Action | Additional inputs and effect |
|---|---|
| `accept` | Supply `owner`, a measurable `objective`, a future `due` with offset and, for an operator review, an authenticated operator decision with the matching `approval` key below. |
| `link` | Prefer existing work. Otherwise reserve one `work` spec ID before creating work through the normal process. Reconcile that ID after interruption. Repeat with the current revision and `proof` of the link. The missing link remains visible until verified. |
| `verify` | Supply boolean `passed`. Success requires later result evidence. For failure specify `next_action` and another `due`. A merge or delivery receipt alone cannot demonstrate impact. |
| `dismiss` | Supply a `reason`. Linked work is unaffected. |
| `reopen` | A verified regression needs a later observation. Reconsidering dismissal requires fresh approval. For an operator review the authenticated operator supplies `reopen:<finding>:<revision>` as `approval`. |

The desk checks the evidence behind references. Recording one grants no change
authority. A private factual correction can cite its corrected publication and
a subsequent check. Development and shipment promises stay in their existing
systems. The worker never creates work or acquires publishing authority.

## Private reports and decision questions

A timely private review completes when its matching report and coverage are
saved together. The desk sees new findings privately. No report opens a
thread or sends a batch. A later question has its own deadline and cannot
change the run result. An earlier required output keeps its original timeout
and failure history, even if its receipt is recovered later.

Enrollment defaults to `private`. A restricted review cannot send questions.
For operator decisions the authenticated operator enrolls with `audience` set
to `operator` and the primary assistant's `composite`. Reconcile prior work
first. Only after separate authorization may the operator use `grant` with
the same `composite`, boolean `enabled` and `evidence`. Use false to revoke.
Seat credentials never grant this permission. The legacy cutoff, append and
protected Home switches must be on. A missing or changed Home blocks delivery.

Only when the operator must decide, the current desk writes one focused
question and the minimum supporting evidence. Omit unrelated findings and
restricted details. Use a fresh request ID for each new operation.

```sh
agent-orch schedule recurring review "$rule" publish --request-id "$request" \
  --data '{"finding":"<id>","revision":1,"question":"Approve the count correction?","evidence":"Two records refer to the same entry.","due":"2030-01-01T12:00:00Z"}'
```

The daemon saves the exact message under `loop-review:<finding>:<revision>`
before calling the existing protected assistant writer. The writer checks the
current desk generation, enrollment, grant, audience, destination, revision,
open choice and message in the insert transaction. An answer or dismissal
cancels unsent intent. Operator acceptance requires authenticated operator
authority and the exact choice key as `approval`. A discussion, message or
free-form reference cannot substitute for that decision.

Inspect `findings` for pending questions. To recover, retry with the same
request and payload, or use a new request with just `finding` and `revision`.
Either path checks the original event, content, audience and filing. A
successor can recover a saved question without reconstructing its text.
A failed delivery uses the existing private desk reminder. Never rerun a
review to deliver a question. Only an operator request for discussion opens
an ordinary thread through the normal workflow. Link by finding ID. Closing
the discussion leaves the finding and future reviews intact.

## Earlier deliveries and rollback

Disable the old publisher and grants. An earlier batch or a `manual:` marker
is evidence for its run only. It never answers a finding and never counts as
its question, even if the batch names it. Each `grant`, also with `enabled`
false, checks the earlier batches of finished runs. A verified batch gets its
original receipt and a batch that was never filed is marked `unsent:`. The run
keeps its result. Conflicting evidence stays pending and blocks removal.

A finding from such a run is held until the authenticated operator confirms
that it still needs a question. Compare what actually reached the operator,
then include `reconcile` on `grant`. Dismiss a finding that needs none.

```json
{"finding":"<id>","revision":1}
```

Leave unknown cases held privately. A reopened finding is a new choice and
needs no confirmation. Review the saved proof in the finding's `check`.
Revoke the question grant before rollback, retain the additive
records, verify one producer and keep legacy grants and automatic sends off.
