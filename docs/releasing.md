# Releasing a stable version

This runbook cuts, rehearses and publishes a stable Pentacle version such as
3.0.0. Follow it as written. When a step does not fit, change this
file through its own reviewed PR before the cut instead of improvising.

## Sources of truth

- `releases/manifest.json` on public `main` is the only authority for which
  commits are stable versions. The README select block and `UPGRADE.md` block 1
  read its last entry, so neither needs an edit per release.
- `releases/web.commit` in the selected checkout holds the tested Web
  commit (40 lowercase hex digits and a newline). Confirm it can be
  cloned from the public Web repository before cutting core. When first
  moving from bundled Web, include a required action to use the target
  release’s UPGRADE.md and preserve the previous configuration.
- The annotated tag `vX.Y.Z` and the GitHub Release are mirrors written at the
  cut. They point at the same commit as the manifest entry.
- `CHANGELOG.md` holds the notes. Its preamble has one line per stable version
  naming the dated section that version cut; that line is the only version
  mapping outside the manifest.
- The root `version` in `package.json` and `package-lock.json` is set to the
  version at the cut. Nothing checks it automatically.

## Version rule

Versions are MAJOR.MINOR.PATCH. Raise MAJOR when upgrading needs a required
action from the user or breaks a client contract, MINOR for new features and
PATCH for fixes only. Releases are cut on demand; there is no cadence. An entry
never changes once published: correct a wrong entry with a higher version.

## Cut criteria

- N is a commit on public `main` that passed the deployed soak after the release freeze (see
  [the E2E harness](E2E_HARNESS.md#scheduled-deployed-release-checks)). Record
  the soak receipt and the deployed service and CLI revisions. Use the same
  checks and time limits for a release run as for the nightly run.
  A failure unrelated to the release still blocks. Wait for a
  pass on a later commit and never relax the check.
- `## Unreleased` in `CHANGELOG.md` at N lists the user-visible changes since the
  previous version (or `Internal changes only.`).
- The rehearsal host has capacity, no conflicting work and a real, signed-in
  provider CLI. Verify the pinned Web checkout before starting.

## Commits

The release adds two commits, C2 and C3, on a branch from N, with the native
rehearsal between them:

1. **C2, the cut.** Only these edits:
   - rename `## Unreleased` to the UTC date heading `## YYYY-MM-DD` (add ` (2)`
     for a later cut on the same date) and add a fresh empty `## Unreleased`
     above it;
   - add the version mapping line to the changelog preamble, for example
     `- 2.0.0: 2026-12-23`, newest first;
   - set the root `version` in `package.json` and in the two root entries of
     `package-lock.json` (`version` and `packages[""].version`) to the new version.

   Check: `git diff --name-only N C2` lists only `CHANGELOG.md`, `package.json`
   and `package-lock.json`, and the lock diff touches only those two fields.
2. **The native rehearsal** below runs on C2. If it finds a product defect, fix
   it on `main` through its own change and start again from a new N. Never
   repair inside C2.
3. **C3, the manifest.** Only `releases/manifest.json` changes:

   ```sh
   python3 tools/release_manifest.py add --version X.Y.Z --commit C2 \
     --changelog-section YYYY-MM-DD --tested-update-from START \
     --evidence RECEIPT.json
   python3 tools/release_manifest.py verify --ref HEAD --base origin/main
   ```

   Give C2 as the full 40-character commit ID. It must already be on the branch
   you run this from. The entry takes today’s UTC date. If the date has changed
   since the cut, add `--date YYYY-MM-DD` with the date of the changelog heading.
   Repeat `--tested-update-from` for each start the rehearsal tested directly.
   It must include the previous stable version, as its version or its full
   commit ID. Add
   `--required-action 'Plain sentence.'` for each user step an upgrade needs
   (and raise MAJOR). The tool stores the receipt's SHA256 as `evidence_sha256`.

## Native rehearsal

The hosted `contracts` job runs `tools/pentacle/tests/checklist_journey.py` with
a stub provider on every pull request and on every push to `main`. It runs a
fresh installation and an upgrade with the documented blocks. Its upgrade
always starts from 2.0.0. Only the native run proves a real provider reply and the
upgrade from the previous published version to C2. The release owner therefore runs
this rehearsal by hand on C2 with a real, signed-in supported provider CLI
on macOS. Linux
evidence for a release is the hosted stub-provider journey only; the release
notes say so.

### Isolation

Check host capacity and any competing device, gate or service work. Leave
the host’s running daemon, Web host, units and ports untouched.

```sh
R=$(mktemp -d)                      # owned rehearsal root, removed at the end
mkdir -p "$R/a" "$R/b" "$R/home-a" "$R/home-b" "$R/bin"
export HOME="$R/home-a"
printf '#!/bin/sh\nexec %s -S %s "$@"\n' "$(command -v tmux)" "$R/tmux.sock" > "$R/bin/tmux"
chmod 700 "$R/bin/tmux"
export PATH="$R/bin:$PATH"          # private tmux server
```

Pick two free loopback ports and use them in place of 7791 and 7795 in every
README command, Web descriptor, origin and profile’s `chatStream.url`. In the isolated
home, confirm a real reply from the selected provider before testing. For
example, run `codex exec 'Reply with OK.'` in the rehearsal checkout and
check the answer.

Use the provider login that already exists on the rehearsal host. A release
needs no separate sign-in. Point the provider at that login’s own home, for
example with `CODEX_HOME`, and never copy or link a login into a rehearsal home.
If the login belongs to a [registered account](provider_accounts.md), give each
rehearsal install a private account policy that names it and make it the saved
default there. Check after each reply that the agent changed nothing outside the
rehearsal. The provider keeps its usual session records in the login’s home.

This does not prove the first start of a provider CLI for a new user, with its
sign-in and first questions. Check that on its own from time to time and
whenever setup or sign-in changes. Say in the release record when it was last done.

Use the same provider for Doctor and the browser. Record its name and CLI
version in the receipt, never sign-in details.

Stage the release source as a local bare repository whose `main` is a
descendant of C2 carrying the final entry with a placeholder digest; `origin`
stays the official URL:

```sh
git clone --bare https://github.com/HJK6/pentacle.git "$R/release.git"
# In a scratch clone on C2: python3 tools/release_manifest.py add ... --evidence PLACEHOLDER,
# commit, then push that commit to "$R/release.git" as main.
export PENTACLE_RELEASE_REMOTE="$R/release.git"
```

`PLACEHOLDER` stands for any readable file, for example an empty one. The
real receipt replaces it in C3.

### Pass (a): fresh install

In `$R/a`, follow the README quick start exactly: clone, the select block (it
must check out C2), steps 1 to 4 with the rehearsal ports. Replace `WEB` in
both commands with the chosen Web port. Then record:

```sh
bin/pentacle version --json --web-url http://127.0.0.1:WEB
bin/pentacle doctor --live --json --web-url http://127.0.0.1:WEB --release-remote "$PENTACLE_RELEASE_REMOTE"
```

Verify that `version` reports the new version and that both the installed
and running daemon commits equal C2. The signed-in browser’s `/api/health`
must report `ok` and `build_commit` equal to C2’s `releases/web.commit`.
Record that commit and the build ID for both passes. Require Doctor to
exit 0 with `live.reply` and `web.build` passing, no failures, and only
the sign-in warning with `web.commit` skipped when health needs login.
If CLI health is available it must also match. Also follow the Web steps in a clean browser profile. Check
the labels in README and AGENT_SETUP against the installed controls. Send
a message, read the reply, restart Web and reopen the same conversation in
that profile. A CLI reply alone cannot verify this path.

### Pass (b): upgrade from the tested start

Stop both services from pass (a) and check the ports are free. Leave
the first installation intact. Deactivate its virtual environment, run
`export HOME="$R/home-b"` and use a fresh browser profile. Confirm access
to the same provider login from this home. In `$R/b`, clone into `pentacle`,
`git checkout --detach START` inside that checkout, and install by that
commit’s README with the rehearsal ports. Start one conversation and get a reply. Then
export `PENTACLE_CONFIG`, `PENTACLE_DAEMON_URL` and `PENTACLE_WEB_URL` and run
the blocks from C2’s `UPGRADE.md` in order, following the applicable prepare branch.
For step 9, point `PENTACLE_CONFIG` at the new descriptor when recording
the same two JSON results as in pass (a). Verify the same identities,
signed-in Web build and Doctor checks. Reopen the earlier conversation
and confirm a new reply. Then run the return block, restart both
processes with the original configuration, and get a new reply at the
start commit (step 9 at that commit).

### Receipt

Write one JSON file outside every checkout. It contains no transcript, token,
home path, account name or host name:

```json
{
  "schema_version": 1,
  "version": "X.Y.Z",
  "provider": {"name": "codex", "cli_version": "…"},
  "start": "<full START SHA>",
  "c2": "<full C2 SHA>",
  "changelog_section": "YYYY-MM-DD",
  "ports": {"daemon": 0, "web": 0},
  "pass_a": {"version": {}, "doctor": {}, "web": {"build_commit": "<Web SHA>", "build_id": "<build ID>"}},
  "pass_b": {"version": {}, "doctor": {}, "web": {"build_commit": "<Web SHA>", "build_id": "<build ID>"}, "earlier_conversation_readable": true,
             "return_head": "<full START SHA>", "return_reply": true},
  "cleanup": {"processes_stopped": true, "ports_free": true, "tmux_server_killed": true,
              "rehearsal_root_removed": true}
}
```

`version` and `doctor` hold the `--json` outputs of each pass. Doctor's JSON
omits credentials, URLs and personal names; review the file once more before
freezing it. Freeze it (`chmod 444`), then hash it with `shasum -a 256`. The
SHA256 goes into the manifest entry through `--evidence`. The entry's `commit`
and `changelog_sections` must equal the receipt's `c2` and `changelog_section`.
Its `tested_update_from` must name the receipt's `start`: as the version of
that stable release, or as the same full commit ID. A start that is not a
stable release can only be named by its commit ID.

Clean up: stop every process the rehearsal started, `tmux -S "$R/tmux.sock"
kill-server`, confirm both ports are free, and remove `$R`.

## Publish

All public writes go through the release relay with the private-terms check
(`python3 scripts/check_public_residue.py`). The relay:

1. opens a PR for the C2 and C3 branch, waits for `Public checks`, and merges it
   with a merge commit so C2 and C3 stay on `main`;
2. pushes the annotated tag: `git tag -a vX.Y.Z C2 -m "Pentacle X.Y.Z"`;
3. creates the GitHub Release on that tag with plain-language notes that link
   the changelog section and state that Linux evidence is the hosted
   stub-provider journey only.

## Read back

From a fresh clone of GitHub, isolated from any running Pentacle:

```sh
git clone https://github.com/HJK6/pentacle.git readback && cd readback
# run the README select block
bin/pentacle version                  # Installed: X.Y.Z <C2>
git rev-parse 'vX.Y.Z^{commit}'       # equals the manifest commit
gh release view vX.Y.Z
```

Verify the public quick start selects this version and that the tagged setup
guides work without unreleased features.
