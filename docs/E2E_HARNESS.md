# Public end-to-end validation harness

The public harness is provider-free and uses a disposable local daemon. It validates the shipped websocket and renderer contracts with synthetic sessions; it does not connect to a production service or collect live user content.

## Owned browser gate

[Build the pinned Web checkout](developer_onboarding.md#5-run-the-web-client)
before the [installed client check](#installed-client-seam). The core gate runs
the installed client scenario and verifies cleanup on interruption. The
independent Web checkout owns the full browser registry and cold start.
Both use synthetic sessions and disposable loopback services. Install Chrome
or Chromium, tmux, zsh and the locked dependencies before running the gate.

## Scheduled deployed-release checks

The existing nightly slot runs the soak against the deployed checkout, and the
soak result is the nightly verdict. The separate installed-journey and 12-hourly
smoke jobs are retired; no replacement schedule or window is created.

The wrapper uses `admit --job nightly-soak --wait-within-window`, the existing
2400-second bound and 600-second reserve. A held window or active gate retries
inside that same occurrence, but only while sufficient time remains. Missing,
malformed, expired, wrong-host or too-short windows block. An unavailable process
table blocks too. The existing owner-controlled
`~/.pentacle/nightly-journey/window.json` remains authoritative.

`deploy/nightly-soak/run-nightly-soak.sh` retains the existing 01:00 host-local
plist. Local `~/.pentacle/nightly-soak/config.zsh` sets `CHECKOUT` to the deployed
runtime checkout and `MEMORY_ROOT` to the publisher scripts. Python and tools
are derived from that same checkout, not a frozen soak/tools checkout. The wrapper
drops every `PENTACLE_` and `AGENT_ORCH_` variable of the calling shell first, so
set what the job needs in that config file. Existing
receipt retention, reporting and bounded cleanup are preserved. No installed
service is started or restarted by these checks.

For an admission-only rehearsal use an owned fake window and `admit --now-utc`;
that fixed-clock option cannot be combined with waiting. Tests replace all
reporting/notification commands and use isolated delivery databases. Local
synthetic results do not certify the live deployment.

## Supported entry: `scripts/gate_env.py`

The Web gate checks for `node-pty` in the pinned Web checkout. A missing module stops setup before browser tests start.

Use the [behavior coverage map](TEST_COVERAGE.md) to find existing protection,
real/fake boundaries and unresolved selection; send retry to durable receipt
is the first bounded reference flow. The map also holds the
[working testing standard](TEST_COVERAGE.md#working-testing-standard) for
new or materially changed tests within existing reviews and gates.

[Advisory test selection](internal/TEST_SELECTION.md) reports affected boundaries and
coverage gaps for an exact baseline and proposed head. It runs no tests and
does not change required gates.

[`scripts/gate-env.json`](../scripts/gate-env.json) defines the tool versions,
host capabilities and child umask for local and hosted runs. The supported
entrypoint builds an owned Python venv and `npm ci` cache keyed by toolchain
and lockfile hashes. It gives the child its own `HOME`, short `TMPDIR` and
UTF-8 locale and passes only declared environment variables. Preflight checks
the child context before starting the tests. Tool drift reports exit 3 with
setup code `toolchain`, the installed and required versions and a remediation
line. The prepared receipt records the verified versions and child umask.

The `npm-test` target provisions Python alongside Node and npm and sets
`PENTACLE_PYTHON` and `V2_PYTHON_BIN` to the prepared interpreter.

Public checks frontend also runs `npm --prefix pentacle-chat-core test` after
the supported root npm tests, reusing the root installation. This native command
runs the client-core TS tests and `typecheck:test`; either failure blocks the
required frontend result and aggregate checks.

### Command reference

Run from the repository root. Replace `OWNED_ROOT` and `EVIDENCE` with
separate owned directories outside the checkout; replace `SPEC`, `SERIES`
and `MANIFEST` with the acceptance identity and attempt-manifest path.
Keep one series for retries and preserve every attempt, including setup failures.
Use a distinct evidence directory per invocation, or archive its subject outputs
before reuse: attempt receipts append, but the files under `EVIDENCE/gate/`
have fixed names and can be overwritten.
These are commands to use on a capable test workstation, not a claim that they
have run on every platform.

```bash
# Prepare only; no subject and no --select. Repeat for another target as needed.
python3 scripts/gate_env.py prepare --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target v2-pytest --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST

# Focused checks: daemon, npm, and CLI respectively.
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target v2-pytest --select tests/test_router_replay.py \
  --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target npm-test --select test/config_loader.test.js \
  --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target cli-pytest --select tests/test_account_cli.py \
  --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST

# Local browser gate, with disposable synthetic services and owned cleanup.
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target web-gate --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST

# Final daemon merge gate. On a host that serves the live daemon it refuses without a window; run it on hosted CI or a peer.
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target v2-merge --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST

# Final npm default union; omit --select. Bootstrap changes also need its selftest.
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target npm-test --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST
python3 scripts/test_gate_env.py

# Final CLI or shared-library area union, respectively.
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target cli-pytest --select tests --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target shared-pytest --select tests --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST
```

Select the final gate for each changed area, not just one for a cross-area change.
Renderer integration changes additionally need the local `web-gate` command
above and the explicitly selected Chrome contracts below. Docs-only changes
need source/link review; this command reference change also runs the unchanged
bootstrap selftest. These commands do not change release admission or replace
platform-specific and installed-artifact acceptance.

Targets are the closed list in `scripts/gate-env.json`. `prepare` (optionally
with `--target`) runs setup only; focused pytest targets require `--select`
and never silently default to a full suite. `v2-unit` runs unit only and is
not a substitute for the serial unit-and-smoke closing gate. Every invocation
writes append-only receipts under `EVIDENCE/attempts/<attempt_id>/` before
setup; `EVIDENCE/test-attempts.v1.json` is a derived index. Subject evidence is
under `EVIDENCE/gate/`: daemon `v2-merge-evidence.json` (or
`v2-unit-evidence.json`), tier logs and JUnit; focused pytest
`pytest.junit.xml`; npm `npm-test-summary.json`; browser `web-summary.json`.
Keep these with the terminal receipt and exact candidate identity.

The daemon targets run `run_gate.py` under a finite `--deadline-seconds`
envelope (tier limits, smoke preflight and reserve) and fold primary and
secondary outcomes into the receipt. A changed requirement, lockfile or profile
selects a new prepared cache; a drifted cache is refused until `--rebuild`
(which removes only that owned directory). Exit codes: 0 pass, 1 subject
failure, 3 setup failure, 130 cancelled. Direct `run_gate.py` and `pytest`
remain available lower-level entries, not the supported preparation route.

`--tmp-root` defaults to `/tmp/ge-<uid>`. The child `TMPDIR` includes an
attempt suffix and must fit the contract's socket-path limit. An overlong
temporary root, nested scratch or checkout-local evidence triggers relocation
to owned temporary paths. An invalid effective layout fails setup. The entry
also clamps a requested timeout above the target maximum. Receipts record
requested and effective values for paths and timeouts that change.

Focused `v2-pytest` always includes the four existing repository invariants in
`tests/test_capabilities.py`: changed-test skip confinement, original assertion
pins, fixture manifest hashes and portability scope completeness. Selecting the
whole module already covers that floor; nodes are not added twice. The requested
selection and effective selection remain separate in the attempt receipts.
Fixture-only edits therefore receive the same cheap metadata checks without a
changed-file detector or regenerating metadata automatically. Select affected
behavior modules separately, including `test_h2_portable_fixtures.py` when its
behavior changes; the invariant floor does not replace those tests.

The core `web-gate` target runs the interruption contract from the pinned Web
checkout. It preflights the browser, Web build and terminal dependency before
launch. The full Web gate also covers terminal wrapping and paste. Retain
case counts, process identity checks, file cleanup and the terminal receipt.

`--keep` now retains debug files only: the existing owner always stops its Chrome
group, on success, failure and supported signals. Unknown process inspection is
failed cleanup. It does not handle an uncatchable kill by claiming a finally ran.

The gate owner manifest compares process start identities before recording or
reaping children. On macOS, its `ps` probe uses `TZ=UTC0` and `LC_ALL=C`, so an
empty parent `TZ` and an unset child `TZ` identify the same process. These values
apply only to the probe; caller environments and ownership checks are preserved.

Sandboxed seats use the same supported entry. Do not hand-build its venv with
`--system-site-packages`: ambient user packages can disappear under the nested
isolated interpreter. The prepared venv fully installs the declared requirements.
The owned `HOME` also owns `.ssh/cm`. Keep the real SSH directory read-only.
Put the contract's Python and Node on the launching PATH, then select the merge
target below. The bootstrap sets the child PATH and HOME.

`v2-merge` runs the full unit and smoke union with four unit workers and the
bounds in `scripts/gate-env.json`. The older `v2-merge-capacity` and
`v2-merge-ci` names are compatibility aliases of that same target. An explicitly
serial merge run is diagnostic, not release evidence. Qualify the gate on the
intended host and retain the exact source, environment, node counts and timings.
A pass establishes that observed window, not a timing guarantee.
The full 60-second hermetic
daemon observation, loss-operation trials and durability assertions still run;
the fixture speedup batches SQLite seed setup into one durable transaction per
database without changing product synchronization or crash tests.

## Unit and protocol checks

### Installed client seam

`installed-client-seam` extends the existing web gate's isolated seeder and
candidate daemon. It receives real summary snapshot/list, durable history,
live ingested update/inventory and reconnect/replay frames through the web
transport and renderer. Its MutationObserver checks intermediate DOM for
duplicate preview flicker; missing/malformed/legacy optional-summary controls
are explicitly synthetic model checks. It does not certify native rendering.

With an installed consumer it also opens one Plus Chat through the real
spawn RPC, standing in only for the provider launch. The lead titles
itself, files the thread from its lane choices and has one exchange. The
browser lists Threads by lane, then checks the row title, the lane group it
sits under and the exact exchange on first view, after a socket reconnect
and on a fresh document. It reads both the older and the newer lane list.
An untitled, unfiled Chat is the negative control.

Run from the candidate daemon checkout after building the pinned Web client.

```bash
python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir EVIDENCE \
  --target web-gate --spec SPEC --series SERIES --purpose acceptance --attempt-manifest MANIFEST
```

The wrapper reads `releases/web.commit` and checks the clean sibling
`../pentacle-web`, its built manifest and shared Design text roles.
For a separate location set `PENTACLE_WEB_GATE_CONSUMER_ROOT` to the absolute
checkout path and pass `--pass-env PENTACLE_WEB_GATE_CONSUMER_ROOT`.
The Web runner accepts a candidate daemon revision only for the installed
client seam. Its unfiltered suite uses the daemon pinned in Web.

For proof of an installed version, use the exact deployed assets in that
checkout and retain the served identity, source revision, asset digests and
cleanup receipts. A local rebuild alone cannot establish what is installed.

Each scenario retains `client-seam-wire.json` with raw synthetic application
frames, producer source hashes, producer/consumer Git SHAs and web asset hashes,
plus browser DOM observations and PNGs. Authentication handshakes are excluded.
The capture can feed the mobile repository's explicit Jest seam entry using
its capture path, SHA256 and producer pin; bind both receipts in the same
acceptance run. Mobile transport/model proof does not establish native UI
behavior. Pin installed and candidate consumers separately, deduplicating only
identical sources. A verified producer whitespace-flattening mutation must fail
the before-history rendering assertion; retain mutation/preimage hashes, raw
exit, failed predicate, restored-source identity and subsequent GREEN.

Run the repository's normal unit gate first, through the supported entry above (`--target v2-unit`). The underlying tier runner is:

```bash
python3 services/chat-stream-v2/tools/run_gate.py unit
```

Each tier's evidence keeps the original subject outcome (`reason`, also `primary_outcome`) apart from reporting and cleanup facts (`secondary_outcomes`), plus the raw `subprocess_returncode` and a `termination` record that tells an internal tier timeout from an external signal. A progress journal (`<tier>.progress.jsonl`, written by `tools/gate_progress.py` outside basetemp) names the last started and completed nodes even after a per-test timeout hard exit; it holds node identities, phases, outcomes and monotonic times only. Missing JUnit, an incomplete journal, a truncated log or an unwritable log always fail the tier. The evidence file is written as `finished: false` before launch, so a runner killed without cleanup stays visibly incomplete. `--deadline-seconds N` refuses with `deadline_envelope_exceeded`, before launch or between tiers, when the remaining time cannot cover the remaining tier bounds, smoke/soak preflight (30s), usage validation (30s) and `--deadline-reserve-seconds` (default 60s); every check's components are recorded under `deadline`.

For a websocket smoke check, start a daemon on an ephemeral loopback port with temporary session and notification stores, then exercise `welcome`, `hello`, `list_sessions`, `spawn`, `send`, and `close`. The test should use a fake provider executable that writes deterministic output to a disposable tmux session.

Put real-daemon journeys in `services/chat-stream-v2/tests/smoke/*_socket.py`.

## Recorded ingress probe rehearsal

`services/chat-stream-v2/tools/provider_wrapper_probe.py` retains the existing
fleet smoke ownership and nonce checks. Its `assert_provider_source` oracle
accepts a native one-line USER only with the exact provider record UUID and
source/display text. XML-wrapped content still requires the strict grammar,
retained raw content and exact provider source. An absent satellite optional
raw field is not permission to omit the actual source record.

The reused L4 native AX oracle is
`services/chat-stream-v2/tools/mobile_probe_oracle.py`. A shown Read card must
have the exact daemon tool-use card identity and the renderer's
`Tool result. Read <owned-path>` label. Hidden mode must omit tool cards.
Navigation identity, compact answer, metadata exclusion, and loaded image
controls remain required. Positive operator controls additionally require
native non-meta provider USER records and a PNG image block for the attachment;
daemon attachment metadata or caption text alone cannot pass.

Run the focused harness controls with:

```bash
python3 -m pytest services/chat-stream-v2/tests/test_provider_wrapper_probe.py services/chat-stream-v2/tests/test_provider_wrappers.py
```

Replay recorded source/events and saved AX captures with malformed UUID,
display, XML, route, authentication, navigation and card controls before any
live window. Keep fixture remapping and mocked UI results explicitly separate
from recorded inputs. A dry-run must intercept subprocess calls in imported
L4 helpers too; deny native/browser transports and allow only the exact offline
shared-model invocation. Reuse the existing L2/L4 client helpers rather than
creating another measurement harness.

Live provider probes require a coordinator's resource window and any required
test-target exception. The initial prompt declares every step, including the
useful finite foreground scratch pytest job; queued journeys require
`--foreground-job 'HOST=python3 /absolute/scratch/job.py probe'`. No wait-only
busy task is used. The oracle checks foreground tool parameters, pending
pytest descendants in the owned pane ancestry, and absence of a tool result
immediately before resolving the notification.

Bind the harness source commit separately from the observed running daemon
artifact/PID. Replay cannot pass live typed-coordinate, actual PNG,
idle hidden/shown mobile, web, queued-mobile or closed-session visual cells.
The recorded work-item matrix owns their individual status and prerequisites.
Finally cleanup must report exact expected/closed seats and browsers and
expected/revoked credentials, including when capture or CDP close fails.
Keep raw receipts and host configuration outside the public source tree.

## Web mode gate

Run the [independent Web suite](https://github.com/HJK6/pentacle-web/blob/main/IMPORT.md#verification)
from its own checkout. The production entry is `/`. The browser gate owns
its test hosts, sessions, isolated storage and browser contexts. In core,
the Python fixtures under `test/e2e/lib/` supply the daemon, seeded history,
boards, lane data and synthetic provider. Keep mobile file delivery fixtures
and the shared Design probes with this checkout.

## Evidence contract

Evidence is a small object containing the test name, candidate identifier, timestamps, and pass/fail assertions. Do not paste transcripts, environment dumps, absolute home paths, or tokens into evidence. Synthetic prompts and responses should be short and recognizable, for example `fixture-question` and `fixture-answer`.

Retired provider-specific launchers and live operational evidence are outside this public harness. If a scenario needs a private service, keep it in a local-only test package rather than weakening this contract.

### Web voice composer

The [composer contract](chat_protocol.md#web-composer-recording) covers
synthetic recording, sending and reconnect behavior. Run its browser cases
in the Web checkout. Retain the scenario names, tested pair, verdicts and
cleanup evidence. Physical microphone and provider access need separate proof.
