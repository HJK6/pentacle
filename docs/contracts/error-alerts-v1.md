# Error Alerts v1

The executable wire schema is `error-alerts-v1.schema.json`: the optional `voice_operation` intent on `upload_blob_init`/`transcribe_blob`, the one `error.report` verb, and the committed-outbound `send_mandate` with `outbound.commit`/`outbound.cancel`/`outbound.get` ([committed outbound send](../../services/chat-stream-v2/docs/committed-outbound-send.md)). There are no list, detail, mark or settings verbs.

## Facts and delivery

One typed fact is one `notifications.db` row with a versioned `error_context` and a unique `error_key`. The existing outbox (`v2_outbound_notices` in `sessions.db`) is the only delivery owner: `error_alert` notices are enqueued by `ErrorAlerts.reconcile` inside the existing five-second outbox pass, fenced to the current front-desk binding and generation, folded into the typed digest by the fixed rate limits, and proved by the existing tell delivery record. Notice bodies are server-generated, content-free and carry `alert=<notification_id>` and `episode=<id>`; the one exception is `operator_notification.v1` below. Ordinary alerts default to on when a desk is bound. Set `PENTACLE_ERROR_ALERTS_MODE` to `off` or `record-only` to stop their delivery. A muted kind stays muted. Binding the desk does not replay muted notices. Work lane alerts keep their own delivery policy.

Activation gate: while the mode is not `on` (work-lane facts are exempt) or the family's policy mutes it, a reconciled fact with no notice outstanding is stored with `disposition: muted` and `muted_revision` = its `operation_revision`. With the mode `on`, a muted fact stays silent until a newer emit advances `operation_revision` past `muted_revision`; a muted fact without `muted_revision` (recorded before this gate) is adopted at its current revision and stays silent. Turning the mode on never replays history.

## Producers

- Tagged voice: the `voice_operation` intent above, plus `error.report` for client-only evidence. Reporting requires an actual operator auth_v2 credential.
- Installed voice clients without the tag: an operator `transcribe_blob` with an `audio/*` MIME, and an operator `send` carrying `meta.voice`, register implicit operations. Only failures the daemon actually observes alert. Anything before the daemon sees audio is out of scope.
- Other families: one line in `FAMILY_CODES` and one mapper in `ADAPTERS` (`services/chat-stream-v2/error_adapters.py`). Producers call `await alerts.record(kind, **fields)` (log line plus fixed mapping) or `await alerts.error(fact)`. Both return the notification_id only after commit, or None when the core is not configured. `alerts.emit` stays log-only and never makes a typed fact.
- Daemon features (`daemon_feature`), under the daemon principal: `thread_ledger_initialize_failed` once per failed ledger start, after the sink is attached (episode `thread_ledger_init:<boot id>`, kept in the `kv` key `thread_ledger.init_episode`; later failed boots keep that open episode; the next boot whose ledger starts emits `recovered` on it and clears the key), and `feature_task_died` when a watched long-running task (`feature_task_watch.WATCHED`) raises or returns before shutdown (episode `<boot id>:<task name>`). Shutdown cancellation and the heartbeat's return on an unavailable ledger emit nothing.
- Operator notifications (`operator_notification.v1`): every `notification.create` (including `agent-orch notify`) of severity `warning` or `critical` that no fixed authenticated producer's adapter above claimed records one fact (a fixed producer's card its adapter declines is routed here only when `critical`; its declined warnings stay cards) under the fixed principal `system:operator-notify`, with `code` = severity, `stage` = the producer slug (lower-cased, characters outside `[a-z_]` become `_`, at most 32), and `error_context.source_notification_id` = the card's notification_id. The card itself, its broadcast and the reply bytes are unchanged; `info` stays a card only. One episode is (producer, severity, dedup_key or title): repeating a dedup_key updates the same fact and does not re-alert, so a recurring failure needs a changing dedup_key (for example a date). The immediate fingerprint is principal, family, stage and code, so one producer gets at most one immediate notice per severity per 15 minutes within the shared three-per-15-minutes budget; the rest fold into the FD digest. The notice body is read from the stored card, producer and title only (control characters stripped; producer at most 64 characters, title at most 200): `BLOCKER <severity> from <producer>: <title> alert=<fact id> card=<card id> first=… count=…; the FD decides, no auto-repair.` A recovery or a rebind re-send (awareness) uses the prefix `Error alert update` instead of `BLOCKER`; an awareness re-send adds `prior_submission=unconfirmed` before the closing clause. If the card is gone, the generic body is used.

## Reading retained facts

Use read-only access to the existing stores, for example:

    sqlite3 -readonly notifications.db "SELECT notification_id,producer,first_fired_at,last_fired_at,firing_count,state,error_context FROM notifications WHERE error_context IS NOT NULL ORDER BY last_fired_at DESC LIMIT 50"

To check delivery, match the `sessions.db` `v2_outbound_notices` row on `json_extract(metadata,'$.notification_id')`. Then follow `folded_into_notice_id` to the digest and join `v2_tell_deliveries` on `tell_id` for proof. A folded member is not delivered: only the linked digest's proof counts.

## Historical ingest identity incidents

`integrity / ingest_identity_blocked` records a refused local observer identity
at normal ingest cadence. Its `episode_id` is `ingest_identity_blocked:` plus a
SHA256 of the ordered stream, generation, complete expected binding digest and
canonical observed start (or `unavailable`). Its stage is one finite reason:
`start_mismatch`, `proof_unavailable`, `foreign_identity` or `cas_changed`.
The notice contains the hashed episode and reason; local structured ingest logs
map it to the compared metadata without transcript text, arguments, nonce or paths.

For `proof_unavailable` with an empty canonical observed start and equal stored
binding/current row PIDs, the producer first refetches the open generation and
complete binding. A dead kernel PID emits no fact and clears pending eligibility;
permission denial remains alive/unknown. A live seat requires both three consecutive
distinct completed ingest attempts and ten monotonic seconds since the first
eligible failure. Entry and late refusals count together once per attempt. Strict
ingestion and recovery checks remain fail-closed throughout this grace.

The pending key includes stream, generation, complete expected binding and current
row PID. Healthy completion, proven recovery, tuple change, process death or row
retirement resets it. Healthy entry alone does not reset repeated late refusals.
A producer restart starts fresh grace; an eligible sink failure retries at normal
cadence without restarting grace. Other reasons, nonempty observed starts and
changed stored/current PIDs retain immediate alert behavior. No timer or new
durable state is involved; deferred/gone observations remain local diagnostics.

This code is a historical incident. The first durable fact wins: identical
retries, reason changes and recurrence after a healthy pass retain the same
notification, revision and acknowledgement. Different binding, generation or
observed-start tuples can create another incident. A healthy idle session,
whitespace-only presentation difference or successful recovery creates none.
Sink absence/failure warns and retries on subsequent normal passes. Closing a
session before a successful durable handoff guarantees only the warning log;
committed facts retain normal outbox delivery after close.

Look up an incident ID using the indexed error key and its daemon principal:

    sqlite3 -readonly notifications.db "SELECT notification_id,state,error_context FROM notifications WHERE error_key='integrity:daemon:<local host>:<episode id>'"

A notice's `alert=<id>` also supports a direct retained-fact read:

    sqlite3 -readonly notifications.db "SELECT notification_id,state,error_context FROM notifications WHERE notification_id='<alert id>'"

Verify the returned `error_context.episode_id`, then use the private ingest log
mapping to identify the generation and stream. Read the current session with
`agent-orch inspect <stream> --event-tail 1` and check its open status, generation,
observer binding and actual current ingestion. A retained warning is not a claim
that the session is currently blocked; retirement or silence proves no recovery.
Use the existing notification acknowledgement/disposition path after review.
Strict-root success/recovery logs the prior in-memory incident when known; after
restart it does not fabricate a durable recovery state. The earlier alert core
can read/deliver retained facts for this code on rollback, but must not be asked
to produce a code absent from its fixed registry.
