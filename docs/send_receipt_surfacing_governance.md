# Durable send-receipt design note

The send path should expose one durable receipt for each accepted request. The receipt is appended with the existing user event and can be read by a later client to reconcile an optimistic row.

Governance scope: subtractive/compatibility-only
Governance ruling: necessity=make delivery state observable; reused substrate=existing event append and pull query; authority=repository review

The durable receipt uses the existing daemon and adds no background actor, token, or private endpoint. A receipt contains a request id, optimistic id, bounded status, and server timestamp. Duplicate request ids resolve to the existing receipt. An explicit retry of a known failure creates a new request id. Retry on an indeterminate row reconciles the original request id at any age, including after a daemon restart. Its row shows Delivery uncertain with a Retry action; concurrent clicks cannot create another in-flight dispatch. Reconciliation errors keep that identity and uncertainty until authoritative receipt evidence settles the row. Tests use a temporary database and synthetic text.

## Replay identity and USER proof

An exact request replay observes the physical attempt already bound to that
key. Changing the replay payload or actor does not append a receipt or change
the attempt's attribution. A new request key can bind an alias within 60
seconds, including the boundary, of a matching admission. Matching uses the
target lifecycle, actor and trust provenance, nonempty optimistic ID, display
text, and ordered attachment descriptors. Each alias has its own query key
and admission metadata. The send result carries the physical receipt ID.

The daemon checks the physical pair and any stamped alias against the original
claim before crediting a durable provider USER occurrence. A bound alias keeps
its proof relationship after the admission window expires. An incompatible
historical stamp cannot prove a send, and an unresolved alias stays
unconfirmed. A matching explicit retry can replace an alias only after the
linked physical attempt records a verified attachment fetch or stage failure
before input.

### Repeated operator input

Queue admission can precede a native input record. When that record arrives,
the service stores its event ID on the receipt, including a receipt already
marked `provider_queued`. Each distinct arrival goes to the oldest eligible
open request for that operator, seat and generation with the same normalized
text. Its claim and event watermark must precede the input. Retries of a
single logical request count once. A request refused before input has no
claim on a later arrival.

If the first of two identical messages never arrives, the second arrival can
confirm the first request. The service cannot distinguish the two pastes by
text. Each further distinct arrival confirms at most one remaining request.
Replays, archived copies and surplus inputs cannot move an existing binding.
An unowned input can still keep a thread open.

Quoting an ordinary message keeps the original quote in one row and supplies
no proof for the quoted message. A whole matching input takes precedence
over a shorter message inside it. For a combined record, the stored pieces
must cover the entire input in order with one line feed between recorded
messages. A tell or notice needs its own delivery record. This rule uses the
separator covered by the service tests. Existing bindings to older pieces
keep their original checks.

## Caption resolution for a committed-but-unconfirmed receipt (issue #5)

A send whose paste the daemon committed but whose landed proof it could not confirm (a busy agent queues the input) records a committed-pending receipt — state `not_landed`/`accepted`, delivery `not_landed`/`committed_pending_proof`/`proof_pending` — not a failure. Ingest appends a confirmed `landed` receipt when a durable USER echo uniquely proves the original send in its original generation. The caption rule, applied only to an already-correlated direct-ID echo (client-origin row, `receiptDirectMatch`, and a strictly-numeric finite `correlatedDaemonSeq`), reads those committed states as **Sent**: the echo is the terminal's own confirmation of receipt. `landed` is Sent and `proof_unavailable` is Failed as before; a blank, whitespace, or unrecognized receipt is an unresolved partial and stays Sending. This captions an already-bound row per the daemon's committed assertion; it does not change which echo correlates. Per-attempt/session correlation identity is a separate concern (retry reuses the optimistic id; the process-local id counter resets on reload), tracked outside this note.

## Committed results for installed clients

Committed-pending `send.result` frames also expose their durable `state:
accepted`, including coalesced replies. This supports installed clients that
recognize accepted state but do not recognize the `committed_pending_proof`
delivery value. The canonical delivery, `submission_confirmed: false`, and
do-not-resubmit guidance remain intact. Accepted state keeps the send
indeterminate and reconcilable; only later positive evidence permits a landed
acknowledgement. This adds no dispatch or receipt mutation.

## Provider native queue (`provider_queued`)

Claude Code and Codex accept input typed during a running turn into their own queue and submit it when the turn yields. The daemon reports confirmed queue admission as `landed`, with `provider_queued: true` in the send result and `reason: "provider_queued"` in the physical receipt. A new alias of a queued attempt records `reason: "coalesced_replay:<winner>;provider_queued"`. Exact replays preserve the queued flag and observe the existing receipt.

Codex shows only the beginning of a long queued message, which proves no landing. The service compares the queue shown right before the paste with the one after it, and only one more such entry counts for this send. The send result stays `committed_pending_proof` and still carries `provider_queued: true`, so a client can show **Queued**. That is a caption only: the client still treats the message as unproven. The receipt does not store the flag, so a client that restarts before the landing shows **Sending** again.

Client captions for the latest uncorrelated client-origin row: `provider_queued` → **Queued**; `landed` without it (optimistic status `acked`) → **Sent** at once, without waiting for the transcript echo; otherwise **Sending**. The correlated USER echo then applies the rules above. `provider_queued` is distinct from `committed_pending_proof` (submission proof not yet surfaced) and from the client-side hold (`turn_queued`, which alone drives queued-send flushing); it does not change `PentacleSendState`.

## Pre-admission refusal recovery

A `send.error` carries `phase: "not_started"` when nothing of that request was typed:
the refusal came before input could begin. A client may then offer the words again. An
error without this field proves nothing. The field speaks for its own request only, so a
client that wrote the message before without an answer still does not know the outcome.
A caller refused at sign-in does not get the field.

The web client retries a send once after 250 ms only for the
current pending request's exact `send.error`, `error_code: server_overloaded`,
`retryable: true` refusal. This daemon frame is emitted before admission to the
handler. The retry preserves the serialized payload, request/logical IDs and
send bypass priority. A second refusal surfaces normally. Receipt-bearing,
accepted, committed, queued or do-not-resubmit evidence is ineligible, as are
provider limits, timeouts and generic busy errors. Disconnect, replacement,
result or shutdown cancels the backoff; no uncertain send is retried by a timer.
Delivery captions describe delivery only: Sent or Queued is not model completion.

Use the [Web verification instructions](https://github.com/HJK6/pentacle-web/blob/main/IMPORT.md#verification)
at the revision in `releases/web.commit`. Set `DAEMON` to the clean checkout
of the daemon pinned by Web. Run the following in the Web checkout.

```bash
node test/e2e/web_gate.js "$DAEMON" --scenario browser-send-recovery --scenario host-restart-restores-input
```

The first scenario counts provider submissions and checks the committed
message and reply after reconnect and reload. The second restarts both the
daemon and Web host and checks the open document and draft.

### Web-host connection recovery

When an unresolved send loses its browser-to-web-host connection, the local transport marks that exact failure with its connection epoch. The row stays **Delivery uncertain**. After the current authenticated connection has merged a connected daemon snapshot, the renderer reconciles the original request once for that web epoch. It preserves request/input IDs, text, attachments, reply/voice metadata and an explicit Send urgently flag. Existing receipts or matching USER history settle the same row. Missing receipt evidence never creates a new identity.

This path is separate from daemon reconnect generations and from the bounded pre-admission overload retry. Repeated readiness callbacks coalesce; manual Retry joins an in-flight reconciliation; late receipts win. No generic web RPC is replayed. Automatic recovery uses the existing 30-minute reconnect bound; an older unresolved row keeps explicit original-ID Retry. Queued records provider admission, not assistant completion.

Run `node scripts/run-tests.js test/next_send_recovery.test.js test/next_send_recovery_page.test.js`
in the same Web checkout to exercise the interval before a receipt arrives.
These tests simulate a lost answer and check how a connected daemon read or
a stored receipt affects resubmission. The browser scenarios above exercise
recovery after a committed send. Keep the two results separate.
