# Front desk wake reduction

Only the primary assistant's bound direct-primary front desk uses this policy (the unprefixed `PENTACLE_ASSISTANT_*` composite, whatever you have titled it). Other parents and
router-backed assistant seats keep their existing delivery behavior.

Operator input and question answers, GATE and BLOCKER tells, child reports,
rejected or revised lane rulings, failed spawn releases, routed external email,
and the desk's timed wakes arrive immediately. So does one notice when the bound
lane-ruling authority seat is lost (closed, pane dead, or no such seat): it is
sent once per continuous loss of that seat generation, also with no request
pending, and again only after the authority was seen ready or was rebound. A
seat whose state is merely unknown, as right after a daemon start, is not
reported. The daemon does not automatically rebind the authority. Covered new
work remains pending through authority loss and deadlines; non-covered actions
retain their existing unruled release behavior. Explicit authority disable is
the audited override and mirrors the resulting release to the operator. The
requester's structured result notice still follows. Successful unchanged-scope spawn
approvals produce no front-desk tell. Tree-idle and child context-advisory notices
are dropped; their facts remain available through `agent-orch list` and `inspect`.
The daemon's own [external-work reminder](../services/chat-stream-v2/docs/external-work.md)
and a [lost-lead lane alert](../services/chat-stream-v2/docs/work-lanes.md#owner-loss-lead_lost-fault)
(`lane_lead_lost`) also arrive immediately; a wire client cannot mint either.

Routine inputs admitted to the hold are stored in the durable outbound queue.
The oldest held item's
creation time sets the deadline: `PENTACLE_FRONT_DESK_DIGEST_S` defaults to 3600
seconds. Later arrivals never reset it. At the deadline, all held items become
one `lane_digest` notice through the existing outbound queue. No empty digest is
sent. The queue's normal
five-second sweep bounds scheduling precision; its existing transport and proof
recovery govern the resulting notice. Held inputs survive daemon restarts.

`PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE` defaults to `on` while the
desk is bound and the digest is enabled. This also applies to pending
items after an upgrade. With an explicit `off`, held
items use their timed digest. In `observe`, the daemon keeps timed delivery and
records which pending items could have accompanied an immediate input. In
`on`, eligible plain held items can accompany an authenticated immediate input
to the bound desk in one provider submission. The original input comes first.
When the merged batch exceeds the attachment limit, the next wake can take the
oldest consecutive items that fit. Later items stay held with their original
timestamps. If the desk stays quiet, the unattempted batch and the remaining
held items go out together at the oldest deadline.
Typed held notices use their existing path. Compact, provider-only input,
fleet snapshots and held digests supply no attachment opportunities.

An unsupported or unavailable input path leaves members eligible at their
original deadline. An attempted attachment stays fenced to its recorded
recipient and generation until exact input proof or definitive no-input
evidence. A binding change moves only work available for a new attempt. Changing
the row setting to `off` returns unattempted work to its original deadline and
continues reconciliation of attempts already in flight. The master switch below
still controls ingress and its backlog drain.

A tell from a seat the operator is working in also wakes the desk, with any
prefix. The sender is the token-verified tell sender (a different claimed
`from_stream_id` never qualifies), and that session's `operator_activity_at`
must be finite, not in the future, at most 12 hours old, and from its current
generation, which the token's generation must also match. Text or headers that
claim operator activity do not count. A caller-keyed tell's retained hold is
still checked first, so a retry of a held tell stays held.

Delivered and persisted-suppressed START/GATE/BLOCKER/END tells from an open
lead or nexus also update the sender's status card with the first 300 characters
of the milestone body, after any peer header. Other tells leave it untouched;
card-update failures are logged without changing the tell outcome. Replaying a
tell id does not stamp the card again.

Internally queued lane digests, including fleet snapshots, bypass holding using
the existing private digest token. The token survives both notice and tell ingress
checks; a digest is never held as text for a later digest. Peer messages that copy
a digest header or token-shaped value retain ordinary admission. Existing held
payloads from an older daemon remain immutable and drain on their original
deadline; record that legacy boundary before claiming no recurring nesting.

`PENTACLE_FRONT_DESK_DIGEST_ENABLED` defaults to on. Set it to `0`, `false`,
`no`, or `off` in the daemon environment to disable ingress holding and dropping:
every new input then passes through. Existing held rows are folded into one
digest on the next outbound sweep, without waiting for the deadline. With the
switch on, a restart preserves the oldest-item deadline. Pending rows for the
same target from an earlier binding generation are included in the digest under
the current generation, so they cannot be stranded by the old generation filter.
The resulting digest uses the normal queue's delivery and recovery rules.

Canonical direct operator dispatches bypass admission using the private marker
introduced by `Comms.send_assistant_backend`, before any hold/drop decision.
The bypass applies only to marked sends; forwarded composite peer tells also
carry the marker but remain subject to admission. Wire clients cannot supply
that marker; copying the daemon dispatch header in a peer tell, addressed to
either the desk or its composite, does not make it operator input. GATE/BLOCKER classification applies
to the tell's leading label (after the notice prefix), not references to another
seat's GATE buried in a progress update.
A plain tell from the qualifying bound lead of an open work lane also wakes the
desk at once, with no label. The daemon decides this from the token-verified
sender's exact stream and generation, using the same lead predicate as the
thread ledger's lane owner, and never from the message. A tell from any other
seat, from a former, replaced or closed-lane lead, or carrying a typed notice
kind is classified as before. A failed lookup holds the tell.
Authenticated daily-brief service tells classify the sanitized original supplied
by the server before its provenance stamp. Queue replay requires explicit stored
service provenance; arbitrary copied peer headers and legacy rows do not gain
that exemption. See [service tells](wmi_brief_tell.md).

The front-desk Claude advisory/compact thresholds are 150K/200K tokens, configured
with `PENTACLE_CONTEXT_ASSISTANT_ADVISORY_ABS` and
`PENTACLE_CONTEXT_ASSISTANT_COMPACT_ABS`. Other Claude seats retain 400K/500K.
An unproven compact input can retry after `PENTACLE_CONTEXT_COMPACT_COOLDOWN_S`
when the seat remains over threshold, idle and has a proven-empty composer.
Late proof prevents a repaste; a real draft still defers. A successful compact
whose proof was missed can be repeated after the cooldown on an old high reading.

For readback, join the structured `front_desk_digest` daemon log to
`v2_outbound_notices` in a read-only sessions database by delivery ID.
`reserved_into_notice_id` and `folded_into_notice_id` link a held member to its
batch. Use the batch's `delivery_path`, recipient generation and exact input
proof to distinguish a deadline submission from an attachment. An attached
batch joins to its trigger receipt and provider turn. The same batch ID appears
on reservation, attachment and settlement records. For an unsettled attachment,
read the original receipt and its generation to identify who still holds it.
Admission records a current authenticated work item assignment when available.
Lane attribution is unknown with a reason when current membership cannot be
verified. A terminal undeliverable
batch carries `failure:delivery` under the same ID.

## Advisor admission of new work

An advisor is optional. If none was ever chosen, the front desk starts agents
and sends them work at once, except a spawn that overrides a usage limit. With
a chosen advisor, a token-verified direct-primary front desk needs its approval for a new
spawn except QA, handoff, service release and resume, and for an ordinary send
to an existing open seat unless it is a typed QA dispatch or targets the
requester's own seat or a protected assistant seat. Tells, composite,
Dot and scoped sends and work commissioned by other seats retain their existing
paths. Covered spawns require an assigned work item; covered sends use the
target's current assignment. Typed QA still passes its own admission checks.

The spawn identity is its idempotency key; send identity is target, target
generation and message id. Retries of the same identity and intent reuse the
ruling. Changed intent is refused. Send body normalization applies `message`
precedence and sanitization before hashing, notice and delivery; conflicting
`text` and `message` values are refused. Ordered validated attachment descriptors
are part of the identity. A held send reports `not_landed`,
`queued_for_redelivery`, and `pending_ruling`; do not resend as a new commission.
Read a held spawn with `agent-orch await-spawn --stream-id <target>` or
`--request-id <spawn-request-id>` and a held send with `agent-orch inspect <target>`.

A deadline produces overdue notices; it never approves covered work. A late
approval still counts. An authority that is unavailable, or was removed after being chosen, leaves the request
pending. Binding a new authority retargets pending covered notices and fences
old authority generations. A stale send target cannot be approved but can be
denied or revised. Explicit `agent-orch assistant authority --disable` releases
pending work under the audited override and mirrors the result. Close and other
non-covered actions keep their previous expiry and release behavior.

An approved send uses the single logical request id `ruled-send:<ruling-id>`.
A landed receipt completes it; a not-landed receipt blocks release. An accepted
receipt without delivery proof remains approved while checked, then becomes
`release_blocked` with `delivery_unproven` after the ruling SLA. It is not
submitted again. Reconcile it with `agent-orch send-receipt <target>
ruled-send:<ruling-id>`. A covered column is added to existing ruling tables at
startup; older rows default to non-covered.

The advisor packet identifies the linked work item and separates its agent
Goal from the recorded operator quote. Authors record that quote in Tracking as
`- Operator request (<message id>): "<verbatim>"`; other quoted notes are not
operator origin. A missing origin is explicitly identified.

Before rollback, pause new covered commissions; have the authority rule every
pending covered row, deny work that should not run, and let approved rows reach
`done` or `release_blocked`. Verify `SELECT count(*) FROM
v2_assistant_lane_rulings WHERE covered=1 AND state IN ('pending','approved')`
returns zero before switching builds. If the authority cannot be recovered,
the explicit disable override releases pending work and must be recorded.

## Compact ruling results

The structured result retains the request id, action, target, ruling, release
state, complete reason and conditions. Its outcome carries only operational
facts: admitted stream ids/count/scope, prompt delivery state, actual close
result, and failure codes/reasons. Admission is not readiness; approval is not
closure. Session JSON, usage, observer binding and prompt staging are omitted.
Long conditions and failure reasons are not truncated. Existing queued result
payloads retain their original identity and bytes through retries.

`detail_ref` names the exact row in `v2_assistant_lane_rulings` by
`ruling_request_id`. The full outcome remains in that durable row. An authorized
reader can use the daemon's configured sessions database for an exact lookup:

```sql
SELECT action, state, ruling, reason, conditions, outcome_json
FROM v2_assistant_lane_rulings WHERE ruling_request_id = :ruling_request_id;
```

`agent-orch inspect <target>` shows only the latest ruling for that target. Check
its request id before using it as detail for a notice about an earlier ruling.

## Missing lane estimates

`lane_estimate_missing` joins the existing work-update digest as a FLAG for
freshly observed incomplete remaining-work coverage. Paused and leadless lanes
are included. One lane-owned episode survives unchanged sweeps, membership
changes that remain deficient, restart and FD handoff. Unknown observations hold
state, correction clears silently, and recurrence gets a new sequence. The
recorded opening names the lane and its current `work-lane show --members`
lookup. Pending historical openings use the existing durable delivery path.
Admission and actionable GATE/BLOCKER, operator and child-report paths retain
their behavior. See [work lanes](../services/chat-stream-v2/docs/work-lanes.md#missing-remaining-estimates-flag)
for predicate, parser and compatible rollback details.
