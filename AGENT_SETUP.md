# Agent setup: Pentacle

Give a capable coding agent, such as Fable or Astra, this file's path and ask it
to complete the setup. The agent should read the linked instructions, inspect
the computer, carry out the steps and verify the result. You do not need a
separate chat-core checkout.

## Before starting

Set up Pentacle Web (the recommended client), mobile, or both. The daemon runs
on the computer where your coding agents work; Pentacle Web (a browser/PWA
served by the Node web host on that computer) and the phone are clients of that
daemon. Start with one host named `local` and one working provider. Add other
hosts later.

The daemon and web host run on macOS and Linux. An iPhone build needs a Mac
with Xcode. Use an existing authenticated Claude or Codex CLI, or let the agent
install/configure one and request the account login when needed. Phone signing,
trust and unlock actions may require the owner. These are setup prerequisites,
not tasks the agent should pretend it completed.

## Optional preferences

Use the defaults through the first reply unless the owner already has preferences.
Afterwards the owner can choose any of the following.

- Keep **Zephyr** as the name of the built-in assistant or choose another name?
- Which **model** should the assistant run, if not the default? The default is
  Opus 5.6 at high effort for Claude and GPT-6.3 Astra at medium effort for Codex.
  The [planner for automatic threads](docs/assistant.md#3-check-automatic-threads)
  defaults to Fable with Claude or Astra with Codex, both at high effort.
- Do you want to connect a **ChatGPT "Dot"** agent for large assignments?
- Do you want to change the app **icons or colours** from the shipped defaults?
- What do you want to **call your machines** (display names)?

## Agent checklist

1. **Inspect first.** Read [README.md](README.md) and the relevant repository's
   `AGENTS.md`. Check the OS, installed tools, provider login, existing config and
   whether a daemon already listens on the intended port. Preserve existing
   configuration and user files. Do not start a duplicate daemon or replace a
   working credential unnecessarily.
2. **Prepare the daemon host.** Follow [Quick start](README.md#quick-start):
   clone, select the latest stable release with its block (stop and tell the
   owner if it reports that none is published), then Node.js 22.x (22.18 or later), Python 3.11+ for the daemon,
   Python 3.13 for the Web build,
   tmux, dependencies and provider paths. Use a
   private workspace outside this checkout. Read the selected version’s README.
   For Claude, have the owner answer its two safety questions once, as described
   in Quick start step 3. With Zephyr, use the folder from step 1 of the
   assistant setup. Tell the owner that Pentacle starts its agents without
   permission questions. Skip Claude’s questions for Codex-only installs. For mobile-only use, the daemon
   needs the Python dependencies, tmux and provider CLI; the web host is optional.
   For a fresh installation with Zephyr, use the [assistant setup steps](#name-and-bootstrap-your-own-assistant)
   in place of steps 3 and 4, then continue at step 5. Confirm a reply from
   Zephyr in the assistant chat. Preserve existing installations and bindings.
3. **Configure one consistent host.** Use `--local-host local`, `local` in client
   host lists, the real provider executable paths, and the real transcript
   directory. Store the database/config/credentials outside the public repo.
   Start the documented daemon command in a persistent terminal or service and
   record how to stop and restart it. The optional [daemon unit guide](services/chat-stream-v2/deploy/daemon/README.md)
   uses `--state-dir`, unlike the README's `--db` path. An existing install must
   keep its own store paths when adopting a unit.

4. **Set up Pentacle Web.** Follow [Quick start](README.md#quick-start)
   in the selected release. The `bin/install-web` command builds the exact
   `releases/web.commit` in `../pentacle-web`. Prepare the private descriptor
   and profile from that Web checkout. Use the existing daemon credential
   and a separate Web login. For local use, start Web and have
   the owner sign in. Verify the served commit at `/api/health` and
   check that **Threads** offers **New thread** without a pairing command.
   For Tailscale identity follow the
   [Web instructions](https://github.com/HJK6/pentacle-web) instead.
   For multiple hosts,
   populate hostNames/hostColors and exact chatStream.hostMap aliases; verify
   the local badge. The public [microphone service](mic-server/README.md) includes the runnable
   `mic-server/mic_server.py` entrypoint and starts with capture off. Keep mic disabled
   until its devices, models and endpoint are provisioned and verified.
   Web receives usage updates automatically when the daemon limits collector supplies them.
   Machine-stat cards come from daemon hosts.stats frames (hosts payload); machineStats is ignored.
   Preserve the private overlay and existing saved Settings during upgrades.

5. **Set up mobile if requested.** Clone
   [pentacle-mobile](https://github.com/HJK6/pentacle-mobile), then follow its
   [mobile setup guide](https://github.com/HJK6/pentacle-mobile/blob/main/AGENT_SETUP.md).
   Configure an endpoint the device can reach and issue its single-use link on
   the daemon host using `services/chat-stream-v2/tools/mobile_enrollment_cli.py`.
   Read [network access](docs/REMOTE_AUTH.md) before changing the listener.
6. **Verify real use.** Confirm the daemon stays running. On Web, select
   **Threads → New thread**, choose a provider and model, then select
   **Start thread**. Send a goal with a clear check and wait for a reply.
   Open **Status** and confirm the objective and open check appear. If they
   are missing, ask the thread lead to [save them with
   `agent-orch thread-ledger thread update`](docs/thread-ledger.md#save-the-objective-and-checks).
   Reload the page and reopen the thread to check its history. On each other requested
   client, start a session on `local` and confirm a reply in that client.
   Do not repeat the repository's full test suites just to install the app.
   The final `bin/pentacle doctor --live` check creates and closes a short
   provider conversation. Use `--config`, `--daemon-url` and
   `--web-url` for non-default endpoints. Follow [UPGRADE.md](UPGRADE.md) for later upgrades.
7. **Finish with a short handover.** Report both source revisions,
   config paths, daemon endpoint, start/stop commands and the observed reply.
   Keep tokens and enrollment links out of the report. If an owner login,
   signing or device action remains, name that exact step and resume after it;
   do not claim the setup is complete.

## Configure metrics, memory sync and operator questions

Follow [the agent metrics and memory guide](docs/AGENT_METRICS_AND_MEMORY.md) to
set up Claude account limits, local/remote machine stats, Syncthing shared
memory, and questions through Updates. By default operator questions route
through `agent-orch prompt ask` (asynchronous and durable; the operator answers
in Updates); a fleet that prefers different behavior injects its own override on
top of that default. The daemon already disables Claude's native
`AskUserQuestion` tool. Include these requested features in the handover and
verify them using the guide's acceptance checks.

## If a step fails

Start with [setup help](README.md#setup-help). A refused socket needs a running,
reachable daemon; an authentication error needs the matching client credential;
an unavailable provider needs a working provider CLI and login. A physical
phone's `localhost` is the phone itself. Check these before rebuilding clients.

The shared library is public at
[pentacle-chat-core](https://github.com/HJK6/pentacle-chat-core), but its source
is already included in both client repositories. Do not fetch a sibling copy
or change the vendored dependency to make installation work.

## Name and bootstrap your own assistant

Follow the exact [two-phase own-assistant recipe](docs/assistant.md#bootstrap-your-own-assistant)
after installing dependencies and signing in to the provider. Run the checked-in wrapper with explicit
endpoint, owner-only operator credential, physical host label, name,
provider, private workspace and instructions file. Model and effort are
optional. Dry-run has no
mutation. Activation uses authenticated operator spawn, returns the actual ready
backend stream/generation and writes owner-only config. The owner restarts the
same daemon/stores and verifies binding before the first input. The wrapper
never installs or restarts a service.

The name is display identity; `assistant` is the protected role and `local` is
the physical execution host label. Web/mobile use the host's reachable address
and matching role, without a legacy assistant alias or a rebuild just to set a
display title. Mic stays disabled by default; naming a typed assistant does not
customize the current fixed voice wake. Use [the process kit](process/README.md)
and [memory discovery](process/MEMORY.md) for private facts, preferences,
decisions and work; configure daemon and CLI memory roots separately.

## Contributions

PRs, feature requests, and bug reports are welcome — open an issue or pull
request at <https://github.com/HJK6/pentacle/issues>.
