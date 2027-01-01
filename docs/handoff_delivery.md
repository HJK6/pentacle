# Handoff delivery and recovery

A successful handoff takes no extra setup. The open question retains its ID,
deadline and card. A reconnect opens the successor's chat. An answer or guarded
action still requires the current generation and the original authorization.
Changing an implicit parent can change the action and invalidate that match.
A plain lead replacement leaves an ordinary seat question with its producer. Closing the
producer without a successor keeps the existing expiration rules.

Thread questions retain the original author. The thread binding determines
the current handler. Use the authorized question status to see that handler
after a lead change. The receipt lists only questions held directly by a seat,
so an interrupted transfer cannot identify a former lead as the current owner
based on authorship alone.

## Read the result

Use `agent-orch spawn-status KEY` with the original spawn key or
request ID. Add `--host HOST` with the host of the successor when it runs elsewhere. Read `outcomes[].handoff`. The
immediate spawn reply also includes `handoff`. Delivery proves that the seat
was admitted. A schedule can already be `fired` while handoff is incomplete.

- **Complete** means the recorded successor received custody and the daemon
  proved retirement and settled any applicable grant. A repeated request
  returns the same outcome.
- **Pending or retryable** means the daemon owns recovery. Keep the key and
  both seats intact. A request that lost its reply can report an indeterminate
  result. Check the stored receipt before acting.
- **Manual** means automatic recovery stopped. The desk should read the
  stage, error code, both generations, `affected` IDs, current `owners`,
  any `question_history` and the last committed steps. Record any unresolved
  references against the original operation for authorized disposition.
  Keep the surviving owner open. Do not reissue a permission, redirect to a
  reused name or spawn a replacement to settle the receipt. Old incomplete
  receipts without sufficient proof are read-only and may lack these fields.

The receipt saves the moved notice and hold IDs in the same transaction as
their ownership changes. If the card address commits before the guard moves,
recovery finishes the guard transfer and refreshes the open card by ID for the
verified successor. A retry after that step leaves the published card alone.

The daemon logs the original key, stage and reason for a stopped handoff.
A watch key collision stops the first attempt before question transfer.
Registration and cancellation keys share one namespace, including cancelled
rows. On recovery the daemon gives only conflicting incoming records unused keys
and saves the mapping in `rekeyed` in the same transaction. Use the immutable ID
to match `request_id` or `cancellation_request_ids` in `wake list` or `watch list`.
Two accepted IDs with the same text still represent separate reminders.

A request can time out waiting for the lifecycle lock during scheduled boot.
Check the original request ID and the current owner's list, including the
mapping above. A stale generation cannot register or cancel. A timeout alone
proves neither acceptance nor cancellation.

## Handoff of a thread's lead

An agent that leads an open thread hands over only with `thread-ledger thread
replace`. `spawn --handoff` refuses it before anything starts. That operation
uses this same custody move after its successor has confirmed. Once an ordinary
handoff has claimed its successor, its agent is given no thread: `thread lead
set` refuses it with `thread_lead_being_replaced`. If it got one just before
that, the move stops and the desk decides.
Protected seats keep their own handoff. See
[Replace a thread's agent](reference/thread-ledger.md#replace-a-threads-agent).

## Recovery boundary

Startup and the existing recurring spawn reconciliation share a queue for
unfinished deliveries and undelivered intents. A recurring pass handles at most
one operation. The authoritative daemon checks the original request, payload,
caller, generations and receipt revision. A matching live caller or parent can
retry the same request. Retired callers have only their existing receipt access.
Recovery never redispatches the schedule or starts another successor.

A retired protected assistant can repeat its original request with the same
idempotency key to recover the receipt. When the objective was omitted or
blank, the service derives it again from the same prompt, title or default.
It checks the owner, generation and key before reading an uploaded prompt.
The upload must still be readable. A changed prompt or objective conflicts.
This lookup cannot send another prompt or transfer authority.

With both generations open, the daemon checks current custody again to pick up
late arrivals. It retries recoverable conflicts up to three times. After its own
proved close it can finish a missing grant carry or receipt write. A replaced
grant, unrelated close, lost generation, unproved effect or unavailable
successor requires desk inspection. A competing thread lead can report
`thread_lead_successor_conflict`. Later lead changes remain in force.

## Responsibility by path

A committed host transfer uses its own journal. An aborted transfer establishes
no successor. The table describes custody and eligibility. Original authorship,
historical decisions and delivery evidence stay intact on every path.

| Responsibility | Self or parent handoff | Scheduled handoff | Committed host transfer |
| --- | --- | --- | --- |
| Questions | Transfer ordinary open card and reply address | Transfer the same open pair after admission | Transfer ordinary questions by journal projection |
| Thread questions | Exempt from seat inventory because the handler follows the thread lead | Exempt under the same thread binding | Exempt from projection because the thread retains the author and resolves the handler |
| Consent and proxy questions | Exempt because authority is generation-bound | Exempt because dispatch conveys no consent | Exempt from ordinary question projection |
| Answers | Exempt completed answers as producer history | Exempt completed answers as producer history | Transfer the delivery address while preserving the accepted answer |
| Guarded actions | Transfer undecided bindings for the identical action | Transfer undecided bindings under the same action check | Exempt from question projection because the guard has independent authority |
| Timers | Transfer accepted wakes with due time and immutable ID | Transfer accepted wakes including those admitted before the fence | Transfer timer rows and firing facts by generation |
| Child watches | Transfer subscriptions subject to child lifecycle | Transfer subscriptions subject to child lifecycle | Transfer parent and child references in the journal |
| Cancellations | Transfer request history and original targets | Transfer request history and original targets | Transfer cancellation rows with the owner |
| Notices | Transfer eligible unclaimed notices with their IDs | Transfer eligible unclaimed notices with their IDs | Transfer eligible undelivered notices under journal rules |
| Children | Transfer eligible direct children under reparent policy | Transfer under the recorded reparent setting | Transfer included parent links with the prepared bundle |
| Lane leads | Transfer exact open lane bindings | Transfer exact open lane bindings | Transfer bound and visible lane generations |
| Thread leads | Transfer only while the predecessor still leads | Transfer conditionally without overwriting later decisions | Transfer through the same conditional lead writer |
| Pending replies | Transfer eligible thread reply custody with the lead | Transfer eligible thread reply custody with the lead | Transfer eligible thread replies and unresolved direct routes |
| Grants | Transfer eligible lifecycle grant after proved retirement | Transfer only with the admitted generation and unchanged grant | Transfer the direct binding or applicable legacy grant at commit |
| Spec assignments | Transfer inherited tags unless explicitly overridden | Transfer under measured admission and current grant checks | Transfer retained assignment and grant provenance |
| Account choice | Exempt from recovery because launch settles account selection | Exempt because dispatch settles the launch binding | Exempt from receipt recovery because destination preparation checks launch |
| Holds | Transfer live advisory holds by owner generation | Transfer live advisory holds by owner generation | Transfer owner holds in the journal |
| Release authority | Transfer eligible carried grants with withholding preserved | Transfer only the rights verified at admission | Transfer existing provenance with the seat without creating a grant |
| Schedules | Exempt independent schedules with their own owner fence | Exempt the fired dispatch from resubmission | Transfer proven pending and retry-pending schedule references |
| Recurring rules | Exempt because rules have independent configuration | Exempt because one dispatch cannot change its rule | Exempt from the journal's pending schedule substitution |

**Known host-transfer limit.** A pending guarded action can remain bound to
the retired source even after the projected question receives an affirmative
answer. The old seat has retired and the new seat can receive
`question_guard_conflict`. Keep the original action and question references
for the desk. The separate follow-up is *Verify pending guarded actions across
committed host transfer*. A card alone confers no action authority.
