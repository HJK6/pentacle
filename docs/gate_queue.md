# Shared gate runner queue

A verified seat on the daemon host can queue a full gate through the daemon's
loopback WebSocket. Start the launcher as the `agent-orch` command; the daemon
refuses `python -m agent_orch`. Start it from the candidate checkout with the same
shell, environment and evidence arguments the gate normally uses. For a daemon
merge gate or a unit gate with `--changed-tests`, create a fresh pin outside the
checkout before you submit the request.

```sh
python3 services/chat-stream-v2/tools/gate_base.py "$BASE_PIN" &&
agent-orch gate run --spec "$SPEC_ID" --commit "$COMMIT_SHA" \
  --expect-seconds 900 -- python3 services/chat-stream-v2/tools/run_gate.py merge \
  --base-pin "$BASE_PIN"
```

Pass the same `--base-pin "$BASE_PIN"` when using `scripts/gate_env.py run` to
launch the gate. Keep the checkout on the pinned commit while it waits. The pin
records the fetched `HJK6/pentacle` main tip and its merge base with the candidate.
At runner entry the gate verifies both locally, even if canonical main advanced
while the request waited. Coverage, the daemon contract and changed-test
selection use that merge base. The gate receipt stores the pin under `base_pin`.
An absent or mismatched queued pin fails as `gate_base_mismatch`. The refusal
includes the provenance fields, using null for any target or base that could
not be resolved. Outside the queue, a base-dependent gate always fetches and
verifies main, even when given a pin file. Base checks require a full Git
history. A failed fetch or unresolved base in standalone execution fails as
`gate_base_unavailable`. If preparation fails before booking, the pin output
records that failure and the available provenance.

The command starts with `PENTACLE_GATE_WINDOW` set to the lease's hold ID.
`run_gate.py` records that ID in its evidence. The `gate_env.py` wrapper carries
the lease ID into the daemon gate's isolated environment.

`--expect-seconds` is required. It is the expected runtime and must be positive
and at most `--max-seconds`. The latter bounds the command, defaults to 8400
seconds and can be at most 14400 seconds. Each launcher checks its request every
20 seconds. A command that reaches its bound or is cancelled gets SIGTERM to
its process group and SIGKILL if the group remains after 60 seconds. The lease
expires independently at the bound plus 120 seconds.

The launcher reports the child's exit code to the daemon and exits with that
code, using `128 + signal` for a child terminated by a signal. It retries
release for up to 120 seconds if the daemon is unavailable.

| Launcher exit | Meaning |
| --- | --- |
| 2 | CLI usage error |
| 69 | Booking refused or queue unsupported |
| 124 | Command reached the runtime bound |
| 125 | Request was cancelled or the launcher was interrupted |
| 126 or 127 | Command could not be started or was missing, respectively |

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

`agent-orch gate status [--json]` shows the live lease or manual hold, waiting
order, projected cleanup, quiet windows and current host sample. Authenticated
callers can read it. The bound front desk and operator credentials can make
these changes.

- `agent-orch gate move REQUEST (--first | --before OTHER)`
- `agent-orch gate hold REQUEST --reason TEXT [--until UTC_TIMESTAMP]`
- `agent-orch gate resume REQUEST`
- `agent-orch gate approve REQUEST --check NAME --reason TEXT`
- `agent-orch gate cancel REQUEST --reason TEXT`
- `agent-orch gate quiet add --daily HH:MM-HH:MM --reason TEXT`
- `agent-orch gate quiet remove ID`

An approval skips that named check for one request. A hold on an individual
request defers it without changing its place. Cancelling a running request
asks its launcher to stop the command on the next poll. The runner's
existing `agent-orch hold acquire gate-runner:<host> --reason TEXT --ttl SECONDS`
command stops all grants. Releasing a running request's hold through the
existing hold command also causes its launcher to stop.

The queue coordinates cooperating launchers. An independently started
reserved command appears as a `runner_process` check failure. The nightly soak
uses its existing admission path and takes priority once its scheduled
launcher starts.
