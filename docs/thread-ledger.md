# Follow an idea in Threads

A thread keeps one conversation together. Open **Threads** to find it again,
read the replies and pick up where you left off.

## Let the assistant start one

Automatic handover is on by default for new installations.
[Check your settings](assistant.md#3-check-automatic-threads) before trying it.
You can also choose **New thread** yourself.

With handover on, your assistant can use an existing thread or start a
new one. If a message belongs in two threads, both leads see the whole
message. Each answers its part. Look for their replies under your original
message in the main chat.

A new thread opens together with its lead agent. If you have open
[lanes](web_work_lanes.md), your assistant also picks the one that fits.
If none fits, the thread stays outside your lanes.
To choose the agent or model, name an available one in your message.

The lead answers and posts its progress in the thread. Your assistant adds
no notes of its own there and doesn’t repeat the progress in the main chat.
It steps in if the lead stops. Lane updates still appear in the thread.

A new thread gets its agent from the [planner choice](assistant.md#3-check-automatic-threads).
This agent, the planner, leads the new thread. Check that its provider is signed in.

1. Ask the assistant, “Open a thread to discuss how to organize my screenshots so I can find the right one later.”
2. Look for the planner’s reply under your message in the main chat. Open **Threads** and select the new title to see the discussion.
3. Reply in that thread. Check that the planner answers. Reload and open the same title to check that the conversation is still there.

Try “How many minutes are in two hours?” in the assistant chat.
A quick question should get a direct answer without starting another thread.
An existing discussion can also continue under its current title.

## Start one yourself

You can do this without an assistant. Sign in as the owner. On [local Web](https://github.com/HJK6/pentacle-web#local-threads),
Threads is available in every signed-in browser without a pairing command.
For another device, follow the [Web setup](https://github.com/HJK6/pentacle-web#threads-on-another-device).

1. Open **Threads** and choose **New thread**. On the phone, tap **+**.
2. Choose a provider and model you can use. Select **Start thread** on Web or **Start agent** on the phone.
3. Send your first message. Wait for the agent’s reply, then return to the open thread to continue.

## Save the objective and checks

Give the lead a goal and a way to check it. For example, “Fix the booking
page so I can reserve a time and see a confirmation.” After the reply, open
**Status**. If the objective is missing, ask the lead to save it. A chat
reply alone leaves these fields empty.

**For the lead.** Run `agent-orch thread-ledger thread status THREAD_ID --json`.
Find the request in `agent-orch thread-ledger timeline --thread THREAD_ID --full --json`.
Put the objective and any open checks in `changes.json`. `agent-orch thread-ledger thread update --help`
shows the complete form, and the [reference](reference/thread-ledger.md#thread-status-and-event-history)
explains every field.
For each source, copy only `subject_kind`, `subject_stream` and `subject_id`
from the matching message. Save the first batch with
`agent-orch thread-ledger thread update THREAD_ID --key initial --json < changes.json`.
Run the status command again to verify the save. Record later decisions
and changes to checks with a new key for each batch.

Since 3.1.0, reminders after a reply are on by default. Upgrading from 3.0.0
turns them on if you never set `thread.status.enforcement.enabled`.
A saved `off` stays off. Reminders start with new messages. Ask the lead
to fill in older threads.

Check the setting with
`agent-orch thread-ledger setting get thread.status.enforcement.enabled`.
Closure notices use `thread.close.notice`, also `on` by default. If turning
reminders off is refused with `thread_close_check_disable_first`, set
`thread.close.check` to `off` first.

## Change the agent

Open **Thread options** and choose **Change agent**. In **Swap model**, pick
a provider and model. You can add a request for the new agent under
**Optional prompt**. The current agent keeps the thread until the new one
has confirmed. Your request then appears once in the conversation, and
replies still owed pass to the new agent. Earlier answers stay complete.

## Finish a discussion

Ask the agent to close the thread when you’re done. You can also ask it
to close its own chat after saving its final answer. To close the thread
yourself, open **Thread options** (the three dots on Web), choose **Delete**
and confirm. This works on Web and on the phone. It archives the thread and
keeps its history. An agent with
other work stays open.

With an assistant, an unanswered message, open question, report or promise
can pass to the assistant when the thread closes. You can still answer
the question on its original card. Without an assistant, settle those items
before closing.

**Why is the thread still open?** A message may be in transit, a review may
be saving or the agent may be changing. Finish sending any unsent report
comments. Pentacle retries a waiting close request when it can.

- If you asked to keep the thread open or to see the result first, the
  assistant waits. Confirming **Delete** yourself overrides that request.
- A new message from you in the thread or in its lead agent’s chat cancels
  a pending close request. So does choosing **Not now** on the card
  **Close this thread?**,
  writing back on that card or asking to change agents. Ask again when
  you’re ready. Answering a question or commenting on a report alone
  doesn’t cancel the request.

**Can work continue after the thread closes?** Yes. Your assistant closes
the thread when the conversation is over. Work stays with its owner.
Your assistant takes over outstanding replies and promised updates.
Look for progress in the main chat.

**What happens if I’m still reading?** Web and mobile automatically close
the view of a [finished thread](reference/thread-ledger.md#closed-messages-in-v2).
You can’t read it or send messages until your assistant reopens it.
Any unsent text stays with the thread and returns to the message box
when it reopens.

**Who decides when the conversation is over?** After an hour of quiet,
Pentacle flags the thread for your assistant to check, even if a message
in the agent’s chat is still marked as waiting. Your assistant reads the
conversation, any handoff and the latest saved next step. It keeps the
thread open if someone still owes a reply, decision or follow-up you
requested there, or if you asked it to wait.

The hour starts with your last message or verified card answer.
If you’ve never written there, it starts when the chat opens or reopens.
An agent’s updates don’t restart the hour. If its last answer is less
than an hour old, your assistant waits until an hour after that answer.
A timer alone can’t close the thread.

To close a thread sooner, say so: “close this thread”. Words about a
question, such as “one short answer, then it’s done”, leave it open.

The check still waits for a reply delegated to another agent, a queued
message, an open question, feedback that needs attention or an unclear
message order. If a verified card answer remains unfiled for an hour,
your assistant gets a reminder. The check resumes after filing.

A decision to keep the thread open stands until the exchange changes,
for six hours or until the date your assistant names for it, whichever is
later. Then your assistant is asked again.
Work in progress or a promise your assistant can take over won’t delay
the check.

See [how closing works](reference/thread-ledger.md#finish-a-thread) for the
full rules.

## If the agent is gone

If the agent stops, crashes or runs out of usage, your messages stay in the
thread. Pentacle alerts your assistant, if you have one. It can answer
while the agent is gone, arrange a replacement or finish the discussion.
Reminders stop when the agent returns, the assistant confirms a new agent
has read the thread or the discussion ends.

## If something is missing

- **No New thread button.** Check that the client has an operator connection. Then check [availability](reference/thread-ledger.md#availability).
- **No automatic thread.** Confirm the assistant received its [guidelines](assistant.md#supplying-assistant-guidelines). Try a new topic that needs discussion.
- **A title appears but nobody joins.** Ask the assistant to check the planner request. The chosen model must be available and the launch must fit your installation’s rules. A request awaiting review can still be declined. Keep the original request to avoid starting a second planner.

## Thread settings

For automatic discussions, [check the routing settings and planner](assistant.md#3-check-automatic-threads).
Manual threads need no setting. [Nine settings are fixed](reference/thread-ledger.md#thread-settings).
For command syntax, message routing and client behavior, see the
[thread reference](reference/thread-ledger.md).
