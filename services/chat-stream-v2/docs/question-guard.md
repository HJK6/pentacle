# Question guard: chat answers and dependent starts

One open question can hold one dependent start: a one-shot schedule or a direct spawn. Other work in the same seat, spec or lane is not held. The code is in `question_guard.py`. The agent-orch side is described in its README under "Chat answers and guarded starts."

## Records

- **Answer** (notifications.db, `agent_questions.answer`). When an agent relays a chat reply, the answer carries `source`: the canonical message ID (`alias` if the relay used the optimistic ID), the verbatim body, the conversation, the server acceptance time, and the relaying seat and generation. `notification_markers` row `answer_source:<stream>:<message id>` makes one message answer one question. The message ID is part of the answer's canonical intent, so a retry that names a different source is a conflict, not a replay.
- **Source proof** (sessions.db, `v2_send_receipts`). An operator send records `meta.operator_ingress`, derived on the server from the authenticated credential (`Comms._operator_ingress`). Messages stored before this was added cannot be promoted to verified.
- **Binding** (sessions.db `kv`):
  - Keys are `question_guard:schedule:<schedule_id>` or `question_guard:spawn:<idempotency key>`. A reverse index `question_guard:question:<question_id>` lists the bindings for a question.
  - A schedule's binding is written in the same transaction as the schedule row. The guard fields are part of the request payload, so they are covered by its idempotency.
  - A binding holds the question, the logical action and its digest, owner, generation and epoch, the permit value, the optional token, the requested terms, the option snapshot and the decision.
  - The logical action (`logical_action`, schema `question_guard_v2`) is every request field the spawn path acts on (`ACTION_FIELDS`: host, provider, model, effort and their requested forms, profile and catalog, command, session name, folder, account, resume session, role, phase, objective, lineage and handoff flags, spec and lane, visibility, watch and self-close, provisioning, QA, target SHA and pool override), each under its own name, plus a SHA-256 of each inline brief field and the brief blob SHA. Identity, auth, provenance and the guard terms are left out; `test_question_guard_bindings.py` lists each exclusion and fails when the spawn path reads a field that is neither bound nor excluded.
  - A direct start is admitted only when the request matches its binding exactly: the same question, action digest and requested permit value and token, from the binding's current owner seat and, when recorded, its generation. Anything else is `question_guard_conflict`. A blank question ID, or a permit value or token without a question, is `question_guard_invalid` in the CLI, the spawn path and the schedule insert; it never starts unguarded.
  - A `question_guard_v1` binding predates the full digest. A direct start bound by one is refused (`question_guard_conflict`) and it cannot be succeeded; the seat asks a new question. A v1 schedule binding keeps working, because its row and binding were committed together and the fire is built only from the row.

## The two-file handoff

The card/chat race is settled inside the notification store's single writer, which keeps one terminal winner. Afterwards, `reconcile_question` reads the committed answer and derives a decision (`derive`). It then writes that decision once (`_write_decision`). In one sessions.db transaction the write checks:

- the binding still exists and has no decision;
- the question and action digest match;
- the owner epoch is the one the decision was derived under;
- no other binding of the question holds a permit.

A deny on a schedule cancels the row in the same transaction. Nothing ever overwrites a decision. The copy runs after each resolution, on every scheduler poll and after restart. A lost or late copy only delays release, because only the decision of record is read:

- the due selection (`due_schedules`) skips held rows before the eight-fire budget;
- `_fire_schedule.prepare` reads the same reasons inside `BEGIN IMMEDIATE` before inserting a dispatch row or setting `firing`; a hold defers the row in its pending state and consumes no attempt;
- `SpawnCtl._lane_admission` checks again at pre-check and at final admission, for both direct and scheduled starts.

Lane eligibility and the question are separate predicates (`lane_deferral`, `QuestionGuard.hold_tx`) evaluated together on the same claim. When both refuse, the reasons are reported lane first, question second (`schedule.run.deferred` `reasons`, `spawn.error` `reasons`), and `last_error_code` stores them comma-joined. The owner hears once per change of reasons. A guarded schedule is stored already held on `question_pending`, so an unanswered question costs no poll write. A question-held pending row is not an execution claim, so it never blocks lane close or park.

Answer identity is a hash of the question ID, `answered_at` and the `answer` column. Consuming the answer leaves all three unchanged.

## Decisions

- **Permit:**
  - the operator's direct choice of the permit value on the card (`direct_choice`);
  - a relayed selection whose verified source names exactly that option or its token (`exact_selection`);
  - the asking owner's `prompt.disposition` on a verified prose answer, bound to the exact action digest (`disposition`).
- **Deny** (permanent; a schedule is cancelled with `last_error_code=question_denied`): refusal or another choice, cancel or skip (a dismissed question), expiry, an unverified relayed answer, or a disposition deny.
- **Waiting:** open, snoozed, or prose awaiting disposition.

After a disposition deny, one narrower successor may bind under the same question and source. It needs its own disposition. A handoff moves undecided bindings to the successor (`transfer_bindings`) and bumps the epoch, so a decision computed by the predecessor can no longer be written.

## Host transfer

Under the notification transfer lock, the daemon checks which questions match each source stream and generation. It uses the same ownership and consent checks as notification projection. This includes questions awaiting a binding or a decision copy. Proxy and model-change questions stay excluded.

The session transaction reads the current undecided bindings. Each eligible binding records the transfer, takes the exact successor generation and advances its owner epoch once. The action, permit terms, request key and existing decisions stay intact. A stale decision copy must re-read the binding. Replaying the committed journal or projecting the card again leaves the epoch unchanged.

A guarded one-shot schedule qualifies only when its own pending or retry-pending row changes owner. A parent reference alone grants nothing. As at dispatch, the creation request must have a `row_committed` receipt for a seat's `schedule.insert` on the schedule surface, targeting that schedule ID. The recorded actor and generation must resolve through the transfer journal to the current owner and generation.

The resulting parent and handoff source must match the bound action, even if approval arrived before commit. A lineage change, missing question proof or inconsistent schedule custody aborts the whole transfer. The source keeps its schedule, binding and original decision.

No configuration or schema change is needed. Before reverting the binary, pause new transfers. Test the previous reader on an isolated copy of the sessions and notifications databases, including the session journal and its paired history archive. Preserve the archive path inside the isolated environment. Verify the committed mapping, guard owner, decision and launch receipt. An older reader that cannot transfer bindings must keep transfers paused while guarded starts are pending. See [reversing a committed transfer](../../../docs/assistant_transfer.md#commit-failure-and-restart).

## Rollout and rollback

Deploy this reader before anyone submits guarded requests. A daemon without the guard refuses guarded requests (`question_guard_unsupported`). The due filter and the prepare check do not depend on the guard being wired, so a stored binding is always enforced.

The default rollback stops new guarded submissions and keeps the enforcing reader. Never restore a guard-blind reader over pending guarded rows. If a downgrade cannot be avoided, first cancel the bound pending schedules and record durable receipts, then reconcile claims that are in flight.
