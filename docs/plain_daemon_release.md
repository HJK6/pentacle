# Plain daemon release

Use a tooling worktree at the target SHA in a maintenance window.
Do not overlap a release with another release or account-policy edit.

Set all four required variables before either route (there are no defaults):

- `PENTACLE_RELEASE_RUNTIME_CHECKOUT`: the daemon's runtime Git checkout.
- `PENTACLE_RELEASE_LAUNCHD_LABEL`: launchd label without `gui/<uid>/`.
- `PENTACLE_RELEASE_RUNTIME_PYTHON`: absolute runtime Python executable.
- `PENTACLE_RELEASE_DAEMON_URL`: URL for the read-only WebSocket welcome probe.
- `PENTACLE_RELEASE_RECORD_DIR` (optional): existing directory for release JSON records.
- `PENTACLE_RELEASE_PROBE_TARGET` (optional): stream to receive restart delivery probes.
- `PENTACLE_RELEASE_PREIMAGE_DIR` (optional): new absolute directory for the
  stopped pair of SQLite/APFS clones. The parent must exist on the same volume
  outside the database directory.
- `PENTACLE_RELEASE_CANDIDATE_PLIST` (optional): absolute path to a staged
  LaunchAgent with only environment changes. Requires the stopped-store route.
  Keep the prior LaunchAgent installed when invoking either release entry point.
- `PENTACLE_RELEASE_GATE_EVIDENCE` (required when peers follow): canonical merge
  gate evidence for the commit the run ends on, or for a parent of it with the
  identical tree. See [Peers follow the release](#peers-follow-the-release).

From the tooling worktree:

```sh
services/chat-stream-v2/deploy/plain_release.sh "$TARGET" --dry-run
services/chat-stream-v2/deploy/plain_release.sh "$TARGET"
services/chat-stream-v2/deploy/plain_release.sh "$TARGET" --override-windows "<reason>"
```

### Restart windows

Before any checkout, start or stop, both release paths read the live claims
with `agent-orch restart-windows --json` (the daemon's `restart.windows` read):
live spawn freezes, holds (gate leases included) and unexpired screen leases.
The check runs the tooling checkout's own CLI (`python -m agent_orch.cli` from
`services/agent-orch`), so an installed `agent-orch` that predates
`restart-windows` does not matter; an `agent-orch` that rejects the subcommand
counts as `unsupported`. Set `PENTACLE_RELEASE_AGENT_ORCH` to use another executable.

- A live window refuses the release, dry-run included, and lists each window.
- `unsupported`: the serving daemon predates the verb. The release warns and
  proceeds, so the first release that ships the verb is compatible.
- `busy`: the store read timed out. The release retries three times, two
  seconds apart, then warns and proceeds.
- `unreachable`: no daemon answered. The release warns and proceeds.
- Any other reply (for example an authentication failure) refuses.

`--override-windows "<reason>"` proceeds over live windows. The reason must be
at most 2000 characters, the daemon's limit for the fact; a longer one refuses
before any change. It requires
`PENTACLE_RELEASE_RECORD_DIR` to name an existing writable directory. After the
restart, the real run first writes the release record, whose `restart_windows`
entry holds the reason, the window list and the deployer (`AGENT_ORCH_STREAM_ID`,
else `user@host`). It then asks the serving daemon, with the daemon user's
local-admin file proof over loopback
(`agent-orch restart-windows --record-override`), to raise one
`restart_overrode_windows` error fact under the daemon's own principal, and
records that result as `override_fact`. While a daemon that has just started has
no alert store yet, the run asks again for up to a minute. If the record or the fact fails, the
restart is never repeated: an otherwise clean release exits 7, and any other
outcome (refusal, rollback, failure, interrupt, probe failure) keeps its own
code with the missing evidence reported beside it. A restored prior may lack
the verb, so a rollback usually reports the fact as missing. A dry run with the
override records nothing. A real run that refuses or is interrupted before the
restart owes no fact and records `override_fact` as `not_restarted`. Only live
windows that were actually overridden are recorded.

The read is a point-in-time snapshot. A claim taken after it and before the
restart is an accepted race; every release record carries the read's `read_at`
and outcome so a late collision is diagnosable. Releases never set a spawn
freeze; only `agent-orch spawn-freeze` does. The helper route forwards
`--override-windows` to `helper_release.py release`, whose plain dry run is the
preflight before anything is staged.

Preflight checks the current welcome and PID, refreshes origin refs, and
requires a clean checkout, a reachable fast-forward commit, and unchanged
daemon requirements and helper identity. Helper changes require the helper route.
A release may run while a provider upgrade operation is open, but preflight
refuses (`provider upgrade cell rolling blocks deployment`) while any of its
cells is `rolling`; check `agent-orch provider status` first. Preflight proves
each rolled cell against the same effective pin that admission uses.
Dry-run fetches, but never checks out or restarts.
The real run checks out the target and requires a new PID and matching welcome.
If they do not appear, it restores the prior checkout and restarts the prior.

### Peers follow the release

When the installed LaunchAgent's machines configuration (`PENTACLE_MACHINES_FILE`,
`PENTACLE_MACHINES_JSON` or `PENTACLE_SATELLITE_HOSTS` in its environment) names
remote satellites, moving their pin is the release's last step. Preflight, dry
run included, requires `PENTACLE_RELEASE_GATE_EVIDENCE` to be passing merge
evidence for the exact target and refuses before any change otherwise. After the
new daemon is proven, the run calls `tools/event_push_pin.py --stage TARGET` with
the daemon's `--db` and machines configuration, and records its JSON as `pin` in
the release record. PASS and PARTIAL for an offline optional host (which catches
up from the pin when it returns) keep exit 0. A quota-limited canary skips the
zero-gaps proof, so that PARTIAL counts as a failure. The pin step refuses before
moving the pin while an online peer reports recovery gaps, because such a peer
cannot self-update and would have its pushes refused. While the new daemon still
holds the database, the step waits for it, for about three minutes, before it checks the peers. A
failed pin leaves the daemon serving, exits 8 and may leave the pin staged; inspect it before any retry. A release whose
probe failed (exit 6) does not move the pin.

The no-PID put-back rolls the pin back one release when the pin is at the commit
being left and its captured previous pin is the put-back commit. It then needs
evidence for the put-back commit, and runs `event_push_pin.py --rollback` once the
put-back daemon serves. Any other pin state is left for the release owner. See
`services/chat-stream-v2/deploy/satellite/README.md` for the pin itself.

### Stopped-store and mode-changing releases

Pause known polling readers through the stopped clone. The release waits for
launchd to drop the label and for the old daemon PID to exit. It checks both
SQLite stores, including their sidecars, for open descriptors. A transient
holder can clear within 30 seconds. A persistent holder stops the release and
the preimage log names its PID and process. The clone makes a final independent
holder check. Keep the reader pause in effect until the clone finishes.

When a candidate LaunchAgent is supplied, the tooling checks the changed
environment keys against the prior loaded job and retains the exact prior and
candidate bytes, digests and permissions in a private sibling directory named
`<preimage>.launchd`. Dry-run checks admission without creating this directory.
The real run installs the candidate after the clone, then checks the loaded
environment at the new serving PID. Automatic put-back stops the candidate
before restoring the exact prior plist and bootstrapping the prior code.
Keep the sibling directory, clone receipt and attempt log for recovery.

For an authorized later put-back, stop the candidate job with
`release_launchd.py stop <gui-domain/label> <candidate-pid>` using runtime Python.
Run `release_launchd.py install <installed-plist> <preimage>.launchd prior` before
starting the prior checkout. After bootstrap, verify the loaded mode and
permissions with `release_launchd.py verify <installed-plist> <preimage>.launchd prior <serving-pid>`,
and run the normal prior SHA and service readbacks.

Use the same `release_launchd.py stop` step for a web apply or put-back before
replacing its plist and bootstrapping. Wait for explicit job absence. If launchd
cannot establish that state within the bounded wait, hold the release for
recovery and retain the failed attempt.

### Other outcomes

With no running daemon PID, the run instead puts back the named commit: it must
already be in the checkout, be an ancestor of it and keep the requirements. The
run checks it out, starts the job (bootstrap when it is not loaded) and waits for
the welcome; it writes no record. A forward target refuses: start the daemon,
then release. Dry-run stops before the checkout.
Each real run after preflight writes one JSON record with outcome, exit code,
UTC preflight/stop/serving times, commits, PIDs, boot ID and probe verdict.
If the record directory is unset or unwritable, the script prints a warning.
A missing boot marker is recorded as null. The probe runs only when configured;
It sends 10 tells; its JSONL evidence stays beside the record. A failed probe
does not put back a serving release.
Never export `PENTACLE_RELEASE_PUTBACK_WORK` in a shell.

| Exit | Meaning |
| --- | --- |
| 0 | Released and proved, or dry-run/rehearsal finished. |
| 2 | Refused without changing the serving daemon. Inspect the reason. |
| 3 | Helper route failed before the serving daemon changed. Inspect the state. |
| 4 | Forward release failed; the prior is restored and serving. |
| 5 | Needs an operator. Preserve state; inspect checkout, PID, welcome and policy. |
| 6 | Released and serving, but the delivery probe failed. |
| 7 | Released and serving, but the `--override-windows` record or fact is incomplete. |
| 8 | Released or put back and serving, but moving the peers' pin failed. |

Use `helper_release.py` in the same deploy directory when account helper code
or its proof identity must move with the daemon. Run it with runtime Python:
`helper_release.py release "$TARGET" --work "$WORK"`, optionally with
`--hosts HOST ...`. Work must be a new private directory. It stages and proves
helpers, saves the policy bytes and mode, then rewrites only selected executor
script paths. On put-back it restores policy before restarting the prior.
Helper `--dry-run` stops before policy rewrite but leaves inert staged copies.

For rehearsal use `rehearse "$TARGET" --work "$WORK" --hosts HOST` with
`PENTACLE_RELEASE_LOCAL_HOST` set to that local machine's configured ID.
For authorized recovery use `restore-policy --work "$WORK"` or
`unstage --work "$WORK"`. Unstage removes only copies owned by this run and
not referenced by current policy, and records each removal in `state.json`.
Do not discard the run directory during review or recovery.
After helper success, verify current pin proofs, an account-bound spawn on
the local and a satellite host, and a delivered tell before lifting the hold.

### Install a helper before updating a host’s CLIs

If an old helper cannot update the installed CLIs, freeze that host and use the
digest from its current full-host freeze receipt. It must be the only live
restart window, with ten minutes to seven days remaining. Run the dry run
first, then repeat without `--dry-run` in a fresh work directory.

```sh
helper_release.py release "$TARGET" --hosts "$HOST" --work "$WORK" --dry-run \
  --hold-digest "$HOLD_DIGEST" --override-windows "Install helper before CLI updates"
```

The installer checks the helper source, Python interpreter and code identity.
It records CLI verification as pending. Keep the host frozen while updating
the accounts through normal repins. Check every active binding, including
unchanged accounts, with the installed helper’s `verify-artifact` against
the current pin before clearing the freeze for the account-bound smoke tests.
Stop on any failure. Reconcile any interrupted repin before rolling back.
