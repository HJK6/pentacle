# chat_streamd v2 ingest satellite — install

The satellite (`../../satellite.py`) uses one local tmux discovery pass to tail
Claude transcripts and open Codex rollout JSONL files, then pushes normalized
events and Claude/Codex working-state observations to coordinator's existing
`event.push` verb. Chat reaches `session_event_tail` (and mobile) live, while
working edges and heartbeats reach the existing `RemotePresence` tracker
without a second watcher. It retains atomic native-source/cursor metadata,
is supervised, and updates to the exact SHA coordinator pins. See
`satellite.py`'s module docstring for the design.

## 0. Push keys (both ends)

`event.push` fails closed. Three keys authenticate it: one shared bearer and one
proof key per satellite host. Each key is a separate AWS SSM `SecureString`:

- `/pentacle/event_push/secret` (bearer, every satellite and the coordinator)
- `/pentacle/event_push/host_secret/<host>` (one per satellite, never shared)

Every process loads the keys it needs itself, in process (`push_keys.py`), from a
**reference**, never a value: `ssm:<parameter name>:<version>`, pinned to the
staged version (satellites and the reference row refuse an unpinned SSM name), or, where a host cannot reach SSM at start, `file:<path>` naming a single-line
file owned by the user, mode `0600`, in a folder of mode `0700`
(e.g. `file:~/.config/pentacle/event_push/secret`). One reference per key; there
is no fallback.

No key value goes into an environment variable, an env file, a launcher, a
process argument, the coordinator's kv table, a log line or an error. The retired
value variables `PENTACLE_EVENT_PUSH_SECRET` and `PENTACLE_EVENT_PUSH_HOST_SECRET`
are refused: a satellite that sees either one refuses to start, and a coordinator
that sees either one, or a kv row `event_push.secret` / `event_push.host_secret.<host>`,
refuses every push and logs which source to remove.

- **Coordinator**: kv `event_push.key_refs` holds the names only, one row, so all
  three switch together:

  ```json
  {"secret": "ssm:/pentacle/event_push/secret:<v>",
   "host_secret": {"<host>": "ssm:/pentacle/event_push/host_secret/<host>:<v>"}}
  ```

  A changed row is picked up within 5 s; values it no longer names leave the
  process. At start and on every change the daemon logs one line, names and
  booleans only: `event.push keys: pid=<pid> refs=<digest> held=yes|no bearer=loaded
  host.<h>=loaded|unreadable …` (ERROR if anything is not loaded). While kv
  `event_push.hold` exists every push is refused (`event_push_held`). Write and
  check these rows only with `tools/event_push_keys.py` (§0.1).
- **Satellite**: the launcher sets `PENTACLE_EVENT_PUSH_SECRET_REF` and
  `PENTACLE_EVENT_PUSH_HOST_SECRET_REF` (the `__PUSH_SECRET_REF__` and
  `__HOST_SECRET_REF__` placeholders, filled with the two lines
  `event_push_keys.py launcher --refs <staged refs> --host <host>` prints) beside `PENTACLE_SATELLITE_HOST` and
  `PENTACLE_SATELLITE_WS` (see the two templates in this folder). The satellite
  needs read access to its own two parameters only.

Create keys only with `tools/event_push_keys.py stage` (§0.1): it generates and
stores them in process, so no value passes through a command argument or a shell.

### 0.1 Replacing all three keys

Replace the three together; there is no dual-key period. **Never restore a
database copy from before the switch**: it brings the retired literal rows back,
and older code would admit the old keys again. Recovery is forward only.
`tools/event_push_keys.py` prints names, versions and yes/no only:

1. `stage --hosts <h1>,<h2> --refs <new file>`: generates the keys in process,
   stores each as a new SecureString version, writes the refs file pinned to them.
2. `launcher --refs <file> --host <h>`: the two lines for that host's template.
3. Stop the satellites after their acknowledged offsets cover their sources, and
   let their last observations age past 60 s.
4. `check --db <sessions.db> --refs <file> --hosts <h1>,<h2>`, then `switch` with the
   same arguments and `--receipt <new file>`. `switch` refuses, writing nothing,
   unless `--hosts` equals the hosts the refs name; the retired rows are exactly
   the bearer row plus one per host; no reference row or hold exists; and all
   2 + 2n admission checks pass. The checks run through `EventPush.handle_push`
   over a read-only view of the database after the switch: old bearer
   `unauthorized`, new bearer admitted, and per host new proof admitted and old
   proof `unauthorized_source_host`.
   It then writes the results to the receipt and, in one transaction that
   re-verifies that state, sets `event_push.hold`, writes the reference row and
   deletes exactly those rows (zeroed in place, `secure_delete`, WAL truncated).
   Exit codes:
   - 0: committed;
   - 3: committed, checkpoint incomplete;
   - 2: refused, nothing written;
   - 4: refused, nothing written, because the state is not pre-switch;
   - 1: unknown, so read the kv names and the receipt.
   A noncommit is never retried. Older code, which cannot read the hold, finds no
   key after the commit and refuses everything.
5. Release the daemon. Its pin step finds no recent observation and exits 8 with
   the pin unchanged (`event_push_pin.py: error: required satellite <host> has no
   runtime observation in the last 60 s`); read back the serving SHA and the pin.
6. `open --db … --refs … --log <PENTACLE_DAEMON_STDERR_PATH> --pid <serving pid>`
   removes the hold only if the row equals the refs file and the newest key-state
   line in that log comes from the live serving pid, names this row, says
   `held=yes`, and has every key `loaded`. The hold is read uncached on every push.
7. Start each required satellite at the release with
   `PENTACLE_SATELLITE_NO_AUTOUPDATE=1` (its mismatched pushes count as
   observations), run the pin step `--stage <release>`, confirm the pin reads the
   release, then, during the same 420 s wait, start each optional satellite with its
   new launcher and restart the required one without that line.
   The pin step's direct exits are:
   - 0: PASS;
   - 2: a refusal before staging (stderr `error:`), or PARTIAL (an optional peer
     not delivered; the release wrapper counts PARTIAL as success);
   - 1: the wait timed out after staging.
   Read back the pin before any retry.

`hold --db …` sets the hold at any time (no checks), to stop all admission.
Rollback restores only non-secret configuration and repairs forward with fresh
keys. Never put an exposed key back.

## 1. Dedicated checkout (do NOT use a dev worktree)

Auto-update runs `git fetch origin && git checkout --detach <sha>` in the
satellite's checkout. Give it its own clone so it never disturbs in-flight work:

```
# linux-workstation (WSL)
git clone https://github.com/HJK6/pentacle.git ~/repos/pentacle-satellite
# workstation (macOS)
git clone https://github.com/HJK6/pentacle.git ~/repos/pentacle-satellite
```

Detach the dedicated clone at the accepted source and prepare its own venv
using the exact service Python (supported service tuples: Python 3.12 and 3.13):

```sh
git -C ~/repos/pentacle-satellite checkout --detach <accepted-full-sha>
python3 -m venv ~/repos/pentacle-satellite/.venv
~/repos/pentacle-satellite/.venv/bin/python -m pip install -r \
  ~/repos/pentacle-satellite/services/chat-stream-v2/requirements.txt
```

Prepare dependencies before staging a pin. Do not share or symlink this venv
with account/usage helpers, and keep those helpers on their existing checkout.
The templates execute `__CHECKOUT__/.venv/bin/python` and the script from that
same checkout. Merely changing the CHECKOUT environment variable is insufficient.
The updater requires an owned clean detached clone, matching executed source,
the configured origin (default public repository), and the dedicated venv. It
fetches the exact full SHA, preflights candidate imports and the websockets pin
with that interpreter, and restores the previous checkout on pre-exec failure.
It never installs dependencies in the tail loop. A source restoration is not
proof that the supervisor booted successfully.

`__CHECKOUT__` below is that path (e.g. `/home/example/repos/pentacle-satellite` on
linux-workstation, `/Users/example/repos/pentacle-satellite` on workstation).

## 2a. linux-workstation / WSL — systemd-user

```
sed "s#__CHECKOUT__#$HOME/repos/pentacle-satellite#g" \
  pentacle-satellite.service > ~/.config/systemd/user/pentacle-satellite.service
loginctl enable-linger "$USER"          # run without an interactive login
systemctl --user daemon-reload
systemctl --user enable --now pentacle-satellite
systemctl --user status pentacle-satellite     # verify active
journalctl --user -u pentacle-satellite -f     # tail logs
```

## 2b. workstation / macOS — launchd

```
sed "s#__CHECKOUT__#$HOME/repos/pentacle-satellite#g" \
  com.pentacle.satellite.plist > ~/Library/LaunchAgents/com.pentacle.satellite.plist
launchctl unload  ~/Library/LaunchAgents/com.pentacle.satellite.plist 2>/dev/null || true
launchctl load -w ~/Library/LaunchAgents/com.pentacle.satellite.plist
tail -f /tmp/pentacle-satellite.log            # verify connect + pushes
```

## 3. Verify

`linux-workstation:v2-*` / `workstation:v2-*` rows should appear in coordinator's
`session_event_tail` within a cadence or two (default 1 s), including an active
Codex stream whose rollout file is still open in its child process. For every
surfaceable Claude or Codex pane, the same pass emits a working edge and repeats
the current six-field observation at most every 5 s, even when the transcript is
quiet. coordinator uses the pushed state as primary and resumes its existing central
SSH/tmux capture only after two missed 5 s heartbeats (10 s).

The observation metadata is not chat history. Its fields are `host`, `stream_id`,
`session_name`, `provider`, `working`, and `working_label`; the daemon supplies
the receive time used by the existing working-state tracker. Confirm the exact
end-to-end chat path with `request_stream_events` against prod coordinator for a live
session on that host, and confirm the live row's `working` / `working_label`
overlay through the existing `list_sessions` read path.

## Restart and closed-session recovery

The default metadata file is `~/.local/state/pentacle/satellite_chat.json` (mode
600, atomic replace plus fsync). Preserve it and the original transcript files
through updates and rollback. A replacement inode/path, truncated or changed
retained bytes, corrupt checkpoint, missing file, or missing original binding
(unless settled as below) reports a recovery gap. Unrelated live streams
continue. Corrupt metadata is preserved and prevents an unproved cold-tail seek;
it is never overwritten to manufacture a successful recovery.

Before interruption, a host-authenticated push must acquire a daemon-issued
checkpoint against the open pane/provider/native session/file identity and
original generation. Bootstrap and verify these live bindings before enabling
autoupdate. Never infer a closed source from a name, timestamp or reused PID.
An installed-old satellite without retained checkpoints cannot retrospectively
prove that history; report the gap explicitly.

A new pane is saved before its first binding, so a restart in those seconds
leaves an entry without one. A pass settles such an entry only on known facts,
and only while the pane runs the same process and the retained bytes are
unchanged:

- It is dropped, with one log line, only for a bound entry of the same source
  that belongs to the lifecycle the daemon reports for this very process and has
  passed the entry's observed size. While that bound entry is behind, it waits.
- Without such a bound entry, and if the pane shows the same transcript, it is
  the live tail again at its saved position. The next push asks for the binding.
  Beside a live tail that has a binding or reads another file, it stays the gap.

In every other case it stays the gap `original_identity_unproven`, and the next
pass looks again: the pane list failed, or the pane or its transcript was not
found. After the pane closed or got another process it stays for good, also
beside a bound entry: it does not record its lifecycle, so nothing shows that
the bound entry covers it. Such a gap needs a manual repair.

Two limits remain. After an entry became the live tail again and before it has
its binding, a pass that does not return its pane gives up the saved position
without a gap, as for every live tail without a binding. And while the pane or
its transcript is not found, the gap blocks the self-update. A satellite whose
version the daemon refuses gets no lifecycle data, and a pane with an account
folder is then not matched to its transcript: it waits for a manual update or
repair.
The bound entry's own first-bind horizon is not recorded, so dropping a leftover
of an older release does not prove that every byte before the horizon was sent.

On reconstruction, retain already-discovered sources even when their panes
have closed. Persist a fixed complete-record EOF/digest before sending, then
replay from the last acknowledged cursor. ACK/checkpoint interruption can
resend records; existing SQLite transcript identity dedupes them. Each source's
range/order/identity check and cursor advance share its append transaction.
Retries cannot widen the range. Incomplete trailing bytes stay unacknowledged
and non-green. Reusing one native file across generations cannot prove which
generation owns an undrained tail and is refused.

The original live-issued source proof remains stable through closure and live
resumption. Each recovery range has its own immutable ID, bounds and prefix
digest. Only after its predecessor completes may the next range begin, exactly
at that predecessor's durable end, after revalidating the retained native/file
identity and prefix. Recording another bounded range after closure does not
issue a new identity. ACK retries keep the old range exact; the satellite
atomically records completion before starting the next range. Live bytes beyond
a completed range replay through the existing dedupe sink when needed to keep
that sequence contiguous, including across crashes and lost ACKs.

Historical append changes only the original conversation history and recovery
metadata. It cannot reopen a seat, refresh activity/working, change provider/account
or routing state, affect capacity retry, mirror an assistant turn, or broadcast
a new live turn. Normal late live output retains its lifecycle fences. The
existing `request_stream_events` default reads the current lifecycle; an
operator-authenticated request may include `generation` to read a recorded
original checkpoint lifecycle after a same-name reopen. Scoped/seat callers
cannot use that historical selector. The selector resolves the recorded
original lifecycle; the default keeps the existing current-lifecycle fence.
Generation checkpoint metadata follows the existing 30-day closed-history
retention; missing/pruned proof remains a recovery gap.

## Checkpoint capacity, reboot identity and over-cap records

**Capacity.** The loader refuses a checkpoint with more than 500 sources
(`chat_recovery.MAX_SOURCES`). Before a save would exceed that, the satellite
retires finished recovery sources: no gap, no open range, no partial tail, and
either drained to EOF at the end of the last range or the file is gone. Live
tails are never retired. If the count is still over 500, the last loadable file
stays on disk, the satellite reports `checkpoint_over_capacity` and stops
saving. Like `checkpoint_corrupt`, that gap is held in memory only. A restart
reloads the last loadable file and clears the gap, so sources bound after that
file lose recovery without a visible gap. This happens only when more than 500
sources are still unfinished.

**Reboot identity.** The file digest is `sha256(abspath, st_dev, st_ino)`, and
macOS can renumber `st_dev` at boot. On an OS that keeps a birth time (macOS),
the binding also stores `file_identity = [st_ino, st_birthtime]`. It is written
when the daemon binds the checkpoint, or at a capture whose digest matches. A
later digest mismatch is not `source_file_replaced` while the stored inode and
birth time still match, and the daemon-issued digest stays valid. Linux has no
birth time, so any digest change is still a replacement. Bindings saved before
this rule have no `file_identity`, so their stored gaps are not re-matched.

**Over-cap records.** A record longer than `PENTACLE_SATELLITE_MAX_READ_BYTES`
(default 4 MiB) never fits one read. Once its newline arrives, the satellite
skips exactly that line, the next record drains, and it logs
`satellite_line_dropped ... reason=over_read_cap` with the offset, end and
byte count but no content. Until the newline arrives, the offset waits. Inside
a recovery range the newline must fall before the range end; otherwise the tail
stays where it is. The daemon is not told. A range that contains a skipped
record reports drained with that record missing from history, and no usage is
counted for it. The satellite's ERROR line is the only record of the skip.

**Size of a push.** The daemon closes a connection whose frame is over 4 MiB. A
push carries about 2 MiB of chat events. A larger single record goes alone. New
sessions go first, then those that found no room, longest first. A frame that is
still over the limit is not sent: `push not sent` names its parts and their
sizes, no offset moves, and the next pass takes half as much. A record that is
too large even alone is skipped and logged as `satellite_line_dropped ...
reason=over_send_cap`.

## Knobs / kill switches (env, `PENTACLE_SATELLITE_*`)

- `PENTACLE_SATELLITE_HOST` — fleet name; MUST match the registry host (`linux-workstation`/`workstation`).
- `PENTACLE_SATELLITE_WS` — reachable coordinator WebSocket endpoint. When unset, the default is `ws://127.0.0.1:7791`.
- `PENTACLE_SATELLITE_SESSION_GLOB` — tmux session-name filter, default `v2-*`.
- `PENTACLE_SATELLITE_HISTORY_BYTES` — first-bind history horizon (default 1 MiB): on initial bind
  the tail starts within the last this-many bytes of a transcript so live turns
  reach mobile ahead of the backlog. `-1` replays the whole file.
- `PENTACLE_SATELLITE_DISABLE=1` — kill switch: stay connected, push nothing.
- `PENTACLE_SATELLITE_NO_AUTOUPDATE=1` — never git-checkout/exec-restart (stay on the running SHA;
  a configured exact pin rejects mismatched pushes and requests an update).
- `PENTACLE_EVENT_PUSH_SECRET_REF`, `PENTACLE_EVENT_PUSH_HOST_SECRET_REF` — references (§0) to the
  bearer and this satellite's proof key; usage-bearing pushes sign
  `event.push.v1\0<host>\0<satellite-sha>\0<satellite-pid>` with the proof key.
- `PENTACLE_SATELLITE_CHAT_CHECKPOINT_PATH` — override the metadata file for an owned service/test instance.
- `PENTACLE_SATELLITE_UPDATE_ORIGIN` — expected exact origin URL; configure only the authoritative release repository.
- `PENTACLE_SATELLITE_INTERVAL_S`, `PENTACLE_SATELLITE_MAX_EVENTS`, `PENTACLE_SATELLITE_MAX_READ_BYTES`, `PENTACLE_SATELLITE_UPDATE_MIN_INTERVAL_S` — existing loop knobs.

Working freshness does not add a knob: the local scan remains one pass and the
working heartbeat uses the daemon's existing five-second tracker constant.

coordinator-side kill switch: `--disable-event-push-ingest` makes `event.push` return
`ingest_disabled`; the satellite backs off and keeps its offsets (no loss).

## Pin step: the last step of the daemon release

The plain daemon release moves the pin itself as its last step
(`docs/plain_daemon_release.md`). It runs the command below with the daemon's own
machines configuration, after the new daemon is proven, and records the JSON output
in the release record. By hand, run it only in an authorized deploy window:

```
PENTACLE_MACHINES_FILE=<the daemon's machines file> \
/opt/homebrew/opt/python@3.13/bin/python3.13 services/chat-stream-v2/tools/event_push_pin.py \
  --db /path/to/sessions.db --stage <exact-40-character-deployed-sha> \
  --gate-evidence /path/to/public-release-merge-gate.json \
  --url ws://coordinator.example:7791
```

The gate evidence must be canonical local merge evidence, with clean source before
and after and passing unit and smoke tiers, for the exact public release SHA or for
a parent of it with the identical Git tree (an up-to-date PR head and its merge
commit). The output's `gate` records the gated and release commits and, for a
parent, both tree ids and the limit: "same gate" means the same gate kind, tiers and
validator, because canonical evidence names no profile or runner. Any other
evidence refuses before the pin changes; run an exact gate instead.

Participants come from the configuration and each host's live
`event_push.runtime.<host>` row, read just before the pin moves. A host that is not
`smoke_optional` is required and must have pushed in the last 60 seconds, or the
command refuses before the pin changes. Its current incarnation is recorded as the
one the update must replace; a host already admitted on the target has nothing to
replace and is not expected to restart. An offline optional host stays pending
(PARTIAL, exit 2) and catches up from the pin when it returns. The satellite's own updater
checks its dedicated clone, origin, venv and candidate imports, and restores the
previous checkout if they fail (section 1).

The command retains the preceding pin once; repeating the same target resumes
observation without replacing that rollback preimage. It waits up to 420 seconds
for each required host's fresh target incarnation and admitted telemetry, runs the
existing URL/HOST Codex promptless canary for each ready host, then waits for
useful accepted events with zero pending recovery and zero gaps. A satellite with
any recovery gap refuses to self-update, so clear gaps before relying on the pin.
Quota-only UNTESTED stays PARTIAL. A required boot or drain timeout, or a failed
canary, is an error after staging, with the pin left staged. Inspect the pin
before any recovery; do not blindly restage.

## Rollback

The plain release's no-PID put-back does this itself, one release back, once the
put-back daemon serves again (the satellites need a daemon to report to). By hand,
in an authorized window, restore the captured prior pin with a readback:

```
/opt/homebrew/opt/python@3.13/bin/python3.13 services/chat-stream-v2/tools/event_push_pin.py \
  --db /path/to/sessions.db --rollback \
  --gate-evidence /path/to/previous-public-release-merge-gate.json
```

Nonempty rollback waits for fresh restored incarnation, the affected Codex
canary, useful events and drained history, the same as a stage.
If the captured previous pin was absent, rollback restores the existing no-pin
admission behavior. It does not direct satellites back to an earlier artifact;
restore their separately captured running artifacts and restart them in the
authorized window. Omit `--gate-evidence` only for an absent previous pin;
nonempty rollback targets require canonical evidence for the captured previous SHA.
Confirm `hello`, `list_sessions`, and `request_stream_events` still work and
record the return to the known central-capture freshness behavior.

### Failed-boot restoration

An unbootable process cannot receive a rollback pin. Before enabling updates,
rehearse the independent recovery path in a disposable checkout: force candidate
startup/import failure, restore the captured known-good checkout and its prepared
venv/service definition, restart through the supervisor, and run the real journey.
Retain old source objects, interpreter/dependency/service/configuration preimages,
previous global pin, transcript files and cursor/held-span metadata.

In an authorized recovery window, use the existing SSH route to restore only
that dedicated host component and restart its supervisor. For example, on a
Linux satellite use `git -C <dedicated-checkout> checkout --detach <previous-sha>`
and restore its captured venv/service preimages before
`systemctl --user restart pentacle-satellite`. On macOS restore the same preimages
and the captured launchd definition, then restart that job. Restore the global
pin once, coupled with the daemon only where the existing equality policy
requires it. Never rewind session/task databases or credentials. Confirm the
actual source/interpreter/boot incarnation, affected send/reply/history journey
and recovery drain before removing NO_AUTOUPDATE overrides. Source-only fixture
success does not certify a real host or enabled autoupdate.

## Diagnostic timestamps

The daemon and satellite entrypoints format their existing stderr logging as
`2026-09-14T19:00:00.123Z WARNING logger message`, using UTC regardless of the
host timezone. Severity, logger names and exception tracebacks are retained.
The daemon's `--log-level` and satellite's `PENTACLE_SATELLITE_LOG_LEVEL` continue
to control severity; an embedding caller's existing handlers remain authoritative.
No additional sink or message-content fields are introduced. After activation,
read each process's configured stderr sink and bind a fresh timestamped record
to its accepted artifact and PID. Historical records retain their original format.

## Usage-state collector (separate from the ingest satellite)

Each host also runs the usage-state collector so `agent-orch usage --host <h>` reads a
fresh, account-stamped quota. It is not part of the ingest satellite and has its own
timer/plist (`pentacle-usage-state-collector.{service,timer}`,
`com.pentacle.usage-state-collector.plist`, 600 s). Install, verify, enable and roll back
with `../install_usage_collector.py`; see `docs/usage_accounting.md` § Per-host collector.

## Never-accepted initial ranges ahead of the durable ACK

Live delivery and durable source proof have separate progress. A generic push
acceptance still advances the live read cursor under the existing drop/usage
rules. A matching source binding advances the replay position serialized in the
existing checkpoint `offset` field. Refused or absent binding cannot move that
replay position. An open seat continues delivering while its replay position
lags. All emitted checkpoints retain the version-1 schema and can be loaded by
the unchanged older producer; no sidecar is required for correctness.

The one-off reconciliation utility is retired. Preserve current checkpoints and
native files; recovery work requires a separately reviewed plan.
