# Use your assistant

Talk to **Zephyr**, the built-in assistant, in one chat. Ask a quick question,
bring up a new idea or check on work in a [lane](web_work_lanes.md).
When a decision needs your input, look in [Questions](typed_question_cards.md).

- **Already chatting with your assistant?** [Check automatic threads](#supplying-assistant-guidelines).
- **First installation?** Complete [Quick start](../README.md#quick-start) through step 1, then [connect the assistant](#bootstrap-your-own-assistant).
- **Prefer to choose an agent yourself?** [Start a thread manually](thread-ledger.md#start-one-yourself). You can skip assistant setup.

## Supplying assistant guidelines

Automatic routing from Home is off by default. The service
provides subject rules with `pending-replies` even when file guidelines are off.
Use steps 1 and 4 to supply and verify additional guidelines. The owner can
check routing and the planner in steps 2 and 3. Provider access, approvals
and limits still apply. Leave the
primary assistant’s [strict publication](reference/assistant.md#direct-replies-and-strict-publication) on.

### 1. Point the daemon at the instructions

Use the same private workspace for [setup](../AGENT_SETUP.md) and
[updates](../UPGRADE.md). It holds the release's role instructions and your
[private preferences](reference/assistant.md#private-preferences).
Keep local changes in those private files. To create specs and use the
workspace tools, install the [full process kit](../process/README.md).

Set `AGENT_ORCH_MEMORY_REPO` to the absolute path of that workspace in the
daemon environment. For spec history, use a private Git repository with the
files committed on `main` and set `PENTACLE_MEMORY_ROOT` to the same directory.
For a plain directory, leave `PENTACLE_MEMORY_ROOT` unset. It can supply
guidelines but the daemon cannot file spec changes from it.

Check that both files in each list exist. If your
installation predates private templates, set `AGENT_ORCH_MEMORY_REPO` in the
owner's shell as well. From the installed checkout, run
`bin/pentacle update --install-rules` to create the missing templates.
Review any difference it reports before proceeding.

Set the [ordered file lists](reference/assistant.md#guideline-delivery) in the daemon environment.
Restart the daemon with its existing stores and assistant binding.
The assistant and any advisor you choose receive the verified rules automatically,
including after an upgrade. An explicit `PENTACLE_ASSISTANT_GUIDELINES_ENABLED=0`
keeps delivery off. Remove it to use the default. This does not create an
assistant or advisor.

An advisor is optional. If you never chose one, the assistant can start agents,
send follow-up work and ask you questions without waiting for a ruling.
Spending approvals and other limits still apply. Losing an advisor keeps
existing safeguards in place.

### 2. Check your installation

Open a separate operator shell with the installed `agent-orch` on your path.
If you use a custom memory directory, export `AGENT_ORCH_MEMORY_REPO` in
this shell too. Use the same absolute path as the daemon so the update check
reads the installed rules.

Use the credential file from [bootstrap](#bootstrap-your-own-assistant).
Adjust the path if you chose another location. Set `AGENT_ORCH_WS_URL` if
the daemon uses a different address. Keep this login out of daemon and agent environments.

```sh
export OPERATOR_CREDENTIAL="$HOME/pentacle-private/operator.token"
export AGENT_ORCH_TOKEN="$(cat "$OPERATOR_CREDENTIAL")"
agent-orch thread-ledger setting get thread.tags.kinds
```

Stop if the read fails. Check the file and address before changing anything.
The list includes `thread` and is marked retired. Tag kinds, required tags, append,
filing and requests are [fixed settings](reference/thread-ledger.md#thread-settings).
Save your other current settings so you can restore them.

### 3. Check automatic threads

The four settings below default to `on`, `on`, `reply` and `off`, in order.
A saved choice takes precedence. An invalid value disables that setting.

Automatic hand-over from Home to a thread is not ready yet. It stays off
by default. On a new installation, connecting the first app leaves Home
unprotected. Upgrading from 3.0.0 keeps your existing Home protection.
Even a protected Home keeps routing off unless you saved another choice.
The service leaves saved `on` and `off` values intact.

With routing off, the assistant can answer in the main chat. You can
[start a thread yourself](thread-ledger.md#start-one-yourself).
The default `off` can prevent enrollment even if you never saved a choice.
An existing `observe` setting also carries over. The assistant still
answers in the main chat when it marks a message. If you reply to a
specific line, that choice can still send the reply to its thread.

Check the current settings in the operator shell.

```sh
agent-orch thread-ledger setting get thread.first_reply_enforcement
agent-orch thread-ledger setting get thread.delivery.lead.mode
agent-orch thread-ledger setting get thread.lead.publish.mode
agent-orch thread-ledger setting get thread.home.route.mode
```

Check the [planner choice](reference/thread-ledger.md#start-a-new-idea-with-a-planner)
for new threads. The general default prefers Claude when both supported
launchers are available. For an existing installation with hand-over on,
an automatic opening from Home prefers the primary assistant’s provider
unless a planner choice is saved. Check that the provider is signed in.

```sh
agent-orch thread-ledger setting get thread.new_idea.planner
```

If that choice is unavailable, select a supported provider, model and effort.
Replace the example below with a combination from your installation.
Include a fourth field only if you use a named account.

```sh
agent-orch thread-ledger setting set thread.new_idea.planner codex/gpt-6-luna/low
```

### 4. Verify delivery and try it

Send the assistant a short message and let it answer. In the operator shell,
run `agent-orch inspect <backend-stream>` with the `backend_stream_id` from
the bootstrap receipt or the [current binding](reference/assistant.md#binding-readback-and-recovery)
after a handoff. The visible chat, such as `local:assistant`, has no delivery record.

Look under `assistant_guidelines` for `seat: front_desk`, `delivery_status: delivered`
and `matches_current: True`. If you have a bound advisor, inspect its stream
after a ruling request or a direct message to it. Expect `seat: advisor` and its
own matching version. See [delivery timing and file overrides](reference/assistant.md#guideline-delivery)
if the record is missing or stale. After an update, run
`bin/pentacle update --verify-rules` to compare delivery with the installed version.

The check can still say delivery is pending after the instructions arrive.
A pending status alone is no reason to send a second copy.

Close the operator shell. Ask a quick question and check the answer in
the main chat. Use **New thread** to start a separate discussion.

**If a Codex thread won’t open**, check the launcher. Use the installed
Codex program directly. If a wrapper replaces itself with a different
program, Pentacle may be unable to verify which agent started.

Pentacle recognizes setup instructions marked by Codex 0.177.3. If Codex leaves them
unmarked, a global `AGENTS.md` and no project `AGENTS.md` can keep a new
thread from opening. Check **Threads** before trying again.

### Turn it off

Tell the assistant to stop opening threads automatically. Reopen the operator shell
as in step 2. Settle any outstanding replies. If Home discussions are
enforced, disable them before disabling first-reply enforcement. To turn
off all four modes, run the following commands in order.

```sh
agent-orch thread-ledger setting set thread.home.route.mode off
agent-orch thread-ledger setting set thread.first_reply_enforcement off
agent-orch thread-ledger setting set thread.lead.publish.mode off
agent-orch thread-ledger setting set thread.delivery.lead.mode off
```

For a rollback, restore the saved choices from step 2, including the planner.
Close the shell.
Set `PENTACLE_ASSISTANT_GUIDELINES_ENABLED=0` and restart the daemon to stop
future deliveries. The switch cannot erase instructions a running agent already received.
You can still use **New thread** with the [manual prerequisites](thread-ledger.md#start-one-yourself).

## Service defaults

These defaults apply to new installations and upgrades. An explicit
choice for one of these features takes precedence.

- The assistant names a [thread](reference/thread-ledger.md) when it starts an agent,
  even on a schedule, or gives a reason with `--no-thread`. Check older
  schedules too. With routing on, a task saved by the assistant needs its own
  active work item or the original Home message and its open discussion.
  A reason alone won’t start it. Use `--spec-id` to name an active work item.
- The [close check](reference/thread-ledger.md#the-desks-review-and-the-close-check)
  is on by default while the service counts your messages. A saved `off`
  stays off. [Rolling review](reference/thread-ledger.md#rolling-review-cutover)
  starts automatically when the desk is bound and the other requirements
  are met, unless you saved a different choice.
- Your assistant [closes a thread](thread-ledger.md#finish-a-discussion)
  when the conversation ends and sends further progress to the main chat.
  Only your assistant can reopen a finished thread.
  It keeps the thread open for a reply, decision or requested follow-up
  due there, or if you ask it to wait. After an hour of quiet, it can
  check the conversation even if you’ve never written there or a message
  in the agent’s chat is still marked as waiting. If a verified card
  answer remains unfiled for an hour,
  the assistant gets one reminder for the same set of answers.
  A change to that list can trigger another reminder. The check resumes
  after filing.
- [Fleet checks](../services/chat-stream-v2/deploy/fleet-checks.md) start when a desk is bound. To stop them, run `agent-orch heartbeat check-remove fleet`.
- [Plan cards](typed_question_cards.md#plans) are available by default. Set `PENTACLE_PLAN_CARDS=0` in the daemon environment to stop new ones.
- [Version 2 reports](report_assets.md#version-2) are enabled by default. Older readers receive version 1.

With a bound desk, the service also delivers [verified guidelines](#supplying-assistant-guidelines)
and [ordinary error alerts](contracts/error-alerts-v1.md#facts-and-delivery).
Muted alerts stay muted. With the digest enabled, [held messages](front_desk_wake_reduction.md)
can arrive the next time the desk wakes. Their original deadline still applies.

When the primary desk sends a final prose reply to an operator message,
the updated CLI requires a [follow-up choice](assistant-owed-items.md#legacy-due-delivery-and-switch)
unless you use direct promise posts. Older clients can still reply.

[Video uploads](../services/chat-stream-v2/README.md#videos-in-chat)
need a bound desk, `ffmpeg` and `ffprobe` by default. Size and free space limits still apply.

[Automatic desk recovery](reference/assistant.md#automatic-restore-of-the-bound-seat)
remains off by default. It supports eligible Claude desks only. Restart a Codex desk by hand.

## Bootstrap your own assistant

This recipe is for a fresh installation. It uses a separate database and
the same ports as the quick start. If you just tried the quick start, stop
only the web host and daemon you started for that trial before continuing.
Your trial history stays in its original database. For an existing assistant,
keep its configuration and stores and use [binding readback and recovery](reference/assistant.md#binding-readback-and-recovery).

Run this from a public checkout with its Python dependencies and candidate `agent-orch` installed, tmux and a working provider CLI. In every shell used below, activate the installed environment (`source .venv/bin/activate` after quick start step 1 or `source .venv-dev/bin/activate` after [developer installation](developer_onboarding.md#1-install-prerequisites)), or use that environment's Python executable explicitly. The provider account must already be logged in and support your explicit model/effort; check the installed `agent-orch models` catalog as well as your account. The assistant's name (for example Zephyr), physical host label (`local` here), provider/model and protected task role (`assistant`) are distinct. Keep instructions, process memory, credentials, config and stores outside the checkout. [Agent setup](../AGENT_SETUP.md) covers ordinary installation; this wrapper adds the named protected backend and exact composite configuration.

1. Choose new paths for the assistant's working directory, state and credential.
   Keep your existing memory directory. The example uses the Quick start default.
   If you configured another directory, set `AGENT_ORCH_MEMORY_REPO` to its
   absolute path first. Set `PENTACLE_MEMORY_ROOT` only for a private
   [process workspace](../process/README.md) committed on `main`.

   Create a short private instructions file at `INSTRUCTIONS_FILE`. Point it
   to your host configuration, memory and active work. The bootstrap passes
   it to the new assistant unchanged. Leave existing files in place.

```sh
PRIVATE_WORKSPACE="$HOME/pentacle-private/assistant"
PRIVATE_STATE="$HOME/pentacle-private/state"
INSTRUCTIONS_FILE="$HOME/pentacle-private/instructions.md"
OPERATOR_CREDENTIAL="$HOME/pentacle-private/operator.token"
mkdir -p "$PRIVATE_WORKSPACE" "$PRIVATE_STATE"
chmod 700 "$PRIVATE_WORKSPACE" "$PRIVATE_STATE"
# Use the same private memory path as Quick start.
export AGENT_ORCH_MEMORY_REPO="${AGENT_ORCH_MEMORY_REPO:-$HOME/.config/pentacle/memory}"
bin/pentacle update --install-rules
```

2. Issue a `pentacle` operator credential using the daemon owner's registry. This registry must be the same one read by the daemon (the default registry is home-local). The command prints secret material, so redirect it into a private file and extract only `code`; never paste/log its output. Run once for a fresh credential destination, preserving any existing enrollment. Use [operator authentication](REMOTE_AUTH.md) for rotation and mobile enrollment.

```sh
umask 077
test ! -e "$OPERATOR_CREDENTIAL" && test ! -L "$OPERATOR_CREDENTIAL" || exit 1
python3 services/chat-stream-v2/tools/operator_auth_cli.py issue \
  --client-kind pentacle --label 'Own assistant Web' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["code"])' \
  > "$OPERATOR_CREDENTIAL"
chmod 600 "$OPERATOR_CREDENTIAL"
```

3. Start one owner-controlled daemon with role protection on and composite off. Use the correct provider executable, transcript root and private machines file from [orchestration setup](agent_orchestration_setup.md). Keep the machines-file host name equal to `--local-host`; `local` is only a synthetic single-host label. Record the PID, start/stop command and all store/registry paths. A foreground terminal is sufficient; no service installation is needed. This initial phase must not point at a production or existing assistant installation.

```sh
export PENTACLE_ASSISTANT_ROLE=assistant
export PENTACLE_ASSISTANT_COMPOSITE_ENABLED=0
# Leave PENTACLE_ASSISTANT_REBIND_AUTHORIZED_SPEC_IDS unset (default []).
python3 services/chat-stream-v2/main.py \
  --host 127.0.0.1 --port 7791 --local-host local \
  --db "$PRIVATE_STATE/sessions.db" \
  --notifications-db "$PRIVATE_STATE/notifications.db" \
  --assets-db "$PRIVATE_STATE/assets.db" --blob-root "$PRIVATE_STATE/blobs" \
  --spawn-cwd "$PRIVATE_WORKSPACE"
```

4. In another shell, activate the same environment and set the same paths and memory configuration as in step 1. Invoke the actual [bootstrap tool](../tools/bootstrap_assistant.py). All authority-bearing inputs are explicit; it never selects an inherited endpoint or invents an operator CLI flag. It uses the daemon's operator nonce challenge/proof, requests a top-level protected role, and inspects the ready backend's actual stream, generation and effective tuple. Optional `--account` selects an alias and verifies its actual binding, retained in the intent and receipt. It refuses a folder or service that already has an assistant and changes nothing there. `--dry-run` validates inputs and prints a plan with no network, spawn or file mutation; remove that flag to provision. The tool preserves the instructions and writes `assistant.env`, `assistant-config.json`, `assistant-receipt.json`, `assistant-client.cjs` and a durable `assistant-bootstrap-intent.json` with mode 0600. The intent records the exact request/backend before spawn so an ambiguous failure cannot create a second owner. If setup stops, follow its message and run the same command again. A try that was not ready in time is ended first. After a lost connection the command goes on with the request it saved.

   With Claude, answer its two questions first. Run `cd "$PRIVATE_WORKSPACE" && claude --dangerously-skip-permissions`, accept both with the arrow keys and Enter, and type `/exit`. The second question lets agents change files and run commands on this computer without asking before each step.

```sh
python3 tools/bootstrap_assistant.py \
  --url ws://127.0.0.1:7791 --credential-file "$OPERATOR_CREDENTIAL" \
  --physical-host local --name Zephyr --provider codex \
  --model gpt-6.2-sol --effort medium \
  --private-workspace "$PRIVATE_WORKSPACE" \
  --instructions-file "$INSTRUCTIONS_FILE" --dry-run
```

The machine-readable receipt separates `composite_stream_id` (`local:assistant`) from the returned `backend_stream_id` (`local:assistant-backend-…`), `backend_generation`, `effective_tuple` and `bootstrap_state`. A provider-native ID is not a session generation. The display name is quoted as data; do not construct shell commands from it or use it as authorization.

5. Stop only the recorded daemon PID, retaining the live backend tmux pane. Load the emitted `assistant.env` in the daemon owner's launch environment and restart the exact same daemon command with the **same stores, registry, machines file and backend**. For a managed installation, use its existing owner-authorized restart procedure and feed those variables into that service explicitly; sourcing an interactive shell does not update a service. The wrapper never restarts anything. It leaves exception recovery off; no private work-item name or title grants rebind power.

```sh
# After stopping only your recorded daemon:
. "$PRIVATE_WORKSPACE/assistant.env"
# Load shared instructions before private preferences.
export PENTACLE_ASSISTANT_GUIDELINES_FRONT_DESK_FILES=agents/assistant_baseline.md:agents/private/desk.md
export PENTACLE_ASSISTANT_GUIDELINES_ADVISOR_FILES=agents/assistant_authority_baseline.md:agents/private/advisor.md
# To opt out of automatic delivery, uncomment this line.
# export PENTACLE_ASSISTANT_GUIDELINES_ENABLED=0
# Repeat the exact daemon command above with unchanged stores/registry.
# In a separate shell, repeat the bootstrap invocation above using
# --readback in place of --dry-run. It is read-only and checks exact binding,
# backend readiness and configured composite title against the receipt.
```

Readback must show `activation: restart_binding_verified`, the exact returned stream/generation, binding `source` (`env` initially) and `revision` (0 initially). A stale pair fails closed; do not invent a new generation or edit SQLite. The immutable startup setting `PENTACLE_ASSISTANT_REBIND_AUTHORIZED_SPEC_IDS` is a JSON array, default `[]`; malformed values fail startup. An explicit opt-in requires a matching qualified spec with verified grant provenance on a live parentless seat, subject to the recovery authority described below. Naming a title/role/spec without that grant gives no privilege. The happy-path recipe leaves this setting unset.

6. Use the Web checkout built in [Quick start](../README.md#quick-start).
Follow the local host example in that checkout. Make a private copy of
`assistant-client.cjs` for the profile, adding the example’s `dashboards`
object with both absolute directory paths. Preserve the generated fields.
Use the existing `OPERATOR_CREDENTIAL` as `credential` and a separate Web login.
Set the credential’s parent directory to owner-only access when creating it.
Validate and start Web with `--config` and the absolute path to `host.json`.
The generated profile carries the same physical host, credential-file path, `features.assistantRole: assistant`, mic off and experimental Chat on so the composite can be selected. Select Zephyr's `local:assistant` row, send one typed input and see the correlated provider answer in the browser. Queue persistence or `submission_confirmed=false` alone is not a reply. Retain the input/dispatch IDs, backend generation, canonical publication receipt/event and actual effective tuple privately. Have the backend follow the daemon-authored `assistant publish` contract exactly, preserving answer text and IDs on retry.

For Web/mobile away from the daemon machine, loopback is not reachable. Use the physical host's permitted VPN/LAN address in the client endpoint and the documented authenticated listener/access setup; a phone's `localhost` is the phone. The generated client URL is the bootstrap URL; change your private client endpoint deliberately for remote access. Mobile needs its own enrolled credential and matching `assistantRole`, following [mobile setup](https://github.com/HJK6/pentacle-mobile/blob/main/AGENT_SETUP.md). Composite custom title comes from the daemon; no legacy assistant alias or client rebuild is needed to choose the typed name. Provider login, supported account tuple, physical phone/signing and microphone provisioning remain separate installation prerequisites.

The microphone source is available at [mic-server](../mic-server/README.md), but capture and `features.mic` stay off by default. The listener currently uses a fixed built-in assistant wake; changing the typed display name does not change it. Custom natural wake and mobile legacy alias migration are deferred. Do not enable voice merely to validate typed bootstrap.

## If the assistant stops answering

After a computer restart, start the service as in step 5 with the same `assistant.env` and stores.
In a second terminal on that computer, use the owner's login and the paths from step 1.
If you don't know the saved model, omit the last argument to see it. Then use the printed value in place of `provider/model/effort`.
```sh
AGENT_ORCH_TOKEN="$(cat "$OPERATOR_CREDENTIAL")" agent-orch assistant model provider/model/effort
```
You'll see “The assistant now runs” when a new agent takes over, or “already runs” if it was still there.
Your chat and open threads stay intact. Don't resend queued messages. See [recovery](reference/assistant.md#binding-readback-and-recovery) or [missing replies](reference/assistant.md#direct-replies-and-strict-publication).
