# Follow work in lanes

Use a [thread](thread-ledger.md) to discuss an idea. When you agree on work,
a lane lets you follow it across conversations. A lane groups goals for one
area of work. Open a goal to see the individual tasks and their owners.

**New to lanes?** They need a [one-time setup](#set-up-lanes) first.

## Opening a lane

1. Open **Atlas** on Web or on your phone.
2. Choose a project on the map, then a lane. A lane can also stand on its own.
3. Open a goal and select a work item. Check the latest result, who acts next
   and what they need. Use **Back** to return to the previous screen.

## Read a work item in Atlas

An item can be **In progress** with **No agent assigned**. Its goal still
counts as started, even when the item is waiting for review. **Working now**
means an agent is active. An item lists the agents working right now first.

When there’s an estimate, Atlas shows the middle value rounded to hours.
**~3h left** means about three hours of work. The finish time depends on
who is available. Finished and dropped items show no remaining hours.

The progress bar counts checks that passed or were waived with a reason.
For example, two passed checks and one waiver resolve three of four checks.
Look under **Checks left** for an open check. Tracked and parked checks
appear separately. Even a ticked check still needs a decision if it’s
tracked elsewhere. For an incomplete or unreadable list, check the
original work item before signing off.

## Start and complete work

In new visible Claude and Codex chats, Pentacle asks the agent to move
its work item to **In progress** and assign it to itself before changing
files in a code repository. Questions, planning, review and memory updates
can start without those steps. Cursor chats don’t get this reminder.

If you use the [process workspace](../process/README.md#create-a-spec),
check the entire **Acceptance Criteria** section before completing an item.
Use one list row per check. Tick each verified check. For an approved
exception, give the reason at the end of the row, for example
`(waived: the change has no phone interface)`. Keep checks out of tables.
Put examples inside a fenced code block and close the fence.

Add a **Retro** section and run `complete_work_item.py` as shown in the
process guide. For completion dates before 2026-12-31, open checks raise
a warning. From 2026-12-31 the command names the unresolved checks and
keeps the item open. Fix those rows and try again. If a check reopens
during completion, look in the item’s original folder.

To allow completion with a warning, set `PENTACLE_COMPLETION_CHECKS=off`
where you run the workspace tools. For the same behavior at checkpoints,
set it in the daemon’s environment. Remove the setting to restore the rule.
Restart the daemon after changing its environment. The checklist stays
visible and completion still requires a **Retro** section.

## Lane organization

### Set up lanes

You need an [assistant](assistant.md#bootstrap-your-own-assistant). It keeps
your work records in a private Git folder on this computer. This block adds
them to the folder that already holds its rules, normally
`~/.config/pentacle/memory`. Run it once in your Pentacle checkout. It needs
the internet, usually takes less than a minute and ends with **Ready**. If it
stops before that, fix the problem it shows and run it again. If it fails at the
very end, [finish it by hand](#if-the-last-step-fails).

```sh
LANES="${AGENT_ORCH_MEMORY_REPO:-$HOME/.config/pentacle/memory}"
if test -e "$LANES/.git" ||
   find "$LANES/work" -mindepth 1 -type d 2>/dev/null | grep -q . ||
   { test -e "$LANES/README.md" && ! cmp -s process/README.md "$LANES/README.md"; } ||
   { test -e "$LANES/MEMORY.md" && ! cmp -s process/MEMORY.md "$LANES/MEMORY.md"; }; then
  echo "This folder is already in use for your own records. Nothing was changed." >&2
else
  mkdir -p "$LANES/work" "$LANES/catalog" &&
  cp -R process/MEMORY.md process/README.md process/requirements.txt \
    process/docs process/schema process/scripts process/templates "$LANES/" &&
  cp process/work/statuses.json "$LANES/work/" &&
  printf "%s\n" .venv/ __pycache__/ > "$LANES/.gitignore" &&
  python3 -m venv "$LANES/.venv" &&
  "$LANES/.venv/bin/python" -m pip install -q -r "$LANES/requirements.txt" &&
  "$LANES/.venv/bin/python" "$LANES/scripts/generate_catalog.py" &&
  git init -q -b main "$LANES" &&
  git -C "$LANES" add -A &&
  git -C "$LANES" -c user.name=Pentacle -c user.email=pentacle@localhost commit -q -m "Start my work records" &&
  echo "Ready: $LANES"
fi
```

Then stop the daemon. In the terminal where you start it,
run these two lines, then start it with the same command and settings as before.

```sh
export AGENT_ORCH_MEMORY_REPO="${AGENT_ORCH_MEMORY_REPO:-$HOME/.config/pentacle/memory}"
export PENTACLE_MEMORY_ROOT="$AGENT_ORCH_MEMORY_REPO"
```

Both settings must name the same folder. Set them every time you start the
daemon. If it runs as a service, add both to the service’s environment.
If the block says that the folder is already in use, it changed nothing. Compare
that folder with the [process guide](../process/README.md) before you use it for lanes.

#### If the last step fails

If saving the first version in Git fails, a second run only says that the folder
is already in use. Fix the Git problem first. If the folder had no Git history
before you ran the block, then run:

```sh
LANES="${AGENT_ORCH_MEMORY_REPO:-$HOME/.config/pentacle/memory}"
git -C "$LANES" add -A &&
  git -C "$LANES" -c user.name=Pentacle -c user.email=pentacle@localhost commit -q -m "Start my work records" &&
  echo "Ready: $LANES"
```

### Create your first lane

If you have no lanes yet, ask your assistant to organize work you’ve already
agreed on. For example, “Group the help center work into one lane. Use
publishing the setup guide as its first goal.” Each new lane needs a goal.
In 3.1, the process guide’s check `validate_memory_v2.py` rejects the `lane_id`
in a goal and reports errors for its work items. Keep the `lane_id`. The service
needs it to create the lane.
Use the same lane for later work in that area.

A lane name or project name can have up to 20 characters, a goal name up
to 32. A longer new name is refused, for example with “Please choose a
shorter lane name (20 characters or fewer).” Names you already have stay
until you change them.

A new lane can stay paused at first because no agent leads its work yet. You can
already open it and its goal in Atlas. To get it going, ask your assistant to
start the first task.

A project groups related lanes. Open a different project to switch the map,
or close the current project to return to the overview. The assistant manages
the grouping. See [lane and project rules](reference/web_work_lanes.md#lane-organization)
for the commands and permissions.

<a id="the-lanes-card-in-the-new-web"></a>

## Find work that needs attention

- Start with **Working now** and **In progress**. Expand **Quiet lanes** or
  **Parked lanes** to see work outside those groups.
- Open a lane to find blocked goals. Open a goal to see **Needs you**.
  Answer an open question there or in [Questions](typed_question_cards.md#web).
- **Waiting** can mean an expected pause. Check the reason and return time
  before asking someone to resume. A parked lane keeps its history.

For how Web and Mobile group and order lanes, see
[the shared display rules](reference/web_work_lanes.md#the-lanes-card-in-the-new-web).

## Screens and lane updates

Open **Updates** on the overview for all lanes or inside one lane for just
that area. The newest changes appear first. Choose a row to open its goal,
then **Back** to return to the list. A dot marks a new update. Web and phone
share what you’ve seen.

If the view stops updating, check the connection and choose **Try again** on Web or **Retry** on the phone when
offered. A previous view can stay on screen while a fresh one loads.
The [lane reference](reference/web_work_lanes.md#screens-and-lane-updates)
covers grouping, updates and what the client keeps during a refresh.
