# Outside heartbeat

## Automatic observation

The [daemon login installer](daemon/README.md) schedules one outside check every
five minutes through launchd or the systemd user manager. It uses the configured
loopback port. The first check with a bound local desk and an observation-only
timer enables passive health by default. The default requires a version 2 or
newer receipt within the last 15 minutes. It never writes a mode choice.
A saved `heartbeat.mode` takes precedence, including `off`.

Use `agent-orch heartbeat status` to check the mode, timer version, coverage
and recent results. The timer asks for current coverage, then checks the local
transcript file and pane process identity only for a verified binding. It
records the result through the existing heartbeat connection. It never types
into a pane, sends mail, starts a provider or sends a user message, even with
a saved `on`. To stop observation, set `heartbeat.mode` to `off`. The timer
still checks the setting. Rolling back the login service removes its timer.

## Separately configured timer

A pre-existing standalone job keeps its own configuration. Its delivery
features require explicit setup. The following instructions apply only to it.

The LaunchAgent runs one timer per tick. It checks the current desk transcript
and native pane and uses the pinned stall checker's local paste and Gmail
adapters. The job keeps its own private state and outbox. The stall checker
continues to use its own config and outbox.

An operator message held by a choice on the local desk stays queued until the
choice closes. In on or passive mode the first check at least five minutes after
admission sends one email to the configured operator address. It includes no
message text. The timer skips pane input while the daemon reports the wait and
clears the incident when the wait ends. Install the updated timer with the daemon
to enable this check. Keep the timer's existing private state across restarts.

The timer installer accepts a full commit SHA and an owner-only JSON config.
The local fields are:

- `python`, the Python interpreter with the verified checker dependencies.
- `state_dir`, the timer's absolute state and release directory.
- `local_host`, the daemon's local host ID.
- `assistant_label`, the operator-facing name used in mail.
- `url`, a native loopback `ws://` address.
- `tmux_bin`, `tmux_socket` if needed, and `authority`, the install grant reference.
- `sessions_db`, the absolute path of the service database. The timer reads there
  whether the desk agent is stopped, before each key. Without it no heartbeat is typed.
- `checker_config`, the existing checker's owner-only config path.
- `paste_pins`, absolute paths and SHA-256 digests for the checker delivery,
  capture, engine and mail modules and its pinned native tmux transport.
- `mail_pins`, the absolute path and SHA-256 digest of the checker mail module.

Run `install_desk_heartbeat.py --release SHA --config PATH` from the accepted
release. It installs and bootstraps the job. Use `--rollback` to restore the
previous plist or `--uninstall` to unload the first install. The install can
optionally accept one local, owner-approved `--seed-receipt` with the desk
fields used by capture. It sets the initial mode on until its binding expires
or the timer receives an authoritative heartbeat reply.

After the daemon release, the operator or primary desk can read and change
the heartbeat settings:

```sh
agent-orch thread-ledger setting set heartbeat.mode on
agent-orch thread-ledger setting set heartbeat.idle_minutes 60
agent-orch heartbeat status
```

Configurable fleet checks that share this wake are described in [fleet-checks.md](fleet-checks.md).

An off reply stops timer actions. Setting off also prevents new daemon
silence notices. During an outage unload the LaunchAgent to stop the timer.

### Passive cutover and rollback

1. Release the daemon with passive support. Leave `heartbeat.mode` on.
2. Install the timer from the same release under `on`. Then
   `agent-orch heartbeat status` must show `timer.version` 2 with `passive`
   in `timer.modes` from a ping in the last 15 minutes. The daemon refuses
   `passive` until it does.
3. `agent-orch thread-ledger setting set heartbeat.mode passive`. The timer
   applies passive from its next reply and never pastes from a cached `on`.

To roll back, set `heartbeat.mode` to `on` or `off` first, then reinstall the
previous timer with `--rollback`. Wait for one accepted tick so the daemon
takes the receipts that use the new reasons, then reinstall the previous daemon. An older daemon
reads a stored `passive` as `off`. An older timer treats a `passive` reply
as off, so it stops pasting and sends no binding mail.

The daemon's heartbeat run and failure tables are source records. The
thread-ledger rebuild derives the delivery and heartbeat failure entries
from those tables, including if an entry was lost. The timer keeps
unacknowledged outcome receipts across outages. The daemon can acknowledge
them without performing the original pane input or resending mail.
