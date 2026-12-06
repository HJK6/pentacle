# Outside heartbeat

The LaunchAgent runs one timer per tick. It checks the current desk transcript
and native pane and uses the pinned stall checker's local paste and Gmail
adapters. The job keeps its own private state and outbox. The stall checker
continues to use its own config and outbox.

The timer installer accepts a full commit SHA and an owner-only JSON config.
The local fields are:

- `python`, the Python interpreter with the verified checker dependencies.
- `state_dir`, the timer's absolute state and release directory.
- `local_host`, the daemon's local host ID.
- `assistant_label`, the operator-facing name used in mail.
- `url`, a native loopback `ws://` address.
- `tmux_bin`, `tmux_socket` if needed, and `authority`, the install grant reference.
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

An off reply stops timer actions. Setting off also prevents new daemon
silence notices. During an outage unload the LaunchAgent to stop the timer.

The daemon's heartbeat run and failure tables are source records. The
thread-ledger rebuild derives the delivery and heartbeat failure entries
from those tables, including if an entry was lost. The timer keeps
unacknowledged outcome receipts across outages. The daemon can acknowledge
them without performing the original pane input or resending mail.
