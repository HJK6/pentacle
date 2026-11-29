# Start the daemon at login

These units start the `chat_streamd` v2 daemon when you log in and restart it if it
exits, on macOS (launchd) and Linux (systemd user unit, including WSL with systemd
enabled). They are opt-in: nothing here is installed or started unless you run the
installer.

Not covered yet:

- **Windows without systemd in WSL.** There is no Task Scheduler unit.
- **Restoring the assistant.** After a reboot the daemon is back, but a protected
  assistant whose pane died still needs the explicit recovery in
  [`docs/assistant.md`](../../../../docs/assistant.md). The daemon does not restart it.

## Before you install

- Create the daemon's virtual environment in the checkout the service will run from
  (`services/chat-stream-v2/.venv`) and install `services/chat-stream-v2/requirements.txt`
  and `services/agent-orch` into it.
- Install `tmux` and log in to your provider CLIs as the same user.
- Use a dedicated checkout, not a development worktree: the service runs whatever is
  checked out there.

## Install

Run the installer with any Python 3.11+ from the checkout. All three steps are
separate; nothing starts until `--enable`.

```sh
cd services/chat-stream-v2/deploy
python3 install_daemon_service.py --release-checkout ~/repos/pentacle --print    # look first
python3 install_daemon_service.py --release-checkout ~/repos/pentacle            # write the unit
python3 install_daemon_service.py --enable                                       # start now and at login
```

The install step writes one file and starts nothing:

| Platform | Unit file |
|---|---|
| macOS | `~/Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist` |
| Linux | `~/.config/systemd/user/pentacle-chat-streamd-v2.service` |

If a unit file is already there with different content, the installer stops and
changes nothing. Pass `--replace` to overwrite it; the old file is kept for
`--rollback`.

Options:

| Option | Default | Meaning |
|---|---|---|
| `--release-checkout` | required | Checkout the daemon runs from. |
| `--python` | `<checkout>/services/chat-stream-v2/.venv/bin/python` | Daemon interpreter. |
| `--tmux-bin` | `tmux` on your `PATH` | Its directory leads the unit's `PATH`. |
| `--state-dir` | `~/.local/share/pentacle-stream` | Session, notification and asset stores and blobs. |
| `--spawn-cwd` | your home directory | Directory new agent sessions start in. |
| `--port` | `7791` | Loopback port the daemon listens on. |
| `--local-host` | the machine's hostname | This machine's name in your machines file. |

Paths containing spaces, quotes, backslashes, `%`, `$` or `;` are refused, because the
two unit formats quote them differently.

Both units run the same command, on `127.0.0.1` only. To listen on another interface
or pass other daemon options, edit the installed unit; `--print` shows the starting
point and `main.py --help` lists the options.

### Linux: start at boot, and settings

```sh
loginctl enable-linger "$USER"                                    # start without an interactive login
systemd-analyze --user verify ~/.config/systemd/user/pentacle-chat-streamd-v2.service
```

Put `PENTACLE_*` settings, one `KEY=VALUE` per line, in `~/.config/pentacle/daemon.env`.
The unit reads the file if it exists. On macOS, add them to the plist's
`EnvironmentVariables` instead.

## Check that it is running

```sh
agent-orch list          # exits 0 and prints a JSON list (empty on a new installation)
```

If your CLI is not already configured for this daemon, set
`AGENT_ORCH_WS_URL=ws://127.0.0.1:7791` first.

Logs:

| Platform | Where |
|---|---|
| macOS | `~/Library/Logs/pentacle/chat-streamd-v2/daemon.out.log` and `daemon.err.log` |
| Linux | `journalctl --user -u pentacle-chat-streamd-v2 -f` |

Service state: `launchctl print gui/$(id -u)/com.pentacle.chat-streamd-v2` on macOS,
`systemctl --user status pentacle-chat-streamd-v2` on Linux.

## Remove it

Stop the service first, then roll back:

```sh
launchctl bootout gui/$(id -u)/com.pentacle.chat-streamd-v2      # macOS
systemctl --user disable --now pentacle-chat-streamd-v2.service  # Linux
python3 install_daemon_service.py --rollback
```

If a watchdog outside Pentacle restarts the daemon when it finds it down, hold it
before any intentional stop, using that watchdog's own runbook. This covers the
`bootout` before `--rollback` and any manual `launchctl bootout`. For the private
stall checker the hold is `enabled: false` under `recovery_actor` in its config,
then a restart of the checker; undo both when the stop is over. Otherwise the
watchdog starts the daemon again, and `--rollback` refuses because the service is
no longer stopped. A release needs no hold: the watchdog waits while
`plain_release.sh` runs.

Rollback restores what was at the unit path before the first install: the earlier
file, or nothing. It does not stop the service. It changes a file only when the
service manager explicitly reports the service stopped (launchd no longer knows the
label; systemd reports the unit `inactive` or `failed`). If the service is running,
or its state cannot be read, rollback exits with an error, prints the stop command,
and changes nothing.

## Releasing (macOS)

[`plain_release.sh`](../plain_release.sh) restarts a LaunchAgent with this label, so
this installer is the first-time setup it builds on. Keep the default `--python`: the
interpreter is inside the release checkout, and the log directory exists. See
[Plain daemon release](../../../../docs/plain_daemon_release.md) for the routes,
the down-daemon put-back and the exit codes.

Each artifact proof the helper route runs reports argv0, exit status or timeout, and
redacted stdout/stderr tails (at most 1000 characters each). Only an artifact-proof
child exiting 1 with the exact JSON outcome `account_busy` waits: one shared
15-second deadline starts at the first busy outcome in a run, with 250 ms backoff,
and later proofs cannot reset it. Exhausted waits keep the attempt count, elapsed
seconds and last outcome in the refusal. Every other exit or outcome refuses
immediately.

### Read-timing receipt (optional manual check)

`read_timing.py` is an optional manual check (operator decision 2026-11-11); no
release step reads its receipt. Use it for a spot check before a risky read change.
The read-regression class it watched for is now covered live by the per-call
store-call lines, which name every slow call within the first hour after a release,
for all calls rather than three.

When you choose to run it, it times the candidate's main reads on copies of the
live database:

```sh
python services/chat-stream-v2/tools/read_timing.py \
  --candidate /absolute/clean-candidate-checkout --out /private/read-timing.json
```

Run it with the daemon's provisioned interpreter on a clean checkout of the
candidate. It backs up `sessions.db` and the archive it is bound to through
SQLite's backup API from read-only sources into one temporary directory, rebinds
the copy to the copied archive, then starts the candidate's own `Store` on the
copies. Before the candidate is imported, the `sqlite3` module's `Connection`,
`Cursor` and `connect` are replaced with guarded versions, so every candidate
connection, factory subclass and cursor checks its path and `ATTACH` target before
SQLite opens it; replacing the authorizer or enabling extensions is refused, and
any refusal makes the run NOT_EVALUATED. This stops accidents in ordinary
repository code; deliberate bypass (`_sqlite3`, `ctypes`, raw file I/O, another
process) is out of scope. Budget version 2 calls each read once untimed to warm the caches of the
fresh copy, then three times timed, and compares the median store execution with
the budget. It certifies warmed median execution only: not a cold first read, a
read after cache invalidation, or tail latency. A failed or short invocation,
warm-up included, makes that read NOT_EVALUATED. The reads are
`list_open_sessions_with_event_summary` (3.0 s), the newest 200-event
`fetch_session_event_page` of the open session with the most events, called as the
daemon calls it for an open chat, without a generation (1.0 s, and
the page must hold at least 10 user or tell events), and
`list_open_usage_fence_rows` for every host with an open session (0.1 s each).
It exits 0 for PASS, 1 for FAIL (a breach, or the 15-minute deadline) and 2 for
NOT_EVALUATED (anything that kept a read from running). Both copies are always
removed; the copies need free disk of both files plus 20%, and the backup holds a
read transaction on the live database while it runs.

### Listener identity records

The daemon binds plain and optional TLS listeners in a paused state, starts
every successfully bound listener, then synchronously writes the
`chat_streamd_v2 listening on` record to both managed streams with identical
PID, canonical process start and boot UUID. The structured
identity precedes the original listening text, keeping its terminal `host:port`
for existing port readers. The announced port accepts immediate connections;
both records flush without an intervening await before client handlers run.
An optional TLS start failure leaves the plain listener available.

## Ordinary deployment qualification provenance (version 1)

Stamps written by the removed release controller can carry `ordinary_provenance`,
and [`restoration.py`](../restoration.py) still reads and writes it. It records that a
release inherited coordinated ancestry, without confusing a receipt whose target
equals the new target with a direct coordinated activation.

The exact record fields are `version` (integer `1`), `kind`
(`ordinary_inherited`), `sha`, `prior_sha`, `receipt`, `receipt_sha256` and
`qualification_sha256`. Source SHAs are full lowercase 40-hex values; receipt and
qualification digests are full SHA-256 values. Resulting SHA must match the outer
stamp and runtime readback. Prior SHA must match the outer `prior_sha`, retained
`prior_qualification.sha` and retained witness source; the inherited receipt path
must match that witness and the outer pointer. A top-level direct `receipt_sha256`
is contradictory in this shape and is refused.

The qualification digest is SHA-256 of UTF-8 Python JSON encoding with sorted keys,
compact separators, ASCII escaping and nonfinite numbers forbidden, over exactly
`sha`, `daemon_runtime_readback`, `daemon_boot_readback` and `fleet_smoke` from the
resulting stamp. The complete values are included, including every smoke cell and
binding field, in their original list order. The record/digest itself is excluded.
Every cell must pass and each exact host/provider/alias/generation/executable
SHA-256/version binding must have exactly one prompted and one promptless cell.
The verifier additionally requires every selected binding's existing exact checks.
The full payload is retained by `qualification_stamp`; bounded prior source/path
linkage is retained without recursively nesting history.

Under the existing trusted authorized writer/uid model, seals and metadata prove
consistency and linkage, **not authentication against an arbitrary same-uid
editor**, nor independent authorization. Identical records receive identical
verdicts. There are no new keys, credentials or privileged trust services.

Direct coordinated qualifications remain distinct: their top-level seal must
match their receipt and exact target. A direct claim plus ordinary prior-witness
metadata is contradictory. Valid version 1 and version 2 coordinated receipt
linkage remains readable. Unsupported ordinary record versions, missing records,
stripped direct seals, altered receipt bytes, stale source/path/seal/digest,
malformed or incomplete cells and ambiguous unversioned ordinary history all
refuse. In particular, legacy ordinary history is no longer accepted merely
because the receipt target differs from the resulting SHA. The historical
same-target failed-nested-smoke shape remains rejected.
