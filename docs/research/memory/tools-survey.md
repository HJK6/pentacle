# Tools survey: wiki, project context, learning loop

Date: 2026-12-08. Public web only, read-only. Links to other repositories' issues and PRs are written as plain text on purpose. Sources are each tool's own site, docs, changelog, README or issues. Sokudo comparison pages were not used.
"documented" = stated on the cited page. "not found" = searched the tool's own docs/changelog/README and found nothing. Nothing here is guessed.

---

## Kiro (kiro.dev, AWS)

### Wiki Engine
- No generated codebase wiki: not found (searched docs and web).
- Closest: "Generate Steering Docs" in the IDE writes three foundation files `product.md`, `tech.md`, `structure.md` into `.kiro/steering/` (documented, https://kiro.dev/docs/steering/).
- Crew "Knowledge" is a curated library you add (files, folders, allowed web hosts, Bedrock KBs), not a generated wiki. Chunked, indexed, embedded; folders re-scanned about every 5 min; hybrid search (meaning + keyword + graph legs); retrieved, never dumped whole into context. Storage path not named (documented, https://kiro.dev/docs/crew/features/knowledge/).

### Project context
- Steering: `.kiro/steering/*.md` (workspace) and `~/.kiro/steering/` (global); workspace wins on conflict. Team steering can be pushed by MDM. Inclusion modes in front matter: `always` (default), `fileMatch` (glob), `manual` (`#name`), `auto` (included when the request matches `description`). AGENTS.md supported, always included, discovered in subfolders (documented, https://kiro.dev/docs/steering/).
- Specs: `requirements.md` (or `bugfix.md`), `design.md`, `tasks.md`; Kiro updates task status; tasks run in dependency "waves" (documented, https://kiro.dev/docs/specs/). Specs are meant to be version-controlled in the repo (documented, https://kiro.dev/docs/specs/best-practices/). Exact `.kiro/specs/` path: only third-party sources, not confirmed in Kiro docs; multi-root docs say specs are read from each root's `.kiro` subfolder (documented, https://kiro.dev/docs/ide/editor/multi-root-workspaces/).
- Hooks: JSON files in `.kiro/hooks/<id>.json` (project) and `~/.kiro/hooks/` (CLI V3 global). Triggers include `PostFileSave`, `PreToolUse`, `PostToolUse`, `Stop` (with optional confirm). No learning hook described (documented, https://kiro.dev/docs/hooks/).
- CLI context: agent `resources` and `/context add` files are always loaded and cost tokens every turn; `knowledgeBase` resources / `/knowledge` are indexed and searched on demand (documented, https://kiro.dev/docs/cli/chat/context/).
- Kiro Memory (IDE + CLI): records with title, description, content; type Preference/Fact/Other; scope Global or one repository. Stored in `~/.kiro/identities/<user>/memories/` (synced) or `~/.kiro/memories/` (local). Per user, shared by IDE and CLI on the machine; optional cloud sync (KMS-encrypted). Retrieved when a memory matches the task ("Memory accessed (1)" shows in chat), not always injected. Sub-agents can read but not write parent memories. Untrusted workspaces: read only (documented, https://kiro.dev/docs/memory/, https://kiro.dev/blog/memory-in-ide-cli/).
- Kiro Crew memory, six layers under `~/.kiro/crew/workspace/memory/`: `preferences.md` (cap 4,250 chars), `projects.md` (cap 6,400), `history/` daily summaries, semantic key-value facts in SQLite (`pref.*`, `project.*`, `user.*`, cap 12,000), episodic snippets (top 8, 3,000 chars), lessons. Injected at session start: preferences, projects, recent history, lessons, semantic. Searched per message: episodic. Named extra stores via `config.json` (documented, https://kiro.dev/docs/crew/features/memory/).

### Self-improving harness
- Kiro Memory: harness "can identify useful context and create or refine a memory" while you work, including corrections and debugging findings. Off by default; modes "Use and create", "Use but don't create", "Don't use". No review step for automatic creation; "Memories do not expire"; delete in Memories view; edit only by asking Kiro in chat. Import `.jsonl` checks format, scope, secrets, duplicates (documented, https://kiro.dev/docs/memory/).
- Kiro Crew: explicit "remember X" saves a lesson at once (`learn_add`, `kirocrew learn add`); implicit corrections are extracted during history consolidation. Lessons injected as a `[Learned corrections]` block (cap 37,250 chars, max 50). Consolidation: preferences/projects every 30 messages (rewritten, not appended), history after 3 h idle. LLM-written semantic facts need confidence >= 0.8; explicit writes always win. No approval step, but an Audit tab lists every write made or refused, with edit, forget, restore (documented, https://kiro.dev/docs/crew/features/memory/).
- Decay (Crew): history tiers (full -> daily marker -> date only), deleted after 365 days; episodic score `exp(-0.03 x days_old)` (half-life about 23 days), slower for high importance; above 10,000 episodic entries the oldest low-importance ones are pruned (documented, same URL).

### Sessions / transcripts
- CLI auto-saves every turn to a local database under `~/.kiro/`, scoped per directory, UUID per session; `--resume`, `--resume-picker`, `/chat save x.zip` (documented, https://kiro.dev/docs/cli/chat/session-management/).
- CLI 2.22.0 moves older completed turns to an on-disk archive; `/transcript` and `/rewind` read it (documented, https://kiro.dev/blog/agents-run-for-days/).
- Crew: sessions survive gateway restarts; Crew log on by default; auto-compact at 70%; export/import to file; on-disk path not given (documented, https://kiro.dev/docs/crew/chat/sessions/). Compaction is not memory (documented, https://kiro.dev/docs/memory/).

---

## Sokudo (sokudo.dev)

### Wiki Engine
- Exists. "Map your entire project into living Pages and an interactive Graph", "citation-backed chapters" for architecture and modules; graph of files, dependencies and module communities; "AI agents read the same wiki" (documented, https://sokudo.dev/).
- Build: phased pipeline (scan files, map imports, analysis, review, architecture, tour, validation, publish pages), per-module token count and time, retries shown. "Update Wiki" redoes only changed modules (others marked Reused); interrupted builds resume; "Rebuild from scratch" option. Wiki lives in Settings > Context; graph has "Verified links only" and Symbols toggles (documented, https://sokudo.dev/blog/update-v1-1-2/).
- Storage location (repo folder, DB, cloud): not found. Which model builds it: not found.

### Project context
- "Set project Knowledge Base & Rules" (documented, https://sokudo.dev/). File names / storage: not found.
- Workspace memory exists. A small router model (Jev AI) decides "which wiki pages and memories a turn should start with"; a lead gets "the wiki map, workspace memory, the board, and the knowledge base" only "when its message actually needs them" (selective injection) (documented, https://sokudo.dev/blog/update-v0-15-0/).
- Agents can build on findings recorded several turns ago; teammates answer from "its record of that work" (documented, https://sokudo.dev/blog/update-v1-3-0/).
- Long guidance moved into a docs tool agents read on demand (documented, https://sokudo.dev/blog/update-v0-20-2/).

### Self-improving harness
- Background job "memory extraction" (can be assigned to the Pi agent) (documented, https://sokudo.dev/blog/update-v0-15-0/). Trigger, inputs and storage: not found.
- Context hygiene: "stale or duplicated memories, knowledge, and rules are flagged for you to confirm" (owner approval) (documented, same URL).
- Learning from corrections, decay: not found.

### Sessions / transcripts
- "History compaction is always on" (documented, https://sokudo.dev/blog/update-v1-1-2/). Queued follow-ups saved per chat; crash noted in agent transcript (documented, https://sokudo.dev/blog/update-v0-20-2/). Storage path: not found.

---

## T3 Code (pingdotgg/t3code)

### Wiki Engine
- Not found (README, docs index https://github.com/pingdotgg/t3code/blob/main/docs/README.md).

### Project context
- `t3.json` at repo root, committed to git: project actions/scripts, worktree defaults. Holds no agent instructions (documented, https://github.com/pingdotgg/t3code/blob/main/docs/user/t3-json.md).
- MCP servers and skills: `~/.t3/userdata/settings.json` (`mcpServers`, `disabledSkills`, per-project overrides); secrets go to a secret store; passed when an agent session starts (documented, https://github.com/pingdotgg/t3code/blob/main/docs/user/tools.md).
- AGENTS.md / CLAUDE.md handling by the app, memory, notes: not found. (Agents use their own native files.)

### Self-improving harness
- Not found.

### Sessions / transcripts
- SQLite: `~/.t3/userdata/state.sqlite` (V1) / `statev2.sqlite` (V2); tables `projection_threads`, `projection_thread_messages` (documented, https://github.com/pingdotgg/t3code/blob/main/docs/user/thread-migration.md).
- Event-sourced: events, projections, receipts committed in one DB transaction; bounded replay window; checkpoints as hidden git refs (documented, https://github.com/pingdotgg/t3code/blob/main/docs/internals/01_architecture.md).
- Portable handoff to another agent: budgeted history (default 16,000 tokens, `T3CODE_CONTEXT_HANDOFF_TOKEN_CAP`), keeps original request + recent turns; omitted history is fetchable on demand with a thread-reading tool (documented, https://github.com/pingdotgg/t3code/blob/main/docs/user/portable-handoffs.md).

---

## Orca (stablyai/orca)

### Wiki Engine
- Not found (README, orca.dev docs).
- Proposed, not shipped: `stablyai/orca issue 22963` "source-backed knowledge workspace" (Conversation Knowledge) built from session transcripts: summaries, claims, entities, handoff candidates with provenance (agent, session ID, cwd, link); Graph and Map views; knowledge search; only user-confirmed or tool-verified claims are passed to new agents as launch context; conflicts detected, superseded items deactivated. Status open, linked `stablyai/orca PR 22966`, no maintainer reply (documented, `stablyai/orca issue 22963`).

### Project context
- Bots: "Soul and memory are plain Markdown files you can read and edit" (documented, https://orca.dev/bots). README names `SOUL.md`, `MEMORY.md` (documented, https://github.com/stablyai/orca).
- Each bot lives in a folder on one computer; first job writes "what it's for"; memory is kept so each new chat starts without repeating (documented, https://orca.dev/docs/bots).
- Per `stablyai/orca issue 47989` (describing current behavior): `MEMORY.md` capped at 200 lines and loaded in full into every chat, plus `memory/<topic>.md` files the model must choose to open; also a journal and memory history (documented as issue text, `stablyai/orca issue 47989`).
- Journal: each closed item and its PRs written to the bot's `memory/journal/`; bots told work state lives in Items, work record and journal, not `MEMORY.md` (documented, https://github.com/stablyai/orca/releases/tag/v1.4.271, `stablyai/orca PRs 46397 and 46412`).
- Orchestration: workers get context via task `--spec`, a dispatch preamble, mail (`check`), `task-update --note` (500 chars) and `worker_done` summary (documented, https://orca.dev/docs/cli/orchestration). Shared memory across bots: out of scope, tracked in `stablyai/orca issues 47596 and 45732` (documented, `stablyai/orca issue 47989`).

### Self-improving harness
- Nightly "Memory upkeep": after a day with new chats, a bot on Claude Code or Codex tidies its memory after 3 AM when idle; you can review the changes; Undo restores `MEMORY.md`; weekly or off in settings (documented, https://orca.dev/docs/bots).
- v1.4.271 pilot Tidy-up "moves, merges and retires memory lines instead of rewriting MEMORY.md" (`stablyai/orca PR 46360`); lines removed by a status move are recorded "for salvage" (`stablyai/orca PR 46450`) (documented, https://github.com/stablyai/orca/releases/tag/v1.4.271).
- Lessons: `stablyai/orca issue 47989` says tidy-up already writes lessons into `MEMORY.md` and proposes (backlog) lessons as a separate deduped class injected with priority, a per-bot recall index (keyword then embeddings, top matches per message in a bounded block, reuse `src/main/ai-vault-search/`), ranking by relevance + importance + age (decay affects ranking, not deletion), consolidation after N turns or idle, owner toggles. Contributor reply "We're looking into this" (documented, `stablyai/orca issue 47989`).
- Approval: review of upkeep changes + Undo only (documented, https://orca.dev/docs/bots). Corrections captured directly in chat: not found.

### Sessions / transcripts
- No own copy: reads each agent's on-disk store (`~/.codex/sessions`, `~/.claude`, etc.); search by title, cwd, branch, model, preview; "Search inside sessions" index stays per computer; `orca search` CLI (documented, https://orca.dev/docs/agents/session-history).

---

## cmux (manaflow-ai/cmux, cmux.com)

### Wiki Engine
- Not found. Only `/llms.txt` and markdown variants of cmux's own docs for agents (documented, https://cmux.com/docs/changelog, 0.64.0).

### Project context
- Skills: `SKILL.md` + `references/` + `agents/openai.yaml`, installed to `~/.codex/skills` (or `--dest`); deeper files load on demand (documented, https://cmux.com/docs/skills).
- Memory, notes, AGENTS.md handling: not found (only a fix keeping OpenCode `{file:./AGENTS.md}` references loading, changelog).

### Self-improving harness
- Not found.

### Sessions / transcripts
- Snapshot JSON `~/Library/Application Support/cmux/session-<bundle-id>.json`; agent hook mapping `~/.cmuxterm/<agent>-hook-sessions.json`; resume via agent's native `--resume <id>` (documented, https://cmux.com/docs/session-restore).
- "Vault" of every agent session, recency-first (0.64.23); Conversations sidebar with searchable history across providers; global search by conversation text (0.65.1); `cmux session move` carries a Claude session's "transcript, memory and git working tree" between Mac and SSH host (0.65.0); durable agent event journal drives status (documented, https://cmux.com/docs/changelog).

---

## Superset, now Paradev (superset.sh -> paradev.com)

### Wiki Engine
- Not found. "Pages" are agent-published HTML reports/designs with version history and comments, not a wiki (documented, https://docs.paradev.com/pages.md).

### Project context
- Not found as a product feature (no memory/instructions page in https://docs.paradev.com/llms.txt).
- Managed skills written at every app launch to `~/.claude/skills/paradev/`, `~/.agents/skills/`, `~/.agents/commands/`; marker prevents overwriting user files (documented, https://docs.paradev.com/skills.md). Optional status hooks per agent (documented, https://docs.paradev.com/agent-integration.md).
- Per-workspace setup scripts, e.g. `./.paradev/setup.local.sh` (documented, https://github.com/superset-sh/superset README).

### Self-improving harness
- Not found.

### Sessions / transcripts
- Reads Claude Code / Codex saved transcripts, else the terminal's recorded output; `paradev agents read`; auto-resume after crash; "Continue with another agent" seeds last 36,000 chars of terminal context (`--context-chars`) (documented, https://docs.paradev.com/agent-sessions.md). Storage path: not found.

---

## Superconductor (superconductor.dev -> superconductor.com)

### Wiki Engine
- Not found. GitHub Wikis not supported as ticket sources (documented, https://www.superconductor.com/docs/integrations/github).

### Project context
- Repo files read as-is: `CLAUDE.md`, `AGENTS.md`, skill folders, `.mcp.json` (documented, https://www.superconductor.com/docs/migrate/from-conductor). Custom skills from repos, e.g. `[repo]/.agents/skills/qa-code-review/` (documented, https://www.superconductor.com/docs/projects/mcp-and-skills/custom-skills-from-your-repos, https://www.superconductor.com/docs/implementations/qa-checks).
- Memory only through connectors: Supermemory lets agents "save what they learn and recall it in later tickets and chats", save/forget facts, shared with other tools on that account (documented, https://www.superconductor.com/docs/integrations/connectors/supermemory). Notion/Granola/Drive as knowledge sources (documented, https://www.superconductor.com/docs/integrations/connectors).

### Self-improving harness
- Built-in: not found. Marketing line "everyone learns from what the team figures out" (documented, https://www.superconductor.com/docs), no mechanism described.

### Sessions / transcripts
- Cloud; "Each agent session is accessible by everyone on the team" (documented, https://www.superconductor.com/); most data deleted within 30 days of account closure (documented, https://www.superconductor.com/docs/security).

---

## Conductor (conductor.build)

### Wiki Engine
- Not found.

### Project context
- Durable conventions in `AGENTS.md`, `CLAUDE.md`, `.claude/commands`, skills; task details in chat or the workspace `.context` folder (gitignored; notes, handoffs, `.context/attachments/`) (documented, https://conductor.build/docs/reference/agent-behavior, https://conductor.build/docs/concepts/git-worktrees).
- Repository Settings: "General preferences" + prompt preferences (review, PR, fix errors, conflicts, branch rename); injected system prompts are viewable/editable; settings stored on the Mac, not in repo, not shared (documented, https://conductor.build/docs/reference/settings, https://conductor.build/docs/faq).
- Changelog titles: Notes tab (0.27.0), Context Directory (0.28.1) (documented, https://conductor.build/changelog; bodies not read).

### Self-improving harness
- Not found.

### Sessions / transcripts
- Local chats in `~/Library/Application Support/com.conductor.app` (+ `~/conductor`); cloud chats on Conductor servers; History pane restores archived chats (documented, https://conductor.build/docs/reference/privacy, https://conductor.build/docs/faq).

---

## Pentacle today

Source: this repo's public `main` and one deployment studied on 2026-12-08 (rounded numbers). Not a public product page.

### Wiki Engine
- None. Long detail sits in memory notes, the front-desk checkpoint and work specs.
- Closest: the `process/` kit (specs, epics, a generated catalog and `scripts/search_memory_v2.py`). In the deployment studied the catalog had not been rebuilt for weeks.

### Project context
- `AGENTS.md` and the role baselines in `process/agents/`: always loaded.
- Claude Code auto memory: public `main` turns it off for managed seats (`autoMemoryEnabled: False` in `services/chat-stream-v2/launch.py`). The deployment studied turns it on: a `MEMORY.md` index (~110 of a 200-line cap) plus topic notes, loaded whole at every session start on one host. Owner rules, learned facts and work status are mixed in one folder.
- Who sees it: Claude seats started in that folder on the main host. Seats on a second host and Codex seats do not; they only get the brief the front desk writes.
- Shared memory across hosts: [AGENT_METRICS_AND_MEMORY.md](../../AGENT_METRICS_AND_MEMORY.md) documents Syncthing for the `process/` tree.
- Long runs: the front desk appends to a checkpoint file before compaction (~800 KB, never archived). After compaction Claude Code re-injects CLAUDE.md and the memory index, and the daemon sends a capped front-desk brief ([assistant-brief.md](../../assistant-brief.md)), but not the checkpoint.

### Self-improving harness
- None built in. Any seat can write memory at any time; about 30 sessions have written.
- Leads file a done report (summary, findings, next action) but it has no memory-candidates field.
- No review, approval, log or undo for memory writes. Nothing fades or is archived. 3 duplicate pairs, about 6 index lines about finished work, about 20% of notes opened again in a later session.
- Backup only: memory pushed daily to a private repo.

### Sessions / transcripts
- Daemon session DB (SQLite) plus provider session logs on each host. Searchable by grep only; no recall index.

---

## Summary table

| Tool | Wiki | Context | Learning loop |
|---|---|---|---|
| Kiro | No (steering generator + Crew Knowledge library, retrieved) | Steering with 4 inclusion modes, AGENTS.md, specs, hooks; Memory records (global/repo, retrieved); Crew 6-layer memory, SQLite semantic + episodic search | Yes. Auto-create memories (opt-in); Crew lessons (explicit + extracted), consolidation every 30 msgs / 3 h idle, confidence gate, Audit tab, time decay |
| Sokudo | Yes. Phased build, incremental update, Pages + Graph, agents read it; storage not found | Knowledge Base & Rules, workspace memory; router loads wiki map/memory only when needed | Partial. "Memory extraction" job; stale/duplicate memories flagged for owner confirm |
| T3 Code | No | `t3.json`, settings.json MCP/skills; no memory | No |
| Orca | No (proposal, `stablyai/orca issue 22963`) | Bot `SOUL.md`, `MEMORY.md` (200 lines, always loaded), topic files, `memory/journal/` | Yes. Nightly upkeep/Tidy-up (move/merge/retire, salvage log, Undo); lessons in MEMORY.md; recall + decay proposed (`stablyai/orca issue 47989`) |
| cmux | No | Skills only | No |
| Paradev (Superset) | No (Pages = reports) | Managed skills only | No |
| Superconductor | No | Repo AGENTS.md/CLAUDE.md/skills; memory via Supermemory connector | No built-in |
| Conductor | No | AGENTS.md/CLAUDE.md, `.context` folder, repo prompt preferences | No |
| Pentacle today | No (`process/` docs and catalog; front-desk checkpoint) | AGENTS.md and role baselines always loaded; in the deployment studied a ~110-line memory index loaded whole on one host only; specs and briefs per mission | No. Any seat can write, no review, log, undo or fading |

---

## Ideas for Pentacle

- Lessons as their own always-injected block. Keep owner rules out of the memory index and inject them as a separate capped block (Kiro Crew lessons, max 50; `stablyai/orca issue 47989`). "Remember X" writes at once.
- A recall index over notes, the `process/` store and session history. Keyword first, embeddings later; top-k in a bounded block per message (Orca proposal; Kiro Crew episodic top 8). Use decay for ranking, not deletion.
- A post-run consolidation pass that edits, not rewrites: move, merge and retire lines, log removed lines, keep an Undo (Orca Tidy-up). Add an audit list of writes made or refused (Kiro Crew Audit tab), a confidence gate for model-written facts, and owner-confirm for stale or duplicate items (Sokudo).
- Split work state from durable memory. Journal each closed work item into a dated journal (Orca) so memory holds only lasting facts.
- Provenance on every derived item: session, seat, date and a link back; inject only owner-confirmed or tool-verified items (`stablyai/orca issue 22963`).
- An incremental wiki plus scoped loading: per-topic pages updated only where a run changed them (Sokudo), loaded by rule (Kiro steering modes) or by a cheap router (Sokudo).

The ranked plan built from these ideas is in [plan.md](plan.md); the reasoning is in [report.md](report.md).
