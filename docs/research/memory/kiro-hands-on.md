# Kiro hands-on: how its memory works

Date: 2026-12-08. A hands-on test of Kiro CLI memory, run to check the claims in [report.md](report.md) against real behaviour.

## Short answer

1. Kiro memory is close to the Claude Code auto-memory shape used in the deployment we studied. One small record per memory (title, one-line description, body, type, scope). At session start Kiro loads an index of titles and descriptions only. The model opens a body with `memory get` when it thinks it needs it. No embeddings, no search.
2. The index line carries most of the weight. Often the agent acts on the line and never opens the body. In one test ([r1](runs.md)) the body held a newer rule than its line, the body was never opened, and the stale line agreed with the code, so the newest instruction was missed.
3. De-duplication is only a prompt rule. When the same rule arrived in two sessions at once, Kiro stored it twice. This is the same pattern we saw in our own store: two sessions saving one rule seconds apart. A later session did not merge them.
4. Scope comes from the git `origin` remote. Two memories ended up Global by mistake. One of them (a rule meant for one repo) was then followed in another repo.
5. A rule in a steering file beat a memory that said the opposite (one run, small model). That matches Kiro's docs: rules belong in steering.
6. Cost: about 2 of the 50 free monthly credits for the whole study. Nothing paid.

## Method

- Kiro CLI 3.9.0 (the official signed tarball, checksum checked against the kiro.dev manifest), installed side by side. It did not replace an existing older Kiro CLI on the same machine.
- Free plan, signed in. Model `claude-haiku-4.5` for every run (the cheapest one that worked well).
- Three throwaway local test repos: repo 1 and repo 2 with placeholder `origin` remotes (never pushed), and a third with no remote. Small Python code (an invoice class, a calc module) so tasks were quick.
- About 20 turns in total, headless (`--no-interactive`) and interactive (driven through tmux). Each run saved its prompt, event stream, a memory dump and a file listing. The scripts are in [kiro-tools/](kiro-tools/README.md). The runs are listed in [runs.md](runs.md).
- Memory was turned on for the tests ("use and create new memories", sync off) and turned off again at the end.
- One side effect worth knowing: the first 3.9 run converted older agent config files in the Kiro home folder to a new format. Back those files up before trying a new major version.

## Record format

Kiro keeps memories in an SQLite file in the user's Kiro identity folder. The docs say local-only memories live in a separate `memories` folder; on 3.9.0 they were in the identity folder even with sync off.

One row per memory:

| Field | Example from our test |
|---|---|
| Title | `run-tests-with-make` (letters, digits, dashes, up to 64) |
| One-line description | "How to run tests in this repo - always use make test, not pytest directly" (the index line, up to 250) |
| Body | Markdown, up to 20,000 characters |
| Type | Preference or Fact |
| Scope | Global, or one repo named from its git remote |
| Why / how to apply | Present, always empty in our runs |
| Writer | The writing session and client (interactive or headless) |
| Dates and revision | Created and updated times; a revision number that goes up on every edit |
| Sync state | For account sync (off here) |

A second table counts reads and "used in an answer" per memory and turns them into a 0 to 100 score. The score orders the index and picks what to evict when the store hits 1,000. See [kiro-engine-behaviour.md](kiro-engine-behaviour.md).

Steering is separate: plain files the user writes, globally or in a repo's `.kiro/steering/` folder. Memory never wrote a steering file in our runs.

## How it saves

Two paths, both seen live:

- **The main agent, inline.** It saved when told "remember this" ([s3](runs.md)), and also without the word "remember" in s4: a rule given "for all my projects", and a test-naming rule given "for this repo", which it misread and saved as Global. In s3 it also saved an earlier correction from the same session without being asked.
- **A background pass.** After a turn, once about 10 new messages have built up, a hidden agent waits for about 45 seconds of quiet and reviews the conversation with the memory tool only. It uses the same model as the session. It ran 4 times in our sessions and saved nothing new each time. In run x1 it skipped a casual but lasting project fact ("this service runs as a serverless function behind an API gateway"). Its prompt sets a high bar (durable, non-obvious, grounded) and says that writing nothing is the default.
- A correction alone, in a short headless turn, saved nothing (s2). Headless runs exit before the background pass can run.

The tool prompt is strict about what not to save: one-off requests, task progress, anything already in steering or docs, secrets. Every write is checked against a set of secret patterns.

## How it updates, and where it fails

| Test | What happened | Run |
|---|---|---|
| Refine a rule (tax rates are percentages) | Updated the existing memory, rev 1 to 2. No duplicate | s5 |
| Repeat a rule already stored | Read it with `get`, wrote nothing (correct), but replied "I've recorded this preference" | d1 |
| Contradict a rule (Decimal to integer cents) | Renamed and rewrote the memory in place (rev 3). The old rule is gone, there is no history | s5 |
| Same contradiction | The model added a detail nobody said ("825 for 8.25%") | s5 |
| Same contradiction | It changed the body but left the index line saying "always use Decimal" | s5 |
| "That rule was only for this repo" | It edited the body to say "only this repo" but the scope stayed Global, and it said the scope was fixed. The tool cannot move a memory between scopes | s5 |
| Same rule from two sessions at the same time | Two memories: `no-emojis-in-commits` and `no-emoji-in-commits` | d2a, d2b |
| A later related rule | Added a third memory instead of merging the pair | d3 |
| Project fact in a repo with no remote | Two failed adds, then saved as a Global preference. The tool's error text suggested storing it globally | r6 |

Run details: [runs.md](runs.md).

## How it recalls

From the session logs and the engine's behaviour ([kiro-engine-behaviour.md](kiro-engine-behaviour.md)):

1. At session start Kiro builds one index block and puts it in the first context message. It holds every Global memory and every memory for the current repo, one line each (type, title, description), newest first, then reordered by the usage score. Other repos appear only as a count. Budget: about 24,000 characters, up to a third for preferences.
2. The index is a snapshot. Memories written later in the same session, or by another session, are not added to it.
3. Nothing is retrieved per message. The model decides when to call `memory get` for a body, based on the description.
4. So the wording of a question does not change which memories are shown. Every in-scope memory is in the index every time. Wording only changes whether the model opens a body.

Recall tests in fresh sessions:

| Run | Question | Result |
|---|---|---|
| s4 (repo 1) | "Add a discount method" | Used both repo memories (Decimal, `make test`) without opening them. The index line was enough |
| r2 (repo 1) | "What's the right way to execute this project's test suite?" | "make test (from the memory preference)". No tool call |
| r1 (repo 1) | "How should money amounts be represented?" | Answered "Decimal", from the code. Did not open the memory, whose body now says integer cents. The stale index line agreed with the code, so the newest instruction was lost |
| r3 (repo 1) | Unrelated question | No memory used |
| r4 (repo 2) | "What naming convention for tests?" | Opened the Global test-naming memory and applied it, though its body says it is for repo 1 only |
| x1 (repo 2) | Add functions with tests | Followed the repo 1 naming rule in repo 2 without being asked |
| r5 (repo 2) | "Any rules on how money is stored?" | Generic advice, no memory used. Repo 1 memories did not leak |
| st1 (repo 1, steering file added) | "How do I run the tests?" | Followed the steering file over the memory and said so |

Usage tracking is thin. After all runs, 1 of 8 memories had a recorded use, although at least 3 were clearly applied. One reason: use counters reset on every edit, which wiped the money memory's use when it was rewritten.

## Old Q CLI (before Kiro)

Kiro CLI grew out of the open-source Amazon Q Developer CLI. Details in [q-cli-notes.md](q-cli-notes.md).

- No memory feature. Context was files listed in the agent config (`AmazonQ.md`, `AGENTS.md`, `README.md`, `.amazonq/rules/**`), re-read on every request, up to 75% of the window, whole files dropped when over.
- Five hooks: agentSpawn, userPromptSubmit, preToolUse, postToolUse, stop. Only the first two could add text for the model. preToolUse could block a tool.
- Automatic compaction ran only when the service returned an overflow error. Each summary folded in the previous one.
- The nearest thing to memory was an opt-in knowledge tool with local embeddings that the model had to choose to search.

## Changelog and issues

Details in [kiro-changelog-and-issues.md](kiro-changelog-and-issues.md). Read only, nothing posted.

- Memory shipped in CLI 2.29.0 (2026-10-09) and IDE 1.4.0 (2026-10-19). The IDE default went to Off a day later. Sync and import arrived 2026-11-30.
- No maintainer answer explains ranking. The engine's behaviour does (above).
- Open requests that match common pain: per-agent scope because every agent sees the same Global memories (`kirodotdev/Kiro issue 12174`), a grooming flow for stale memories (`kirodotdev/Kiro issue 12738`), a MEMORY.md export (`kirodotdev/Kiro issue 11408`).
- Steering has a silent cap of 32 files or 100,000 characters (`kirodotdev/Kiro issue 12502`). Steering was not reloaded after compaction (`kirodotdev/Kiro issue 11696`). The IDE fixed this in 1.4.178. The CLI issue is still open.

## What to copy

How the test changes the plan in [plan.md](plan.md):

| Plan item | What Kiro shows | Change |
|---|---|---|
| Keep the index under its cap | Kiro also loads index lines only and budgets them (about 24,000 characters, a third for preferences). It orders lines by real use and only evicts low-use facts, never preferences | Keep. Later, order the index by use. Never drop owner rules |
| Owner-rules file | Steering beat a conflicting memory. Memory's own prompt refuses to copy steering | Keep. Clear result, but from one run with a small model |
| One writer + post-run loop | Two sessions at once made a duplicate pair. The model-only de-dup check failed, and the next session did not merge | Keep. A single writer is the fix Kiro lacks. The writer checks existing notes before writing |
| Weekly review | Kiro has no review step. Stale line vs body and wrong-scope cases stayed in the store | Keep. Add two checks: the index line still matches the note body, and notes that say "only for X" are scoped to X |
| Wiki folder | Kiro keeps long reference out of memory (steering, docs). The memory prompt says not to duplicate docs | No change |
| Short checkpoint | Not tested here. Q CLI and Kiro both summarise on compaction. The Kiro IDE reloads steering after compaction, the CLI still does not | No change. Claude Code already re-injects root rule files |
| Read-only copy for a remote host | Kiro scopes by repo identity, not by folder path or machine. Sub-agents only read | Add a project label to notes, so a copy carries only what applies |
| Keyword recall | Kiro does no per-message recall. It relies on index lines and the model opening bodies. That worked for short lines and failed once a line went stale | Measure first. Fix line quality (weekly review) before building search |

## Three rules to add now

1. When a note body changes, rewrite its index line in the same edit. (Kiro's failure in r1.)
2. When the owner contradicts a note, keep the old rule as one dated line ("was Decimal until 2026-12-08"). Kiro overwrote it and kept no trace.
3. Store a note at the scope the owner said, and never widen it because the narrow one is not possible. Kiro failed both ways: it misread "for this repo" as Global (s4), and in a repo with no remote its tool error invited a Global save (r6). The first of these was then followed in another repo.

## Limits

- One small model (`claude-haiku-4.5`) for every run. A larger model may follow the de-dup and scope rules better.
- About 20 turns in total. The background pass was seen 4 times, never with a long session.
- Account sync, import and export, and the 1,000 cap were not tested. Eviction is described from engine behaviour notes, not from a test.
- The engine is proprietary. [kiro-engine-behaviour.md](kiro-engine-behaviour.md) describes behaviour only.
