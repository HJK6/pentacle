# Rules for daemon features

The chat core is the module list `CORE_MODULES` in [`store_call_diag.py`](store_call_diag.py).
Every other daemon module is a feature. [`tests/test_feature_rules.py`](tests/test_feature_rules.py)
holds the tree to its pin, [`tests/fixtures/feature_rules.json`](tests/fixtures/feature_rules.json),
and each failure prints `file:line · name · FEATURE-RULES.md#section`.

## Reads

Features read on the feature reader, `Store.read_feature`. Callers wait for it; it never
answers busy and never falls back to the writer, so each read has one path. A read that has
shown over 250 ms in `store_call_slow` lines passes `slow=True` and runs on the slow reader, never on the history reader that opens chats.
Both kinds run on the operator reader while a registered operator's own request waits for them, so
background jobs and agents cannot hold up an opening thread, its status, a thread list or a file list.
A feature read has a 5 s deadline from submit, which a caller may only shorten; on
`FeatureReadTimeout` the caller does exactly what it does on a reader error, except for
the single reply filing deferral under [Periodic writes](#periodic-writes).
Under a host-transfer actor scope the read first checks the actor's authority on the same
connection. Use `Store.submit` for every write and for reads that decide an effect inside a write
transaction, require ordering with a write, or use connection-local state. User-facing advisory
reads keep `Store.read`.
Never await a feature read under a lock that send, tell, ingest or close can take: read before
the lock is taken, and the writer step under it keeps its own check. A feature's own pass mutex,
taken only by its tick, may be held: `QueuedSendNow.tick_lock` is one. A feature read only finds
candidates; the locked writer step re-reads current state before it acts. A read that must agree
with the lock it is taken under stays on the writer, is labelled `feature_write`, and is named
here: `get_assistant_binding` and the error-alert rebind's `notice_rows(writer=True)`
under the assistant binding lock, `assistant_composite_activity_summary` under the
activity lock, and question scope's `list_session_lineage` for voice validation under
the assistant binding lock. During a confirmed manual close, `Store._children_for_desk_transfer`
rechecks the exact front-desk principal for live children under the lifecycle and graph locks.
The `desk_child_transfer` group counts the whole guarded writer turn. Ordinary child discovery
uses the core `Store.children_of` call. `CloseWaiting.ask` reads the newest operator message
and its answer under the same two locks, in order with the send that records its receipt before
it takes the lifecycle lock. It parses only events after the id that send recorded before its
paste. Actor-scoped asset lists and usage inspect keep the
lineage and provenance reads on the writer under the actor lock. The nudger's
`NudgeJob.event_tail` uses the writer until the archive pair is bound because
its page projection can initialize the pair and needs retained receipts.

Private question admission, card audience lookup and answer delivery use
`ThreadLedger.write` to check the current binding in writer order because
their callers can hold the asking seat's lifecycle lock. Ordinary question
reads stay on the feature reader. `pending_assistant_home_answers` reads in writer order
so a stalled feature reader cannot strand an accepted input before the route claim.
`complete_assistant_home_question` clears the pending route marker and updates its
matching lane in the same writer transaction.

Public thread dispatch uses an advisory feature-reader eligibility check before Comms takes
the lifecycle and pane locks. Fence acquisition rechecks eligibility in the writer
transaction. After that transaction commits, a final check through ThreadLedger.write runs
before input while both locks remain held. When an external standing-audience checker is
supplied, its decision is outside the protected thread tables. The final check can observe a
change between fence commit and that check. The pending-input check under the pane lock and
the pre-termination check under the lifecycle lock also use ThreadLedger.write to observe
committed receiver holds. These locked checks run on the writer.

Spawn reconciliation discovers delivered handoffs on the feature reader.
Under both lifecycle locks, `handoff.Operation.references` reads reminder IDs
on the writer to observe the exact state before and after custody changes.
Receipt revisions and watch key changes use the writer in the same transaction.

Protected scheduled handoffs are an exception to the lock rule. They retain
authority and lifecycle locks across account selection. The advisory pool
preflight in `AccountRuntime._pool_launch` may wait up to one second on the
feature reader while holding those locks. Timeout refuses the attempt.
`admit_launch` rechecks eligibility in the writer transaction before launch.

A feature read callback is synchronous and returns fully materialised results, never a cursor
or iterator. It manages no transaction and never waits on another read; a read submitted from
inside the reader's callback, on its thread or bridged to an event loop, raises.
The pin labels each function that calls `.submit(` as `core`, `feature_write` or
`feature_read_pending`. A new one fails; a pending one moves its reads to the feature reader.

## Periodic writes

A periodic job writes only after the would-change question says yes. Ask it on the feature
reader with the same decision functions the writer transaction calls, stopping at the first
intended write. It answers no, yes or unknown; unknown covers any case it does not model. Yes
and unknown run the existing writer transaction unchanged, with its own in-transaction checks;
a reader result is never applied on the writer. Never cache a no. Each pass asks again.
Only no skips the writer, with one exception for reply filing.
If a reply filing probe is still executing at its deadline, defer that page once until the
next pass, preserving its position, order and cache. A second stall on the page, a queued
timeout or a reader error runs the writer immediately. The deferral is in memory only.
After a restart, check the durable waiting rows again. Return when there is no work,
before touching files or the network. If an input change can wake the job, use that wake
instead of polling.

## Chat core and features

Keep new work out of the chat append transaction, so feature latency and failures cannot delay
or roll back chat appends. Chat core tells features through the commit signal,
[`CommitWake`](commit_wake.py), or through a hook object assembled at wiring, and never imports
a feature module, at top level or inside a function. Each feature owns one wake; `wake()` and
`schedule_at()` run in memory and never await. The feature owns its deadline, idle fallback and
boot pass, and recovers missed work from durable rows. The pin freezes the core-to-feature
imports that remain, and the reaction tokens, call shapes by which core still reaches a feature,
with a residual count per core file.

Two core modules import the feature `agent_stop`, because a stop must hold in the same step as the
effect it prevents: `tmux_transport` checks it under the agent's lock around each key and each process
start, and `store` reads it in the transaction that accepts a report, opens a session or closes one.
Everything else reaches the guard through `Store.agents`, assembled at wiring.

One temporary exception: the slow-send `send_late_binding` diagnostic keeps in-memory phase
bookkeeping in `Ingest.hint` under the pane and lifecycle locks, in `Ingest._visit_stream` and
Codex batch preparation on the ingest path, and around the chat append's `Store.submit`. It adds
no SQL there and cannot fail a send; its one feature read runs in a detached task after the send
returns. Its removal is tracked in `spec_pentacle__send_predispatch_stall`: revert the commit
"Name the late-binding diagnostic exception and guard its receipt read", then the commit "Log
send-owned phase timings on slow local transcript sends".

Three temporary exceptions in the send path are pinned until the next service release that may
change running code there. `spec_pentacle__send_path_feature_rules_2026_12` removes them:

- `store:Store.settle_unsent_tell`, a writer caller. It replaces or frees the row of a tell that
  reached nobody. The check of that row and its change must share one writer transaction. The item
  ends with an approved permanent name for it or with an existing caller that takes it over.
- `store:Store.replayed_send`, a writer caller that only reads. After a thread's Chat check failed, it
  looks for the first receipt of the same message. The item moves it to a reader or states why the
  answer needs writer order.
- `server -> thread_chat`, a core import of a feature. `Server._on_send` calls `expected_chat` to check
  the form and the sender of that field. The item reaches it through a hook assembled at wiring.

## Names

Give each feature's Store calls one unique name prefix and add it to `FEATURE_GROUPS` in
[`store_call_diag.py`](store_call_diag.py), so its cost appears in the hourly `feature_groups`. A call
from a feature that matches no group counts in the hourly `feature_ungrouped` bucket.

## Derived state

Document how to rebuild derived state: name its source of truth and the rebuild procedure.

## Entry points

Call [`module_paths.install()`](module_paths.py) in every new entry point before its first flat
import, so modules in domain folders keep their flat import names.

## Changing the pin

A pin changes only by a reviewed edit that shrinks it: delete a writer caller that no longer
submits, relabel a `feature_read_pending` caller `feature_write` once its reads have moved and it
still writes or its remaining writer read is named under Reads, delete an import pair that is gone, or lower a residual. Make the change in the tree, then run
`PYTHONPATH=services/chat-stream-v2 python services/chat-stream-v2/tests/test_feature_rules.py --regenerate`
from the repository root and review the diff. It keeps each label and the token patterns. A diff
that adds an entry, raises a residual or changes `CORE_MODULES` is a request to change these
rules, not a routine edit.

After readiness, `store:Store.build_lookup_indexes` submits one `CREATE INDEX IF NOT EXISTS`
per FIFO writer turn. It is pinned as `core` because it manages core schema and writes no feature data.

As an approved exception, a feature that stores records of its own and has no existing writer to
extend adds one writer caller, labelled `feature_write`, through which it submits every write
outside an existing writer transaction, and the same reviewed change names the caller here and
adds its group to `FEATURE_GROUPS`, as for `thread_ledger:ThreadLedger.write`.

The heartbeat owns `desk_heartbeat:DeskHeartbeat.write` for native timer receipts, the silence notice and the fleet checks' state, evidence and notices. Fleet checks hold no writer caller of their own; the guidance check's write runs in that same transaction.

The Codex guard owns `codex_guard:CodexGuard.write` for its transcript positions, stops and the refusals
and rulings in `v2_agent_refusals`. That table is the authority and no derived state: nothing rebuilds
it, and `v2_routing_integrity_audit` is only its history. Its reads stay on the writer through that
caller, because each follows what the guard wrote before; `agent.stop.list` uses the feature reader.
Ingest only signals it, in memory. Of all core paths only the report of a Codex agent waits for a
reading.

The question guard owns `question_guard:QuestionGuard.write` for its bindings, decisions and handoff
transfers in `kv`; a schedule's binding commits inside `WindowSchedule.schedule_insert`'s transaction.
Its reads that decide an admission, disposition or copy, and its reads inside `prompt.*` and
`notification.*` verbs, which hold Notify's host-transfer lock, stay on the writer through that caller.
The scheduler's pending-binding scan and `schedule get`'s guard readback use the feature reader.

The retro and guidance desk verbs own `retro_guidance_rpc:RetroGuidance.write`. Its reads run on the feature reader and
its tables are created through that caller at boot, before the verbs or the guidance notice guard are served.

Chat videos own `chat_videos:ChatVideos.write` for their rows and the one room notice. A publication
marks its film as sent in the publication's own writer turn.

Promise notices own `thread_promise_notices:write_notice` for standalone mutations.
The pre-body reservation commits under the graph, recipient lifecycle, and promise ingress
locks. Refusals from assistant publication enter the outbox after the publication attempt
has unwound. Both writes settle before cancellation releases their caller. Retry evidence
reads run on the feature reader before input locks or effects. Outbound notices supply the
reserved paste callback to Comms through the internal delivery envelope.
