# Use your assistant

Talk to **Zephyr**, the built-in assistant, in one chat. Ask a quick question,
bring up a new idea or check on work in a [lane](web_work_lanes.md).
When a decision needs your input, look in [Questions](typed_question_cards.md).

In this guide, the **desk** is your assistant at work, a **lead** is the agent
that runs a thread, a **planner** is the agent that takes up a new idea and a
**seat** is one running agent. **Home** is your main chat. You need the words
composite, backend and generation only to compare values when a setup check fails.

- **Already chatting with your assistant?** [Check automatic threads](#3-check-automatic-threads).
- **First installation?** Complete [Quick start](../README.md#quick-start) through step 1, then [connect the assistant](#bootstrap-your-own-assistant).
- **Prefer to choose an agent yourself?** [Start a thread manually](thread-ledger.md#start-one-yourself). You can skip assistant setup.

## Supplying assistant guidelines

The service provides subject rules with `pending-replies` even when file
guidelines are off.
Use steps 1 and 4 to supply and verify additional guidelines. The owner can
check routing and the planner in steps 2 and 3. Provider access and limits
still apply. Leave the primary assistant’s [strict publication](reference/assistant.md#direct-replies-and-strict-publication) on.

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

To see whether you have an advisor, run `agent-orch assistant authority`.
Turning the advisor off starts held work and delivers held messages at once.
First ask your assistant what is still waiting. Then ask it to run
`agent-orch assistant authority --disable`.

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

These settings have the following defaults.

- `thread.first_reply_enforcement`: `on`
- `thread.delivery.lead.mode`: `on`
- `thread.lead.publish.mode`: `reply`
- `thread.home.route.mode`, automatic handover: `on`
- `assistant.home.protection`: `off` until Home is enrolled

Saved choices take precedence. An unreadable value counts as `off`.

Automatic handover is on by default for new installations.
Your first registered app protects the main chat (Home). On an
[upgrade from 3.0.0](../UPGRADE.md#from-300-to-310), handover turns on
only if Home is already protected and you haven’t saved a routing choice.
A saved `off` stays off.

With handover on, your assistant can send a message to one or two threads.
Each lead sees the whole message and answers its part. Send separate
messages if the leads shouldn’t see the same details. Quick questions
stay in the main chat. You can always
[start a thread yourself](thread-ledger.md#start-one-yourself).

With routing off, your assistant answers in the main chat. In `observe`,
it records which threads a message concerns. Replying to a specific
line can still send your reply to its thread in that mode.

Check the current settings in the operator shell.

```sh
agent-orch thread-ledger setting get thread.first_reply_enforcement
agent-orch thread-ledger setting get thread.delivery.lead.mode
agent-orch thread-ledger setting get thread.lead.publish.mode
agent-orch thread-ledger setting get thread.home.route.mode
```

If routing is already `on`, skip the next command. To switch it on
from `off` or `observe`, request the change in the main chat. Replace
`MESSAGE_ID` with the ID of that request. Ask your assistant for the ID.

```sh
agent-orch thread-ledger setting set thread.home.route.mode on --ruling-message-id MESSAGE_ID
```

Check `agent-orch thread-ledger setting get assistant.home.protection`.
If it reads `off`, enroll Home from the daemon checkout with your
registered Web credential. Use the same daemon address as in setup.

```sh
python3 tools/enroll_home.py --url "${AGENT_ORCH_WS_URL:-ws://127.0.0.1:7791}" --credential-file "$OPERATOR_CREDENTIAL"
```

If enrollment asks for a [history review](reference/thread-ledger.md#protected-assistant-home),
review the existing conversations before choosing a Home thread.
Enrollment respects saved settings. If it refuses a saved choice,
review the settings before trying again.

Check the [planner choice](reference/thread-ledger.md#start-a-new-idea-with-a-planner)
for threads that your assistant or the service opens. It is separate from
your assistant’s own model. Setup leaves this setting alone. Upgrades keep
saved choices. If you set up your assistant with 3.1.0, setup saved your
assistant’s model for these threads. It stays until you choose another
with the commands below.

**New thread** doesn’t use this choice. On Web, pick the provider and model
yourself. The phone preselects its own default. You can change it before you
start the thread.

Without a saved choice, the general default prefers Claude when both supported
launchers are available. With handover on, the service prefers the primary
assistant’s provider for threads it opens from Home. Claude then uses
`claude-fable-5-2` and Codex uses `gpt-6.3-astra`, both at `high`.
Check that the provider is signed in.

```sh
agent-orch thread-ledger setting get thread.new_idea.planner
```

Without a saved choice, this command shows the general default. It can show
Claude even when your assistant runs on Codex. Threads your assistant opens
from Home still use your assistant’s provider. To be sure, save your choice.

To change the planner, run the command for your provider.
It saves your choice for future automatic threads.

**Claude**

```sh
agent-orch thread-ledger setting set thread.new_idea.planner claude/claude-fable-5-2/high
```

**Codex**

```sh
agent-orch thread-ledger setting set thread.new_idea.planner codex/gpt-6.3-astra/high
```

You can substitute another supported provider, model and effort.
Include a fourth field only if you use a named account.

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
the main chat. With handover on, [try a new idea](thread-ledger.md#let-the-assistant-start-one)
and check that the planner’s reply points back to your message.

**If a Codex thread won’t open**, check the launcher. Use the installed
Codex program directly. If a wrapper replaces itself with a different
program, Pentacle may be unable to verify which agent started.

Pentacle recognizes setup instructions marked by Codex 0.177.3. If Codex leaves them
unmarked, a global `AGENTS.md` and no project `AGENTS.md` can keep a new
thread from opening. Check **Threads** before trying again.

### Turn it off

Reopen the operator shell as in step 2 and settle any outstanding replies.
To stop automatic handover, run **only the first command** below.
To turn off all four modes, run the commands in order. If Home discussions
are enforced, disable them before disabling first-reply enforcement.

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
  A job you scheduled with its item keeps running when that item is parked or
  finished. Pause or remove the job to end it. While the item's lane is parked or
  closed, the job waits.
- The [close check](reference/thread-ledger.md#the-desks-review-and-the-close-check)
  is on by default while the service counts your messages. A saved `off`
  stays off. [Rolling review](reference/thread-ledger.md#rolling-review-cutover)
  starts automatically when the desk is bound and the other requirements
  are met, unless you saved a different choice.
- Your assistant [closes a thread](thread-ledger.md#finish-a-discussion)
  when you ask, or after a quiet hour when the conversation is over. On its
  own, it waits until the last answer is at least an hour old. It sends
  further progress to the main chat.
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

[Sending a video yourself](chat_protocol.md#sending-from-the-operator) is off by default.
Once enabled, it works only from the iPhone app. Web can’t attach videos.
[Videos your agents show in a chat](../services/chat-stream-v2/README.md#videos-in-chat)
need a bound desk, `ffmpeg` and `ffprobe` by default. Size and free space limits still apply.

[Automatic desk recovery](reference/assistant.md#automatic-restore-of-the-bound-seat)
remains off by default. It supports eligible Claude desks only and not the
assistant from the setup below. See [If the assistant stops answering](#if-the-assistant-stops-answering).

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

   The assistant reads a short private instructions file. One line is enough
   to start, such as the example below. Later you can add where your projects
   are and what you’re working on. The setup passes the file on unchanged.
   Leave existing files in place.

```sh
PRIVATE_WORKSPACE="$HOME/pentacle-private/assistant"
PRIVATE_STATE="$HOME/pentacle-private/state"
INSTRUCTIONS_FILE="$HOME/pentacle-private/instructions.md"
OPERATOR_CREDENTIAL="$HOME/pentacle-private/operator.token"
mkdir -p "$PRIVATE_WORKSPACE" "$PRIVATE_STATE"
chmod 700 "$HOME/pentacle-private" "$PRIVATE_WORKSPACE" "$PRIVATE_STATE"
# Put your own line here. An existing file stays as it is.
test -e "$INSTRUCTIONS_FILE" || echo "I am Alex. Keep answers short." > "$INSTRUCTIONS_FILE"
# Use the same private memory path as Quick start.
export AGENT_ORCH_MEMORY_REPO="${AGENT_ORCH_MEMORY_REPO:-$HOME/.config/pentacle/memory}"
bin/pentacle update --install-rules
```

   **Using Claude?** Answer its two safety questions once before you go on.
   Run this in the same shell. Skip it if you only use Codex.

```sh
(cd "$PRIVATE_WORKSPACE" && claude --dangerously-skip-permissions)
```

   Use the arrow keys to choose **Yes, I trust this folder**, then
   **Yes, I accept**, and type `/exit`. **No, exit** is selected at first, so
   don’t just press Enter. Claude asks about trust once for each new folder.

   Pentacle starts its agents without permission questions, so they can change
   files and run commands on this computer without asking you. If the
   questions are still open, the setup in step 4 stops and shows you the command.

   **Want to use lanes?** [Set them up](web_work_lanes.md#set-up-lanes) now.
   Run both blocks there in this shell before you start the daemon in step 3.
   That saves you a restart later.

2. Issue a `pentacle` operator credential using the daemon owner's registry. This registry must be the same one read by the daemon (the default registry is home-local). The command prints secret material, so redirect it into a private file and extract only `code`; never paste/log its output. Run once for a fresh credential destination, preserving any existing enrollment. Use [operator authentication](REMOTE_AUTH.md) for rotation and mobile enrollment.

```sh
umask 077
if test -e "$OPERATOR_CREDENTIAL" || test -L "$OPERATOR_CREDENTIAL"; then
  echo "This credential file already exists. Nothing was changed." >&2
else
  python3 services/chat-stream-v2/tools/operator_auth_cli.py issue \
    --client-kind pentacle --label 'Own assistant Web' \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["code"])' \
    > "$OPERATOR_CREDENTIAL" && chmod 600 "$OPERATOR_CREDENTIAL"
fi
```

3. Start the service in this shell with the two settings below. The first protects any agent that has the role `assistant`. The second keeps the assistant's chat off until step 5. If you set a provider program, a transcript folder or a machines file in [orchestration setup](agent_orchestration_setup.md), use the same ones here, and keep the computer's name in the machines file equal to `--local-host`. `local` is only a label for a single computer. Leave this terminal open: the service runs in it until you press Ctrl-C. Keep the whole command, because step 5 repeats it. You do not need to install a system service. Use only the new folders from step 1, never the files of an existing assistant.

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

4. In another shell, activate the same environment and set the same paths and memory configuration as in step 1. Run the [setup tool](../tools/bootstrap_assistant.py). It uses only the address, credential file and folders that you name on the command line. It signs in with your credential, starts one new agent as your assistant, waits until it is ready and checks that it runs the model you asked for. To use a named account, add `--account NAME`; setup checks that the agent really runs on it. It refuses a folder or service that already has an assistant and changes nothing there. `--dry-run` validates inputs and prints a plan with no network, spawn or file mutation; remove that flag to provision. The tool leaves your instructions file as it is and writes five files into the private folder, readable only by you: `assistant.env`, `assistant-config.json`, `assistant-receipt.json`, `assistant-client.cjs` and `assistant-bootstrap-intent.json`. The last one is a note of the request, written before the agent starts, so that a second run goes on with the same agent and never starts a second one. If setup stops, follow its message and run the same command again. Setup waits 90 seconds for the new agent. On a slow computer add `--timeout 170`. A try that was not ready in time is ended first. After a lost connection the command goes on with the request it saved.

   With Claude, answer its two questions first, as in step 1.

```sh
python3 tools/bootstrap_assistant.py \
  --url ws://127.0.0.1:7791 --credential-file "$OPERATOR_CREDENTIAL" \
  --physical-host local --name Zephyr --provider codex \
  --private-workspace "$PRIVATE_WORKSPACE" \
  --instructions-file "$INSTRUCTIONS_FILE" --dry-run
```

With Claude, use `--provider claude`. A Claude assistant runs
`claude-opus-5-6` with high effort and a Codex assistant runs `gpt-6.3-astra`
with medium effort. The command shows the choice before it starts. To choose
another model, add both `--model` and `--effort`, for example
`--model claude-sonnet-5-6 --effort medium`. Gemini always needs both.
`agent-orch models` prints all names as JSON. You can also [change it later](#change-the-model-later). If you chose a
port other than 7791, change `--url` and [tell the agents too](../README.md#quick-start).

The command prints a receipt as JSON and saves it as `assistant-receipt.json`. In it `composite_stream_id` (`local:assistant`) is the chat you will see, and `backend_stream_id` (`local:assistant-backend-…`) is the agent that answers in it. `backend_generation` identifies this run of that agent, `effective_tuple` is the provider, model and effort it really runs, and `bootstrap_state` is `ready`. You need these values only if a later check fails. Do not build shell commands from the assistant's name.

5. Stop the service from step 3 with Ctrl-C in its terminal. Do not close the new agent's tmux session. In the same terminal load `assistant.env`, which setup wrote, and start the service again with exactly the command from step 3: the same database files, folders and machines file. If your service is installed as a system service, put the variables from `assistant.env` into that service's own environment and restart it there; loading them in a terminal does not reach a service. Setup never restarts the service for you.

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

The check prints JSON. It passed if you see `"activation": "restart_binding_verified"`. On a new setup `binding.source` is `env` and `binding.revision` is 0. If it prints `restart readback failed exact binding/readiness/title verification`, the running agent and the values in `assistant.env` no longer match. Do not edit the values or the database by hand; follow [binding readback and recovery](reference/assistant.md#binding-readback-and-recovery). Leave `PENTACLE_ASSISTANT_REBIND_AUTHORIZED_SPEC_IDS` unset. It is a JSON list (default `[]`) used only for that recovery, and a malformed value stops the service at start.

6. Use the Web checkout built in [Quick start](../README.md#quick-start).
Follow the local host example in that checkout. Make a private copy of
`assistant-client.cjs` for the profile, adding the example’s `dashboards`
object with both absolute directory paths. Preserve the generated fields.
Use the existing `OPERATOR_CREDENTIAL` as `credential` and a separate Web login.
The sign-in page calls that login **Access token**. Keep the credential’s parent
directory owner-only, as in step 1. Otherwise Web stops with
`[desktop] configuration invalid`.
Validate and start Web with `--config` and the absolute path to `host.json`.
The generated file already names the same computer and credential file. It sets `features.assistantRole` to `assistant` and `features.mic` to `false`. It also writes `features.chatUi`, which Web ignores. In Web, open the chat named Zephyr, send one message and wait for the answer in the browser. A message that only shows as sent is not yet an answer. Retain the input/dispatch IDs, backend generation, canonical publication receipt/event and actual effective tuple privately. Have the backend follow the daemon-authored `assistant publish` contract exactly, preserving answer text and IDs on retry.

For Web/mobile away from the daemon machine, loopback is not reachable. Use the physical host's permitted VPN/LAN address in the client endpoint and the documented authenticated listener/access setup; a phone's `localhost` is the phone. The generated client URL is the bootstrap URL; change your private client endpoint deliberately for remote access. Mobile needs its own enrolled credential and matching `assistantRole`, following [mobile setup](https://github.com/HJK6/pentacle-mobile/blob/main/AGENT_SETUP.md). Composite custom title comes from the daemon; no legacy assistant alias or client rebuild is needed to choose the typed name. Provider login, supported account tuple, physical phone/signing and microphone provisioning remain separate installation prerequisites.

The microphone source is available at [mic-server](../mic-server/README.md), but capture and `features.mic` stay off by default. The listener currently uses a fixed built-in assistant wake; changing the typed display name does not change it. Custom natural wake and mobile legacy alias migration are deferred. Do not enable voice merely to validate typed bootstrap.

**Before you try a new idea**, check the
[model for threads your assistant opens](#3-check-automatic-threads).

## Change the model later

Ask your assistant in the chat to use another model. Or run this in the
[operator shell](#2-check-your-installation). The first command shows the
present model. The second changes it. Replace the example with your choice, such
as `codex/gpt-6.3-astra/medium`. That provider must be installed and signed in on
the service’s computer. `agent-orch models` prints all names as JSON.

```sh
agent-orch assistant model
agent-orch assistant model claude/claude-sonnet-5-6/medium
```

A new agent takes over the same chat with your saved instructions and the
latest messages. This starts when the assistant has finished its current answer.
Messages without a final answer move to the new agent in the order you sent
them, including those you send during the change. You need no restart and no new
setup. The choice stays after restarts and updates.

Only you as the owner or the assistant itself can start the change. The
assistant must be running. After a computer restart, see
[If the assistant stops answering](#if-the-assistant-stops-answering). If its current answer takes longer than ten minutes,
the command asks you to try again later and changes nothing.

If the new agent can’t start, the present one stays and the command says why. If
your assistant made the change itself, it may not tell you. Ask it again or run
the first command to see which model it uses.

If the assistant is doing something of its own at that moment, for example after
a timer, the change can cut that off. Don’t close the old agent by hand. Its
open messages would then show as failed instead of moving.

Changing the assistant’s model doesn’t change your
[saved planner choice](#3-check-automatic-threads).

## If the assistant stops answering

After a computer restart, start the service as in step 5 with the same `assistant.env` and stores.
In a second terminal on that computer, use the owner's login and the paths from step 1.
If you don't know the saved model, omit the last argument to see it. Then use the printed value in place of `provider/model/effort`.
```sh
AGENT_ORCH_TOKEN="$(cat "$OPERATOR_CREDENTIAL")" agent-orch assistant model provider/model/effort
```
You'll see “The assistant now runs” when a new agent takes over, or “already runs” if it was still there.
Your chat and open threads stay intact. Don't resend queued messages. See [recovery](reference/assistant.md#binding-readback-and-recovery) or [missing replies](reference/assistant.md#direct-replies-and-strict-publication).
If it still says the assistant is not running, restart the computer once more and repeat.
If that doesn’t help, follow the [checks after a computer restart](reference/assistant.md#after-a-computer-restart).
