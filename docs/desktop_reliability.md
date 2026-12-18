# Pentacle Web reliability guardrails

Pentacle Web should remain useful when one transport or optional feature is unavailable. Reliability behavior is expressed as local, testable state transitions rather than a particular deployment topology.

## Connection isolation

Terminal attachment and structured chat use separate host adapters, while
browser RPC and pushed events share the same-origin `/cc` WebSocket. A healthy websocket does not prove that a terminal can attach, and a healthy terminal does not prove that the chat daemon is reachable. Each adapter reports its own state and error.

## Reconnect behavior

The web host owns the daemon handshake: it waits for the greeting, sends
`hello`, and waits for authenticated readiness before replaying eligible requests.
The browser reconnects its RPC bridge and refetches authoritative chat state.
Requests retain their correlation IDs; recovery is not a new native submission.
A normal daemon shutdown (code 1001) has a five-second recovery grace period.
Longer outages and authentication failures surface a disconnected state. See
[daemon restart recovery](desktop_chat_ui_shared_core.md#recovery-during-a-daemon-restart).

## Bounded resources

Transcript windows, diagnostic buffers, RPC payloads and terminal attachments
have explicit bounds. The web host writes diagnostics to its process console;
log retention and rotation belong to the deployment's process supervisor, not
an application file logger.

## Degraded UI

The sidebar may show a disconnected or stale state while preserving the last safe local view. Missing optional status fields do not become fabricated values. A failed microphone or dashboard adapter must not block chat or terminal operation.

## Testing

Exercise reconnect, delayed replies, duplicate frames, daemon restart, resource limits, and one failing optional adapter with synthetic clocks and loopback fixtures. Tests should run in any checkout using temporary stores. They must not assume a named workstation, a private SSH route, or a live operator session.

## Chat history states

The [history reader](../renderer/next/chat_history.js) refetches visible
conversations after reconnect. A complete read with no events shows
**No messages yet.** Failed or incomplete reads retry after 1, 2, 4, 8 and
16 seconds. See [history and message formatting](WEB_NEXT.md#chat-history-and-message-formatting)
for focus, paging and recovery.

When a different build is available, choose [Load the latest version](WEB_NEXT.md#loading-the-latest-version).
A page never reloads automatically.

### Fixture coverage

The following checks exercise the retained renderer fixture. For the
served app, use the [workspace scenarios](WEB_NEXT.md).

The isolated browser regression is `test/e2e/web_chat_history_retention_gate.cjs`:
run it after `npm run build:web` with:

```sh
PENTACLE_TEST_BROWSER=/path/to/chrome node test/e2e/web_chat_history_retention_gate.cjs /temporary/evidence
```

`test/e2e/web_chat_history_paging_gate.cjs` proves "Load earlier messages" pages
older daemon history (`request_stream_events` with `before_daemon_seq`, 500-event
windows) to the first message of a chat larger than the newest-events window and the
store's per-stream cap; the store lifts that cap only for an attached, paged chat.
`PENTACLE_GATE_EXPECT_LEGACY=1` records the pre-fix RED.

The hermetic CLI `test/e2e/web_gate.js` includes the retention check
in the existing Public checks workflow. It uses a loopback fixture daemon and
actual Chrome/CDP, forces reconnect and unrelated-stream cache pressure, checks
reopen/reload, and advertises changed builds to the old page while preserving
an unsent draft/image. Its retry probe fails one state read. JSON/screenshots,
asset/config/harness hashes and cleanup receipts bind the result. No live
provider or operator stream is contacted. The ten-minute poll is accelerated
only in the harness, identically for baseline and candidate.
