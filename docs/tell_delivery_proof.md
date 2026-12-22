# Tell delivery proof

A tell's ID binds its resolved target and original payload. A same-ID retry
never pastes or presses Enter again. Reusing an ID with a different payload or
resolved target is a conflict.

Ordinary tells retain their original pre-input event watermark, lifecycle
generation, session birth and exact wire text. After input admission and before
the first paste, the existing tell table durably records `proof_unavailable`
custody, with zero confirmed attempts. This is an unknown outcome, not a claim
that input happened. The result can replace that prepared row only through an
exact payload-and-anchor comparison in the existing promotion transaction.

Send and tell capture their pre-input watermark with a current-session durable
row-ID lookup, without decoding or projecting history. Proof polls select only
rows above that watermark, newest 500 raw rows first, then decode, project and
return them oldest-first. This preserves the former projected-tail result after
watermark filtering, including undecodable rows consuming the raw-row limit.
An undecodable newest row can raise the numeric watermark without changing
proof eligibility: subsequent events receive larger IDs. Both reads retain the
current `sessions.created_at` fence; proof rules and deadlines are unchanged.

A caller cancellation, proof-reader failure, or daemon restart between
persistence and paste cannot authorize a second paste. Definite input-admission
refusals occur before this receipt is prepared. Pending custody is already
visible to first-pin readiness while input or proof is in flight; the global
pin decision lock is never held across delivery or evidence waiting.

If native USER evidence arrives
after the initial confirmation window, a same-ID retry can reconcile the
original receipt. The evidence lookup and promotion run in one Store
transaction. They require an exact post-watermark USER or authenticated TELL
event from the original stream and lifecycle. Retained events older than the
live tail remain eligible.

Another overlapping identical bare input, multiple matching events, missing
original anchors, a changed lifecycle, or unavailable evidence cannot prove
delivery. The receipt stays pending and input is not repeated. Existing legacy
rows are never given fabricated pre-input anchors. A later unrelated reply,
pane text or elapsed time cannot acknowledge them.

This reconciliation uses the existing tell request and promotion boundary. It
does not add an acknowledgement verb, a background input sender, or a mutation
to ledger reads. Custody and lifecycle disposition of a holder whose original
proof cannot be recovered require their own authorization.

The focused regressions are `test_tell_late_proof_ack_diagnostic.py` and
`test_tell_late_proof_controls.py` under `services/chat-stream-v2/tests`.

## Outbox delivery outcomes after a handoff

The [handoff delivery contract](handoff_delivery.md) describes the separate
spawn receipt, pending question and reminder custody, and how to inspect a
stopped transfer. A successful tell does not prove handoff completion.

The [outbox](../services/chat-stream-v2/README.md) creates one delivery outcome
per adverse notice. Its original target and generation stay in metadata. Before
input, a closed target can pass that outcome through a unique chain of direct
handoff proofs matching both generations and the successor pointers. A pointer
created after a crash without a handoff proof, an ambiguous chain, a cycle or
an unavailable generation falls back to the bound primary desk. Desk aliases
continue to follow the current binding. Without a destination, the queue
returns the attempt and checks again after 30 seconds.

Only `delivery_outcome` and `delivery_uncertain` use a fresh lease owner per
claim. The transaction admitting input checks the lease, route and generation,
then saves the attempt mark and pre-input tell together. A stale worker cannot
paste, renew a replacement lease or settle another claim. An ordinary live
desk outcome can instead transfer custody to a digest hold in one transaction.
Closed-sender recovery and uncertainty advisories wake the desk directly so an
unresolved delivery reaches a live owner even without another desk wake.

A backend that persists routine ingress without provider input settles the
current claim as record-only. A pre-input refusal, including a changed
session or unavailable watermark, retries with backoff capped at one minute.
Neither the ordinary attempt budget nor the age of the notice discards it.

The pre-input transaction pins a new attempt and starts a 30-minute proof
deadline. Receipt loss, loss of the target or exhaustion of the retry budget
moves the next proof check to the deadline. No subsequent claim can paste
the outcome again. Losing the target queues one informational advisory
identifying the tell and seat. Positive proof committed before settlement
completes the original and cancels any unattempted advisory.

At the first drain on or after the deadline, an unproved attempt leaves the
queue with terminal reason `outcome_uncertain`, disposition `uncertain` and
no delivery timestamp. That transaction queues the advisory if none exists,
directly to the bound desk even if the original target is still live. With no
desk the advisory waits for a binding. The advisory follows the same proof
bound and cannot issue another advisory, release work or create an outcome.
See [assistant transfer](assistant_transfer.md) for reconciliation and resume.

### Rollback to an older drainer

Stop and quiesce the daemon. Keep a consistent store backup. Before starting
a version without this fence, reserve every pending outcome and advisory in
the stopped store. Check the row count against the pending inventory and
verify that no matching row remains claimable. Keep the enforcing reader if
these checks fail. The old drainer cannot reconcile the reserved rows.

```sql
BEGIN IMMEDIATE;
UPDATE v2_outbound_notices
   SET lease_owner='rollback:delivery-custody', lease_until=253402300799
 WHERE kind IN ('delivery_outcome','delivery_uncertain')
   AND delivered_at IS NULL AND terminal_at IS NULL;
COMMIT;
```

Once a guarded build is restored, with the daemon still stopped, release only
those reservations. Verify proof-only recovery and the outstanding inventory
after startup. Never clear attempt marks or replay the original actions.

```sql
BEGIN IMMEDIATE;
UPDATE v2_outbound_notices
   SET lease_owner=NULL, lease_until=NULL, next_attempt_at=0
 WHERE kind IN ('delivery_outcome','delivery_uncertain')
   AND lease_owner='rollback:delivery-custody' AND lease_until=253402300799
   AND delivered_at IS NULL AND terminal_at IS NULL;
COMMIT;
```
