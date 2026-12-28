# Sidebar Visibility

The web sidebar is daemon-owned. Its authoritative inventory is the
chat-stream websocket snapshot followed by `session.inventory` frames;
`list_sessions` is legacy compatibility and never populates sidebar rows.
Direct tmux access is reserved for terminal operations and never fills rows,
including during cold start or a degraded websocket connection.

## Visibility Invariant

The web client subscribes with `include_subagents:true`, so every projected row
carries the daemon's own visibility metadata. Rendering is a positive filter:
only rows whose `visibility` is exactly `"default"` are admitted. `nested`,
`hidden`, missing, and unknown values fail closed.

The decision does not use a prior-inventory join, session-name prefixes, or a
raw-tmux fallback. A status-only disconnect frame preserves the last daemon
inventory; a later explicit inventory replaces it, including removing absent
rows.

## Regression Coverage

[The Web sidebar test](https://github.com/HJK6/pentacle-web/blob/main/test/sidebar_filter.test.js) covers direct hidden/nested exclusion, missing
visibility fail-closed behavior, and degraded-to-reconnected inventory
replacement.
