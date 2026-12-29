# Daemon progress and connection diagnostics

The daemon publishes constant-cost MAIN and Store progress for an independently
installed checker. This source does not provision or claim an independent
notification transport. The checker, its startup service, approval, private
caller, recipient and installed readbacks belong to the deployment owner.

## Configuration and ownership

Set both `PENTACLE_DAEMON_PROGRESS_PATH` (an absolute file in the configured
runtime directory) and `PENTACLE_DAEMON_INSTANCE_ID` (an opaque stable installation
identifier, 1–128 ASCII letters, digits, `.`, `_`, `:`, or `-`). Provision the
parent directory as owner-only mode 0700. All path components must be real
directories, with no symlink traversal; files must be owned regular single-link
files in mode 0600. No directory is created implicitly. Malformed configuration
fails startup; missing/insecure files leave monitoring unavailable while existing
daemon work continues. With neither setting, only local diagnostics run.

`loop_watchdog.py` owns one publisher thread and a 200 ms MAIN pulse. The
publisher still exchanges progress once per second.
The Store's enqueue/start/finish hooks update counters and a queue-capped deque
in O(1), without SQL, file I/O, logging, payload inspection or history scans. The
publisher takes coherent snapshots and atomically replaces the progress file
outside MAIN and Store. It owns and joins its thread at shutdown. The last file
is retained as evidence; its stale timestamp is not a healthy shutdown signal.
Stopping the daemon never stops the external checker.

The maximum JSON file size is 4096 bytes. `daemon-progress.v1` contains:

- `instance_id`, per-boot UUID `boot_id`, and diagnostic `pid`
- Host-monotonic `sample_mono_s`, `loop_seq`, `loop_mono_s`
- `store.enqueued_seq`, `started_seq`, `finished_seq`, `pending_count`,
  `oldest_pending_mono_s`, and `current_started_mono_s`

Empty queued/current work has null ages. Sequence/timestamp tuples contain no
payload, identity-bearing path, command, credential or contact information.
`read_json`, `validate_snapshot`, and `cause_at` expose the strict portable wire
contract. Invalid/future/negative/impossible progress is unavailable, not healthy.
Monotonic timestamps are host-local and must not become persisted wall-clock ages.

## Local loop samples

By default, after more than one second without a pulse, that publisher
samples the loop thread once. The local `loop_stall_sample` log entry includes
up to 20 frames, innermost first, each with only a file basename, line number
and function name. Names are bounded and the JSON stays under 4096 bytes.
No source text, arguments or local values are collected. The sample does
not enter the progress file or trigger an alert.

The first returning pulse ends the measurement. If the loop is still silent at
five seconds, the publisher emits once with `recovered=false` and the duration
so far. `silence_ms` starts at the last pulse. `process_cpu_ms` covers the
whole process over that interval. Wall time minus CPU time cannot measure
disk wait. Entries are at least 30 seconds apart per publisher. Capture is
best effort when the Python runtime or publisher itself cannot run.

## Independent checker contract

The checker samples once per second, grants five seconds after first valid boot
binding, and detects loop age, running Store callback age or oldest pending work
age reaching five seconds. A stale sample identifies publisher/process
unavailability. It verifies the expected installation identity and never treats
PID existence alone as progress. A missing snapshot after live binding raises
monitor-unavailable; failure to bind initially is not protected service. Recovery
requires two consecutive fresh healthy samples, including after daemon restart.
Whole-host and network outages are outside this proof.

Only the external checker allocates a persisted monotonic episode ordinal. The
shared episode ID is SHA-256 of UTF-8 `instance_id + NUL + boot_id + NUL + ordinal`.
Cause changes retain that identity. The checker must retain one active incident,
one pending recovery, and last acknowledged terminal identity. It must not
replace unacknowledged state.

Write the sibling `<progress filename>.episodes.json` with exactly:

- `version: "daemon-episodes.v1"`, `instance_id`, `active`, `recovery`
- Each non-null event has `boot_id`, positive signed-64-bit `ordinal`,
  `episode_id`, `condition`, `cause`
- Active condition is `active`, recovery condition is `recovered`; cause is
  `loop`, `store`, `loop_store`, or `unavailable`
- Retain the matching opening `active` event alongside its `recovery` until ACK

The daemon's serialized consumer records active then recovered using
`Alerts.record("daemon_loop_stalled", ...)`, producing
`daemon_runtime.v1 / loop_stalled`. The safe cause is the typed fact's `stage`.
Existing ErrorAlerts policy is unchanged: off/record-only/on and recovery before
first in-app attempt retain their normal suppression behavior. Independent
transport submission is separate from that policy and must already be authorized.
No private sender configuration or mode grant is accepted from the handoff.

After durable sink acceptance, the publisher atomically writes sibling
`<progress filename>.ack.json` with `version: "daemon-episode-ack.v1"`,
`instance_id`, `active` and `terminal` (episode IDs or null). A missing sink or
failed commit is not acknowledged. Durable facts use stable IDs, so a crash
between commit and ACK can replay without creating a second notification.
Malformed handoffs, conflicting identity and premature episode replacement are
refused. The most recent accepted handoff remains bounded and retryable.

The checker must persist `inflight` before invoking its caller. Provider timeout,
crash, malformed result or uncertain acceptance is `submission_unknown`, without
automatic resubmission; restarted inflight is also unknown. Only definitely
unsubmitted local preflight failures may use the owner's bounded retry policy.
An accepted SID/status proves provider submission, not handset delivery. The
portable synthetic HTTP sink's idempotency is not private-provider idempotency.

## Request-owned diagnostics and validation

For connection requests taking more than one second, `request_store_diag`
records the connection ID, a registered action of at most 64 bytes or
`unknown`, and elapsed milliseconds. Contextual overview and open attention
lists have fixed suffixes. Ledger read names carry the same distinctions.
Request IDs, thread IDs, arguments and file paths stay out of these fields.

`store_calls`, `store_queue_ms` and `store_execution_ms` cover calls completed
in that request's context on the writer, history and slow readers. The fast
feature reader and advisory reader are excluded. Late completions cannot
update a closed context. Zero calls can therefore accompany a database wait.
`process_cpu_ms` covers all threads during dispatch and can exceed elapsed
time. It cannot identify which thread used the CPU.

`checkpoint_overlap` is `unknown` because automatic SQLite checkpoints have
no observer here. For a file-backed store, `main_db_mtime_in_window` reports
whether the observed main database modification time fell inside the request
interval. A later timestamp, unavailable sample or reversed interval gives
`unknown`. Neither value establishes checkpoint activity. One background
metadata lookup may run at a time. The reply proceeds independently and the
log uses `unknown` if the lookup is busy or takes more than 100 ms.

## Named Store calls

`Store.submit` names every call at admission, before any actor wrapper, from the
callable's `__qualname__` reduced to `[A-Za-z0-9._:-]` and 96 characters, or
`unnamed`. Client, actor-wrapped and internal-job calls are all covered
(`store_call_diag.py`, thresholds at the top):

- `store_call_slow {"name","caller","queue_ms","execution_ms"}` for each call
  executing over 250 ms; fast calls write nothing. The caller walk skips
  frames whose code qualname starts with a class name from the store's MRO
  followed by a dot, frames in `store_call_diag`, and frames in `asyncio` or
  its submodules. It reports the first remaining frame's module and code
  qualname, reduced to `[A-Za-z0-9._:-]` and 96 characters, or `unknown` if
  no caller is found in 12 frames or capture fails. A bare task running a
  store coroutine has no outside caller, but a task started through a wrapper
  such as `main.run_bounded` names that wrapper rather than `unknown`.
- `store_call_top {"window_s","top","instrumentation_failures"}` once an hour:
  the five operations with the most execution time, with call counts.
- A call over 2 s records `daemon_runtime.v1` / `store_call_slow` through the
  error-alert route, episode `<name>:<UTC date>`, at most once per operation per
  day. The worker schedules it on the event loop and never waits; Store calls
  made by that alert task log but never alert.

Lines and alerts carry safe names and numbers only. The caller is captured
at admission. Phase clocks run inside the call and tolerate missing measurements. The
worker emits the record after capturing the outcome and counts failures
without changing the result.

Portable focused checks are `tests/test_loop_stall_guard.py`, the existing
logging/adapter/core suites and held-component process tests. Required installed
acceptance additionally holds actual MAIN and Store faults until an independent
submission receipt is observed, proves healthy MAIN during the Store fault,
checks process/publisher freeze, restart/uncertainty, owner binding, healthy idle
and bounded resources, and reads back the deployed observer and delivery setup.
Source tests and isolated sink receipts do not establish live SMS protection.

Rollback disables only this integration and reverts its instrumentation while
preserving episode evidence and the existing alert policy. No auto-kill,
auto-restart, stack collection or new messaging authority is introduced.

### Slow history pages

For `Store.fetch_wire_history_page` on the history worker, the existing
`store_call_slow` line can include `history_phase_ms`. All fields are
milliseconds. Missing measurements are unknown.

- `thread_cpu` and `process_cpu` measure CPU during that worker call after
  dequeue. Process CPU includes all threads and can exceed elapsed time.
  Low reader CPU with high process CPU suggests competing work. Low CPU on
  both is consistent with waiting. Neither observation proves a specific
  interpreter, disk or lock delay.
- `lifecycle`, `rows`, `lookup` and `projection_inclusive` measure elapsed
  time checking the session, reading the page, selecting the delivery lookup
  and projecting events. Connection and transaction work can fall outside
  those intervals.
- `delivery_rebuild` is **inside** projection. Count it only once. It covers
  an attempted rebuild even if the lookup falls back to legacy SQL. Later
  pages can keep using that fallback without another rebuild.

A page delayed only in the queue emits no slow line. Check preceding calls
on the same serial reader for work that held it. The existing
`wire_history_timing` line includes `elapsed_ms` from the request generator's
first step through the last send or close. It includes time suspended while
sending frames and between pages. Store and frame totals cover only parts
of that interval. The service cannot infer when a client displayed the rows.
