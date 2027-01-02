# Thread commands and protocol

To start a conversation, follow [Threads](../thread-ledger.md).
To check automatic thread routing, see [assistant setup](../assistant.md#supplying-assistant-guidelines).

| Task | Reference |
| --- | --- |
| Check an installation | [Thread settings](#thread-settings), [availability](#availability), [rollback](#rollback) |
| Trace a message | [Read the ledger](#read-the-ledger), [message coverage](#message-coverage-and-reminders), [event history](#thread-status-and-event-history) |
| Route an idea | [Protected Home](#hand-a-home-message-to-its-threads-lead), [planner launch](#start-a-new-idea-with-a-planner), [classification](#publish-and-correct-tags) |
| Manage a discussion | [Assign a lead](#assign-a-lead-and-read-the-conversation), [reply](#answer-a-delegated-message), [review and close](#the-desks-review-and-the-close-check) |
| Implement a client | [Open a chat](#open-an-empty-agent-chat), [send a request](#start-and-settle-a-v2-request), [follow up](#follow-up-in-an-existing-public-thread), [reconcile receipts](#reconcile-chat-receipts-and-roll-back) |
| Integrate a service | [Peer ingress](#peer-ingress-placement), [reports](#reports-and-daemon-notices), [subscriptions](#lane-subscriptions), [delivery](#delivery-decisions) |

## Create and identify a thread

The ledger follows work by thread, goal, lane or chat stream. Entries link to
original records and show up to 160 characters of their opening words.

To create a named entry without starting a Chat, use the operator CLI.
With automatic handover on, the front desk must
[open it in one command](#hand-a-home-message-to-its-threads-lead) with its
lead and, if lanes are open, its lane or `--home-lane null` when none fits.
An opening without a lead is then refused with `thread_open_lead_required`.
The first command is for handover off, and for the operator in both modes.
The second is for the front desk with handover on. Only the front desk may
give `--lead` or `--home-lane`. Anyone else is refused with `thread_open_desk_only`.

```sh
agent-orch thread-ledger thread open --title "Review reminders" --request-id reminders-1 --json
agent-orch thread-ledger thread open --title "Review reminders" --lead HOST:AGENT --home-lane LANE_ID --request-id reminders-1 --json
```

The daemon returns a stable `thread_id` under the ledger parent.
The optional request ID lets you retry an open after losing its response.
Use the returned ID in `thread:<thread-id>` when classifying an input,
publishing a reply or correcting a subject. Keep `idea` on a new idea.
One message can carry several thread tags alongside goals, lanes,
`management`, `idea` and `issue`. Thread tags leave goal and lane briefs unchanged.
Delivery and reply duty depend on the lead settings below.

```sh
agent-orch thread-ledger tag add --subject operator_message:<input-id> --tag thread:<thread-id>
agent-orch thread-ledger timeline --thread <thread-id>
agent-orch thread-ledger timeline --thread <thread-id> --kind thread_event
agent-orch thread-ledger thread show <thread-id>
agent-orch thread-ledger thread list [--state open|parked|finished]
agent-orch thread-ledger thread rename <thread-id> --title "Weekly review reminders"
agent-orch thread-ledger thread park <thread-id>
agent-orch thread-ledger thread reopen <thread-id>
agent-orch thread-ledger thread finish <thread-id>
```

With automatic handover on, the front desk must also give `--lead HOST:AGENT`
to `reopen`. Without it the
command is refused with `thread_reopen_lead_required`.

The operator and the currently bound front desk can read and change threads.
The advisor can read them. A lead can read its own thread. Any seat can tag
its own direct messages without gaining access to the thread. A thread timeline includes each
currently tagged subject once and the thread's own events. The earliest
tagged message starts the conversation, even if you opened the thread later.
The `thread_event` entries have fixed membership. The tag commands refuse
them and the audit excludes them from `never_tagged`.

With legacy commands, park an open thread, finish an open or parked thread,
or reopen a parked thread. Only the currently bound desk can reopen a
finished thread. Parking a finished thread returns `thread_transition_invalid`.
Titles take one nonblank line. You can rename an ordinary thread in any state,
except one that was merged into another thread. That rename is refused with `thread_merged`. Repeating
the current state or title adds no event. The registry uses `v2_threads` for
identity and `v2_thread_events` for history. The latest state change and the
latest title are read independently by event sequence. Events from newer
versions remain on the timeline after rollback. Unrecognized events leave
both fields unchanged. `thread-ledger rebuild` restores event entries from
that history.

`thread` is always an enabled kind, so the thread commands and
`timeline --thread` are always available.

### Assistant home at the V2 switch

The first tab keeps the assistant composer and history. When the primary
session advertises `thread_home_v2`, Web and Mobile add `thread_home_v2: true`
to the existing composite `send` frame. Keep the same `msg_id` through
reconnects. A transport retry can have a different `request_id`.

With `thread.legacy.cutoff` on, fresh public home input requires this
capability, a registered operator and direct primary delivery.
The daemon files the input with the open,
unstaffed public group of the previous home admission or opens a group
in the same transaction. The title grants no authority. The direct
dispatch goes to the bound desk. No second worker receives the input.

For [committed uploads](../../services/chat-stream-v2/docs/committed-outbound-send.md),
the daemon finishes the original operator request even after disconnect.
The send handler selects the same primary home after the credential and desk
checks. In the input transaction the daemon checks the submitting mandate
against the actor, stream, generation, operation, request and message IDs.
The resulting `outbound_mandate_v1` origin proves home membership for
receipts and replies. It grants no registered-socket privileges. A client
retry keeps the same message ID and returns the original receipt.

When classifying pending replies, follow the returned
`classification_instructions`. Where they ask for tags, include the tag
listed under `required_thread_tags` for each corresponding input. Use the
returned reply commands. A desk final must name the original dispatch and message
ID. An acknowledgment, a staffing alert and a proactive note with a
reference leave the request open. Reopening either home shows the same
message and answer.

After the switch, a fresh proactive desk post needs one open, canonical
public thread. The daemon checks the audience and destination inside
the publication transaction. If the thread closes, defers or merges
after lookup, refresh the destination before deciding how to proceed.
A post cannot wake a deferred thread or silently follow a merge.

For a reversible trial, check direct input and the matching answer from
both homes. Allow a brief reconnect. On failure stop fresh writes and
use the existing rollback procedure. Keep the original receipts, groups
and handlers for accepted work. Reconcile held legacy dispatches by ID
before resuming them.

### Protected assistant home

`assistant.home.protection` gives the configured primary assistant's registered
operator audience one durable thread owner. Its direct session advertises
`protected_home_v1` independently of `thread_home_v2`. Current clients echo
both capabilities when offered and reuse their stable logical message ID.
The authenticated direct route and its receipt remain the source of delivery.
The current desk acts for new home work. An outstanding direct dispatch keeps
its original authority, including a recorded continuation.

On a fresh installation with the default [Home routing setting](#hand-a-home-message-to-its-threads-lead),
the first registered Web or mobile session protects Home. An upgrade preserves existing protection.
`tools/enroll_home.py` requires routing to be `on`. It also refuses while
`thread.legacy.cutoff`, `assistant.home.protection` or `thread.first_reply_enforcement`
has a saved value other than `on`. When enrollment is available, the census stops it if a choice
needs review. Asset permissions stay unchanged.

For manual review, run the read-only `thread_ledger.assistant.home.census`
using the current desk or an authenticated registered operator. If a reviewed
map is necessary, the setting write takes the census `home_revision` and,
where the choice is ambiguous, the explicit `home_thread_id`. Choose `new`
only when there is no safe existing live home and the map has been reviewed.
The writer recomputes the census. Mixed sources keep their ordinary thread
while verified assistant occurrences retain their physical reply destinations.
The revision covers original inputs, publications, file references, specialist
records and pending reply envelopes. Report review changes and missing specialist
assignments affect the census even before filing. An unverified source or
incompatible pending envelope stops activation. Undo checks the same specialist
inventory so a settled, unfiled report can keep its ordinary source visible.

The assistant session's existing event read and subscription keep transcript
order. `thread_ledger.assistant.home.resolve` checks the current operator before
returning a home link or an original message anchor. The associated
`thread_ledger.assistant.home.history` uses a separate ledger cursor while the
shared view is enabled. Web and Mobile prefer an original assistant-stream
occurrence. If it is unavailable, the first earlier-history page starts at the
verified ledger anchor. A link to a ledger-only row can supply its complete
`ledger_anchor` to the resolver instead of a message ID. Subsequent pages use
the returned ledger cursor. The reader filters occurrences already visible in the assistant stream, including
ones that arrive while the page is open. The existing transport heartbeat
closes the authorized connection if its credential is revoked. Web also uses
that heartbeat to recheck the browser's thread scope. Scope loss or rotation
closes the reader and clears its pages. Closing the reader returns to the
existing assistant session and transcript position.

Turning protection off before an accepted effect removes the prepared binding
and its reviewed empty opening if it still has only the recorded opening event.
After an admitted effect, the same setting switches to `paused`.
Fresh home admissions stop and original receipts and authorized settlements
remain valid. `assistant.home.shared_history` controls the shared history
representation on its own. It can be turned on only while protection is `on` or
`paused`. With protection `off` the change is refused with `assistant_home_unavailable`. Turning it off restores the previous view
using the same assistant-stream position.

An accepted home question reply can recover by its original USER receipt after
an interrupted specialist write. Submit on a home report uses the existing
report revision and submission receipt. When the associated question uses the
composite route, that receipt owns one USER answer. Delivery can remain pending
during a pause and resume with the same source after the home reopens.

### Thread questions and reports in V2

On a compatible daemon with thread asset writes enabled, the currently
assigned lead can pass the public thread ID to either command.

```sh
agent-orch prompt ask --thread-id "$thread_id" --question-id "$question_id" --title "Scope" --body "Include examples?" --option "Yes=yes" --option "No=no"
agent-orch asset publish --thread-id "$thread_id" --asset-id "$asset_id" --type report --title "Findings" --content-file report.json
```

Both send a top-level `thread_id`. The daemon verifies the assignment
and keeps the author even if a different lead later handles the answer
or feedback. If the question acknowledgment is lost, use
`agent-orch prompt status "$question_id"`. Never recreate it in chat.
The setting `thread.assets.writes` defaults to off. With `thread.legacy.cutoff`
on, ordinary text questions (including text-only decision
cards) can use these same authorized threads while assets stay off. Reports,
report review cards, designs and cards with images still require asset writes.
After cutoff, the current desk
uses the protected home for its questions, reports and controls. Omit
`--thread-id` to use that existing home or give its exact ID. A missing
home or different destination refuses the write. Other authors must name
their authorized source. Give every desk report a stable asset ID, including
when the destination is implicit.

```sh
agent-orch asset publish --asset-id "$asset_id" --type report --title "Findings" --content-file report.json
```

Retry with the original question or asset ID.

For an ordinary registered thread, automatic filing keeps the question on
its original thread alongside any goal or lane. The answer inherits the
question’s current tags, including manual corrections. The lead can cite
the latest verified operator answer as the source of the completion update.
A question already counted in the thread revision does not change it again
when filed automatically. After Undo transfers an open question, only the
chosen thread waits for the answer. The original history remains available.

### Open an empty agent chat

On an authenticated overview with `chat_spawn: true`, **New thread**
opens the Chat picker. The service checks the operator and settings
again before launch and when binding the ready session.
Send `thread_ledger.thread.spawn` with
`request_id`, `host`, `provider`, `model`, `effort`, `catalog_version`,
`resolution_source` and optional `account`. The selection launches an agent
without sending any input. Retry an uncertain result with the same request
ID and selection.

A ready reply contains `thread_id` and `chat` with `stream_id` and
`generation`. Return to an open thread through the thread list and contextual `thread.show`.
Mount Chat only while the returned binding matches the live session.
The first user message follows the ordinary Chat path. Filing uses the
generation recorded on the confirmed input to associate it and its reply
with the thread.

Without a configured assistant, the ledger uses `<local-host>:assistant`,
the same parent ID that normal assistant setup selects. This identifier
creates no seat or delivery queue. The service offers no assistant start
or append protocol until an assistant is enabled. Adding an assistant with
the same ID preserves the threads. A different parent cannot adopt them.
Restore the original host name or configured ID to regain that view.

After a verified native resume, an authorized contextual `thread.show`
can include `chat_resume` with `thread_id`, `stream_id`, `previous_generation`
and `generation`. After multiple resumes it also supplies `earlier_generations`,
a nonempty array ordered from the opening generation up to but excluding
`previous_generation`. Every step must be a verified resume of the same
native Plus Chat with consecutive history and adjoining receipt intervals.
Missing evidence or a lead transfer prevents the entire proof. A client can
replace a saved receipt only when its generation is in that verified sequence,
the stream matches, and the current Chat and qualified lead still match in
the same open, canonical thread. Queued sends keep their original generation.

### Start and settle a V2 request

The wire actions below use the `thread_ledger.` prefix. On an authorized
overview with `start_protocol: "composite_v2"`, send `thread.start.v2`
with a stable `request_id` and exact `input`. To start a separate linked
conversation, add the selected source ID as `linked_from`. The source
keeps its history and work. The detail view checks access to the source
again before returning the link.

If the opening response is lost, use `thread.start.status.v2` with a
fresh lookup ID and the `original_request_id`. Recover the destination
from the receipt. Preserve the draft until the save is confirmed. After
repeated matching unknown results, only the original writable client
can replay its saved frame with the same ID. Keep newer edits intact.

For assigned work, use the read and final commands in the delivered tell.
They carry the request and assignment sequence. A successor reads the same
request. A scheduled deferral retains the candidate while fresh work is
parked. A previously authorized final can still settle that request.
Only the operator can drop a security-stopped request via `thread.answer.v2`
with `state: "dropped"`, a distinct stable operation ID in `request_id`,
the original request ID, thread ID, dispatch ID and reason.

### Archive a thread and close its agent

The Delete action in the apps sends one request. A `thread.show` for the
signed-in operator carries `archive_protocol: "thread_archive_v1"` while
the thread can be archived. Without that field, offer no Delete action.
Send `thread.archive.v1` with a stable `request_id`, the `thread_id`,
the shown `expected_revision` and `expected_lead`, which is the shown
`{stream_id, generation}` or `null` for a thread without an agent.

The daemon uses the [same finish](#finish-a-thread) as the desk, then closes
the agent that the page showed. Only the bound desk can use
`thread.reopen` to bring the thread back without its earlier agent.
The reply names what happened to the agent in `agent`:

| Value | Meaning |
|---|---|
| `closed` | The agent is closed. |
| `closing` | The agent, or a helper inside it, is still busy, or a question or message still waits. It closes when that is done, also after a restart of the daemon. |
| `kept` | The agent has other work, such as another thread, an open work item, a promise or a helper of its own. It stays. |
| `none` | The thread had no agent. |

A repeat with the same ID returns the current outcome and never closes a
second agent. A changed thread or a different agent is refused with
`thread_revision_conflict`. Read the thread again before a new request.
A pending reply, question, promise or review does not refuse it. The desk
takes those over. A finish that has to wait answers with an `error_code`
such as `thread_report_pending`, leaves the thread open and gives the desk a
task that tries it again. The agent is checked directly before the close, so
its own question outside the thread keeps it open until the answer has
arrived. The `error` says the reason in a plain sentence. The apps show their
own sentence for each code.

### Finish a thread

The desk, a lead with a close instruction, an approved preview and Delete
all use one finish. It ends the discussion at once. Whatever still waits
belongs to the desk from then on, as an entry of `agent-orch assistant owed
list` with `source_kind: "thread"`. There is one entry for each source:

| Still open | What the desk gets | The entry ends when |
|---|---|---|
| Unanswered message | The message. One that a refusal holds keeps its hold. | It is answered. |
| Answered but unsaved messages, unfiled points | One entry with every ID | They are saved and filed. |
| Missing opening proof or closing evidence at an owner finish | One review entry for the thread | The desk records the outcome and closes the entry. |
| Question or report | The same card and revision. Later answers, verdicts and comments go to the desk. | The card is settled. |
| Work lane that needs a thread | The lane. Its state and its agent stay. | The lane is done or has a thread again. |
| Promise | The same entry with its deadline and proof | It is kept or withdrawn. |
| Message from the main chat | It returns to the desk's pending replies. | It is answered. |
| Idea a planner was to answer | The first answer | The desk has answered. |
| Words the operator gave for a new agent, when the change failed | The words | The desk closes it. |
| Question the review said to ask the operator | The question to ask | The desk closes it. |
| Written reply of the operator on the card that asked to close the thread | The reply | The desk closes it. |

`assistant owed list` has the original IDs of each entry in
`source_ids` and the commands that settle it in `command`, one on each line.
Words in capitals are for the desk to fill in. The reminder names the same. The
entry for unsaved messages and unfiled points exists only for a thread that
`thread.close.check` covers. `thread status` lists them for the desk after the
finish too. An entry that waits for the operator has no date. Every other one is
due after five minutes. The desk can also close an entry by hand with `assistant
owed close` and evidence. Reopening the thread takes nothing back from the
desk. A second finish brings the entry up to date with what is open then.

A finish waits only for these. It then creates or keeps the thread's one task
and returns `wait_code`, `retry_at` and `task_id`:

| `wait_code` | Reason |
|---|---|
| `thread_pending_reply` | A message is on its way, for at most 30 seconds. |
| `thread_report_pending` | The operator has unsent comments or choices, or a submission is on its way. |
| `thread_review_busy` | A review is being saved. |
| `thread_replacement_pending` | The thread is changing its agent. |
| `thread_kept_open` | The thread is marked to stay open, by the operator or by the desk's own hold. A confirmed Delete is stronger. |
| `thread_show_first` | The operator wants to see the result first. A confirmed Delete is stronger. |

The last word counts. Only what was asked for after it can finish the thread.
Such a word is a new message of the operator in the thread or in the chat of the
agent that led it at that time, also to a new agent that a change has just
started. So is an order to keep the thread open, **Not now** or a written reply on
the card that asks to close it, and an operator's order to change the agent, also
when that change fails. A Delete, an approval or an
instruction to the lead from before is refused, even if it arrives later.
Merging the thread, undoing a merge and reopening it end them too, for both
threads, and so does the operator's order to defer it or their approval when the
desk proposes that. The end of a hold brings nothing back. An answer to a
question or comments on a report are part of the work and end nothing.

When the order is not certain, the thread stays open and needs a new request.
That holds for a message in an agent's chat in the same second as a change of the
agent. It holds for everything from before the update that brought these rules:
no earlier Delete, approval or instruction closes a thread after it.

At most one finish of a thread waits. A new one takes its place, and the earlier
one is over for good. One exception protects the operator: while their Delete or
approval waits, a finish of the desk or the lead that would have to wait too is
refused with `thread_operator_finish_waiting` and changes nothing. If the thread
is marked to stay open, the waiting finish is withdrawn, and the answer has
`finish_withdrawn: true`. That answer is where the desk learns of it. When a
Delete or an approval ends without closing the thread for another reason, the task of the desk names it with the reason, after a merge the task of
the remaining thread.

A repeat with the same ID returns the first result. A changed thread is
refused with `thread_revision_conflict` and never finished by the repeat of a
waiting finish. One change is allowed: when the operator answers a question
while their Delete waits, the Delete stays in force. A new question or message
still ends it. A finish that was replaced, refused or withdrawn stays so:
the same request gets the same refusal, whoever sends it. Each run of the command
sends its own ID. A request without one repeats another only while the thread is
unchanged. On a daemon without an assistant nobody could take the open
things over, so such a thread stays open with the refusal named after the
first of them.

### Answer several inputs together

As the current lead, run `agent-orch thread-ledger thread pending-replies THREAD --json`.
Read the inputs before answering. Each set lists its original thread, kind,
members, assignment sequence and digest. Choose a member as the anchor.
Use the matching command for that set.
While nobody leads the thread, the desk uses the same commands for saved requests.
A request that passed to the desk at a finish stays with it, also after the thread
is reopened with a new lead.

A direct message can wait in the chat of an agent that no longer leads. The
reply lists it under `direct_messages`, for the desk while nobody leads and then
for the new lead. After a finish it belongs to the desk. Answer it with its
`command`, `thread answer THREAD INPUT --stream CHAT --message TEXT`, one message
at a time. The answer stands in the record of the thread and settles exactly that
message. It opens neither the thread nor the chat. A message without `command`
has no proof of its delivery, so no answer can settle it this way.

```sh
agent-orch thread-ledger thread answer THREAD INPUT --assignment-sequence N --dispatch-id DISPATCH --reply-set DIGEST --message "Both files landed."
agent-orch thread-ledger thread reply INPUT --reply-set DIGEST --final --message "Both files landed."
agent-orch thread-ledger thread reply INPUT --reply-set DIGEST --next-final
```

The first command uses the saved anchor's dispatch. The second answers
delegated messages. Delegated leads may use `--ack` before the final.
Acknowledging stops first-response alerts. Work stays open until final.
Saved requests and native Chats accept finals only. Each input keeps its
own receipt and any classification, status, decision or promise duties.

Saved and delegated sets cover exactly the listed inputs. Later arrivals
stay open. If the result includes a non-null `next_cursor`, pass its JSON
array unchanged, for example `--cursor '[41,null]'`. Continue until null,
even if a page contains no eligible set. Each page has its own digests.
The wake text stays compatible with old daemons. Its read result includes
the `pending_replies` command. A retry uses the same anchor, digest and text. If the assignment or a member changes, read again.
Existing single-message commands still work without a digest.

The last command reserves the next native Chat final without posting.
To answer a subset, repeat `--reply-subset INPUT` for each selected input,
including the anchor. Then answer in the Chat. Inputs left out stay open.
Without a declaration, one final settles every proven operator input since
the previous final of the same transcript. Inputs whose own delivery record
names a verified peer or service neither join nor prevent this. A queue
receipt needs the corresponding stamped USER in the same generation.
If that USER is a whole input of its own, a later input that contains its words
among others leaves its proof as it is. A second input with exactly the same
words still leaves it unproven. Part of a merged input has no such protection.
An input without such a record, a changed assignment, another sender or an
uncertain turn leaves all of them open for desk review. A tell ID in the
text is not a record.
A Chat send without proof counts as an unanswered message of its thread until
its proof deadline of 30 minutes, also after the lead was replaced or its seat
closed. It then owes no answer. A finish waits only 30 seconds for such a send.
After that the thread is finished and the message passes to the desk. While
the desk's own question about an ended discussion is open, its finish is
refused with `thread_revision_conflict` until the send is proven or the 30
minutes are over. If the transcript holds an input with the send's own stamp that
could not be proved, the thread stays open and nothing is filed or linked.
Proof that arrives later makes the message wait again until a
final answers it. A finished thread stays finished, also with such a message.
Finishing released its lead, so the desk settles that message with a manifest.
A Retry after an attempt that ended as not landed and has no USER
of its own is answered automatically only with unique proof: exactly one
input in the transcript carries its stamp. Otherwise it stays open for the desk.
A private service reminder for one exact lead generation, such as the title,
lane or status reminder, that arrives inside a turn does not keep that turn's
message open when its own delivery is proven. Without that proof, as with a
repeated or pasted copy or a reminder for an earlier generation, that turn's
message stays open for the desk.
A retry alias carries the original send's assignment. The daemon can only
verify the binding from authenticated ingress onward.

An acknowledgment stops the first-response alert and leaves the final
open. A returned delegation stays with the desk until the final. A status
classification or saved decision does not answer a request. Finalizing a
request does not close a promise. Use the existing Promises commands for
due dates, handoff and closure.

### Reconcile Chat receipts and roll back

Only the bound desk can run `agent-orch thread-ledger thread reconcile-replies --json`.
Preview is the default. Inspect the proposed events and unresolved IDs.
Use `--mode apply` to revalidate and record proven singletons and whole
turns without sending anything. An already filed Plus singleton with an exact original
assignment, claim and uninterrupted turn may gain its missing member link.
Its old projection and receipt stay intact. The `preserved` field lists
these links. For each mode, start at zero and pass each returned
`next_cursor` as `--cursor` until null. A preview over several pages can show
one turn twice. Apply records it once. Keep the applied journal IDs.
Use `--mode reverse --journal-id N` to undo an unchanged repair.

To resolve ambiguous history, pass the same reviewed JSON file with
`--manifest FILE` to preview and apply. Supply `stream`, `thread`,
`generation`, session `birth` and `members`. Each member needs
`receipt_row`, `receipt_id`, `request_id` and two objects, `user` and
`final`, each with numeric event `id` and `body_sha256` of the exact
stored UTF-8 event JSON. List rejected final IDs in `excluded`. Include
any previously filed members of a shared final in `prior` in the same
format. Their original projection stays intact. A mismatch rejects the
manifest as a unit.

Before changing versions, quiesce input, notice delivery and background
ticks. Drain in-flight deliveries and filing and preserve a database
snapshot. Reconcile leases and uncertain tells through the original
receiver proof. Never clear a claim to force delivery.
On upgrade run restore before resuming delivery. Before downgrade, page through
`--mode hold` while quiescent and verify a second pass changes nothing.
This journals waiting registered rows as `no_reply`, preserving attention
while preventing old filing from guessing a final. Keep completed keys and
the journal. On re-upgrade, before resuming ticks, page through
`--mode restore`. Only unchanged rows return to waiting. Review conflicts
at the desk. The next filing pass rechecks authority and evidence.

### Follow up in an existing public thread

For V2, opt into `append_protocol: "composite_v2"` on contextual
`thread.show`. A matching response permits `thread.append.v2` even
with a null target. Send the thread ID, stable request ID and exact input.
A saved receipt completes submission. Use `thread.append.status.v2` for
uncertain submissions and `thread.pending.v2` when the separate
`pending_protocol` is advertised. Neither lookup sends a message.
Keep drafts if the relevant write capability is missing.

In the web app, the title opens the thread list and **New thread**.
The sidebar still groups threads by lane. When the overview advertises
`chat_spawn`, New thread opens the Chat picker. The first message goes
through Chat after the start receipt, contextual `show.chat` and live
session agree on the stream and generation. A lead alone cannot open
Chat. Saved history remains available if the bound session goes away.

Opening a thread through the Chat picker makes it the operator's for good.
The daemon reads that right from the saved opening alone. It never depends
on who leads the thread now or led it before, so replies stay available
after an account handoff, a desk or operator assignment, a resume or a
crash. Every send still checks the audience, the thread's state and merges,
and like every other operator write it checks that the sender's login is
still valid at that moment. A thread without a saved opening stays closed.
The original Chat registration stays with its first agent. The daemon starts
no agent and forwards no old input. Once a replaced Chat is confirmed closed,
an interrupted operator request with a verified receipt stays in the
original history as unanswered until a reply is proven.

Use a fresh contextual show. With legacy writes enabled, `composite_v1`
names the new lead in `append_target`. Send that exact pair as
`expected_lead`. With `composite_v2`, the target is null. A fresh request
is saved to the thread and the lead receives a reference to read and
answer. Only the current lead can read and answer it. Without a live lead it
waits for the desk. Earlier authorized history remains readable in full,
also after a resumed session closes and moves to the archive. The archived
session counts only if it closed within the latest run. Otherwise those
entries show their opening words.

A Plus Chat whose original session has confirmed death evidence keeps its
history readable in full, with or without a successor lead. The same holds
for a Chat the desk registered, from its registration on. This grants no
send. A reply is returned in full when the rule that filed it links it to a
question filed on the same thread. A reply filed before native links existed is
shown the same way, for display only: the read names no question, writes
nothing and settles nothing. Any native final, member or declaration for
that turn leaves the reply to its own proof.

The thread owns its history. For a thread that the operator opened with Plus or
through the main chat, the filing pass files every main-line text of the agent
that leads it, interim and final, once and with its assignment and exact run in
`v2_thread_turns`. So a message that the lead brings without a new question also
stays when the thread is finished or gets a new agent.
The pass files a text only while the run, its time inside the assignment and its
visibility can be proved. Existing threads are filed by the same pass from
the start of each assignment, and a repeat adds nothing. What cannot be
proved is not filed, and `audit` counts it. The
[three fixed sentences](#fixed-last-lines) are not filed where the chat hides
them. The operator's timeline adds these turns to its stored entries
with the same key, limit and full text. The database marks a run for good
in the transaction that hides it or gives it a role
(`v2_run_marks`), so nothing of it is read again, also when it is shown again
or another run takes its name. The one exception is the agent of a new thread
from the main chat. It starts hidden and is shown with its first message, so
that start hides nothing it says in the thread. Threads from before this rule
are released once, unless their agent was hidden when the service checked.
Runs from before this table are judged by their last recorded state. Which
roles are protected is the operator's own setting, so taking a role out of it
shows the turns of its agents. The audit gives only totals of filed, withheld
and unproven turns, to every caller.
<a id="what-a-lead-reads"></a>The desk and other seats never read a turn. The
confirmed lead of the thread does. Its timeline has the turns of earlier
leads, with `unmatched: true` and the note "answer without a certain question"
for an answer that belongs to no single message. A Chat text is there
completely or not at all, so nothing of a hidden or protected run shows, also
no opening words. The live Chat keeps showing its own transcript until it
gives way. The title is the exception: without a chosen one it comes from the
first message, so that first question can show in the title even if its run is
hidden or protected. An answer that is also filed the ordinary way follows its tags and
appears once. A message that the operator sent to a registered Chat is read in
full by its admission stamp, also after that session has closed.

Each of the operator's devices has its own credential. A full timeline read
returns the same text of an ordinary thread to every unscoped operator
credential, whichever device opened the thread or sent the message. Scoped
credentials, seats, protected and private sources keep their own limits.
Sending, retrying and reconciling a request still require the credential
that sent it.

For existing threads without a native binding, the scoped transcript
uses Chat's message display, upload indicator and Working row. Opening
metadata stays in the ledger, and the conversation shows lead changes in
plain language. Retained pages keep their ledger cursors, including pages
made up of opening metadata. A reader above the latest messages keeps
their place and sees the count of new messages on **Scroll to bottom**.
Sending and Sent share one bubble when a single saved input matches the
local request. Working tracks outstanding replies. Retry and discard apply
only to an unsent request. The web outbox claims
each draft revision in the same transaction that saves its request, so
another tab cannot submit the same draft under a second ID.

A background read timeout keeps a verified transcript in place. Scope
changes and authenticated read refusals clear the transcript and composer.
The web bridge reports scoped server failures as **Thread unavailable**,
so this response also clears the view when the bridge cannot distinguish a
server timeout from an authorization refusal.

#### V1 follow-up

For the selected thread, request `thread.show` with `include_context: true`.
An authenticated operator can receive an `append_target` containing the
eligible local lead's `stream_id` and `generation`. If the field is missing
or null, keep the draft and disable sending. The list and the presence of a
lead alone cannot establish that a thread accepts public follow-ups.

#### V1 composite send

The following actions use the `thread_ledger.` prefix. Check for
`append_protocol: "composite_v1"` on contextual show and a matching
`append_target`. A missing capability disables Send. The versioned verb
also makes a server downgrade refuse a new Send before writing anything.

Use `thread.list` with `include_context: true` and `overview: true` for
an unpaged list. Each authorized ordinary row includes `filing.home_lane`
and `last_visible_at`. The optional `waiting` flag is true for a proven
open operator question and false when the question store proves none.
If the store is unavailable, omit the flag and preserve the selectable list.
`qualified_lead` holds the `stream_id` and `generation` of the lead for which
`thread.show` now gives `lead_qualifies: true`, and is absent otherwise. It
does not say that the lead is working.
Open `thread.show` for the revision.
Keep the selected ID separate from its canonical ID and merge link.

The shared chat core's `groupThreadsByLane` groups the received list by
`filing.home_lane` in source order. Distinct lane IDs stay distinct even when
their titles match. A null lane, an absent filing and an unresolved lane ID
have separate group identities. Resolve titles only from the current
authorized lane inventory. Counts and attention totals cover received rows
only, and a lane refresh reprojects the accepted list without a list fetch.
The operator overview may include
a plain optional `status_preview` from the newest visible authored progress.
Use its result or outcome only, collapse whitespace and truncate to 160
Unicode codepoints including any ellipsis. No objective, next action, owner
or earlier-progress fallback is returned. The service checks at most 64 rows
and 12 recent changed batches per eligible row. It selects the newest batch
first, checking older batches only when needed. One batched scope check and
one exact-subject membership read prove candidate visibility. Question and
operator sources use batched source reads with the same Status proof; up to
four other local source proofs use the exact resolver. The list omits Git
sources. A fresh history read confirms the result. Timeouts, uncertain or
inaccessible facts, private or merged-away IDs and response-budget exhaustion
omit the preview without dropping the row or changing its activity time.
Older services may omit the field entirely.

Recent uses the shared waiting-first order and opens on first browse. Needs you
counts only `waiting: true`; the other visible rows appear under Latest activity.
Unknown attention stays unknown, and the Lanes view shows a positive count
only when a member is proven waiting. Lane totals and expansions use the same
received browse rows. Optional `status_preview` is the authorized newest progress
fact from the list response, rendered as a single line when the shared decoder
accepts its normalized text of at most 160 Unicode code points. A missing or
malformed preview has no substitute. `threadMarks` resolves symbol collisions
over the whole authorized browse population, independent of activity order,
name or lane. The transient Web picker retains tab, expanded lane identities and
scroll across verified reconnects within the same namespace, while every list
read must establish current connection authority. An explicit thread read denial
retires that row from all mounted browse surfaces and fences earlier requests
in the shared scoped filing ticket sequence. A fresh authorized browse read may
restore the row. Selecting a browse row
opens the existing Chat face full width; Escape and outside dismissal restore
trigger focus without changing the selected conversation or draft. Both tabs
use the existing passive list refresh, with no separate per-row Status read.

Within a verified account and connection generation, the Web page retains the
last confirmed overview and newest confirmed conversation pages for the last
20 read threads in memory. Reopening paints the retained read data and reading
position after scope verification, while fresh list, contextual show and timeline
reads proceed. Fresh contextual show establishes delivery authority and makes the
saved draft available while the timeline refreshes. The accepted overview is
shared by mounted browse surfaces and the assistant label projection. Denial,
confirmed full-list removal, and scope or connection loss retire the corresponding
cached and mounted data together. A filtered attention-list absence requires
an exact contextual read of the selected thread. A passive reader sharing an
in-flight list keeps that request's original issue ticket, including across an
intervening denial.

All overview views prove waiting from both open linked questions and open
question origins, including before their tagging pass. An unavailable origin
store leaves absence unknown. The operator credential is checked again before
returning an overview, including attention-only rows; a revoked credential
receives the existing unauthorized response.

The Web thread list and header marks use the canonical
`pentacle-chat-core/lane_hues.json` palette bundled with the renderer. A current
contextual show with an assigned home lane and a known color key supplies the
header mark hue in the registered Chat and ledger history faces. A current
authorized inventory must resolve the exact lane ID. List marks use the
authorized overview. Thread conversation, Status and Event log use the
ordinary theme surface.

For a connection scope, overview and contextual reads share a per-thread filing
sequence watermark. Sequences must be nonnegative safe integers, and zero is
reserved for an unfiled thread. A newer overview immediately clears a stale
detail mark hue until a current contextual show catches up. Equal-sequence hue
resolution follows request order, and conflicting lane IDs require another
read. Missing inventory, invalid filings, and scope or binding invalidation
clear the mark hue. The selected conversation rechecks filing on the existing
detail refresh and browser focus paths while retaining draft and history state.
Its passive `thread-ledger:show` Web bridge mode uses the same daemon read and
can retire a withdrawn append grant. It cannot establish or replace a grant,
so a display refresh cannot supersede an outstanding Send preflight.

The core's `threadListStatusFacts` uses the overview's exact thread ID,
state, visible time and tri-state `waiting`. `threadDetailStatusFacts` uses
the accepted contextual show's revision and unique open question IDs in
`waiting_for_operator`. Detail requires the current authorized list row and
a fresh, matching physical and canonical thread on the same connection and
selection. An empty linked list leaves the overview attention bit intact.
Clear supplemental detail on invalidation or a history refresh without an
accepted show. This detail grants no append authority.

In the operator overview, a currently accessible registered Chat can
advance an open thread’s activity time. Use the later of the ledger time
and the visible message preview time for that exact generation. Tools,
hidden activity and an unregistered lead cannot advance it. The Web
picker loads on entry. Threads waiting for the operator still come first in Recent.

An `open_attention` overview with `include_context: true` can return
`thread_list_changes_v1: true` to an operator who can receive origin notices.
Opening, parking, reopening, clearing a lead or finishing a thread sends
`assistant.thread_origins.changed` with `refresh_only: true` after commit.
An unchanged retry sends no new notice. Refresh the visible list on changes
and check once a minute for missed updates. Without an explicit `true` on
the latest reply, keep checking every five seconds.

For browsing, add `view: "open_attention"` without a state. The reply
echoes this view and includes open threads and accessible
parked conversations with an open question or an outstanding input.
The existing return worker reopens scheduled threads. An open promise
alone does not put a parked conversation back in the browser. Omit the
view for a full inventory, audit or title search. An explicit `state`
still requests exactly that state. A filtered list cannot establish or
revoke access to a selected thread. Use an authorized `thread.show`
and `timeline` by original ID. In Web and mobile, a history link can’t
open a finished thread. A missing or merged
selection never redirects automatically. On Web, when A is combined into B,
keep A selected and its draft separate. Remove its history and composer.
Only show the name of B and the action to open it after fresh reads of A
and B agree on the destination. Check again on activation. Passive reads
carry no permission to send. A changed account, connection or selection
invalidates the action. Undo restores the ordinary view of A.

### Closed messages in V2

When the current thread’s authoritative state is `finished`, Web and mobile
close its view automatically, including a chat selected through **New thread**.
The thread stays unreadable in both apps until the assistant reopens it.
Unsent text stays with the thread and returns to the message box on reopening.

Only the bound assistant can reopen a finished thread. The service rejects
a late operator append or an operator’s direct reopen with
`thread_transition_invalid`. Treat that response as a refusal. Do not
retry the message or offer a destination.

If a Send response was lost, check `thread.append.status.v2` with the
source thread ID, the original Send ID as `original_request_id` and a
fresh lookup ID. A missing or malformed reply permits only another
status lookup. Never use V1 or the blank composer to recover the message.

### Lead-bound V1 messages

Save the exact text as `input`, `thread_id`, `expected_lead` and a stable
`request_id` before sending `thread.append.v1`. The daemon admits one
USER event, receipt and route together in the original thread. Its
private conversation key has no public session. Ordinary chat routing,
classification, notifications and reply duties do not own these turns.

After interruption, read `thread.append.status` with a fresh transport
`request_id`, the original Send ID as `original_request_id` and the
unchanged `thread_id`. The response echoes both IDs. This lookup never
submits input. Every known result includes the same `dispatch_id`.

| State | Evidence and action |
| --- | --- |
| `unknown` | Keep the attempt pending. Absence does not establish non-delivery. |
| `admitted` | A committed route exists. Native delivery may still be waiting or uncertain. |
| `delivered` | A receipt and native USER confirm the input. Wait for the final. |
| `answered` | Read `timeline` with `thread` and `full: true`. The USER and publication carry the original `request_id`. Display exact bodies only when `full_text` is true. |
| `failed_after_delivery` | Matching native lifecycle evidence closed the delivered turn without a reply. Never replay that input. |
| `not_delivered` | A confirmed refusal before input permits one explicit retry with a fresh Send ID, `retry_of` set to the original ID and the same actor, text, thread and lead. |

Two distinct Sends can be admitted before the first reply. Only the
dispatcher can start the next turn for a given lead and generation. It
checks admission evidence, destination, ownership and eligibility again
after restart. The physical receiver hold protects input until native
confirmation. The answer slot remains occupied until durable final
linkage or a proven terminal outcome. A typed failure requires a matching
start and terminal surrounding the sole receipt-bound native USER in the
same session and transcript. An ambiguous interval remains pending.

#### Legacy direct append

A competing `thread.append` receives `thread_receiver_pending` before
reservation. It never creates a second queue. Preserve this path for
existing clients and their original reservation keys.

For `thread.append`, save the `thread_id`, a unique `request_id`, the
exact `input` and that target as `expected_lead` together. The service
checks the binding again before delivery. Keep all four values unchanged
when reconnecting. Never switch to a generic send or a different lead.

The response identifies the thread and request. A `landed` input has a
delivery receipt and matching input evidence. An `unresolved` input may
already have reached the lead. Keep it pending. Only a correlated `reply`
identifies the answer by `stream_id` and `event_id`. If `source_missing`
is true, show that the answer is unavailable.

#### Interrupted delivery

An interrupted submission can leave a draft in the receiver. A transport
return, queue observation, terminal echo or elapsed timeout cannot clear it.
The service holds further input to that destination across restarts until it
can match a unique native user event to the exact request, physical receipt,
lead generation and input. A matching late event can settle the original
request without a resend. A combined or ambiguous event cannot.

The service records a durable hold immediately before the first possible
body write. A staging error or cancellation before that point permits an
explicit retry with the original request only after recovery confirms the
sender has stopped and the service has saved a receipt proving input never
started. Recovery alone never sends a message. Once the hold commits, even
a timeout or cancellation requires receiver confirmation. Normal close and
handoff refuse before terminating a held receiver. Queued operations for
other destinations continue to reconcile.

The eligibility check and physical submission share one protected interval.
Once dispatch stops, global filing and kind settings remain usable. Other
leads can receive messages while one destination awaits evidence. Loss of
the original request lock preserves the destination hold. In that case a
separate exclusive check on the original store directory can restore global
settings only. If evidence never arrives, the destination stays unavailable.
Do not rekey the request, clear a pending draft or delete lock files.

### Start a private conversation

These authenticated daemon operations use the prefix `thread_ledger.thread.`.
The `thread` tag kind is always on. `thread.evolution.writes` is retired
at `off`: it reads as `off` marked retired and refuses `on` with
`thread_setting_retired`. New private starts and lead relaunches are
refused with `thread_evolution_disabled`. So is `direct.recover` when it
would need a new agent. Existing private threads stay
readable. The steps below describe the remaining code.

1. On confirmation, save the draft with its unique request ID in the
   original operator's private storage. Send `direct.start` with
   `confirmed: true`, `request_id`, `host`, `provider` and `input`.
   Include `model` and `effort` only when selected. Cancelling before
   confirmation sends nothing. Choose a configured host and a Codex or
   Claude session. Only those transports supply the native final reply
   evidence used to settle a direct turn.
2. Retry an uncertain result with the same ID and original fields, even
   after reconnect. The daemon reserves the host and resolved launch tuple
   before spawning. A changed request fails. A missing lead can mean the
   original launch is still starting. Keep the same ID until resolved.
3. Use `direct.show` with `thread_id` for the first-message title, native
   input and answer references, delivery attempts and question status.
   Only the original operator can read this view. Shared listings show
   “Private thread”. A direct reply stays in its native conversation.
   A follow-up sent through the assistant can still appear on both
   timelines through one tagged publication.
4. Use `direct.send` with the thread ID, a fresh request ID, `input` and
   the observed `expected_lead` object. After a return with no lead, pass
   an explicit null to launch on the next message. To recover a pending
   turn after lead loss, use `direct.recover` with its original request ID,
   the thread ID and the observed lead. Supply the original input if the
   first receipt is missing. If the last turn is settled but its lead
   closed, send the next message with the last observed binding. The
   daemon checks that binding before replacing the lead. Retry with the
   original addressed thread ID and key even after a merge or undo.
   Resolve outstanding questions and let the producer consume any answer
   before replacing or releasing it.
5. If the asking lead closed before receiving an answer, check the
   notification. Only a failed delivery with reason
   `question_producer_gone` and no attempted input can move. To authorize
   the replacement to receive those answers, include their question IDs in
   `recover_answers` on `direct.recover` or the next `direct.send` for a
   settled turn. Include all outstanding answers and retry with the same
   list. The original question keeps its source. The same notice waits for
   the replacement's confirmed input before delivery. An open question
   or uncertain delivery still blocks replacement.

### File, defer and consolidate

Request `show` with `include_context: true` for filing, question references
and the current revision. Use `file` with `thread_id`, `expected_filing`
(the last filing sequence, initially zero) and `home_lane`. The home lane
supplies the color. `linked_lanes` and `goal` are refused with
`thread_evolution_disabled`. The operator cannot file with `file`. The desk
or a lead cannot refile a thread that carries an earlier operator override:
the request is refused with `thread_filing_locked`.

The current desk or the exact current active lead may assign, move or clear
the home lane of an open ordinary thread. Read the current filing first:

```sh
agent-orch thread-ledger thread show THREAD_ID --include-context --json
agent-orch thread-ledger thread file THREAD_ID --expected-filing 0 --home-lane LANE_ID
agent-orch thread-ledger thread file THREAD_ID --expected-filing FILING_SEQUENCE --clear --json
```

Use the `filing.sequence` returned by the current contextual show. The file
command sends `filing_mode: "home_lane_v1"` with precisely `thread_id`,
`expected_filing` and `home_lane` (explicit null for clear). Each changed
placement records a new filing sequence. A matching sequence and value add
no event. A stale sequence conflicts even for the same value. After a lost
reply or conflict, read again before deciding whether a change is needed.
The narrow mode excludes protected Home, private/direct or ambiguous
sources, merged and non-open threads, operator overrides, linked lane or
goal filings, and unauthenticated or former leads.
Unmarked requests allow only the desk's initial placement, including exact
retry and registration. Other filing, linked lanes and goals are refused
with `thread_evolution_disabled`.

#### Plus Chat title and lane

A Plus thread opens as `New chat · <host>`. While it keeps that placeholder,
it takes its lead's durable session title once, inside one write
transaction. The daemon's first-turn summary of the operator's message is a
provisional copy that the agent's own title replaces once. Until then it
still counts as a missing title for the reminder below. Before that summary
becomes the session title, the daemon records its digest for the exact Plus
thread and lead generation, so a missed copy, a restart or the nudge pass's
repair keeps it provisional. The summary only fills a session title that is
still empty in that generation, under the session lifecycle lock, so a title
chosen meanwhile wins. An explicit rename copies only the title it committed,
for the generation it committed it in. A thread opened before this tracking
keeps any copy provisional until an explicit title. Renaming the seat or the thread to
the same text chooses it without a new rename event. Any operator or desk
rename ends copying. Later agent titles never rename the thread.

When the exact current lead of an unfiled Plus thread runs `agent-orch title`
on itself, the reply adds `thread: {thread_id, filing_sequence}`. Other
callers and filed threads see the usual reply. The operator-facing launch
instruction tells the agent to read `lane_choices` with the contextual show
above and file only a fitting lane with that sequence. `lane_choices` lists
only the ids and titles of open lanes on this desk, and only that proved
Plus lead sees it (`LANE_CHOICE_SOURCES`). Other leads keep their filing
authority without the list. A seat still cannot run `thread list`.

After the usual two-operator-turn grace, the nudge pass sends that lead one
private title reminder while the thread has no chosen name, in place of
the ordinary title nudge, and one private lane reminder while the thread was
never filed. Notice ids make each reminder once per thread and lead
generation across restarts. The title reminder shares the ordinary title
cooldown. It is skipped while an ordinary or combined title reminder for the
same generation is pending, delivered or ended with a possible-input receipt.
A reminder that failed before input stays eligible. A direct ordinary title tell counts
once its retained delivery proof names that generation. A send without
proof only starts the cooldown. Once it exists, a pending ordinary
title reminder is retired, no ordinary title reminder is selected for that
generation, even after a manual thread name, and a queued combined card keeps
only its card reminder. Each retry without a possible-input receipt is
rechecked like a first attempt, and the ordinary reminder's check commits with
its tell reservation. Each reminder is rechecked before pane input and
retired once the thread is named, filed or the lead changes. An explicit
clear counts as filing, including that lead's clear of a lane that was never
set, which adds no filing sequence. A reminder that ends undelivered keeps
its terminal reason on the row and sends no delivery outcome, so nothing can
paste it twice. Nothing is posted to the thread or chosen for the lead.
`thread_organization.queue_lane_notice` and its `source` table let another
producer reuse the lane reminder and its delivery fence.

Before you start a daemon older than these reminders, retire them. Older
queues deliver unknown kinds without their fences, even an already attempted
one. Stop the current daemon, then run this once against the sessions
database:

    UPDATE v2_outbound_notices
      SET terminal_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), terminal_reason='retired_before_rollback',
          next_action='kept as evidence; an older daemon cannot fence this private prompt',
          lease_owner=NULL, lease_until=NULL
      WHERE delivered_at IS NULL AND terminal_at IS NULL
        AND kind IN ('thread_plus_title','thread_lane');

Rows, attempt counts, errors and tell evidence stay. For a retired row with
attempts, check the lead's transcript before assuming it was never seen. The
older daemon ignores `v2_thread_title_origins` and the `lane_declined` and
`plus_provisional` markers. After an upgrade, the retired notice ids keep
each reminder from being sent again.

The desk's `thread lead set` also registers the
lead's visible Chat on the thread, whether or not the thread is filed. A
hidden or private lead leads without a Chat. Repeat the command once the seat
is visible. When the desk replaces a lead, the new lead's Chat takes over in
the same step. The former Chat keeps the messages it received before that:
they are filed on the thread, stay in its history and hold it open until they
are answered. An operator's Plus Chat keeps its registration on
`thread lead set`. It gives way only when the desk reopens the thread with a
new lead. The thread stays the operator's.

An assignment by the operator registers nothing. In that case, to open an
existing visible Chat from an ordinary thread on request, the current desk
opens the thread and assigns the existing seat with `thread.lead.set`. Check the exact stream and generation against the
qualifying lead in `thread.show`. Include that pair as
`register_chat: {stream_id, generation}` in `thread_ledger.thread.file` with
the home lane and `expected_filing: 0`. The same request works on an exact
retry of the first placement. Check the lane and unchanged lead, then use
an authorized operator's contextual `thread.show` to verify `chat`.

Ordinary filing alone leaves Chat unregistered. Registration starts no
agent, sends no input and does not copy prior messages. A conflicting
registration or stale, hidden, private or transferring lead cannot register.
Only sends that start after registration under the current assignment file
to this thread. Restoring the same lead excludes sends from the gap, even
if processing was delayed. Retrying the registration keeps the original
receipt position. Previously filed history stays readable.

A question tag can reference an existing `input_id` on the same thread
through its `context` object. `input_id` is required. `prior_question_id` and
`change_id` are optional.
For a private question, use the input key from the attempt delivered to
the asking lead. The original operator can see the native input reference
on the corresponding question in `direct.show`. The survivor includes
linked question history until the merge is undone.

The current desk can record
an operator decision on an ordinary thread through `thread.park` or
`thread.reopen`. Supply the original `thread_id`, a fresh
`expected_revision`, a stable `request_id`, a nonempty `reason` and
`ruling_message_id`. For a park include `due_at` in UTC. `thread.finish`
takes the same fields, but only `thread_id` is required: see
[Finish a thread](#finish-a-thread). A ruling that the desk names on a
finish must still be a real operator message. Use the input ID of a composite operator message or a trusted
landed operator send filed to an open ordinary thread of the same home.
For finish or park, the original operator message admitted directly to
that exact thread also qualifies when its retained admission proof is available.
The ledger verifies provenance. The desk must check the decision covers
the chosen target and action. A publication, seat tell or caller-supplied
message body cannot substitute for the input. For example:

```sh
agent-orch thread-ledger thread finish THREAD --request-id KEY \
  --expected-revision REVISION --reason "Operator requested cleanup" \
  --ruling-message-id INPUT_ID
```

Use `thread park` with the same flags and `--due-at UTC_TIME` to park, or
`thread reopen` with the same flags and [`--lead`](#reopen-with-a-lead) to reopen.

Parking and reopening refuse protected and private destinations, pending
replies and active questions. Parking also refuses a thread without a home
lane. Reopening needs none. A finish refuses protected and private
destinations and needs no home lane. It does not refuse pending replies or
active questions: they pass to the desk, as
[Finish a thread](#finish-a-thread) describes. Parking and reopening do not
modify promises. Reconcile the
returned `open_owed_ids` with the before and after records, including
promises opened on publications. Finishing or parking releases the
lead. Reopening restores the thread, without restoring that assignment.
No other lifecycle or filing permission changes.

For versioned cleanup without a ruling message, send `thread_id`, `expected_revision`, a unique `request_id`
and a reason. Read again if activity has changed the revision. The
operator can decide directly. For an ordinary thread the bound desk can
use `proposal` with the full action name (such as `thread.retire`) and
`ruling_id`, ask the returned question unchanged and supply the approved
ruling with that exact decision. A pending reply, commitment or question
that would lose its lead blocks cleanup.

- `defer` or `park` needs a `due_at` date or an observable `return_event`
  with another thread's ID and `state: "finished"`. Use a check date for
  other events. The maintenance pass reopens the same thread once.
  Rescheduling, reopening or retiring cancels the earlier return.
- `finish` takes optional `evidence` and follows
  [Finish a thread](#finish-a-thread). Use `retire` for work that has been
  dropped or superseded. Parking and finishing release the lead.
  Only the bound desk can use `reopen` on a finished thread. This restores
  the timeline without sending a message.
- `merge.preview` takes the source thread ID and `survivor_id`. Check
  both revisions and the references before sending `merge` with those
  IDs, `expected_revision` and `expected_survivor_revision`. Only
  compatible audiences can merge. Old links resolve through the survivor.
  Later posts stay there if the merge is undone.
- For public V2 threads, the operator or the current desk can decide
  Merge or Undo. While `thread.review.rolling` is `on`, only the operator
  decides a Merge, or the desk with an approved ruling. The desk offers it
  as a review of kind `merge`. Leads refer the decision to the desk. Run
  `agent-orch thread-ledger thread undo-preview SOURCE SURVIVOR --json`
  to read both revisions and the complete `work_tags` array. The default
  keeps each pending request, question and report revision on its side
  of the split. To choose the other side, change only its `thread_id`.
  Open work cannot go to a side that is finished after the Undo: the request
  is refused with `thread_transition_invalid`.
  A linked review question and its open report must stay together.
  Send the entire array with `thread undo SOURCE SURVIVOR --work-tags JSON`,
  including `[]` for no open work. Both `thread undo` and `thread merge`
  require `--expected-revision`, `--expected-survivor-revision`,
  `--reason` and `--request-id`. Use `thread merge-preview` before Merge.
  Reuse the exact decision and ID after a lost response. If a revision
  or the open items changed, preview again. A busy or unavailable review
  store leaves membership unchanged. Undo preserves original authors,
  request IDs and history. The chosen thread determines the handler.
- `review` lists possible duplicates, settled exchanges, overdue promises
  and due returns. Reading it neither changes state nor schedules work.

These decisions need no setting. Untouched legacy threads retain their
original commands.

### Discuss an idea from protected Home

For current inputs with routing on, use [places](#hand-a-home-message-to-its-threads-lead).
The following manual process covers the older discussion setting and work
already admitted through it.

`assistant.home.discussions` is `off` by default. A registered operator
can change it directly. The current bound desk can set it to `enforce`
with the original registered operator message ID and a nonblank reason.
The message can come from Home or a confirmed operator send filed to
one open ordinary thread, including a planner Chat. Use the original
send's request ID for a Chat. To switch discussions `off`, the desk
needs only a reason.

```sh
agent-orch thread-ledger setting set assistant.home.discussions enforce \
  --ruling-message-id MESSAGE_ID --reason "Enable manual discussions"
agent-orch thread-ledger setting set assistant.home.discussions off --reason "Pause discussions"
```

Changes are audited. A supplied ruling is good for one change across discussions,
status enforcement, rolling review, the close check and the close notice. An exact retry
by the same desk generation succeeds without another audit entry while
the change is still current. A failed prerequisite check leaves the
ruling unused.

For Home enforcement alone, the desk can instead cite a recorded
approval with `--ruling-message-id answer:QUESTION_ID`. Use the original
question ID with this prefix. The same reason, audit and one-use rules
apply. The approval must be an answered or consumed question from an
ordinary thread with the following format.

- Use `Enable Home idea discussions` as the title, optionally followed by
  `with the REVIEWER-reviewed rule`, where REVIEWER is one alphanumeric word.
- The first sentence is “Approve the reviewed plan and turn on Home idea
  discussions once the instructions are ready?” **The desk must read the
  rest of the question**, check that the instructions are ready and stop
  if any explanation contradicts or limits the approval.
- Use a version 1 `approval` card with subkind `permission`, `single_choice`,
  custom answers allowed and no default action. The two choices in order
  are “Approve and enable” (`enable`) and “Keep discussions off” (`hold`).
  The card recommends `enable`. Only an explicit selection of `enable`
  without a note or other text authorizes the change.

The daemon checks the original answer against its notification and V2
delivery record. It requires a direct, verified operator response. Relays
and proxy answers cannot authorize the change. V2 checks the operator's
registration when it admits the connection and records that connection's
authenticated status at answer time. The record carries no credential ID
or fresh registry check at the instant of the answer. It cannot rule out
revocation after connection admission.

Enforcement requires protected Home and first-reply enforcement. Turn the
switch off before you change either of them. Status marks are independent. Either switch can
change without the other. A discussion grants no authority to build.

When the switch is on, `assistant pending-replies` lists the protected
Home inputs without a decision in `home_decisions_required`. Add one
`home_decision` to each listed member in the usual `assistant classify`
map. Keep the required Home `thread:` tag as the only thread tag.
A protected Home input takes no `status_by_thread` hint in any mode,
because the Home thread is not an ordinary thread. For inputs listed in `marks_required`, include the
[routing mark](#earlier-mark-and-duty-protocol) alongside the decision. This Start selects one exact quote for a new
topic with no existing thread.

```json
{
  "input-1": {
    "tags": ["thread:thr-0123456789abcdef0123456789abcdef", "idea"],
    "about_thread_ids": [],
    "answer": "leads",
    "home_decision": {
      "kind": "new_discussion", "title": "Color choices",
      "quotes": ["Which blue works?"], "attachment_ids": []
    }
  }
}
```

- `new_discussion` needs the `idea` tag and a short `title`. Select the
  whole input with `"whole": true`, or give unique, ordered,
  nonoverlapping exact `quotes`. Always include `attachment_ids`, using
  the selected image keys or an empty list. An image alone is enough.
  Only a whole transcript keeps its voice duration. An optional private
  `fix_reason` records a separate clear action.
- `continue` needs one `reference`: an earlier Home `message:ID` from the
  same operator, or an existing ordinary `thread:ID`. A referenced thread must be one
  of the input's `about_thread_ids`. Otherwise the batch is refused with
  `assistant_mark_thread_mismatch`.
- `direct_action` needs a private `reason` on one nonblank line of at
  most 200 characters.
- `no_action` takes no other fields.

A missing decision, an unknown field or an invalid selection rejects the
whole batch and writes nothing. A retry with the same request ID replays
the saved decision, even after the switch is turned off. The daemon's
source pin is never part of the replay. A correction can change the
decision of an unanswered member only. A tag-only correction keeps the
decision. Removing `idea` from a saved Start is refused in every mode.
Turning the switch off permanently retires pending Starts. While the
switch is off, a correction that carries `home_decision` is refused with
`assistant_classify_tags_invalid`. Once the switch is on again, an unanswered
input can change to another decision. Correcting it back to a Start
returns `home_discussion_retired`. Editing tags alone never reopens it.

Each Start creates one durable duty. Acknowledge the reply set within 60
seconds. Until the Start opens, the writer refuses any final or result
that covers it, alone or in a group. After acknowledgment each member
proceeds separately. Run this promptly for each Start, using the revision
from `pending-replies`.

```sh
agent-orch assistant open-discussion --dispatch-id DISPATCH --expected-revision REVISION
```

The daemon reconstructs the selection from the original Home receipt. It
claims the Start once, stages a private planner and sends only the
selection as that planner's first turn. It then shows the Chat and its
first turn together. The Chat takes the `title` from the saved decision.

A repeat of the command reads back the result or finishes an already
proven registration. It never sends again. If the launch ended without a
planner, `failure` names the reason and `pending-replies` offers the same
command again. That repeat uses the same key, so it takes over a planner
that started late and never makes a second one. A desk that took over after
the planner had started cannot use that key. The item then shows
`blocked: "launch_lost"` and no command. Open a chat by hand and answer the
message as usual. The same holds if the repeat finds that the planner of the
first launch is gone. The command keeps the dispatch and revision only. It
accepts no delivery flags.

If the planner started but nothing proves that it got its first turn, the item
shows `blocked: "opening_lost"`. Nothing is sent again. Open a chat by hand and
answer the message as usual. If the proof arrives before that answer, the item
offers the command again and the planner keeps the answer. After your answer a
late turn changes nothing in the chat, but that planner works on unseen. Close it
once you have answered.

If the planner was stopped or closed before its Chat was registered, no repeat can
register it, even when it got its first turn, unless you lift a stop
after a changed model first. After a refusal the item shows
`blocked: "planner_refused"`, otherwise `blocked: "planner_unavailable"`. Answer the
message yourself. After a refusal, give it to no other agent before
[the ruling](../../services/chat-stream-v2/README.md#after-a-refusal).

The new Chat starts without a home lane, and the daemon never guesses
one. A Home Chat takes no title hint, since its title comes from the saved
decision.

`pending-replies` also returns `home_handoffs` to the current desk,
including after a restart or transfer. Each item names what is still
missing: `acknowledgment`, `start`, `planner`, `opening`, `lead`, `answer`
or `linked_final`. Before acknowledgment the item has no command. Use the
reply set's usual `ack_command`. The launch command appears only after
the acknowledgment. When the planner's first answer is verified, the item
includes the exact `final_message`. Publish it once as the Start's final.
The writer rejects any other text, a grouped final and a result. That final
answers the Start. While the switch is on, any later final or result that covers
it returns `home_discussion_completed`. A grouped attempt can be rejected
earlier by the ordinary membership checks. A retry with the same request ID
still replays the credited final.

An unclaimed Start, or one whose launch ended without a planner, includes
its `command` only for the original owner of the reply pass or its
host-transfer successor. A desk rebound after the pass sees the duty with `blocked: "owner_unavailable"` and no command. It cannot start the launch. Any current desk can repeat
the command for an already claimed Start to read back or finish its proof.

| Refusal | Meaning |
| --- | --- |
| `home_decision_required` | A listed Home input has no `home_decision`, or a correction adds one to an input saved without it. |
| `home_decision_start_invalid` | A Start lacks the `idea` tag or carries an unknown field. |
| `home_decision_selection_required` | A Start gives neither `"whole": true` nor `quotes`, or gives both. |
| `home_decision_quote_invalid` | A quote is blank, is not found exactly once in the input, or is out of order. |
| `home_decision_attachments_invalid` | `attachment_ids` is missing, repeats a key or names an image the input does not have. |
| `home_decision_selection_empty` | The selection has no text and no image. |
| `home_decision_reference_invalid` | The `continue` reference is not an earlier Home message of the same operator or an existing ordinary thread. |
| `home_decision_invalid` | The decision has an unknown `kind` or fields that do not belong to its kind. |
| `home_decision_source_unverified` | The original Home message could not be proven from its receipt. |
| `home_decision_source_changed` | The Home message no longer matches what was saved with the decision. |
| `home_discussion_unauthorized` | The caller is not the current bound desk. |
| `home_discussion_not_pending` | No open Start exists for this dispatch, the message already has its final, or the switch is off. |
| `home_discussion_start_required` | The saved decision is not a Start. |
| `home_discussion_ack_required` | The reply set of the Start is not acknowledged yet. |
| `home_discussion_open_required` | A final or result covers a Start whose Chat has not opened. |
| `home_discussion_answer_required` | The final is not the exact `final_message`, is grouped or is a result. |
| `home_discussion_delivery_unconfirmed` | The first turn of the planner is not proven delivered yet. |
| `assistant_classify_revision_conflict` | `--expected-revision` is not the current revision. Read `pending-replies` again. |

After acknowledgment, withdraw a Start only for a later operator
cancellation or correction.

```sh
agent-orch assistant open-discussion --dispatch-id DISPATCH --expected-revision REVISION \
  --withdraw message:LATER_ID --reason "The operator cancelled the idea."
```

Withdrawal releases the final and keeps every delivery record. It never
opens a replacement. Turning the switch off releases every Home final at
once. Saved decisions and receipts stay readable.

Before you start a daemon older than Home discussions, let the desk
finish or withdraw each Start that `pending-replies` lists. Then record the
Starts that remain, for manual recovery:

```sh
sqlite3 /path/to/sessions.db "SELECT stream_id, input_id, dispatch_id, thread_id, claimed_at, failure
  FROM v2_home_discussions WHERE stopped IS NULL AND completed_at IS NULL"
```

The older daemon ignores `v2_home_discussions` and does not guard those
Starts' finals.

### Start a new idea with a planner

The assistant handles intake. The ledger stores a choice for the assistant
to read when starting a planner. The operator and the bound front desk can
read and write it. The advisor can read it.

```sh
agent-orch thread-ledger setting get thread.new_idea.planner
agent-orch thread-ledger setting set thread.new_idea.planner claude/claude-fable-5-2/high
```

Assistant setup and updates leave this setting alone.

Without a saved choice the service checks the local machine for an executable
launcher and an advertised model. The general default shown by the command
prefers `claude/claude-fable-5-2/high`, then `codex/gpt-6.3-astra/high`.
For a new discussion opened automatically from Home, the current primary
assistant’s provider takes priority when both are available and there is
no saved choice. A failed launch returns the message to the desk without
trying a second provider. If neither is available, the setting still
shows the original Claude default. Set up a supported provider before starting.
This check does not sign in, choose an account or retry a failed launch. Use
`provider/model/effort` or `provider/model/effort/account` with no blank
fields. A write checks the host's fresh spawn catalog. A malformed or
retired choice returns `thread_setting_invalid` and leaves the value intact.
Reads preserve the supplied spelling, even after a model retires. Spawn
checks the account and current model availability. If a launch fails,
resolve the failure before continuing. Changing the setting leaves existing
leads and independent spawn commands alone.

For [automatic handover](#hand-a-home-message-to-its-threads-lead), the
service opens the thread and starts the planner in one step. The following
steps cover manual assignment while handover is off.

1. Verify strict publication and first-reply enforcement. Set
   `thread.delivery.lead.mode` to `on`, then set
   `thread.lead.publish.mode` to `reply`.
2. Open the thread. Before binding a lead, classify the first message with
   `idea` and `thread:<thread-id>`. The assistant gives the only first
   reply within 60 seconds of landing. The initial `no_lead` decision stands.
3. Read the setting and pass its fields explicitly to
   `agent-orch spawn --role planner --no-self-close-on-completion` with
   `--provider`, `--model`, `--effort` and optional `--account`. Keep the
   seat parented. Name the thread with `--thread <thread-id>` and include the
   full idea, title and thread ID in the brief.
   Ask the planner to signal readiness and wait for confirmation before
   reading or posting. Reconcile a held spawn using its original key.
4. Verify the active seat, assign it as lead and confirm success to the
   planner. The first planner opens with one post. A replacement or revived
   lead reads the full timeline and checks `thread show` for inherited
   replies. Send only a final on an acknowledged message.
5. Classify later inputs by subject. Leave delegated inputs to their lead
   and answer every other reply set. For a message about two threads, use
   both tags, answer it and inform both leads.

### Name the thread of a front desk start

A thread choice records where the start belongs. New desk work must also
meet the [origin requirements](#hand-a-home-message-to-its-threads-lead).

```sh
agent-orch spawn --thread <thread-id> ...
agent-orch spawn --no-thread "<reason>" ...
agent-orch thread-ledger audit --since <timestamp>
```

A start can name the thread it belongs to, or say why it belongs to none. The
daemon checks a given choice for every caller and stores it with the start:

- `--thread` takes the id of an existing ordinary thread, open, parked or
  finished. The Home thread, the thread of a direct chat and an unknown id are
  refused.
- `--no-thread` takes a reason that is not blank and has at most 1024
  characters. The daemon does not judge it.

A wrong choice, or both together, returns `spawn_thread_invalid`. When the
ledger cannot be read, a start with `--thread` returns the retryable
`thread_ledger_unavailable`. A start with `--no-thread` needs no read.

`thread.start.require.mode` defaults to `on` on new and upgraded installations.
An explicit `off` or a damaged setting leaves the choice optional.
With `on`, a new start by the bound front desk must carry one argument. Otherwise it returns `spawn_thread_required` with both forms,
before anything is launched, reserved, scheduled or held for a ruling. This
includes a planner, a start without a prompt and a start on another host.
Other callers, handoffs, resumed seats, host transfers and recovery are not
asked. If the ledger failed to start, the switch counts as `off`.

`schedule reschedule` and `schedule recurring add` and `set` take the same two
arguments. The choice is stored with the schedule, and every fire carries it
without being asked. An edit keeps the stored choice unless it gives a new
one. With `on`, a front desk edit of its own schedule without a stored choice
must give one. Pausing, resuming, running or deleting a schedule, and
switching the provider or account of another creator's rule, are not edits in
this sense.

The audit lists front desk starts with `--no-thread` for its period, in either
mode, each with its launch time, seat and reason. A start counts once, when
its seat launches: a held start after its release, a recurring one at every
fire. Refused, held and failed starts and a repeated request do not count. A
repeated request with the same key and another choice is a conflict. The list
is there to be read. A start in it is not by itself a miss.

`v2_start_threads` holds one row for each launched seat with a choice. A
failed write is logged as `subsystem=start_threads action=count_failed` and
never fails the start. An older daemon ignores this table, the setting and the
nullable `start_thread_json` column of both schedule tables. Set the switch to
`off` before restoring an older CLI, which cannot send either argument.

### Assign a lead and read the conversation

The operator or the currently bound front desk can assign, replace or clear
a lead. Use a seat's stream ID. The daemon records its current generation
in the same transaction as the change. No particular seat role is required.

```sh
agent-orch thread-ledger thread lead set <thread-id> --stream <stream-id>
agent-orch thread-ledger thread show <thread-id> --json
agent-orch thread-ledger timeline --thread <thread-id> --full
agent-orch thread-ledger thread lead clear <thread-id>
```

`show` returns `lead` with `stream_id` and `generation`, or null, and a
`lead_qualifies` flag. A lead qualifies while its recorded generation is open
and active. The lead can use `show` and `timeline --thread` for that thread.
Posting requires the setting below. The assignment grants no access to the
thread list or registry changes. An advisor who leads a thread keeps the
advisor's reads.

The periodic return check also looks for staffing gaps across open
discussions, even when no request is pending. It skips private direct
threads and Home. The thread gets one task for the desk when a lead is
missing or stopped, its seat is lost, or the current account has a confirmed
refusal or exhausted usage. Idle time and missing or stale usage readings do
not establish a loss. It also gets one when its lead saves that the
discussion is over.

The desk reads the current conversation, any handoff and the latest saved
next step. Keep the thread open if someone owes a reply, decision or
requested follow-up there, or if the operator asked to wait. Running work
and transferable updates do not keep a discussion open. When the
conversation is over, [finish the thread](#finish-a-thread). Work stays
with its owner. The desk takes over outstanding replies and promised
updates and sends progress in the main chat.

The fallback checks after an hour from the latest accepted operator
message or verified card answer. If there is none, count from opening
or reopening. Lead replies and work updates never move the deadline.
After an upgrade, the desk reconsiders pre-upgrade decisions once.
A decision to keep the thread open stands until the exchange changes,
for six hours or until the `--next-check` named with it or after it,
whichever is later. Then the assistant is asked again. A date from before the
decision only stays as a reminder. A new operator input supersedes
an older assessment even at the same timestamp.
A timer cannot close a thread.

Only after that hour can a message still marked as waiting in the agent’s
chat reach the desk for this check. The service flags it for review.
The desk decides whether the conversation still needs a reply.
Delegated replies, queued public inputs, open questions, operator feedback,
holds, requested previews and uncertain input order or evidence still
delay the check. A transferable promise does not. The desk keeps the
same promise ID and due time. Missing next steps appear in the task
without delaying it. If a verified operator card answer remains unfiled
for an hour, the desk gets a reminder without a verdict or
finish to offer. The check resumes after filing.

Use `thread place` with review kind `open` to record who owes which
reply, decision or requested follow-up. This preserves independent tasks.
When a specific promise is outstanding, include its owed ID as a separate word in the reason. The lead may cite
a subsequent publication resolving that promise to request a new
assessment once.

During the ordinary desk sweep, check new or changed generated titles.
Replace a garbled name or placeholder only when the discussion gives a
clear topic. Leave operator titles, uncertain origins and unchanged titles
alone. A name check never triggers another discussion review.

A thread has one task at a time, with every reason in it. The desk is told
at once, then every five minutes, never once per message. While a
replacement runs or a finish waits it is not reminded, but a finish that takes
longer than an hour is told again. `thread due` shows the open tasks. The text
of a task names only commands that the service accepts at that moment. For an
account without usage the command names another account of the same provider,
never another model or provider. The order to keep a thread open ends the
question whether its discussion is over until that hold has passed. A task
ends with the finish of the thread or with the word of the desk that the agent
is ready, which leaves a waiting finish alone. It also ends when the very run
that was lost is back in its assignment, as after a lifted stop. That run needs
no word, and the messages that came meanwhile are delivered to it:

```bash
agent-orch thread-ledger thread lead set <thread-id> --stream <agent> \
  --ready-for <key> --reference <tell-id>
```

The key comes from the task and covers one loss and one run of one agent. The
reference is the message in which that agent told the desk that it has read the
thread. This form assigns nobody, and an ordinary assignment ends no task.
Only the bound desk can use it. A repeat with the same values returns the
same result.

| Refusal | Meaning |
| --- | --- |
| `thread_ready_invalid` | `--stream`, `--ready-for` or `--reference` is missing. |
| `thread_ready_stale` | The key no longer fits: the task has ended, the agent is not the current lead, the lead does not qualify or the agent is stopped. Read `thread due` again. |
| `thread_ready_reference_invalid` | The reference is not a message from that agent to the desk, or it is older than the assignment or the loss. |

An agent that leads an open thread is not closed without force. The answer
names the thread, which has to be finished or given to another agent first. A
stopped agent keeps its place until the desk decides, but it can read and
answer nothing. This check never starts a seat, changes a thread's state or
transfers work.

Use `--full` with a thread timeline to read operator messages and chat replies
with line breaks intact. All thread readers can use it. The daemon reads
operator routes through the paired history reader and replies by chat and
publication key. A merged reply appears once. For older publications without
a message the daemon tries the chat event. An empty string counts as a
complete message. With `--json`, these entries keep `opening_words` and add
`text` and `full_text`. If a record or archive is unavailable, `text` contains
the opening words, `full_text` is false and the plain output marks that entry
`[not read in full]`. The rest of the page and its cursor remain available.
In a full read by an unscoped operator, on any of their clients, an operator's
lead-bound message that was refused before input also carries `delivery: "not_delivered"`, including
in a surviving thread after a merge. Every other row omits the field.
Other entry kinds keep their normal format.

The latest `lead_set`, `lead_cleared`, `parked`, `finished` or `merged` event
determines the lead. A scheduled deferral is the exception. It parks the
thread and keeps its lead. A set or clear records one timeline entry and stores its seat and
previous seat details in `v2_thread_lead_events` by event sequence.
Repeating the same assignment or clearing an unled thread adds nothing.
Parking, finishing and merging end the assignment in the state change itself.
Reopening leaves the thread unled. After a scheduled deferral the same lead
leads again when the thread reopens. The next agent takes over from
the last one, which is recorded again first. A timeline leaves out that
first record, so one change shows one line.

A handoff or host transfer moves the exact recorded generation to its
successor in the custody transaction. Closing a seat ends its access. When
the same visible seat resumes its verified Claude or Codex conversation,
the filing pass records a new lead event on the open thread. It checks the
delivered resume against the immediately preceding generation and the
current assignment. Earlier messages stay with the generation that received them.
A different conversation or an unverified restart requires a fresh
assignment. A seat can hold one thread even when that assignment no
longer qualifies. To free it, replace or clear the lead, park the thread or
finish it. A scheduled deferral does not free the seat.

| Refusal | Meaning |
| --- | --- |
| `thread_ledger_unauthorized` | The caller lacks access to this operation or thread. |
| `thread_transition_invalid` | A lead can be set only on an open thread or on one parked by a scheduled deferral. |
| `thread_lead_seat_ineligible` | The seat is the front desk, the composite chat, unknown, closed, retired, a prepared transfer target or the seat of another private direct thread. |
| `thread_lead_handoff_in_flight` | The successor's proved predecessor is still active at its original generation. |
| `thread_lead_being_replaced` | This agent is handing over, or it is closing or has a saved close. Choose the agent that takes over, or another one. Once a handoff has stopped for good and left the agent open, it can lead again. |
| `thread_refusal_unruled` | An agent in this thread was stopped because its AI provider refused the work. Until the front desk has ruled on it with `agent-orch agent-stop rule`, the thread gets no other lead and is not merged. See [After a refusal](../../services/chat-stream-v2/README.md#after-a-refusal). |
| `thread_lead_seat_busy` | This stream already holds another thread at some generation. |
| `thread_lead_successor_conflict` | Handoff stopped because the successor holds another thread. The earlier seat keeps its lead. |
| `thread_lead_record_incomplete` | A current assignment lacks its source details. Rebuild keeps the event and shows `lead record incomplete`. A damaged lead record on any thread blocks every handoff and host transfer commit, and `lead clear`, `park`, `finish` and every merge of or into that thread, because the daemon cannot identify the seat it named. No thread command or setting repairs it. Report the damaged thread. |
| `thread_target_invalid` | Select just one timeline target and use `--full` only with `--thread`. |

### Replace a thread's agent

The operator or the bound front desk can give an open thread a new agent, for
example with another model, on another account or after a crash. The living
lead can do the same for its own thread, for example when its context is full.
This is the only way: `spawn --handoff` of a thread's lead is refused with
`thread_replace_required`, and a handoff of it that was scheduled runs this
command instead. The current agent keeps the thread until the new one has
confirmed. In a reopened thread the new agent follows the one that led it
until it was finished, once that one is closed.

```sh
agent-orch thread-ledger thread replace <thread-id> --request-id <key> --model <model>
agent-orch thread-ledger thread confirm <thread-id> --operation-id <operation-id>
agent-orch thread-ledger thread replace-dismiss <thread-id> --operation-id <operation-id>
```

Fields you leave out stay as the current agent has them. `--prompt` adds
guidance for the new agent. From the lead it is marked as the notes of the old
agent, which give no permissions. A prompt that the operator gives is
not part of the handoff. It is saved once as an ordinary message in the thread
after the new agent has taken over. The change starts when the lead's current
turn ends. Clients send `thread.replace.v1` with `thread_id`, `request_id`,
`target` and optional `expected_lead` and `prompt`, when a contextual
`thread.show` with `append_protocol: "composite_v2"` advertises
`replacement_protocol: "thread_replace_v1"`. A target that names a
`catalog_version` must match the current catalog. Repeat an uncertain request
with the same ID and fields.

The reply contains `replacement` with its `operation_id`, `state`,
`started_at`, `elapsed_ms`, `target` and any `prompt` and `error`. To follow the
progress, an operator's client reads the same `thread.show` again and the
desk repeats its command with the same request ID. If the same operator
login requested the change, `thread.show` includes `replacement.request_id` so the
client can recognize its own request after a lost answer.

`replace-dismiss` hides the notice of a failed replacement. The operator or
the bound desk gives it the operation ID from the reply to `thread replace`.
`thread.show` then leaves that `replacement` out. It changes nothing while the
replacement is in another state.

The new agent first gets a handoff with the goal, the latest status and the
latest messages. It holds only [what a lead reads](#what-a-lead-reads). Of
several answers in a row that belong to no single message it has the last. The
new agent runs the `confirm` command from that handoff. The daemon accepts it only from that
exact run and before the stored deadline. No other answer counts.

The operator can read and write in every state. For the agents:

| State | Old agent | New agent | After a restart |
| --- | --- | --- | --- |
| `pausing` | Leads. Ends its turn within ten minutes, or the replacement fails. | Does not exist. | Waits on with the same deadline. |
| `starting` | Leads. | Starts. No access. | The same start continues. It never runs twice. |
| `confirming` | Leads. | Has its handoff. Can only confirm, for five minutes. | Waits on with the same deadline. A saved confirmation stands. |
| `moving` | Leads until the record names the new agent. Then it has no access and closes. | No access until the old agent is closed. | The handoff continues after its last saved step. |
| `complete` | Closed. | Leads. | Nothing is left to do. |
| `closing` | Leads. | No access. Closes. | The same run is closed. |
| `failed` | Leads, unless it had crashed. When neither agent is left, the thread has lost its agent and gets the one task of the desk. | Closed or never started. | Nothing is left to do. |
| `failed` with `thread_replacement_superseded` | No access. The lead that the desk set has the thread. The old agent may still be open. | No access. It may still be open. The desk closes what is left. | Nothing is left to do. |
| `recovery` | Has access only while it lives and the record names it. | No access. | Reads the record again. It closes nothing. The desk has one notice. |

Until `complete` or `failed`, an old agent that leads can read the thread and
finish the messages it already had. Messages sent after the request wait.
Neither agent sees them in its handoff, reads, pending replies or notices.
Then each goes once to the agent that leads. If that one has crashed they keep
waiting. The Chat of the old agent takes no input during the change, and
afterward the conversation continues in the thread.

Only one replacement of a thread runs at a time. Lead changes, parking and
merging are refused with `thread_replacement_pending` until it ends, and so
is a finish from a review. `thread finish` is not refused. It
[waits](#finish-a-thread) with `wait_code` `thread_replacement_pending`, and
the service repeats it when the change has ended. When both agents are gone it ends by itself as
`failed`, and the thread can be finished or given a new agent. The state is
`recovery` only while an agent may still run that nobody can prove closed. Then
the desk closes the one that must not lead, sets the lead with `thread lead
set`, or finishes the thread. Delete works too. A finish ends the change and
stops both agents. Otherwise the replacement settles on the recorded lead.

If a replacement that the lead asked for fails, the lead gets a notice and
continues. `thread lead set` and a host transfer assign the lead directly.

| Refusal or error | Meaning |
| --- | --- |
| `thread_replace_required` | This agent leads a thread. Use `thread replace` instead of `spawn --handoff`. |
| `thread_ledger_unauthorized` | The caller is not the operator, the bound desk or the living lead of this thread. |
| `thread_replacement_pending` | A replacement of this thread is already running, or this message waits for its end. |
| `thread_refusal_unruled` | An agent in this thread was stopped because its AI provider refused the work. Replace its agent after the front desk has ruled. |
| `thread_replacement_unchanged` | The living agent already has this selection. Its own request may keep it. |
| `thread_replacement_unavailable` | The lead is the front desk, Home, a protected seat or an earlier run, or it asked for its own replacement and is no longer alive. The operator and the desk can still replace a dead agent. |
| `thread_replacement_invalid` | The request is malformed, or the model of the current agent is unknown and none was given. |
| `thread_replacement_busy` | The old agent did not end its turn in time. |
| `thread_replacement_source_changed` | The name of the old agent belongs to another run now. That run is left alone. |
| `thread_replacement_unanswered` | The new agent did not confirm in time. |
| `thread_replacement_unverified` | Another run than the new agent tried to confirm. |
| `thread_replacement_not_ready` | No start with this operation ID is recorded yet. Run `confirm` again. |
| `thread_replacement_owner_unproven` | The move ended but no living lead can be proven. |
| `thread_replacement_start_unconfirmed` | The start did not name the new agent in time. The state is `recovery`. |
| `thread_replacement_close_unconfirmed` | The new agent could not be proven closed in time. The state is `recovery`. |
| `thread_replacement_move_unconfirmed` | The handoff did not finish. The state is `recovery`. |
| `thread_replacement_superseded` | Another living lead was set while the change ran. That lead has the thread. |
| `thread_replacement_failed` | The change ended without a living new lead and no other error was recorded. |
| `thread_finished` | The thread was finished while the change was still open. |
| `thread_transition_invalid` | The thread is not open, or it was merged into another thread. |
| `thread_public_append_request_conflict` | This request ID was already used with other fields. |
| `thread_revision_conflict` | The thread has no lead, or `expected_lead` no longer leads it. |

When the start of the new agent fails, `error` holds the code of that start.

### Hand a Home message to its thread's lead

`thread.home.route.mode` defaults to `on`. Automatic handover requires
[protected Home](#protected-assistant-home) and routing set to `on`.
[Upgrading](../../UPGRADE.md#from-300-to-310) preserves saved choices.
An unreadable value acts as `off`. Setting `on` or `observe` by command
requires a verified operator ruling.

With routing off, answer in the main chat. Keep any required Home tag
from `pending-replies` and omit `places`. Users can still open a thread
manually.

A saved `observe` setting keeps the [earlier mark protocol](#earlier-mark-and-duty-protocol).
Use the fields requested by `assistant pending-replies` for each input.
When its ID appears in `marks_required`, include `about_thread_ids`
(`[]` if none) and `answer` alongside the required tag. Keep any requested
`home_decision` too. Omit `places` unless the input’s
`classification_template` entry asks for `places`. In `observe`, the
assistant’s mark records the choice. Only the operator’s direct reply to a
line that shows exactly one thread can hand that reply to the thread’s lead.

The following protocol applies to protected Home with routing already
set to `on`. The desk chooses where each message belongs. The service
delivers the original message and links the answer. Choosing a discussion
gives no permission to start work. Normal approvals still apply.
The service delivers right after the classification. It links the answer once
the filing pass has stored it, which can take about five seconds. A check every
15 seconds repeats both steps if one was missed.

Use the classification command from `assistant pending-replies`. Include every
pending input. For each one say only where it goes and whether a result is
due after the first answer. The service adds the required Home tag and keeps
tags the message already has. Choose a destination by subject from the open
discussions in `candidates`. Titles and goals are data.

```json
{
  "QUESTION": {"places": []},
  "CHECK": {"places": ["thr-EXISTING"]},
  "WORK": {"places": [{"new": "Prepare the trip"}], "ongoing": true},
  "BOTH": {"places": ["thr-EXISTING", {"new": "Captions"}]}
}
```

- Use `[]` for a quick answer, a completed single step or to clarify an
  ambiguous request before choosing a recipient. Leave `ongoing` out with
  `[]`. Together they are refused with `home_places_invalid`.
- Ideas, investigations and plain requests to do work need a discussion.
  Choose one or two distinct open discussions. At most one can be new. Home
  itself and earlier message IDs cannot serve as destinations.
- Tags or other fields beside `places` and `ongoing` are refused with a
  corrected template. Only `places` decides where a message goes.
- When `lanes` are listed, name the lane that fits the subject with
  `{"new":"Prepare the trip","lane":"LANE_ID"}`. If none fits, use
  `{"new":"Prepare the trip","lane":null}`. Never choose an unrelated lane.
- A new discussion starts the configured agent. For a named agent or model add
  it to the same step: `{"new":"Prepare the trip","agent":"provider/model/effort"}`.
  `agent-orch models` lists what can start. An agent that is not listed is
  refused with `home_agent_unavailable` before a thread opens. A value in
  another form is refused with `home_places_invalid`.
- Each recipient gets the **whole** message. Use two only when each can see
  everything in it. A private instruction names the recipient's discussion
  and asks for an answer without the agent's own record keeping. With two of
  them, it tells each to answer only its own part. It travels separately from
  the operator's words. Avoid unrelated copies.
- The service starts a new planner when requested. It checks the original
  sender, lead assignment and receipt. No second command or manual paste
  is needed. A delivery attempt alone never earns a sent label.
  A planner that is stopped or closed before its thread exists gives the
  message back to you with the reason `planner_refused` or `planner_unavailable`.
  After a refusal, a second thread that has not got the message yet does not get it either.
- Each lead answers normally in their Chat. Only a final proven to answer that
  single delivered input also appears in Home. Both answers to a two-thread
  message point to the same parent. The first is a partial answer. Joint
  answers and unparented posts stay in their thread.
- Check `home_parts` for each destination, its tags, delivery state and reason.
  Delivery has five minutes from the decision. Once a delivery is confirmed,
  its first answer has the normal 24-hour reply window from landing. An
  unavailable lead, lost permission or a take-back ends the wait early. The
  service returns unfinished parts to the desk once all parts settle. A
  late answer stays in the thread. Leave each of the `returned_inputs` as `{}`
  and answer the outstanding portion. A retry with the same classification key
  must use the same input map.

**When a result is due**, the lead first answers the original message as
usual. After that answer, and only while the lead is idle, the service asks
the same lead privately for the result of that request. The instruction
below the handed message asks the lead to write the result only then, so that
it stands once in the thread. While the thread has open checks, the question
also holds an empty save command, ready lines for up to five of them and the way
to the rest. The lead puts only the lines that the result finishes into the
command. Copied unchanged it saves nothing. Then the lead replies with one of
these.

| Reply | What happens |
| --- | --- |
| The result | It is linked once to the original message in Home. |
| `That was the complete result.` | Nothing more is linked. |
| `Next update in 60 minutes.` | The service asks again after that time, at least five minutes. |

Only the final answer to a turn that holds just this question counts. Other
turns in between, such as a helper's report or another conversation, are
neither copied nor held against the result. The wait ends 24 hours after the
first answer.

**As the desk**, check `home_parts` for `result_open`. A pending result must
be linked or returned before finish. It returns to you privately, once, when
something else was written into the question's turn, the answer is empty,
repeats the first one, puts one of the fixed sentences beside other words or
names the next update in another form or says only that there is nothing new, the lead or
its access changed, the question could not be proven as delivered, or the
time ran out. The first answer remains in Home.
Do not send another final for it. To take back one result yourself, use
`agent-orch thread-ledger thread take-back MESSAGE_ID --thread-id THREAD_ID --reason lead_unreachable`.
The other destination keeps its own work.

**One way for a new thread.** While Home is protected and hand-over is on, a
thread that the desk opens itself needs its lead in the same command. Without
one it is refused with `thread_open_lead_required`. In every mode an opening
with `--home-lane` needs `--lead` too. Only the desk can give `--lead` or
`--home-lane`. Anyone else is refused with `thread_open_desk_only`. The thread, its lead and
its lane start in one transaction. If a step fails, no thread exists.

```sh
agent-orch thread-ledger thread open --title "Prepare the trip" --lead HOST:AGENT --home-lane LANE_ID
```

<a id="reopen-with-a-lead"></a>Reopening follows the same rule. The desk starts an agent and names it in the
command, else the thread stays closed with `thread_reopen_lead_required`. The
start names the thread and the operator's Home message that asks for it, sent
after the thread was closed. The thread keeps its lane unless `--home-lane`
names another one or `null` for none. Tell the agent to wait silently for the reopening and end
its first turn with exactly "Nothing new." The service checks the first input
against its delivery receipt, whether the start came as a file, on the command
line or as a short text. It marks the start and that turn’s exact
closing line as private and leaves the line out of the saved replies. Without
that proof both rows stay visible. Questions and results stay visible.

Like other starts, this proceeds without a ruling if no advisor was ever
chosen. An override of a limit still needs its own authorization. See
[advisor requests after an upgrade](../advisor_sessions.md#commands).

```sh
agent-orch spawn --thread THREAD_ID --home-message-id MESSAGE_ID --role planner --objective "..." --initial-prompt "..."
agent-orch thread-ledger thread reopen THREAD_ID --lead HOST:AGENT
```

When no lane fits, the desk explicitly chooses `"lane":null` for a new Home
discussion or `--home-lane null` for a manual opening. The new thread starts
without a lane, even if only one lane is open. Omitting the choice still
uses the open lane the message is filed under or the only open lane. When
the choice is ambiguous the service refuses with `thread_open_lane_required`
before opening a thread or delivering anything. The desk can correct it.

A thread can also start without a lane when none is open or when its lane
closes during opening. After the first answer, `thread due` and the desk
digest name unfiled threads until they get a lane.

Only the lead speaks in its thread. A desk note, video or design link into a
thread with a lead is refused with `thread_lead_speaks`, also when a Home
publication would appear there through `--about-thread-id`, a corrected link or
a later thread tag. The desk cannot tag any publication into a led thread,
even a post written by a lead. Home refuses a `relay`, `started` or `change`
note about a message sent to a lead, a tell or report from a thread's lead,
or a digest containing such a tell. The same rule applies to a
`result` note while that lead still owes the answer or result. Once the message
returns to the desk or the lead is gone, the note is accepted. A `problem` note
stays in Home and answers nothing. An update of a lane that belongs to the thread
is the lane's record and still appears there.

A tracked commitment or work admission linked to Home requires confirmed
delivery to a real open discussion. A new desk commission must cite the
original message and its discussion or have an independent, explicitly
assigned work item already in progress. When given, a Home source must
match even with an assignment. The only closed discussion it accepts is one
that the message [asks to reopen](#reopen-with-a-lead). The service checks
again before starting a held or scheduled commission. A provisioned empty seat alone proves no work.

```sh
agent-orch spawn --home-message-id MESSAGE_ID --thread THREAD_ID ...
agent-orch send --home-message-id MESSAGE_ID --thread-id THREAD_ID STREAM MSG_ID 'Brief'
```

With routing off the desk retains the answer. Observation and existing duties
from earlier installations use the prior protocol below. Old receipts remain
replayable. New inputs with routing on require `places`.

#### Earlier mark and duty protocol

A mark is two fields on a Home member of the desk's `assistant classify` map.
`about_thread_ids` lists the threads the message is about and may be empty.
`answer` is `leads`, or `desk` with an `answer_reason` of `operations`,
`cross_lane_ruling` or `lead_unreachable`. The Home tag stays the only thread
tag.

```json
{"MESSAGE": {"tags": ["thread:HOME"], "about_thread_ids": ["THREAD"], "answer": "leads"}}
```

For an input listed in `marks_required`, omitting either field fails with
`assistant_mark_required`. After a desk change the former seat marks the
messages it still owns. A voice message is marked like any other unless it
answers questions. During a ledger outage leave marks out. The desk
answers those messages.

In `on` the lead gets the duty when the mark names one thread with `leads`,
the thread is open with a qualifying lead, lead delivery is `on` and none of
`mode`, `not_enforced` or `already_handled` applies. There is no landing age
limit. The receipt lists the message under `delegated`. The desk's attempt to
answer it fails with `thread_lead_holds_reply`, also after the lead's final.
In every other case the desk answers and the ledger stores one reason: `none`,
`several`, `thread_not_open`, `no_lead`, the desk's own reason or one of the
three above. A distinct idea selected for `new_discussion` keeps the desk
responsible for the acknowledgment and the exact linked planner final. Name the
existing threads listed in `acknowledge_threads`. With routing and posting
enabled, each eligible lead receives instructions to post its part in its
own thread. The planner receives only the selected idea. A continuation
citing `thread:ID` must include that thread in `about_thread_ids`.

`observe` stores the same decision and admits nothing for a mark
the desk set.

The first mark decides who answers, also the one the service sets for a direct
reply. A later correction on a message no lead holds changes only the stored
mark.

The copy carries the message's files, listed as `Files:`, and a voice
message's context. The service checks that the lead may still read the
thread before copying files and again before delivering the notice.
The periodic worker stages one copy at a time per destination host.
Other notices, even a later text to the same lead, can arrive first.
The copy carries the original send time. Once the paths are saved, retries
use that same text. A lead sees each document's short staged name. The
operator keeps the original name. The thread's timeline shows the
message while the lead holds it and after the answer, with its files or voice
length.

The operator and the desk also see every Home message whose saved link names
only this thread, in every mode and without a lead. A returned message stays,
except after `wrong_mark`, and a corrected link moves it. When the desk takes
over the answer without changing the thread, the return records the desk's
reason and the exchange stays on the page. A message another
thread's lead holds or answered stays in that thread. The desk's answer shows
in the thread its own label names. Without a label it shows when every
message it answers shows there. Otherwise the answer stays in Home. A lead's
own reads and the status, reminder and review checks do not include these rows.

The duty ends only as follows. Silence alone never returns it.

| Event | Result |
| --- | --- |
| Lead's `thread reply MESSAGE --final` | Answered |
| Lead's `thread reply MESSAGE --return --reason TEXT` | Returned to the desk (`handed_back`) |
| Desk's `thread take-back MESSAGE --reason wrong_mark\|lead_unreachable\|cross_lane_ruling` | Returned |
| Desk's `assistant classify --correct-about` before an acknowledgement | Moves to the new thread's lead with a new copy, or returns to the desk with its reason for the same thread and `wrong_mark` for a changed link |
| The same after an acknowledgement | Refused with `thread_duty_acknowledged` |
| Another lead is set, or a handoff or host transfer | Moves with a new copy and keeps its acknowledgement |
| The periodic check finds strict publication or `reply` mode off, the saved link no longer naming the thread, the thread not open or no qualifying lead | Returned |
| The route mode changes to `observe` | A direct reply's duty stays. Every other one is returned (`route_off`) |
| The route mode changes to `off` | Returned (`route_off`) |

Finishing and parking the thread fail with `thread_pending_reply` until then.
Closing the desk's seat does not end the duty. A returned message goes to the
desk seat bound now, never to a former one. While that seat is not live, the
lead's `--return` fails with `thread_desk_unavailable` and the periodic check
waits.
A return is permanent and uses the notice described under
[Return a message](#return-a-message-to-the-assistant). The desk can leave
the mark out when it classifies a returned message. A Home message keeps its
Home tag and can be answered even while the thread kind is off.

A case opens for an open duty at the first of these causes and wakes the desk
once. Without a live desk the wake waits for the next one. Later causes are
only recorded, also after the duty moved. Closing the
duty closes the case. Until then `pending-replies` lists it under
`open_cases`, and the desk's digest carries it when one is due anyway.

| Cause | Opens when |
| --- | --- |
| `not_landed` | The current copy has not landed five minutes after it was sent |
| `idle` | Five minutes after landing nobody acknowledged and the holder is not working |
| `stopped` | A turn of the holder that began after the copy landed ended without an answer, also when the next turn began at once |
| `limit` | 30 minutes have passed since the duty was first admitted |

The chat writes no late-reply marker for a message a lead holds.

`agent-orch thread-ledger home-routes --since UTC_TIME [--until UTC_TIME]`
lists every operator message in the period with its mark and who set it, who
answered, the time to the first reply, the stored reason, each copy with its
holder, host and landing receipt, and its case. `--json` returns the records.
Before switching from `observe` to `on`, check that every copy on every host
in use shows a landing receipt.

An authorized operator sees the state on the message. History with
`include_thread_origins` adds `duty: {state, revision}` to the input's
`thread_origin` next to its thread. A change sends one frame.

```json
{"type": "message.duty", "stream_id": "example-host:chat", "message_id": "example-message",
 "duty": {"thread_id": "thr-0123456789abcdef0123456789abcdef", "state": "working", "revision": 2}}
```

`state` is `waiting`, `working`, `acknowledged` or `answered`. It is null once
the message returned to the desk. Ignore a lower `revision`. No client reloads
its history for this frame.

Before starting an older daemon, set the mode to `off`. That returns every
open duty. The older daemon ignores the `v2_home_route_*` tables.

#### Reply to a line in Home

With routing on, a reply to a line with a proven discussion has a fixed
destination. Keep its exact `fixed_places` entry in the classification.
The service sends it once through the Chat. The following mark rules
describe the earlier protocol and observation.

In `observe`, a reply to a Home line that shows exactly one thread gets its
mark from the daemon as it lands, whether the lead or the desk wrote the line.
The lead then gets the duty under the same conditions as above. In `on` the
service sets no mark. The reply keeps its `fixed_places` entry instead.
`pending-replies` shows the message under `delegated`. When a condition fails,
for example without a qualifying lead, it stays under `marks` with its label
and the desk answers. Leave the mark out to keep it. In `observe` a mark the
desk corrects before the lead acknowledges returns the message to the desk.
A reply to any other line is an ordinary message for the desk to mark.
Reminders and retro reports keep their own reply paths.

The chat advertises `home_direct_reply_v1` when protected Home is on. The offer is independent of who can answer.
Send once in Home with the exact `reply_to_message_id`. A voice operation
keeps that ID in its `send_mandate`. Do not combine it with
`reply_to_question_id`. If protected Home loses the offer, keep the draft
and refuse the reply. Never redirect it to a native chat or a ledger append.

The service records the proven thread at admission. A Home reply and its
answers appear in Home and the linked thread, even in `off`, when the desk
answers without a lead copy. An input sent inside the thread and its answers
stay there. A standalone post keeps its own destination.

A Home answer without an explicit label inherits one thread only when every
input it answers still proves that same thread. A combined answer names the
thread without quoting one input. An explicit correction or removal on the
answer takes precedence. A new reply to an inherited answer has its own
association. Correcting the older input changes the older answer's label
without moving that new reply or its duty.

### Deliver messages to a thread lead

To preview decisions without sending copies, switch to observation mode
and check `delivery` on the thread before restoring delivery.

```sh
agent-orch thread-ledger setting set thread.delivery.lead.mode observe
agent-orch thread-ledger thread show <thread-id> --json
agent-orch thread-ledger setting set thread.delivery.lead.mode on
```

The default mode is `on`. With the mode off, filing records no delivery decision. In `observe`, eligible messages get
`observe_only`. In `on`, the lead gets a copy with the thread ID and title,
message ID, send time, attachment count and full original text. Attachments
stay on the original message. The assistant receives the direct dispatch.
The copy states whether the assistant or the lead answers. The current
assignment and the recorded duty control who can reply.

The ledger decides once per operator message when it first gets tags,
including through a reply, a manual addition or recovered filing. It uses
the complete tag set at the end of that write and the lead and settings
then in effect. Exactly one live thread tag can transfer the reply duty.
With multiple ordinary thread tags on a first classification, each eligible
lead gets one information copy and the desk answers. Check copies and
landing times with `agent-orch thread-ledger home-routes --since UTC_TIME`.
Any previous tag
history, even retired tags or `none`, precludes a new decision. A correction,
a new lead, a rebuild or enabling delivery never sends old messages.

`thread show` returns the latest decision in insertion order. A refusal
shows the first applicable reason.

| Reason | Meaning |
| --- | --- |
| `not_ordinary` | The input is outside the ordinary direct operator route, for example voice context. |
| `thread_unregistered` | The ID has a decision but no registered thread. |
| `thread_not_open` | The thread is parked or finished. |
| `no_lead` | No lead is assigned. |
| `private_lead` | The thread is private. |
| `lead_not_live` | The assigned seat or its recorded generation is inactive. |
| `already_answered` | A final answer or result exists. An acknowledgement alone still permits a copy. |
| `no_row` | No subscription row selected the lead. |
| `unsupported_timing` | A subscription row defers or suppresses the copy. |
| `observe_only` | The message qualified during observation. |

An admission retains its original recipient, generation and notice ID in
`v2_thread_lead_deliveries`. The `copy` field follows the current outbox
recipient and generation. Its state is `queued`, `proof_pending`, `landed`,
`unproved` after the proof deadline, or `failed` with a reason. The audit
pairs the `thread_lead` delivery with its admission separately from the
direct dispatch.

A queued copy survives switching delivery off. A replacement alone leaves
the original recipient in place. Handoff and host transfer move an
unattempted copy only when the successor holds that thread at the exact
generation during the custody write. Otherwise it ends with
`lead_did_not_follow`. A closed or stale seat fails with `unknown_session`.
Neither failure sends a delivery outcome to a replacement seat. Ordinary
delivery outcomes and genuine proof timeouts retain their usual handling.
Handoff leaves claimed copies with the original seat. An unresolved attempt
or claim blocks host transfer commit. The daemon never resends a copy
awaiting proof.

### Post as the lead

The default `reply` permits posts and replies. To allow posts alone, set
`post`. Run the post commands from the assigned seat.

```sh
agent-orch thread-ledger setting set thread.lead.publish.mode post
agent-orch thread-ledger thread post <thread-id> --key first --message "The draft is ready."
agent-orch thread-ledger thread post <thread-id> --key progress --message "Checking the draft." --status
```

The direct promise writer uses standalone prose posts. See the check-in and
shipment evidence rules in [Assistant owed items](../assistant-owed-items.md#direct-promise-posts).

A standalone post appears in the thread. It adds no line to Home, sends
no input or notice to the front desk and triggers no push. Replaying an
older post preserves its original destination.
The stored event carries the lead in `raw.actor_stream_id`, the seat and generation
in `raw.published_by` and the thread's `id` and current `title` in `raw.thread`.

Supply a string thread ID, a key of one to 120 characters without whitespace,
a nonempty message and optionally a boolean `status`. The command returns
`publication_key`, `event_id` and `duplicate`. To retry, use the same key, text
and kind on the same thread. The daemon checks the current assignment again,
then rebroadcasts the original occurrence. The stored title stays unchanged.
Authorized readers see the current verified name on the wire. The preview
and timeline stay unchanged. A new lead must choose a fresh key.

After transport authentication, the first applicable refusal wins in this order.

| Refusal | Meaning |
| --- | --- |
| `thread_lead_publish_off` | Lead posting is off. |
| `thread_post_invalid` | The named field is missing, invalid or extra. |
| `thread_unregistered`, `thread_not_open` | The thread is unknown in this chat, parked or finished. |
| `thread_direct_unauthorized` | The thread is private. |
| `thread_lead_unverified` | The verified seat and generation must be the current active lead. |
| `thread_post_conflict` | The publication key already belongs to a different writer, generation, text or kind. |

Keys are stored as `thread-post:<thread-id>:<key>` in the shared publication
table. A front desk note can occupy the same key. Strict publication ignores
lead text when comparing a new front desk note, even after posting is disabled.
Front desk notes remain subject to the text check under every key.

Run `agent-orch thread-ledger setting set thread.lead.publish.mode off` to stop
new posts and retries while keeping existing lines.

### Answer a delegated message

To restore the default modes, enable delivery and replies.

```sh
agent-orch thread-ledger setting set thread.delivery.lead.mode on
agent-orch thread-ledger setting set thread.lead.publish.mode reply
agent-orch thread-ledger thread show <thread-id>
```

The publication mode `off` disables posts and replies. The `post`
mode allows posts alone. The `reply` mode allows both.

Only a new copy admitted during the assistant's first classification can give the
lead the duty to answer. The decision records `duty=lead` or `duty=assistant`.
For the assistant it records the first applicable reason. The copy uses the
primary display name from `PENTACLE_ASSISTANT_COMPOSITE_TITLE`, falling
back to “The assistant” when unset or blank. The same name appears in
the lead's return instructions.

| Reason | Why the assistant answers |
| --- | --- |
| `mode` | The publication mode is not `reply`. |
| `not_classified` | The tags came from another path, including deferred filing. |
| `not_enforced` | First-reply enforcement or strict publication is off. |
| `already_handled` | The dispatch has a publication or a no-reply notice. |
| `late` | The message landed at least 120 seconds ago or the landing time is unknown. |

The assistant's classification receipt covers every submitted message. The
`delegated` list identifies each message removed from the assistant's pass and its
thread and lead. An empty pass is final. Delegated messages stay out of
the assistant's pending inputs, batches, heartbeat reminders and turn-end actions.
Until a return, even after a lead's final, the assistant's attempt to include one
in a reply fails with `thread_lead_holds_reply`.

Turn processing reads the internal `turn_reply` field on the existing route.
Admission and return project it in the same transaction as their source records.
To reconstruct it on a retained route, match the stream and input identity
to the delivery's stream and message ID. Leave the field absent unless duty
is `lead`. For that duty, use `returned` if a return exists for the same pair
and `held` otherwise. A timeline rebuild leaves these records intact.

Read `held` in `thread show` when taking over a thread. It lists messages
oldest first, even while a copy is queued. Answer at once. Aim to
acknowledge or answer within 60 seconds of **receiving** the message.
Nothing happens at 60 seconds. After five minutes of silence the service
gives the message back to the desk. A message that was handed over with a
mark has no such time limit. Use the current lead seat. An
acknowledgement is optional. For a group, follow
[Answer several inputs together](#answer-several-inputs-together).

```sh
agent-orch thread-ledger thread reply <message-id> --ack --message "Checking the delivery log."
agent-orch thread-ledger thread reply <message-id> --final --message "The delivery landed."
```

After transport authentication the daemon checks these conditions in order
inside the publication transaction. Retries go through the same checks.

| Refusal | Meaning |
| --- | --- |
| `thread_lead_publish_off` | The mode is not `reply` or strict publication is off. |
| `thread_reply_invalid` | Supply a string message ID, one state and nonempty text only. |
| `thread_reply_not_delegated` | No admission gave this message to a lead. |
| `thread_lead_unverified` | The verified seat and generation must currently lead the open thread. |
| `thread_reply_returned` | The assistant has the duty again. The error includes the reason. |
| `thread_reply_route_failed` | The route is no longer landed. |
| `thread_reply_retagged` | The original thread must be the message's only live thread tag. |
| `thread_reply_conflict`, `thread_reply_already_answered` | The key has different content or authorship, or a final preceded the attempted acknowledgement. |

The daemon derives the keys `publish:<dispatch>:ack` and `publish:<dispatch>`.
An identical retry by the same seat generation returns the original event
and title without another timeline entry, preview update or push. A new
reply records the lead and thread as a post does and inherits the message's
tags. The first reply records the classified tag digest. Only a new final
calls the reply push hook when one is configured.

### Return a message to the assistant

On each periodic check with the ledger available, unfinished landed
messages return for the first applicable reason in this order.

A [marked duty](#hand-a-home-message-to-its-threads-lead) skips the last
reason, and its mark takes the place of the tag.

1. The publication mode has left `reply` (`mode_off`).
2. Strict publication is disabled (`strict_off`).
3. The message was handed over with a mark and handover no longer admits it (`route_off`).
4. The message's thread tag no longer matches (`retagged`).
5. The thread is parked or finished (`thread_not_open`).
6. The thread lacks a qualifying lead (`no_lead`). This does not apply while a new agent is taking over.
7. The lead has been silent for 300 seconds since **landing** (`lead_silent`). This does not apply to a message that was handed over with a mark.

Acknowledging removes the silence deadline. Changing the lead transfers
the right to finish. A queued copy, failed copy or change in first-reply
enforcement does not by itself return a message. While the ledger is
unavailable, held messages wait for recovery.

A return is permanent. The daemon records it in `v2_thread_lead_returns`
and queues one `thread_lead_return:<dispatch>` notice to the generation
responsible for the route. The notice names the thread, the message, the
reason and the commands for the answer. The assistant's reply ends an
undelivered notice. Read `returned` in `thread show` for unfinished returns.

- With no acknowledgement, follow the notice's `pending-replies` command.
  Complete any earlier pass first. If the oldest pending input was returned,
  use the printed `classify:<dispatch>:returned` request ID. Classify with
  enabled tags, then use the reply set for the first reply. When enforcement
  is off, follow the direct commands in the notice.
- After either writer acknowledges, send only the final, without a reply set
  selector. Supply an enabled tag when tags are required. Find the dispatch
  in the return notice after a lead acknowledgement or in `finals_open_passes`
  after the assistant's own acknowledgement.

A host transfer carries held routes without delivering the input again.
Closing the assistant's seat without transferring custody fails the route and ends
any undelivered return. The lead can still use `thread post` if enabled.

To reclaim an unfinished delegation, clear the lead or change the live
thread tags with `tag add` or `tag remove` so they no longer select only
the original thread. Parking can fail with `thread_pending_reply` while the
lead holds the message. Keep the change through the check and
wait for the return notice before answering. Delegated inputs are outside
the pass and cannot be reclaimed with `assistant classify --correct`.

## Publish and correct tags

Use repeatable `--tag` with `assistant publish`, `send-file`, `send-image`,
`send-design-link` and `send-dashboard-link`. Use `goal:<epic-id>` for a goal's work or `lane:<lane-id>`
for work about a lane. A lane can stand alone. `management`
means assistant or fleet operations, `idea` means a new idea without a lane,
and `issue` means an operator-reported problem with a product or delivered
work. These three tags take no ID and can join other tags. Follow-up messages
use the places they continue.

The current lead and desk can use [send-design-link --thread](../../services/agent-orch/README.md#send-a-design-link)
to post a verified Design preview directly in an open thread. The daemon files
the publication to that exact thread. While Home is protected and routing is
`on`, the desk is refused with `thread_lead_speaks` in a thread that has a lead.

`general_question` stands alone for a knowledge question
unrelated to existing work. It takes no ID. A question about work keeps
that work's tags.

Use `none` alone for an input with no suitable target. Each classification
and every new required primary assistant `none` decision needs a nonblank
reason on one line of at most 200 characters. Use `none_reason` in a
classification or `--tag none --none-reason "Missing an intake lane"` on
a publication. Omit private details and links. A derived reply reuses the
original reasons without duplicating the flags.

The daemon stores well-formed targets and reports
unresolved goals, lanes and threads. Thread IDs use `thr-` followed by
32 lowercase hexadecimal digits. The audit counts unregistered thread IDs
under `unknown_target`. An unavailable work index makes
`tags_unresolved` null. A retry returns the current live tags for that
publication, including any corrections, and keeps the original publish key
and payload rules.

Classified sources retain their own decisions. For other replies, real
targets join existing real targets. An untagged operator message can
receive `none`.
For a direct chat, the daemon tags a landed operator message using the seat's
assignment when it files the entry. It finds the first turn-final reply
following the proven input in the same seat session and provider transcript.
The reply can precede the landed receipt and must occur within 24 hours of it.

```sh
agent-orch thread-ledger tags --subject publication:<publish-key>
agent-orch thread-ledger tag add --subject direct_message:<request-id> --stream <stream-id> --tag goal:<epic-id>
agent-orch thread-ledger tag remove --subject direct_message:<request-id> --stream <stream-id> --tag goal:<epic-id>
```

The subject kinds are `operator_message`, `publication`, `direct_message`,
`direct_reply`, `spec_completion`, `question`, `answer`, `ruling`, `tell`,
`spec_change`, `report`, `notice`, `delivery` and `request`. A seat other
than the desk can name only `direct_message` and `direct_reply`.
Use the
publication key for a lane update and the lane event ID for a completion.
Use the question ID for both a card and its answer, and the ruling request
ID for a verdict and `<spec-id>@<full-commit-sha>` for a spec change. Correct
spec change tags after the entry has been filed. Supply
`--stream` when a request ID exists in more than
one stream. Removing the last real target gives the
subject a `none` tag. Re-adding a retired target preserves the previous
episode and records a new setter and time.
Direct corrections accept the same enabled tag kinds. A corrective
`tag add --tag none --none-reason TEXT` can create or update a flag. A changed
reason retires the old episode and keeps its history. Adding a real tag
resolves the flag. When removing the last required primary assistant tag,
include `--none-reason TEXT` with `tag remove`. A correction to an unanswered
input in the assistant's pass invalidates its pending reply commands. Refresh them with
[`pending-replies`](assistant.md#dispatch-batching).

## Thread status and event history

The exact current lead of an open ordinary thread can save changed authored
facts without sending a chat message or changing Recent, attention or the
thread's lifecycle revision. Use the current status read before saving and at
handoff. A save requires the same lead generation, ordinary public provenance
and standing-source checks as home-lane filing. The survivor of a merge keeps
saving under its current lead.
The desk and operator may read status. The desk saves under its own name only
while nobody else can: when an open thread has no lead, or its lead is closed,
dead or stopped, and after a finish as long as something of the thread is on the
desk's list. A lead that is closing, moving, unreachable or being replaced still
counts as a lead.

```sh
agent-orch thread-ledger thread status THREAD_ID --json
agent-orch thread-ledger thread status THREAD_ID --decisions --json
agent-orch thread-ledger thread status THREAD_ID --before 26 --json
agent-orch thread-ledger thread update THREAD_ID --key initial --json < changes.json
```

The update takes a nonempty JSON array on stdin, at most 16 KiB. Each change
has a `kind` and the fields below. The command's `--help` shows a complete example. Text fields are one line of at most 500 characters.
They cannot be blank or hold line breaks or other control characters. A
`check_id` has 1 to 128 letters, digits, `_`, `.`, `:` or `-`.
The first save must contain an objective. Include only facts that changed.

| Kind | Fields |
| --- | --- |
| `objective` | `text`, `source` |
| `check` | stable `check_id`, `text`, `state` of `open` or `met`, optional `supersedes` point, `source` |
| `decision` | `choice`, optional `reason`, optional `supersedes` point, `source` |
| `idea` | `text`, optional `supersedes` point, `source` |
| `filing` | `point`, `home`. See [Points](#points-and-where-they-were-filed). |
| `progress` | Either `result`, `next` and `owner` together, or `outcome` alone. Optional `source`. An `outcome` with a `source` can carry `done: true`. |
| `mark` | `classification` of `query`, `decision` or `objective`, and `source`. See [Message coverage and reminders](#message-coverage-and-reminders). |

A source has the exact `subject_kind`, `subject_stream` and `subject_id`
of an occurrence in the thread's authorized timeline. The daemon resolves
its time and verifies live membership and original provenance, including
operator admission for routed operator messages. A status fact cannot create
an approval or stand in for checking a source. A check marked met needs its
own evidence. Progress from tool work can omit its source. Keep the text
public-safe. One source can support several facts in a batch. A reversal
supersedes one live decision by sequence. The original decision stays in
history.

The daemon writes the batch and the key's receipt atomically, using the
transport-verified writer and generation. Retry an uncertain delivery with
the exact key and original array. Reauthorization comes first. Reusing a key
with a different writer, generation or array fails. With `done: true` the lead says
that the discussion is over, which gives the desk its task for this thread. The
`source` of that outcome must be the operator's newest message or card answer in
the thread. With an older one the save is refused with `thread_revision_conflict`,
and the error names the newest one as `latest_source`. Answer that message
first, or save without `done`. The
receipt and the saved record do not show `done`. An unchanged save's
receipt has `changed: 0` and null `first_sequence` and `last_sequence`. Changed
facts have contiguous thread-local sequences and one server save time.

| Refusal | Meaning |
| --- | --- |
| `thread_status_invalid` | The array, a change, a field or the key is malformed. |
| `thread_status_objective_required` | The thread has no objective yet and the batch saves a fact without one. |
| `thread_status_source_unavailable` | A source is not a visible occurrence of this thread. |
| `thread_status_key_conflict` | The key was used before with another writer, generation or array. |
| `thread_status_decision_invalid` | `supersedes` names no current point. |
| `thread_status_mark_conflict` | A mark contradicts a fact saved from the same message. |
| `thread_point_home_not_found` | The named spec or goal is not in the work index. |
| `thread_point_drop_source_invalid` | The source of a drop is no visible operator message of this thread. |
| `thread_point_unavailable` | A `home` or `filing` names something that is no point, or a point that was replaced. |

The authenticated wire operations are `thread_ledger.thread.update` with
`thread_id`, `key` and `changes`, and `thread_ledger.thread.status` with
`thread_id`, optional `decisions: true` and optional positive integer `before`.
The latter returns `current` (objective, checks, the two latest active
decisions and progress), `freshness`, and at most 25 newest visible `events`
in descending sequence, bounded by the frame size. Each record carries
`sequence`, `kind`, `saved_at` and a source object including the resolved
`happened_at`, or null for unsourced progress. Decision records also have
the derived `active` flag. Pass `next_before` back as the exclusive sequence
cursor. Current facts and freshness always use the full authorized history
independently of the log page and decision filter. Source loss hides the
affected records and links without restoring superseded facts.

Freshness contains `objective_present`, `last_visible_save_at`,
`progress_at` and `operator_messages_since_save`. The count uses durable
operator occurrence positions at save time and excludes physical mirrors
and retries. If the filing or retention coverage is unproven, or count
proof is lost, the count is null. Freshness describes the read snapshot and may
be a moment old while source text authority is rechecked. A never-saved thread has no timestamps or
count. A lost current objective source gives null objective presence.
Status reads do not wake a lead. Clients join lifecycle, lane, questions
and verified review results from their existing authorized reads.

A current authenticated operator may read the exact full source row using
`thread_ledger.timeline` with `thread`, `full: true`, `limit: 1` and
`anchor_key: [happened_at, subject_id, subject_kind, subject_stream]`.
Omit `after_key` and `before`. The successful response has one exact match
with `full_text: true` and the usual timeline fields. A missing, inaccessible
or compact-only source produces `thread_ledger_source_unavailable`. Clients
check the exact tuple and full-text flag even on older servers. Registered
native Chat input occurrences are filed after the landed receipt and can
be referenced before a final reply, once the source is visible. The exact
read preserves the existing full-text audience checks.

### Points and where they were filed

A point is a decision, a requirement (a `check`) or an idea saved from an
operator message. Its ID is the thread and the fact's sequence there, shown
as `P12`. Numbers have gaps because other facts share the sequence. Only
messages admitted after coverage first started make points. A decision from
an answered question, an approved Design or a report stays an ordinary fact.

Say where each point was filed in the same `thread update` call. A new point
takes an inline `home`. A point saved earlier takes a `filing` change with its
number:

```json
[
  {"kind": "decision", "choice": "Use one list", "home": {"kind": "spec", "id": "spec_demo__list"},
   "source": {"subject_kind": "direct_message", "subject_stream": "host:seat", "subject_id": "request-id"}},
  {"kind": "filing", "point": 12, "home": {"kind": "goal", "id": "epic_demo"}},
  {"kind": "filing", "point": 14, "home": {"kind": "dropped",
   "source": {"subject_kind": "direct_message", "subject_stream": "host:seat", "subject_id": "later-request"}}}
]
```

A home is a `spec`, `goal`, `lane`, `rule` or `contact` with an `id` of at
most 200 characters, or `dropped`. The daemon makes two checks. A named spec
or goal must be in the current work index, which can take a minute to show a
new one. A drop needs an operator message in this thread as its source. The
statement records its author and time. It is not proof that the home covers
the point. A later statement replaces an earlier one, and an identical one
changes nothing.

The receipt's `points` array gives the index of each point change with its
`id` and `point`, for new and unchanged facts. A retry with the same key
returns the same array.

Correct or split a point with `supersedes`. All children of a split name the
parent in one batch. A replaced point is no longer open and cannot be split
again. A requirement keeps its number while its text stays the same. New text
under the same `check_id` makes a new point that needs its own statement.
A fact from a message that does not count, such as one from before the start,
never replaces a point or takes its number. A replaced point holds again while
none of its successors has a visible message. After a merge the survivor's
lead can cite only the survivor's own messages in a save.

Once message coverage has started, the first status page for the current lead
and the desk has `open_points`, which lists every point without a statement
that has not been replaced, and `filing_position`, which
moves with each saved point or statement. The thread revision does not move
with them. Ideas appear in `open_points` and in point reads. They never appear
in `current` or `events`, because released clients refuse
a status record with an unknown kind. A daemon that predates ideas shows one as
an open check and keeps its number.

Read points by their home or by their message:

```sh
agent-orch thread-ledger thread points --spec spec_demo__list --json
agent-orch thread-ledger thread points --goal epic_demo --json
agent-orch thread-ledger thread points --message '{"subject_kind":"direct_message","subject_stream":"host:seat","subject_id":"request-id"}' --json
```

The wire operation is `thread_ledger.thread.points` with exactly one of
`spec`, `goal` or `source`. It returns up to 100 `points` and `next`,
which is null on the last page. Pass it as `after` (`--after`) for the
next page. A marker from which the reader may read nothing is refused as
`thread_point_invalid`, whether its thread is unknown or hidden. Each
point has its thread, number, kind, text, source, the message's opening
words, its home and who filed it. A read by message also returns
replaced points with `replaced_by`. Every read checks access to the
thread and that the exact message is still visible to the reader, and
omits the rest. The checks run again before the page is returned, and
`next` follows from what is left. A point from several messages stays
while one of them is visible. A drop whose message is gone shows a null
`source` inside its `home`. Points of a merged thread keep their original thread and
number, and the survivor's lead can read them.

### The desk's review and the close check

The bound desk keeps one record per thread. Read the status as desk first. It
adds `revision`, `filing_position`, `placed`, `unplaced` and the current
`review`. After setting the priorities with the usual tools, record the review:

```sh
agent-orch thread-ledger thread status THREAD_ID --json
agent-orch thread-ledger thread place THREAD_ID --expected-revision REVISION \
  --filing-position POSITION --place spec:spec_demo__list=now,host:lead \
  --place goal:epic_demo=later --next-check UTC_TIME --json
```

A place is `now` with its lead's stream, `next`, `later` or `parked`. The
daemon refuses the call with `thread_revision_conflict` if the revision or the
filing position has moved since the read. Each call replaces the record,
except the keep-open flag. When the assistant sets `--keep-open`, a new
hold ends after one hour or at the next planned `--next-check`, whichever
comes first. Repeating the flag preserves an active hold. Only the
operator’s own **Keep open** has no time limit. If the operator requests
a specific time, use `--keep-open-until UTC_TIME`. Clear a hold with
`--clear-keep-open`.

An open thread with a lead needs a saved objective and a home. A lane
filing, an accountable lane, a current point filed to a lane or work item,
or a work item in the desk's review supplies the home. The status lists a
missing `objective` or `home` even at filing position `0.0`.

For the points themselves, no filing statement can be newer than the desk's
last call and that call must give a place to each spec and goal they name.
Only points with a visible message take part. Rules, contacts, lanes and
drops need no place, only a call after them. Messages and lifecycle events
do not undo that call. A new desk keeps the record. `review` shows the desk's own places as
it saved them, also when a point behind one can no longer be seen.

The setting `thread.close.check` defaults to `on` while counting is on.
Missing proof of how a thread opened or a missing delivery record stops
an agent or automatic finish. If the owner finishes the thread, the service
records the gap and gives the desk one review entry. Without an assistant
it records the gap locally. Retrying the same finish creates no second entry.
The [usual waits and pending work](#finish-a-thread) still apply. A failed
read of the work stops the finish. Renaming a thread preserves a failed
review and its retry time.

Earlier messages stay outside coverage. An upgrade keeps an explicit choice
or a trial list of comma-separated thread IDs. An invalid value disables the
check. For a checked thread
the daemon refuses a merge with `thread_close_unsettled` while a point of
either side has no statement, a counted message is pending, the thread is not
placed or it is kept open. The message names what is missing. A finish
transfers unsaved messages and unfiled points to the desk.

The operator can merge a finished thread while the desk files that exact
work. The filing stays on the original thread with the same ID and due time.
Promises, unanswered messages, review holds and other outstanding work
still block the merge. The desk uses the commands in its existing list
on the original thread. It can save the outstanding messages and file
their points there. Each new point needs a home in the same update.
Existing objectives and checks stay unchanged. A retry with the same
writer, generation, key and changes returns the receipt even after the
filing closes. Undo restores the original thread with its saved facts and
any remaining filing. It does not reopen a completed filing.

A missing delivery record
for a current counted message stops a merge with `thread_ledger_source_unavailable`. A retired or untagged
message is not current. Retention deletes delivered tell rows beyond the newest 1000. The service
keeps the reservation time of a filed operator tell, so the tell still counts.
An older tell that has lost both stops the merge, unless its admission position
excludes it or an earlier mark or reminder in the same thread proves it. With
coverage off nothing is refused.
Stop rolling review before pausing a prerequisite. If you explicitly enabled
the check or chose a trial, turn it off before turning coverage off.
With no saved choice the check pauses and resumes with coverage.

```sh
agent-orch thread-ledger thread due --json
```

This desk read returns `tasks`, `threads`, `missed` and `unknown`. `tasks` holds
the open tasks of threads that wait for the desk, whether or not reviews are
on, and comes first in the text. Before rolling
review is enabled, a thread is due when
its next check has passed, or when it changed since the desk's last call and
the operator left it for 3 hours while writing elsewhere. A thread that the desk has never
reviewed needs no change to be due. The 3 hours count from the operator's last
message in the thread, or from its opening if there is none. The change is a new revision or filing
position, so the desk's own call is none. Only proven operator messages count.
Without proof that all admitted messages are filed, or when a source cannot be
read, a thread is `unknown`. A kept-open thread is not due by silence
or by its next check. It is still listed with the reason `unplaced` while its
lead has answered and the thread has no lane or no objective. `missed` lists
each message still pending after its one reminder reached the lead and that
same lead finished a turn that began after the reminder.

A thread with a lead but no lane or no objective is named by title and ID, in
plain words, with the command that sets its lane. Its text comes right after
the tasks, for the first five such threads and a count of the rest. The desk
digest carries `due_threads`: the command `agent-orch thread-ledger thread due`
and the same lines for these threads. It copies
nothing else from this read.

Write the finish reason in plain words without internal IDs. The operator
sees the wording directly. With `thread.close.notice` on, a desk finish
records one `milestone` update on the home lane. This includes a close that the
operator approves on the desk's card. A finish without `--reason` uses the
reason `Finished`. When the lead finishes its own thread with
`--operator-source`, the phones get the notification and the lane gets no update.
The update reads `Thread closed:` and
the reason, cut at 280 characters, and carries the `thread_id`. Its source ID
is `thread-finish:<thread ID>:<request ID>`, and a second update with that ID
returns the first. The daemon then sends one notification with the thread
title and the same line to the phones in the `PushTokens` table. A row counts
while it is active, unexpired and registered with a current operator credential
of the phone app. Each phone is checked again right before its request and
skipped in doubt. Rows from an earlier daemon have no credential, so a phone
must connect once after the upgrade. A thread
without a home lane gets only the notification. A retry, a new request on a
finished thread, an operator's own
finish, a park and a reopen send nothing. A failed update or notification
leaves the finish as it is and is not retried. The setting is `on` unless the
installation saved `off`.

The operator can change both settings directly. The current bound desk can
switch either setting `on` or `off` with a nonempty `--reason`. A trial list of
thread IDs still requires a ruling from the operator. If the desk supplies
`--ruling-message-id`, the usual source and single-use checks apply.

### Rolling review cutover

Rolling review starts by default as soon as the question store is ready,
coverage has a start boundary and all three settings are on. These are
`thread.status.enforcement.enabled`, `thread.close.check` and
`thread.close.notice`. This applies to fresh installations and upgrades
with no saved choice. Automatic startup also requires a bound desk. Restarts and upgrades preserve a saved on or off.
Leave review running during a compatible forward switch.

The bound desk can switch review off to investigate a problem and back on
after the repair. Give the reason for each change. The audit records who
changed it and when. No new operator message is needed. The optional preview
lists ordinary open threads and unfinished Home dispatches, including unbound
openings, without message contents. It makes no claim and sends no notices.

```sh
agent-orch thread-ledger thread due --preview --json
agent-orch thread-ledger setting set thread.review.rolling on \
  --reason "Delivery recovered and the queue is ready" --json
agent-orch thread-ledger setting get thread.review.rolling --json
agent-orch thread-ledger thread due --preview --json
agent-orch thread-ledger thread due --json
```

To require unchanged membership, pass the preview's `digest` as
`--expected-review`. A mismatch in `open_ids` or `home_handoffs` refuses the
transaction. The digest is optional for the bound desk and remains required
for direct operator activation. Only the desk can read the preview. A missing or
different digest is refused with `thread_review_preview_changed`. Activation queues the existing opens once.
Compare the switch response's `reconciled` count with `open_count`, verify the
setting and inspect the queue. An exact retry or restart keeps the queue.

While review is explicitly off, the current desk receives one reminder
per elapsed hour with the reason and switch time.
For older saved choices without audit history, the service records the
first observation once and reports that the original reason and time are
unknown. The first hour then starts at that observation. Missed hours do
not accumulate. Delivery rechecks the setting, the hour and the desk binding.
These reminders go only to the desk.

Each outstanding Home opening stays with its own dispatch. Inspect it with
`agent-orch assistant pending-replies --dispatch-id DISPATCH_ID`. A native
answer cannot settle that duty. The matching Home final or Home cancellation
ends the exclusion. Until then, do not remind, move, merge or finish that
opening. The queue includes the outstanding `home_dispatch_ids` separately.
Retain the original assistant or delegated reply owner and reply deadlines.

To roll back, run `agent-orch thread-ledger setting set thread.review.rolling
off --reason REASON --json` and read the setting back before disabling a
dependency. The prior review cadence resumes. Preserve the original coverage
boundary, desk records, holds, show-first requirements and answer receipts.

### Working the queue

While rolling review is on, `thread due` reads changed obligations and
actual checkpoints, including the one-hour desk task. Admission,
verified replies, classification, filing, question answers, handoffs, lead
loss, promises and lane changes mark affected threads in the writing
transaction. The existing filing consumer resumes unfinished checks after
restart. A failed read backs off independently. Inspect `unknown` before
acting. A desk placement accounts for the current check. A missing card,
feedback or an unresolved duty still needs attention.

Read `thread status THREAD_ID --json` for the current revision and filing
position. When the operator explicitly asks to see a close first, record
that instruction immediately, even if placement is incomplete.

```sh
agent-orch thread-ledger thread place THREAD_ID --expected-revision REVISION \
  --filing-position POSITION --show-first-message-id INPUT_ID --json
```

This form records only the requirement. It cannot supply places or release a
hold. While the operator has no card to answer, for example after the assistant
got a new agent, `thread due` lists the thread with the reason `show_first`.
Offer the preview again. A standing ruling alone cannot override the requirement. To record the
desk's assessment, use the normal placement command with every current
`--place` and one `--review-json` object. Each object has a nonempty reason.
Do not combine `--review-json` with `--keep-open`, `--keep-open-until`, or `--clear-keep-open`.
A review object with a missing field, or one its kind does not allow, is refused with
`thread_review_invalid` and a sentence that names the problem, for example
“The defer review is missing due_at.”

| Object | Use |
| --- | --- |
| `{"kind":"finish","reason":"All decisions made"}` | Finish an ordinary thread in the placement transaction. `outcome` is `closed`, or `waiting` with its `wait_code`. |
| `{"kind":"close","reason":"You asked to review the close","show_first_message_id":"INPUT_ID"}` | Offer the explicitly required preview. An open question comes first. |
| `{"kind":"defer","reason":"Wait for the delivery","due_at":"2030-01-15T12:00:00Z"}` | Propose a future return. An optional `return_event` names a different thread and state `finished`. |
| `{"kind":"merge","reason":"Both cover the same plan","survivor_id":"THREAD_ID","expected_survivor_revision":"REVISION"}` | Check related objectives and use the destination revision from `thread merge-preview SOURCE_ID DESTINATION_ID`. |
| `{"kind":"question","reason":"Choose the destination"}` | Reuse an existing question card. Route a missing decision once through the desk or authorized question holder. |
| `{"kind":"open","reason":"The planner is revising the options"}` | Record the remaining exchange. While assessing completion, outstanding feedback and requests for a question stay pending. |

A successful finish releases the conversational lead and uses the existing
single milestone and notification path. A continuing lane keeps its own
responsibilities. Holds and their releases are separate from assessments.
Use the existing desk hold flags only on explicit instruction.

### Decision cards

With `include_context:true`, operator `thread.list` overviews and
`thread.show` share the optional row field `rolling`. Join `question_ids` to
open ordinary questions by ID and keep the existing answer transport.
Finished threads can still have questions. Parked and explicitly snoozed
items stay out. A `hold` has `revision` and nullable `until`. It leaves real
questions visible.

A ready `proposal` contains `kind`, `revision`, `reason`, `dismissed` and
the scoped single-choice `question`. Web shows that same question in the list
and in the chat. The phone app shows no suggestions, so ask an operator who uses
only the phone in the chat. A suggestion creates no separate notification. Show
`due_at` for defer, or the destination and affected link count in `preview` for
merge.
Send a single explicit response using `thread_ledger.thread.review.answer`
with `thread_id`, `revision`, stable `request_id`, `question_id`,
`notification_id`, optional `selections` and optional `text`. Any words
preserve the choice and go to the lead as feedback without granting any
action. Without a reachable lead the feedback goes to the desk. An unqualified `approve` applies only the exact proposed action.
`not_now` dismisses this suggestion until facts change, leaving it available
for manual review with fresh IDs. `keep_open` protects this exchange from
ordinary closure until a new operator message or ordinary card answer.
A dated hold can also expire. Work, owed replies, outstanding questions and
requested previews remain active. Drafts, retries and agent messages do
not release a hold. The latest accepted operator action wins. Older clients
can also explicitly release the current hold by sending only `thread_id`, the hold revision, `request_id` and `release_hold:true`.

The service authenticates the operator and rechecks the current desk,
evidence, both merge sides and obligations at commit. Success echoes
`thread_id`, `request_id` and `outcome`. Retry an identical request with the
same ID. On `thread_revision_conflict` refresh both views and preserve drafts.
Subscribe to `assistant.thread_origins.changed` for other changes.

### Message coverage and reminders

The operator setting `thread.status.enforcement.enabled` is `on` unless the
installation saved `off`. A damaged value counts as `off`.
Coverage begins at the input admission boundary of the first enable, or of the
first start with this default, so
filing an older message later creates no obligation. Disabling and enabling
again keeps that boundary, also when an earlier daemon ran in between. A
message admitted while it was off counts once it is on again. The survivor of
a merge counts only its own messages. Coverage applies to
open ordinary threads with verified public sources. It includes
operator inputs, verified approved Designs and linked completed reports.

A late native proof makes the original registered Chat send eligible using
its admission position. A delegated Home input counts only in the thread
whose lead holds it or answered it. A return ends that membership. Copies
for information carry no duty.

Delivery retention preserves the reservation time of a filed operator tell
and the delivery event of a proven reminder, without copying their bodies.
On upgrade, a retained receipt or its archive still takes precedence.
If an older tell has lost both, its original admission position can exclude
it. A prior classification or reminder claim in that same thread can prove
it counted. When evidence cannot decide, the desk sees the thread under
`unknown` in `thread due --json`. A missing current message record also
stays unknown across rebuilds. The close check blocks finish and either
side of a merge until the evidence is available.

Each source has one effective classification for its thread. A sourced
`decision`, `objective` or `check` save records coverage automatically. For
an unchanged question, acknowledgment or correction use a mark in the same
update command:

```json
[{"kind":"mark","classification":"query","source":{"subject_kind":"direct_message","subject_stream":"host:seat","subject_id":"request-id"}}]
```

A mark may be `query`, `decision` or `objective`. A decision or objective
mark still needs its corresponding sourced fact. A lead can correct the desk's
classification without removing a saved fact. A mark-only batch has no
initial-objective requirement and returns a null-sequence receipt. It
changes no visible status history or freshness. Progress alone provides no
classification. Existing fact saves retain their objective requirement.

The first status read for the exact lead or desk includes `pending`, up to
ten newest visible source references with `classification` (null when
missing) and `missing_action` (`classify`, `save_decision` or
`save_objective`). Resolved references disappear. Operator reads and later
history pages omit this field.

After the lead's first finished answer, a missing objective earns one
reminder for the thread. This works for a desk opening without a message
inside the chat and while the desk owes a copy of the first answer in the
main chat. That handoff still requires the exact answer. The desk can see
the missing placement in `thread due`. A blank chat triggers no reminder.

A verified finished provider turn checks the already available sources.
An assigned or lead-delegated input requires its own committed final reply.
The daemon uses exact input, transcript and generation evidence and declines
ambiguous or interrupted arrivals. One combined internal reminder can
claim each source once. The delivery fence rechecks source access, current
lead, the pre-cutover engagement window, newer input admissions or status saves, and
missing work. A retry recovers existing delivery evidence. Uncertain sends are never
repeated. A source remains readable when its reminder is suppressed. For
rolling review, a proven delivery followed by another completed turn of
the same lead with missing coverage creates one desk exception. A missing
lead or failed delivery can raise an exception without another turn.
Only a delivered reminder can appear under `missed`. Trimming the delivery
record preserves this distinction.

With `thread.review.rolling` on, save progress with a decision or after
processing an operator answer. Record the result, next action (including
its date or dependency) and owner, or record the outcome when done.
A decision whose source is no operator input, such as the lead's own answer
or a card answer another agent passed on, is covered by any progress saved
after it.
When the discussion itself is over, the lead adds `"done": true` and, as
`source`, the operator's newest message to that outcome. The desk then finishes the thread or lets the agent
go on. Work that is still running is no reason to wait with it.
When the operator tells the lead to close the thread and itself, one request
does both. The last answer is saved first, and what is still open passes to
the desk, so the agent can stop even if the finish has to wait:

```bash
agent-orch thread-ledger thread finish THREAD_ID --reason "WHY" \
  --operator-source MESSAGE_ID --final "LAST ANSWER" --covers KIND STREAM ID
```

The message must be one of this thread. The last answer stands in the thread
like any other answer. It settles only the messages named with `--covers`.
All others belong to the desk from that moment, also while the finish waits,
and what the agent writes afterwards answers none of them. The same request
with other words or other messages is refused with `thread_request_conflict`.
One message of the operator closes a thread once, with or without a request ID,
and only as long as it is their [last word](#finish-a-thread) on the thread. After
a newer one it is refused with `thread_cleanup_unauthorized`, and the agent reads that something was said after that
message or that it is from before the last update, and that it needs a new one. An agent that is refused when it
closes itself reads this command.

The lead and desk can read the source references for gaps in
`remaining_work_sources` alongside `pending`. A proven turn can combine
both gaps into one private reminder. A final alone is never a reason to ask.
This reminder and the one about a missing lane tell the agent to keep the work
out of the chat. It holds the complete form of the save command. With nothing
new for the operator the agent writes only "Nothing new."

<a id="fixed-last-lines"></a>The chat hides three fixed sentences: "Nothing new.", "Next update in 60
minutes." with any number, and "That was the complete result." It hides one only
as the whole last row of a turn that a private notice or the agent's own timer
or helper began, never when the operator asked. Every other row stays, also
while the agent works. The service marks such a line with
`raw.private_last_line`, so a page that begins inside the turn hides it too.
Known limit: an operator who asked for
regular reports does not see a "Nothing new." that the agent's own timer brought.
A confirmed turn can also need a next step when the latest exchange has
neither a current question nor a covering progress update. Combine the
reminder for the entire uncovered group and check again before delivery.
The separate recap worker rechecks the affected thread after three quiet hours
from its latest operator input, card answer or completed lead reply.
A retry, restart or another quiet interval does not renew a claim.
A snooze, active turn or outstanding Home opening prevents delivery.
No timeout closes a thread. Disabling rolling review stops these checks
and fences queued rolling reminders. Ordinary status enforcement continues.

Before cutover, for threads without a live lead the desk receives authorized references in an
otherwise-due existing desk digest. The references are captured inside the
digest's JSON when they fit its existing byte budget and may be momentarily
old. The old session status-card reminder is
exempt for eligible leads, including before their first fact save. Ordinary
title, context and compaction behavior continues.

The operator can disable enforcement with
`agent-orch thread-ledger setting set thread.status.enforcement.enabled off`.
Definitely unsent coverage reminders are retired in the same transaction.
Existing uncertain sends settle from their retained proof. The ordinary card
policy resumes, and new classification hints are refused while disabled.
Before rolling back to a daemon that predates the optional classification
field, stop emitting that field and drain passes using it. Previously claimed
sources keep their claim.

## Summaries of long messages

The setting `message.summary.enabled` defaults to `off`. The operator or the
front desk can change it and `message.summary.min_characters`. When it is
on, an operator message of at least `message.summary.min_characters` (400)
reaches its agent with a private request to summarize it. The request never
shows in the operator's bubble, history or receipt. The front desk's own chat
and the lead's copy show the whole delivery with its instructions, and so the
request. A lead woken by reference finds it as `summary_request` in the result
of `thread read` until a summary is saved. Slash commands and messages from
agents carry none.

The answering agent saves the points, one per line, as text or on stdin:

```sh
agent-orch summary <reference> "Move the visit to 14:30
Tell the driver"
agent-orch summary <reference> --show
```

The request gives the reference, `<message-id>@<stream>`. Copy it whole. The
stream is the chat or `thread:<thread-id>` the message was sent in, so it names
one message even when another chat uses the same ID. An ID alone is refused.

Use as many short points as needed. The summary must be shorter than the
message. Blank lines and list marks are dropped. The seat that received the
message can save, as can the front desk for the assistant chat and the lead
that has the message now, also after a merge or a split. For `thread.append`
only the seat that received the message can save.

For a routed Home message, only the lead copy carrying the reply duty gets
the request. That lead can still save and read revisions after the final.
An information copy grants no access. Returning or transferring the duty or
replacing the lead ends the former holder's access and stops its reminder.
A new session generation needs its own duty delivery. Saving updates the
Home chat only.

Another seat's summary is kept unless you pass `--replace`. Saving again as its
author corrects it. `--show` lists every version with its author and time.

A turn that ends without a summary gets one reminder. It goes to the seat that
answers: the lead while the lead holds the reply, otherwise the front desk or
the receiving chat. It is not retried. A summary saved or a reply returned just
before it goes out stops it. A message from before the last daemon start gets
none.

| Refusal | Meaning |
| --- | --- |
| `message_summary_disabled` | The setting is off. |
| `message_summary_unknown` | This seat has no operator message with that reference. |
| `message_summary_short` | The message is under the summary length. |
| `message_summary_empty` | No point was supplied. |
| `message_summary_too_long` | The summary must be shorter than the message. |

While the setting is off, reads omit saved summaries and nothing is deleted.
[The protocol](../chat_protocol.md#message-summaries) lists the client fields.

## Read the ledger

```sh
agent-orch thread-ledger timeline --goal <epic-id>
agent-orch thread-ledger timeline --goal <epic-id> --kind spec_change
agent-orch thread-ledger timeline --lane <lane-id> --kind lane_update --limit 20
agent-orch thread-ledger timeline --stream <stream-id> --before <timestamp>
agent-orch thread-ledger timeline --lane <lane-id> --limit 20 --json
agent-orch thread-ledger timeline --lane <lane-id> --limit 20 --after-key '<next_key>'
agent-orch thread-ledger brief --lane <lane-id>
agent-orch thread-ledger audit --since <timestamp>
```

Entries come newest first, ordered by time and then by subject ID, kind and
stream. Each timeline response carries `next_key`, the last entry's four
ordering values, or null for an empty page; the text output ends with the
matching `next: --after-key '<next_key>'` line. Pass it back unchanged as
`--after-key` to read the next page with no gap or
repeat, even when several entries share one timestamp and after a `rebuild`.
`--before` stays strictly earlier by timestamp alone, so it skips entries tied
with the last one seen.

Both `thread_ledger.timeline` and `thread_ledger.assistant.home.history`
return `has_more`. It is true only when an additional row matches the
same access rules and filters beyond the page. A final nonempty page
still carries `next_key`. Web shows “Show earlier messages” in Chat and “More thread events” in Status
only with positive evidence. If an older service omits the flag, Web
may request one row after that exact key in the same scope. The probe
must return a strictly older row in timeline order. It never advances
the displayed cursor.

Chat, Status and the earlier Home archive track the oldest accepted
source key for the current selection and scope. A shorter refresh that
overlaps newer rows preserves the result at that key. An unchanged refresh
leaves an older page request in flight. A failed detail read or a background
timeline timeout alone does not reopen a confirmed end. A revision can add
older rows to a plain thread. If the refreshed page stops short of the old
end, Web offers a retry. When a history read or probe leaves the boundary
uncertain, shorter polls cannot restore it. Choose “Try again” to read from the
retained position. The archive stays open and keeps authorized rows when
a continuation fails validation.
A confirmed end removes any obsolete tail. A denial or change of scope
clears the reader.

A request entry's pointer carries the request's delivery decisions as soon as
the request is filed; it does not wait for `rebuild`.

An unscoped registered operator can opt into `include_milestones: true`
on the existing full `thread_ledger.timeline` read for a thread. Eligible
entries may carry a `milestone` object with one of these shapes.

- `{kind: "goal_linked", goal_id}` on a filed event with its original live
  goal tag and a currently visible matching lane. It records a filing.
- `{kind: "design_review", question_id, revision_id}` on the validated
  design-review question occurrence.
- `{kind: "design_result", question_id, revision_id, outcome}` on the
  corresponding answered occurrence. The outcome is `approved` only with
  a verified operator selection of the sole approval option, `feedback`
  for verified direct free-text feedback, or `answered` otherwise.

The subject triple, order, text and next key retain their existing meanings.
Sources without immutable review provenance, current ordinary audience
access or complete proof omit the optional metadata. Questions and answers
can be on separate pages.

For the primary assistant history, an unscoped registered operator can opt
into `include_thread_origins: true` on `request_stream_events`. The optional
`raw.thread_origin` belongs to the exact stream, message ID and daemon event
sequence. A user input has `direction: "for"` and ordered distinct accessible
ordinary `thread_ids`. The legacy `thread_id` scalar is present only for a
genuine sole destination (legacy ordinary single origins may contain just that
scalar). An input that was handed over can also have `sent_thread_ids`, the
listed threads that received it. A publication with `direction: "from"` has one
`thread_id`. An answer that came back from a handover also has `handover: true`. Its
authorized row can also include `title`, the current registry name of
that same ordinary thread, and `color_key` from its filed home lane. Clients use the ID as the link. They can show
the name and Open immediately, while a separate read checks the reply
destination. A title never grants permission to reply. Older rows without
a title continue to use the separate lookup.

An exact, visible, sole matching parent may additionally include `parent` with
`stream_id`, `message_id`, `daemon_seq` and `preview`, normalized to one line
and limited to 160 Unicode codepoints including an ellipsis. Multiple or
mismatched parents and posts without a matching parent omit the quote.

The original landed operator route, stored event, admission receipt and live
ordinary classification prove ordinary input origins. Ordinary lead publications
require the immutable publication and writer proof. The current registry and
ordinary audience are checked again before returning visible origins. The
existing `raw.thread` remains historical metadata. The page's byte budget and
unavailable proof can omit the optional origin without changing the history.

Home labels are explicit associations with the original landed Home event.
Only the exact live front desk can supply `about_thread_ids` on an existing
`assistant classify --inputs-json` member or `--about-thread-id` on an
`assistant publish` Home publication. Inputs accept an ordered distinct array,
publications accept one ordinary ID. Home's existing sole thread tag, delivery,
classification pass and reply obligations continue to use their existing
contracts. Association values participate in request idempotency. With
[Home routing](#hand-a-home-message-to-its-threads-lead) on or observing, the
label is also the message's mark, and `--correct-about` accepts `answer` and
`answer_reason` beside it. Pre-launch
Home history stays plain and an omitted association never implies a label.

The desk can read the exact saved input or `publication:KEY` including after
final using `agent-orch assistant pending-replies --composite-stream-id STREAM
--about-message-id MESSAGE`. It returns `about_thread_ids` and the independent link
`revision` even when the list is empty. Use `assistant classify --correct-about
--composite-stream-id STREAM --request-id KEY --expected-revision REVISION
--inputs-json '{"MESSAGE":{"about_thread_ids":["THREAD"]}}'` to replace one
link, with an empty array to clear it. No dispatch ID is needed for this mode.
A stale revision or changed retry payload is refused. A replay returns its
original receipt without reapplying the association.

For a registered, unscoped primary operator the socket writer verifies
each live publication against its saved occurrence and current audience.
A successful `chat.event` projection has `thread_origins_v1: true` and
the same `event.raw.thread_origin` as history. This is a single-occurrence
read for this connection. Shared frames, snapshots and stored events carry
no display authority. A client accepts the marked origin only from its
current authenticated primary connection, together with the exact event.
Older servers can still send an unmarked publication.

After classification, correction, publication or a relevant ledger change,
the operator receives `assistant.thread_origins.changed` with `stream_id`.
An explicit `refresh_only: true` preserves existing evidence during recheck.
With `list_only: true` beside it, no message label changed.
When it names a `publication_seq` already delivered with proof, a client can
skip the compatibility refresh for that publication.
A nonempty `affected_seqs` list scopes a withdrawal to those event sequences
and their dependent quotes. A merge of a visible ordinary thread names only
its source in `affected_thread_id`. Undo requests a refresh. Older clients can
treat either scoped withdrawal as an unscoped withdrawal. A withdrawal of unknown scope retires all evidence.

Clients discard superseded reads. A final `request_stream_events.ok` with
`thread_origins_incomplete: true` means optional proof could not be completed,
for example after a timeout or frame limit. The history can still be read.
This result cannot revoke or replace a previously verified label. A complete
verified response can replace or withdraw the exact occurrence's origin.
Loss of access or a different reader retires the affected proof immediately.
An ordinary lane inventory update can change the decoration without
requiring another history request.
The signal also follows a rename and a move to another home lane, but not a
write that changes neither. Opening, parking, reopening or finishing a thread,
and removing its lead, send it with `refresh_only: true`. A lane's color and
a new lead send none. Neither does a publication whose tags also file the
message it answers, nor a closed seat whose unanswered messages lose their
label.
A name that a Plus thread copies from its session later sends none either, so
the old name can stay until the client's regular refresh after 60 seconds.

To refresh labels without reading those windows again, use
`thread_ledger.labels.read` when the snapshot offers `thread_labels_v1`:

```json
{"type":"thread_ledger.labels.read","request_id":"labels-1","stream_id":"assistant:assistant","rows":[4101,4102]}
{"type":"thread_ledger.labels.read.ok","request_id":"labels-1","threads":{"thr-0123456789abcdef0123456789abcdef":{"title":"Example","home_lane":null,"color_key":"gray","state":"open","merged_into":null,"can_reply":true}},"rows":{"4101":{"message_id":"question","thread_origin":{"direction":"for","thread_ids":["thr-0123456789abcdef0123456789abcdef"]}},"4102":{"message_id":"publication:answer","thread_origin":{"direction":"from","thread_id":"thr-0123456789abcdef0123456789abcdef","parent":{"stream_id":"assistant:assistant","message_id":"question","daemon_seq":4101}}}}}
```

`rows` takes 1 to 500 different daemon sequences, and `request_id` at most 200
printable characters. The rights and the proof of each row are those of the
history page, and neither quoted text nor the scalar `thread_id` of an input is
repeated. `sent_thread_ids` and `handover` are repeated. The answer never carries `duty`. Keep the one you hold from the
history page or from `message.duty`. After a reconnect take the duty from the
history page again. A row that is missing has no label for this reader: no
thread, not filed, merged away, not in this history or not accessible.
An answer with labels is never longer than 65,536 bytes as sent. `next_row`
then names the first row that did not fit, and a missing row says something
only before it.
Read on from there. An absent `home_lane` is unknown and `null` is no lane.
`can_reply` tells whether an operator's reply has a destination now, as
`thread.show` with `append_protocol: "composite_v2"` would advertise it. Read
the thread before sending.

Before it answers, the service proves the labelled rows once more. If the
label of one of them is different or gone, nothing is sent. A changed title,
color, state or `can_reply` is no reason to refuse. An error holds no labels:

- `thread_labels_unauthorized`: this reader lost the history. Remove every
  label. The right is checked again directly before the send.
- `unknown_session`: this connection is not shown the chat, and its history is
  refused too. It is not offered `thread_labels_v1`.
- `thread_ledger_source_unavailable`: a label changed during the read or a
  source failed. It says nothing about any row. Keep the labels and read again
  at the next signal or regular check, not sooner.
- `thread_labels_too_large`: the label of the first listed row does not fit into
  an answer together with its `next_row` pointer. Keep its label and read on
  from the next row.
- `thread_labels_invalid`: the request is malformed.

### Availability

If the ledger fails to start, the daemon keeps serving chat without it: filing,
the desk heartbeat and publish tagging stand down and ledger verbs answer
`thread_ledger_unavailable`. Once error alerts are configured on that boot, the
desk gets one `daemon_feature` alert with code
`thread_ledger_initialize_failed`. The next boot whose ledger starts closes the
same alert episode as recovered. A clean boot sends nothing.

A lane timeline includes entries with a live lane tag and those with live
goal tags for that lane. The brief shows member counts, open owed items,
open question cards and recent entries from storage. An owed item counts once
when any of its active work links names a member, or, for an unclassified
legacy item only, when its spec or lane is in scope. A classified item's
original target and lane input are audit history, so a relinked item leaves
its former thread. Its thread section
includes up to five recent cards and answers and up to five ruling verdicts.

The audit counts entries with no tag episodes under `never_tagged`, with
explicit `none` counted separately. `missing_place` counts current flagged
episodes and shows up to 50 recent examples and their reasons. For this
count, `--since` uses the UTC flag time, so a recent correction to an older
message appears in the audit. Read these examples periodically to propose
additions or merges when a gap repeats. A proposed change requires operator
approval.

The audit also counts expired reply waits, unknown targets and missing
sources, and shows open dispatches and notices with frozen tagged instructions.
The unread commit count measures memory filing backlog and shows unavailable
when the Git position cannot be verified.

Reads report each source's reached time. `paused` is always false because filing is always on.
An operator or current front desk can read, correct and administer the ledger.
The current ruling advisor can read. A verified seat can read its own stream
timeline and read or correct its own direct message and reply tags. Scoped
and external restricted credentials have no ledger access.

## Peer ingress placement

The first enabled filing tick records when peer ingress begins. Filing reads
confirmed tells from `v2_tell_deliveries` and the first proved send delivery
from the winning request in `v2_send_receipts`. Pending tells are rechecked
by ID in bounded rounds because confirmation can update the same source row.
Authenticated direct peer tells file for every recipient when the confirmed
receipt retains the original recipient stream, generation and session birth.
Peer sends keep their front-desk and generation-proved lead scope. A hold or
drop can establish its source before pane delivery through the original
receipt. Outbox wrappers link to the underlying event. The direct tell source
and delivery use the same native tell ID. Verified self-tells keep their
delivery and have a named source exception.

The one-time direct tell replay visits retained exact receipt keys through
the prior filing cursors, starting at the existing rollout and ingress
activation boundary. The audit reports replay progress separately. The replay
keeps original occurrence times and uses the existing source and delivery
identity. It also reads sealed receipt exports in the
`direct-tell-receipt-sources` directory beside the daemon's SQLite database.
The release owner installs those files under their SHA256 filenames. Each
archived entry retains the file hash and exact receipt key for rebuild.
A receipt present in both places has one source and one delivery entry.
An ordinary tell to another recipient has no lane admission or subscription
action.

Confirmed operator sends use their existing direct-message source and exact
recipient delivery. An authenticated operator tell uses a direct-message
subject with ID `tell:<tell-id>` and keeps the tell delivery ID. If both verbs
claim the same source key, the first filed receipt keeps it. A collision
appears on the later delivery. Operator and self-input filing leaves lane and
subscription admission governed by their existing proof.

Authenticated compact commands retain their trusted actor and producer in the
send receipt. Earlier exact self-input receipts can prove the actor while
leaving the producer unproved. The separate send replay reads the release
owner's SHA256-named exact key manifests under
`direct-tell-receipt-sources/send-replay/`. Rebuild reuses those keys and
the original delivery IDs.

Both verbs use the `tell` kind. A tell's leading START, GATE, BLOCKER or END
becomes its detail. An unlabelled tell or a send has detail `none`. The
subject stream is the physical recipient recorded in the source. Use the tell
ID or the winning send request ID in its own namespace.

```sh
agent-orch thread-ledger tags --subject tell:tell:<tell-id> --stream <recipient-stream>
agent-orch thread-ledger tags --subject tell:send:<request-id> --stream <recipient-stream>
agent-orch thread-ledger audit --since <timestamp>
```

The entry pointer records source identity, recipient generation and placement
as observed at first filing. It keeps the sender's work item and goal when
known, one lane when proved, and an explicit reason when the lane is unknown.
An unassigned bound lead uses its own lane. Other unassigned authors inherit
the nearest verified parent placement when one is available. A known goal can
stand alone. The front desk or operator can replace a lane by removing its tag
and adding the desired one. Rebuild preserves the first recorded placement and
flags a source that has aged out.

The audit's peer ingress section counts unique delivery subjects. Its placed
share and reason counts use the first stamp. The audit compares the ledger
against retained sources and reports visible gaps under `unfiled`, with send
coverage marked unavailable if the receipt history cannot be validated.
Read reason counts and representative IDs on demand.

## Reports and daemon notices

If a parent report notice still lacks confirmation two minutes after possible
input, `agent-orch thread-ledger audit --outbox` includes it under overdue.
The next regular desk poll queues one digest warning with the notice ID and
recipient. The warning omits report contents. Inspect the original report
and receipt before acting. A delayed receipt can still confirm the input.

The settlement deadline runs from notice creation. A long hold can exhaust
that window before the first paste. The audit then keeps the terminal record,
and the desk still gets one warning if the input remains unproved. For an
older attempt missing both receipt and reservation time, the warning uses
notice creation time only with pending or unproved delivery evidence.
A hold alone produces no digest warning.

Confirmation clears the active warning. If the digest has been assembled
but has no input reservation, the daemon withdraws the warning and keeps
the other members for delivery. An attempted digest retains its history.
The [parent report transport](../../services/chat-stream-v2/README.md#parent-report-notices)
retries only a proven pre-input miss.

With thread filing on, each accepted report files at ingest, including
parentless reports and progress. `done` and `progress` are `report` details.
`error` and `aborted` use `failure:report`. In both cases the source is the
accepted report ID and reporter stream. The child-ready delivery refers to
that subject.

Typed notices use their producer's durable occurrence key. A tracking
escalation refers to the original reminder. Subscription copies, question
answers, and ruling verdict notifications refer to their existing subjects.
A held input uses its original authenticated source. The digest identifies
the members carried on a genuine wake or at the deadline. An independent
fleet snapshot has its own notice. A place
comes from the producer's work item, goal or lane when available.

The report census in `thread-ledger audit` compares accepted reports to filed
report entries. Notice source coverage compares retained outbox settlements and
typed tell receipts with filed sources and placement by recipient and path.
The input source coverage groups confirmed tells and proved sends by
recipient, path, and sender kind. It reports authenticated self-input and
compact producer proof separately. The audit lists authenticated service IDs
and named gaps for pre-activation operator tells and untyped service tells. A partial place
can retain a work item or goal and still report an unresolved lane reason.
Held notices count their proved sources once. The audit also counts retained
startup and heartbeat paste gaps and describes the available witnesses.
For repair, use `thread-ledger rebuild`. Report entries are
reconstructed from the report store and notice entries from the retained
outbox or typed tell receipt. Rebuild keeps existing tag episodes. A source
that has aged out stays visible as missing.

### Outbox source joins

An explicit `thread_subject` carries the exact kind, stream and ID of an
existing source. The audit then checks that the source entry is filed. Older
subscription copies with only `lane_event_id` need a unique retained lane
publication, or a retained event that records a real completion.

| Source | Retained identity | Fixture |
| --- | --- | --- |
| Tell | Recipient stream and `tell:<tell_id>` or `send:<request_id>` in `thread_subject` | `test_outbox_explicit_source_triple` and the tell case in `test_stored_desk_row_matches_filed_delivery` |
| Report, including a filed report failure | Accepted `report_id` and reporter stream. Authority wrappers use `completion_report_id` with the retained report or legacy composite report. | `test_outbox_wrappers_reuse_their_canonical_sources` |
| Typed notice | Producer occurrence from `dedupe_key`, with `notice_id` as its fallback. Each ordinary outbox kind has its own case. | `test_outbox_notice_uses_producer_occurrence_key` |
| Fleet snapshot | Independent digest `notice_id`, with the retained original ID for a trimmed legacy digest | `test_typed_outbox_source_rebuild` |
| Error alert | Notification ID, revision and awareness flag. An error digest resolves its original member sources. | `test_error_alert_rebind_preserves_occurrence_not_recipient_key` and `test_typed_error_digest_audits_its_original_alert_source` |
| Work item tracking and desk copy | Reminder occurrence and retained `lead_notice_id` for an escalated copy | `test_tracking_rebuild_uses_retained_desk_copy` |
| Ruling and authority notices | Retained ruling request ID or the producer's occurrence key, according to the notice detail | `test_typed_outbox_source_rebuild` |
| Lane update | Lane event ID, publication event ID, stream, and exact lane and source IDs identify the canonical `publication_key` | Four lane-update cases in `test_stored_desk_row_matches_filed_delivery` |
| Spec completion | `lane_event_id` of a first transition to completed, or the explicit completion subject | `test_outbox_wrappers_reuse_their_canonical_sources` and the completion case in `test_stored_desk_row_matches_filed_delivery` |
| Spec change | `spec_id@commit_sha` in `thread_subject` | `test_outbox_explicit_source_triple` |
| Request | Requester stream and request ID in `thread_subject` | `test_outbox_explicit_source_triple` |
| Direct message | Recipient stream and send request ID in `thread_subject` | `test_outbox_explicit_source_triple` |
| Direct reply | Recipient stream and reply event ID in `thread_subject` | `test_outbox_explicit_source_triple` |
| Operator message | Composite stream and original input ID in `thread_subject` | `test_outbox_explicit_source_triple` |
| Publication | Composite stream and publication key in `thread_subject` | `test_outbox_explicit_source_triple` |
| Question and answer | Question ID. A notification-answer wrapper uses its retained `question_id`. | `test_outbox_explicit_source_triple` and `test_outbox_wrappers_reuse_their_canonical_sources` |
| Ruling | Ruling request ID with a retained verdict, or an explicit ruling subject | `test_outbox_wrappers_reuse_their_canonical_sources` |
| Heartbeat run and failure | Stream and run or failure ID in `thread_subject` | `test_outbox_explicit_source_triple` |
| Delivery | Existing logical delivery ID in `thread_subject` | `test_outbox_explicit_source_triple` |

`test_outbox_lane_source_requires_exact_unique_publication_or_completion`
keeps absent events, missing or conflicting publications, and non-completion
transitions unresolved. A carrier without its own source uses its exact
member or admission links.

## Delivery decisions

With filing enabled, delivery entries record the daemon's disposition for
the front desk or a bound lead. The dispositions are `immediate`, `next_wake`,
`record_only` and `dropped`. The pointer records what subsequently happened.
It also keeps the recipient, the original tell, send or notice reference and
the underlying subjects. A terminal undeliverable decision appears as
`failure:delivery` under its original delivery subject.

An attempted immediate managed desk copy stays bound to the original tell and
recipient generation. The daemon settles it as delivered when native proof
confirms the original input. If the exact binding closes or the retry count
and age bounds expire with proof still unavailable, the source lane shows one
`failure:delivery`. Its pointer keeps the original source, admission time and
attempted pair, with the verified sender and lane when available. The failure
records uncertainty and the condition that ended retries. The daemon sends
no successor copy.

A proof-pending notice that passes the 30-minute settle deadline ends as
`unproved_after_deadline` and is filed `undeliverable`, as is
`tell_row_missing`. A notice that was superseded or folded into a digest is
filed `superseded`. Any other terminal reason is filed `cancelled`. The
`delivery_outcome` notice that reports an adverse terminal is not filed as a
delivery of its own. `thread-ledger audit --outbox [--since <timestamp>]` lists
terminal outbox rows, pending rows past the deadline and unconfirmed
parent report notices in place of the coverage sections. It shows at most the
200 newest terminal rows and at most 200 overdue rows. See the
[daemon README](../../services/chat-stream-v2/README.md#proof-pending-settlement).

An attachment records the existing wake receipt and its held members. A
deadline batch records its own notice and attempt. Logical batch and member
rows are distinct from physical pane inputs. Retargeting and retries keep the
admitted delivery ID. The canonical operator message is the source for its
backend dispatch. The ledger records delivery from the existing transport
and proof receipts.

The delivery coverage section of `thread-ledger audit --since <timestamp>`
compares retained notice settlements and input receipts with ledger entries
by recipient and path, with source, delivery and combined coverage, placed
share and placement reasons. Delivery coverage requires a stored outcome
that matches the retained witness. Notice attribution requires an exact retained
routing key or notice proof. The audit counts other inputs as unattributed by
candidate notice kind, or as `unknown` if no kind survives. Tell receipt counts
include the sender kind and its authenticated service identity when recorded.
The direct peer tell census starts from confirmed physical receipts across all
recipient streams. It reports source and delivery coverage independently of
whether the filing decision ran. A missing recipient binding remains visible
as a coverage gap. The census shows retained event anchors and receipt-only
confirmation separately.
Generation-fenced queue inputs retain the queue notice ID before the first
possible paste. Earlier unstamped inputs during the Slice 1 rollout have a
separate count by notice kind, bounded by the filing and receipt-stamp rollout
times. They receive no notice coverage credit.
Operator tells and untyped
service tells have named source gaps. Ambiguous legacy suppression appears
as an evidence gap. The audit counts native startup, direct and staged spawn
pastes, and heartbeat timer witnesses separately. It includes a verified
startup for a front desk successor when the input precedes the binding swap.

## Lane subscriptions

The current front desk or operator can subscribe the primary desk to events
from an exact work lane or from every lane with a qualifying bound lead.
A lane that is not a current work lane, or a detail the kind does not allow,
is refused with `thread_subscription_invalid`.

```sh
agent-orch thread-ledger subscription set --all-led-lanes --kind tell --detail blocker --timing immediate
agent-orch thread-ledger subscription set --lane <lane-id> --kind spec_completion --timing immediate
agent-orch thread-ledger subscription list
agent-orch thread-ledger subscription remove --all-led-lanes --kind tell --detail blocker
```

The event selectors are `spec_completion`, `lane_update`, `tell` and
`notice`. The timings are `immediate`, `next_wake`, `record_only` and
`dropped`.
Use `--detail` for an exact detail. Lane updates include `lane_blocked`,
`lane_unblocked`, `milestone` and `major_decision`. The tell selector covers
blocker tells. A failure goes to the agent that gave the work and to the owner
of its lane, so there is no copy to set. `subscription set --kind failure` is
refused with `thread_subscription_kind_unavailable`. A row saved earlier can
still be listed and removed. Heartbeat failures are seatless and retain their
current route.

Eligible tells to a bound lead file using the existing sender placement. A
blocker matches when its proved recipient lane agrees with that placement.
Tells already delivered to the primary desk satisfy their own delivery.

`next_wake` is effective with the front desk digest enabled, next-wake mode
set to `on`, and its one-hour fallback configured. Each new row starts beyond
the last existing event in its source, and editing timing preserves that
cutoff. Remove takes the exact selector. Its optional timing flag restricts
removal to a row at that timing. Existing admissions keep their timing after
removal. Overlapping eligible rows admit one notice and immediate wins.
When the primary desk leads a lane, the lane owner's existing route applies.

The existing completion preference appears as an exact lane row. Its
`subscription get --event-id <lane-event-id>` read returns `pending` until
filing reaches the completion, `default` if its existing route applies, or
`subscription` with the durable notice ID. Rebuild preserves admission
decisions and their outbox records.

The daemon stores subscriptions in `v2_thread_subscriptions`. A row names
its subscriber role, explicit place selector, exact event kind and optional
detail, timing, source cutoff, setter and timestamp. The list shows the
managed desk rows and the installed defaults. Default rows name the `any`
selector for events at any placement, including unplaced events. The desk
commands manage its existing lane and all-led-lanes rows. On first start
the daemon migrates the effective stored desk rows with their cutoffs.
The original preference bytes, with absence represented as JSON null, are
kept in the `thread_subscriptions_table_v1` entry of
`v2_thread_filing_state`. A rollback to a pre-migration binary needs the
pre-migration keys restored before restart. For a rollback after desk edits,
export the current managed desk rows in the previous JSON format so those
edits remain effective. Before rolling forward again, clear the migration
marker and the superseded managed desk table rows in the same maintenance
transaction so the daemon migrates the restored preferences.

### Roll back lead subscriptions

Startup widens the subscription table once under
`thread_subscriptions_table_v2`. It adds one default `thread_lead` row for
`operator_message` with selector `any`, empty detail and immediate timing.
The `thread` selector is reserved. The subscription commands expose the
default in the list and leave the editable selectors unchanged.

Set `thread.lead.publish.mode` to `post` to stop delegation and lead replies
or `off` to stop posts too. Set `thread.delivery.lead.mode` to `off` to stop
new copies. Before downgrading, let the running ledger return all unfinished
landed delegations and verify that no held messages remain. For a binary
rollback to the preceding release, wait until every lead copy and every
return notice has landed or ended. An earlier worker cannot enforce the
generation check for returns. Stop the daemon and hold exclusive writer
custody. From the candidate's `services/chat-stream-v2` directory run the
following command with the database path and a new private export path.

```sh
python3 -m deploy.packet.subscription_rows downgrade /path/to/sessions.db /path/to/lead-rows.json
```

The command checks for unsettled copies and return notices under the
writer lock. If any remain it refuses before creating the export. Otherwise
it exports the lead rows and restores the earlier limits in one transaction.
It keeps the other rows and their order, cutoffs, lane pins, the first migration's saved values
and all delivery history. Start the earlier daemon only after success.
Starting the newer daemon again reinstalls one default lead row.

## Delivery shadow

With thread filing enabled, the observer records the resolver's decision
once per filed event subject. A filed event with no selected delivery
still has a shadow observation. The observer records the decision using
the seat bindings at observation, including the generation. Actual
delivery uses the existing paths. The desk can turn off shadow observation
without restarting the daemon.

```sh
agent-orch thread-ledger setting set thread.delivery.shadow.enabled off
agent-orch thread-ledger setting get thread.delivery.shadow.enabled
```

The setting defaults to `on`. Turning it back on resumes observation of
retained events in the active window. Thread filing and subscription
admission use their own existing setting. A restart catches up from the retained
entries, and ledger rebuild preserves earlier observations. The audit and
recorder use the event occurrence time and include the whole opening UTC
second, matching the ledger's filing boundary. Older history stays out
when a rebuild refreshes write timestamps. Shadow data
lives in `v2_thread_delivery_shadow`, separate from the derived thread
ledger. The source of truth for a historical observation is its original
record. A replay into a different database makes a new observation using
that database's current subscription rows and bindings.

`agent-orch thread-ledger audit` reports shadow coverage per recipient,
comparisons by delivery path, and usage for each installed default. A
comparison requires both the full event subject and the producer's
logical delivery ID. A delivery with several source subjects can join
each one independently. Rows with missing or unmatched keys count as
shadow only or actual only. The recipient and timing counts can overlap.
The compact output includes example IDs. Structured output includes the
disagreement classes and lane lookup differences. Tracking's repeat
escalation has its own `notice:work_item_tracking_desk` event and keeps
its backlink to the primary reminder.

## Resolver cutover

Managed desk copies and item reminders always use the rows. An addressed
blocker still reaches its named seat. Its separately subscribed desk copy
requires proved lane and recipient evidence. Next-wake desk members retain
their original delivery IDs. Item reminders resolve from the default rows.
A terminal report's synchronous child-ready notice always uses
the parent role, at the parent's current generation. A placed failure also reaches the lane owner immediately, with one
copy when the two seats coincide. A replay re-finds the report's own
notice and never queues a new one.

Subscribers choose timing from rows. A typed notice
retains a proved named recipient. A notice addressed to the desk takes its
timing from the matching desk row. Direct peer tells preserve their existing
desk admission. The former `thread.delivery.subscriptions.enabled`,
`thread.delivery.parent_report.enabled` and
`thread.delivery.subscriber_timing.enabled` keys are retired: each reads
back `on (retired)` and setting it to `off` is refused.

For the desk or a lane owner, a next-wake member rides an admitted
non-digest input to the idle current generation. A working seat’s batch
waits for the next idle input or the deadline 3,600 seconds after the
oldest member was held. The audit counts proved deadline carriers and
genuine-wake attachments separately for each subscriber. Unattempted batches follow the logical lane
through rebind. Possible input and receipt recovery keep their original
generation. If next wake is unavailable, new requests go immediately and
the decision records the requested timing and fallback reason.

Existing desk subscription commands can set a typed notice row to
`record_only` for an exact lane. The source and decision are retained
without provider input. Removing the row restores the default for new
occurrences. The lane owner's structured blocker and failure rows keep
their immediate floor.

The audit's `delivery_cutover` section compares each active admission
against its retained legacy decision; an admission whose old path is
retired counts as `retired`. Desk and inline timing admissions keep their
retained legacy decision and are compared. A batch carrier proves transport
for its exact members and does not count as a second member decision. The
retired keys cannot be turned off; a rollback relies on their stored `on`.

## Requests

A seat that needs something, or is blocked, files a request and names no
recipient. The daemon places it and delivers it from subscription rows.

```sh
agent-orch request "Need the gate slot for 1a2b3c4" [--blocked] [--lane <id> | --goal <id>]
```

The daemon authenticates the sender and files one `request` entry with
detail `blocked` or `none`. Placement follows the seat rules: the sender's
work item, then its own lane for a bound lead, then its nearest parent's place.
`--lane` or `--goal` overrides that. A goal places its lane when the goal
observation names one. An unplaced request is filed with its reason. The
request ID is the RPC request ID, so a transport replay files nothing new,
while a manual retry files a second request.

Delivery uses the resolver and the active rows, in the same transaction as
filing. The defaults are as follows:

- the lane owner gets `request:none` and `request:blocked` immediately;
- the desk gets `request:blocked` immediately;
- the lane owner is the qualifying bound lead, or the desk when the lane is
  unled or the request is unplaced.

One seat gets at most one copy. A seat never receives its own request: a
lead's request in its own lane goes to the desk. When nobody is left, the
request is filed with reason `sender_is_recipient`, `desk_unavailable` or
`rows_silenced`. An immediate decision queues one outbox row of kind
`thread_delivery`, the carrier for resolver deliveries. That row uses the
generic generation fence on `root_generation` and is never retargeted.
Its `thread_subject` files the delivery entry against the request.
`record_only` and `dropped` decisions send nothing and stay in the request
record. The owner answers the requester with an ordinary tell, and a
request has no open or closed state. The audit counts requests by
placement basis, unplaced reason, delivery role and timing, and undelivered
reason.

Requests are always on. `thread.delivery.request.enabled` is a
[fixed setting](#thread-settings).

### A lane's rows

```sh
agent-orch thread-ledger rows list --lane <id>
agent-orch thread-ledger rows set --lane <id> --kind request --detail none --timing record_only
agent-orch thread-ledger rows remove --lane <id> --kind request --detail none
```

The bound lead may manage its own lane's rows, and the desk and the
operator may manage any lane's. A row has kind `request`, an exact detail
and a timing of `immediate`, `next_wake`, `record_only` or `dropped`. The
command also accepts `failure` with detail `report` and `lane_update` with
detail `lane_blocked`. These two and the lane owner's `request:blocked` must
stay `immediate`; another timing is refused with `thread_rows_floor`. Default
rows cannot be removed.

For one event and one subscriber, a matching user-set row replaces that
subscriber's default rows, and the fastest matching user-set row wins.
Removing the row brings the default back. A row records the lead binding
(stream and generation) in place when it was set, and it applies only
while that binding leads the lane. A new lead, or a restart of the same
lead under a new generation, therefore starts from the defaults. List
shows such a row as inactive, with who set it. Setting a row on an unled
lane is refused. List marks the default that each active row overrides.

The shadow recorder copies a request's stored decision and leaves
requests out of the legacy lookup comparison.

## Desk heartbeat

The [daemon installer](../../services/chat-stream-v2/deploy/desk-heartbeat.md#automatic-observation)
schedules a check every five minutes. In `on` or `passive` the observer checks
the local desk’s transcript and pane after verifying its binding. In `off` it
only pings the daemon. It never pastes text
or sends email, even if you saved `on`. The operator or primary desk can
inspect the last live ping and up to 20 recent receipts and change the
persistent settings.

```sh
agent-orch heartbeat status
agent-orch thread-ledger setting set heartbeat.mode on
agent-orch thread-ledger setting set heartbeat.idle_minutes 60
```

A saved `off`, `on` or `passive` takes precedence. Without a saved choice,
a bound local desk gets `passive` when a version 2 or newer observer has
reported only `off` and `passive` in the last 15 minutes. Otherwise the
default is `off`. The observer never saves a choice.

The [separate timer](../../services/chat-stream-v2/deploy/desk-heartbeat.md#separately-configured-timer)
requires its own setup for pasting and email. Its idle threshold accepts
1–1440 minutes with a default of 60. It applies settings in its
next successful native loopback reply. A receipt describes the evaluation
before that reply, so the first ping from a fresh timer can have reason `off`
while the daemon mode is `on`.

In `on` the separate timer pastes an idle beat only after the same tick's daemon reply
says `on`. A cached or seeded `on` and a failed ping never paste. Such a tick
records `mode_unconfirmed`, and when the reply confirms `on` a second receipt
in the same tick records the paste.

In `passive` the separate timer never pastes. Every tick checks the local desk binding,
its generation and expiry and the native pane, and records `healthy`,
`target_invalid` or `binding_expired`. A desk bound on another host records
`coverage_unknown` and is never treated as dead. An idle healthy hour sends
nothing. Each ping reports the timer version and the modes it honors, and
setting `passive` is refused with `heartbeat_timer_upgrade_required` unless a
ping in the last 15 minutes came from a passive-capable timer. A daemon
without passive support reads a stored `passive` as `off`.

The ping reply carries `coverage` (`local`, `remote`, `unverified` or `none`),
`choice_wait`, which names an open choice that holds a queued operator message
for the current desk, and `dispatch`. While `choice_wait` is set the timer does
not paste. `dispatch` is the oldest landed operator dispatch to the current desk
generation that has no publication yet and no assistant text or tool event
from the desk since it landed. There is no age or row limit. Desk work after a
dispatch removes it from the marker, so an older dispatch never hides a newer
silent one. A dispatch is reported only while the desk has been silent since
it landed. The marker carries only the dispatch ID and delivery time. Existing
`dispatch_no_reply` and unanswered handling are unchanged.

Only the separately configured timer sends email. In `on` or `passive` it
sends one message in each case:

- two consecutive due binding refusals;
- two consecutive missed daemon pings (`daemon_unreachable`);
- the same reported dispatch still unanswered 15 minutes after delivery while the
  pane shows no running work (`dispatch_unanswered`);
- an open choice that has held a queued operator message for the local desk
  for five minutes (`choice_wait`).

Each email is keyed by its episode or dispatch and survives restarts. A
healthy check or reply clears the episode. While the daemon is missing pings,
the outage email covers binding failures. Incident receipts use the neutral
reason `incident` so a run the daemon already accepted is never changed.

`heartbeat.ping` records the current run and replays pending runs by UUID.
Only a unique live ping refreshes liveness. Rebuild uses
`v2_heartbeat_runs` for delivery entries and `v2_heartbeat_failures` for
failure entries. A confirmed paste files `delivery` with detail
`immediate`. An uncertain paste uses `record_only`. Both point to the beat
marker and use unknown placement for the seatless timer. Each email case
above opens one `failure:heartbeat` keyed by the
timer's failure ID. Mail results update that entry.

After 15 minutes since the later of daemon boot and the last unique live
ping, the daemon can queue one urgent silence notice per last ping while
the saved mode is `on` or `passive`. This desk notice is independent of
the separate timer’s paste and email. The automatic passive default alone
doesn’t enable the notice.

The same 30-second wake evaluates the configurable fleet checks. Their
`check.<key>.mode` and `check.<key>.interval_s` settings use this ledger's
setting path. See `services/chat-stream-v2/deploy/fleet-checks.md`.

## Settings and rebuild

```sh
agent-orch thread-ledger setting get thread.tags.kinds
agent-orch thread-ledger rebuild
```

### Thread settings

These settings are fixed on every installation. A read answers the value
marked retired. Setting a different value is refused with `thread_setting_retired`.
Setting the same value never replaces a saved choice.

| Key | Value |
| --- | --- |
| `thread.tags.kinds` | `goal,lane,management,idea,issue,general_question,thread` |
| `thread.tags.required` | `on` |
| `thread.append.v2.enabled` | `on` |
| `thread.filing.enabled` | `on` |
| `thread.delivery.request.enabled` | `on` |
| `thread.delivery.subscriptions.enabled` | `on` |
| `thread.delivery.parent_report.enabled` | `on` |
| `thread.delivery.subscriber_timing.enabled` | `on` |
| `thread.evolution.writes` | `off` |

A choice saved by an earlier release is ignored. It stays in the settings
store, so that release reads it again after a rollback. While the ledger is
unavailable and no kinds are saved, routing uses the built-in list without
`thread`. The four [routing defaults](../assistant.md#3-check-automatic-threads)
apply on installation and update. Each stored choice overrides its default.
Invalid stored values for these four settings count as `off`.

The default `thread.first_reply_enforcement` value of `on` requires classified
first replies on the primary assistant. Routing continues during a ledger outage. A desk warning and the
`deferred_pending` count track work until healthy startup reconciles it.
Corrections wait for recovery.

Filing advances up to 200 raw records per source per pass and checks up
to 200 waiting replies and 200 waiting answers. An idle pass checks on the
reader and skips the writer. Filing starts when the ledger first starts. It
includes records stamped in or after that UTC second and resumes from stored
positions after a restart. On first activation without a saved filing choice, the receipt cursor starts at the last
existing receipt, even if the upgrade falls in the same second.
Qualifying direct messages can have replies from before the cutoff.

Operator routes and visible publications in the primary assistant chat get
entries when reached, whether tagged or untagged. Route positions use the
durable event ID. Verdicts come from the append-only ruling audit, whose raw
rows advance the position even when a page has no verdicts. A verdict shows
the audit's author and time and the request's action and verdict.

Cards and answers come from the configured notifications database. A card
waits from its first filing until it is resolved. Waiting cards are checked
in bounded rounds, with later arrivals joining the next round. A real answer
inherits the card's live tags. Rounds start over after a restart, using the
same durable waiting cards.

Spec changes come from publisher stamps on the accepted local `main` branch
at `PENTACLE_MEMORY_ROOT`. Each stamped save produces one `spec_change` entry,
tagged with the goal in the committed spec or explicit `none`. Progress saves
and Tracking-only appends have detail `track`. Other edits have detail `save`.
The cursor holds the last first-parent position and SHA. Each pass reads at
most 200 raw commits, including unstamped and pre-cutoff commits. A read
failure leaves the cursor in place for retry while the other sources continue.

Rebuild reconstructs entries from the tag list, existing entries and reached
operator routes and visible publications, using hot and retained sources. It
swaps the entries atomically and keeps entries written after its cutoff.
Missing records keep their existing entry and gain a missing marker. A failed
source read leaves the earlier entries in place. After upgrading from the
initial ledger release, run `thread-ledger rebuild` once before reading the
coverage audit. It fills entries for untagged publications already passed by
the earlier cursor, without changing tags or filing positions.

Rebuild recovers spec change entries from their commits using the retained
subjects and tag episodes. If both an entry and its tags are lost, stop the
daemon and back up the ledger database, then clear only the memory cursor:

```sql
DELETE FROM v2_thread_filing_state
WHERE source='spec_changes' AND subject_stream='';
```

On restart, enabled filing replays accepted memory history from the original
cutoff and keeps surviving tag corrections.

An offline compaction that renumbers source rowids must clear the three
source positions before the daemon resumes. With the daemon stopped and the
database backed up, delete only these cursor rows:

```sql
DELETE FROM v2_thread_filing_state
WHERE source IN ('publications', 'receipts', 'lane_events')
  AND subject_stream='' AND subject_id='';
```

The next pass rechecks the first-enabled second and skips existing subjects.
If offline maintenance renumbers question rowids, also clear the
`questions` source position and its `question_wait` rows before resuming.
If it renumbers tell rowids, reset the `peer_tells` position to zero while
preserving the ingress activation and pending tell IDs. The next pass uses
native tell IDs to skip already stamped subjects. Preserve the durable send
receipt IDs used by receipt retention and the peer activation frontier.

## Required-tag refusals

The daemon keeps one row in `v2_thread_publication_refusals` for each
authenticated publication it refuses for missing required tags. The row has the
UTC time, request, chat, publisher seat and generation, optional dispatch, and
reason code. Retrying with tags can accept the same request key. The previous
attempt stays in the audit. The row contains no message, attachment, or link.

On the daemon host, a read-only audit can find those attempts and link them to
a later delivery by request key. Bind the UTC interval when querying the live
database.

```sql
SELECT r.refused_at, r.request_id, r.actor_stream_id, r.reason,
       p.event_id AS delivered_event_id
FROM v2_thread_publication_refusals AS r
LEFT JOIN v2_assistant_composite_publications AS p
  ON p.publication_key = r.request_id AND p.stream_id = r.stream_id
WHERE r.refused_at >= :start_utc AND r.refused_at < :end_utc
ORDER BY r.refused_at, r.id;
```

Household reminders and account login links supply a short reason and publish with `--tag
none`. A refusal is reported to the front desk and logs its error code. If a
tagged retry cannot clear a live refusal, the fault needs a fix or a release
rollback. Filing can continue.

## Rollback

Set `thread.first_reply_enforcement` to `off` first. If the daemon refuses with
`home_discussion_disable_first`, set `assistant.home.discussions` to `off` and
repeat. New inputs outside a
frozen pass use the previous reply behavior. Drain existing passes with
`pending-replies`, verify zero deferred filings and preserve replayable
receipts. Keep the receipt-aware reader through the replay window.
Keep the compatible daemon, CLI and enabled kinds in place until a reviewed
restoration of the prior tagging instruction is confirmed delivered to the
current front desk binding. Confirm its help and the daemon's guideline
delivery record for that same binding before restoring earlier settings or
binaries. The additive tag data stays in the ledger.

Retiring tagging altogether means restoring an earlier release, because the
requirement and filing are always on. Withdraw the instruction that
asks the front desk to tag publications. Wait for both lists in the audit to
empty before restoring a release that does not accept the `tags` field. A
dispatch stays open until its final publication. A classified first response cancels any queued no-reply notice for each covered dispatch.
The old daemon leaves the additive tables and all source records intact.

### Message box on Web

Home, agent chats, registered threads and saved threads use the same message
box, with the same picture button and the microphone chosen in Settings. Each
conversation has one box and one place for a pending recording. The Chat pane
owns both and refuses a second box. The first message of a new thread uses the
same box. An exact earlier source is read-only and has none.

Send takes the words out of the box at once. The draft keeps them until the
message is accepted. A saved thread or a
first message is accepted once this device has stored it. An agent chat or a
registered thread is accepted once its message row has taken the text. A
message that is not accepted puts its words back in the box, in front of
anything typed since, and the box says "Not sent" or the reason. Only a first
message without pictures stays in the box until this device has stored it. One draft gives up its messages one after
another, in the order of the taps, also after going back and reopening the
conversation. A Send that cannot line up behind the earlier one, for example
one with a picture, sends nothing and shows "Sending" until the earlier one is
settled. A second browser tab
shares the stored draft of a saved thread, and only one tab can claim a stored
revision. The draft of a registered thread is stored on this device as well. The draft
of an agent chat lives in the open page. Only a message with a new picture or
file that was sent from an agent chat is stored besides: if it did not arrive,
a reload puts its words back in the box and names the files.

A picture belongs to its draft from the moment it is picked or pasted. It stays
there when the conversation is left, also while it is still being read or a
Send with it did not go out. Pictures keep the order in which they were picked,
at most five. They live in the open page, so a reload loses the ones that were
not sent. If a Send with them was tried, the box names them afterwards, for
example "<name> was not sent". While a picture is still being read, Send sends nothing and says "Wait for the
images to finish loading before sending." Press Send again once it is read. One that cannot be read, or
not within a minute, leaves the draft with a message; the words and the other
pictures stay. A picture is not an edit of the words: one that is added while a
message is on its way belongs to the next message. The same picture picked
twice counts as two. Once a message is stored on this device, its pictures are
no longer in the draft, also when the conversation was left at that moment.

If a saved thread is open in two boxes and one has no words of its own, its Send
does not replace the words the other has stored. It shows them and says "Not sent".

An unsent draft belongs to the account that wrote it. The page asks the host for
the account once its connection is open, after a reconnect and every 30 seconds.
As soon as it knows another account, the boxes of the agent chats show that
account's drafts. The earlier ones stay in the page and are back when their
account returns. No answer changes nothing. What was written before the first
answer goes to the first account that is named. If the account changes while
the pictures of a message upload, no further picture is uploaded, the message is
not sent and it stays in its draft. A reply to a line of the assistant chat does
the same and leaves no failed row. A reply label to a thread is refused at once.
An open thread closes with its next reading, within about five seconds. A first
message closes with the next reading of the list or its next edit. The list is
read again after about five seconds, or after up to a minute in a tab that is
told of list changes. A new name on an open connection can go unnoticed for up to 30 seconds.
Until then the earlier words stay visible, and a message sent to an agent chat
goes out under the new account. A host that names no account, for example one
with several allowed logins, cannot tell them apart.

Immediately before a message goes to a registered thread, a fresh contextual
`thread.show` must name the original stream and generation as both chat and
lead. Otherwise nothing is sent, the words stay in the draft and the box says
"Not sent". The message is the same for another agent, a thread that is no
longer an open registered thread, a reading that is not valid, and another
account or connection.

A saved thread message that never left this device offers Retry and discard.
Retry keeps its request ID. With an uncertain receipt neither is offered. The
client looks up the original request, and after repeated matching unknown
results it may replay that saved frame under the same ID, as described in
[Start and settle a V2 request](#start-and-settle-a-v2-request).

### All pending on Web

Open **Threads → All pending** for every pending decision. **Needs you**
counts unanswered questions. **Review** counts ready recommendations. The
ordinary list previews two recommendations and keeps Recent and Lanes.
Expand a row to answer, or open its chat for context. Both use the same
question card and draft. Select an option, add any note, then press Send.

A recommendation appears only when the service offers a close the operator
asked to review first, a proposed return date or a merge. Check the survivor
and linked work before choosing a merge. Any words on a recommendation go
to the lead as feedback, together with the choice. They authorize no change.
**Not now** dismisses that suggestion until the facts change. **View
suggestion** reopens it in chat. **Keep open** pauses routine review.
The next accepted message or ordinary question answer resumes it. Questions
remain available and the list keeps showing the usual preview.

The scoped Web bridge sends one `thread_ledger.thread.review.answer` with
the observed revision and a stable request ID. A changed thread requires a
fresh decision. An unconfirmed answer can be retried explicitly. Suggestions
come from the contextual thread read and create no extra notification.

### Ordinary thread detail on Web

The registered Chat and ledger transcript detail show one conversation. The
**Status** button in its header opens one panel beside the conversation with
the objective, checks, result, decisions and event log. The conversation and
its draft stay mounted while the panel is open. Status reads use
`thread_ledger.thread.status` with a correlated request and the selected
ordinary thread ID. The current objective, checks, result and freshness are
independent of the descending authored event page. The decisions filter and
authored event log have independent exclusive `before` cursors; the ordinary
timeline still uses its own `after_key`. A status read that fails or is
denied shows "Status unavailable" with "Try again". Without a known save time
the "Updated" line is left out. Neither opening the panel nor reading a
source initiates a turn.

In a registered Chat, linked Home messages and publications appear in time
order alongside the native messages. They are read only. The composer still
sends to the registered chat. Only a fresh, authorized full timeline supplies
these rows. The view identifies them by source stream, kind and ID, so two
messages with the same words remain distinct. It keeps them out of the chat
store and the saved reading position.

Opening the view, returning to the foreground and reconnecting refresh the
links. The open view also checks again five seconds after each refresh. It
rechecks older loaded rows even when the thread revision stays the same.
A correction removes the withdrawn rows and closes any picture they showed.
A denied read or a lost connection clears the linked history. After a read
that only failed, for example by a timeout, the rows stay until the next read,
unless a change on the thread had put them in doubt.

A saved objective, decision or check also reads as one line in the
conversation, right after its source message: `Objective set`, `Decision`,
`Superseded`, or for a check `Met` with a tick or `Open` with a ring, then the
full saved text. Lines under one message run
in sequence order. Opening a line shows the source message's full text; a
preview row's line does not open. Lines come only from facts the client already
holds (the current values and the status pages it has loaded). The conversation
sends no status request for them, so an older fact has no line until it is held.
A check line comes only from the current values, under the message of its latest
revision; while that message is not loaded there is no line, and an older
revision never stands in for it. The Event log keeps every revision. Objective
and decision labels come from `threadFactLabels` in pentacle-chat-core. An
objective carries the same target mark on the line and in the Event log.

A saved rename reads `Renamed to <title>` with that event's own title, also in
a read-only thread. Without a usable title, or when its source is missing, it
reads `Thread renamed`.

A source link matches the original rendered occurrence by its verified
identity. A missing or unpositionable row requests a single full ordinary
`thread_ledger.timeline` entry with `anchor_key` and `limit: 1`. The response
must echo the correlation and exact tuple with a visible full body. Back
returns to the preceding filter and reading position in the panel. For registered
Chat, original saved USER request identities and daemon reply sequences bind
the rendered rows within their verified stream and generation.

An open conversation shows questions from its current contextual
`waiting_for_operator` IDs and authorized open prompt rows. A finished
thread can still have an unanswered question. It must be canonical and
unmerged, and its live `rolling.question_ids` must include that question.
Send checks the current thread and exact open `prompt.status` identity
again. Answering a question grants no permission to send a chat message.

Accepted
designs require matching `design_review` and approved `design_result`
milestones, and a unique verified catalog project retaining the revision.
On tap, the original `prompt.status` review must identify the selected thread,
project and revision. `GET /api/designs/<project>/<revision>` now includes
that specific retained revision's board IDs, titles and screen view IDs in
`designs`; the reader checks every reviewed screen before loading its exact
revision PNG. Missing or withdrawn evidence removes the link. The review is
read-only and uses the accepted revision's original screens.
