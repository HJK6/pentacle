# Pentacle

Run coding agents on one machine or several. Pentacle keeps their chats,
terminals, questions and work history in one workspace. **Zephyr**, Pentacle’s
built-in assistant, can delegate work, follow up and bring decisions back to you.

[Watch the one-minute demo](https://pentacle.bot/#demo). Follow a simulated
music app project from the first idea through design review.

[Watch Inside Pentacle](https://pentacle.bot/#layers), a five-minute technical
film on how its seven layers work.

> **Agents work without asking for permission.** Pentacle starts Claude,
> Codex and Cursor agents with their permission questions turned off. They can
> change files and run commands on this computer without asking you first.
> Install Pentacle only where you’re comfortable with that.

## Explore the workspace

| I want to… | Start here |
| --- | --- |
| Install Pentacle | [Quick start](#quick-start) takes you from a checkout to your first reply. |
| Start a conversation about an idea | [Threads](docs/thread-ledger.md) explains how an assistant can open one for you and how to use **New thread** yourself. |
| Set up my assistant | [Connect your assistant](docs/assistant.md) or [check automatic threads](docs/assistant.md#supplying-assistant-guidelines) for an existing one. |
| Check progress | Open **Atlas** and [follow a lane](docs/web_work_lanes.md) to see a task’s stage, estimated hours left and checklist. Lanes need a [one-time setup](docs/web_work_lanes.md#set-up-lanes). |
| Connect my phone | Follow [Pentacle Mobile setup](https://github.com/HJK6/pentacle-mobile#getting-started). |
| Update an installation | [Upgrade](UPGRADE.md) covers preparation, checks and rollback. See the [release notes](https://github.com/HJK6/pentacle/releases) for changes. |
| Get help | [Setup help](#setup-help) covers common problems and how to report one. |

In a chat, choose **Terminal** to see the live session. Use the
[workspace controls](docs/WEB_NEXT.md#arrange-the-desktop-workspace) to arrange panes.
Open [Questions](docs/typed_question_cards.md#web) to make a decision or
[Reports](docs/reports_showcase.md) to comment on an agent’s work.
The Design library lives in [Dashboards](docs/dashboards_view.md).
You can also [record a message](docs/chat_protocol.md#web-composer-recording)
or [answer by voice](docs/web_voice_answers.md).

## How it fits together

- The [daemon](services/chat-stream-v2/README.md) coordinates sessions, messages,
  [provider accounts](docs/provider_accounts.md), [usage](docs/usage_accounting.md)
  and [admission checks](docs/completion-admission-guards.md). The
  [`agent-orch` CLI](docs/agent_orchestration_setup.md) connects to it.
- The [process workspace](PROCESS.md) keeps shared instructions, work specs
  and evidence outside individual sessions. An assistant can use that state
  for [recovery](docs/assistant_recovery.md) and [handoffs](docs/assistant_transfer.md).
- [Pentacle Web](https://github.com/HJK6/pentacle-web) runs in a browser or as an installed web app.
  Its Node host connects to the daemon and handles terminal access.
  [Pentacle Mobile](https://github.com/HJK6/pentacle-mobile) connects to the
  same daemon with its own credential.

## Quick start

For agent-assisted setup, give your coding agent [AGENT_SETUP.md](AGENT_SETUP.md).
It holds the full setup checklist. Keep your provider account ready; sign-in
and device approvals may need you.

These steps set up one computer. For an existing installation, follow
[the upgrade guide](UPGRADE.md) to preserve your settings and conversations.

**Prerequisites.** Use macOS or Linux, Git, Node.js 22.x (22.18 or later), npm, Python 3.11+, tmux, native build tools and at
least one signed-in agent CLI (`claude` or `codex`). Use Python 3.13 for the Web build, as in the [Web build guide](https://github.com/HJK6/pentacle-web#build). On Windows, run the commands inside WSL, including the Node host. For a Windows-native host attaching to WSL, see [terminal transport](docs/desktop_config.md#connection-and-terminal-transport).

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

**1. Install the daemon and the matching Web app.** Keep the two checkouts
side by side. Each daemon release selects a compatible Web revision in
`releases/web.commit`. Start in the daemon checkout. The first command clones Web into an unused
`../pentacle-web` directory, builds it and checks the revision. Stop on any error.

```sh
bin/install-web &&
python3 -m venv .venv &&
. .venv/bin/activate &&
python -m pip install -r services/chat-stream-v2/requirements.txt -e services/agent-orch &&
python bin/pentacle update --install-rules &&
mkdir -p "$HOME/.config/pentacle" "$HOME/workspace" &&
chmod 700 "$HOME/.config/pentacle"
```

Setup installs the shared role rules and creates only missing private
templates. It uses your configured agent-orch memory directory, or
`$HOME/.config/pentacle/memory` by default. A bound assistant receives verified rules automatically.

**Starting with Zephyr?** After step 1, follow the
[assistant setup guide](docs/assistant.md#bootstrap-your-own-assistant)
instead of steps 2–4. It starts its own daemon and web host with private
state and shows you how to verify a reply from Zephyr.

**2. Issue the web host's daemon credential** without printing it.
This command refuses to overwrite an existing file. Keep the credential private.

```sh
python services/chat-stream-v2/tools/operator_auth_cli.py issue --client-kind pentacle --label web |
  python -c 'import json,os,pathlib,sys; p=pathlib.Path.home()/".config/pentacle/desktop.token"; fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600); os.write(fd,json.load(sys.stdin)["code"].encode()); os.close(fd); p.chmod(0o600)'
```

Create the private Web files using **Start a local host** in
`../pentacle-web/README.md` ([online example](https://github.com/HJK6/pentacle-web#start-a-local-host)).
Use the example from the checked-out version. In `$HOME/.config/pentacle`,
create `host.json`, `profile.js`, the two empty asset directories and a new,
independent Web login secret in `login.token`. Use absolute paths. Set both
`credential` and `chatStream.tokenPath` to the existing `desktop.token` from
step 2. Use port **7795** for the Web port and origin, **7791** for the
daemon, and `local` for the host. Keep the files owner-only (mode 0600).

**3. Start the daemon** in one terminal. Provider binaries come from your
PATH and transcripts stay in each provider's native directory. Pick another port here and in the config if
7791 is taken. Then agents need the new port too. Save it as `~/.agent-orch/config.json`.
If that file already exists, change only the `url` in it.

```json
{"local_host_id": "local", "chat_stream": {"url": "ws://127.0.0.1:PORT"}}
```

If you use Claude, answer its two safety questions once **before** you start
the daemon. Run `(cd "$HOME/workspace" && claude --dangerously-skip-permissions)`.
Use the arrow keys to choose **Yes, I trust this folder**, then
**Yes, I accept**, and type `/exit`. **No, exit** is selected at first, so
don’t just press Enter. Pentacle can’t show you these questions later, and
agents won’t start until you’ve answered them. Claude asks about trust once
for each new folder. Skip this if you only use Codex.

```sh
python services/chat-stream-v2/main.py --host 127.0.0.1 --port 7791 \
  --local-host local --db "$HOME/.config/pentacle/sessions.db" \
  --claude-bin "$(command -v claude)" --codex-bin "$(command -v codex)" \
  --spawn-cwd "$HOME/workspace" --projects-root "$HOME/.claude/projects"
```

**4. Start Web** from the daemon checkout in a second local terminal.
If you previously exported `PENTACLE_CONFIG` or `PENTACLE_DESKTOP_CONFIG`,
use a fresh shell without either variable.

```sh
cd ../pentacle-web &&
node server --validate-desktop-config --config "$HOME/.config/pentacle/host.json" &&
node server --config "$HOME/.config/pentacle/host.json"
```

Open `http://127.0.0.1:7795` and sign in with your **Web login**, the secret
you saved in `login.token`. The page calls it **Access token**.
In that browser open `/api/health`. Check that `build_commit` matches
`releases/web.commit` in the daemon checkout. Return to the app.

Choose **Threads**, then **New thread**. With this setup every browser
signed in to local Web has Threads. Each browser profile keeps its own
drafts. No pairing command is needed. To use
[Threads on another device](https://github.com/HJK6/pentacle-web#threads-on-another-device),
follow the Web guide.

Choose your signed-in provider and model, then select
**Start thread**. Send a short message and wait for the reply. Reload the page
and reopen the thread to check that the conversation is still there.
When you’re done, [finish the discussion](docs/thread-ledger.md#finish-a-discussion)
without losing its history.

Keep the daemon running while any client is open.
For remote access, follow the Tailscale identity instructions in the
checked-out Web guide. Keep the local host bound to loopback. Developers can also build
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
| Threads unavailable | Check the served version against `releases/web.commit` and the operator connection in your [Web setup](https://github.com/HJK6/pentacle-web#local-threads). |
| No local provider or no reply | Check `providers.executables`. Sign in to your CLI, check Claude folder trust if applicable and restart your daemon with the CLI on your PATH. |
| Port in use or `daemon.reachable` fails | Check for an existing daemon first. If you change its port, match it in the private config and restart Web. |
| Web works but `web.reachable` warns about sign-in | In the signed-in browser compare `/api/health` → `build_commit` with `releases/web.commit`. |
| `web.build` fails | Check the revision in `../pentacle-web` against `releases/web.commit`. Preserve local edits, select that commit, run `npm ci` and `npm run build:web` there, then restart Web. |
| Version unknown | Use the full clone above for a ZIP install. In a shallow clone, run `git fetch --unshallow`. Retry `bin/pentacle update --check` when online. |
| Upgrade stopped | Keep the saved plan and backups. Follow [UPGRADE.md](UPGRADE.md) for the failed step or rollback. |

Still stuck? Use the [install issue form](https://github.com/HJK6/pentacle/issues/new?template=install-problem.md)
with `bin/pentacle version` and `bin/pentacle doctor --json`. Keep config,
tokens, logs and transcripts private.

## Configuration

The private `host.json` selects the Web profile, credential files and
listener. The profile specifies the daemon URL and host names. Use
`bin/pentacle doctor --config /absolute/path/to/host.json` for a custom
descriptor, with `--web-url` if the Web address differs. Never commit
credentials, private configuration or runtime databases.

See [daemon setup and remote clients](services/chat-stream-v2/README.md)
and [public support boundaries](docs/public_release.md).

## Build your own client

Start with the [independent client walkthrough](docs/chat_protocol.md#independent-client-walkthrough)
and its [Python example](services/chat-stream-v2/tools/independent_client_example.py).
Use a disposable daemon and fixture session. The example connects to the
daemon WebSocket, authenticates, reads history and verifies a send, its live echo and history recovery. Keep the operator credential in a trusted process.

[Pentacle Web](https://github.com/HJK6/pentacle-web) talks to its Node host over `/cc`.
That bridge carries browser actions and events. The host holds the daemon
credential. Use the daemon protocol for independent clients.

## Repositories

| Repository | What it provides | Clone it? |
| --- | --- | --- |
| [pentacle](https://github.com/HJK6/pentacle) | Daemon, `agent-orch` CLI and process workspace | Yes, on the computer running your agents. |
| [pentacle-web](https://github.com/HJK6/pentacle-web) | Browser workspace and Node host | Yes for Web. Use the version in `releases/web.commit`. |
| [pentacle-mobile](https://github.com/HJK6/pentacle-mobile) | Phone client | Only to build the phone app. |
| [pentacle-chat-core](https://github.com/HJK6/pentacle-chat-core) | Shared chat model and rendering library | No. Both clients vendor a copy in `pentacle-chat-core/`. Clone upstream only to work on the library. |

## Build and test

```sh
npm ci && npm test                        # daemon repository tools and shared fixtures
npm --prefix pentacle-chat-core test     # shared chat model and type checks
(cd ../pentacle-web && npm test)          # browser and host tests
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
