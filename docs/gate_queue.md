# Shared gate runner queue

A verified seat on the daemon host can queue a full gate through the daemon's
loopback WebSocket. For Pentacle daemon unit or merge gates and CLI pytest gates,
start from the clean candidate checkout with `gate_env.py queue`. Keep the
workspace and evidence outside the checkout.

```sh
python3 scripts/gate_env.py queue --profile pentacle --target v2-merge \
  --workspace "$WORKSPACE" --evidence-dir "$EVIDENCE" \
  --spec "$SPEC_ID" --series "$SERIES" --purpose acceptance --expect-seconds 900
```

Use `--target v2-unit` for daemon unit or `--target cli-pytest --select tests`
for a full CLI gate. The launcher checks the generated SSH control path in
filesystem bytes, the dispatch inventory, the feature rules and synthetic
fixture pins, and the quarantine list before asking for a lease. If the control
path exceeds the socket limit, choose a shorter workspace. First use can
prepare the Python environment before the timed checks. The admission receipt
and focused logs are in the evidence directory.

The same admission also runs the hosted public residue check and the approved
fleet content guard. The first scans the clean candidate checkout with the
hosted fixture policy. The second compares the exact candidate commit with its
pinned merge base. A hit or an unusable checker receipt refuses admission as
`prelease_public_residue` or `prelease_fleet_residue`. The admission evidence
includes the checker output and names detected rules without showing the
matched source text.

The launcher warns on valid quarantine rows expiring within 24 hours, including
those expiring before admission time plus `--expect-seconds`. It checks both the
candidate and the authoritative main tip in the pin. It sends a warning to a
named stream owner or to the front desk for a prose owner label, and records the
delivery outcome. Another launch in the warning interval can repeat the notice.
An invalid or expired candidate row refuses admission. Main's expiry remains
visible while a repaired candidate can proceed. The wrapper checks the current
UTC date again before booking and after the wait. Keep the checkout on the
pinned commit while it waits. At execution the wrapper verifies the same clean HEAD.

Before admission, the launcher fetches `HJK6/pentacle` main once and writes its
tip and merge base with the candidate to a pin in the evidence directory.
At runner entry the gate verifies both locally, even if canonical main advanced
while the request waited. Coverage, the daemon contract and changed-test
selection use that merge base. The gate receipt stores the pin under `base_pin`.
An absent or mismatched queued pin fails as `gate_base_mismatch`. The refusal
includes the provenance fields, using null for any target or base that could
not be resolved. Outside the queue, a base-dependent gate always fetches and
verifies main, even when given a pin file. Base checks require a full Git
history. A failed fetch or unresolved base fails as `gate_base_unavailable`.
The wrapper's admission receipt includes the available provenance.

For generic commands, call `agent-orch gate run --spec ... --commit ...
--expect-seconds ... -- COMMAND`. Direct use skips the Pentacle prelease checks.
The daemon recognizes the `agent-orch` executable and refuses `python -m agent_orch`.
For a direct daemon merge or changed-test gate under a queue lease, create
the pin with `python3 services/chat-stream-v2/tools/gate_base.py "$BASE_PIN"`
before booking and pass `--base-pin "$BASE_PIN"` to the queued runner. If the pin
command fails, its output file records the available provenance.

The queued command starts with `PENTACLE_GATE_WINDOW` set to the lease's hold ID.
`run_gate.py` records that ID in its evidence. The `gate_env.py` wrapper carries
the lease ID into the daemon gate's isolated environment.

`--expect-seconds` is required. It is the expected runtime and must be positive
and at most `--max-seconds`. The latter bounds the command, defaults to 8400
seconds and can be at most 14400 seconds. Each launcher checks its request every
20 seconds. A command that reaches its bound or is cancelled gets SIGTERM to
its process group and SIGKILL if the group remains after 60 seconds. The lease
expires independently at the bound plus 120 seconds.

When a queue read times out, the daemon returns `gate_store_busy` with
`retryable: true` and `action_committed: false`. Only that combination lets
the launcher retry a booking or poll up to three times, two seconds apart.
A lost booking reply still fails because the booking may have succeeded.
Each new poll gets its own retry budget. If the store stays busy while booking
or waiting, the launcher reports the failed phase and exits 69.

While a command runs, a busy store or an unreachable daemon never stops it:
the launcher keeps polling at its interval. Only the daemon ending the run
stops the command: an explicit cancel, a `cancelled` or `finished` state for
the request (the lease expired, its hold went missing or the run otherwise
ended), `gate_request_unauthorized` or `gate_host_unsupported`. The command's
`--max-seconds` bound and Ctrl-C or SIGTERM still apply as before.

The launcher reports the child's exit code to the daemon and exits with that
code, using `128 + signal` for a child terminated by a signal. It retries
release for up to 120 seconds if the daemon is unavailable. If release remains
unconfirmed, the launcher warns and keeps the completed command’s exit code.

| Launcher exit | Meaning |
| --- | --- |
| 2 | CLI usage error |
| 3 | Pentacle wrapper setup or prelease refusal |
| 69 | Booking refused, queue unsupported or store retries exhausted before the command started |
| 70 | Stopping the command was denied: its exit was not confirmed within the grace, or the rest of its process group still refused after it exited; the command may still run |
| 124 | Command reached the runtime bound |
| 125 | Request was cancelled or the launcher was interrupted |
| 126 or 127 | Command could not be started or was missing, respectively |

After exit 70 the lease still ends, because the daemon ends a lease whose
launcher has exited. `runner_process` keeps the next grant waiting while a
surviving reserved gate command runs; any other surviving command is not
detected.

Terminating a waiting launcher abandons its request; a launcher that is merely
suspended keeps its place and is passed over. When a running launcher
exits, the next poll settles its lease if a release has yet to arrive.
Request IDs and their private secrets survive daemon restarts and seat
credential changes. A request is independent of the original seat after
booking.

## Admission

The daemon uses one process snapshot and its own host's latest load sample.
FIFO applies among waiting launchers that are polling and have no individual
hold. A manual or queue-owned hold on `gate-runner:<host>` takes precedence.
The first eligible launcher presents its own request to claim a free runner
after these checks.

- `runner_process` waits behind full unit, merge or soak gate processes, the
  scheduled nightly soak runner and the reserved daemon release processes.
- `quiet_window` requires the expectation plus a 600-second margin to fit
  before the next daily UTC window. Windows can cross midnight.
- `host_load` requires a daemon sample no older than 90 seconds and one-minute
  load at or below the daemon host's logical core count.

Killing a launcher can leave its subprocess running. A reserved orphan still
blocks grants until it exits. A living launcher without a poll for 90 seconds
is passed over if waiting. If it owns a lease, it keeps the lease while it has
live descendants. The daemon allows 90 seconds from startup or the end of a
polling stall before applying silence. A failed process snapshot makes no
changes to the lease or waiting order.

A continuously failing check reaches the front desk after 300 seconds of
polling, once per check and request. If a running command crosses its
expectation plus the margin inside a declared quiet window, the front desk
gets one overrun notice. The command continues. Notices are marked before
enqueue and an enqueue failure is logged. Grants, releases and ordering use
the request and hold rows.

## Controls

`agent-orch gate status [--host PEER | --id REQUEST] [--json]` shows the live lease
or manual hold, waiting order, projected cleanup, quiet windows and current host
sample of one runner, the daemon host's by default. `--id` returns one request in
any state, including its terminal record. Authenticated
callers can read it. The bound front desk and operator credentials can make
these changes.

- `agent-orch gate move REQUEST (--first | --before OTHER)`
- `agent-orch gate hold REQUEST --reason TEXT [--until UTC_TIMESTAMP]`
- `agent-orch gate resume REQUEST`
- `agent-orch gate approve REQUEST --check NAME --reason TEXT`
- `agent-orch gate cancel REQUEST --reason TEXT`
- `agent-orch gate quiet add --daily HH:MM-HH:MM --reason TEXT [--host PEER] [--owner STREAM]`
- `agent-orch gate quiet remove ID`

When a front desk or operator assigns a quiet claim using `--owner`, the
creator gives the claim ID to that seat. The verified owner can remove that
exact ID with its seat credential and the same generation. A daemon restart
keeps the assignment. If the owner changes generation or closes, the front
desk or operator removes the claim. `--owner` applies only to the daemon
host's runner: combined with `--host` naming a peer, the add is refused as
`gate_quiet_owner_peer` and nothing is created. Existing unowned quiet windows
and peer runner windows stay under administrative control.

The seat that asked for a request may also cancel that request.

An approval skips that named check for one request. A hold on an individual
request defers it without changing its place. Cancelling a running request
asks its launcher to stop the command on the next poll. The runner's
existing `agent-orch hold acquire gate-runner:<host> --reason TEXT --ttl SECONDS`
command stops all grants. Releasing a running request's hold through the
existing hold command also causes its launcher to stop.

## Restart claims

Use a quiet claim for a booked daemon restart. Queue admission checks that a
new gate's expected duration plus the queue margin fits before the claim. When
the daemon is serving and its release readbacks pass, the designated release
seat can remove the claim by ID.

If a running gate overruns into the claim, the restart can proceed when the
release owner expects daemon downtime under the launcher's 120-second release
retry window. The running gate keeps its lease through the restart and can
report its exit when the daemon returns. For longer or uncertain downtime,
wait for the gate to release or refer the overlap to the queue owner.

If the overlap alone causes a gate failure, the gate owner may submit one
same-head rerun through the normal queue. Record the original request, the
restart and the evidence linking the failure to the restart timing. Preserve
the original result and any failed test assertions. This rerun uses normal
queue priority and keeps the existing review and repair cycle.

The queue coordinates cooperating launchers. An independently started
reserved command appears as a `runner_process` check failure. The nightly soak
uses its existing admission path and takes priority once its scheduled
launcher starts.

## Automatic placement on a fleet issuer

Configure the verified launcher on the daemon host once. Set
`PENTACLE_GATE_ROUTING` to an absolute path outside the checkout containing
private JSON like this example. Use the issuing machine's exact
`socket.gethostname()`, a peer name from its machine registry, and the
peer's Python installation or virtual environment with Python 3.13.
The registry and launcher must agree on the peer's name and SSH destination.

```json
{
  "issuer": "buildbox.local",
  "peer": "peerbox",
  "venv": "/opt/gate-python",
  "tool_bin": ".local/opt/node22/bin",
  "host_paths": ["native/", "test/local_service.test.js"],
  "expect_seconds": {
    "v2-merge": 1200, "v2-merge-capacity": 1200, "v2-merge-ci": 1200,
    "v2-contract": 300, "v2-smoke": 600, "v2-unit": 1000,
    "v2-unit-ci-shard": 600, "v2-pytest": 180, "v2-quarantined": 120,
    "cli-pytest": 900, "shared-pytest": 300, "npm-test": 900
  }
}
```

Use `gate_env.py queue` as above or invoke `gate_env.py run` directly.
On the configured issuer every target in the example takes the queue path
without a host flag. Each target uses its own profile name, including aliases.
The optional `tools/git-hooks/pre-push` uses the same path for its merge,
applicable CLI and shared steps. It runs each suite sequentially and keeps
all cases blocking. The separate public push guard is unchanged.

Supply `--spec` or set `spec` in a private **per-seat** copy to match the
current assignment, including for the optional hook. Explicit
`--expect-seconds` overrides the corresponding estimate. Use a clean
committed checkout. An incomplete request, dirty source, unavailable peer
observation or unsupported profile stops the request. Run focused
uncommitted work on the worker itself. Do not nest this launcher under
`agent-orch gate run`. Unconfigured installations, peer children and
prepare-only requests retain their existing behavior.

The web gate, browser-backed web selections and matches against
`host_paths` stay on the issuer. Entries name repository-relative files
or directory prefixes. Include the local dependencies for live services,
pinned daemons, signing, simulators, native tooling, publisher jobs and
host volumes. The launcher checks changed paths against the frozen base,
selected tests and expanded npm patterns. A single host dependency keeps
the entire invocation together. An explicitly passed CLI instruction
snapshot needs an identical read-only copy at `instruction_root` on the
worker. The launcher compares the manifest digest and the worker verifies
every file. No ambient environment is copied.

Qualify each profile, its platform coverage and the peer toolchain before
enabling fleet-wide placement. Keep the daemon's existing per-profile
allowlist, release approval and scheduled job controls. For an outage,
inspect peer status, cancel affected requests, wait for cleanup, and
restore the previous issuer settings and registry under the normal
release procedure. Recheck both queues. No request retries on a different
host automatically.

The prelease receipt includes the placement. A remote run keeps original
events and logs on the peer under the lease ID. Redacted exports under
`EVIDENCE/hold-…/` include the byte-exact manifest with runner hostname,
target, commit, tree, request digest and attempt verification. Use peer
inspection and the queue record for original evidence and cleanup.

## Peer runners

The same queue and store can lease a configured peer as a runner. The run host
is a parameter of the runner resource, `gate-runner:<host>`. The daemon host
remains the default runner, and nothing changes for a request without `--host`.
A peer is eligible only when its `machines.json` entry, on the daemon host, has
a `gate_runner` object. Load the entry at daemon start.

```json
{"name": "peerbox", "ssh_target": "user@peer", "gate_runner": {"profiles": ["v2-merge-capacity"], "hostname": "PeerBox"}}
```

`profiles` lists the qualified profiles. `hostname` is optional and defaults to
the machine name, compared case-insensitively with the peer's reported
hostname. An invalid object leaves the peer ineligible. The launcher still runs
on the daemon host. Prepare a fresh pin for each native peer merge from the
clean, reviewed subject checkout before submitting the request. Use a new
private directory for the pin and bundle:

```sh
BOOKING_DIR=$(mktemp -d)
COMMIT_SHA=$(git rev-parse HEAD)
SUBJECT_TREE=$(git rev-parse 'HEAD^{tree}')
python3 services/chat-stream-v2/tools/gate_base.py "$BOOKING_DIR/base-pin.json"
TARGET_REF=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["fetched_ref"])' "$BOOKING_DIR/base-pin.json")
git bundle create "$BOOKING_DIR/candidate.bundle" HEAD "$TARGET_REF"
git bundle verify "$BOOKING_DIR/candidate.bundle"
git bundle list-heads "$BOOKING_DIR/candidate.bundle"
BASE_PIN=$(python3 -c 'import base64, pathlib, sys; print(base64.b64encode(pathlib.Path(sys.argv[1]).read_bytes()).decode())' "$BOOKING_DIR/base-pin.json")
BUNDLE_SHA256=$(shasum -a 256 "$BOOKING_DIR/candidate.bundle" | cut -d ' ' -f 1)
```

Stop if any preparation command fails. Confirm the bundle advertises `HEAD`
at `COMMIT_SHA` and the pin's named ref at its recorded target tip. Record the
launcher revision and blob, subject tree, pin and bundle hashes, target tip,
merge base, spec, host and profile in the booking evidence. Submit the pinned
inputs with the existing peer command and retain the request and granted hold:

```sh
agent-orch gate run --host peerbox --profile v2-merge-capacity --spec "$SPEC_ID" \
  --commit "$COMMIT_SHA" --expect-seconds 1200 -- \
  python3 services/chat-stream-v2/tools/gate_peer.py --peer peerbox --tier merge \
  --bundle "$BOOKING_DIR/candidate.bundle" --commit "$COMMIT_SHA" \
  --base-pin "$BASE_PIN" --bundle-sha256 "$BUNDLE_SHA256" --subject-tree "$SUBJECT_TREE" \
  --venv "$PEER_VENV" --tool-bin .local/opt/node22/bin \
  --evidence-dir "$EVIDENCE_DIR" --spec "$SPEC_ID"
```

On a Linux peer whose system `node` is Node 20, the gate fails setup with `missing_node` because it requires Node 22. `--tool-bin` names a peer-home-relative directory holding a Node 22 `node` (the path above is the example layout); the gate puts it first on its closed PATH and leaves the system `node` unchanged.

An unconfigured host is refused with `gate_host_unsupported`. A profile not
listed for that peer is refused with `gate_profile_ineligible`. One launcher can
hold only one request across all runners. Line order, holds, approvals,
cancellation, notices and quiet windows apply per runner. A window added
without `--host` protects only the daemon host's runner.

The command receives `PENTACLE_GATE_WINDOW` and `PENTACLE_GATE_HOST`.
`gate_peer.py` refuses a different `--peer`. It uses the hold ID as the remote
run ID and as the owner of `/tmp/pentacle-peer-gate.lock`. The unit, contract
and merge tiers run the `pentacle` gate_env profile on the peer with the hold ID
as the attempt series. They pass the hold ID to the subject as
`PENTACLE_GATE_WINDOW` through the targets' declared `--pass-env`, so the whole
subject tree carries it. The file tier runs its selected test with the same
window.

For a held merge, the peer imports the named target and exact subject from the
verified bundle into the isolated clone. It passes the original pin through
`gate_env.py run --base-pin` so the runner verifies candidate, ref, tip and
ancestry locally. A later advance of public main leaves the booked comparator
unchanged. A missing or mismatched pin or bundle stops setup with
`gate_base_mismatch`. A direct diagnostic resolves a fresh comparator.

**Retained originals.** Each peer run keeps its originals unredacted in
`~/.local/state/pentacle-peer-gate/<run ID>/` on the peer, mode 0700, outside
any checkout. This covers the gate_env attempt and its terminal record, the tier
outputs and `runner.log`. Before anything is copied, redacted or deleted, the
peer writes `manifest.json` there, with the SHA-256 and size of every original,
plus the commit, target, attempt ID, outcome and exit code. For a held merge,
the manifest includes the booking's bundle digest and subject tree, and hashes
the original `base-pin.json`. A cancelled run
still writes its terminal and manifest, because the wrapper outlives the
cleanup's SIGTERM while gate_env stops. The launcher receives redacted copies
and a byte-exact manifest, and prints the manifest's SHA-256.
`gate_peer.py --peer <peer> --inspect <run ID>` rechecks a retained run against
its manifest, read-only. `--forget <run ID>` removes it and is refused while the
run still owns the lock or any process carries its ID. Both name the run to the
peer only by digest. The next run prunes roots older than seven days.

**Admission.** A poll or release is authenticated before anything is read from
the peer. Each poll or status for a peer request reads one fresh observation over the daemon's SSH route to that peer. The route uses a
dedicated connection with an 8-second bound and runs outside the daemon host's
snapshot lock. The observation carries hostname, boot ID, one-minute load,
logical cores, peer clock, the process table and the lock owner. On Linux, a
process identity is the boot ID and the `/proc` start tick. On Darwin it is
`lstart`. An unreachable, malformed, wrong-host or clock-skewed (over 90
seconds) observation fails `host_load` and `runner_process` with
`source: unavailable`, and an approval cannot waive that. Otherwise
`runner_process` reads the peer's reserved processes and any live holder of the
peer lock, and `host_load` compares peer load with peer cores. A lock whose
owner matches no live process is reported but does not block. Launcher
liveness still uses the daemon host's own snapshot.

**Binding.** A peer process carries a hold when its argv contains the hold ID,
or on Linux when its `PENTACLE_GATE_WINDOW` equals it. The first launched run
with an argv carrier, whose parent is not one, becomes the request's
`peer_process`. A later launched run for the same hold is recorded in
`peer_duplicates` and killed. If no run appears within 180 seconds of the grant,
the request ends `peer_unbound`. A changed boot ID ends it `peer_lost`.

**Cleanup.** Every peer request that ends records `peer_cleanup: pending` in
the ending transaction, including a normal command exit. The daemon then reads
the peer again and signals each live process group that carries the hold, once
per group, through its leader when the leader is still alive. Before
signalling, it re-verifies the pid and identity on the peer: TERM first, then
KILL after 60 seconds. It removes the lock only when the lock's owner is that
hold and no carrier of the hold remains. The outcome is `done`, `not_running`,
`identity_mismatch` (signal refused for that target) or `pending`. The receipt
records signal results and lock disposition separately. A pending outcome carries
the route error or `carrier_remaining` with the surviving pids, including when
another target had an identity mismatch. Pending cleanup
is retried. It keeps `runner_process` closed while the run survives. A
duplicate in the bound run's own process group is recorded as
`shares_bound_group` and never signalled. A reconcile task starts with the
daemon when a peer is configured. It ticks every 30 seconds and acts only on
peer requests that are running or owe cleanup. A dead launcher, a dropped SSH
session or a daemon restart therefore does not need another poller.

`agent-orch gate status --host PEER` shows the peer lease, the line, the
current observation, the lock owner and any pending cleanup.
`agent-orch gate status --id REQUEST` gives the request, its hold, the grant
observation, `peer_process`, duplicates, end cause, exit code and cleanup
outcome from the issuing queue.
