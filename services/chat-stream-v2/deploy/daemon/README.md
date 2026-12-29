# Start the daemon at login

These units start the `chat_streamd` v2 daemon when you log in and restart it if it
exits, on macOS (launchd) and Linux (systemd user unit, including WSL with systemd
enabled). They are opt-in: nothing here is installed or started unless you run the
installer.

Not covered yet:

- **Windows without systemd in WSL.** There is no Task Scheduler unit.
- **Restoring the assistant.** After a reboot the daemon is back, but a protected
  assistant whose pane died still needs the explicit recovery in
  [binding and recovery](../../../../docs/reference/assistant.md#binding-readback-and-recovery). The daemon does not restart it.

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

The install step writes the daemon unit and a [passive desk timer](../desk-heartbeat.md).
Nothing starts until you run `--enable`. Rerun the install and enable steps on
an existing installation to add the timer.

| Platform | Unit file |
|---|---|
| macOS | `~/Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist` |
| Linux | `~/.config/systemd/user/pentacle-chat-streamd-v2.service` |

The same folder holds `com.pentacle.desk-heartbeat.plist` on macOS or
`pentacle-desk-heartbeat.service` and `pentacle-desk-heartbeat.timer` on Linux.
The installer leaves a separately installed timer alone, even with `--replace`.
For a changed daemon unit or an update to managed paths, use `--replace`.
The original daemon unit is kept for `--rollback`. A failed file replacement
keeps the previous timer and its ownership record together. Correct the cause
and rerun the install step. On Linux, `--enable` restarts an active daemon
when its unit changed, for example after a port change. Repeating the same
installation leaves the running daemon alone.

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

## Check settings without displaying values

From `services/chat-stream-v2/deploy`, run the reader on the daemon host.

```sh
python3 daemon_settings.py
python3 daemon_settings.py PENTACLE_MEMORY_ROOT
python3 daemon_settings.py --file /path/to/daemon.plist
```

Each row shows a known daemon setting name and `set` for a nonempty value or `not set` for an
empty or requested but missing setting. The reader counts unknown names
without displaying them, including names supplied as arguments. It uses
an exact list in `daemon_settings.py` so a misplaced value cannot become
a new output name. Add new daemon keys there to show their set state.
It reads the saved LaunchAgent's `EnvironmentVariables` on macOS and
`~/.config/pentacle/daemon.env` on Linux. Use `--file` for a specific
`.plist` or `.env` file. Keep each environment assignment on one line.
A missing file or invalid input gives an error with no partial listing.
The result describes the file. A running daemon may still have older settings.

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

For service state, avoid dumping the job environment or recent logs. On macOS,
`launchctl print gui/$(id -u)/com.pentacle.chat-streamd-v2 >/dev/null 2>&1`
exits successfully when the job is loaded. On Linux, use
`systemctl --user is-active pentacle-chat-streamd-v2`.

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

Rollback stops and removes the timer supplied by the installer and restores the
original daemon unit, if any. It leaves separately managed timers and the saved
heartbeat setting alone. If a managed timer file is missing, rerun the install
step to repair it before rolling back. Rollback changes files only when the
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

### Listener identity records

The daemon binds plain and optional TLS listeners in a paused state, starts
every successfully bound listener, then synchronously writes the
`chat_streamd_v2 listening on` record to both managed streams with identical
PID, canonical process start and boot UUID. The structured
identity precedes the original listening text, keeping its terminal `host:port`
for existing port readers. The announced port accepts immediate connections;
both records flush without an intervening await before client handlers run.
An optional TLS start failure leaves the plain listener available.
