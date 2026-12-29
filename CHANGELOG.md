# Changelog

User-visible changes to Pentacle, newest dated section first. A heading date is
the UTC date the section was cut; a later section on the same date adds
` (2)`, ` (3)`. Stable versions and their exact commits are recorded in
`releases/manifest.json`, with the dated sections first included by each version. A section
with no user-visible change carries the single bullet `Internal changes only.`

This file starts at the release that introduced it; earlier history is not
backfilled. Changes that land between releases accumulate under `Unreleased`.

Stable versions, newest first, and the dated section each one cut (the manifest
stays authoritative; see [releasing](docs/releasing.md)):

- 3.0.0: 2026-12-28
- 2.0.0: 2026-12-25

## Unreleased

- Repeated messages now get separate delivery confirmations. In chats that started before the update, repeated short messages may still show as unconfirmed even though they arrived.

- Use `agent-orch prompt ask` for questions. `agent-orch notify` now rejects answer buttons because clients cannot display them. Informational notices say that they alert nobody. `agent-orch triage scan-publish` lists pending decisions with `--dry-run` and refuses to publish them.

- The [daemon login installer](services/chat-stream-v2/deploy/daemon/README.md) now supplies one read-only desk health timer on macOS and Linux. A local desk gets passive checks automatically. Saved choices and separately installed timers stay in place.

- Atlas follows agents working on started items even when the lane lead is resting or an assignment has ended. An assigned planner counts as the item owner in Atlas and the fleet check. `pentacle doctor` lists busy agents with unclear assignments. After three minutes the front desk gets one notice per agent run.

- The service sends updates only after sign-in, and stops them when the sign-in ends. A client that reads updates has to send `hello` first. The apps and `agent-orch` already do. A connection that neither signs in nor has a request answered is closed after a minute, but not while its request is being worked on. A satellite that is switched off sends nothing, so it now reconnects every minute.
- Cursor chats show the plan and turn notices. New sessions show when messages arrived and when work ends. An unanswered message keeps the chat open, including after a service restart.
- [Plan cards](docs/typed_question_cards.md#plans) are on by default. Read the plan on the card and answer that version. If the plan changes, you get a new question.
- A thread whose agent closed, crashed, was stopped or ran out of usage no longer waits unnoticed. Your assistant is told at once and reminded until the thread has a working agent or is finished. Your messages are kept, and while no agent leads the thread your assistant can answer them.
- Your assistant can finish a settled discussion while the work continues. It also checks once after an hour without a message or card answer from you. Agent updates leave the clock alone. Your next message resumes a discussion you chose to keep open. A timer never closes a thread.
- [Finishing a thread](docs/reference/thread-ledger.md#finish-a-thread), also with **Delete**, no longer fails because of an open question, report, promise or unanswered message. Your assistant takes those over. A finish waits only for something in progress, such as comments you have not sent, and is then tried again by itself. If something new is said first, your assistant decides again. When you asked to keep a thread open or to see the result first, your assistant's finish waits for that. Your own **Delete** does not. Your last word counts: a new message, keeping the thread open or a change of agent ends every earlier request to close it.
- Tell an agent to close the thread and itself, and one request does both. Its last answer is saved first.
- An answer counts only for the messages the agent received and answered while it led the thread, also after a change of agent. In doubt a message stays open.
- **Existing threads.** The new finish rules apply after the update. An earlier request to close a thread no longer counts. Ask again. Without an assistant, a thread with something open still cannot be finished. Two settings are now on unless you saved a choice: an agent is reminded once of a message it left without a saved decision or a mark, in place of the reminder to update its status card, and a thread your assistant closes shows one line in its lane and on your phone. If the close check is already on, the rolling review starts too. A saved `off` stays off. To switch the two off, run `agent-orch thread-ledger setting set thread.close.notice off` and the same for `thread.status.enforcement.enabled`. If the service refuses, first switch off what it names, `thread.review.rolling` or `thread.close.check`.
- The desk answers [Home messages](docs/reference/thread-ledger.md#hand-a-home-message-to-its-threads-lead) by default. If you saved a routing mode, the service keeps using it.
- Check the [assistant defaults](docs/assistant.md#service-defaults) after an update. By default, the desk must name a thread or give a reason when it starts an agent. Fleet checks and ordinary error alerts start with a bound desk unless you turned them off.
- Atlas shows a goal as moving as soon as one of its items has started, also before the goal has a lead.
- New Claude and Codex chats put their work item in progress and assign it to themselves before they build. An item that the agent of an open thread is working on is no longer reported as unattended.
- [Completing a work item](process/README.md#create-a-spec) needs every acceptance check ticked, or waived with a reason. This holds for items completed from 2026-12-31 on, older ones only warn. `PENTACLE_COMPLETION_CHECKS=off` turns it off.

## 2026-12-28

### Keep a conversation going

- [Start a thread](docs/thread-ledger.md) on Web or phone without setting up an assistant. Choose a provider and model, send a message and open the same thread again later.
- Use **Swap model** to switch models or accounts, or to replace an agent that stopped responding. The new agent takes over after it confirms the change. Earlier replies stay in order, and you can keep writing in the same thread.
- **Rename** changes the thread title. **Delete** archives the thread and keeps its history readable. You can reopen it later. An agent with other work stays open.
- Reply from Home to see the exchange in both Home and the thread. A reply you write inside a thread stays there. You can follow the status of a question and see which agent is answering.

### Find what needs your attention

- On Web, open **Threads → All pending** for unanswered questions and suggestions to close, defer or combine threads. You can add a note to your choices before sending.
- Read a thread recap alongside the original messages. Open a summary to see the full text, or trace a decision back to the message it came from.
- Web keeps your draft when a question moves. If a thread fails to load, Web retries without clearing the conversation. When you switch accounts, the previous account’s unsent text and pictures stay out of view.
- Play, seek through or save a video from a conversation. Open a picture at full size before answering a question.

### Install or upgrade

- Pentacle Web now runs from [its own repository](https://github.com/HJK6/pentacle-web). The [Quick start](README.md#quick-start) installs the matching version and shows you how to pair a local browser.
- **Upgrading from 2.0.0?** Read the [upgrade guide](UPGRADE.md) before stopping either service. Keep your login, configuration and database backups. Your saved thread settings carry over.
- Setup and upgrades include the shared instructions for assistants, advisors and planners. Private preferences stay separate. You can [turn on automatic threads](docs/assistant.md#supplying-assistant-guidelines) if you want your assistant to organize new ideas.
- Revoking a device’s login also ends its access to threads on open connections. Installations that enable [phone-only viewing](docs/REMOTE_AUTH.md#phone-only-secret-viewing) can limit which secrets a phone may display.

## 2026-12-25

- Publish a design again after a tool update: Chrome and WebKit are compared only for screens whose prepared page, viewport or ready selector changed, so an older unchanged screen no longer stops a publication. `design-library.cjs parity` lists every screen of a revision that the two engines place differently. See [Design library](docs/design-library.md#prepare-and-publish).
- Home, agent chats, registered threads and saved threads on the web use the same message box, with the same picture button and the microphone chosen in Settings. The words stay in the box until the message is accepted, and one draft sends one message at a time, also after you go back. Before a message goes to a registered thread, the page checks that the thread still has the same agent. If not, nothing is sent and the draft stays.
- Write in a finished thread on the web as in any other: Send continues that thread and opens it again. If the thread just changed, the message is submitted once more by itself and still taken once. If that fails too, or the answer was lost and nothing was saved, the words come back with Resume if you can write there. Older phone apps still ask for a destination.
- Tapping a thread label in the assistant chat on the web, or Open Threads on a question, opens the thread list again. The same tap closed it at once.
- A voice message on the web no longer starts in a page nobody sees. If the page is hidden, or the message box closed, while the microphone is still starting, the microphone closes at once and nothing is recorded. The box says so when you come back.
- Feedback, a rejection's reason and a report comment spoken on the web follow the same rule. Hiding the page while you speak ends the recording and puts your words behind the typed text. Nothing is sent until you send it.
- The microphone of a feedback, reason or comment box on the web closes within two seconds when the box is no longer on screen, for example because you left its lane, spec page or thread. The recording is thrown away and the typed text stays. The microphone stayed open before.
- The web records one thing at a time. The microphone you tap last records, also when a chat message was still taking it over; two recordings could run at once before. Tapping a second box throws the first recording away and keeps its typed text. Words already being transcribed still reach their own box.
- A comment on an older report that is saved late on the web no longer ends a new recording, or closes or empties another comment you opened for editing. Speaking while you edit a comment and pressing Save changes that comment; it added a new one before.
- A voice message in the assistant chat on the web that is stopped but not sent yet stays, with Retry and discard, when you leave the chat or tap Reply on a line. It was lost before.
- Send a reply from the assistant chat on the web as a message in that chat, with words, pictures or voice, when the daemon offers `home_direct_reply_v1`. The thread's lead still gets it. A refused reply stays in the assistant chat with Retry. Without a connection nothing is sent and the words stay. Without the capability replies go straight to the thread as before.
- Close the reply label in the assistant chat on the web once its message is on its way. The assistant composer comes back with its own draft, and a second tap on Send does not reach it. Words or pictures added after the tap keep the label open. If the reply fails or stays unclear, a line at the assistant composer says to check delivery in the thread until it gets through.
- Open the web page faster on a slow connection: a first visit downloads about a third less, because the scripts are minified and the terminal's code loads when a terminal is first opened. See [the workspace](docs/WEB_NEXT.md#chat-history-and-message-formatting).
- An open dashboard board on the web stays up to date. A board with a refresh interval gets its data when it opens and again at that interval, counted from the last answer, and keeps what it shows when an update fails. A newly published version replaces the open one without opening the menu, and waits while you type in the board or have just used it. After two failed updates in a row a line above the board says it was not updated. See [Runtime catalog](docs/dashboards_view.md#runtime-catalog).

- Remove the progress ring from the thread Status button and Status view. An event row shows its kind and time on one line, an objective has a target mark, and an unknown message count is no longer printed.

- Start a Claude seat without its account's connectors with `agent-orch spawn --no-connectors`: no mail, chat, files, calendar or other connector, and no web search or fetch. The option stays through resumes, handoffs and child seats. Such a seat can start only Claude seats, cannot create a schedule, cannot create or edit a recurring rule and cannot become the front desk or the ruling authority; the option does not work with `--at`, `--delay` or recurring rules. It is not a sandbox: the seat still runs commands. It needs Claude Code 2.1.321 or newer on the target. Close these seats before going back to an older daemon. See [seats without account tools](services/agent-orch/README.md#start-a-claude-seat-without-account-tools).

- Install a stable release: the README quick start now selects the latest stable commit from the release list and stops with a message when none is published, and `UPGRADE.md` block 1 stops the same way without touching an earlier helper. `pentacle doctor` reports a web host with sign-in on as a warning that web health and version are unverified, accepts a launchd or systemd daemon unit that names this checkout's daemon by absolute path without a working directory, checks daemon requirements in an interpreter without pip, and gives the Node package listing two minutes before it reports packages unmet. Report install problems with the new issue template and `bin/pentacle doctor --json`. See [releasing](docs/releasing.md).

- Start Cursor chats with Cursor's 15 December release. It ends its answer with an invisible terminal sign that Pentacle took for an error.

- Keep an urgent message to a Cursor chat whole. It arrived with a stray `[200~`, and its first line was sent on its own.

- Start, use, stop, close and resume Cursor chats: New chat on Web lists Cursor (the model chip reads Cursor Auto), a refused start reads a plain sentence and a changed retry is a fresh attempt, Stop interrupts a running Cursor turn, `agent-orch spawn --provider cursor --resume <session id> --top-level` reopens a closed Cursor chat on its original stream, `agent-orch inspect --json` shows the Cursor token counts, and each start shows the Cursor plan. The phone lists Cursor when it asks with `accept_providers`. New thread does not offer Cursor. See [Cursor](docs/cursor_provider.md), including setting up another machine.

- Retire classic web and its popout windows. Open Pentacle at `/`. Catalog boards that require additional host actions are unavailable on web. Their adapters and data are preserved. See [Web](docs/WEB_NEXT.md).

- Open a design review in Design as its own screens: a Design address may carry `?set=` with up to twelve screens, the Questions card opens its review that way, and the review is approved or sent back from a bar under its screens. Design's Home starts with the reviews that are waiting, and on a phone a board of more than 24 screens in sections opens as its list of sections. See [Design in the new web](docs/WEB_NEXT.md).

- Read the thread names and colors of loaded chat rows in one small answer with `thread_ledger.labels.read`, offered as `thread_labels_v1`, and hear about a rename or a move to another lane. Rows of the thread overview name a lead that qualifies as `qualified_lead`. See [Read the ledger](docs/reference/thread-ledger.md#read-the-ledger).

- Follow lane changes across devices with the [lane updates feed](services/chat-stream-v2/docs/work-lanes.md#lane-updates-and-shared-seen-marks). Clients that opt into `work_lane_updates_v1` share seen marks and get goal estimates. Read the feed with `agent-orch work-lane updates --json`.

- Draw the new web Lanes card as the phone draws lanes: a line of counts, a map of projects and lanes, lane cards grouped under their project, and a lane's page as one road of goals, with the phone's motion between levels. The card is 480 px wide and opens by itself on a window of 1108 px (1048 px with the rail on top). See [the lanes card](docs/reference/web_work_lanes.md#the-lanes-card-in-the-new-web).
- Show the latest observed tool category and its time on session rows as `last_tool_activity` (`read`, `search`, `edit`, `command` or `tool`). Mobile summary rows omit it. [Protocol changes within version 2](docs/chat_protocol.md#protocol-versions)
- Tell phones which messages to the assistant failed or have an unconfirmed delivery. A mobile summary client that offers `assistant_input_results_v1` gets them as `assistant_input_results` until a final answer is visible; other clients see no change. [Protocol changes within version 2](docs/chat_protocol.md#protocol-versions)
- Restore a lost ruling authority even when its lead role's item is outside `in_progress` and the repo is at its work-in-progress cap; the replacement no longer fails `wip_cap_exceeded`, and one with no recorded spec starts unassigned instead of taking the front desk's specs. Every other lead spawn is still capped. See [automatic restore of the ruling authority](docs/reference/assistant.md#automatic-restore-of-the-ruling-authority).
- A guarded start for another machine (`spawn --question-id --host`, or a guarded `schedule.insert`) that its question already refuses is answered `question_pending`, `question_denied` or the question's error without contacting that machine, so an offline machine no longer hides the answer behind `host_offline`. The first request still checks the machine before it binds, a work lane refusal still comes first, and a resume keeps the old order. With several errors, a local one is now reported before `host_offline`. See [starts on another machine](services/chat-stream-v2/docs/question-guard.md#starts-on-another-machine).
- A start held on a question (`spawn --question-id`) is permitted for exactly the request that was bound: a retry that changes any spawn option such as `--cwd`, `--account`, `--visibility`, `--resume` or `--lane-id`, the permit option or token, or that comes from another seat is refused `question_guard_conflict`, and an empty question or guard term is refused instead of starting unguarded. A direct start bound before this change must be asked again. See [guarded starts](services/agent-orch/README.md#chat-answers-and-guarded-starts).
- End committed deliveries that never prove arrival: after 30 minutes an outbox notice, managed desk copy, standalone `tell` or standalone `send` (shown by `agent-orch ledger get` and `agent-orch send-receipt`) settles as `unproved_after_deadline` without resending, and proof that arrives later is recorded as `late_proof`, and the sender (or parent, for a report) gets one outcome notice for each failed notice. List them with `agent-orch thread-ledger audit --outbox`. See the [daemon README](services/chat-stream-v2/README.md#proof-pending-settlement).
- Change another seat's title, visibility, status card or `lead` role, or name it as a spawn parent, only as that seat, its parent, the front desk or the operator; anyone else gets `seat_mutation_unauthorized`. A report is accepted only from its own verified seat (or the operator) and otherwise refused `report_unauthorized`. See [seat mutation authority](services/agent-orch/README.md#seat-mutation-authority).
- Let the lane lead adjudicate any QA commission on its spec, and the front desk or operator rule with `agent-orch spec-issue adjudicate --ruling <id>`; `spec-issue show` lists the recorded rulings. See [QA dispatch counter](docs/qa-dispatch-counter.md).
- Refuse a daemon release while a hold, gate lease, screen lease or spawn freeze is live, unless `--override-windows "<reason>"` is given; the override is recorded and raises one error fact. List the live windows with `agent-orch restart-windows`. See [plain daemon release](docs/plain_daemon_release.md#restart-windows).
- Keep a running `agent-orch gate run` command alive however long the store stays busy; only the daemon ending the run, the command bound or an interrupt stops it. See [gate runner](docs/gate_queue.md).
- A seat handoff now carries the retiring seat's unclaimed queued notices and live advisory holds to the successor; the spawn reply reports `notices_moved` and `holds_moved`. Closing a seat releases its advisory holds as `holder_closed`, and host transfer moves them. Gate and screen-contention notices for the front desk follow a desk rebind.
- Alert the desk once when the thread ledger fails to start or a long-running daemon task stops before shutdown, and close the ledger alert when a later boot starts it. Request entries show their delivery decisions as soon as they are filed, and `agent-orch thread-ledger timeline --after-key` pages across entries that share a timestamp. See the [thread ledger guide](docs/reference/thread-ledger.md).
- Start account seats on WSL hosts without a Windows-interop stall: seats and account checks there get a live `WSL_INTEROP`, and a launch waits for at most the one account check already running on its host. See [provider accounts](docs/provider_accounts.md).
- Open Questions on the web as a card beside the chat, in the Lanes seat. It lists the waiting questions by title, shows one at a time, and draws each typed question as its card: its kind, details, the recommended answer, and a design review that opens the design beside it.
- Let an agent send a card kind and structured details with a question (`agent-orch prompt ask --kind`, `--card-file`, `--kind review`), delivered to clients with every answer path unchanged, and tell the asking seat when a question is snoozed to a new time. See [typed question cards](docs/typed_question_cards.md).

## 2026-12-12

- Keep queued gates running through brief store read timeouts. If retries run out, `agent-orch gate run` reports which step failed.
- Enable bare management, idea and issue tags for assistant publications and direct-chat corrections. Flag a missing place with a one-line reason and find it in the [thread ledger audit](docs/reference/thread-ledger.md).

## 2026-12-05 (3)

- Read coordination token use, reply times, likely corrections and late promises for a UTC window with `agent-orch usage scorecard`.

## 2026-12-05 (2)

- Household due reminders and account login links publish when tags are required. Household reminder failure records include the daemon's refusal code when available.
- The daemon records attempts refused for missing tags. Automated reminder and account-login publishers alert the front desk when a publication fails.

## 2026-12-05

- Tag assistant publications with goals or lanes. Use `agent-orch thread-ledger` to correct tags, browse timelines, audit gaps, and read goal or lane briefs. [Thread ledger](docs/reference/thread-ledger.md)

## 2026-12-03 (2)

- Require a working item before a direct commission, assignment or attachment adds a seat.
- Require a reason for manual work-lane state changes and retire lane-owner confirmations.
- Distinguish goal-derived membership omissions from cross-lane conflicts and refuse duplicate open lane titles on adoption.

## 2026-12-03

- Pause lanes when their work stops and resume them when work starts. Show which items have attending leads, send hourly notices for continuing item problems, and carry open child seats to the front desk when their parent closes.

- Label chat history replies with the session generation they were read from, and session rows with the durable sequence of the message their preview shows. [Protocol changes within version 2](docs/chat_protocol.md#protocol-versions)

- Keep remote provider spawns available while a healthy satellite processes its next heartbeat. The last completed heartbeat still expires after 120 seconds.

- Refuse placeholder final reports: a done, error or aborted report needs a 20+ character summary and a 4+ character next action, and a done report with no findings sets `"no_findings": true`. Every refused report ends with a `REJECTED: <field>: <detail>` line.
- Let the front desk send `started`, `change` and `other` notes (`other` with a logged `--why` reason, one `started` or `change` per record per day), and wake it at once for tells from a chat the operator is working in.
- Let a seat acquire and clear one maintenance hold with a server-verified operator dispatch and advisor ruling, without operator privileges.

- Add stable release records and tools for checking and updating a single-user install.
- Show each saved account repin attempt's park reason and host receipt codes in front desk account status, including settled attempts.

## 2026-11-14

- Let agents request their own context compaction with `agent-orch compact`, submitting immediately through ordinary provider input without interrupting the current turn.

## 2026-11-13

- Reduce idle transcript identity probes while retaining fresh checks before reads and appends, with an opt-out switch and minute intake timing summaries.

## 2026-11-12

- Use ordinary daemon releases with automatic restoration on failed serving proof, report later check failures without rollback, and run the deployed release checks nightly.
- Require a dedicated live non-FD lane lead for active work, safe drained holds and succession, and show actual work by any assigned agent beyond preview caps.
- Add source-backed checkpoint detail, full-membership visibility counts, goal prose and current-checkpoint validation for new implementation readiness reports.

- 2026-11-07: Electron desktop app removed.

### Added

- README rewritten around the control-plane overview: tagline, core principles, a layer table of how Pentacle fits together, and a shorter quick start.
- Select a named provider account across launches, schedules, recovery, desktop/web controls, and smoke/deploy callers while preserving host defaults and session bindings.
- Cursor CLI seats with the existing provider picker, queued terminal input, streamed chat/tool events, and pinned-release admission checks.

### Fixed

- Coordinated preparation accepts a qualified plain-deployed prior with verified receipt ancestry.
- Coordinated deployment preparation resolves smoke helper imports without a custom Python path.
- New Chat lists healthy accounts with configurable labels, preselects the host default without a duplicate option, and retains account choice across late catalog responses.

### Removed

- Settings no longer shows the provider re-login controls, and the `provider-relogin:*` web socket and desktop IPC channels are gone; a rebuilt flow is tracked as `spec_pentacle__provider_relogin_flow_validation_2026_09`. Daemon account health and `agent-orch account relogin` are unchanged.

## 2026-11-02

### Added

- Opt-in release seam admission unions installed baselines, rejects stale or incomplete proof, and keeps affected canary invocation and verdict scopes aligned. One finite client wire/render/model tuple is registered; other surfaces remain unqualified.
- Advisory change-to-test reports name affected boundaries, existing test targets and coverage gaps without changing required gates.
- Installations can hide whole providers from advertised New Chat choices with empty `available_models` lists; web respects visibility and saved-choice fallbacks while explicit launches stay compatible. Legacy mobile UI support requires a later app release.
- Daemon stats show current admission usage and held verbs with opaque holder ids; diagnostic reads have isolated bounded capacity that cannot consume ping credits.
- Front-desk account health revalidation with an exact native identity proof, revision fence and durable audit receipt; ordinary probes keep existing health flags.

### Fixed

- The literal `assistant` CLI destination reaches the current assistant when the daemon also has a configured assistant name.
- Saved assistant composite chats keep their pane and conversation after a web reload.
- Initial CLI pin readiness excludes verified closed or missing input holders while preserving live and unknown obligations; durable tell custody prevents promotion across an unrecorded paste.
- Same-ID tell retries can settle late native input proof without sending the message again; missing or ambiguous original proof stays pending.
- The front-desk seat now stays hidden through every handoff, resume, restore and rebind: the daemon hides the bound seat and any parentless seat carrying the configured recovery work item, and a hidden qualified front-desk seat may rebind the primary assistant.
- Long assistant message text wraps within the chat width; image paste keeps accompanying text and uses the existing attachment preview and send flow.
- Existing unbound sessions keep accepting input before the first fleet CLI pin; initialized or inconsistent pin state still refuses that input.
- Initial fleet CLI pin activation prepares and proves every serving home before enforcing the pair, preserving compatible running seats. Home-scoped maintenance fences survive restarts and expiry, with authenticated proof-backed recovery and managed launcher attribution.
- Oversized retained exchange receipts no longer crash daemon startup; repair processes each oversized receipt in its own checkpointed transaction.
- Assistant backing sessions stay out of the normal chat list across spawn, resume and recovery while their composite chat remains available.
- Central Codex usage collection follows the host's healthy default account after account switches and redeploys, retaining stale data honestly when the default is unavailable.

- New image sends with decomposed Unicode captions retain their caption and image after chat reload.

- Web page-load reads leave request capacity for image uploads; queued user actions take priority over background reads, and image uploads verify the complete file digest before reporting success.

- Image sends with canonically equivalent Unicode captions reconcile into one caption and image bubble even when the native echo arrives before the send result, instead of leaving a second row marked sending.
- Discarded voice transcriptions no longer block image uploads or ordinary chat controls. Busy uploads and voice takes show readable errors and keep unsent content for a manual retry.
- Repair-review reports can explicitly bind their typed commission message id, preserving distinct reject counts when reports use message 0.
- Claude account probes wait for native cache refresh eligibility; stale usage no longer marks a verified account as an identity conflict.

## 2026-10-23 (3)

### Added

- Optional local Gemini CLI sessions, native recording ingest and prompt-submission predicates, contributed by @Rohan-Juneja. Setup and compatibility limits are documented in `docs/gemini_provider.md`; validation uses fixtures and a fake provider, with live Gemini compatibility unverified.

## 2026-10-23 (2)

### Added

- Work ownership reports flag unattended implementation and include cached disposition context when a commissioned agent finishes.

## 2026-10-23

### Added

- Optional named provider accounts add explicit spawn selection, per-host defaults, account usage and targeted re-login; disabled by default.

### Changed

- Agent chats send normally from the composer. Queued messages show their delivery state with a Send now action that interrupts the current turn without sending the message twice; the Queue/Steer chooser is removed.

## 2026-10-21

### Added

- Chat daemon: sends from configured desk credentials are labelled `[from <desk>]`, so desk traffic is attributable and each desk can be revoked on its own.

### Changed

- Web host in token mode: WebSocket upgrades must come from the host's own origin (or carry none from a local client). Repeated failed logins from one peer back off, and the README recommends a generated token.

### Fixed

- Chat daemon: a new seat whose first prompt was delivered while the event store was briefly unreadable is no longer left in `starting` or marked as never started.

## 2026-10-20 (2)

### Added

- Steer now, Queue and a Stop control that stays visible on agent chats while the agent works (web and desktop). Steer now interrupts the current turn and sends your message at once; Queue runs it after the turn. The assistant composite chat is unchanged.
- Recurring schedules: durable agent-orch rules with an explicit time zone (`agent-orch schedule recurring ...`), listed in a Scheduled section in the web and desktop sidebar, where a rule can be paused, resumed and edited.

## 2026-10-20

### Added

- This changelog. Release promotion now refuses a candidate whose changelog was not cut for it.
