# Child watches and timed wakes

An authenticated caller can register a bounded wake or watch for its current session generation:

```sh
agent-orch wake --in 10m --note 'Check the fixture'
agent-orch wake list
agent-orch wake cancel <id>
agent-orch watch coordinator:fixture-child --on end,blocker,idle,quiet=5 --repeat
agent-orch watch list
agent-orch watch cancel <id>
```

Wakes accept one positive duration or a future RFC3339 timestamp. Only an explicit urgent wake interrupts a busy turn; ordinary notices are queued. Watches target direct children and are scoped to the verified caller and generation.

| Trigger | Due condition | Re-arm |
|---|---|---|
| end | accepted completion, abort, or close | never in the same generation |
| blocker | accepted error report | after genuine activity or accepted progress |
| idle | working remains false past the configured threshold | after activity or a working transition |
| quiet | no genuine activity for the configured interval | after genuine activity |

Without repeat, a selected trigger consumes once. A single immutable outbox notice may satisfy subscriptions to the same fact. Closing a child cancels pending inactivity work; a final report may still reach the original parent generation. Reparenting retires the old nonterminal work and starts a fresh baseline.

Due wakes and the missed-wake alarm run every 60 seconds on their own loop, so a slow reconciliation pass does not delay them. Watches and fleet notices are evaluated after a pass, because they need its observations, and a slow pass may delay them. Restart should enqueue an overdue active wake once for its live generation. Compare trigger, creation, and delivery timestamps to distinguish evaluation latency from delivery latency.

Tests should use synthetic ids, fixed clocks, and a disposable store. They should not depend on a private stream id, remote host, or deployment rollback command.

## Fleet lane digests

The root assistant receives a snapshot when durable lane facts change, evaluated
at `PENTACLE_LANE_DIGEST_S` intervals (1800 seconds by default). Membership and
generation, title/role, status update time, descendant/report counts, ETA times
and the 50% overrun threshold participate in change identity. Transient working
state and elapsed ages are rendered in a changed snapshot but do not cause one.
A lane's rendered `working` and the tree-idle clock use the seat's [`busy`](seat_busy.md)
state, so owned background work or a busy descendant is never reported as idle.
Child reports and decision notices retain their own prompt delivery paths.

The digest baseline is a durable enqueue, not proof of delivery. An equal pending
snapshot keeps its original outbox id and retries; an equal delivered snapshot
stays quiet. An absent or terminal-undelivered snapshot gets a fresh sequence
under the current root binding. Restart preserves the same-generation baseline;
a different recipient or generation gets its own baseline and cannot receive
the predecessor's notices. Insertion and baseline advancement are atomic.

## Custody through handoff and reparent

`spawn --handoff` moves watches, timed wakes, fired facts and cancellation
receipts from the predecessor's exact generation to the successor before
retirement. Their ids, notes, due times and consumed state stay intact. Pending
notices tied to those facts follow the successor with the same notice identity.
A replay-key collision stops the first attempt before questions move. The
daemon resumes automatically and changes only conflicting incoming keys.
Cancellation keeps its key occupied. See [handoff delivery](handoff_delivery.md)
for list readback, timeout reconciliation and manual stops.

Reparenting one child moves only watches, facts and cancellation receipts bound
to that child from its old parent to the new parent. The old parent's unrelated
watches and timed wakes stay with it. A raw parent removal still retires watches.
Context advisories for the exact bound front-desk generation ask it to finish
the current step and run `agent-orch compact`; a fresh daemon brief follows.
Other seats retain the reminder to carry the Operator directives register
verbatim with their checkpoint before compaction. The brief lists currently
armed wakes and canceled future wakes belonging to the previous binding,
excluding explicit cancellations and notes already rearmed by the current
binding. This is readback only: the daemon does not automatically rearm them.

Custody moves only while the old owner's session is open at transfer time. A
closed predecessor's watches have already been cancelled by lifecycle handling;
cold recovery retains the existing manual restoration path instead of moving
those cancelled rows to the successor.
