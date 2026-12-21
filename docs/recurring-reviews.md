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
| `accept` | Supply `owner`, a measurable `objective`, a future `due` with offset and, for an operator review, the operator's `approval` reference. |
| `link` | Prefer existing work. Otherwise reserve one `work` spec ID before creating work through the normal process. Reconcile that ID after interruption. Repeat with the current revision and `proof` of the link. The missing link remains visible until verified. |
| `verify` | Supply boolean `passed`. Success requires later result evidence. For failure specify `next_action` and another `due`. A merge or delivery receipt alone cannot demonstrate impact. |
| `dismiss` | Supply a `reason`. Linked work is unaffected. |
| `reopen` | A verified regression needs a later observation. Reconsidering dismissal requires a new `approval` reference. |

The desk checks the evidence behind references. Recording one grants no change
authority. A private factual correction can cite its corrected publication and
a subsequent check. Development and shipment promises stay in their existing
systems. The worker never creates work or acquires publishing authority.

## Output and cutover

Enrollment defaults to `audience` equal to `private`. Private findings remain
in restricted history. The desk receives one private batch notice and can
inspect pending decisions. No thread is opened for a private or clean result.
Changing the audience of a review is forbidden.

For an operator-facing review, the operator must supply `audience` equal to
`operator` and the exact primary `composite` stream at initial enrollment. This
creates no publishing grant. Before switching, verify the deployed proactive
writer, the transactional destination check, the two thread settings
`thread.legacy.cutoff` and `thread.append.v2.enabled`, and the rollback
preimage. Keep the existing manual route while these prerequisites are missing.
Before the first grant of an enrollment, an actionable result stays with
the desk for manual handling. Its receipt starts with `manual:` and identifies
the saved report. It proves intake only. Check manual delivery separately.
The first grant requires earlier attempts, reports and missed intervals to
be reconciled. Ownership is recorded at admission, so a delayed manual result
cannot become an automated post. If intake finds an overdue publication,
the run immediately fails with the pending key and coverage intact. It does
not occupy the next scheduled run.

Only after separate release approval can the authenticated operator use
`grant` with the original `composite`, boolean `enabled` and `evidence`.
Use the same action with false to revoke. Even with seat operator equivalence
enabled, a seat token cannot authorize publication. Once switched, revocation
blocks fresh posts and leaves required output pending. Re-enrollment starts
with no grant. Never use historical decisions, links or original observation
references as later verification evidence. Whitespace around a reference
does not change its identity.

The daemon records pending output and accepted input coverage together. The
desk inspects the retained batch through `findings` and requests `publish`
with only the `run` ID in the data. A stable opening key binds the returned
thread once. Recheck the canonical destination every time. The existing writer
verifies public membership and lifecycle. A fresh reserved publication key
also requires synchronous validation of enrollment, grant, actor, binding,
body, tag and switch inside the insert transaction. An unavailable check
aborts the write. Other keys and prior receipts retain the writer's existing
behavior.

Reconcile an interrupted publish with the same run. The daemon checks the
event, filing, stream and key before recording a receipt. A failed destination
leaves one private reminder. Resolve the original destination or a verified
same-audience merge. Never substitute a thread by title. A timeout leaves the
run failed and its output pending. Recovery records the receipt without
rerunning the worker or erasing the failure. On rollback, reconcile pending
keys before returning publication to the previous producer.
