# Releasing a stable version

This runbook cuts, rehearses and publishes a stable Pentacle version such as
2.0.1 or 2.1.0. Follow it as written; when a step does not fit, change this
file through its own reviewed PR before the cut instead of improvising.

## Sources of truth

- `releases/manifest.json` on public `main` is the only authority for which
  commits are stable versions. The README select block and `UPGRADE.md` block 1
  read its last entry, so neither needs an edit per release.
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

- N is a commit on public `main` that passed the scheduled nightly soak (see
  [the E2E harness](E2E_HARNESS.md#scheduled-deployed-release-checks)). Record
  the soak receipt. A failure unrelated to the release still blocks; wait for a
  pass on a later commit and never relax the check.
- `## Unreleased` in `CHANGELOG.md` at N lists the user-visible changes since the
  previous version (or `Internal changes only.`).
- The release owner has a resource window for the native rehearsal and a host
  with the real, signed-in provider CLI.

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

   Repeat `--tested-update-from` for each start the rehearsal tested directly;
   from 2.0.1 on it must include the previous stable version. Add
   `--required-action 'Plain sentence.'` for each user step an upgrade needs
   (and raise MAJOR). The tool stores the receipt's SHA256 as `evidence_sha256`.

## Native rehearsal

The hosted `contracts` job runs `tools/pentacle/tests/checklist_journey.py` with
a stub provider on every push. It proves the documented blocks, not a real reply
and not an upgrade from the published start. The release owner therefore runs
this rehearsal by hand on C2 with a real, signed-in supported provider CLI
on macOS. Linux
evidence for a release is the hosted stub-provider journey only; the release
notes say so.

### Isolation

Request a resource window from the host owner first. Never touch the host's
running daemon, web host, their units or their ports.

```sh
R=$(mktemp -d)                      # owned rehearsal root, removed at the end
mkdir -p "$R/home" "$R/bin"
export HOME="$R/home"               # all Pentacle state goes under this home
printf '#!/bin/sh\nexec %s -S %s "$@"\n' "$(command -v tmux)" "$R/tmux.sock" > "$R/bin/tmux"
chmod 700 "$R/bin/tmux"
export PATH="$R/bin:$PATH"          # private tmux server
```

Pick two free loopback ports and use them in place of 7791 and 7795 in every
README command and in the copied config's `chatStream.url`. In the isolated
home, confirm a real reply from the selected provider before testing. For
example, run `codex exec 'Reply with OK.'` in the rehearsal checkout and
check the answer. If needed, sign in for this home and repeat the check.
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

### Pass (a): fresh install

In `$R/a`, follow the README quick start exactly: clone, the select block (it
must check out C2), steps 1 to 4 with the rehearsal ports. Replace `WEB` in
both commands with the chosen Web port. Then record:

```sh
bin/pentacle version --json --web-url http://127.0.0.1:WEB
bin/pentacle doctor --live --json --web-url http://127.0.0.1:WEB --release-remote "$PENTACLE_RELEASE_REMOTE"
```

It passes when `version` reports the new version with daemon and web commits
equal to C2, and doctor exits 0 with `live.reply` ok and zero failed and zero
warning checks. Also follow the Web steps in a clean browser profile. Check
the labels in README and AGENT_SETUP against the installed controls. Send
a message, read the reply, restart Web and reopen the same conversation in
that profile. A CLI reply alone cannot verify this path.

### Pass (b): upgrade from the tested start

In `$R/b`, clone, `git checkout --detach START`, and install by that commit's
README with the rehearsal ports. Start one conversation and get a reply. Then
export `PENTACLE_CONFIG`, `PENTACLE_DAEMON_URL` and `PENTACLE_WEB_URL` and run
the nine `UPGRADE.md` blocks to C2, following whichever prepare branch applies.
Block 9 must pass the same doctor result as pass (a), and the earlier
conversation must still be readable. Then run the return block, restart both
processes, and get a new reply at the start commit (block 9 at that commit).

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
  "pass_a": {"version": {}, "doctor": {}},
  "pass_b": {"version": {}, "doctor": {}, "earlier_conversation_readable": true,
             "return_head": "<full START SHA>", "return_reply": true},
  "cleanup": {"processes_stopped": true, "ports_free": true, "tmux_server_killed": true,
              "rehearsal_root_removed": true}
}
```

`version` and `doctor` hold the `--json` outputs of each pass. Doctor's JSON
omits credentials, URLs and personal names; review the file once more before
freezing it. Freeze it (`chmod 444`), then hash it with `shasum -a 256`. The
SHA256 goes into the manifest entry through `--evidence`; the entry's `commit`,
`tested_update_from` and `changelog_sections` must equal the receipt's `c2`,
`start` and `changelog_section`.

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
