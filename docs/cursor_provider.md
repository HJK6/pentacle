# Cursor CLI

Cursor is off by default. Setting the local Cursor launcher, `cursor_agent_bin`
in step 3, enables **Cursor** in **New chat** on Web and on phones that support it. Cursor runs locally with
the account signed in on the daemon machine. New thread supports only Claude
and Codex. Use the Cursor command line to sign in.

## Set up on another machine

1. Install the Cursor command line on the machine running your Pentacle
   daemon. Run `agent login` if needed. Check that `agent status --format json`
   shows `"isAuthenticated": true`. Keep sign-in links, cookies and tokens
   private. A free plan may limit which models or turns are available.
2. Copy the **whole** installed release folder to
   `~/.local/share/pentacle/cursor/releases/<release>/`. Record a digest of
   the copy. Run the copied `cursor-agent --version` using its full path.
3. Back up your machine configuration. The daemon uses the first source set
   in its environment, starting with `PENTACLE_MACHINES_JSON`, then the file
   named by `PENTACLE_MACHINES_FILE`, then
   `~/.config/pentacle-stream/machines.json`. Add the two Cursor fields to
   the local entry without changing other fields or machines. If you have
   no file or override, create the last file with a single entry like this.

   ```json
   {"machines": [{
     "name": "laptop",
     "cursor_agent_bin": "/absolute/path/to/home/.local/share/pentacle/cursor/releases/2026.10.22-27dcf5f/cursor-agent",
     "cursor_version": "2026.10.22-27dcf5f"
   }]}
   ```

   Replace `laptop` with the daemon’s `--local-host` (by default the hostname
   before the first dot). The entry must have no `ssh_target`. Use your own
   absolute launcher path and the exact version from step 2.
4. Restart your daemon after current chats are idle. Reopen **New chat**
   on Web or a compatible phone. Choose **Cursor** and the default model,
   shown as **Cursor Auto**. If Cursor is missing, check the local
   name and configuration source. An empty `available_models.cursor` list in
   `services/_shared/spawn_defaults.local.json` also hides it. Remove only
   that restriction if you want the picker to offer Cursor.
5. Start a chat. Check for a plan notice (possibly `unknown`), then send a
   short message if your allowance permits. A reply verifies the setup.
   See [Admission](#admission) for start errors. You can also start from
   the command line.

   ```sh
   agent-orch spawn --provider cursor --model auto --effort default
   ```

## Switch off

Let pending work finish and close Cursor chats. Remove the two Cursor
fields from the local entry, or restore your backup. Remove any
`--cursor-agent-bin` override, restart your daemon and reopen **New chat**.
Verify Cursor is absent on Web and phone. You can leave the installed
release and sign-in in place. Hiding Cursor through the model list alone
keeps explicit command-line starts available.

## Release pin

Pentacle supports release `2026.10.22-27dcf5f` by default; another pinned
release is named by `cursor_version`. The daemon also accepts
`--cursor-agent-bin`, `--cursor-version` and `--cursor-repl` overrides, and
`cursor_repl` defaults to the shipped `cursor_repl.py`. All admission probes and
every turn use the same resolved launcher. The installer updater writes to its
own tree and does not select the copied release; turns also pass Cursor's
auto-update off switch. Admission refuses a different `--version`. Upgrade by
copying and verifying a new complete tree, updating both values and restarting;
roll back by restoring the previous values and restarting. Do not patch vendor
code in a release pin.

## Models

The shipped catalog offers `auto` only, with effort `default`. A machine may
list more Cursor model ids in `spawn_defaults.local.json` under `models`, each
with effort `default`. A local list replaces the shipped Cursor map, so it must
repeat `auto`:

```json
{"schema_version": 1, "models": {"cursor": {
  "auto": {"aliases": ["auto", "cursor-auto"], "efforts": ["default"]},
  "<model id>": {"aliases": ["<model id>"], "efforts": ["default"]}}}}
```

The launch passes the resolved model to every turn: an explicit request, else
the host's or profile's default, else `auto`. The model is recorded in the
launch binding. An unknown model returns `spawn_model_unsupported`; another
effort returns `spawn_effort_unsupported`.

## Admission

Admission runs off the daemon event loop under one 25-second deadline. Each
step gets what remains, capped at its own bound: `--version` (15 s),
`status --format json` (15 s), `create-chat` in a pseudo-terminal (20 s), and
last the plan read `about --format json` (4 s). A required step that runs out
refuses with its code below. The plan read gets only the time left, makes no
model request and never refuses. No model request is made during admission.

Every refusal frame carries the code in `error_code` and the sentence in
`error`. Web treats these codes as definite refusals: the form stays editable
and the next start is a fresh attempt, even with a changed selection.

| Code | Sentence |
|---|---|
| `cursor_not_authenticated` | Cursor is signed out on this machine. Sign in with the Cursor command line, then start again. |
| `provider_executable_missing` | Set cursor_agent_bin to the full path of the pinned Cursor launcher on this machine. (Other providers keep their existing text.) |
| `cursor_version_mismatch` | The Cursor release on this machine is not the one Pentacle is set to use. |
| `cursor_status_unreadable` | Cursor did not answer the sign-in check. Try again in a minute. |
| `cursor_chat_create_failed` | Cursor could not create a chat. Try again in a minute. |
| `cursor_cwd_invalid` | Cursor cannot use that folder. |
| `cursor_remote_unsupported` | Cursor chats can only start on the machine that runs Pentacle. |
| `cursor_named_accounts_unsupported` | Cursor uses the one account signed in on this machine. |

Immediate starts, a peer's machine profile and scheduled starts all use this
table.

## Plan notice

At each seat start, including a resume, the chat shows exactly one notice from
the plan read: `Cursor plan: <plan>. Cursor does not report how much allowance
is left.` The plan is Cursor's `subscriptionTier` when it is 1 to 40 letters,
digits or spaces; otherwise, or when the read fails or times out, it reads
`unknown`. The REPL writes the notice into the seat transcript, so a daemon
restart replays it without showing it twice.

## What the chat shows

Five lines always show, on Web and phone and whatever is set for system rows:
the plan notice, `Cursor turn failed` or the refusal below, `Cursor turn
interrupted`, `Cursor chat identity mismatch` and `Cursor seat exited`.

The phone shows turn times when **Show turn duration** is on. Web shows a turn
time such as `Worked for 13s`. When Cursor gives no duration, Web shows no line
for the end of the turn.

A turn ends with its answer and a turn time (`Worked for 13s`, or `Turn
finished` when Cursor gives no duration), or with one of the last four lines. An
answer that only repeats the last text is not shown twice; the turn time alone
then ends the turn. Each end settles the messages the turn took up, so the chat
can be closed. The answer alone settles nothing: Cursor writes its result and
usage after it, and a chat closed in between would lose them. A queued message,
or one still being answered, keeps the chat open. A message sent after an
identity mismatch is refused and keeps nothing open.

The REPL stores each message once, when its turn starts and before any output
of that turn. Cursor's own echo of the message can be missing, late, empty or
another text, so it is never stored. A message still queued when the seat exits
or meets a foreign chat is stored then, before that notice.

Every message has the time at which the REPL stored it. An older transcript
without these times shows none. Replaying an older transcript never inserts
turn summaries. Inserting one after a newer question could make that question
look answered.

### Upgrading an existing installation

Before switching versions, list the open Cursor seats and their pending
messages. Defer the Cursor upgrade while any seat of the previous version is
open. A running pane keeps its original REPL across a service restart: its
records carry no times and its finished turns get no turn time. The service
then holds no proof that such a seat's message was answered, so an agent's
close of it stays refused, also when its last turn did finish. The answer's
text is never taken as that proof.

To drain an idle seat of the previous version:

1. In the seat's transcript, `<folder>/.cursor/sessions/<session>.jsonl`, find
   for each operator message its `user` line and, after it, the `result` line
   of the same turn or its `turn_failed` or `interrupted` record. Note the
   message, both line numbers and the outcome.
2. A message without such a line after it, a running turn, or a question
   after the last result means the seat is not idle. Leave it open and defer
   the upgrade.
3. When every message has its outcome, the operator ends the seat: with
   `/exit` in the chat, or by closing the chat on Web or phone. The REPL's
   exit record ends the seat's turns, and the operator's own close is not
   held back. An agent does not force the close.

Resume a closed chat after the switch to use the new writer. Check that its
stream and chat are unchanged, its transcript is new, and its previous messages
still show above the new ones. Token totals start again with the new session. Follow the same drain before rolling back.
Leave stored history untouched.

## Terminal and submission contract

The pane runs the shipped Python REPL, preserving the standard seat identity and
`agent-orch` environment. A bracketed paste plus Enter is one message, including
embedded newlines. Plain typed lines submit on Enter. Empty messages are ignored.
Each admitted message immediately receives exactly one numbered receipt:

```text
» #1 Read README.md
▶ #1
│ provider output
─ #1 done 1200 ms
›
```

While a turn runs, the last line reads `Working (12s)`, followed by `› ` and the
draft if there is one. It is renewed in place every second and goes when the
turn ends. The daemon reads it as work, as it does for Codex. A draft of more
than seven lines pushes it out of the lines the daemon reads; the seat then looks
idle until the draft is sent or the turn ends.

Input received while busy is queued and receives its receipt immediately.
`▶ #n` marks a queued turn starting; it is never a new admission. Submission
proof requires a receipt number greater than the pre-paste high-water mark and
a matching key: the trimmed message's first nonempty line, whitespace normalized,
limited to 120 characters, with trailing display whitespace removed. Provider
output and drafts are framed separately so they cannot forge admission receipts.

Stop on Web and phone (`send.interrupt`) sends Ctrl-C to a Cursor seat; other
providers still get Escape, which the Cursor REPL would read as the start of a
paste. The provider comes from the live session registry, or from the stored
row while boot adoption is still rebuilding the registry. Ctrl-C ends the
running child's process group (TERM, then KILL after five seconds), records one
interruption notice, and continues queued turns in order. Ctrl-C at idle keeps
the seat open. An urgent message arrives whole but does not interrupt a running
Cursor turn: it waits in the queue like any other, so press Stop first when it
cannot wait. `/exit` and EOF stop the child and close the REPL; other
slash-prefixed text is an ordinary prompt. Each turn has a 20-minute bound. The
fixed turn command includes `--trust --force --workspace`, the chat's
`--resume`, stream JSON, partial output, the launch model, and disabled
auto-update. An option terminator (`--`) keeps every prompt, including leading
hyphens, as data. The native Cursor TUI is separate; open
`agent --resume=<chat_id>` outside the seat if needed.

## Turn refusals

A turn that Cursor refuses for plan or allowance (its `ActionRequiredError`
class) shows exactly one notice: `Cursor refused this turn. The plan does not
cover it or its allowance is used up.` The class is matched across split reads
of Cursor's error output, and an accompanying error `result` record adds no
second notice. Any other failed turn, also one that ends without a `result`,
shows `Cursor turn failed`. Cursor's own
error text is never copied: Cursor's error output is never stored, and the
transcript keeps only the structural fields of a failed `result` (type,
subtype, `is_error`, durations and token counts). The next turn works.

## Resume

```sh
agent-orch spawn --provider cursor --resume <session id> --top-level
```

`<session id>` is the seat's current native session id as `agent-orch inspect`
shows it. Resume reopens the closed seat on its original stream and the same
Cursor chat; the stored launch binding supplies the chat id and folder, and no
new chat is created. The reopened seat gets a new session id and transcript,
which replace the stored ones, so an older id of the same stream is no longer
accepted. Resume needs a seat the daemon still keeps, and the chat shows the
earlier messages that are still in its live history. Token totals start again,
as for other providers. The model is `--model` when given, else the stored one,
else `auto`.
Admission checks run as for a fresh start. The spawn key includes the resume
id, so two different resumes never share a key and a retry of the same one
returns the same seat while it is open. At most one live pane runs a given chat.
Resume refusals, on the command line:

| Code | Sentence |
|---|---|
| `cursor_resume_not_found` | No closed Cursor chat with that id is known here. (Unknown id, older id, or a missing or unreadable stored binding.) |
| `cursor_resume_still_open` | That Cursor chat is still open. Close it before resuming. |
| `cursor_resume_cwd_mismatch` | A resumed Cursor chat keeps its original folder. Leave the folder option out. |

## Identity and ingest

Admission creates a native chat UUID before launching the pane (a resume reuses
the stored one). A different Pentacle session UUID names the transcript. The
launch records both identities, the canonical seat folder, the model, the
Python executable, the shipped REPL script and the exact transcript path. The
REPL exclusively creates `<seat cwd>/.cursor/sessions/<session UUID>.jsonl`,
mode 0600, writes its identity header and the plan record first, and fsyncs
every appended JSON line. It never rewrites a file. Every record after the header
carries `pentacle_at`, the UTC time it was stored. The REPL records each message
itself, once, when its turn starts, and stores no `user` record that Cursor
sends; an identity mismatch and the seat's exit record the messages still
queued, before their notice.
Ingest requires the recorded Python/REPL pair at the pane PID, the expected
header session/chat UUIDs, and the exact launch-bound regular file owned by the
daemon user with mode 0600 and no symlink component below the seat folder.

Every turn resumes the bound chat. An unexpected `system/init.session_id`
produces one identity-mismatch notice, stops the child, and refuses further
prompts; close the seat rather than rebinding its chat.

The normalizer emits user text, each assistant model flush, the final assistant
segment unless it repeats the last flush, tool
calls/results (linked by call id), one `turn-summary` for a successful `result`
stamped by the REPL, and bounded notices. Token deltas render in the pane.
Thinking records remain transcript-only. Event identities use the session UUID and absolute source line
number, so a daemon restart replays without duplicate events, usage or notices,
and the seat stays live under the same identity. Usage is described in
[per-stream token accounting](usage_accounting.md).

## Verification

`services/chat-stream-v2/tests/fixtures/cursor_stub_agent.py` is the one fake
Cursor command line used by the tests and the phone proof. It answers
`--version`, `status`, `about` and `create-chat` (a new id each time) and replays
the recorded `cursor_auto.ndjson` and `cursor_tool.ndjson` streams with the chat
id and prompt substituted. A prompt marker picks the turn: `[stub:tool]`,
`[stub:slow]`, `[stub:plan]`, `[stub:plan-result]`, `[stub:error]`,
`[stub:no-result]`, `[stub:silent]`, `[stub:mismatch]`; any other prompt gets
`OK <last word>`. Its state file and call log are in `$CURSOR_STUB_DIR`, else `<invoked path>.d`. Copy the stub to its
own folder, because admission resolves symlinks, and copy `cursor_auto.ndjson`
and `cursor_tool.ndjson` beside it; or leave them in `tests/fixtures/` and name
that folder in `state.json` as `{"fixtures": "<absolute path>"}`, as the
journey tests do. Without the recordings admission works but the first turn
fails. Point a dev daemon at the copy with `--cursor-agent-bin` and
`--cursor-version`.

`tests/test_cursor_provider.py` and `tests/test_cursor_provider_service.py` cover
framing, receipts, interrupts, admission, refusals, plan and usage.
`tests/test_cursor_daemon_journey.py` runs a real dev daemon, real tmux and the
stub: turns, tool use, Stop with a queued message, both refusal shapes, usage
through `agent-orch inspect`, a daemon restart, and resume through
`agent-orch`. No model requests are needed for these tests.

Live acceptance on a free plan is a few tiny prompts: start (no prompt), one
reply, a restart, close and resume with one prompt, and one phone start. Stop
on the first plan or allowance refusal.
