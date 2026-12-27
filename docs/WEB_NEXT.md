# Pentacle Web workspace

Pentacle Web opens at `/`. Both `/next` and `/next/` redirect there. Dashboard links and assets under `/next/` keep their existing addresses. Classic web has retired. After sign-in, `/legacy`, `/legacy/`, `/web.html` and classic popout URLs return 404. Open `/` instead.

`renderer/next/entry.js` installs the existing web bridge and uses the shared chat store and transcript renderer. `renderer/next/layout.js` owns the pure card layout transitions, including the shared dashboard or picture slot and lanes rules. The lanes card is independent of chat cards and keeps its navigation state when hidden. `renderer/terminal_view.js` provides the xterm setup shared with the current view. The new composer's capture and delivery paths use the existing browser recorder, voice take and chat bridge.

Lane inventory uses the existing pushed frames and chat-core normalizer. The additive `cc.workLanesShow` bridge supplies complete lane, goal and member details; `renderer/next/lane_reads.js` validates pagination and holds replies only at the current inventory revision. Inventory pushes mostly change presence and working counts, which `detail_revision` excludes, so a held or failed read is read again only when the revision changes or once its result is ten minutes old (worked time is outside the revision too). The host may reuse an unchanged-revision detail reply for up to thirty minutes. Failed reads remain explicit and Retry reads at once. A lane page also reads its slices in a read of their own, held under the lane's version and revision, never shared once complete and read again after a reconnect (see [Reading slices](web_work_lanes.md#screens-and-lane-updates)). The lanes card draws the phone's lanes view from the shared lanes rules under `pentacle-chat-core/`, which are byte-identical in the web and mobile repositories (see [the lanes card](web_work_lanes.md#the-lanes-card-in-the-new-web)); it preserves daemon order for lanes without a road, and never infers absent membership from incomplete data. The card keeps a stack of the screens visited (home, lane, goal, item and updates list), its map moves only the ring of the project that opens, and each move of the map and of the screens ends on its own clock when no further frame comes. Lane updates (the tile, the list, seen marks and goal holds) come from the daemon's `work_lane_updates_v1` feed once the snapshot confirms it (see [Screens and lane updates](web_work_lanes.md#screens-and-lane-updates)).

The questions view consumes the existing notification list and frames, answer operation and prompt reconciliation. Its renderer places a spec question only with positive lane membership, keeps uncertain answers from being sent twice, and reads stored answers for the spec's “You said” line. Eligible forms offer Skip, which sends the reserved text as a choice question’s custom text or a free-text question’s text. A selected answer can include a note in the same submission; both are displayed on its receipt and stored answer. Transcript name links are limited to unambiguous known lane and goal titles. The question mark opens Questions as a card, a second face of the Lanes seat: it lists the waiting questions by title and shows one at a time, drawn as its typed card when it carries one (see “Web” in [typed_question_cards.md](typed_question_cards.md)). A question without a card, or with one this build cannot read, is drawn with the plain form inside the same card.

Design and later dashboards use the layout module's `dash` card. The dashboard supplies its own header, including full screen and close. On a phone the layout presents one main pane and hides the full-screen control. Opening Design fetches the current catalog, then checks it every ten seconds with the last entity tag. A saved revision link first reads its verified retained manifest and uses that revision’s board geometry and media. The current catalog may offer Show for an explicit switch; refresh never replaces a pinned board. Home refreshes in place. An open board offers the newly published version with Show and keeps the camera and the current screen when available. Reload is in the title menu and phone pull-down refreshes Home.

Design's Home bar holds the title, one project filter and search. The filter lists All projects and every project with designs, alphabetically with counts, and gains a Find a project field past eight projects. Unfiltered, Home shows a single row of the most recently changed designs, then one card per project, newest first; choosing a card sets the filter. Below 860 px of card width, and in the app, search is a button that swaps the bar for the field. Back, Escape from a board and a vanished design keep the filter, the project's name on a board sets it, and Escape on Home clears it with any search. The filter is not in the address. Home is built on the shared `renderer/next/dashboard_home.js`.

Without a search, the workspace page's Home starts with **In review**: one tile per open design review question whose saved revision or current board is named, newest first, drawn from the card's own pictures (the first screen, or three phone screens) with the screen count, an amber dot, the question's title, the board and the question's age. With a project filter it holds that project's reviews and the grid below is headed Boards; on the phone layout it scrolls sideways. A tile with a saved revision opens its exact review set with its answer bar and no Questions card. A legacy tile without a saved revision uses the current board and opens its question when no screen remains. The Design-only page has no row.

A **set** is a board's screens named by a review, mounted alone (`renderer/next/design_scope.js`): no other screen, section, arrow or note, in the address's order, in rows of four (six for phone screens, decided by the first; on the phone layout web screens stack and phone screens go two a row). For an unpinned board, ids that are not screens are skipped and with none left the address opens without the set. A pinned address must resolve every named screen within the saved board. The bar reads Back, “In review” (Home) when the review is known, the question's title or else the board's, “n of m screens” and Whole board; on the phone layout the count and Whole board float over the canvas. Design keeps one **owner** for what it shows: the review whose Questions card or Home tile opened it, or, for an address, the one open review of that board with exactly those screens in that order (`origin` card, tile or address). Nothing else makes, moves or drops it: it stays while Design shows that board with its set or with no set (Whole board, Show, a layout change), and goes with Home, another board or another set. The page knows a set's review while the owner's set is shown and its question is open; for an address, only while the owner is still the one open review matching the set, so a second identical review hides the bar and the set never passes to it. Escape steps from a screen to the overview, then Home. For a pinned selected screen, Back returns to the same saved board or set overview, including a one-screen set; a subsequent Back leaves the board. Whole board opens the canvas on the same screen and drops the set from the address. The Questions card opens the saved review revision as its set with the chosen screen, even when `design.current` is false. Its answer controls continue to use the latest question and board-date checks.

Under a set whose review is known, the workspace page shows that review's **answer bar** (`renderer/next/question_answer_bar.js`): “<source> asks · <label>”, Give feedback and the approval option, or the feedback box with the microphone, Cancel and Send feedback. It sends through the Questions card's own send with the question's one draft, so the card beside it shows the same words and both answers carry the same arguments. After a send it shows “Approved” or “Feedback sent” and “<source> has been told.” for the card's receipt time; then a set opened from a tile or an address returns Home, and one opened from the card closes with its question as the card moves on. When the board's `changed_at` in the latest listing is later than the question's `created_at` (or, with either time unknown or unreadable, including a listing without the date, the question's latest `design.current` is `false`) the bar says the board changed and offers Open question in place of the approval. In a pinned view approval stays disabled until the current catalog has loaded, including at the click. The bar is drawn again from the owner, the latest question lists and the latest listing whenever any of them changes, in whatever order prompt.list and notification.list arrive, and the approval is checked once more at the click: if the board has changed it is refused and the bar shows Open question, keeping a feedback draft. Answered, sent to Later or dismissed elsewhere, the bar leaves and the set stays. The bar belongs to its set: leaving it removes the bar, even during the receipt, and cancels a recording the bar started while the typed words stay in the draft; Show on a newer version keeps the bar, which then reads the newer board's date. A failed send shows Not sent where the answer was given, beside the approval or in the feedback box. Whole board, a section, a board and the Design-only page have no bar.

On the phone layout a board with more than 24 screens and at least two sections, opened without a screen or a set, shows its **sections**: one row per section in board order with its first picture (three for phone screens) and count, then Whole board. Screens in no section are reached through Whole board. A section holds its frame, its screens and the arrows between them, without notes; the address stays the board's, so a reload returns to the list. A row opens its own section, also when two sections share a title. Back and Escape from a section's overview return to the list, and from the list to Home. Show on a newer version keeps a set, and a section while the newer board has one of that title (the first, in board order).

The workspace addresses are `/next/design`, `/next/design/<project>/<design>` and `/next/design/<project>/<design>/<screen>`. A board or screen address may carry `?rev=<64 lowercase hex>` and an optional `&set=` with 1 to 12 distinct screen ids separated by plain commas. The existing `?set=` form also works by itself. `lib/design_routes.cjs` returns `revision_id` and `view_ids` as address fields. Malformed or repeated revision, noncanonical order and unknown query parameters are unreadable, and the web server answers 404. A malformed set is dropped while a valid revision stays pinned. `buildDesignPath` writes the revision before the set. Typed dashboard links keep the revision beside the strict wire target; Web adds it to the address. When the saved revision, board or screen cannot be read, the viewer retains the address and shows an unavailable message and an explicit named current-board option if it exists. Screen stepping, sets and resizing keep the revision; explicit Show or the current-board option leaves it. The app's Design-only page uses the same forms under `/next/embed/design`. This page requires the web host's Tailscale identity mode, uses cosmic and phone controls at every width, and loads the catalog and media from that host. Both entries use the shared viewer and replace the current address as the reader navigates. The shared path builder is `pentacle-chat-core/src/services/dashboardLinks.ts` in this repository; `view_ids` were added there, not taken from an upstream release. Prepared screens keep their opaque frame sandbox.

The **Dashboards** menu lists Design, followed by this host's visible catalog
hosted-view entries and the web-adapter entries that need only the asset
actions, in catalog order; with no catalog it lists Design alone. A board that
needs other host actions remains in the catalog but is unavailable on web. The active choice is marked and selecting it closes the
dashboard. Catalog entries open in the same dash card as Design. See
[Packaging and access](dashboards_view.md#packaging-and-access).

Theme values are declared at the start of `renderer/next/style.css`. Dark is the default; the other themes are stored under `pentacle.next.theme`. The CSS after the token block uses those tokens. The [style guide](style_guide.md) states the rules for colour, type, icons and motion.

Run `npm run build:web` to build the shell and the Design app page. The `next-*` scenarios in `test/e2e/lib/next_scenarios.js` run in the hermetic web gate; for a focused run use `node test/e2e/web_gate.js --scenario next-home-rail` with the prepared gate Python environment. The full release gate uses the `web-gate` target in `scripts/gate_env.py`.

After an authorized web activation, `scripts/web-next-live-proof.cjs` checks the installed release over HTTPS at desktop and phone widths without creating a chat. Set `REPAIR_APP` to the immutable app directory, `REPAIR_SHA` and `REPAIR_PID` to the serving release and process, `REPAIR_NEXT_SHA256` to its next bundle hash, `REPAIR_ORIGIN` to the HTTPS origin, and `REPAIR_PROOF_DIR` to an owned evidence directory. The script verifies the PID and listener before and after its browser checks, records screenshots and comparison values, waits up to ten seconds for machine rows, and waits for the current web's catalog to settle before comparing choices. `CHROME_EXECUTABLE_PATH` can select a Chrome executable; otherwise Playwright uses its Chrome channel.

### Arrange the desktop workspace

At 600 px and wider, the icon rail starts on the left. **Settings → Sidebar**
moves it to the top or back to the left. Like Theme, that choice is saved in
this browser profile. Pane placement, widths and open cards reset on reload.

The stage has room for up to two main panes plus Lanes. Select the chat named
in a question's heading to show it beside the last-used pane, replacing the
other pane as needed. A chat already visible is just used in place. To change
the chat in a pane, select its title and choose from the chat list. Both chats have
their own draft and transcript position. A reader who has scrolled up returns to the same rendered message and offset when the pane width changes, with the previous scroll offset as a fallback if that message is no longer present. Mode belongs to the card and resets
to thread when it changes chats. Closing a card does not close its session. Starting a recording in another pane stops and discards the
previous recording. A dashboard link opens beside the chat that contains it.

The Assistant's rail mark sends the Assistant aside without closing a chat.
Press it again to return the pane if there is room, or open it over the stage
when there is not. Escape, another press of the mark, or a press outside the
overlay dismisses it. **Put [Assistant name] on the page** returns it to the
stage, replacing the chat not used last when both chats were showing, or
dismissing the open card when a narrow desktop cannot fit it beside the
Assistant. Its session stays open. The Assistant comes back automatically if the last open section closes. When beside a chat or dashboard, the Assistant can fill the stage and return with the full-screen control or Escape. Drag the Assistant’s rail mark to either half of the stage to place it there; a short press still switches it normally.

Drag a section's header with the primary pointer to rearrange it. The side
strips dock a section to a half; the top strip makes the Assistant, a chat or dashboard
full-screen. Move deliberately into a strip, or farther into it if the drag
began there. Lanes can move without resizing. Press Escape while carrying a
section to cancel. Resize adjacent panes by dragging the gap between them;
double-click a resize gap to reset all sizes. There is no resize gap next to
Lanes. The Lanes card is 480 px wide inside the 492 px it is allotted, and it opens by itself at a stage of 1036 px (a window of 1108 px with the rail on the left, 1048 px with it on top). The phone layout still shows one section at a time and does not change.

### Chat tools in Next

Use a chat's title to switch it in place. The adjacent copy icon copies its agent ID. When more than one machine is known, a quiet machine mark identifies the host. Picking the chat already in the
other card swaps the two sessions without moving their seats. The chat list shows working and
unread state and reveals Rename and Delete on hover or keyboard focus. An open
chat's header also shows Rename and Delete, beside Status, Terminal, full screen
and close. Rename edits the title in place. It saves on Enter or blur, and
Escape cancels. Delete asks in the row or the header before closing the actual
session, and the configured assistant cannot be renamed or deleted. Full screen
and Leave full screen have different icons: arrows pointing out, and arrows
pointing in.

A chat closed anywhere else (another client, the agent itself, or the daemon)
leaves the screen too. Its card closes when the daemon's open inventory marks the
chat closed, or when the chat drops out between two inventories on the same
connection. Every snapshot, with or without sessions, and every reconnect start a
fresh view: only a later inventory sets the baseline, because a new view can see a
different set of chats. A chat
that was just started, and is not listed yet, stays open.

An open Delete question closes if the card is covered (including by the
Assistant overlay), hidden or changes full screen, and Escape answers it before
anything else. Rename and Delete show only
for a listed chat that the list could also rename or delete.

An unread chat has a latest non-operator message different from the one last
displayed while the page and the card were visible. The Assistant has the same
check on its mark when aside. The first inventory seeds the browser's marks.
Identical consecutive kind/text pairs count as one; an offline host does not
erase marks. The marks stay in this browser under `pentacle.next.chat.seen`;
if local storage is unavailable they last only for the page.

The working row sits above the composer, uses the live elapsed clock or a
chat's reported label, and leaves off the time if neither is known. The
Assistant uses its own elapsed clock only. The first reported time sets the
clock, which then counts in whole seconds in the browser. A later report
moves it only when the two disagree by more than 2.5 seconds; exactly 2.5
seconds counts as heartbeat delay. Only times on screen count: a pane that is
covered or off screen, or a card showing its terminal, stops counting and
shows no stale time, and its time is current again when it returns or leaves
the terminal. Reduced motion slows the working
ring, makes the Assistant's mark still, and stops the send chevrons. The queue
line only offers Send now when the store permits it for that specific message.
The shared transcript and ordinary desktop/web send behavior are unchanged.

### Chat history and message formatting

The Assistant and the chats in the cards actually on screen are the store's
focused streams, so traffic in other chats cannot evict their messages. A pane
that is closed, covered by a full-screen card or squeezed off the stage is
released. A layout change sets focus once, after every card has its chat and
visibility, so a covered chat is not read while hidden. `renderer/next/chat_history.js` applies the current web's history
rules through `renderer/chat_events_lazy.js`. A chat is read once the daemon is
connected and again after it returns to the screen, after the page reconnects,
and after the daemon reconnects (its `__reconnect` frame), including when the
daemon's restart grace hid the disconnect. A complete read with no events shows
**No messages yet.** without a retry. A failed or incomplete read retries after
1, 2, 4, 8 and 16 seconds. Until messages arrive the transcript says **Loading
messages…** or **Reconnecting…**; when the retries are spent it offers
**Retry**.

Home displays a verified thread name and link with its publication, including
on older pages and when filling a reconnect gap. An interrupted read or
temporary disconnect leaves an existing name visible for the same reader.
Changing account or losing access clears the affected evidence. A correction
to the quoted message removes the quote independently of the publication's
name. See the [thread ledger](thread-ledger.md) for the wire contract.

The page checks Reply separately for visible destinations, with at most two
exact reads in progress. A changed seat or a lost connection suspends the
route until the page can verify it again.

A transcript starts with its latest 120 rows and fills a visible pane from held
history or bounded older reads when those rows do not fill it. Normal history
keeps a suffix of about eight pane heights; **Show earlier messages** reveals 48
more, asking the daemon for older pages when the store holds none. Scrolling up
alone does not expand it. Moving down into the normal suffix releases an expanded
prefix. A pane-local arrow returns to the latest messages when the reader is away
from the bottom. Where older history starts is taken from the
newest read and the current retained edge; an empty first reply is replaced by a later retry that finds more,
and once older pages are read a fresh read keeps the deeper place. Paging stops
as soon as the pane shows another chat or the connection drops, and a request
from before a chat switch never reveals rows in the pane after it. The reader's place is kept when earlier rows are
added, when new messages arrive further down, and while text is selected. A
reader at the latest message stays there when the pane changes width or late
content loads, but a row they open there is left where they clicked it. A card
that was hidden or showed another chat returns to its reader's place once the
stage has its final widths.

Messages from other agents, daemon notices and child reports are compact rows
that open to the full text and stay open across updates. A run of consecutive
agent reports, or of answered questions, is one group. An opened group stays
open while it shares a member with the group that was open, so it survives
items joining at either end, and a row opened on its own that joins a group
opens the group with it. A group its reader closed stays closed. Tables, code, commands,
file changes and tool results have their own styles in the conversation section
at the end of `renderer/next/style.css`. Text, code and agent rows wrap to the
pane, so a chat never scrolls sideways. The transcript renderer marks a table
cell showing 18 characters or fewer `is-short`; headers and short cells keep to
one line while the table's frame is wider than 520 px, and short cells wrap
like the rest in a narrower frame. A table with more columns than fit scrolls
inside its own frame. On a phone, agent, daemon and report rows hide their time.
**Loading messages…** or **Retry** alone in a chat sits mid-pane.

A message with a saved agent summary shows only the summary in its bubble, one
point a line, with **Summarized** under it. The expand control beside the bubble
shows the exact sent text in place and holds the top of the bubble where it was.
The choice is per bubble and is not saved. Copy takes the sent text. A
`message.summary` frame updates an open chat or thread without a history read;
when a read and a frame disagree, the higher `revision` wins.

A message that a thread lead answers shows **Waiting**, **Working**,
**Acknowledged** or **Answered** after the thread's name under it. A
`message.duty` frame updates the line without a history read, the higher
`revision` wins, and the line goes when the message returns to the desk. A
service that sends no `duty` field shows no line.

Terminal output reaches both cards through one listener in
`renderer/next/entry.js`, because the web bridge keeps a single listener per
event.

The terminal library loads when the first terminal opens. The build writes it
as `next/terminal-<hash>.js` and `.css`, apart from the page's bundle and named
by content (`renderer/next/terminal_library.js`). Until the terminal is attached
its pane is empty and keeps what is typed. If the files cannot be loaded, the
pane says **Unable to open terminal**, the page checks for a newer version, and
the next open tries again. A page opened before a release finds its files as
long as the library is unchanged; otherwise it needs **Load the latest version**.

### Loading the latest version

The bridge checks the web host's supported protocol range against each daemon welcome. If the ranges do not overlap, the new web shows a global notice naming the side to update; it clears after a compatible handshake. Missing both range fields means protocol 2, while malformed ranges fail the handshake. The bridge retries with capped backoff until a handshake succeeds.

A page knows the build it was served (`buildId` in the injected config) and asks
the host which build it serves now (`cc.getBuild`) on reconnect, when the page
becomes visible and every ten minutes. While the host serves a different build,
the rail shows **Load the latest version** above Limits in the accent colour
(beside Limits on a phone); a click reloads. Nothing reloads by itself, because
a reload resets open cards and the pane layout. `renderer/next/update_notice.js`
holds the comparison: an unknown build never shows the control, a failed check
keeps the last answer, and a host rolled back to the page's build withdraws it.

### Reading width, microphone and scrollbars

**Settings → Text width** sets one reading-column cap for Assistant and
chat transcripts, their composers and voice displays, status views and
working rows. Type a whole number from 320 to 2400 px, or use the
480–1200 px slider. The exact field value remains authoritative between
slider steps. Guides show while either control has focus. Narrow panes
keep their margins; terminal, Lanes and dashboards do not use this cap.
The default is 720 px; preferences stay in this browser.

**Microphone** appears when the browser can name more than one physical
input. **System default** is first. A selected microphone applies across
all Next conversations. If only that input remains, the picker hides but
the selection stays active. If the input disappears or the browser says
it cannot be found, Next forgets it and the following recording uses the
default. Permission and busy errors do not reset a choice.

Native thumbs are quiet at rest and clearer on hover or for 900 ms after
scrolling. They widen under the pointer and take the theme accent when
dragged. Conversations reserve equal gutters to avoid shifting; lists and
message fields have a narrower bar. Terminals keep their existing scroller.

## Pictures beside their chat

In the new view, click an ordinary image thumbnail to open Picture in the shared
slot used by Design. The outlined thumbnail closes the card when clicked again;
another thumbnail replaces it. Desktop Picture uses the fluid stage and defaults to even widths with
its source chat. Close returns to the prior chat placement, including a
full-screen chat. The dim assistant logo brings the assistant chat beside Picture;
opening a thread or a question's linked chat ends the picture arrangement. When room is
tight the picture is in front and the chat waits behind it. The full-screen
control is available only at 600 CSS pixels and above; Escape leaves full
screen. Lanes retain their own state.

The Lanes seat has two faces, Lanes and Questions. The question mark opens it on Questions and the Atlas button opens it on Lanes; each replaces the other in place, and pressing the button of the face that is showing closes the seat. Each face keeps its place while the other shows or the seat is closed. The seat takes no extra width and the layout module has no extra seat. After a reload the seat shows Lanes.

Ordinary images use the existing attachment read and stay separate from typed
Design previews, which take over the same slot. Ordinary Markdown links,
including `/designs/`, continue opening in a new tab. The current web's
attachment viewer, file downloads, and the terminal remain unchanged.

A message displays Sending while delivery is being resolved. A landed receipt displays Sent; a committed send still awaiting proof displays Sent after 20 seconds, and remains checked for later receipt changes. When an approval prompt interrupts a committed send, the row instead remains Not delivered: approval prompt waiting without Retry; X removes it locally, and later definitive receipts still update it. A not-landed receipt displays Failed sending with Retry and an X to discard the local message. Failed retries use a new request ID. Receipt checks run after the reply, at 20 seconds, then after 15, 30, 60, 120 and up to 240 seconds between checks, and on reconnect. A successful lookup with no receipt after reconnect marks the send Failed once no dispatch is in flight; lookup errors leave it unresolved. Tracking ends on proof, failure, discard, or after 30 minutes.

## Desktop shell bridge

A desktop host can expose `window.pentacleShell` in the top-level page before
`/` starts. Version 1 uses these methods.

| Direction | Method | Contract |
| --- | --- | --- |
| Page to shell | `ready({version, chats, assistant, questions})` | Called once after the first inventory paint. This is the page's support signal. |
| Page to shell | `setAttention({chats, assistant, questions})` | Called only when a count changes. `assistant` is 0 or 1. |
| Shell to page | `onNavigate(callback)` | Register for `assistant`, `lanes`, `dashboards`, `chats`, or `questions`. Repeating a destination leaves it open. |
| Shell to page | `onShowing(callback)` | Register for the Boolean indicating whether the native panel is on screen. |

Send navigation before showing, with both delivered in order. Send showing
false before hiding, reloading, or replacing a destination. The page starts
hidden for read tracking and waits for a showing signal and a visible frame.
Only the exposed chat can be marked seen, and the Messages
list protects the chat behind it. A `questions` navigation opens the Lanes seat on Questions, and `lanes` opens it on Lanes, each swapping the face when the other is showing. The shell badge counts chats plus the
Assistant. Questions have their own count.

The bridge is inactive in an ordinary browser, where seen marks still follow
page visibility. The shell stores its seen marks in its own browser profile.
Change the interface version on both sides when changing the contract.

The focused checks are `node scripts/run-tests.js test/next_shell_bridge.test.js`
and `node test/e2e/web_gate.js --scenario next-shell-bridge`.
