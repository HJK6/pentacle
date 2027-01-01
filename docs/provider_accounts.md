# Named provider accounts

Use named accounts to choose between provider logins on the same machine.
This feature is off by default. If you use one login, you can leave it off.

To choose a login for one new session, [check the available accounts](#controls)
and pass the account name when starting it. Changing the default affects future
sessions. To switch an existing chat, [move the conversation](#move-a-conversation).
If the account is missing, ask the host owner to check
[enrollment](#private-configuration-and-enrollment) and [availability](#usage-availability-and-re-login).

## Claude edit recording

Managed Claude launches record repository edits that would require starting a
work item. Recording allows every edit. The check uses the current seat's
assignment and explicit grants. Any item in `in_progress` qualifies. A work
item in analysis alone does not qualify.

The shared launch settings add a `PreToolUse` command for `Write`, `Edit` and
`NotebookEdit`. The hook resolves each file on the seat host and sends the
launch route and repository identities through the seat's authenticated
`agent-orch` connection. It strips logins and keeps file contents local.
Set the daemon's `PENTACLE_MEMORY_ROOT` and each peer CLI's
`memory_repo_path` to the workspace on that host. Files inside it are free,
including a bundled `process/` folder. The surrounding checkout still counts.
Outside it, the hook checks origin or, in its absence, all remotes. It follows
local clones for up to three steps. Trees without remotes and separate memory
clones are free. Claude shell calls are outside this check.

The daemon reads `edit-gate.mode` beside its database on every call. An
absent file means `observe`. Write `off` for immediate rollback. Use
`enforce` only in isolated validation until activation is authorized.
Unknown ownership, stale data, missing helpers, missing credentials and
timeouts leave the edit allowed. In the daemon log and managed `hourly.log`, `edit_gate` records
name the seat, role, route, origins, reason and outcome.
`daemon.stats` returns process-local counters under `stats.edit_gate`,
including `bare.would_refuse` and `bare.allow`.

Counts are a lower bound. Seat verification uses the database writer. If
the writer stays busy beyond the two-second call timeout, the edit can
wait about two seconds, proceed and leave no record.

Ship the matching CLI and helper release containing `tools/edit_gate.py`
on every host. Relaunch old seats to pick up the settings. After a provider
update, replay every launch route against a disposable daemon and verify
file presence and call counts. A missing hook produces no calls.

## Codex edit observations

Each managed Codex launch supplies a session `PreToolUse` hook for
`apply_patch` and `Bash`, including unified exec. It uses the same repository,
memory and attendance checks described above. It always lets the tool run,
even when Claude enforcement is enabled. The shared `off` setting stops
recording. The launcher supplies the exact reviewed hash reported by Codex
`hooks/list` for each session definition. Recheck those hashes when changing
commands or provider versions. No settings are written to account homes.

The unit is one attempted tool call, even for a patch spanning multiple files.
The helper recognizes patch headers, literal shell output paths and common
commands such as `tee`, `sed -i` and `cp`. It cannot establish whether a write
succeeded. Quoting, complex shell control flow and substitutions can mislead
it. Script internals, remote writes and later input to a running command can
escape observation. The counts depend on successful hook and service calls.

For a review window, read the retained `edit_gate` lines in `hourly.log`.
The process counter `codex.would_refuse` counts calls with no item or only
known items outside `in_progress`. Each such log entry includes a receipt.
Check flagged calls against the seat's assignment and instructions. Put only
confirmed legitimate receipts in a local file, one per line, then run from
`services/chat-stream-v2`

```sh
python3 tools/count_codex_edits.py --legitimate reviewed.txt < hourly.log
```

The report counts distinct flags, confirmed legitimate calls among them and
reviewed receipts missing from the input. A flag without a review is
unclassified. Keep review notes and log files outside the repository.

## Shell command protection

A separate Codex Bash hook runs the same `tools/search_root_guard.py` as
managed Claude accounts. It refuses searches rooted at the filesystem root, home or an extra root, and
`plutil` extractions that overwrite their input. List extra roots in
`~/.config/pentacle-stream/search-guard-roots` on that host, one absolute path
per line. Empty lines and lines that begin with `#` are skipped. If another line
is not an absolute path, the whole file is ignored. The helper supplies the same explanation to both clients. This check
is independent of work status. Ship both helpers with the host release.

## Controls

Authenticated operator clients and current token/generation-verified seats can
choose an account within their existing spawn authority, including planner SPEC
QA and evaluator commissions. Ordinary lineage, spec and phase checks still
apply. A role name, claimed stream ID, watcher or generic service token grants
no launch authority. For a fresh `agent-orch spawn --top-level --account ALIAS`,
the CLI checks the primary front-desk binding using the caller's seat credential.
A matching caller carries that credential to spawn while leaving the seat
parentless. The daemon applies normal admission, pin and pool checks.
Default changes, login, enrollment and repin remain limited
to the authenticated front-desk binding and its existing successor authority.
Authenticated operators can also read the inventory used by the pickers. Inventory
authorization failures remain visible instead of presenting an empty account list.

Pool controls are the authority for restrictions and percentage limits, which
apply to agents and orchestration. On Web, **New chat** and **New thread** show each account
by name alone and preselect the host's saved default whether or not its pool
is restricted. A spawn on a restricted account, including that default, names
the account on the ordinary spawn request, and the daemon admits a directly
authenticated operator who names it. The command line still shows the pool
state.

```sh
agent-orch account status --host host-a --provider codex
agent-orch account default set --host host-a --provider codex --account primary
agent-orch spawn --host host-a --provider codex --initial-prompt 'Continue the assigned work'
agent-orch spawn --host host-a --provider codex --account spare --initial-prompt 'Continue the assigned work'
agent-orch usage --account primary --json
```

An explicit account changes only that launch. Unknown, disabled, unavailable,
wrong-provider and unprovisioned selections fail clearly, with no alternate
account, default rewrite, model/provider change or hidden login attempt. Explicit
account choices apply to immediate and scheduled spawns. Delayed and recurring
templates retain the alias and resolve its active generation at fire time, with
current owner and pin/health checks. A default change cannot redirect an explicit
schedule. Old rows and omitted selectors retain default-at-fire behavior.

The web chat and terminal pickers expose aliases from account status,
submit the optional scalar `account`, and display the actual bound alias. Voice
actions can carry the same field. Cursor and Gemini do not support named accounts.

Canonical smoke supports repeatable `--account codex=primary` or
`--account host-a/codex=spare`. Provider-wide entries cover every included host;
host-specific entries override them. Duplicate keys, unknown cells and incomplete
explicit maps refuse before any prompt. `--dry-run` lists the resolved aliases;
receipts and failure keys include account identity. Scheduled smoke may supply
the same comma-separated declarations through `PENTACLE_SMOKE_ACCOUNTS`.
Startup tuple probes select the tuple's alias explicitly. Wrapper/delivery probes
and event-push canaries accept the same map.
Assistant bootstrap and the busy-seat probe accept scalar `--account`. The
commissioned recovery manifest accepts `target.account`; omitted selection retains
the bound predecessor alias. These tools verify the admitted binding, and retained
recovery admissions are checked again before consuming work on replay.

Bound handoff, recovery and host transfer preserve the source alias when omitted,
and fail if that target account is unavailable. Same-native-session resume and
capacity retry retain their immutable original binding. A different account needs
a fresh context handoff. Provider-native workers have no independent selector;
their account attribution requires native evidence from the selected parent
process. A different worker account requires a separate ordinary seat.

Before rolling back to a daemon that cannot interpret account-bearing schedule
rows, the deployment owner must cancel pending explicit one-shot schedules and
pause explicit recurring rules through the existing schedule controls. Preserve
their rows/receipts and defaults; never let old code fire them on a default.

Priorities, exclusions and ratios remain front-desk instructions. For
example, the front desk can explicitly launch three agents on one permitted
account and two on another. There is no ratio scheduler, fixed account priority,
percentage reservation ledger or automatic quota/auth migration.

## Pool restrictions, ceilings and exact-seat exceptions

`account status` is the source for current pool controls and eligibility.
`cap` is the revisioned runtime control or null. Deployment does not import old caps.

The current authenticated primary assistant or an operator credential can
replace a pool control through the account RPC. Use the verified pool ID or
`--account ALIAS`. The CLI resolves the provider and alias against account
status and requires a single verified pool. For a ceiling, use the exact
observed window key from status.

```sh
agent-orch account pool-control-set --provider codex --pool-id VERIFIED_POOL \
  --expected-revision 0 --operation-id ceiling-one --blocked false \
  --stop-pct 100 --window codex:10080 --reason 'Current operator ceiling' \
  --authority-ref OPERATOR_RECEIPT
```

`blocked=true` restricts a pool without a meter. Otherwise a configured ceiling refuses
at equality, including 100%. A capped pool needs a fresh successful observation
of its configured window with a future reset and reset identity; UNKNOWN is
distinct from exhaustion. Uncapped pools gain no meter prerequisite. Controls
persist across resets; a fresh below-cap observation restores eligibility.
Selection and serialized final launch admission both check the control,
including scheduled and delayed launches. The read-only pool check at selection
uses the bounded admission reader so lane updates on the feature reader cannot
queue ahead of it. The usual freshness and reset checks apply to the last healthy
usage reading. A full queue or a one-second timeout returns `account_pool_busy`
with `retryable=true` and `action_committed=false`. The daemon records no refusal.
Retry with the same idempotency key. A late result cannot start a launch.
The final check still runs in the admission transaction. A direct operator credential can
start a chat on an ineligible account by explicitly naming it, or resume a
chat on its retained account. An ineligible default is refused. A trusted
handoff, restore or transfer of the current primary or advisor can keep its
account when the daemon has a matching source generation and binding.
Ordinary agent and scheduled launches remain subject to the pool control.
Receipt-only replay starts no process. Health, identity, pin, cancellation and
host holds remain independent checks.

Every write includes an expected revision, stable operation ID, reason and
authority reference. Repeat the identical operation after a lost reply. The
reply distinguishes the original receipt from the current control; old receipt
replay cannot restore an old value. A relaxation also needs
`--supersedes-authority-ref` matching the current control and a distinct new
authority reference. Clear with `--blocked false --stop-pct none --window none`;
the clear remains revisioned and audited.

Agent text and attachment input to a restricted seat fails immediately with
terminal `pool_at_cap`, `pool_blocked` or `pool_usage_unknown`: nothing is pasted,
queued or scheduled for automatic redelivery. The same refused ID retains its
known refusal after reset. Inspect status and choose a new request ID for a
later attempt. Already-pasted input keeps its existing uncertain/Enter-only
recovery; it is never relabeled as untouched input.

The current primary and configured advisor are exempt as sender and recipient.
Operator-credential input also passes. Agents receive a terminal next-step
message and can ask the primary for an exact-seat exception when their work
needs the chat. Their child spawns still need ordinary eligibility. For one
immediate spawn the primary or operator can supply `--pool-override-reason`
and `--pool-authority-ref`. That exception is bound to the payload, pool and
control revision. A revision change before final admission makes it stale.

When an ineligible launch uses the direct operator pass or one-spawn override,
admission creates an enabled exact-seat override for that new generation.
Existing chats acquire no override from a pool edit. The override is visible
in status, applies from the first turn and ends with the seat generation.

```sh
agent-orch account seat-override-set --stream host-a:worker \
  --expected-generation GENERATION --expected-revision 0 --operation-id seat-one \
  --enabled true --reason 'Continue bounded work' --authority-ref OPERATOR_RECEIPT
```

An exact-seat override permits input and suppresses cap notices until revoked
with `--enabled false` and the current revision. It survives pool edits but
never extends to children, other destinations, a successor or a new generation.
Status shows active overrides alongside current controls.

Fresh autonomous work at a measured ceiling gets one urgent checkpoint reminder
and, after 120 seconds from proved submission, one primary BLOCKER wake if a
fresh later capture still shows working. UNKNOWN, offline and stale captures
produce no alert. Authenticated operator input suppresses pending reminders and
flags through the next proved idle boundary after submission, with no same-input
native queue remaining. Missing or uncertain evidence keeps suppression, visible
in status. No process is killed, and lag or already-admitted work can overshoot:
this is admission/input throttling, not a hard spending limit.

Rollback to an older daemon requires the release owner to hold affected new
admissions and settle pending starts first. Preserve pool and seat controls and
their receipts. Roll back the paired daemon and renderer. Verify the previous
daemon's behavior against the existing controls before clearing the window.

## Close seats on an account

The current primary assistant or an authenticated operator can preview or
close the open seats bound to a provider pool across hosts.

```sh
agent-orch account close-seats --provider claude --account example \
  --reason 'Retire work on this account' --keep host-a:review --dry-run
```

Each keep entry must be an open seat on that account. The command skips those
seats and the bound primary and advisor. It closes targets leaf first, transfers
surviving children to the front desk and returns one outcome per seat. Pending
child spawns or failed target descendants keep the affected ancestors open. A
failed row exits nonzero. Repeating the command after the failure settles closes
remaining targets. The command leaves the pool control unchanged.

A send to a seat closed by account control gets a terminal explanation with
the account and reason, including when the host is unreachable. Open parents
and transferred children receive the relevant notice. When someone else ran
the close, the primary gets the command summary.

The primary gets one alert for an exempt seat on a restricted pool per seat
generation and control revision, and one at the measured ceiling per control
revision and reset identity. Three distinct refused attempts from the same
verified sender generation alert the primary for restricted or capped launches,
messages to an ineligible seat, and messages to an account-closed seat. A replay
counts once. Missing usage readings do not add to the refusal counters.

## Revalidate an identity-conflict flag

A successful ordinary probe does not clear a previous identity conflict. The
authenticated front desk can explicitly revalidate an already enrolled, active
generation after checking its status. Copy its exact generation and
`health_revision` from that readback; do not guess the revision.

```sh
agent-orch account status --host host-a --provider claude --account primary
agent-orch account revalidate-health --host host-a --provider claude --account primary \
  --login-generation login-one --expected-revision 7 \
  --operation-id desk-revalidation-one --reason identity_reviewed
```

This control requires enabled account policy and a managed host. It performs one
bound native observation with the existing identity and freshness checks. Only
an unchanged identity-conflict row can become healthy; a newer failure, revision,
generation or binding change refuses the transition. Authentication must be
verified again for every request. No login, account selection, default change or
session migration occurs. The old failure remains visible as history.

The audit receipt and health transition commit together. Reusing an operation ID
with the same arguments reads its original receipt without another native call;
changed arguments refuse. A replay is historical: check current status before
admission, since a later failure may have changed health again. Interrupted
requests never heal or automatically retry. On daemon restart their pending
receipts become interrupted, including while policy is off, without changing
health or defaults. A new explicitly chosen operation ID can proceed through
the existing host locks. Store connections alone do not interrupt requests.

Launch admission, first-input artifact checks and recovery-status host probes
share the collector's per-host mutex. The mutex is first-come, first-served and
the collector queues one routine observation per host at a time, so a launch or
first input waits for at most the observation already running on that host.
Hosts are still collected in parallel. Coordinator-only status reads remain
available while host work is running. A failed host command preserves its
bounded scalar error code, such as `account_busy` or
`provider_executable_missing`; provider output and arbitrary context are not
copied into that error. A separate process can still hold the registry flock.

The default RPC deadline is 210 seconds, as for a probe; explicit shorter
deadlines are honored. Host queue time can exceed a caller's deadline. Read the
same operation's receipt/status instead of blindly repeating provider work.

## Move a conversation

Prepare the source conversation's checkpoint, including its objective, current
work, evidence and outstanding actions. The front desk supplies it through the
existing handoff prompt interface; the operator need not repeat the conversation.

```sh
agent-orch spawn --handoff --handoff-from host-a:conversation --host host-b \
  --account spare --initial-prompt-file /absolute/checkpoint.md
```

A thread's lead moves with `thread replace --account` instead. See
[Replace a thread's agent](reference/thread-ledger.md#replace-a-threads-agent).

For the current seat, omit `--handoff-from`. This is the ordinary handoff path:
it carries context through the initial prompt and transfers existing custody,
using the existing successor-delivery, busy/uncertain-action and retirement
protections. A managed handoff without a nonempty checkpoint/prompt refuses before
launch. The predecessor's binding remains immutable; the successor gets a fresh
native session in its selected home. No native cross-account resume, transcript
copy or credential copy is performed. A pending or failed handoff is reported
through the existing receipt; its source is preserved when delivery is unproved.

## Private configuration and enrollment

`PENTACLE_PROVIDER_ACCOUNT_POLICY` optionally names a mode-0600, owner-controlled
JSON file. With no file, the feature is off. A minimal disabled policy is:

```json
{
  "enabled": false,
  "managed_hosts": ["host-a", "host-b"],
  "cells": [
    {"host": "host-a", "provider": "codex", "alias": "primary"},
    {"host": "host-a", "provider": "codex", "alias": "spare"}
  ],
  "bindings": [],
  "executors": {},
  "watchers": {}
}
```

`managed_hosts` allows a staged rollout. An untouched host keeps its existing
launch path. While policy is enabled, removing a previously managed host from
that list refuses new launches there. Disabling the whole policy restores the
legacy path for ordinary new launches even when account rows remain; explicit
account choices and resumes of bound named-home conversations still refuse.
Missing entries in `cells` are not invented accounts. Configured but unenrolled
entries appear as unconfigured. Defaults live in the daemon's transactional
store, survive restart and carry a revision. Selection reads a complete
account/default revision once before launch.

To manage only selected providers on a host, add an explicit provider scope:

```json
{
  "enabled": true,
  "managed_hosts": ["host-a"],
  "managed_providers": {"host-a": ["codex"]}
}
```

This is a scope fragment; enrollment receipts, cells and executors still need
their normal configuration. Omitting `managed_providers` keeps the existing
host-wide behavior. When present, its keys must exactly match an explicit
`managed_hosts` list, and each value must be a list containing only `codex`
and/or `claude`, without duplicates. Empty lists are allowed. Invalid scope
configuration refuses startup rather than guessing which provider is managed.

An ordinary new launch of a never-managed provider outside scope keeps its
legacy path. Explicit account choices and bound named-home resumes outside
scope refuse. Removing a previously managed host/provider also refuses new
legacy launches there while its retained account bindings exist. Missing cells,
missing defaults and failed enrollment never select a legacy or alternate
account. Existing bound seats keep their homes and attribution. Account
mutations, automatic probes, health revalidation and startup receipt imports
respect the same provider scope; read-only status preserves historical rows.
Raw command launches still refuse whenever any provider on the target host is
managed. Provider-less admissions also refuse while retained account rows exist.

Each enrolled host has a private mode-0700 directory containing its mode-0600
`~/.config/pentacle/provider-account-host.json`. Its configuration contains:

- `host`, absolute `registry` and managed `root` paths; both outside repositories,
  shared memory and synchronization roots.
- `cells`, keyed by `provider:alias`, with `enabled`, secure `profile_ref`, pinned
  `executable`, exact `version`, `executable_sha256`, `platform` (`macos` or `wsl`),
  `model`, `effort`, trusted absolute `cwd`, and an allowlisted non-secret
  `bootstrap` mapping. A wrapper can also specify the native `observer_executable`
  and its SHA256; launch keeps the wrapper while transcript proof uses the native
  executable. The launch preserves the wrapper's non-secret secure-store/keychain
  configuration and pins its native executable from the binding; credential
  values and inherited native-executable overrides are excluded.
- The intended `expected_provider_id`, or an `expected_email` from secure account
  records for the first login. Native status must verify that identity before
  the returned UUID is pinned and before the minimal subscription turn. Email is
  checked in memory and omitted from readbacks. If both expectations are supplied,
  both must match.
- `browser_helper`, with the path of a browser helper you install yourself and its
  SHA256 (this release includes none), and a configured `claude_usage_command` using the existing usage adapter.
  Existing secure browser/profile and Keychain setup remains host-owned.

For a bound Claude observation, the host passes its original freshness timestamp
to the named usage adapter. The adapter keeps the same `/usage` process alive
while the display is waiting for a fresh account-matched cache write. It exits on
that write, a confirmed terminal failure, or the existing timeout and then cleans
up its owned process and socket. The host independently verifies the login
identity and final cache timestamp before accepting the observation.

The daemon's `executors` map selects each host's reviewed Python and host-helper
script through the existing authenticated host transport. `bindings` imports
verified non-secret host enrollment receipts. Profile references stay host-local.
A stale startup receipt never reactivates an older generation.

### Explicit bound-executable upgrade

A healthy generation can be independently enrolled with an alongside, pinned
native executable and then imported with `agent-orch account upgrade`. The
enrollment path used by `relogin` still requires a native authentication failure;
when authentication has been restored but the health row remains
`auth_unhealthy`, the same-generation health repair can clear it without
enrollment. Upgrade never starts login, retries authorization, changes the saved
default or rewrites existing session bindings. The current authenticated front
desk must own the operation.

The deployment owner freezes admission for the exact host before enrollment,
records the hold's reason/set_at/held_until tuple and retains all generations and
journals. Keep the native vendor subtree intact, pin its native hash/version in
the host cell and preserve the predecessor executable/home. Before login, the
operator must be ready in a browser with a tested localhost callback route.

The reviewed receiver checkout supplies the one private URL relay:

```sh
python services/chat-stream-v2/tools/provider_account_operator_login.py \
  --policy /absolute/private-policy.json --host host-a --provider codex --account primary \
  --login-generation login-one --new-generation login-two --operation-id upgrade-one \
  --ref message:operator-request-id \
  --expected-version 'codex-cli PINNED_VERSION' --expected-executable-sha256 "$NATIVE_SHA256" \
  --reason approved_bound_executable_upgrade
```

This command verifies the live assistant binding and calling seat token, reads
the host executor paths from the owner-controlled policy, and reserves the exact
upgrade intent with the coordinator before invoking the host over configured SSH.
The managed policy must be enabled, the host must advertise the required mutation
clearance guard, the real hold must remain valid, and no repin may be unresolved.
The coordinator supplies the immutable current pin and host clearance; missing
clearance or coordinator reachability refuses before sign-in. The relay emits
exactly one validated HTTPS authorization URL to the authenticated binding's
private composite as a `problem` note referencing the message, report, or tell
that started the enrollment, then creates a separate Done / Not yet action prompt. Only
publication/prompt IDs and the safe native outcome reach stdout. Done is not
login proof: native completion, subscription identity and the minimal turn must
all succeed. No automated browser broker is used in this mode.

The host CLI option `--operator-browser-fd 3` is Codex-enroll-only. It accepts an
inherited open write pipe/socket >=3, closes it after one bounded URL, and makes
it non-inheritable by native children. Do not redirect it to a file, terminal,
stdout or stderr. The relay owns its SSH child and has a 320-second deadline,
beyond the host's 300-second enrollment alarm. Never log URLs, codes or tokens.

After native success the relay imports the exact verified enrollment through the
coordinator while retaining the same live hold. For an uncertain import, inspect
it with the same immutable arguments and operation ID:

```sh
agent-orch account upgrade --host host-a --provider codex --account primary \
  --login-generation login-one --new-generation login-two --operation-id upgrade-one \
  --expected-version 'codex-cli PINNED_VERSION' --expected-executable-sha256 "$NATIVE_SHA256" \
  --reason approved_bound_executable_upgrade --timeout 210
```

The receiver hashes the operation ID exactly as the relay does for host journal
lookup. It reads only the completed enrollment receipt and observes the new
active host generation. Provider/subscription/pool, cell, home, native pin and
coherent usage must agree. It compares the old active generation/health revision,
saved default and unexpired unchanged hold immediately before atomically writing
the new binding, observation and successful receipt. It refuses workers,
watchers, OFF policy, unmanaged providers, stale generations and split evidence.
The default deadline is 210 seconds.

Use the same arguments and operation ID to inspect an uncertain import. Pending
retry repeats only status/observe; startup never completes it. A completed replay
still requires FD authentication and enabled managed policy, but no surviving
hold or old active generation. It returns historical evidence, not current
headroom. Changed arguments under the same ID refuse. A failed import leaves the
old receiver selection intact even if the host has activated the new generation.

Before releasing only the unchanged owned hold, prove host/receiver agreement,
unchanged default and immutable existing-session attribution. A deployment owner
must separately authorize installation, helper/CLI rollout, receiver activation
and actual launch qualification. Source tests are not activation proof.

Rollback is OFF safe parking. Before host activation, restore only non-secret
config/policy preimages. After activation, keep admissions frozen and disable
policy; verify legacy admission and explicit named/bound-resume refusal before
releasing the owned hold. Preserve all generations/journals for a supported
same-operation import or separately authorized fresh login. Never restore token
bytes, a database snapshot or an old registry pointer. Existing bound seats may
drain with immutable attribution.

Enrollment is an explicit rollout step, not a startup side effect. Use the host
helper on the selected host only under the deployment owner's live grant:

```sh
python /absolute/provider_account_host.py enroll --provider codex --account primary \
  --login-generation unenrolled --operation-id enrollment-one --new-generation login-one
```

The helper resolves the home and browser profile from private configuration. It
performs native login in the final absolute generation home, validates subscription
identity/storage, makes a minimal turn with the configured model/effort and
activates atomically. Codex uses explicit `CODEX_HOME` with file credentials;
Claude uses explicit `CLAUDE_CONFIG_DIR`, directory-specific native Keychain on
macOS and file storage on WSL. OS `HOME` remains unchanged. On WSL, helper
children and account-bound seats get a live `WSL_INTEROP` resolved at launch:
the current value if its socket accepts a connection, otherwise the first live
`/run/WSL/*_interop` socket. Without one, every Windows call (Claude Code's
startup registry probe included) stalls on the boot session's dead socket.
New homes are 0700;
registry and credential files are 0600. Auth-environment overrides are scrubbed;
paid API/Console authentication is rejected.

Never copy refresh tokens or rename a Keychain-bound home. Only the allowlisted
non-secret bootstrap is provisioned. A wrong, failed, cancelled or locked-store
login leaves existing bindings and peer accounts intact. A busy browser profile
is refused; the enrollment attempt closes only its own browser session. Missing
profiles or human authentication needs return a safe code. The front desk drives
the flow to that step and supplies the specific host/account browser instruction.
Authorization URLs/codes and credential contents are not logs or evidence.

A Codex cell may instead name `adopt_home`, an absolute private (0700, owned,
non-symlink) home that is already signed in to that account. The `adopt` action
takes the same arguments as `enroll` and registers that home in place. It runs no
login, never creates, copies, moves or renames credential files, and writes only
absent bootstrap files. Activation still needs the pinned binary, the expected
subscription identity, a minimal turn and an unchanged identity reread. The
registry accepts only the configured adopted homes outside the generation layout.
Retained `config.toml` must pass the same key allowlist and file-store policy as
bootstrap configuration; adoption refuses invalid contents before native execution
and preserves accepted files. Each home belongs to one `provider:alias` cell;
duplicate configuration and reassignment of a registered home are refused, including
after a host executor restart. The same cell may adopt a new generation in place.
The minimal turn must return exactly `OK` after surrounding whitespace is stripped.

Each managed Claude home's own `settings.json` carries `"feedbackDrafts": "off"` (a feedback-draft card can capture an unattended seat's input). The bootstrap manifest allowlist refuses the key, so add it to the home's `settings.json` by hand after provisioning.

A new Claude home gets a `CLAUDE.md` link to the machine's `~/.claude/CLAUDE.md`
as the last step of an accepted login, if that file exists and the home has no
`CLAUDE.md`. A link that cannot be made never fails the login; the receipt then
carries `"shared_rules": "link_failed"`. After an automatic re-login the daemon
logs it. In every case the next start reports the missing file.

Each pinned Claude start also checks the home, in the same `verify-artifact` call
that proves the binary. The seat starts in any case. If `CLAUDE.md` is missing
although the machine has `~/.claude/CLAUDE.md`, or is a link that leads nowhere,
the start answer has a line in `warnings` (`agent-orch spawn` repeats it on
stderr), the daemon logs `action=shared_rules_missing` or
`action=shared_rules_broken`, and the front desk gets one notice for that home.
A repaired home that breaks again is only logged and answered. Without a CLI
release pin the home is not checked.

## Usage, availability and re-login

Usage reads the bound home, joins native identity coherently and reports every
applicable window. Accounts on different hosts sharing the same verified pool
produce one pool readback using the latest observation; percentages are not summed.
The readback includes timestamps, freshness, reset, original identity, conflict
and configured cap. Missing/stale/incomplete usage is visibly unknown, never zero.
Freshness gates only explicitly capped pools, using the existing account-policy
`observation_max_age` (default 600 seconds). It is informational for uncapped pools.

Codex may emit an `account/updated` status before or after its first
`account/read` reply. Only an exact `authMode`/`planType` status for ChatGPT is
accepted, and its plan must match the first authoritative account reply. The
one tolerated extra key is the non-identity `reason` (a string or null) that
Codex 0.177 adds; it is ignored and the two identity fields are still compared.
Announcements never verify identity. Identity-bearing, malformed or conflicting
notifications refuse the observation with `provider_identity_changed`. The
account reads before and after quota collection must agree, and the quota
provider and pool identity must match the bound account. A successful ordinary
observation never clears sticky account health.

Claude's native cache writer throttles updates for 60 seconds. Bound observations
wait, when needed, for cache-write eligibility under the existing host slot,
with a 61-second monotonic limit and one native usage collection. Freshness is
measured against the observing host's own start time; another native writer's
same-identity fetch during that operation is valid. A stale, missing or malformed
cache returns `provider_cache_stale` and a failed collection, preserving account
health. Actual identity disagreement still refuses and marks the account unsafe.
Neither result clears an existing authentication or identity failure.

A bound observation may run 180 seconds on the host, and the service waits 200
seconds for it. Without `--timeout`, `agent-orch account` waits 210 seconds for
`probe`, `revalidate-health` and `upgrade`, 415 seconds for `relogin` and
`repin`, 330 seconds for `pin-set` and `pin-status` with `--pin-file`, and 30
seconds for every other action. An explicit shorter timeout is honored. Time queued behind
another cell can exceed the caller's deadline; that is a caller timeout, not an
identity failure or permission to retry login. The daemon operation remains
bounded. Enrollment retains its prior budget and immediate identity readbacks;
a throttled second enrollment readback can still refuse safely. Existing falsely
marked health rows require a separately authorized disposition, not automatic
healing from a successful usage probe.

Pool ceilings live only in revisioned daemon pool controls. Account status exposes
`cap` and effective `eligibility`; it does not expose an informational legacy cap.
The daemon ignores the obsolete policy cap key. Operators may remove that key
from their private policy files as a separately authorized configuration cleanup.

`usage_reading_grace_seconds` is the daemon policy setting for last-healthy
reading validity (default 7200 seconds). A failed collection does not refresh
that timestamp. A passed capped-window reset or an identity conflict invalidates
the reading immediately. Uncapped pools do not require a quota reading.

`usage_cap_warning_margin` defaults to 2 percentage points. The bound front desk
receives one warning at the cap minus this margin, rearmed by a reading below
the line or a control revision change, not by source reset identifiers. Blocked
and uncapped pools never warn. A capped pool with no actionable reading sends
one problem tell with its reading age and collection error, then one recovery
tell when the reading becomes actionable again.

The automatic blocked-pool exemption admits only its service-authenticated,
retained advisor restore spawn, not ordinary advisor-shaped requests. Explicit
authority overrides retain their existing behavior. Blocking does not automatically
clear at reset; existing authority supersession rules remain unchanged.

Transcript-derived usage retains the original per-stream generation binding and
native identity separately. Reopening a stream or changing a default cannot
rewrite historical attribution. Legacy unknown identity remains unknown, and a
native identity disagreement remains visible.

An authenticated bound probe or watcher auth failure marks only the affected
host/provider/account generation unavailable and records a typed fact through
the existing error-alert path. Alert delivery follows the existing configured
alert policy. Other independently enrolled hosts and accounts remain usable.
Quota, capacity and transport failures do not trigger login or an alternate spawn.
A Claude status response with `loggedIn: false` and exit code 0 or 1 is a native
authentication failure. Other status failures retain their typed outcome.
A successful usage read alone cannot clear an unavailable login.

The front desk can request targeted repair when ready:

```sh
agent-orch account probe --host host-a --provider codex --account primary --login-generation active
agent-orch account relogin --host host-a --provider codex --account primary \
  --login-generation active --operation-id repair-one
```

When relogin must start enrollment, it verifies actual auth failure, uses
same-cell/host serialization, the existing 900-second cooldown and three-attempt
hourly limit, and a fresh final home. A valid bound observation can instead clear
an existing `auth_unhealthy` row without enrolling. An uncertain reply is
inspected using the same operation/generation instead of starting another login.
Wrong-account, human-step and failed outcomes are safe metadata; no healthy peer
account is logged out or moved.

After an operator restores authentication in the existing host home, the same
generation can recover through this explicit `relogin` request. The daemon runs
the bound observation and clears `auth_unhealthy` only when the current active,
enabled row still matches the captured health revision and the observation passes
the shared identity and collection checks and has valid window structure. Native
freshness enforcement remains in the host probe. That transition increments
the revision and stores a receipt atomically. Repeating the same operation reads
its receipt; a current healthy row is a no-op and creates no receipt. An auth
failure keeps the row `auth_unhealthy` but records the new failure time, advances
its revision and emits the existing alert before the usual enrollment path.
Ordinary usage observations never clear `auth_unhealthy`, and neither this path
nor enrollment clears `identity_conflict` or a disabled generation.

This release ships no recovery wrapper and no credential watcher. Repair an
account with `agent-orch account probe` and `agent-orch account relogin` as shown
above. A watcher you run yourself uses a fixed host-watcher principal with a
private token file.
The policy's `watchers` maps `host:account-watcher` to `host` and `token_file`.
Only that authenticated host watcher can submit trusted observations/failures;
ordinary workers may report only their own launch cell. Pending requests keep
stable IDs through daemon outages. Provider-global legacy recovery refuses while
managed mode is active.

## Release and rollback

Merge source with the feature off. Runtime repins, restarts and enrollment are
separate deployment-owner grants; a source merge is not activation. Use the applicable repository gates and independent final-candidate QA, preserve
non-secret config/code preimages, coordinate shared resources and prove the
actual deployed journey under the deployment owner's grant.

Enable only compatible launch, local/satellite ingest, usage and recovery consumers
at their accepted artifacts. Bind real evidence to source/config/binary hashes,
login generation and live process identity. Preserve healthy legacy homes.

Enable policy and configure each managed host/provider's saved default in the
same activation window; verify an ordinary spawn with no account override.
An enabled host without a saved default refuses ordinary spawns.

Disabling account policy parks new launches for every retained enrolled
host/provider. Raw commands are refused on enrolled hosts. Management readback,
reports and owner-directed draining remain available; new work to an old release
is fenced by the active exact pair. Retain binding and
default rows; no database restore or account-row deletion is needed. Use the
existing handoff before reverting to a binary that
cannot understand named transcript roots. Keep saved defaults and immutable
bindings coherent. Never restore stale token bytes, wipe homes or log out another
account as rollback. Missing host/provider/account enrollment is incomplete and
must be reported explicitly.


## One exact fleet release pair

`provider_cli.release_pin` is the daemon-owned desired state for both providers.
Its schema-1 JSON carries a positive monotonic revision and `providers`, whose
`claude` and `codex` entries have exact semver `version` and an `artifacts` map.
Artifact keys are `darwin-arm64`, `darwin-x64`, `linux-arm64` or `linux-x64`;
both providers must cover the same reviewed platform set. Each entry supplies
HTTPS release `provenance`, `native_sha256` and `resource_sha256`. No host or
account selects a different desired release. Paths stay in host configuration.

A deployment owner prepares the reviewed complete snapshot outside source:

```sh
agent-orch account pin-status
agent-orch account pin-set --pin-file /absolute/reviewed-pair.json \
  --expected-revision 0 --operation-id initial-pair --reason reviewed-release
```

First initialization uses revision 0 only on a pristine installation: no pin,
initialized marker or pin-history rows. The snapshot supplies revision 1.
Every later move, including rollback, supplies the next revision and both
providers. An unchanged provider retains its artifact map. The receiver commits
the pair, prior record and immutable receipt atomically. Identical operation-ID
replay returns its historical receipt; changed payload or stale CAS refuses.
After initialization, a missing or corrupt pin parks managed admission,
independently of account-policy OFF. Partial marker/history states never become
pristine. Minimum-only installer manifests never attest exact managed admission.

### Upgrade a provider's CLI release

After initialization, move one provider to a new release with one command, run
by the bound front desk or an operator-authenticated connection:

```sh
agent-orch provider upgrade codex 0.161.0 [--allow-waiting] [--canary-only [--canary-cell HOST:ACCOUNT]] [--canary-model ID]
agent-orch provider status [--json]
agent-orch provider cancel codex
agent-orch provider abandon codex --ack "why the split is accepted"
```

The daemon owns one durable operation per provider (`provider_cli.upgrade:<provider>`,
terminal receipt `provider-cli-upgrade:<operation id>`). It survives a daemon
restart or a closed caller, and generates every id; rerunning the same command
attaches to it or resumes a parked one. A Codex and a Claude operation may be
open together. Without `--allow-waiting`, an open seat on any eligible cell
returns `drain_required` with the seats and changes nothing. A blocked or capped
pool refuses at preflight; no override is granted.

1. **Staging.** Each online host's helper (`release-stage`) downloads every
   pinned platform from the official source, verifies the publisher signature
   (npm registry ECDSA key for Codex, the Anthropic release GPG key for Claude,
   both pinned in `provider_cli_release_host.py`), the archive hashes and, on
   macOS, the team identifier, then installs it read-only under
   `<release_root>/<provider>/<version>/<platform>`. Hosts must agree on every
   hash, or the operation ends `failed_before_mutation`. A missing verifier
   refuses `release_verifier_unavailable`; an unpinned signing key refuses
   `release_verifier_key_unknown`. A publisher key rotation therefore needs a
   reviewed code change to the pinned key before the next upgrade.
2. **Candidate rule.** The pin does not move until promotion. While the
   operation is open and the provider's active entry still equals its base, a
   cell the operation repinned is admitted on the *effective pin*: the active
   pin with that provider's entry replaced by the candidate and revision + 1.
   Every other cell stays on the active pin. `account pin-status` reports such
   cells with reason `upgrade_candidate` and lists open operations under
   `upgrade_operations`.
3. **Cell roll.** One cell at a time, empty homes first, a non-default account
   as the canary. Under a provider-scoped admission hold on that host (TTL 900
   seconds): wait out in-flight launches, `services-stop`, `release-select`,
   repin with a generated generation, then a sealed hidden canary spawn at the
   lowest test tier that must reply with its marker. In every outcome services
   restart and the operation compare-deletes only its own hold.
4. **Outcomes.** Retry outcomes (a held host, launch in flight, hold lost, home
   busy, one timeout) retry for 10 minutes, then wait for a drain or park.
   A hard failure (identity, artifact, canary) reverts the cell under the same
   hold and rolls back every rolled cell; the operation ends `rolled_back` with
   the pin unchanged. A park (`maintenance_service_busy`, a revert that fails,
   `provider_entry_changed` after a manual `pin-set`) names one next action and
   notifies the commissioning seat.
5. **Promotion.** When every eligible cell is rolled, the daemon sets the pin in
   one step (`<operation id>-promote`) and ends `done`. Offline, unhealthy or
   parked cells are skipped; a later `provider upgrade <provider> <active version>`
   catches them up with the same roll and no promotion.

`--canary-only` rolls one cell and stops in `rolling` with next action
`provider cancel`. Cancel reverses it. To rehearse on a particular host and account,
add `--canary-cell host-b:primary` to `--canary-only`. The cell must be eligible.
If occupied, the command reports its seats or waits for that cell alone with
`--allow-waiting`. Staging still checks agreement across online hosts. Repeat
the same target to resume. Changing or omitting it cannot redirect an open trial.

`abandon` ends a parked operation without
touching cells and lists cells left off the active pin. Exit status is non-zero
for `rolled_back`, `failed_before_mutation`, `drain_required`, `parked` and
`abandoned`.

**Provider-scoped hold.** `v2_spawn_admission_hold.provider` is NULL for every
writer except the upgrade operation. A scoped hold refuses only spawns resolving
to that provider; a deploy or operator freeze over it rewrites it host-wide.
Unscoped hold digests are unchanged.

**Host configuration.** The private helper config adds `release_root` (absolute,
private) and `maintenance_services`, a list of
`{"name", "providers", "stop", "start", "verify"?, "process_roots"}` entries
naming services that hold a provider home open (for example the Codex app
server or the usage-state collector). Stop runs the stop commands, then sends
SIGTERM only to remaining unmanaged same-user processes executed from a
declared root, and refuses `maintenance_service_busy` with each pid and path
after 30 seconds; it never sends SIGKILL. The helper refuses the whole list
(`maintenance_services_invalid`) if a root overlaps `release_root`, a cell's
resource roots, or a binding's executable or observer directory.

### Prepare serving homes before first enforcement

Pristine installations keep ordinary managed launch and input available under
their existing account policy, health and enrollment checks. There is no
preparation RPC, lease or flag. Historical admissions record `pre_enforcement`;
later read-only artifact observations do not rewrite their original attribution.
Enrolled/OFF and raw-command refusals still apply.

Under the deployment owner's separate window, the authenticated front desk may
prepare a same-home successor before the first pin exists:

```sh
agent-orch account repin --host host-a --provider codex --account primary \
  --login-generation current-generation --new-generation prepared-successor \
  --operation-id prepare-one --expected-pin-revision 0 \
  --target-pin-file /absolute/reviewed-pair.json \
  --expected-pin-digest EXACT_REVIEWED_PAIR_SHA256 --reason reviewed-release
```

This requires the complete revision-one pair, its exact digest, current FD
authority, required-clearance consumers, a real unchanged host hold and the same
native/home/identity proofs as an active-pin repin. The immutable repin row owns
its target and recovery history. Active-pin requests reject `target_pin`.
Historical success, non-split settlement, canonical tails, restart and expired
window recovery retain their existing rules, anchored to that row's target.
A no-op creates no unused generation. First enforcement cannot bypass an
unresolved attempt or silently accept preparation for a different pair.

Readiness is server-derived on the existing privileged status/set controls:

```sh
agent-orch account pin-status --pin-file /absolute/reviewed-pair.json
agent-orch account pin-set --pin-file /absolute/reviewed-pair.json \
  --expected-revision 0 --expected-readiness-digest READINESS_DIGEST \
  --operation-id initial-pair --reason reviewed-release
```

`candidate_pin` and `initial_readiness` are separate from the absent active pin.
The optional readiness digest compares a census; it grants no authority. The
first set refreshes native/resource and managed-launcher proofs (at most120
seconds old), consumer identity, bindings, health, policy and defaults. It pauses
new reservations and waits outside global locks for already-dispatched creation.
Unknown/late creation, starting or misrouted seats, unresolved account work,
maintenance fences, uncertain input and untransferred closed-parent custody
refuse promotion. Compatible existing input remains available during the wait.
The final short input-order boundary and database transaction compare the same
snapshot and commit pin, history, marker and observations together. Failure
releases only its owned admission pause and leaves pristine service available.
An owned daemon restart aborts the old pause without forgetting late reservations.

Input readiness uses the current open-session census. Unresolved receipts for
verified concrete closed or missing stream IDs do not block initial promotion;
their original delivery state is unchanged. Current open holders and unknown,
malformed or configured logical/composite targets remain blocking. No receipt is
acknowledged, replayed or waived by this projection. A reopened holder or changed
lifecycle still invalidates the same-transaction snapshot.

`initial_readiness.input_obligation_counts` reports `blocking` and `not_open`.
These are diagnostics. Only the blocking projection enters the snapshot and
readiness digest, so unrelated historical receipt churn cannot invalidate the
security decision. A late tell proof uses the original same-ID evidence path
described in [tell delivery proof](tell_delivery_proof.md). Non-derivable send
IDs cannot use voice/dot-email proof reconciliation; unresolved custody needs an
authorized lifecycle disposition. Status alone settles no input obligation.

An explicit initial parking decision can be supplied with
`--initial-parked-cells-file`: a JSON array whose entries contain exactly `host`,
`provider`, `account`, `generation`, `reason` and `decision_ref`. Every retained
cell stays counted; omission never parks a cell. A parked cell must have no
running or queued managed obligation. Its exact generation refuses managed
admission/input after first enforcement, even if its bytes happen to match.
Only a later authorized catch-up can lift that disposition. Status reports it
as pending/parked, never fleet convergence. The caller must obtain the explicit
capacity-loss decision before sending this file.

### Home-scoped maintenance input fence

Provider upgrades do not use this fence; see
[Upgrade a provider's CLI release](#upgrade-a-providers-cli-release). Use it for
hand maintenance of one occupied home.

The existing privileged spawn freeze can also fence physical input to one
server-derived home. Supply all five scope fields together:

```sh
agent-orch spawn-freeze --host host-a --reason reviewed-home-slot --ttl 600 \
  --input-provider codex --input-account primary \
  --expected-login-generation current-generation --maintenance-id slot-one \
  --expected-hold-digest absent
```

The authenticated operator/local-admin path remains available. The daemon
derives the home and captures current binding/session generations, creates the
real host admission hold plus a durable input slot atomically, then settles
dispatched creation outside locks. It never overwrites another slot or hold.
The home writer orders after an in-flight physical action; every later paste,
Escape, Enter, compaction or resumed brief rechecks the durable fence. Other
homes' existing work stays available; the host hold still refuses ordinary new
launches on that host. Management, checkpoint/report and close remain available.

**Delegated hold.** A token-verified loopback seat that is neither Dot nor scoped
can also supply
`--delegation-dispatch DISPATCH_ID --delegation-ruling TELL_ID` on both commands,
with all maintenance fields on freeze and the same maintenance ID and comparison
digests on clear. The daemon verifies a landed operator-origin dispatch to that
seat generation and a tell with verified peer provenance from the current
independent advisor binding. The tell must contain exactly one canonical line:

```text
DELEGATED-HOLD v1 dispatch=DISPATCH_ID actor=STREAM_ID/GENERATION host=HOST maintenance=MAINTENANCE_ID ttl_max_s=900
```

The requested TTL must fit the ruling and be at most 900 seconds. Each dispatch
and ruling is reserved atomically for one host, maintenance ID and seat generation;
retries replay the same receipt, and clear or expiry never renews the grant.
`owner.delegation` records the operator source, scope and advisor binding snapshot.
Clear checks that immutable reservation and the existing host proofs, so advisor
rotation or tell eviction after acquire does not prevent clear, including expired
recovery. A rotated advisor before acquire must reissue the ruling; a changed seat
generation must be resolved with the advisor before acquiring, or use the existing
operator-shell clear after acquiring. The daemon never silently rebinds either
generation. Invalid grants return `maintenance_delegation_invalid` with a reason;
reuse returns `maintenance_delegation_consumed`. This grants no other privileged
RPC and requires neither seat operator authority nor a local-admin token.

Frozen ingress, including a temporarily closed target, returns
`provider_cli_input_maintenance`, `not_landed`, zero attempts and
`retry_after_maintenance`. It stores no refused body or background replay queue.
The sender retains that body/logical ID. Already accepted or possibly pasted
work keeps its original receipt/custody; an Enter blocked after a tell paste
records `pasted_unsubmitted` and same-ID replay never pastes again. Reconcile
unknown/pasted work from evidence instead of resending it.

Read slot and hold digests from `account pin-status` (`input_maintenance`) or the
freeze response. Repeated identical IDs replay their receipt; changed arguments
conflict, and a cleared ID never rearms a fence. The slot survives restart and
hold expiry. Authenticated proof-backed clear uses:

```sh
agent-orch spawn-unfreeze --host host-a --maintenance-id slot-one \
  --expected-maintenance-digest EXACT_SLOT_SHA256 \
  --expected-hold-digest EXACT_CURRENT_HOLD_SHA256
```

The current hold digest is an optional additional comparison. With no input
slot on the host, `spawn-unfreeze --host HOST --expected-hold-digest DIGEST`
deletes a plain hold only when its digest still matches and otherwise refuses
`provider_cli_maintenance_hold_stale`. Clear proves
current host/central agreement in the same home, native identity and no pending
host/coordinator mutation or creation, outside locks. It then compares origin,
slot and hold under the short home writer/store transaction. This works after
expiry without acquiring a hold solely for read-only clearing. It deletes only
the original matching slot-owned hold; a newer/foreign hold is preserved and
reported. Plain unfreeze cannot discard a scoped slot.

If unresolved account work requires Addendum B recovery after expiry, use the
ordinary authenticated `spawn-freeze --host ... --reason ... --ttl ...` route
to acquire a fresh real hold first. Its creation receipt is tied to the unchanged
slot; a foreign live hold cannot be replaced. Reconcile under that actual hold,
then proof-clear the old input slot and separately release the retained fresh
hold. Expiry alone never authorizes mutation or clears an uncertain cause.
Release matching input/admission fences before ordinary resume/replacement
admission; holds have no implicit launch exemption.

Deploy compatible enforcing consumers on every participating host before initial
activation. In the named fleet window, stage official immutable artifacts beside
retained releases; verify their complete hashes, checkpoint/drain affected seats,
and acquire the existing authenticated operator/local-admin host admission hold.
Keep `PENTACLE_SEAT_OPERATOR_AUTHORITY` OFF. Source publication alone grants no
hold, installation, pin move, native proof or restart authority.

Before enabling recovery for any cell, set `"mutation_clearance": "required"` in the private host-helper configuration on **every consumer host for that cell**, then read each value back through the authenticated `recovery-status` capability. Verify the accepted helper artifact and all active consumers as part of the same rollout. A missing or different setting refuses recovery and fresh-enrollment supersession with `account_mutation_clearance_required`; it is not an implicitly enabled recovery mode. Rollout steps are: stage source and artifacts, set and read back the required guard on every host, verify quiescence and the real hold, then enable and validate recovery. Raw host bootstrap behavior before this explicit activation remains unchanged. Rollback must park recovery before returning a consumer to bootstrap mode. These are rollout prerequisites; installing source alone does not activate them.

Host cell configuration names the staged `executable`, its native `version` and
`executable_sha256`, and `resource_root` for the complete immutable package. A
standalone file's resource digest is its byte SHA256. A directory's digest is
SHA256 of compact sorted-key JSON containing sorted `[relative_path, file_hash]`
pairs for every regular file. Symlinks, writable artifacts and unsupported
platforms refuse. Optional `resource_roots` maps retained executable paths to
their original complete resource roots, so verification never substitutes a
new package's resources for an older binding.

```sh
agent-orch account repin --host host-a --provider claude --account primary \
  --login-generation current-generation --new-generation release-successor \
  --operation-id reviewed-repin --expected-pin-revision 2 \
  --expected-pin-digest EXACT_REVIEWED_PAIR_SHA256 --reason reviewed-release
```

Repin derives its successor from the healthy current binding. It keeps the exact
home, transcript root, profile, provider/pool identity and saved default. It proves
native bytes/resources, subscription identity and one minimal turn, then reads
identity and artifacts again. It never logs in, copies credentials or changes a
home's authentication storage. The host lock and journal serialize proof and
activation. Authenticated launcher proof joins the current managed session
generation/binding to tmux pane identity and process tree, PID birth, boot, uid
and native executable. Proved managed processes in another home may continue.
Affected-home processes must be drained through authorized managed lifecycle;
any same-user provider process without complete launcher proof blocks the whole
host/provider. PID reuse, unknown descendants and stale/missing records are not
exclusions. Process environments and credentials are never read for attribution;
unmanaged/operator processes are never torn down by this guard.

The helper reads the executed path using macOS `proc_pidpath` or Linux
`/proc/<pid>/exe`. It strictly resolves the immutable binding's executable,
retaining its symlink chain, regular-file identity and pinned SHA256. Direct
native and native symlink launchers must resolve to that same target and match
the binding hash. Displayed prompt arguments are never parsed as shell syntax;
the full command display still contributes to the process fingerprint.

The supported Linux Codex JS form has additional requirements: the bound
`codex.js` script must match the binding hash; a regular Node interpreter inside
the exact pane must execute that script as its absolute second kernel argv
element; and a complete, unchanged, same-UID parent chain must connect it to the
unique provider native child. Bounded NUL-delimited procfs argv supplies this
linkage; prompt arguments after the script are opaque. Node alone, a script
mentioned in a prompt, unsupported Node options or a sibling process cannot
prove provider identity. The native child must separately match the daemon's
validated provider/version/actual-host-platform native pin, passed through the
authenticated helper input and fenced before/after dispatch. Script and native
hashes are never interchangeable. Missing pins leave wrappers unverified;
direct native proofs have no new release-pin dependency. Other wrapper forms,
including macOS JS wrappers, fail closed.

On Linux the helper hashes the executing image through procfs and compares its
file identity with the resolved image, refusing deleted or replaced images.
Across a fresh process/boot census and tmux readback, it rechecks file chains,
hashes, kernel paths, wrapper argv/ancestry and the unique native descendant.
Unreadable, malformed, ambiguous or changing evidence remains missing and
unclaimed. There is no basename or displayed-argv fallback. These observations
preserve existing birth precision and the macOS immutable-artifact assumption;
they are not an atomic kernel snapshot. Drain checks also refuse missing
launcher evidence; callers without trusted wrapper pin inputs cannot assume a
wrapper pane is drained.

This proof covers every open launcher for the host/provider, across account
aliases. A helper-only or daemon-only update is refused by the shared code
identity check. Activate an exact matched daemon/helper release through the
[helper route](plain_daemon_release.md) with the prior set retained for rollback.
Before activation, use the actual helper user/interpreter to probe every open
Codex and Claude launcher on each included host, including explicit empty census
cells. Actual bound-provider smoke on both macOS and Linux must prove exact path
readability after startup. Permission or path mismatches block activation;
they do not authorize elevated probe privileges or rewritten bindings. Refresh
the census after launcher/generation changes, verify full manifests after the
switch, and retain the maintenance hold until the supported clear and real input
journey succeed.

The central import compares the pin, health, default and exact hold tuple. A host
success with failed central import remains parked: reconcile that same operation
under a valid hold, without repeating its native turn. Auth, network, quota and
identity failures stay distinct; they never initiate login automatically.

An interrupted operation has two separate histories: attempts, including zero
binding effects, and successful same-home binding links. Status reports the
current pin, the union of `uncertain`, `split` and `conflict` causes, the chain's
canonical tail, missing prerequisites and one FD next action. Its
`attempt_receipts` list every saved attempt, settled ones included, with the
park reason and the saved host receipt's `state`, `outcome` and `kind` codes
(`null` when absent); it never includes proofs, bindings or profiles. Offline or disabled
consumers remain pending. Time, hold expiry and matching rollback bytes never
clear a cause.

Use one fresh `account repin` with `--reconcile-of CANONICAL_TAIL`, the selected
central generation, an unused prospective generation and the current pin's
revision/digest. The tail is the newest reserved attempt, including a settled
zero-link attempt. Earlier IDs cannot fork the chain. This request inspects the
whole finite chain, seals abandoned work against delayed dispatch and folds only
proved successful links. It needs an authenticated enforcing host and a real,
unexpired admission hold. A live executor must finish or be owner-drained first;
an absent journal or a transport error alone cannot authorize settlement.

A conclusively non-split attempt can be sealed and settled without importing a
binding, observation or lineage, even after its old pin or mutable central
metadata changed. Its original arguments and receipt remain immutable. Settlement
CASes the unchanged selected binding and current metadata/hold. It clears only
that attempt's cause: a predecessor split, another unresolved attempt, unhealthy
identity, unsafe home, current artifact mismatch or other admission refusal stays
in force. A fresh current-pin request can proceed once the cause is clear.

For a true split, every successful link must prove its immutable journal, registry
row, original private home/anchor, identity, minimal turn and producing consumer.
When actual host bytes already satisfy the current pin, reconciliation imports
the verified host tip without creating its unused prospective generation or
repeating a turn. A changed target adds one verified successor from that tip.
Rollback creates a fresh successor; it never selects a historical generation.
The final current-pin binding and all missing links are imported atomically.
Historical proof retains its original revision; current verification is separate.

Routine default, health-revision or policy changes require an explicit metadata
re-anchor. Obtain `origin_digest` from authenticated account status, then include
`--expected-origin-digest EXACT_CURRENT_ORIGIN_SHA256` on the fresh canonical-tail
reconciliation. This accepts only the exact enabled/healthy current metadata for
the unchanged original selected binding and proved same-account lineage. A
successful real `revalidate-health` can clear eligible identity conflict using a
read-only observation of the actual host tip; it records that provenance without
selecting a generation. An auth failure counts as cleared only by a done
same-generation `relogin` receipt (outcome healthy, `relogin_probe` ok) written at
the cell's current health revision; a later failure advances the revision past it.
The failure row itself is kept. Other outstanding auth/identity failures,
disabled/unmanaged policy, changed immutable origin or invalid lineage still refuse. Re-anchor
rechecks FD authority, metadata, actual host selection, current pin and the exact
hold through commit; it preserves the current default. Omission or stale digest
never silently refreshes an old import snapshot.

Generation-changing relogin, enrollment, adoption and upgrade share durable
per-cell ordering with repin, on both coordinator and host. An unresolved action
in either order blocks the other until its exact outcome is accounted for.
Restart does not release that exclusion. Read-only diagnosis, health revalidation,
holds and policy/default maintenance remain available. No global pin lock spans
remote work. With no unresolved repin, the enrollment path for relogin retains its
failed-auth requirement; same-generation health repair can clear a lingering
`auth_unhealthy` row without enrollment. Ordinary upgrade retains its
changed-artifact requirement.

If old auth or proof cannot support in-place reconciliation, FD may explicitly
choose one fresh sign-in through the existing relogin flow:

```sh
agent-orch account relogin --host host-a --provider claude --account primary \
  --login-generation current-generation --operation-id fresh-recovery \
  --supersede-repin EXACT_RECOVERY_SNAPSHOT_SHA256
```

The digest is the cell's `snapshot_digest` from authenticated status. It binds
central metadata, actual host selection, current pin, real hold and the complete
set of unresolved attempts, dispositions and host mutation records. The hatch
works without trusted old lineage or healthy old credentials. It first accounts
for/drains old workers and seals captured operations, retaining immutable
supersession proof and a `fresh_enrollment_pending` fence. It stages/verifies the
current pin, then enrolls one unused generation in a genuinely fresh managed
home, with the same configured provider/pool identity. It never adopts, copies or
reauthenticates a superseded home. Old host-only repin generations are not imported.

Only the verified fresh enrollment is selected, atomically with resolution by
supersession reference. Old-session attribution and the current default stay
unchanged; old conversations need their existing checkpoint/handoff path across
the new home. A stale digest, empty unresolved set, unauthorized caller, missing
hold/guard, live unaccounted worker or bad new enrollment refuses. Existing
browser safety, attempt limits, cooldown and human-stop outcomes remain.

An uncertain started hatch is inspected by its exact journal, never signed in
again automatically. After provable quiescence, a fresh explicit digest-authorized
hatch may supersede an unrecoverable attempt. A successful fresh enrollment whose
reply or central import was lost is retained and reverified without another
sign-in. If the pin changed, continuation may repin only that new home to the
current target before import, preserving its enrollment root and post-enrollment
links. Metadata/hold/pin races park with a fresh snapshot and FD action; they do
not make old attempts importable. Completed IDs replay one historical receipt
without asserting current compliance or fleet readiness.

Successful immutable repin receipts link old and new binding keys. Resume,
including automatic front-desk restore, follows only that proven same-home chain
for the same host/provider/account. Fresh-login/enroll/adopt transitions do not
supply repin lineage. Historical lifecycle attribution remains unchanged. CLI
version rollback creates another verified successor pointing to retained bytes;
it never reactivates a historical generation. If the current home is incompatible
with the retained native client, park it for separately authorized recovery.

Every new process rechecks the pair after asynchronous host verification and
records its admitted revision/digest/artifact per lifecycle. A process created
from an older committed admission after a pin move remains an enumerable old
seat. New normal work input to mismatching seats is refused while queued work
and receipts are preserved. Status/read, checkpoints, reports and closure remain
available. Same-release artifacts need verification rather than an unnecessary
restart.

Input verifies remote artifacts before taking the short pin decision lock.
Each physical paste or key action shares a barrier with other targets; a pin
move takes it exclusively, after in-flight physical actions finish. Input
rechecks the current pin after entering that barrier. Submission-evidence waits
hold neither lock, and any later Enter retry must pass the current pin again.

An offline host remains pending and supplies no completion proof. On return,
current satellite/helper code admission precedes native verification; catch up
directly to the current pair, not missed intermediate releases. Disconnect during
an operation requires exact journal reconciliation before another operation.
`pin-status` reports each retained active cell's expected/observed release,
reachability, proof freshness and old seats; parked/offline cells prevent fleet
completion. Proof freshness expires after 120 seconds and never triggers an
installation, login or pin move.

For a dead front desk, only the server-authenticated operator or verified local
administrator may recover a pin. `pin-status` still returns the safe raw-record
digest and retained receipt IDs for a corrupt primary. Select an approved receipt
matching the front desk's retained healthy binding, then use:

```sh
agent-orch account pin-set --recover-receipt APPROVED_OPERATION_ID \
  --expected-raw-digest RAW_SHA256_OR_absent --expected-high-water-revision 4 \
  --operation-id recover-pair --reason restore-approved-pair \
  --local-admin-token-file /absolute/private/admin-token
```

Recovery loads only the receipt's exact pair and writes a revision above all
retained commits. It never trusts a revision parsed from corrupt bytes, accepts
arbitrary replacement JSON, authorizes repin or bypasses normal pinned restore.
Reverting the desired pair can fence cells already on a newer pair; inspect the
named cells before resuming. Lost receipt history is a storage-recovery blocker.
