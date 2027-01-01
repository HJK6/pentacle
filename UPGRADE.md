# Upgrade an installed Pentacle

Give your agent this file and ask it to run `bin/pentacle update --check`
first. If your install already matches the latest stable release from a
fresh check, stop there. If an update is available, review the notes and
required actions before starting. Keep the [setup help](README.md#setup-help)
handy for Doctor findings.

## Before stopping anything

For a [fresh install](README.md#quick-start), start with the README. The
checklist always moves to the latest stable release. **From 2.0.0**, use
this guide from the target release. The bundled checklist starts the old
Web host.

- Check the [Web build requirements](https://github.com/HJK6/pentacle-web#build)
  on the Web host, including Node 22.x (22.18 or later) and Python 3.13.
  Keep sign-in on. Stop here for multiple allowed logins or any non-loopback
  listener, even when it requires a token. The new host requires loopback.
- Save drafts and record your browser address, profile path, login method,
  catalog and Design paths. Keep the original configuration, credentials,
  binding files and launch command for rollback.
- For a normal **3.0.0 or 3.1.0** install, keep the existing `../pentacle-web` checkout
  and save any local changes before updating. Step 7 needs a clean checkout.
  When moving from bundled Web in **2.0.0**, leave that path unused.
  Step 7 installs the matching Web version in either case. A Tailscale
  login alone does not require a saved Threads scope.
- **Managed Web or an existing Tailscale Threads binding** (a saved
  `thread-storage-scope.v1.json` beside the profile) needs the
  [managed procedure](#managed-web) below. Do not run the sibling
  checkout steps or stop the job first.

## From 3.1.0 to 3.1.1

Use the [checklist below](#upgrade-a-local-checkout) to update the daemon
and Web together. Keep the same browser profile. 3.1.1 needs no
preparation.

**Threads your assistant opens.** An installation set up with 3.1.0 keeps
its saved model. On a new installation these threads start on Fable with
Claude or Astra with Codex. To see or change the model,
[check automatic threads](docs/assistant.md#3-check-automatic-threads).

**Scripts.** The JSON output of assistant setup no longer contains
`new_threads`. Change any script that reads it.

From 3.0.0, read the next section too.

## From 3.0.0 to 3.1.0

Skip this section if you already run 3.1.0 or later. Use the
[checklist below](#upgrade-a-local-checkout) to update the daemon
and Web together. Keep the same browser profile.

**Before the upgrade**, check the assistant’s scheduled tasks. Give each
task its own active work item. See [which starts need one](docs/assistant.md#service-defaults).

**Automatic handover.** The update turns it on for new messages only if
your main chat is already protected and you haven’t saved a routing choice.
A saved `off` stays off.

**To keep handover off**, save `off` in the
[operator shell](docs/assistant.md#2-check-your-installation) **before upgrading**.
Do this even if 3.0.0 shows `off` as the default.

```sh
agent-orch thread-ledger setting set thread.home.route.mode off
```

The update keeps your main chat’s protection and your saved routing
choice, including `off` and [`observe`](docs/reference/thread-ledger.md#earlier-mark-and-duty-protocol).
It does not resend old messages. If your main chat is unprotected,
[enroll it](docs/assistant.md#3-check-automatic-threads) to use automatic handover.

**After step 9**, check these changes before resuming work.

- **Threads.** Check any discussion that was waiting to close. If you still
  want to finish it, ask again or confirm **Delete** on the current thread.
  A request from before this update can’t close it.
  When a thread finishes, Web and mobile close its view automatically. You
  can’t read it or send messages until your assistant reopens it. Your
  unsent text stays with the thread and returns to the message box when it
  reopens.
  See [what stays open](docs/thread-ledger.md#finish-a-discussion).
- **Assistant.** Review the [service defaults](docs/assistant.md#service-defaults).
  Look in the thread for posts from its lead, even with automatic handover off.
- **Thread settings.** `thread.status.enforcement.enabled` and `thread.close.notice`
  default to `on`. Each keeps any saved choice, including `off`.
  The first reminds agents about messages they haven’t
  accounted for. The second lets the assistant report a closure in the
  thread’s lane and notify registered phones when it gives a reason.
  Reconnect each phone once after the upgrade to receive these notices
  and reload saved chats.
  While the service counts your messages, `thread.close.check` also defaults
  to `on`. It keeps your saved choice. If you haven’t set a preference,
  [rolling review](docs/reference/thread-ledger.md#rolling-review-cutover)
  starts automatically once the desk is bound and the other requirements
  are met. After the upgrade, your assistant takes one more look at
  threads it previously decided to keep open. Work can continue after
  the discussion ends. Look for progress in the main chat.
  Before closing a thread by hand, check for unfiled card answers. If no
  check is pending, the assistant can still close it with an answer unfiled.
- **Atlas.** Open a work item and compare its stage, remaining hours and
  checks with the [work item guide](docs/web_work_lanes.md#read-a-work-item-in-atlas).
  An older daemon can show a goal as unstarted even while an item is in
  progress. Check details may be incomplete or unavailable.
- **Private process workspace.** Step 7 updates role instructions. If you
  copied the process tools separately, compare your copy with the new
  `process/` directory and update those tools too. Preserve your work files.
  An open check on an item completed before 2026-12-31 raises a warning.
  From 2026-12-31, the completion command requires all checks to be
  resolved by default. See [how to complete work or turn the rule off](docs/web_work_lanes.md#start-and-complete-work).

## Upgrade a local checkout

Your agent follows this checklist from the top directory of the install. The
supported shell is Bash. Run each fenced block as written in its own Bash
process. A Mac terminal starts with zsh, so type `bash` before each block and
`exit` after it. The recorded plan carries state between steps; leave it in place until
the upgrade is verified. `pentacle update` alone changes nothing.

Use `bin/pentacle version` for installed and running identities and
`bin/pentacle update --check` for release notes, required actions and whether
your starting commit has been tested directly. An empty release manifest means
there is no stable release yet; block 1 then stops with that message and
changes nothing. Cached information is labelled and never proves
that an install is up to date. A custom release remote is labelled custom.

If your memory directory is custom, export `AGENT_ORCH_MEMORY_REPO` with its
absolute path in the update shell before you start.
For non-default settings, export `PENTACLE_CONFIG`, `PENTACLE_DAEMON_URL` and
`PENTACLE_WEB_URL` in the environment of blocks 1 and 2. Forks and rehearsals also
set `PENTACLE_RELEASE_REMOTE`. Later blocks recover those values from the plan.
Set `PENTACLE_KEEP_ENV` to comma-separated extra environment variable names
needed by the existing processes. Launchers carry only those named values,
`PATH`, `HOME` and `PENTACLE_*`; the files are private. The helper modes neither
stop/start services nor check out, install or build code. Preparation records
open SQLite stores; backup verifies copies only after both processes stop.

1. Find the release and get the helper:

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   remote="${PENTACLE_RELEASE_REMOTE:-https://github.com/HJK6/pentacle.git}"
   git fetch "$remote" main
   stable=$(git show FETCH_HEAD:releases/manifest.json | python3 -c 'import json,sys; r=json.load(sys.stdin)["releases"]; print(r[-1]["commit"] if r else "")')
   if [ -z "$stable" ]; then
     echo "No stable Pentacle release is published yet; nothing was changed." >&2
     exit 1
   fi
   rm -rf .pentacle-deploy/upgrade-helper
   mkdir -p .pentacle-deploy/upgrade-helper
   git show FETCH_HEAD:releases/manifest.json > .pentacle-deploy/upgrade-helper/manifest.json
   git archive --format=tar -o .pentacle-deploy/upgrade-helper/helper.tar "$stable" bin tools/pentacle \
     services/agent-orch/agent_orch/__init__.py services/agent-orch/agent_orch/role_baseline.py
   tar -xf .pentacle-deploy/upgrade-helper/helper.tar -C .pentacle-deploy/upgrade-helper
   printf '%s\n' "$stable" > .pentacle-deploy/upgrade-helper/COMMIT
   ```

2. Prepare with both processes running. Keep sign-in enabled. If Web asks
   for a login, sign in as usual and open `/api/health` in that browser.
   Verify `ok` is true and compare the full `build_commit` with the
   **installed** revision before switching code.

   - **Bundled Web (2.0.0)** must match `git rev-parse HEAD` in the
     Pentacle checkout.
   - **Separate Web** must match both `releases/web.commit` and
     `git -C ../pentacle-web rev-parse HEAD`.

   On a match, export the observed `build_commit` as
   `PENTACLE_VERIFIED_WEB_COMMIT` for the prepare commands only. Never
   export a login or cookie. If health is already readable without a
   login, the helper checks it directly. Stop on missing or mismatched
   health. Exit 2 means the helper refused. Only use the second command
   after completing the listed required actions.

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   python3 .pentacle-deploy/upgrade-helper/bin/pentacle update --prepare --install "$PWD"
   ```

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   python3 .pentacle-deploy/upgrade-helper/bin/pentacle update --prepare --ack-required-actions --install "$PWD"
   ```

   Preparation checks the shared rules before either service stops. If
   a shared file has local edits, review the private diff on this machine.
   Keep the edited file and stop, or move your additions to the suggested
   private file, set the edited shared file aside and repeat preparation.
   Do not share the diff. Leave the original private files in place.

3. Stop the web host, then the daemon, the way they were started. Agent sessions keep running in tmux.

4. Copy the databases:

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   python3 .pentacle-deploy/upgrade-helper/bin/pentacle update --backup --install "$PWD"
   ```

5. Switch the code. This stops unless the copies are complete:

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   plan_dir=$(cat .pentacle-deploy/upgrade-current)
   . "$plan_dir/plan.env"
   test -f "$plan_dir/backup-complete"
   git checkout --detach "$target"
   ```

6. Install daemon dependencies from the selected checkout.

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   plan_dir=$(cat .pentacle-deploy/upgrade-current)
   . "$plan_dir/plan.env"
   "$py" -m pip install -r services/chat-stream-v2/requirements.txt -e services/agent-orch
   ```

7. Install Web. The first move from 2.0.0 leaves the old Web configuration
   in place. Later upgrades use the existing clean Web checkout. Stop on
   any error and keep the plan for rollback.

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   plan_dir=$(cat .pentacle-deploy/upgrade-current)
   . "$plan_dir/plan.env"
   if git cat-file -e "$previous:releases/web.commit" 2>/dev/null; then
     bin/install-web --update
   else
     bin/install-web
   fi
   "$py" bin/pentacle update --install-rules --from-plan
   ```

   This also installs the release’s assistant, advisor and planner rules
   and their linked procedure. The upgrade keeps your private files and
   delivery preference. Private instructions load after shared text.

8. Start the daemon with the plan’s `start-upgraded-daemon.sh`.

   **From 3.0.0 or 3.1.0**, reuse your Web descriptor and private profile. Keep
   the same profile path, daemon credential, endpoint, Web address and
   browser profile for your drafts. If you paired a local browser, keep
   `thread-local-browser.v1.json` beside the profile. Skip to **Validate
   and start Web** below.

   **From bundled Web**, use the [Quick start](README.md#quick-start)
   example to create the Web descriptor and data-only profile. Preserve the daemon
   credential, host name, addresses, ports, `dashboards.catalogRoot`,
   `dashboards.designLibraryRoot` and any `catalogSpecId`. Use empty
   directories only if no catalog or Design library existed.

   - **Token login:** set `token_file` in `host.json` to the same absolute
     path used by `--token-file`. Leave that file unchanged and separate
     from the daemon credential. Create a new Web login only if you had none.
   - **Tailscale without a binding:** keep the trusted proxy, HTTPS origin,
     single allowed login and existing operator access. Use the
     [Tailscale settings](https://github.com/HJK6/pentacle-web#start-a-local-host)
     and omit `token_file`. No saved scope is required.
   - **Already paired locally:** set the descriptor’s `profile` to the
     **exact original path**, usually `$HOME/.config/pentacle/pentacle.config.js`
     expanded to an absolute path. This keeps the old draft binding.
     With Web stopped, move the original file to an unused private backup
     name and put the data-only profile at the original path (mode 0600).
     Keep the same browser profile, address and local binding for drafts.
   - **No prior binding:** use the new `profile.js` from Quick start and
     leave the old file untouched.

   **Validate and start Web** from its own checkout as in Quick start step 4.
   If you exported `PENTACLE_CONFIG` for blocks 1 and 2, open a new shell
   first or run `unset PENTACLE_CONFIG`. Otherwise Web stops with
   `[desktop] configuration invalid`.
   Keep the original `start-web.sh` for rollback. For a nondefault
   descriptor, set `PENTACLE_WEB_DESCRIPTOR` for step 9.

9. Verify. Sign in, compare the served `build_commit` at `/api/health`
   with the new `releases/web.commit` and return to an earlier conversation that’s still open.
   Confirm a new reply. Doctor must exit 0 with `live.reply` passing.

   Open **Threads** with the owner’s login. Local Web needs no pairing
   command. Check your drafts in the original browser. Other browsers
   keep their own drafts. For [access from another device](https://github.com/HJK6/pentacle-web#threads-on-another-device),
   check the Tailscale operator login. If **New thread** is missing, check the
   [thread settings](docs/thread-ledger.md#thread-settings). The list of tag
   kinds already includes `thread` and is fixed.

   For an assistant installation, run the checks below in the
   [operator shell](docs/assistant.md#2-check-your-installation). If you
   changed the bootstrap credential path, export `OPERATOR_CREDENTIAL` with
   that file path in this shell only.

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   plan_dir=$(cat .pentacle-deploy/upgrade-current)
   . "$plan_dir/plan.env"
   if test -f releases/web.commit; then
     export PENTACLE_CONFIG="${PENTACLE_WEB_DESCRIPTOR:-$HOME/.config/pentacle/host.json}"
   fi
   bin/pentacle doctor --live
   if test "$(git rev-parse HEAD)" = "$target"; then
     "$py" bin/pentacle update --verify-rules
   fi
   ```

   The last check reports disabled delivery, a pending or stale delivery,
   or the identity loaded by the bound assistant. For pending delivery,
   repeat `bin/pentacle update --verify-rules` in that shell
   after the next eligible context reading. New planners use the updated
   text at launch.

**Going back to 3.0.0.** Before stopping the updated service, ask your
assistant to settle the [work it took over from closed threads](docs/reference/thread-ledger.md#finish-a-thread)
and any waiting close requests. The older service ignores those records.
Save new drafts before rolling back.
To recover previously paired drafts on the older Web, keep the original
pairing file and browser key.

**Going back.** Stop Web, then the daemon. The return block restores
the previous shared files before changing versions. It leaves private
files in place and stops for review if a shared file changed.
If you moved the original profile to a backup, set the new file aside and
restore the original file at its exact path **before restarting Web**.
Use the original `start-web.sh` and `start-daemon.sh` unchanged, with
the same browser profile. Verify sign-in and return to the open conversation
and run step 9 if that release has Doctor. Otherwise, send a short message
and check the reply. The return block skips release selection and ancestry
checks and keeps the plan and its copies.

   ```bash
   set -eu
   test -f services/chat-stream-v2/main.py
   plan_dir=$(cat .pentacle-deploy/upgrade-current)
   . "$plan_dir/plan.env"
   "$py" .pentacle-deploy/upgrade-helper/bin/pentacle update --restore-rules --install "$PWD"
   git checkout --detach "$previous"
   if test -f releases/web.commit; then
     git -C ../pentacle-web checkout --detach "$(cat releases/web.commit)"
     (cd ../pentacle-web && npm ci && npm run build:web)
   else
     npm ci
     npm run build:web
   fi
   "$py" -m pip install -r services/chat-stream-v2/requirements.txt -e services/agent-orch
   ```

Confirm the previous daemon revision and its matching Web build. A
bundled release uses the daemon commit for both. A split release lists
its Web commit in the restored `releases/web.commit`. Use your old
descriptor path for rollback if you customized it.

## If the previous version cannot start

Only when the previous version will not start on the current databases, stop
both processes and explicitly run `restore-stores.sh` from the plan directory.
It replaces every recorded database with its first verified copy and removes
its WAL and shared-memory sidecars. **Everything stored since those copies is
lost.** No upgrade or rollback step restores databases automatically. Start
both processes with the saved launchers and verify a new reply afterwards.

## Doctor output

Run `bin/pentacle doctor` for read-only checks. Add `--live` to create one short
provider conversation and close it afterwards. The groups check prerequisites,
source identity, dependencies, daemon, web build, private configuration,
provider executables and workspace paths. A failed prerequisite skips dependent
checks and names it in `blocked_by`. A hand-started daemon needs no service unit; a service unit
passes when it runs this checkout's daemon script by absolute path or from this
checkout as its working directory. A web host with sign-in on answers health
with a sign-in challenge, so `web.reachable` warns that web health and version
are unverified and `web.commit` is skipped.

Exit codes: 0 means no failed check, 1 means a check failed, 2 means the command
could not run or a checklist helper refused. Unexpected internal errors exit
70. Follow each finding's fix, then run the doctor again. Send
`bin/pentacle doctor --json` when requesting help; its fixed findings omit
credentials, environment values, URLs and personal names. Keep raw config,
tokens, plan files, launchers and provider transcripts private.
Doctor lists long Atlas names in the terminal and shows only counts by kind in JSON.

## Managed Web

A managed Tailscale Threads binding requires the staged
`releases/<sha>-web/app` layout. A sibling checkout cannot read that
binding. Keep the job running and follow the
[Web release and recovery guide](https://github.com/HJK6/pentacle-web/blob/main/docs/release.md)
with the Web SHA from the target release’s `releases/web.commit`.
Coordinate the daemon upgrade and database backup with the release owner.
Keep the original profile and binding in place. Check the same nonempty
Threads namespace before switching, after the staged start and after restart.
Use the transaction’s `put-back` on failure and verify the original scope
and history. If the existing job cannot use that procedure, stop before
changing either service.
