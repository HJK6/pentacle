# Web configuration and daemon limits

[Start the Web host](https://github.com/HJK6/pentacle-web#start-a-local-host)
from the revision in `releases/web.commit`. Follow the
[Web host settings](https://github.com/HJK6/pentacle-web/blob/main/docs/configuration.md)
for host mapping, terminal transport, microphone and dashboard roots.
Use [the upgrade guide](../UPGRADE.md) to advance or restore the tested pair.
The Web host takes a data-only profile and a separate credential. A daemon
or CLI configuration file is not a Web descriptor.

## Hosts and identity

[Map daemon hosts to labels and colors](https://github.com/HJK6/pentacle-web/blob/main/docs/configuration.md#hosts-and-identity).

## Connection and terminal transport

[Configure the connection and terminal transport](https://github.com/HJK6/pentacle-web/blob/main/docs/configuration.md#connection-and-terminal-transport).

## Limits health contract

Daemon snapshots and limits.update frames carry a complete three-row limits
array ordered Claude (`claude`), Fable (`fable`), Codex (`codex`). Each row has
id, label, pct, resets_at_iso, resets_text, upstream_reported_at, and probed_at.
Percentages are null or integers 0–100. Timestamp/order/schema validation is
shared between the socket cache and renderer; a valid pair updates atomically.
Without a prior valid pair the cache starts with three null rows and null health.

Health is null, absent for older daemons, or
`{schema_version:1, claude:{attempted_at, outcome, error, upstream_reported_at,
probed_at, stale_after_seconds}}`. The threshold is an integer 60–86400 seconds;
timestamps are UTC RFC3339 or null as permitted by the outcome. `never` has null
timestamps/error; `ok` has observation timestamps and no error. Failure keeps
the last observation timestamps and supplies an attempted_at and error.

For provider_error, the accepted codes are `usage_provider_error`,
`claude_usage_provider_error`, `codex_usage_provider_error` (Codex row), and
legacy `claude_subscription_unavailable`; message must be a nonblank string.
Other supported failures retain fixed pairs:

| Outcome | Code | Message |
| --- | --- | --- |
| auth_error | claude_not_authenticated | Claude is not authenticated |
| parser_error | claude_usage_parse_failed | Claude usage could not be parsed |
| timeout | claude_usage_timeout | Claude usage probe timed out |
| transport_error | claude_usage_transport_failed | Claude usage transport failed |
| internal_error | claude_usage_internal_error | Claude usage probe failed internally |
| store_error | usage_state_write_failed | Usage state could not be saved |

A publisher must include limits_health in live updates and publish health-only
changes even when retained numeric values are unchanged. Invalid state files
must retain the last published pair. This allows startup, live failure,
handshake buffering and healthy refresh to follow the same contract.

The collector fills these rows by running one shared probe per provider under
`scripts/`: `check_claude_usage.py` drives the authenticated Claude CLI `/usage`
screen by default; with the opt-in `PENTACLE_USAGE_CLAUDE_OAUTH=1` it first reads
Enterprise monthly usage through the authenticated Claude OAuth endpoint (reusing
Claude Code's macOS Keychain item, or `CLAUDE_CODE_OAUTH_TOKEN` from a protected
environment) and falls back to the `/usage` screen for labeled monthly or weekly
accounts. With the opt-in unset it makes no Keychain or network access. The optional
Fable row is hidden by clients when unreported. `check_codex_usage.py` drives `codex
app-server` (stdio JSON-RPC `account/rateLimits/read`) for the Codex row. It
prefers the window whose `windowDurationMins` is at least a week; business
accounts that expose only `individualLimit` use that account-period quota,
converting `remainingPercent` to the used percentage shown in Pentacle. The
Claude probe binary is the absolute path in `PENTACLE_CLAUDE_BIN` (the legacy
`PENTACLE_USAGE_CLAUDE_BIN` is still read); the Codex binary is the absolute path in `PENTACLE_CODEX_BIN`. Neither is
ever searched on `PATH`: an unset or non-executable pin fails the probe closed as
`pinned_executable_missing`. Codex
`resets_at_iso` is authoritative UTC while `resets_text` renders in the host's
local timezone. A probe that cannot reach its CLI exits non-zero, recording
`provider_error` for that row while the other provider's fresh value and this
row's prior value are retained. A silent/hung probe is bounded by the
collector's 75s per-probe subprocess timeout (same `provider_error` result).

The Claude probe launches the CLI in `PENTACLE_USAGE_CWD` (the deploy pins it to
the release checkout; it defaults to `$HOME`, never the launchd process cwd `/`).
That directory must be a **trusted** Claude workspace for the account: the probe
never auto-accepts the trust dialog, so an untrusted cwd records `provider_error`
with a message naming the cwd — `cwd '<dir>' is not a trusted Claude workspace;
trust it once ..., or point PENTACLE_USAGE_CWD at an already-trusted folder`. An
account relog can drop a directory's trust; re-trust it or repoint the variable.

## Per-chat voice messages

The [chat composer](chat_protocol.md#web-composer-recording) records in
the browser. See [microphone selection](web_mic_source.md) for device
preferences and permissions.

### Optional wake-to-assistant voice

Room capture requires a separate compatible service and a client that
can deliver the captured message. The [room microphone protocol](room_mic_conversation.md)
describes the conversation ID and spoken replies. Browser dictation works
independently of that integration.
