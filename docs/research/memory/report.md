# Memory research: what Kiro does, and how Pentacle memory can keep improving

Date: 2026-12-08. Research only. Written for the owner and the front-desk agent of one Pentacle deployment, then cleaned for this repo.

Scope note: the deployment studied runs Claude Code's own auto memory (a `MEMORY.md` index plus one note per file) next to the `process/` kit. Public `main` turns Claude's auto memory off for managed seats (`services/chat-stream-v2/launch.py`, since 2026-11-16), so the [implementation plan](plan.md) maps each proposal onto the `process/` kit instead. Numbers below are from that one deployment and are rounded.

## Short answer

1. The loaded memory index was one to two weeks from its load limit: about 110 lines and 20 KB of a 200-line / 25 KB cap, with 6 to 28 notes added each week. Past the cap, the newest lines (at the bottom) are not loaded.
2. Kiro keeps two things apart: rules the user states (Steering, always loaded) and things the agent learns (Memory, recalled when relevant). Kiro Crew and Sokudo do the same, and Sokudo holds an agent-proposed rule until the owner approves it. We kept both in one folder on one host, and any seat could add to it. That is why seats on a second host and Codex seats missed owner rules.
3. Kiro's docs describe no check that a memory is still true. They say "Memories do not expire", and user write-ups tell people to review by hand. Kiro Crew goes further: age-based fading, a propose-only cleanup pass, and an audit log.
4. Our own numbers back the known pain points: 3 duplicate pairs, about 6 index lines about finished or paused work, only about 20% of notes opened again in a later session, and about 30 sessions writing into one folder.
5. Eight changes are proposed in section 9, in ship order, each with a test. Of eight tools surveyed, only Kiro, Orca and Sokudo have a learning loop, and all three keep the owner in it.

## 1. What Kiro does

**Kiro IDE and CLI memory** ([docs](https://kiro.dev/docs/memory/), [launch blog](https://kiro.dev/blog/memory-in-ide-cli/))
- A memory is a small record: title, description, content. It is "not a copy of a past conversation".
- Each one has a type (Preference, Fact, Other) and a scope (Global, or one repository).
- Off by default. Levels: use and create, use but don't create, don't use.
- Created from corrections, debugging discoveries, stated preferences and dead ends. Kiro "can create or refine a memory".
- Recalled by relevance in later sessions, not loaded whole. The chat shows "Memory accessed", "Memory created", "Memory updated".
- Stored on the machine per user, shared by IDE and CLI. Cap of 1,000. "Memories do not expire."
- Sub-agents can read the parent's memories but cannot change them. Same for an untrusted workspace.
- Import checks format, scope, secrets and duplicates, but does not review what a memory says.
- The rule that matters most: "If a rule must apply consistently, write it in Steering."

**Steering, hooks, compaction** ([steering](https://kiro.dev/docs/steering/), [hooks](https://kiro.dev/docs/hooks/), [compaction](https://kiro.dev/docs/compaction/))
- Steering files are rules the user writes. Four load modes: always, when matching files are touched, manual, or auto by description. Workspace rules beat global rules. AGENTS.md is always included.
- Hooks fire on session start, prompt submit, agent stop, file save, and before and after compaction.
- Compaction starts at 80% of context. The summary keeps task status, files changed, decisions, next steps and the user's stated intent.

**Kiro Crew memory** ([docs](https://kiro.dev/docs/crew/features/memory/)). Crew is the multi-agent product, so it is the closest match to Pentacle.
- Six layers, each with a size cap: preferences, projects, recent history, key-value facts, short event snippets, and lessons.
- Lessons are user corrections. Max 50. Injected in every session in their own block. They win every conflict.
- One background consolidator runs every 30 messages and after 3 hours idle. The agent can also save a lesson at once when corrected. Agent-written facts need confidence of 0.8 or more. User-explicit writes always win.
- Fading: history is kept in full for about two weeks, thinned to two months, counts only to six months, then not loaded, and deleted at a year. Event snippets lose half their weight in about 23 days.
- Near-duplicates are rejected or replaced at write time.
- A "dream" pass (off by default) lists copies, near-copies and stale rules and applies nothing.
- An Audit tab lists every write made or refused, with revision history and restore.

**User reports** ([dev.to](https://dev.to/bhatiagirish/kiro-memory-give-your-ai-coding-assistant-a-memory-5i8), [video](https://www.youtube.com/watch?v=me3DXoCkRsQ), [AWS Builder](https://builder.aws.com/content/3LkwXOPYzOzt8Q5lBBdrMT3N22r/i-stopped-re-explaining-my-repo-to-kiro-heres-how-memory-works-in-the-ide-cli-and-web))
- All three say the same: memory is what Kiro learns, steering is what you tell it to follow, and learned context goes out of date, so review it.
- The AWS Builder post adds that recall "isn't guaranteed on every request", and that a memory should be promoted to Steering once it matters to everyone.

For what Kiro does in practice (tested, not just documented), see [kiro-hands-on.md](kiro-hands-on.md).

## 2. Side by side

| Topic | Kiro IDE and CLI | Kiro Crew (multi-agent) | Pentacle deployment studied |
|---|---|---|---|
| Shape | Small records, recalled by relevance | Six capped layers, part loaded, part searched | One fact per file plus an index loaded whole |
| Owner rules vs learned facts | Separate: Steering vs Memory | Separate: Lessons block vs the rest | Mixed in one folder, same priority |
| Scope | Global or one repository | A store per crewmate | One flat store. Nearly every seat on the main host loads all of it |
| Who writes | Main session only. Sub-agents read only | One background consolidator, plus explicit "remember" | Any seat in the folder. About 30 sessions have written |
| Duplicates | "Create or refine" | Rejected or replaced at write time | A prompt rule only. 3 duplicate pairs |
| Stale notes | None described | Fading by age, propose-only cleanup | None. About 6 index lines describe finished or paused work |
| Still true? | No check | Confidence gate only | No check. Paths do not say which host they are on |
| Size limit | 1,000 memories | Cap per layer, lessons max 50 | 200 lines or 25 KB. At about 110 lines, 20 KB |
| What was used | Shown in chat | Audit tab, revision history | Not recorded. Backup git history is the only trail |
| Across hosts | Local. Opt-in account sync | Local only | Main host only. Second host and Codex seats see none of it |
| Long runs | Compaction at 80%, hooks before and after | Thread history compressed to a cap | Front-desk checkpoint file, grows with each block, about 800 KB |

Where the deployment is already ahead of Kiro: every note has a type, most have "Why" and "How to apply" lines, secrets are scanned before backup, and the whole store is backed up to a private git repo.

## 3. What we measured

Most numbers come from [`tools/memory_scan.py`](tools/memory_scan.py) (read-only, rerun any time). All are rounded.

| Check | Result |
|---|---|
| Notes | About 110 (feedback, project and reference in similar shares, a few user notes) |
| Index size | About 110 lines, 20 KB. Limit is 200 lines or 25 KB, whichever comes first |
| Room left | About 20 notes. 25 were added in the last 7 days. Weekly range 6 to 28 |
| Index line length | Average about 185 characters. Trimming each line to 120 would cut the index to about 13 KB |
| Likely duplicates | 3 clear pairs, 2 more overlapping |
| How duplicates happen | One pair was written about 30 seconds apart by two sessions |
| Finished work in the index | 4 lines about closed projects, 2 more paused |
| Paths that do not exist on the host | About 17 in 8 notes. Most are paths on another host. The notes do not say which |
| Notes opened again by a tool | About 20% in a later session. For most notes the index line does the work |
| Most opened note | The report-format rule, opened in roughly 4 of every 10 sessions |
| Writers | About 30 sessions. One session wrote about a fifth of all notes |
| Process store | Catalog not rebuilt for weeks. About a quarter of in-progress items untouched for two weeks |
| Front-desk checkpoint | About 800 KB and still growing. It was about 20 KB seven weeks earlier |

One correction to the brief: leads started in the same folder as the front desk do load the memory. The seats that only learn from the brief are seats on another host, Codex seats, and seats started in another folder. On the main host the problem is different: every lead loads every line, relevant or not, and can write to the folder.

## 4. Agents that run for days

The Kiro post [Your agents run for days](https://kiro.dev/blog/agents-run-for-days/) is about the CLI process, not the model's context. Its one useful idea carries over: recent turns stay, older completed turns move to an archive on disk, and the archive can still be read back.

Kiro's context side is in the [compaction doc](https://kiro.dev/docs/compaction/): a summary with a fixed list of what to keep, a hook before compaction that can shape or refuse it, a hook after, and (IDE) a reload of steering files the summary dropped.

Us: the front desk adds a checkpoint block before most compactions. Nothing moves to an archive, so the file is roughly 200k tokens, too big to load. After a compaction Claude Code re-injects the root CLAUDE.md and the memory index from disk ([what survives compaction](https://code.claude.com/docs/en/context-window)). The checkpoint is the one thing that is not restored. Proposal 6 covers this.

## 5. Across hosts

Kiro: IDE and CLI on one machine share one store. Sync between machines is opt-in, account-wide, and a synced memory reaches the next session, not the open one. Web sessions run in a sandbox and get only what is committed in the repo (steering, specs, hooks).

| Kiro surface | Pentacle surface | Today |
|---|---|---|
| IDE and CLI on one machine | Claude seats on the main host | Share one store. Works |
| A second machine with sync on | A second host | Own separate store. Gets rules only through briefs |
| Web sandbox | A machine you do not control | Must stay separate |
| Mobile | Phone app | Reads the daemon. Needs no memory of its own |
| Not covered by Kiro | Codex seats | Do not read Claude memory at all |

For a surface that cannot see local memory, Kiro relies on committed rule files plus opt-in sync. Ours should be similar: rules go in a file every host loads, and notes are copied from the main host to others, never back. [AGENT_METRICS_AND_MEMORY.md](../../AGENT_METRICS_AND_MEMORY.md) already documents Syncthing for the `process/` tree, including a Receive Only peer. In the deployment studied it was not in use, so the only copy that left the main host was the private backup.

## 6. The two Orca issues

Both are open proposals in `stablyai/orca`, not shipped features. Cited as plain text on purpose.

**`stablyai/orca issue 47989`, layered memory for bots.** Orca bots have our exact shape: a MEMORY.md capped at 200 lines and loaded whole, plus topic files the model has to remember to open. Its ship order: (1) keyword recall index, then embeddings, (2) user corrections as a separate always-injected lessons block, (3) rank by similarity, importance and recency, where decay applies to recall and never deletes, (4) consolidate after N turns or idle, (5) owner switches. Its tests are written as things a bot can or cannot do. The proposals below copy that format.

**`stablyai/orca issue 22963`, knowledge from session transcripts.** Keep transcript search for "where was this discussed?" and add a separate layer for "what do we know?". Each item keeps its source session and time. Only user-confirmed or tool-verified claims go into a new agent. Guesses stay visible but are not injected. Conflicts are flagged and old items are marked superseded.

| Orca idea | Pentacle |
|---|---|
| Transcripts as the source of record | Have it: the daemon session DB and provider session logs |
| A separate "what do we know" layer | Have it: the notes. But written by hand when a seat notices |
| Provenance on each item | Partial: about 60% of notes carry a session id and time |
| Reliability level gates injection | Missing. An owner rule and an agent guess look the same |
| Conflict and supersede detection | Missing in notes. Done in prose ("CLOSED"). The `process/` schema has `supersedes` / `superseded_by` |
| Knowledge search apart from transcript search | Missing for notes (grep only). `process/scripts/search_memory_v2.py` searches the catalog |
| Graph and map views | Not needed at about 110 notes |

## 7. Sokudo: three stores and a post-run loop

Source: six comparison pages on Sokudo's own site ([t3code](https://sokudo.dev/compare/t3code/), [orca](https://sokudo.dev/compare/orca/), [cmux](https://sokudo.dev/compare/cmux/), [superset](https://sokudo.dev/compare/superset/), [superconductor](https://sokudo.dev/compare/superconductor/), [conductor](https://sokudo.dev/compare/conductor/)). These are Sokudo's own claims. Nothing here was tested.

What it says it does:
- Each workspace has three context stores: a knowledge base (reference), rules (instructions agents follow) and memory (durable decisions, preferences and gotchas, found by meaning).
- After a delegated run, Sokudo reviews it, saves a learning or proposes a rule, and marks the entry as written by an agent.
- A proposed rule does not take effect until the user approves it.
- The feature can be turned off per workspace.
- Not stated: where approval happens, whether a proposal can be edited, and anything on duplicates, stale entries or limits.

| Sokudo | Pentacle |
|---|---|
| Knowledge base (reference) | Reference notes, `process/` docs |
| Rules (must follow) | AGENTS.md, role baselines in `process/agents/`, feedback notes |
| Memory (decisions, gotchas) | Project and technique notes, found through the loaded index |
| Three separate stores | The same three kinds exist as note types, but in one folder with one loader and one priority |
| Review after every delegated run | Seats file a done report. Nothing turns it into a learning or a rule |
| A proposed rule waits for approval | Any seat can write a note and it loads next session |
| Agent-written entries are marked | About 60% carry a session id. None says owner or agent |
| Off switch per workspace | None per lane |

The loop is the part worth copying, and Pentacle already has its pieces: the done report (where a seat can list what it learned), the front desk (which can check for an existing note), and Updates on the phone (where the owner already answers questions). It is folded into proposals 2, 3 and 4.

## 8. Eight tools at a glance

Full detail and citations: [tools-survey.md](tools-survey.md).

| Tool | Wiki | Project context | Learning loop |
|---|---|---|---|
| Kiro | None. A steering generator, and a Crew library you fill by hand | Steering with four load modes, AGENTS.md, specs, hooks. Memory records. Crew's six layers | Yes. Memories created while you work (opt-in). Crew: corrections block, consolidation, confidence gate, Audit tab, fading |
| Sokudo | Yes. Built in phases, redoes only what changed, agents read it | Knowledge base, rules, workspace memory. A fast model picks what a turn starts with | Partly. A memory extraction job. Stale or duplicated items flagged for the user to confirm |
| Orca | None (proposal only) | Bot files: a 200-line MEMORY.md loaded whole, topic files, a journal of closed work | Yes. Nightly tidy that moves, merges and retires lines instead of rewriting, keeps removed lines, has Undo |
| T3 Code | None | A repo settings file and MCP settings. No memory | None |
| cmux | None | Skills only | None |
| Paradev (was Superset) | None. Its Pages are reports | Managed skills only | None |
| Superconductor | None | Repo AGENTS.md, CLAUDE.md, skills. Memory through a connector | None built in |
| Conductor | None | AGENTS.md, CLAUDE.md, a notes folder, prompt preferences | None |

Only three of the eight have a learning loop, and all three keep the user in it: Kiro Crew by an audit log with restore, Orca by review and Undo, Sokudo by asking the user to confirm.

## 9. Proposals, in ship order

The repo mapping (files, modules, tests) is in [plan.md](plan.md). This section gives the reasoning.

**1. Keep the loaded index under its cap.** Effort S.
- What: a budget of 150 lines and 20 KB. Trim each index line to about 120 characters (the detail is in the note). Move closed-work lines to an archive index that is not loaded (the notes stay). Keep work state out of memory: project status goes in its work item or a dated journal, and the note keeps only the lasting lesson.
- Why: about 20 notes of room, and up to 28 added a week. Lines past the cap are not loaded. Closed-project notes are the ones that go stale.
- From: Crew caps every layer. Orca bots are told work state lives in the journal, not MEMORY.md. Claude Code's own advice near the limit: one line per entry, detail in topic files, merge or drop stale entries.
- Risk: for most notes the index line is all a seat reads, so a trimmed line can lose the part that made a seat follow it. Keep the rule in the line and cut only the background.
- Test: the scan shows 150 lines and 20 KB or less. A fresh seat asked about a closed project still finds the note through the archive pointer.

**2. One owner-rules file, loaded by every seat on every host.** Effort S to M.
- What: a file of owner rules, one line each with a date, capped at 50, loaded by every Claude and Codex seat. The memory note stays as the detail behind a rule. A rule gets in only two ways: the owner says it, or a seat proposes it and the owner approves it.
- Why: Kiro's main rule ("If a rule must apply consistently, write it in Steering"), Crew's lessons block, and Sokudo's rules store. Rules in one host's folder never reach other hosts or Codex seats. Root instruction files are re-read after compaction. The most-opened note in the store was a rule that belonged in the lead role file.
- Risk: the file grows (hence the cap). Two sources for one rule (the rules file wins).
- Test: a fresh Claude seat and a fresh Codex seat, with nothing about it in the brief, both refuse an action an owner rule forbids. Same answer after a compaction. A seat on a second host does the same once proposal 7 is in place.

**3. A post-run loop with one writer.** Effort S for the rule alone, M with the guard.
- What: only the front desk writes the shared store. Each lead ends its done report with "memory candidates". A learning is a fact or gotcha with a source (owner said, tool verified, or guess). A proposed rule is something every seat should follow from now on. The front desk looks for an existing note and updates it. Owner-said or verified learnings are saved and marked agent-written. Guesses wait for the weekly review. A proposed rule goes to the owner in Updates and does nothing until approved. A candidate that is only project status goes to the work item. Every write made or refused gets one line in a memory log. On conflict: owner beats verified beats guess, then newer wins.
- Why: about 30 writing sessions and three duplicate pairs, one written seconds apart. Kiro sub-agents are read-only. Crew has one consolidator and a confidence gate. Orca's transcript proposal injects only confirmed or verified claims. Sokudo reviews each run and holds proposed rules for approval. Crew's Audit tab lists every write.
- Risk: a lead's prompt may still tell it to save memory, so the rule alone will leak. A hook that refuses writes to the store from other seats helps, but it does not stop a shell redirect, so it is a guard, not a lock. Too many approval requests annoy the owner, so batch them weekly unless urgent.
- Test: two seats hear the same owner rule and one note results. A lead's write to the store is refused and the fact appears in its done report. A rule proposed by a lead is in no seat's loaded rules until the owner approves it.

**4. Weekly review page, propose only.** Effort S.
- What: once a week the scan makes one page, capped at 10 items: pairs to merge, closed work to archive, paths to check, notes untouched for 90 days, guesses to confirm, wiki pages untouched for 90 days, and proposed rules. The owner or front desk ticks. The page covers only notes changed since the last review, plus anything the scan flags. Applies are small edits, never a rewrite. Each apply first saves a copy of the index and moves removed lines to the archive, so one step undoes it. Owner rules never fade.
- Why: this is the loop that keeps memory improving. Kiro's docs describe no staleness check. Crew's dream pass lists and applies nothing. Orca's tidy moves, merges and retires lines, keeps removed lines and has Undo. Sokudo flags stale or duplicate items for the user to confirm.
- Risk: review fatigue (cap the page, changed notes only). False duplicate matches (propose only). A bad apply (the saved copy undoes it).
- Test: the first page lists the known pairs and closed lines. After the ticks, the next scan shows none of them, and every archived note is still on disk. Undo puts the index back exactly.

**5. A wiki folder.** Effort S to start, M to move long notes over.
- What: a `docs/wiki/` folder in the memory root. One index page links to runbooks, systems and how-tos. Memory holds short rules and facts. The wiki holds longer reference. A note that needs more than a few lines becomes a page, and the note keeps one line and a link. At the end of a run a seat updates only the pages its work changed, with a date and a source link at the top.
- Why: one Pentacle deployment already works this way: a docs folder of markdown runbooks with an index page, which agents read and keep up to date. Sokudo's wiki redoes only what changed. Here, four notes were 10 to 16 KB each, while the `process/` docs folder held only a handful of pages.
- Risk: pages go stale like notes do (the date line shows age, and the weekly review lists pages untouched for 90 days). Two seats editing one page (one topic per page, small edits).
- Test: a fresh lead asked to run a procedure finds its runbook from the index without being given the path. After a run that changes the procedure, only that page has a new date.

**6. A short checkpoint, kept through compaction.** Effort M.
- What: split the checkpoint into a fixed-shape current file (8 KB or less, overwritten at milestones) and an archive that is never loaded. Restore the current file after compaction.
- Why: about 800 KB and growing. Kiro's summary keeps a fixed list and its hooks restore what was dropped. Claude Code has the same two hook points, and Pentacle already builds a front-desk brief after compaction ([assistant-brief.md](../../assistant-brief.md)).
- Risk: a bad hook slows or blocks compaction, so it only reads and prints. The one-time split needs care (keep the original as the archive).
- Test: after a forced compaction, the front desk answers 5 questions on standing directives and open seats without opening the archive.

**7. Read-only copy for a second host.** Effort M.
- What: the main host stays the only writer. The second host receives a read-only copy and loads its rules file and index. A machine you do not control gets nothing until notes carry a scope label, and then only notes marked for that scope.
- Why: Claude auto memory is machine-local by design. Kiro shares one way and read-only between products.
- Risk: private notes on the wrong machine (no export without labels). A stale copy (show the sync date).
- Test: a note added on the main host is seen by a new seat on the second host after the next sync. The second host cannot change it.

**8. Keyword recall per prompt. Measure first.** Effort M.
- What: on each new prompt, a hook searches note descriptions by keyword and prints the top 3 matches in a small block. No embeddings. Newer and owner-said notes rank higher. Age lowers rank and never removes a note.
- Why: Orca's first step. If the index is later split, area notes are no longer loaded, and few note bodies are opened by choice.
- Risk: noise in every prompt.
- Test (Orca's): a seat answers a question about something recorded weeks ago, with the line not in the loaded index and without opening a note first.

## 10. Not recommended

- Embeddings, a vector index, or graph views. At about 110 notes keyword search is enough, which is also Orca's first step.
- Automatic extraction that writes with no review. Kiro ships it off by default.
- Two-way sync between hosts. One writer is simpler and safer.
- Deleting old notes. Archive them.
- A wiki built by a model scanning everything. A folder of pages that agents keep up to date gives most of the value for far less work.
- A nightly tidy that applies changes with no review. A weekly page the owner ticks is enough at this size.

## Limits of this study

- Kiro's docs do not say how recall is ranked or what is excluded from automatic capture. The hands-on study answers part of this.
- The Sokudo facts are its own marketing pages and blog. The two Orca issues are open proposals. Orca's nightly tidy and journal are shipped, per its docs and release notes.
- "Notes opened again" counts tool calls in session logs. It cannot see a seat that used an index line without opening the file.
- Other hosts and the Codex memory store were not inspected.
- The duplicate check matches words in file names and text. It can miss pairs worded differently.

## Sources

- https://kiro.dev/docs/memory/ , https://kiro.dev/blog/memory-in-ide-cli/
- https://kiro.dev/docs/crew/features/memory/ , https://kiro.dev/docs/crew/features/subagents/
- https://kiro.dev/blog/agents-run-for-days/
- https://kiro.dev/docs/steering/ , https://kiro.dev/docs/specs/ , https://kiro.dev/docs/hooks/ , https://kiro.dev/docs/compaction/
- https://dev.to/bhatiagirish/kiro-memory-give-your-ai-coding-assistant-a-memory-5i8
- https://www.youtube.com/watch?v=me3DXoCkRsQ
- https://builder.aws.com/content/3LkwXOPYzOzt8Q5lBBdrMT3N22r/i-stopped-re-explaining-my-repo-to-kiro-heres-how-memory-works-in-the-ide-cli-and-web
- `stablyai/orca issue 22963` and `stablyai/orca issue 47989` (plain text on purpose)
- Sokudo comparison pages listed in section 7
- Claude Code docs: https://code.claude.com/docs/en/memory , https://code.claude.com/docs/en/context-window , https://code.claude.com/docs/en/hooks
- In this repo: [AGENT_METRICS_AND_MEMORY.md](../../AGENT_METRICS_AND_MEMORY.md), [process/MEMORY.md](../../../process/MEMORY.md)
