# Pentacle

Run coding agents on one machine or several. Pentacle keeps their chats,
terminals, questions and work history in one workspace. **Zephyr**, Pentacle’s
built-in assistant, can delegate work, follow up and bring decisions back to you.

[Watch the one-minute demo](https://pentacle.bot/#demo). Follow a simulated
music app project from the first idea through design review. The demo uses
a custom assistant name. New assistants default to Zephyr.

[Install Pentacle](#quick-start) · [Fix setup problems](#setup-help) · [Upgrade](UPGRADE.md) · [Release notes](https://github.com/HJK6/pentacle/releases)

## Explore the workspace

Use **Threads** to start or revisit a conversation. Choose **Terminal** in
a chat to see its live terminal. On a wide screen you can put two main panes
side by side and keep the lanes panel open alongside them. On a phone, switch
between sections. [Workspace controls](docs/WEB_NEXT.md#arrange-the-desktop-workspace)
cover placement, resizing and full screen.

| To do this | Start here |
| --- | --- |
| See what is running or blocked | Open **Atlas** and select a [lane](docs/web_work_lanes.md) to inspect its goals and work items. Projects group related lanes. |
| Give a decision or review a design | Open [Questions](docs/typed_question_cards.md#web). Use [Dashboards](docs/dashboards_view.md) for the Design library and other views available on the host. |
| Review an agent’s report | [Reports](docs/report_assets.md) can include sections and tables. [Version 2 reviews](docs/typed_question_cards.md#version-2-review) support comments, section decisions and partial submissions when enabled. |
| Follow a topic across messages | Use the [thread ledger](docs/thread-ledger.md) to read a timeline by goal, lane or chat. With named threads enabled, use `agent-orch thread-ledger timeline --thread <thread-id>`. The assistant can [start an idea thread with a planner](docs/thread-ledger.md#start-a-new-idea-with-a-planner). |
| Record a message or answer | Use the [chat microphone](docs/chat_protocol.md#web-composer-recording) or [question controls](docs/web_voice_answers.md). |

## How it fits together

- The [daemon](services/chat-stream-v2/README.md) coordinates sessions, messages,
  [provider accounts](docs/provider_accounts.md), [usage](docs/usage_accounting.md)
  and [admission checks](docs/completion-admission-guards.md). The
  [`agent-orch` CLI](docs/agent_orchestration_setup.md) connects to it.
- The [process workspace](PROCESS.md) keeps shared instructions, work specs
  and evidence outside individual sessions. An assistant can use that state
  for [recovery](docs/assistant_recovery.md) and [handoffs](docs/assistant_transfer.md).
- [Pentacle Web](server/README.md) runs in a browser or as an installed web app.
  Its Node host connects to the daemon and handles terminal access.
  [Pentacle Mobile](https://github.com/HJK6/pentacle-mobile) connects to the
  same daemon with its own credential.

## Quick start

For agent-assisted setup, give your coding agent [AGENT_SETUP.md](AGENT_SETUP.md).
It holds the full setup checklist. Keep your provider account ready; sign-in
and device approvals may need you.

These steps set up one computer. For an existing installation, follow
[the upgrade guide](UPGRADE.md) to preserve your settings and conversations.

**Prerequisites.** Use macOS or Linux, Git, Node.js 22.12+, Python 3.11+, tmux, and at
least one signed-in agent CLI (`claude` or `codex`). On Windows, run the commands inside WSL, including the Node host. For a Windows-native host attaching to WSL, see [terminal transport](docs/desktop_config.md#connection-and-terminal-transport).

**Get the latest stable release.** Use a full Git clone. Version checks and
upgrades need its history. GitHub’s source ZIP lacks that history.

```sh
git clone https://github.com/HJK6/pentacle.git
cd pentacle
```

Then check out the latest stable commit named in the release list on `main`.
If the command fails, stop before installing. Staying on `main` means running
a development build.

```sh
remote="${PENTACLE_RELEASE_REMOTE:-https://github.com/HJK6/pentacle.git}"
git fetch "$remote" main &&
stable=$(git show FETCH_HEAD:releases/manifest.json | python3 -c 'import json,sys; r=json.load(sys.stdin)["releases"]; print(r[-1]["commit"] if r else "")') &&
if [ -n "$stable" ]; then git checkout --detach "$stable"; else echo "No stable Pentacle release is published yet; nothing was changed. Staying on main means a development build." >&2; false; fi
```

Run `bin/pentacle version` and continue with **step 1 in the README in your
checkout**. The page on GitHub can describe changes ahead of your release.
**On 2.0.0**, skip the old Chats menu instructions. This release lacks local
Threads pairing. After setup, use `bin/pentacle doctor --live` to verify
a provider reply and `bin/pentacle update --check` to look for an upgrade.

**1. Install dependencies and copy the example configuration.**

```sh
npm ci
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r services/chat-stream-v2/requirements.txt -e services/agent-orch
mkdir -p "$HOME/.config/pentacle" "$HOME/workspace"
chmod 700 "$HOME/.config/pentacle"
cp pentacle.config.example.js "$HOME/.config/pentacle/pentacle.config.js"
```

**Starting with Zephyr?** After step 1, follow the
[assistant setup guide](docs/assistant.md#bootstrap-your-own-assistant)
instead of steps 2–4. It starts its own daemon and web host with private
state and shows you how to verify a reply from Zephyr.

**2. Issue the web host's daemon credential** without printing it.
This command refuses to overwrite an existing file. The path matches `chatStream.tokenPath` in the example config.

```sh
python services/chat-stream-v2/tools/operator_auth_cli.py issue --client-kind pentacle --label web |
  python -c 'import json,os,pathlib,sys; p=pathlib.Path.home()/".config/pentacle/desktop.token"; fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600); os.write(fd,json.load(sys.stdin)["code"].encode()); os.close(fd); p.chmod(0o600)'
```

**3. Start the daemon** in one terminal. `local` is the host identity in the
example config; provider binaries come from your PATH and transcripts stay in
each provider's native directory. Pick another port here and in the config if
7791 is taken. If you use Claude, run `claude` in `$HOME/workspace` first
and review its folder trust prompt. Codex-only installs skip the Claude trust prompt and still start the daemon.

```sh
python services/chat-stream-v2/main.py --host 127.0.0.1 --port 7791 \
  --local-host local --db "$HOME/.config/pentacle/sessions.db" \
  --claude-bin "$(command -v claude)" --codex-bin "$(command -v codex)" \
  --spawn-cwd "$HOME/workspace" --projects-root "$HOME/.claude/projects"
```

**4. Build and serve Pentacle Web** in another terminal, then open the printed
`http://127.0.0.1:7795` (install it as a PWA if you like):

```sh
npm run build:web
PENTACLE_CONFIG="$HOME/.config/pentacle/pentacle.config.js" node server --port 7795
```

To use **Threads**, keep that terminal open on the local machine. In your
browser at `http://127.0.0.1:7795`, select **Threads**. Type the full
`pair` command shown by your own browser into the terminal running Web
within two minutes. When the terminal confirms pairing, reopen **Threads**
and select **+** to start a conversation. Reuse the same browser profile
after restarting. [Local pairing](server/README.md#local-threads) explains
how to change browsers and what happens to private drafts.

In **New thread**, choose your signed-in provider and model, then select
**Start thread**. Send a short message and wait for the reply. Reload the page
and reopen the thread to check that the conversation is still there.

Keep the daemon running while any client is open.
To reach Pentacle Web from other devices,
put it behind `tailscale serve` with Tailscale identity; [web host
setup](server/README.md) covers `--auth`, `--origin`, `--allow-login` and the
security boundary. Developers can also build
[Pentacle Mobile](https://github.com/HJK6/pentacle-mobile#manual-quick-start)
from source and enroll it with the same daemon.

With the virtual environment active, run `bin/pentacle doctor` for read-only
checks. The optional `bin/pentacle doctor --live` creates and closes a short
provider chat. See [setup help](#setup-help) or give your agent
[UPGRADE.md](UPGRADE.md) to check for updates and guide an upgrade.
The optional [daemon unit guide](services/chat-stream-v2/deploy/daemon/README.md)
uses `--state-dir`, unlike this quick start's `--db` path. Keep an existing
install's own store paths when adopting a unit.

## Setup help

From the checkout with the virtual environment active, run `bin/pentacle doctor`.
Fix the first failed check, then run it again. If `live.reply` was skipped,
Doctor has not checked a provider reply.

| What you see | Next step |
| --- | --- |
| Threads unavailable | Check `bin/pentacle version`. For releases with [local pairing](server/README.md#local-threads), open Web in a foreground terminal on the host and pair in your browser. |
| No local provider or no reply | Check `providers.executables`. Sign in to your CLI, check Claude folder trust if applicable and restart your daemon with the CLI on your PATH. |
| Port in use or `daemon.reachable` fails | Check for an existing daemon first. If you change its port, match it in the private config and restart Web. |
| Web works but `web.reachable` warns about sign-in | Sign-in hides build health. See [upgrade preparation](UPGRADE.md) before upgrading. |
| Version unknown | Use the full clone above for a ZIP install. In a shallow clone, run `git fetch --unshallow`. Retry `bin/pentacle update --check` when online. |
| Upgrade stopped | Keep the saved plan and backups. Follow [UPGRADE.md](UPGRADE.md) for the failed step or rollback. |

Still stuck? Use the [install issue form](https://github.com/HJK6/pentacle/issues/new?template=install-problem.md)
with `bin/pentacle version` and `bin/pentacle doctor --json`. Keep config,
tokens, logs and transcripts private.

## Configuration

The private config (`$HOME/.config/pentacle/pentacle.config.js`) selects the
daemon URL and token path, host labels, terminal transports and optional
features; see the [configuration reference](docs/desktop_config.md). The token
must be a regular mode-0600 file in a mode-0700 directory with no symbolic-link
ancestors. Never commit credentials or runtime databases.

See [daemon setup and remote clients](services/chat-stream-v2/README.md)
and [public support boundaries](docs/public_release.md).

## Build your own client

Start with the [independent client walkthrough](docs/chat_protocol.md#independent-client-walkthrough)
and its [Python example](services/chat-stream-v2/tools/independent_client_example.py).
Use a disposable daemon and fixture session. The example connects to the
daemon WebSocket, authenticates, reads history and verifies a send, its live echo and history recovery. Keep the operator credential in a trusted process.

The bundled [browser app](renderer/next/entry.js) talks to the Node host over [`/cc`](server/README.md#websocket-protocol-cc).
That bridge carries browser actions and events. The host holds the daemon
credential. Use the daemon protocol for independent clients.

## Repositories

| Repository | What it provides | Clone it? |
| --- | --- | --- |
| [pentacle](https://github.com/HJK6/pentacle) | Daemon, `agent-orch` CLI, process workspace and Pentacle Web | Yes, on the computer running your agents. |
| [pentacle-web](https://github.com/HJK6/pentacle-web) | Earlier standalone web build | For reference. Build the current app from [pentacle](https://github.com/HJK6/pentacle). |
| [pentacle-mobile](https://github.com/HJK6/pentacle-mobile) | Phone client | Only to build the phone app. |
| [pentacle-chat-core](https://github.com/HJK6/pentacle-chat-core) | Shared chat model and rendering library | No. Both clients vendor a copy in `pentacle-chat-core/`. Clone upstream only to work on the library. |

## Build and test

```sh
npm run prestart                          # shared renderer libraries
npm run build:web                         # browser workspace and embeds
npm test                                  # shared host and renderer tests
python -m pytest services/chat-stream-v2/tests
python -m pytest services/agent-orch/tests
```

Run these checks with the virtual environment active and the dependencies
from Quick start installed. The daemon tests exercise both Bash and Zsh remote shells; install both first
(`sudo apt-get install bash zsh` on Debian/Ubuntu). For the owned browser gate,
prerequisites and evidence boundaries, see [the E2E harness](docs/E2E_HARNESS.md).
The default Python suite excludes the long-running soak tier.
Tests that need real provider CLIs are opt-in with `PENTACLE_LIVE_TESTS=1`.

The certified daemon runner is `python services/chat-stream-v2/tools/run_gate.py merge`
from a clean Git checkout. It runs the unit and socket smoke tiers and writes
evidence outside the repository. On macOS its multi-bind preflight requires the
documented [loopback alias](services/chat-stream-v2/deploy/loopback-alias/README.md).
See the [public workflow](docs/repo_workflow.md) for CI checks.

## Work process

Start with [PROCESS.md](PROCESS.md), [workspace setup](process/README.md) and
[AGENTS.md](AGENTS.md). The included process supplies spec templates,
lifecycle directories, validation and search tools, development and QA
guidelines, and optional daemon-backed agent coordination. Copy the process
workspace to a private directory before adding real work or receipts.

## Contributions

PRs, feature requests and bug reports are welcome at
<https://github.com/HJK6/pentacle/issues>.
