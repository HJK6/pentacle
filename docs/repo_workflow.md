# Repository workflow

Public `main` is the source of truth for development and runtime releases.
Start new branches from freshly fetched public `main` and land them here after
the applicable local gates, independent review and exact-SHA CI checks.

In a fresh checkout with Python 3.11+, Node, uv and filesystem cloning support, run `python3 scripts/setup_worktree.py` for isolated Web and service dependencies.

## Private-data exceptions

> **Note (2026-10-04):** the former `HJK6/pentacle-private` source repository is
> retired and archived read-only; public `main` is the sole source of truth.
> The private→public reconciliation/publish flow and the private-line merge-back
> described in this section are **historical** — there is no active private repo
> to project from. The guidance below is retained for context and for the general
> rule that private data (credentials, host profiles, signing inputs) stays out of
> the public tree.

Use a private branch only for a named need involving private data. Prefer local,
gitignored configuration when that is enough: deployment settings, credentials,
host profiles and signing inputs stay outside the public tree. Private code is
a derivative of accepted public code, with its private overlay kept explicit.

When an exception has a public-safe product change, reconcile it immediately
through a clean candidate based on current public `main`. Review the shared
content delta and exclusions, preserve public-only accepted changes, strip the
documented package overlay, and publish safe content without private ancestry.
Do not blindly replay a historical private diff or defer reconciliation into a
sync backlog. A reviewed private-only path manifest remains the exception
boundary; it does not make every excluded file confidential by definition.

## Landing on `main`

Public writes go through the designated release relay. After changed gates pass on a clean candidate clone and the outgoing branch passes the identity and public-content checks, the relay may push the exact head and open or update a draft pull request to trigger hosted validation before final review. Keep auto-merge off. Return the hosted result and tested checkout identity to the reviewer. Promotion requires independent acceptance of the candidate, the applicable local release gate, and the required hosted checks. The required GitHub Actions
context remains `checks` (app ID `15368`); branch protection must not be relaxed.
Require branches to be up to date before merging (`strict: true`) and enforce
the protection for administrators. Read back both classic protection and any
effective branch rules before an integration window; a successful settings
request alone does not establish the effective configuration.

The release owner records the reviewed PR head SHA, the hosted run's matching
head SHA, and the actual checkout SHA/tree. `Public checks` runs on pull requests
and pushes to `main`. Its four isolated partitions must all succeed, including
their required steps and source-integrity guards. The final `checks` aggregate
fails unless every expected partition succeeds; a green label from an unrelated
head or incomplete run is insufficient. Retain the per-job summaries and review
failure/cancellation evidence before retrying.

Serialize the relay's integration window. Read back the current base SHA and
reviewed PR head, and record the passing run's actual checkout parents and tree.
Use the relay's `land` entry with the frozen reviewed SHA. Do not use its
`land_upd` retry wrapper on this protected path: it refreshes the head and updates
the branch automatically. A refusal returns changed inputs for review before a
new merge attempt.
The checked combination must include current `main` and the reviewed head. If
the branch is behind, update it through the relay and wait for fresh required
checks before admission. Do not reuse an old green run after the base advances.
Merge only that reviewed head through the FD's installed guarded `land` step.
The helper rereads the open PR and its protected base, then dispatches the
existing expected-head merge under the same lock as release pin publication:

```sh
gh pr merge <PR> --merge --match-head-commit <reviewed-head-sha>
```

The FD and release owner use one private, installed state directory for
`tools/release_pin_merge_guard.py`. The release owner opens the marker with the
exact pin bytes and a fresh read of protected main. Every protected-main merge
refuses with `release_pin_open` and exit 73 while that marker is open. `land
--body` passes a merge commit body, such as `Coverage-Drop:` trailers, to `gh`
unchanged. Packet items record PR heads that have already landed on the pinned
main. The release owner closes the exact marker after verification, a verified
rollback, or an owner-approved abandonment before apply. An unavailable state
directory, an uncertain merge, or a mismatched close proof requires a readback
before retry.

A changed head requires renewed evidence for the changed inputs. Read back the
PR's head, merged state and `merge_commit_sha`, then remote `main` and its required
checks. Record the reviewed head and actual merged SHA separately when a merge
commit differs. Check source/tree identity when GitHub tests a synthetic PR merge.
Preserve accepted evidence only for unchanged source, harness and configuration.
GitHub's strict protection checks currency at the merge operation; the head
guard alone does not pin the base. If the base advances during admission, stop,
read back the new combination and wait for its checks. Do not use an admin
bypass, automatic merge request or direct main push to work around a refusal.
Different synthetic and final merge SHAs require proved tree equality when
reusing combined-code evidence; matching PR head labels alone are insufficient.
Local release gates, changelog review, deployment windows, installed readbacks and
rollback remain the release owner's obligations; a source merge does not deploy.

`tools/merge_gate.py promote` is retired and refuses before any external command.
It is not an alternate landing route. The retained `verify-tag` command verifies
existing legacy tags; creating a new promotion tag is not a prerequisite for the
protected PR route. Private exception projections retain their source-to-public
mapping receipts.

### Failed checks and evidence reuse

Treat a failed, missing, skipped or cancelled required partition as incomplete
admission; the fail-closed aggregate must succeed with all four partitions.
Inspect the first failed predicate and distinguish a product regression from a
test harness or cleanup failure before changing code or retrying. Preserve the
failed run and its input identities. A test-oracle failure proves neither a
product regression nor a passing product.

Focused local checks remain the development loop, followed by one applicable
final-candidate gate. For example, unchanged daemon source, harness and runtime
configuration can retain their accepted local evidence after a documentation
edit; hosted required checks still govern the current combined candidate.
Adding a web scenario changes the scenario registry and its count/order oracle,
so evidence for the previous registry cannot certify their new combination.
Record focused-check time, total local-gate time and hosted waiting time
separately. Post-merge checks are a backstop, not pre-merge admission evidence.

### Release notes

A PR with a user-visible change adds a bullet under `## Unreleased` in
`CHANGELOG.md`. Before a release candidate's `Public checks` run, the release
owner cuts the section on that branch: rename `## Unreleased` to the UTC date
heading (`## YYYY-MM-DD`, with ` (2)` for a later cut that day), then add a fresh
empty `## Unreleased` above it. Use `Internal changes only.` when the release has
no user-visible change. The release owner and relay verify that the changelog
exists, changed from the base, is well formed and has no uncut release bullets;
record the dated heading and candidate SHA with the release evidence. These
checks remain on the PR release route; the retired promotion tool does not
perform them.

## Push guard

Before every public push, run `python3 scripts/check_public_residue.py`, review
the exact candidate diff for private data, endpoints, local paths and credentials,
and compare fleet-name hits with public `main` using the existing no-new-hit
policy. A new hit requires sanitization or a scoped coordinator ruling. The
residue checker detects portable privacy rules and fixed deployment contracts;
also supply an external private dictionary to check actual private names. Its
digest/count receipt distinguishes a completed private check from `not_run`.
See [privacy rules and frozen fixture exceptions](public_release.md#public-identity-and-fixture-policy).
The guard does not replace private-content review. Its optional fixed mobile
synthetic profile supports that client's existing symbolic identifiers. Mobile
vendors its reviewed checker with a source hash receipt.


Install the pre-push guard once per clone with an absolute `core.hooksPath`
([developer onboarding § 8](developer_onboarding.md#8-pushing-safely)). It
refuses pushes that carry foreign history, omit the refspec, or aim a remote
named `public` at the wrong repository. A refusal is a finding to resolve before retrying.

## Stable releases

`releases/manifest.json` is the authoritative map from stable versions to already
merged commits on public `main`. The first stable version is 2.0.0. Versions use
MAJOR.MINOR.PATCH: patches contain fixes, minors add compatible features, and
majors require a manual user step. CHANGELOG.md remains the authored notes.

The release owner cuts a stable release on request, or weekly when `main` has
user-visible changes. The commit must have run in the fleet for at least 24 hours
including a passing nightly check. Run the documented upgrade journey directly
from every listed starting point, including the previous stable release, and
retain its evidence file. A chain of tested hops does not prove a direct jump.

Append the entry with `python3 tools/release_manifest.py add --version VERSION
--commit COMMIT --changelog-section YYYY-MM-DD --tested-update-from PREVIOUS
--evidence JOURNEY.json`. Repeat the section and tested-start flags as needed.
Use `--required-action 'Plain sentence.'` for necessary user steps. The tool
hashes the evidence; the owner verifies the dwell and nightly prerequisites.
Land the appended manifest through the normal reviewed PR route. Existing
entries never change. Correct a wrong entry with a higher version. A fleet
release alone does not create a stable release.

Public checks verifies the manifest with full Git history against the PR base
or previous push commit. Locally run `python3 tools/release_manifest.py verify
--ref HEAD --base origin/main` after committing an entry.

## Hosted instances follow `main`

A persistent web host ([hosted profile instances](ARCHITECTURE.md#hosted-profile-instances))
runs accepted public code. For runtime-affecting releases, use the assigned
activation window: fast-forward its checkout, run
`npm run build:web`, restart the service, then read back `/login` (200),
`/api/config` without a cookie (401) and the daemon connection. Record the SHA
and PID of what is actually running; a checkout at the right commit is not a
deployment. Documentation and guard-only changes do not require a runtime restart.

A release that adds daemon frames or snapshot fields moves the web host and the
daemon as a pair. An older web host can throw on a newer daemon's frames and exit,
and a restart loop follows; a newer web host tolerates an older daemon. So
upgrade the web host first, then the daemon, and roll back in the opposite order:
daemon first, then web host. Never leave the older web host running against the
newer daemon; if one side must be rolled back alone, stop the web host until the
pair matches.

Historical private exclusions are reviewed by content; ordinary source and portable tests move through the same public gates. See [Public source boundary](public_boundary.md) for the shipped batch and retained private inputs.

### Historical TH-H5 promotion evidence

TH-H5's exact-tag checkout, polling, CAS and deadline evidence describes the
retired promotion path. Its [synthetic fixture manifest](../services/chat-stream-v2/tests/fixtures/th_h5/MANIFEST.json)
and tag log are retained as historical evidence. They do not establish current
PR checks or authorize a tag/main mutation. Current landing and head/readback
requirements are in [Landing on main](#landing-on-main).
