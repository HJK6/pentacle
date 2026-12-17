# Pentacle Web chat UI shared core

The browser chat surface is organized around a small shared state contract. The renderer owns DOM presentation and host integration; a pure store owns normalized session state, transcript rows, optimistic sends, and reconnect reconciliation.

## Boundaries

| Layer | Public responsibility |
|---|---|
| transport adapter | opens the websocket and forwards typed frames |
| store controller | applies snapshots/events and exposes selectors |
| view helpers | derive display rows, status labels, and question payloads |
| renderer | mounts HTML, handles user input, and emits accessibility state |
| host adapter | supplies configuration, theme, and the WebSocket RPC bridge |

`renderer/web_cc.js` supplies `window.cc` over the same-origin `/cc`
WebSocket. The Node web host uses `main/cc_handlers.js` and a shared daemon
connection; the browser does not read the host credential file.

The store must not read the DOM or a private filesystem. The renderer must not reach into the daemon's database. This separation makes reducer tests deterministic and lets a fixture transport drive the same UI as a real websocket.

## State model

The public state contains:

- session summaries keyed by stream id;
- transcript rows in oldest-to-newest order;
- working and connection status;
- question payloads and draft answers;
- optimistic sends keyed by stable optimistic id and request id; and
- bounded diagnostics suitable for local tests.

Runtime text is treated as untrusted input. HTML helpers escape text, links accept only `http` or `https`, and attachments carry metadata rather than file contents.

## Send lifecycle

An optimistic send starts as `queued`, becomes `dispatched` after the transport accepts it, and ends as `acked`, `echoed`, or `failed`. A reconnect may replay only explicitly retry-safe survivors with the original request id. A brief normal daemon restart can recover an eligible send under its original IDs after authenticated readiness; unresolved ambiguous sends remain visible for explicit recovery. An explicit retry creates a new request id.

## Composer modes on agent chats

The composer sends normally with Enter, Alt+Enter or Send, including while the agent works. The provider owns any native queue; there is no Queue/Steer chooser. Shift+Enter inserts a newline. Stop stays beside Send while a non-composite agent works, even with a draft.

Rows show sending until receipt proof arrives. A genuine `provider_queued` receipt shows Queued; a local working hint does not establish native queueing. Qualified queued rows offer Send now through a separate receipt/generation-bound bridge. Pending actions coalesce; a native echo arriving before the callback prevents dispatch. The queued action never sends a replacement original or clears the web draft. Normal receipt/native proof controls Sent, independently of control acknowledgement or model completion.

The daemon selects the pinned native Claude shortcut or exact-turn Codex interruption/ordinary-continue route described in [chat protocol](chat_protocol.md#session-interrupt). Nonempty/unproven native drafts, unqualified versions and unbound legacy queues fail closed. No persistent unavailable label/reason is rendered. Explicit Stop keeps its generation fence and cancels pending continuation; agent urgency and new-message operator urgency stripping remain unchanged. Composite chats have no queued acceleration or Stop. Old operator tabs require the deployment's authorized refresh/closure disposition.

## Transcript rendering

The view receives a bounded window of rows and renders content-bearing DOM elements. A paint proof should assert the row kind and a bounded text prefix, not merely that a transport event arrived. Question controls are generated from the parsed payload, use accessible labels, and submit one deterministic answer object.

Reply buttons are an opt-in transcript affordance. The renderer suppresses them for assistant composites identified by daemon metadata while preserving opted-in behavior on other streams; this presentation rule does not change reply correlation or send semantics.

The latest user row derives a receipt caption from its correlated durable echo (see the send-receipt design note): a committed-but-unconfirmed receipt reads Sent once the echo has bound, never sticking at Sending. An attachment send's server echo is the daemon's agent-facing wrapper text (`Look at the image file at <path>, then respond…`), not the operator caption; the reducer correlates that wrapper to the optimistic row by its embedded attachment keys and keeps the operator caption as the rendered text across the live, snapshot, and duplicate-replay reconcile paths, so one caption bubble renders rather than a second wrapper row.

Operator USER rows with client origin, an optimistic id, or structured provenance stay visible even when their text matches a Codex starter suggestion. Only legacy rows without that provenance use the starter-suggestion filter, consistently across live events, history, snapshots, rendering and diagnostics. Helper-shaped USER summaries can update the sidebar preview; transient noise remains suppressed.

### Times in the viewing device's zone

Every time the transcript shows is in the zone of the device viewing it, with no setting: clocks, minute dividers and relative labels use the Intl default zone, and `localizeUtcInText` (`pentacle-chat-core/src/services/utcProse.ts`) rewrites unambiguous UTC times in message text (`2026-12-14T18:30:00Z`, `18:30 UTC`, `18:30Z`) to that zone, for example `12:30 PM CST`. It runs only when the caller passes the message's own timestamp as context; a missing or invalid context means no rewrite. A time without a date resolves against the message's UTC date, so near UTC midnight it can land on the adjacent day. A date is added when the device-zone day differs from the message's day. Fenced code, inline code, URLs and `data-copy-text` keep the original UTC text. A written month-name date and a UTC clock in the same text piece are one instant, and the whole phrase is rewritten with its date always shown: `Dec 15 at 02:00 UTC` reads `Dec 14, 8:00 PM CST` in Chicago and `Dec 15, 7:30 AM GMT+5:30` in Kolkata. Accepted dates are `Dec 15`, `Dec. 15`, `December 15th`, `15 Dec`, `15th of December`, each with an optional year (`Dec 15, 2026`, `15 Dec 2026`, shown again in the output) and an optional leading weekday (`Tue Dec 15`, `Tuesday, 15 Dec`, shown as the device-zone weekday); the date and clock are joined by a space, a comma, `at` or `@`. A range on that date (`Dec 15 02:00–03:00 UTC`, `Dec 15 at 02:00 UTC to 03:00 UTC`) converts both ends, an end earlier than the start being the next UTC day; a phrase whose range ends in a bare clock is left alone. A range with no date whose last end carries the marker converts both ends on the same day rule a single bare clock uses (`15:00–16:00Z` reads `9:00 AM CST–10:00 AM CST` in Chicago on the message's day); the first end may carry its own marker or none (`15:00Z-16:00Z`, `15:00 UTC to 16:00 UTC`), the connectors are the dated ranges' (`–`, `—`, `-`, `--`, `~`, `→`, `to`, `until`, `till`, `through`, `thru`), an end earlier than the start is the next UTC day, the start shows a date when its device-zone day is not the message's and the end only when its day differs from the start's (as on a dated range), and every guard below (relative day or weekday, written or numeric date, a date phrase earlier on the line, code, an offset) applies to it as it does to a single clock. A missing year is the year that puts the date nearest the message, so a `Jan 1` written on Dec 31 is next year; a date that exists in none of the message's year and the years either side of it (`Feb 29` with no leap year among them) is left alone. A weekday that does not match the written date, or a relative day or weekday elsewhere in the 30 characters before the phrase (`tomorrow, Dec 15 at 02:00 UTC`, including an earlier inline node), leaves the phrase as written. An ISO date with a space or `T` before the time (`2026-12-15 02:00 UTC`) converts as one instant; a weekday written right before it is checked and rewritten with it (`Tue 2026-12-15T02:00Z` → `Mon, Dec 14, 8:00 PM CST`). A marked clock later on the same line than a written-date phrase, however long the phrase, is either that phrase's range end or stays as written (`Dec 15 at 02:00 UTC, then 03:00 UTC` keeps `03:00 UTC`), even with a code span, URL or earlier inline node between them; it is never converted against the message date. Other forms that could pair a written day with a shifted time are left exactly as written: a clock after a numeric or hyphenated date (`15-12-2026 02:00 UTC`, `12/15 02:00 UTC`, `2026.12.15 02:00 UTC`, `15-Dec-2026 02:00 UTC`, `2026-12-15 at 02:00 UTC`, `the 15th`, `20261215`), a relative day or bare weekday (`tomorrow 02:00 UTC`, `Tue 02:00 UTC`), a range whose last end is unmarked (`18:00–19:00`, also when its first end is marked: `18:00Z–19:00`) or joined by `and` (`between 18:00 and 19:00 UTC`), and an explicit offset written in the same text piece as the clock (`UTC+5`, `UTC +5`). An offset that sits in a following inline node (`**10:00 UTC** +5`) is not seen and the clock is converted. The check looks at the last 30 characters before the clock, back to the last line break. The renderer passes the plain text of the earlier sibling inline nodes, so a date or range start in a bold, italic, code or link node is seen; a phrase split across nodes (`Dec 15 at **02:00 UTC**`, `**Dec 15** 02:00 UTC`) stays as written because the earlier node cannot be rewritten, while `**Dec 15 at 02:00 UTC**` converts. In a table, a cell sees the date-like earlier cells of its row, and earlier cells ending in a bare clock, as text before it, joined by an en dash, however long the cells between them are, so `| Dec 15 | Deploy payments service | 02:00 UTC |` stays as written (converting only the time cell would show two different days in one row); separate rows and separate paragraphs and list items do not see each other. The renderer applies it to assistant message text, plain user message text, lane-update summaries and the subagent summary line. Question cards use this same function and no converter of their own: the card's title, body, block text, deadline, and option labels and descriptions are passed through `localizeUtcInText` with the card's own `created_at` as context (`pentacle-chat-core/src/services/questionCardTime.ts` only finds those texts), on the card and on the Questions list rows, so a card reads exactly as the same words would in chat; an option's `value` and everything stored or sent stay as delivered, and the card's length limits are checked on the words as delivered. Structured question answers, lane-update titles, tool output and code disclosures are never rewritten. Formatters are built per call (a question card's texts share one set through `utcLocalizer`), not cached, so a device that changes zone shows the new zone on the next render; bubbles already on screen update on their next render or reload. The optional `timeZone` argument exists for tests only.

### Lazy history recovery

A chat slot fetches recent history on demand. A failed fetch or a completed fetch that leaves no transcript rows retries after 1, 2, 4, 8 and 16 seconds while the slot remains on that stream and the host is connected. Switching streams, leaving chat, disconnecting or a successful load with rows cancels stale work; reconnect loads the active slots again. Retry starts a new budget.

The slot shows “Loading messages…” while retries remain. After the budget, a successful empty fetch shows “No messages yet.” and a failed fetch shows “Messages could not be loaded.”; both offer Retry. This status remains visible above durable answered-question groups until ordinary transcript rows arrive. Diagnostic console records use subsystem `chat_history` and the transcript-collapse bug reference.

## Status and navigation

The sidebar orders rows by open question, working state, recent activity, and stable stream id. Status cards render only fields supplied by the daemon. Missing optional fields produce no placeholder claims. The status view exposes a return path to the transcript and a separate update-history region.

## Public adapter contract

The shared core may be supplied by a package or by a small reviewed adapter. The browser entrypoint should depend only on the published reducer, selector, and question-formatting interfaces. A fixture adapter may implement the same functions with synthetic sessions so the renderer can be developed without a private submodule or remote service.

## Shared transcript rendering

Pentacle Web uses `renderer/src/shared_transcript_view.ts`. Tool output and subagent
messages honor the core disclosure preview and expose the full escaped body
through keyboard-accessible expansion. Expansion follows the stream and row
identity across refreshes. File actions retain their body, and code activity and
box diagrams preserve whitespace. Fenced code in user and assistant messages renders as escaped, copyable
source. Blank lines and status-like text inside the fence stay in the block.

Images precede captions; image-only messages have no empty bubble or text-copy
button. History fetches and snapshots retain user attachments even when their
caption is empty. Recognized Option-B answer text displays question labels, answers and
notes while copying the original message. Hidden events and composer drafts
remain outside the transcript.

Delivery captions consume the core receipt; failure and cancellation override a
stale caption. The renderer never infers Sent from elapsed time or an RPC result.
Normal assistant text uses Rajdhani at 14.5px/22px and user text uses JetBrains
Mono at 13px/20px. Compact density remains available at 12px/18px.

## Question completion and recovery

The question overlay lists pane children in their original order followed by
open durable notifications in creation/id order. Each page retains its draft by
source identity. Selection bounds apply, custom text replaces selected options
and their note. The primary action sends complete durable pages immediately and
keeps incomplete drafts open. Labels are Send answer (one page), Send k of n
(partial), and Send all answers (all complete). Pane children remain one atomic
group: none are sent until every pane child is complete.
Cancel and Escape close the overlay locally. Composer text cannot bypass a
multi-page or mixed-source group.

A durable unlocked page also offers Skip. It resolves through the ordinary
answer bridge with `QUESTION_SKIP_TEXT` (`Skipped by operator`), exported from
chat-core questionAnswerFormat. This reserved text means the operator declined
the question. It is stored as an answered prompt and reaches the asker through
the normal answer tell and await path; it is never a cancellation. Errors retain
the page and use the existing reconciliation and inline warning.

A complete pane group produces one `question.dismiss` call containing all child
answers. Each durable notification uses the existing `notification.resolve`
bridge. Successful identities remain locked during partial failures. If a
resolution reply is lost, Check answer status reconciles `prompt.list` before
resubmission; reconnect also retries that reconciliation. Existing stale-pane
and text-send-failure recovery retains the serialized answer in the composer.

Pentacle Web supports the public v2 single question per durable notification and
multiple simultaneous notifications. Nested durable child-question protocols
are not assumed. Unsupported entries cannot silently settle a parent.

Resolved durable answers hydrate through `prompt.list` with `open:false`, so an
answer is visible even without a transcript echo. The view inserts it by immutable
resolution time, and a core answer row with the same notification identity takes
precedence. Consumption timestamps do not move old answers later in the chat.

The P6 voice-answer port adds only `voice_answers` and `voice_answers_status`
wire types, USER-row status projection, and `voiceAnswersItemCount` from the
pinned mobile shared core. Optimistic rows carry that metadata through the
existing send/echo lifecycle; a host-refused binding keeps a failed row until
explicit conversion to a plain voice note. Coverage never closes a question:
only daemon acknowledgements update cards and counts. See
[Web voice answers](web_voice_answers.md) for selection, refusal, capture and
validation boundaries; no unrelated mobile core changes are included.

The existing protocol stores/reports a choice Skip as `custom_text` and a
free-text Skip as `text`. Both carry the same reserved value. Mobile's canonical
`prompt.answer` always sends `text`; the daemon maps choice text to the existing
`custom_text` storage path. Web's notification resolver sends that
choice alias directly. In the new web, a choice and a note are sent together as
`selections` and `custom_text`; both remain in the answer and the tell. Asking agents recognize either field.

## Recovery during a daemon restart

A normal daemon shutdown (WebSocket code 1001) keeps the current conversation
view available for up to five seconds while the host reconnects. A send during
that interval remains recoverable under its original request and optimistic
message IDs. Reconnect replay waits for the authenticated connection to be
ready, so an accepted send can recover its durable receipt without a second
native submission. Opening a socket alone does not trigger replay.
Authenticated recovery also refetches already-open chats, including messages
persisted while the daemon connection was unavailable.

The five-second deadline is not renewed by failed reconnect attempts. A longer
outage shows the existing disconnected state; authentication refusals and
other socket failures surface immediately. This recovery does not create a
new send attempt or change the daemon's receipt and idempotency protocol.

A restart's first summary can report `working: false` with
`capture_liveness: transport_unknown` before observing a live pane. For the
same generation, this unobserved summary preserves an already-established
active turn and its sidebar status. A checked idle capture, terminal event,
removed stream or new generation releases the old active phase. The daemon's
existing bounded working capture primes each never-observed live generation
once after boot, even without a new transcript event. Idle or failed priming
does not create repeated fast captures; normal activity and working captures
retain their existing refresh rules.

A receipted Claude input holds Working across short idle captures until its
reply. The hold arms when ingest commits a main-conversation USER record with a
receipt that is not `not_landed`, text that does not start with `/`, and an
operator timestamp under 15 seconds old. Sidechain, queued-command and
returned-to-prompt records never arm it, and a slash command such as a
self-compact clears with the normal 1.1-second grace. Any newer
main-conversation USER record clears the hold, and only a qualifying one
re-arms it. After a Working spinner is seen following the input, idle captures
keep the seat Working instead of clearing at the grace. The hold ends on the
next non-sidechain assistant `end_turn` record, or an interrupted user record,
after the input in the same transcript or from another transcript file; parent
links are not followed. It expires 15 seconds (`working_reply_bridge_ms`) after
the later of the input and the last observed spinner, so a lost reply or a
parked permission prompt clears at the cap. A spinner whose label shows it
started after the last observation, an uncertain capture or a new session
generation also releases it. While the hold alone keeps Working, the published
label is empty. The turn observer runs after the input record commits and at
each turn end, and any exception it raises is logged once per stream without
interrupting ingest.
