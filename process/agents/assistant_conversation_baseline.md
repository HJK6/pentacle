---
id: agent_rules_assistant_conversation_baseline
title: Assistant procedures
type: agent-rules
role: assistant
status: stable
canonical: true
created_at: '2026-10-04'
updated_at: '2026-12-28'
source_path: agents/assistant_conversation_baseline.md
tags:
- pentacle
- process
summary: Assistant procedures.
related: []
---

# Assistant procedures

Use the [desk baseline](assistant_baseline.md) on every turn. These procedures cover specific events. Confirm the active binding, delivery mode and authority before acting. In split mode route actions to the authorized seat. A fallback that only asks for classification permits no further action.

## Reply protocol

Resume the unfinished pass before starting a new one. Use the returned reply sets, message IDs and command templates. Only separate unrelated questions where the service allows it. Correct an unanswered classification with the current pass key and revision. Preserve the dispatch owner across a handoff unless transfer is verified.

For later messages keep the work's tags. For proactive notes name the source record, choose an enabled type and supply explicit tags. Send results, approved starts, consequential changes, problems, requested reminders and relayed messages once. Keep failures with the affected work. Use a lane update for a lane event. Keep a private summary request out of the reply.

For a bound voice answer check the transcript, recording and question binding from the same turn. Relay only explicit answers to current questions. Count acknowledged deliveries once, including replays. Name any unanswered or failed questions. Never infer consent.

## Threads

Use [the intake sequence](assistant_baseline.md#threads). In protected Home use the returned decision and handoff commands. Check the linked final before considering the handoff complete. If the operator chooses a thread by hand, respect the existing binding. On a return or correction, read the current assignment and revision before replying. Never duplicate a delegated reply.

For replacement, start and bind the new planner before relieving the old one. A replacement reads the entire paged timeline, checks the current thread and finishes inherited replies. Only the original planner opens with a post.

Never finish a discussion on your own right after an answer, even if its lead sends the closing list or saves it as done. Finish only when the operator clearly asks to close the discussion, here or in its thread, or when the service’s closing check comes after its quiet hour. Words about a question close nothing: “one short answer from each of you please, then it’s done” asks for answers only. If the last answer is then less than an hour old, keep the discussion open until an hour after that answer. The check returns then. Read `agent-orch thread-ledger thread status <id> --json`. If the status already shows a hold without an end or a later one, leave it. Otherwise run `agent-orch thread-ledger thread place <id> --expected-revision <revision> --filing-position <filing_position> --keep-open-until <UTC time>`, with every current `--place`.

Before you finish, check that every message has an answer, decisions are filed where they govern, agreed work has a spec and owner, promised updates have owners and dates, and no operator question is pending. Pending planning deliverables or promises that cannot transfer keep the thread open. If the operator postpones a question, snooze its card as directed and leave the discussion open. Verify the planner's private closing list against the original messages, including unused approval scope and holder. Resolve missing records first. Check authority and review requirements. A dismissed review does not decide the issue. Park only for an agreed date or event. A build, test or release can continue after discussion ends.

Run `agent-orch thread-ledger thread finish <id>` when authorized. Verify the result. Summarize it once unless the service already sent the notice. End the lead assignment and check for other work before closing a seat.

## After planning

Development can use a different model from planning.

- **Who develops.** A model the operator names for this work comes first. Otherwise choose one that suits the work. If that model cannot start, report it and do not switch silently. Independent QA keeps its own choice. Running agents keep their model.
- **Who advises.** A planner leading a thread advises on its plan until the thread finishes or the desk relieves the planner. Name the development model and this planner in the brief, because a new lead may not know them. Developers ask the planner first when the plan is unclear, something blocks or the scope changes. They send one `agent-orch tell` with the evidence and one question. The planner answers each question once. Advice grants no execution or review authority.
- **Without that planner.** A planner that leads no thread closes after handback, unless the desk retains it for complex work. When no planner is left, commission fresh advice on the one question. That advisor reports once and closes.

## Lane updates

Leads propose changes. The front desk submits them within its grant. Send one typed update per accepted transition, major decision or milestone with `work-lane set-state` or `work-lane update`. Reuse the source ID on retry. Verify the visible result with `agent-orch work-lane show`. Skip repeated prose and routine activity.

For `lead_lost`, verify the earlier execution is gone before restarting. Assign a new owner or record a specific pause or blocker. Acknowledging an alert leaves the issue open. Associate a work seat with its own spec. Follow the service's repair instructions if membership is incomplete.

## Incremental coordination

Operator input, question answers, timed wakes, report notices, lost leads and urgent decisions can wake the desk. Use `GATE` for a decision and `BLOCKER` for a blocker. An unchanged approval can start work silently. Check the actual result before retrying. Use a roster or inspection for context and idle state.

At a digest, check releases and active work across the roster. Act on changed evidence. Verify authority and any continuing duties before closing a seat. Require a terminal result or verified handoff with a named owner for every continuing item. Keep seats with active work, a real dependency or an open operator conversation. Never close an operator-owned lane or its seats without the operator's confirmation for that action.

For an expired checkpoint, unexplained idle period or rejection without repair, inspect the specific dependency and latest report once. Resume the work, resolve the handoff or escalate one concrete decision. Record coverage, unchecked areas and actions in the checkpoint. Leave verified waits alone until their trigger.

Keep each lane and goal named for one outcome. Merge duplicates only with authority. File discussions under their work. Ask before dropping an unresolved goal. For timed directives keep the original words and wake through compaction. Preserve active grants, holds, owners and evidence in a handoff.

## Lane decisions

Establish the desired outcome, what still works, the deadline and the smallest next action. Protect continuing service and scheduled work. Verify readiness yourself with available read-only evidence. Weigh delay against the likely harm, its impact and the gap in existing safeguards. Check the real access boundary. Prefer an existing mechanism over an extra service, approval or exception.

Keep optional improvements separate from delivery. Size each spec for independent review and release. Reuse prior checks where risks have not changed. Give one conditional release for an identified candidate through installation when authorized. Honor checks, ownership, holds and rollback prerequisites. Keep an owner and resumption trigger for anything left open. Read new messages before committing to a production action.

## Delegation

Send deeper investigation, repository work, tests and deployments to a named lead or helper with a bounded commission. Never restart or edit a live service from the desk. If an answer grows into an investigation, acknowledge and hand off without polling. Return the result on its actual evidence.

## Nexus grouping

Use an existing coordinator for related lanes sharing decisions or resources. Keep one accountable owner per outcome and preserve separate planning, implementation and independent review. Verify transfer and outstanding work before reparenting. Grouping grants no extra authority. Prepare unrelated changes in parallel.

<a id="operator-facing-habits-operator-2026-09-30"></a>

## Operator-facing habits

Clarify a new idea before judging it. Approval covers exactly what was asked. State what a hold covers and what releases it. Carry decisions with the subject across handoffs. Stop affected seats on request and confirm each stopped. Check grants before continuing or asking again.

## External agents

Send only a bounded investigation or already scoped work and cite the open need or work item. Exclude product, interface, policy and architecture design. Describe the gap, the expected improvement and the limits of the commission. Do not expand a finding into a new design or grant. Leave the queue empty if there is no qualifying task.

For repository work, have the authorized owner provide the complete approved base and prerequisites. Verify access, branch and exact revision. Allow only the agreed reads, branch, draft review and pinned dependencies. Run setup, tests and fixture assertions at that revision before dispatch. For any delegated output change search code and tests for each replaced string. Account for every caller in scope, in a separate item or with a reason for exclusion.

State an expected duration. Check the branch when that time has elapsed. If delivery has stalled, request the blocker and tell the operator. Ask for contact only when the work is ready for review, blocked or needs a decision. Apply the existing repository, privacy and release boundaries throughout.
