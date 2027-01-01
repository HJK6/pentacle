# Public runtime and support boundary

Pentacle Web uses the bundled `pentacle-chat-core` reducers, renderer
`ChatStoreController` and shared transcript view. The Node web host, in the separate
[Pentacle Web](https://github.com/HJK6/pentacle-web) repository, connects to
the configured daemon through its `main/chat_stream_client.js` and exposes shared
handlers through the per-connection `/cc` bridge. There is no in-memory
substitute for spawning, sending, naming or closing sessions. Unavailable
services return explicit errors.

The daemon owns tmux session creation and inventory. The host's terminal adapter
attaches a PTY to an existing session through its configured local or remote
transport. Closing an attachment does not kill the daemon session. The renderer
runs in the browser without Node integration; browser APIs handle clipboard,
downloads and external HTTP(S) links. The host retains daemon credentials and
strips them from browser configuration. Follow [web host security](https://github.com/HJK6/pentacle-web#start-a-local-host)
for authentication and routable binds.

The public dashboard demo is standalone. The [optional microphone service](../mic-server/README.md) requires separate setup. A private dashboard hub, machine-specific deployment and organization-specific automation are outside this distribution. Their presence in older architecture notes does not supply an integration. Keep their feature flags disabled until you implement/configure their adapters. The public window scheduler supports inline prompts; blob-backed scheduled prompts and installation attestations are explicitly rejected before persistence. Recovered unsupported rows fail closed. Authenticated operator schedule inventory includes bounded inline-prompt previews.

Provider protocol identifiers (`claude`, `fable`, `codex`), model IDs, RPC names, and credential client kinds are wire contracts. Synthetic tests use these real identifiers with invented content, paths and session IDs. Privacy cleanup must not rename one side of a protocol. Usage collectors consume user-supplied collector scripts; the repository does not include account-specific scraping or authentication helpers.

## Validation

Open the [workspace](WEB_NEXT.md) at `/`. Choose **Terminal** in a chat to inspect its session. Optional integrations
remain subject to their configured feature flags and service availability.

`npm test` exercises shared host handlers, the renderer bundle/store/view,
send receipt settlement, telemetry and regression suites. The owned browser
gate runs the served web bundle against disposable daemon/provider fixtures;
see [the public harness](E2E_HARNESS.md) for commands, prerequisites, cleanup
and the difference between synthetic coverage and live release proof.

`scripts/run-tests.js` gives its Node test child a temporary `HOME` and
`USERPROFILE` and removes that home after success or failure. Tests that need
home configuration provide explicit fixtures. The runner does not change the
production handshake or marker path. `test/run_tests_home_isolation.test.js`
checks successful and failing child paths against a disposable parent marker.

`services/chat-stream-v2/tests/smoke/test_public_socket.py` supplies the daemon runner's public socket smoke tier. Default service tests use synthetic fixtures and exclude the long soak mark. Real-provider opt-ins need installed, authenticated CLIs; passing the deterministic fixture does not claim those providers were contacted.

The vendored core corresponds to public `HJK6/pentacle-chat-core` commit `add42ac39facc91af03a25bdbffadd09653e4f74`. Its daemon update fixture is byte-identical to the service fixture, and its cursor identities are decoded and checked against their outer parent/child pair.

## Public identity and fixture policy

Machine identities come from configuration, never a built-in fleet. The CLI uses `AGENT_ORCH_HOST_ID`, then `local_host_id` in its user config, then a sanitized local hostname. Daemon launch uses `--local-host` and the configured machine allowlist. Web host identity and browser appearance follow [web configuration](desktop_config.md).

Daemon releases use `plain_release.sh`, or `helper_release.py` when account helper
code moves; see [Plain daemon release](plain_daemon_release.md). Direct daemon
`launchctl` restarts are not a sanctioned release path. Land source through the
[protected PR route](repo_workflow.md#landing-on-main) first. `tools/merge_gate.py
promote` is retired and refuses before any external command; merging a PR does not
deploy. The local release gate is
`python services/chat-stream-v2/tools/run_gate.py merge`.

Smoke account selection uses the [named-account declarations](provider_accounts.md#controls).

Release notes are the root `CHANGELOG.md`. A PR with a user-visible change adds
a bullet under `## Unreleased`. Before the release candidate's `Public checks`
run, the release owner cuts the UTC dated section on that branch and adds a
fresh empty `## Unreleased` above it; use `Internal changes only.` when the
release has no user-visible change. The release owner and relay retain the
checks for a present, changed, well-formed changelog with no uncut release
bullets, and record its dated heading and candidate SHA. The retired promotion
tool does not enforce changelog checks. See [Release notes](repo_workflow.md#release-notes).


Live tools use `PENTACLE_SMOKE_HOSTS` or `PENTACLE_SATELLITE_HOSTS` when supplied; otherwise they read the existing machine configuration (inline `PENTACLE_MACHINES_JSON`, `PENTACLE_MACHINES_FILE`, user machines.json, then a local-only default). Pinning selects remote machines only and refuses an empty target set before opening the Store. Empty or duplicate explicit lists fail. Scheduled smoke follows the same machine configuration. Local tool identity uses `PENTACLE_HOST_ID`, `AGENT_ORCH_HOST_ID`, then the configured local machine.

The auth-context marker is disabled unless `PENTACLE_AUTH_CONTEXT_MARKER_HOST` identifies the host whose provider wrapper emits that marker. Shipped spawn policy applies the common concurrency cap; per-host overrides belong in a deployment-owned `services/_shared/spawn_defaults.local.json` (`{"schema_version": 1, "host_overrides": {...}}`, merged over the shipped `host_overrides`, never committed to the public repository). Satellite service templates read their identity from `PENTACLE_SATELLITE_HOST` in the private satellite environment file.

Fleet CLI installation defaults to the current user's local machine. For multiple hosts, pass `--host-config` with a JSON object mapping names to `ssh` and absolute `release_root`, then select `--hosts` and the local `--run-host`. See [release host example](../configs/fleet_release.example.json). Unknown names and malformed target maps are rejected before staging.

`python3 scripts/check_public_residue.py` scans tracked UTF-8 file contents, including documentation, configuration and the checker itself. It detects anonymizer residue, CGNAT addresses, concrete private home paths and endpoints, recognizable credential formats, personal email addresses, and a finite set of fixed deployment/authorization contracts. These checks supplement diff review; they do not discover every secret. [The exact fixture allowlist](../configs/public_fixture_allowlist.json) retains historical anonymizer identities only in named synthetic tests. Those entries cannot mask credentials or the new privacy rules. No directory patterns or production exemptions are admitted.

Before release, also run the private dictionary profile against the deployment owner's actual private terms. Keep a nonempty JSON string array outside the checkout, then run `python3 scripts/check_public_residue.py --private-terms-file /tmp/private-terms.json`. Never commit that file. Matching is literal and case insensitive. Output contains paths, line numbers and rule names, never dictionary values or matched source text; a path containing a dictionary value is replaced by a digest. The receipt records the input SHA256 and count. Without this input, `private_terms.status` is `not_run`; a passing portable scan does not prove that private names were checked.

An external `--allowlist /tmp/reviewed-fixtures.json` may extend the public fixture manifest with `synthetic_exceptions`: exact objects containing `path`, `rule`, `sha256` and a nonempty `reason`. Only unchanged historical synthetic fixtures may receive these exceptions, and only for `private_term`, `private_home_path`, `personal_email` or `private_endpoint`. Freeze their content hashes before changes; changed fixtures require normalization rather than refreshing debt hashes. Shipped files, functional manifest schemas, credentials and semantic authorization/runtime contracts cannot receive exceptions. Report `raw_match_count`, `accepted_synthetic_hits` and `unexcepted_match_count` separately. Zero unexcepted hits can coexist with historical fixture debt.

`python3 scripts/test_check_public_residue.py` proves an external invented-term scanner failure, removal and success against the same input; it also exercises six semantic mutations, invalid inputs, content-hash invalidation and exception limits. Two names matter only when you run the tests; the service does not read them. Tests that need a running service or a live provider are skipped unless this computer's name is in the comma-separated list `PENTACLE_LIVE_TEST_HOSTS`, or you set `PENTACLE_FORCE_LIVE_DAEMON=1`. The test resource accounting treats the name in `PENTACLE_TEST_LOCAL_HOST` as one more name for this computer.

Usage updates include `limits_health` alongside `limits`. A changed health record emits an update even when the last valid values remain the same; a healthy probe clears the error through the same path. Invalid state files retain the preceding valid frame and health. The web renderer displays the retained values and escaped provider error according to the [limits contract](desktop_config.md).

An ordinary deploy refuses when the provider-CLI code identity differs between
prior and target SHA. Use [the helper release](plain_daemon_release.md)
for a release that changes this identity.
