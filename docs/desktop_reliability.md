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

The [history reader](https://github.com/HJK6/pentacle-web/blob/main/renderer/next/chat_history.js) refetches visible
conversations after reconnect. A complete read with no events shows
**No messages yet.** Failed or incomplete reads retry after 1, 2, 4, 8 and
16 seconds. See [history and message formatting](WEB_NEXT.md#chat-history-and-message-formatting)
for focus, paging and recovery.

When a different build is available, choose [Load the latest version](WEB_NEXT.md#loading-the-latest-version).
A page never reloads automatically.

### Fixture coverage

Use [Pentacle Web’s verification guide](https://github.com/HJK6/pentacle-web/blob/main/IMPORT.md#verification)
to prepare a clean Web build, the matching daemon checkout and an isolated
browser environment. From the Web checkout, run the focused scenarios with
the absolute path to that daemon checkout.

```sh
node test/e2e/web_gate.js "$DAEMON" --scenario root-chat-history --scenario next-chat-history-window
node test/e2e/web_gate.js "$DAEMON" --scenario browser-send-recovery
```

Check the scenario verdicts and cleanup records. Retain the evidence for
history paging, reconnects and send recovery. Run the full browser gate
before release.
