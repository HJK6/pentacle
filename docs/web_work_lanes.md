# Follow work in lanes

Use a [thread](thread-ledger.md) to discuss an idea. When you agree on work,
a lane lets you follow it across conversations. A lane groups goals for one
area of work. Open a goal to see the individual tasks and their owners.

## Opening a lane

1. Open **Atlas** on Web or the lanes screen on your phone.
2. Choose a project on the map, then a lane. A lane can also stand on its own.
3. Open a goal and select a work item. Check the latest result, who acts next
   and what they need. Use **Back** to return to the previous screen.

## Read a work item in Atlas

An item can be **In progress** with **No agent assigned**. Its goal still
counts as started, even when the item is waiting for review. **Working now**
means an agent is active.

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

If you have no lanes yet, ask your assistant to organize work you’ve already
agreed on. For example, “Group the help center work into one lane. Use
publishing the setup guide as its first goal.” Each new lane needs a goal.
Use the same lane for later work in that area.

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

If the view stops updating, check the connection and choose **Retry** when
offered. A previous view can stay on screen while a fresh one loads.
The [lane reference](reference/web_work_lanes.md#screens-and-lane-updates)
covers grouping, updates and what the client keeps during a refresh.
