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

- 3.1.2: 2027-01-02
- 3.1.1: 2027-01-01
- 3.1.0: 2026-12-31
- 3.0.0: 2026-12-28
- 2.0.0: 2026-12-25

## Unreleased

### Chats and threads

- If a provider refuses an agent’s work in a thread, your assistant is told once, has the work reviewed independently and rules on it. Until it clears the work, the thread gets no other agent, however one is asked for. The refused agent is never resumed. Your assistant is told to ask you only if it upholds the refusal or the same work is refused again, and once more after each further refusal of that work. You can answer on the card or in a message. [How it works](services/chat-stream-v2/README.md#after-a-refusal).
- Your assistant or an agent’s lead can report a refusal that the service did not notice, with `agent-orch agent-stop report`. Your assistant rules on a refusal with `agent-orch agent-stop rule`. `agent-orch agent-stop lift` now only lifts a stop after a changed model.
- After the update, an agent that is still stopped for a refusal needs a ruling too, and its thread waits for it. Your assistant is told once more, with the command.
- When you write while an agent is saving its thread record, the agent is now told to answer you first. Before, it could repeat the save for minutes.

### Design reviews

- Comments on a design review are saved with their place on the screen, and the agent that asked reads them there. Everyone who is signed in can read and write them. They appear in the Web’s and the phone’s own updates.

### Setup and work

- On a computer with a slow name service, a new Codex agent starts as anywhere else. Before, it never got ready.
- `agent-orch spawn` ends as soon as the new agent is ready. Before, it could wait up to three minutes for an agent that was ready at once and then report an uncertain start.

## 2027-01-02

### Chats and threads

- The private start of a thread’s new agent no longer appears as the latest message in lists and chats, also when the agent runs on Codex or the start is short. Starts from before the update disappear too.
- When your assistant keeps a thread open until a date, it is no longer asked about it again every six hours. A decision an agent took from its own answer no longer counts as unfinished once later progress is saved.
- When your assistant reopens a thread with `--home-lane null`, the thread comes back without a lane, as a new thread does. The help names this choice.
- In a private thread whose agent is gone, recovering a waiting message no longer starts a new agent. It is refused like any other new start there, and the thread stays readable.
- If a provider refuses the agent for a new discussion before its thread exists, or that agent is closed, your message goes back to your assistant, which answers you. Before, it could wait without an end.
- If the agent for a new idea starts but your message does not reach it, your assistant can now answer you itself. Before, you got its acknowledgment and then nothing more.
- When you delete a thread and answer one of its questions while the Delete still waits, the thread is deleted as you asked. Before, your answer stopped the Delete. A new question or message still stops it.
- On iPhone, a build that limits its own reading of older messages loads them without the service’s limit of six pages a minute. Older builds keep the limit.
- Each open question’s lane and goal come with the lane list, so clients place a question without reading every lane.
- On Web, the row above the message box always shows how a change of a thread’s agent stands, also after a lost connection. If the answer is lost, **Try again** repeats exactly the same request with its prompt. If the change is refused, the reason stands there and your prompt is back in the picker.
- On Web, your reading place in a thread stays when its agent changes, also when fewer messages load at first.
- On Web, the page loads faster after the service restarts: it reads again only the lane on screen. Other lanes are read when you open them.
- On Web, a thread you opened before shows everything at once: messages, objective, decisions, questions and the message box. Your reading place stays. A thread opened for the first time appears in one step instead of piece by piece.

### Setup and work

- If the service refuses a model change for your assistant during startup or shutdown, the command asks you to try again later. A request that reaches the service after startup runs normally. The command checks for an unfinished change before confirming that your assistant already uses the model you chose.
- Model comparisons now show how many samples were dropped since startup and make clear that they track model choices, not delivery. A client can recognize its own thread agent change after a lost reply by reading `replacement.request_id` with the same operator login.
- A scheduled job of your assistant keeps running when its work item is parked or finished. Before, it failed at its next run. Pause or remove the job to end it. While the item’s lane is parked or closed, the job waits, as before.
- The help for `agent-orch account --timeout` shows the real waiting times. A new sign-in waits up to 415 seconds, so you no longer cut it short by trusting the help.
- The help for `agent-orch spawn --resume` names Cursor too. Reopening a closed Cursor agent already worked.
- The settings check lists the settings for videos and for keeping old chats by name, each as set or not set.
- A subscription to failures is refused, because it never delivered anything. A failure still goes to the agent that gave the work and to the owner of its lane. Rows saved earlier show as inactive and can be removed.
- When a lane setting that must stay immediate is refused, the message names the right event: a request that blocks, a report of a failure or the news that a lane is blocked.

## 2027-01-01

### Chats and threads

- Retrying the same direct message from two tabs no longer sends it twice after a minute. If the service stops before input begins, you can retry after restart. If input may have begun, the service avoids repeating it.
- When you change a thread’s agent, the request you enter appears once in the conversation after the new agent takes over. Pending replies follow the confirmed lead.
- If an update starts or the default agent changes while a thread is opening, the thread can still finish opening. If no lane fits, your assistant can leave the thread outside the existing lanes.
- A reply to a private reminder stays hidden even when delivery confirmation arrives late. Pasting the reminder yourself keeps the reply visible.
- A shared answer stays linked to both questions if the clock moves back. A lead saving an outdated completion gets the current message reference.
- Calculating time worked on lanes no longer pauses the service. A thread with a lead keeps its discussion separate from published updates.
- On iPhone, record a video with the camera and send it where [video sending is on](docs/chat_protocol.md#sending-from-the-operator). It can be up to 200 MB, about 2 minutes, and is also saved to Photos if you allow the app to save there. A video shows **Sent** once it has arrived.
- On iPhone, the list of open threads stays up to date.
- On Web, keep typing while a message is being sent. If several messages are refused, their text returns in the order you wrote it, ahead of what you typed since.
- On Web, a refused thread message returns to the right conversation after a reload or a change of agent.

### Setup and work

- On a new installation, threads your assistant opens start on Fable with Claude or Astra with Codex. Setup no longer copies your assistant’s model for them. An installation set up with 3.1.0 keeps its saved model until you [choose another](docs/assistant.md#3-check-automatic-threads).
- An item in Atlas lists the agents working right now first.
- If a thread review is missing a field or includes one that isn’t allowed, the error explains the problem. The command help now says to submit the review and change the hold in separate steps. If an agent fails to start for a new automatic thread, your assistant gets the reason when the service has one.
- The JSON output of assistant setup no longer contains `new_threads`.

## 2026-12-31

### Chats and threads

- Your assistant can send a message to one or two threads, including a new one. Each lead sees the whole message. Each lead’s answer and any requested result link back to your message in the main chat. If the result is still missing 24 hours after the first answer, your assistant takes over. Automatic handover is on by default for new installations. [Check your settings](docs/assistant.md#3-check-automatic-threads) or use [New thread](docs/thread-ledger.md#start-one-yourself).
- With automatic handover on, your assistant opens a new thread only together with its lead agent and, if you have open lanes, its [lane](docs/web_work_lanes.md). To choose the agent or model, name an available one in your message.
- In that mode, only the lead agent writes back to you in its thread. Your assistant no longer adds its own notes there or repeats the lead’s progress in the main chat. Lane updates still appear in the thread.
- In new chats and threads, agents are now asked to give every answer they can in their first reply, unless you ask for something separately or later.
- Threads no longer show “Nothing new.” and two other fixed lines after a private reminder or an agent’s own timer.
- Your assistant’s reminders now name up to five threads that have a lead but lack a lane, an objective or both.
- Look in the thread for updates posted by its lead. Standalone posts appear in the thread’s chat or, if it has none, its history. This also applies when automatic handover is off.
- Your assistant can answer if an agent stops. [Closing a thread](docs/thread-ledger.md#finish-a-discussion) passes outstanding replies and promised updates to the assistant. Without an assistant, settle these first. Work stays assigned. A new message cancels a pending close.
- Your assistant closes a thread when you clearly ask it to, or after a quiet hour when the conversation is over, even if work continues. On its own, it waits until the last answer is at least an hour old, so you have time to read it. After closure, look in the main chat for progress. The thread stays open for a reply, decision or requested follow-up due there, or if you ask the assistant to wait. After an hour without input from you, your assistant can check the conversation even if a message in the agent’s chat is still marked as waiting. A timer alone can’t close the thread.
- When a thread finishes, it leaves the open list and its view closes automatically on Web and mobile. You can’t read it or send messages until your assistant reopens it. You can ask for that even if the thread has no lane. If its agent has closed, your assistant wakes it or the reopened thread gets a new one, normally with the same model, which reads the earlier conversation first. Your unsent text stays with the thread and returns to the message box when it reopens.
- A reopened thread shows its message box again, on Web and on your phone.
- An [advisor](docs/assistant.md#supplying-assistant-guidelines) is now optional. Without one, your assistant starts agents and sends them work at once. If you’ve chosen one, your assistant asks it first, as before.
- After a computer restart, you can [start your assistant again](docs/assistant.md#if-the-assistant-stops-answering). Your chat and open threads stay.
- If a thread gets a new agent, earlier answers stay complete, including updates the previous agent brought on its own. An agent’s closing words appear in its thread.
- Repeat any request to close a thread made before the update. Reconnect your phone once for closure notices and to reload saved chats. [Status reminders](docs/thread-ledger.md#save-the-objective-and-checks) and closure notices default to on. Saved choices still apply.
- Repeated messages get separate confirmations. In older chats, a repeated short message can look unconfirmed even after it arrives.
- [Plan cards](docs/typed_question_cards.md#plans) are on by default. A changed plan gets a new question. [Cursor](docs/cursor_provider.md) is optional and off by default. It shows turn notices and the plan when available.

### Work and updates

- Atlas shows progress as soon as work starts. New visible Claude and Codex chats remind agents to claim work before editing code. `pentacle doctor` flags unclear assignments.
- For [work completed](docs/web_work_lanes.md#start-and-complete-work) on or after 2026-12-31, verify each check or waive it with a reason. Open checks on earlier work get a warning. `PENTACLE_COMPLETION_CHECKS=off` restores warnings.
- If assistant setup stops, it tells you what to do. Follow the message and run the same command again. An assistant you already have stays unchanged.
- Assistant setup uses Opus 5.6 at high effort for Claude or GPT-6.3 Astra at medium effort for Codex, unless you choose another model. On the service’s computer, setup also saves that model for the threads your assistant opens, unless you’ve already saved a choice. An upgrade doesn’t change your choice.
- To change only the assistant’s own model later, ask your assistant or [run one command](docs/assistant.md#change-the-model-later).
- Check [scheduled tasks and assistant defaults](docs/assistant.md#service-defaults). The daemon installer adds a local health check on macOS and Linux. Saved settings still apply.
- On your phone, a quiet thread can show a saved recap and the next step, if available. Code you send no longer leaves extra space below it. The app also uses clearer labels for copying messages and sharing files.
- On iPhone, saved chats no longer open as unformatted text, and they keep their thread labels. Messages you already sent no longer show as **Queued** while a chat loads.
- On iPhone, messages you send in a thread show **Queued**, **Sending** and **Sent** again.
- Video sending is off by default. [Enable it on the service](docs/chat_protocol.md#sending-from-the-operator) to send one video at a time from your iPhone photo library to your assistant or an agent. You can’t send videos from a thread’s chat or from Web.
- On Web, Send clears the box right away so you can type your next message. If a check stops a text message before it goes out, its words return ahead of anything you’ve typed since.
- On Web, a message without files that couldn’t be sent stays in its chat as **Failed sending** when you reload the page. Reloading doesn’t send it again. If a message was still on its way, the page first checks whether it arrived. Choose the round arrow (**Retry**) to send it or **×** to remove it.
- If a thread changes agents while you’re reading earlier replies, Web keeps the same reply in view when it can match it in the thread history.
- Every browser signed in to local Web can use Threads. [Unpairing](https://github.com/HJK6/pentacle-web#updating-a-previously-paired-browser) clears the old draft binding and leaves access in place.
- Clients must sign in with `hello` to receive updates. The apps already do. Updates stop at sign-out. Idle connections close after a minute without sign-in.
- Use `agent-orch prompt ask` for questions. `agent-orch notify` rejects answer buttons. `agent-orch triage scan-publish --dry-run` lists pending decisions without publishing them.

### Known limits

On Web, copy a message that couldn’t be sent before you close the browser tab.
Otherwise you can lose it. If a thread has got a new agent, open
it before you reload the page, so that the text of a failed message returns to
the box. Otherwise the message is lost. If the browser has no storage space
left, the newest unsent message may be gone after a reload.

If a failed message is shown in two copies of the same tab, or in a tab your
browser restored after a crash, press the round arrow (**Retry**) in only one of
them. If you press it in both, more than a minute apart, the message can arrive twice.

If your Web address allows only one login, an unsent message can still be there
for the next person. In every open, copied or restored Pentacle tab, wait for
sending to finish and press **×** on each failed message. Clear the site data
and close all Pentacle tabs before handing over the browser. A separate browser
profile avoids this.

In older threads, the full history can still show lines such as “Nothing new.”
that were saved before the update.

Once a thread has a new agent, messages you sent within the same second can
change places and stand above their answers. This may also affect messages you
wrote offline that were sent together on reconnect. Nothing is lost.

Web can’t send videos in 3.1. Use the iPhone app.

Changing the assistant’s model later was tested with Claude, not with a real
Codex. If the new agent can’t start after your assistant agreed to change its
model, the assistant keeps its old model and may not tell you. Ask it again or
run `agent-orch assistant model` to see which model it uses.

On the phone, a reopened thread can show an internal line from the start of its
new agent. It stays visible until a later version of the app. You can ignore it.

If you ran `agent-orch assistant authority --session-kinds none` on an earlier
version without an advisor, new work keeps waiting for one. Turning the advisor
off starts held work and delivers held messages at once, so first ask your
assistant what is still waiting. Open requests for advice stay unanswered. Then
ask it to run `agent-orch assistant authority --disable`.

If you set an advisor only through the service’s environment variable and remove
it before the service has saved any record of it, ordinary new work starts at
once without a ruling.

If you never set up an advisor and haven’t turned the advisor function off,
starting an agent with an override of a usage limit still waits.

Ten checks were not completed for this release. None was waived. They cover
renewing and recovering an operator sign-in, choosing a microphone on Web,
promise reminders on the phone, what a second person sees, approval alerts
after a new sign-in, local times in notifications, alarms on a locked phone,
sound and saving for videos from an agent, typed and spoken comments on a
report, and the waiting status of work.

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
