# Kiro changelog and GitHub issues: memory, steering, compaction, context

Study date: 2026-12-08. Read only. Nothing was posted to GitHub.

Sources:
- Changelog: https://kiro.dev/changelog/ (24 index pages, 234 entries, all fetched). There is no `.md` version of changelog pages (404). Entry text was pulled from the page data.
- Feed (latest 25 only): https://kiro.dev/changelog/feed.atom
- Docs index: https://kiro.dev/llms.txt. Memory doc: https://kiro.dev/docs/memory.md
- Issues: `gh search issues --repo kirodotdev/Kiro` for memory, memories, steering, remember, recall, compaction, compact, AGENTS.md, context window, summarization; then `gh issue view` on 31 issues.
- Maintainers triage most issues. Many first replies are a github-actions bot (auto-thanks, duplicate detector that auto-closes in 3 days).

## Part 1. Changelog entries

Format: product version (date): what changed. Link = https://kiro.dev/changelog/<product>/<slug>.

### Memory (the feature)
- IDE 0.x had none. Users asked for it from July 2025 (see issues).
- CLI 2.29.0 (2026-10-09) "Memory Across Chat Sessions": first Memory. Local V3 sessions only. Kiro learns repo commands, conventions, debugging facts, and recalls them later. Chat shows a Memory entry with `command=get` and the title when used. `/memories` config: read & write, read only, off; plus "Automatic memory updates" (lets Kiro create and refine memories, including after a session ends). In an untrusted workspace Kiro can read memories but not write. `/memories list` is read-only; to fix or delete, ask Kiro in chat.
- CLI 2.32.0 (2026-10-15): What's new screen introduces Memory.
- CLI 2.34.0 (2026-10-23): delete a memory from `/memories` with Ctrl+D.
- IDE 1.4.0 (2026-10-19) "Memory Across Chat Sessions": Memory view in activity bar. Keeps "repository conventions, corrections, and approaches already ruled out". Chat shows when Kiro reads or changes a memory. Setting "Kiro Agent: Memory" incl. "Use only".
- IDE 1.4.10 (2026-10-20): Memory default changed to Off. Levels: Use and learn, Use but don't learn, Use only. Applies to new sessions. Fix: "listing only memories that were not already loaded in the session".
- IDE 1.4.26 (2026-10-22): Off default actually applied when no level chosen.
- IDE 1.4.51 (2026-10-27): type and location badges explained.
- IDE 1.4.62 (2026-10-28): memories with the same title in different repos show as separate rows.
- CLI 3.0.0 (2026-11-03): V3 default. "Memory, once enabled, carries repository context forward."
- CLI 3.1.0 (2026-11-05): sub-agents can read the parent agent's memories, not write. Also opt-in "Session recap" (extra model call). Also agent `file://` resources capped at 32 files and 100,000 chars.
- IDE 1.4.121 (2026-11-05): same read-only memory for sub-agents.
- IDE 1.4.154 (2026-11-10): Memory view sort and filter (by type, by where it applies).
- CLI 3.3.0 (2026-11-12): `/memories` display fix.
- CLI 3.4.0 (2026-11-16): four choices: Use and create automatically, Use and create when asked, Use but don't create, Off.
- IDE 1.4.215 (2026-11-16): the four levels renamed to say when Kiro creates memories.
- CLI 3.5.0 (2026-11-17): changed back to access level + separate "Automatic memory updates" checkbox. (The settings model flip-flopped three times in a month.)
- IDE 1.4.236 (2026-11-18): Memory settings moved into the Memories view gear.
- Kiro for VS Code 1.5.0 (2026-11-19): memory is opt-in in Settings.
- CLI 3.8.0 / IDE 1.6.2 / VS Code ext 1.6.2 / General / Web (all 2026-11-30) "Memory Across Devices": opt-in sync to the Kiro account (IDE, CLI, Web). Admin must allow it for IAM Identity Center / external IdP profiles. `/memories import` (from another assistant or `.jsonl`) and `/memories export` (`kiro-memories.jsonl`). IDE import is a 3-step flow: copy a prompt into the other assistant, paste its output, review. Three CLI choices: Use and create new memories, Use but don't create, Off. List shows sync state per memory. IDE shows use count per memory and capacity ("23 memories out of 1,000"). Web: view and delete memories by type and scope.
- IDE 1.6.32 / ext 1.6.32 (2026-12-02): Memory Manager Export/Import list scroll fix.

### Memory in Kiro Crew (separate open-source agent that drives kiro-cli)
- Crew 0.1.2 (2026-08-04): memory, lessons, history stay on disk; searched by keyword and meaning with local embeddings; "correct the agent once" lessons.
- Crew 0.4.0 (2026-08-25): episodic memory decay configurable per tag.
- Crew 0.6.0 (2026-09-05): resumed idle session no longer re-injects the full memory, lessons and skills block.
- Crew 0.7.0 (2026-09-24): fixed standing lessons omitted at session start.
- Crew 0.8.0 (2026-09-27): settings `memory.persistence_enabled`, `memory.inject_memory`, `memory.inject_lessons`, `memory.inject_activity`.
- Crew 0.9.0 (2026-10-16): restore an earlier version of a memory record.
- Crew 0.10.0 (2026-10-25): `kirocrew memory forget`; provenance of each lesson; `memory.writes_enabled`, `memory.lesson_extraction_enabled`.
- Crew 0.11.0 (2026-10-30): transcript shows a row when a lesson is saved.
- Crew 0.13.0 (2026-11-19): "Kiro Memory" preview reads memories from other Kiro clients (read-only). Ollama embeddings. `memory.dream=propose` lists copies, near-copies and stale rules a cleanup would remove. Idle compaction option.
- Crew 0.14.0 (2026-11-30): Memory page with Graph, topic search, store switcher, Audit tab (accepted and refused writes with before/after), "Test recall" preview, experience strength and fade dates. Recall rule "avoids unrelated matches from short shared words". Consolidation "keeps ongoing-work state out of stored facts, folds near-duplicate rules, and prioritizes rules you saved". Saved preferences re-sent after compaction. Messages warn that a remembered name, email, or role may belong to someone else. Custom agents and sub-agents can start without stored memory.

### Steering and AGENTS.md
- IDE 0.1 (2025-07-14): steering files (product.md, structure.md, tech.md) in `.kiro/steering/`.
- IDE 0.5 (2025-10-31): global steering in `~/.kiro/steering/`; AGENTS.md support (workspace root or global folder).
- IDE 0.6 (2025-11-17): "re-injecting always-included steering documents at regular intervals" to stop drift in long chats.
- CLI 1.20.0 (2025-11-17): first Kiro CLI; supports steering files and custom agents.
- IDE 0.7 (2025-12-03): Powers bundle MCP + steering + hooks, loaded on demand. Manual steering via slash commands.
- IDE 0.9 (2026-02-05): new `inclusion: auto` mode: steering included when the request matches its description (like skills).
- IDE 0.10 (2026-02-18): context usage breakdown; warning when one category (MCP tools, steering) is over 30% of context.
- CLI 1.25.0 (2026-02-04): `/code summary` generates AGENTS.md / README / CONTRIBUTING.
- CLI 1.26.0 (2026-02-13) and CLI 2.5.0 (2026-05-29): de-duplicate steering when run from the home dir.
- CLI 2.3.0 (2026-05-12): `KIRO_HOME` moves global steering, agents, sessions.
- CLI 2.7.0 (2026-06-12): custom agents inherit default resources (steering, skills, AGENTS.md). "Queue steering" (a different meaning: user messages sent mid-turn).
- CLI 2.10.0 (2026-06-26): `chat.disableInheritingDefaultResources` stops that inheritance.
- IDE 1.0.52 (2026-07-02): fixed model "responding to injected rules instead of ignoring them".
- IDE 1.0.288 (2026-08-07): AGENTS.md in a steering dir loads as normal steering.
- IDE 1.0.309 (2026-08-13) and CLI 2.18.0 (2026-08-12): nested AGENTS.md anywhere in the tree (respects git/kiro ignore).
- CLI 2.19.0 (2026-08-19): fileMatch/manual steering no longer auto-injected by glob; V3 steering no longer carries over between sessions.
- CLI 2.21.0 (2026-09-01) / Web: Configuration Sync uploads `.kiro` steering etc. to the cloud and can apply it to local sessions.
- IDE 1.2 (2026-09-30) / CLI 2.27.0 (2026-10-01): live references in steering: `#[[file:...]]`, line ranges, `#[[folder:...]]`.
- CLI 2.33.0 (2026-10-20): workspace trust; untrusted folder steering, hooks, agents are not loaded.
- IDE 1.4.86 (2026-11-02): steering view flags documents Kiro "could not fully use".
- IDE 1.4.178 (2026-11-12): after compaction Kiro tells the agent which skills and steering files the summary dropped, and the agent reloads the ones you asked for. Large steering file loads in full when it fits instead of a cut preview.

### Compaction
- IDE 0.7 (2025-12-03): auto summarization of conversations.
- CLI 1.22.0 (2025-12-11): "Enhanced auto-compaction with deterministic artifacts for read, write, shell, and aws tools."
- CLI 1.24.0 (2026-01-16): `/compact`; auto on overflow; settings `compaction.excludeMessages` (min pairs kept) and `compaction.excludeContextWindowPercent`.
- IDE 1.0.52 (2026-07-02): fixed premature compaction, system prompt leaking into compacted context, compaction overwriting session title, model changing after compaction.
- IDE 1.0.138 (2026-07-13): fixed loop on a single huge turn; fixed "the first user prompt steering the agent's behavior after context compaction, causing it to forget the current task and repeat early instructions".
- IDE 1.1 (2026-09-14): compacted chats rebuilt from system instructions + summary.
- CLI 2.19.0 (2026-08-19): overflow triggers compaction instead of retry loops; if compaction itself overflows, drop oldest history.
- CLI 2.20.0 (2026-08-26): oversized request triggers compaction and retry.
- CLI 2.22.0 (2026-09-16): V3 retries a truncated summary instead of keeping it.
- CLI 2.24.0 (2026-09-23): messages sent during compaction are queued.
- CLI 2.31.1 (2026-10-14): compaction no longer saves a model refusal as the summary.
- CLI 2.33.1 (2026-10-21) / IDE 1.4.10: retry summary without images.
- CLI 3.1.0 / IDE 1.4.121 (2026-11-05): PreCompact hook (can refuse, exit 2) and PostCompact hook (receives the summary).
- CLI 3.3.0 (2026-11-12): user-set auto-compaction threshold (% of context), `compaction.autoCompactionThreshold`, workspace override.
- CLI 3.4.0 (2026-11-16): headless run fails (exit 1) if the prompt does not fit, instead of answering from a summarized copy.
- CLI 3.6.0 (2026-11-23): `/compact <instructions>` guides one summary.
- CLI 3.7.0 (2026-11-27): compact before sending when too large; empty summary now fails.
- Crew 0.12.0: auto-compact threshold 5-90%. Crew 0.13.0: idle compaction.

### Context (other)
- CLI 1.22.0 (2025-12-11): Knowledge Index in agent config (agent-defined knowledge bases). CLI 1.24.0: indexes persist between sessions. CLI 2.1 (2026-04-24): knowledge bases auto-index on session start; Tool Search loads MCP tools on demand.
- CLI 1.26.0 (2026-02-13): `/tools` shows token counts per tool. CLI 2.16.0 (2026-07-31): per-tool token breakdown in `/context`.
- CLI 2.4.0 (2026-05-20): fixed `knowledgeBase` resources loaded as plain context files (duplicate content); fixed stale knowledge after agent swap.
- CLI 2.29.0 / 2.30.0: knowledge search returns one merged result set; no longer drops a chunk from small bases.

## Part 2. GitHub issues (kirodotdev/Kiro)

### How memory works, as far as issues and docs show
- Each memory = title + description + content. Not a copy of a chat. Stored per user account on the machine; IDE and CLI on one machine share them. (docs/memory.md)
- Scopes: Global or one repository (`repo:github/<owner>/<repo>`). Types: Preference, Fact (Web shows Knowledge), Other. (docs/memory.md; `kirodotdev/Kiro issue 12174`)
- Tool name `memory`, operations list, get, add, update, delete; `memoryType` (e.g. SEMANTIC), `path`, `title`, `description`, `content`, `scopeFilter`. (`kirodotdev/Kiro issue 12434` repro, `kirodotdev/Kiro issue 12174`)
- Sessions start with a "memory index" injected (user reports ~25 Global memories in every agent). Full content is fetched on demand with `get`. (`kirodotdev/Kiro issue 12174`, `kirodotdev/Kiro issue 12434`). Inferred: recall = index of titles/descriptions at start + model-driven `get`, not automatic retrieval of full text.
- Write permission is decided from the session's startup memory state; a session without a startup index cannot write. (`kirodotdev/Kiro issue 12434`, user analysis, a maintainer agreed it is a bug)
- Limit: 1,000 memories (IDE changelog video "23 memories out of 1,000").
- No maintainer answer in issues explains ranking or relevance for recall. Crew changelog is the only public text on relevance and dedup (see Crew 0.14.0 above).

### Bugs and complaints about memory
- `kirodotdev/Kiro issue 12633` (open, 2026-11-30): After IDE update to 1.6.x, "Memory cannot be changed right now. Try again in a moment." Existing memories (dozens, months of use) no longer used. A maintainer: marked bug.
- `kirodotdev/Kiro issue 12434` (open, 2026-11-13): Workflow step sessions can list/get but every add/update/delete fails: "memories could not be read when this session started, so 'add' is not available this session." Regression since IDE 1.4.154 (worked in 1.4.121). A maintainer: regression, not intended; docs should say if read-only.
- `kirodotdev/Kiro issue 12044` (open, 2026-10-20): Quick Spec mode has no memory tool, so "remember that ..." silently does nothing. A maintainer reproduced; "not intended".
- `kirodotdev/Kiro issue 12425` (closed, 2026-11-12): CLI 3.2.1 "Sync memories on this machine" toggle refused (`notGranted`); saved 3.2.0 choice not read or migrated. Closed when 3.4.0 removed the toggle.
- `kirodotdev/Kiro issue 12726` (closed, 2026-12-06): Crew: `kirocrew memory forget` cannot delete a fact in a Bot's store, so "outdated or wrong facts accumulate and keep showing up in recall". Redirected to the KiroCrew repo.
- `kirodotdev/Kiro issue 12738` (open, 2026-12-07): Stale memories after months (old libraries, one-off jobs). Only fix is reading one by one. Asks for a grooming workflow that deletes, keeps, or promotes memories to steering, hooks or skills. Only bot reply so far.
- IDE 1.4.10 changelog fixed "listing only memories that were not already loaded"; IDE 1.4.62 fixed same-title collisions across repos (duplicates shown as one).
- Privacy: no issue found about memory leaking secrets. Related: sync needs admin approval for enterprise IdP profiles; Crew 0.14.0 warns names/emails/roles may belong to someone else. Memory default turned to Off in IDE 1.4.10 (inferred: caution after launch).
- Stale context in steering (memory-like use): `kirodotdev/Kiro issue 11429` (open): user keeps "pending tasks" in a steering doc; Kiro claims it updated it but later repeats stale content. A maintainer: "The steering cache infrastructure does invalidate on file change... after writing to a steering file, the agent uses its cached context-window copy for the rest of the turn rather than re-reading the file".
- Older "memory" complaints before the feature: `kirodotdev/Kiro issue 2159` lost project/chat after restart (2025-08); `kirodotdev/Kiro issue 4215` "AI Learns But Doesn't Apply - Rules Are Passive Not Active": 30+ learnings in steering still violated (2025-12, closed for inactivity).

### Feature requests about memory
- `kirodotdev/Kiro issue 1180` (2025-07-22): "Support #memories like claude code" (`#always use pnpm`). Closed as duplicate.
- `kirodotdev/Kiro issue 3770` (2025-11-11): project-level memory of what was done and what not to do. Closed in a backlog sweep.
- `kirodotdev/Kiro issue 6988` (2026-03-31): cross-session knowledge store (`~/.kiro/memory/`) + topic search of past sessions. Auto-closed as dup of `kirodotdev/Kiro issue 4800`.
- `kirodotdev/Kiro issue 11062` (2026-08-25): import Claude Code CLAUDE.md, memories, skills. Closed as dup. Later shipped as `/memories import` (CLI 3.8.0).
- `kirodotdev/Kiro issue 11408` (open, 2026-09-15): credit-free `/export` that writes a MEMORY.md handoff with zero LLM calls when credits run out. A maintainer logged it. A commenter suggests a `.kiro/steering/handoff.md` updated after each task as a workaround.
- `kirodotdev/Kiro issue 12174` (open, 2026-10-29): scope memories per agent; today every agent sees the same Global memories at session start ("~25 Global memories, most unrelated to its job"). Proposed agent config `"memory": {"scopes": ["agent","repo"]}`. A maintainer: "Agent-scoped memory would be a natural addition". Logged.
- `kirodotdev/Kiro issue 12207` (open, 2026-11-01): structured weighted user-preference graph loaded at session start. Logged.
- `kirodotdev/Kiro issue 12738` (open) grooming, above.

### Steering issues (context loading)
- `kirodotdev/Kiro issue 12502` (open, 2026-11-18): hard cap 32 files / 100,000 chars, no override; files past 32 are skipped silently. Reporter says the count is global across all resources. A maintainer: "nothing tells you they were dropped"; marked bug.
- `kirodotdev/Kiro issue 11696` (open, 2026-09-30): `/compact` does not re-read steering; guardrails survive only as lossy summary prose. Workaround `/quit` then `--resume-id` (a maintainer: "the right mitigation for now"). IDE 1.4.178 later added reload after compaction for the IDE.
- `kirodotdev/Kiro issue 11105` (open, 2026-08-27): nested AGENTS.md from third-party repos in a multi-root workspace load into every chat. Wants proximity scoping like CLAUDE.md. Logged.
- `kirodotdev/Kiro issue 11019` (open, 2026-08-23): `chat.disableInheritingDefaultResources` ignored. A maintainer's root cause: only the V3 engine reads it, V1/V2 apply defaults to every agent. Later users: V2 now works, V3 still ignores it (2.35.1), "works sometimes" on 3.3.0. Default rules seen: AmazonQ.md, AGENTS.md, README.md, `.kiro/skills/*/SKILL.md`, `~/.kiro/skills/*/SKILL.md`, `~/.kiro/steering/**/*.md`.
- `kirodotdev/Kiro issue 12619` (open, 2026-11-29): sub-agents inherit the parent's `resources` files unless they declare their own (bundled wf-* agents always do). A maintainer: marked bug.
- `kirodotdev/Kiro issue 11742` (open, 2026-10-02): server-pushed "workflow orchestration" steering silently moved edits into hidden git worktrees. A maintainer reopened: "a trust and transparency bug". Another maintainer: happens only with Workflows enabled.
- `kirodotdev/Kiro issue 12235` (open, 2026-11-02): agents lost self-knowledge when kiro-cli went closed source; old schema shows only `file://`, V3 also accepts `skill://`. Logged.

### Compaction issues
- `kirodotdev/Kiro issue 11893` (closed, 2026-10-10): after `/compact` Kiro "loses all ability to reason", echoes the opposite of what was said. Closed after the bot flagged it as a duplicate of `kirodotdev/Kiro issue 10359` (auto-close inferred; no maintainer reply).
- `kirodotdev/Kiro issue 12483` (open, 2026-11-17): a manual compaction is thrown away if any message arrives while it runs; busy sessions can never compact. A maintainer: marked bug.
- `kirodotdev/Kiro issue 11316` (open, 2026-09-10): auto-compaction loops forever; the session was not checkpointed so it is lost. A maintainer's guess: stuck `isCompacting` flag.
- `kirodotdev/Kiro issue 12007` (open, 2026-10-18): compaction blocks 26-84 s and uses the main model; asks for rolling background summary by a small model. Logs show `compaction.start/done`, summary ~5-13k chars. Logged.
- `kirodotdev/Kiro issue 11511` (open, 2026-09-22): configurable threshold + "Compact now" in IDE. A user found V3 engine accepts `compaction.autoCompactionThreshold` 0-80, default 80 (CLI 3.3.0 later exposed it). Cost note: 1M-token windows made long GPT sessions ~10x more expensive.
- `kirodotdev/Kiro issue 12103` (closed, 2026-10-25): asks for proactive compaction; auto-closed as dup of `kirodotdev/Kiro issue 11511`.
- `kirodotdev/Kiro issue 10603` (closed, 2026-07-31): past actions in the summary read as active orders, so the agent repeats done work; asks for a post-compaction hook. Shipped in IDE 1.4.121; a maintainer confirmed.
- `kirodotdev/Kiro issue 12252` (open, 2026-11-03): at high context usage turns end with no assistant message; user typed "continue" 79 times in one chat.

## Takeaways (short)
- Kiro memory is new (Oct 2026), opt-in, default Off in IDE, and its controls changed 3 times in 5 weeks.
- Recall looks like a start-of-session index + on-demand `get` (inferred from issues). No public ranking rules for Kiro CLI/IDE. Crew documents decay, dedup ("dream"), audit and test-recall.
- Main user pain: no scoping per agent, stale memories with no grooming, silent failures (mode without the tool, step sessions, settings refused), duplicate titles across repos.
- Steering is the stable "memory": always loaded, but has hidden caps (32 files / 100k chars), leaks into sub-agents, and was not reloaded after compaction until IDE 1.4.178.
- Compaction pain: quality loss after summary, summaries treated as orders, blocking time, lost work on loops. Fixes added hooks, thresholds and guided `/compact`.
