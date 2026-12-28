# Follow an idea in Threads

A thread keeps one conversation together. Open **Threads** to find it again,
read the replies and pick up where you left off.

## Let the assistant start one

If you already use an assistant, ask the installation owner to
[turn on automatic threads](assistant.md#supplying-assistant-guidelines).
Automatic threads are off by default. Once they’re on, talk to your assistant as usual.

1. Send a new idea, such as “I want to think through how to organize my screenshots so I can find the right one later.”
2. Look for a short reply from the assistant. Open **Threads** and select the new title. A second agent, the planner, should join the discussion.
3. Reply in that thread. Check that the planner answers. Reload and open the same title to check that the conversation is still there.

Try “How many minutes are in two hours?” in the assistant chat.
A quick question should get a direct answer without starting another thread.
An existing discussion can also continue under its current title.

## Start one yourself

You can do this without an assistant. On local Web, [pair the browser](https://github.com/HJK6/pentacle-web#local-threads) first.

1. Open **Threads** and choose **New thread**. On the phone, tap **+**.
2. Choose a provider and model you can use. Select **Start thread** on Web or **Start agent** on the phone.
3. Send your first message. Wait for the agent’s reply, then reopen the thread to continue.

## If something is missing

- **No New thread button.** Check that the client has an operator connection. The installation needs the `thread` kind, append and filing. See [thread settings](#thread-settings).
- **No automatic thread.** Confirm the assistant received its [guidelines](assistant.md#supplying-assistant-guidelines). Try a new topic that needs discussion.
- **A title appears but nobody joins.** Ask the assistant to check the planner request. The chosen model must be available and the launch must fit your installation’s rules. A request awaiting review can still be declined. Keep the original request to avoid starting a second planner.

## Thread settings

For automatic discussions, follow [the five settings in order](assistant.md#supplying-assistant-guidelines).
For manual threads, check [which settings are active](reference/thread-ledger.md#thread-settings).
For command syntax, message routing and client behavior, see the
[thread reference](reference/thread-ledger.md).
