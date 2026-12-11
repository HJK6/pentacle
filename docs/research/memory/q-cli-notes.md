# Amazon Q Developer CLI: how it built context (Kiro CLI predecessor)

Source: `aws/amazon-q-developer-cli` (https://github.com/aws/amazon-q-developer-cli), Apache-2.0 / MIT, archived. Read at commit 15cc8f3c (2026-04-23).
File and line references below point into that commit. The short quoted prompt in section 3 is from that open-source code.
Workspace version: 1.19.7 (Cargo.toml:11). Kiro CLI 1.20.0 shipped next (2025-11-17), closed source.
README says the project is unmaintained and moved to Kiro CLI.

Paths below are relative to `crates/chat-cli/src/` unless they start with `crates/`.
Date of this study: 2026-12-08.

## 1. Where context comes from

### Files and folders
- Workspace dirs (relative to cwd): `.amazonq/cli-agents`, `.amazonq/prompts`, `.amazonq/mcp.json`, `.amazonq/cli-todo-lists`, `.amazonq/.subagents`. util/paths.rs:46-50.
- Workspace rules glob: `.amazonq/rules/**/*.md`. util/paths.rs:51.
- Default agent resources: `file://AmazonQ.md`, `file://AGENTS.md`, `file://README.md`. util/paths.rs:54.
- Global dirs (under ~): `.aws/amazonq/cli-agents`, `prompts`, `mcp.json`, `cli-checkouts` (shadow git repo), `.cli_bash_history`, `global_context.json`, `profiles`, `knowledge_bases`. util/paths.rs:59-66.
- SQLite store: `<data_local_dir>/amazon-q/data.sqlite3` (macOS: ~/Library/Application Support/amazon-q). util/paths.rs:327-331.

### Agent config ("resources")
- Agent JSON fields: `prompt` (treated like a system prompt), `mcpServers`, `tools`, `toolAliases`, `allowedTools`, `resources`, `hooks`, `toolsSettings`, `useLegacyMcpJson`, `model`. cli/agent/mod.rs:140-180.
- Built-in default agent `q_cli_default` (cli/agent/mod.rs:74). Its resources = the 3 default files + the rules glob. cli/agent/mod.rs:197-201.
- Only `file://` resources are used. Anything else is silently ignored. chat/context.rs:107-113. docs/agent-format.md:277 says "Currently, only file resources are supported".
- Agent lookup by name: workspace `.amazonq/cli-agents/<name>.json` first, then global. cli/agent/mod.rs:341-356.
- When a workspace agent and a global agent share a name, the workspace one wins and the global one is dropped with a warning "Using workspace version". cli/agent/mod.rs:677-698.
- Legacy "profiles" + `global_context.json` (older Q CLI) are migrated into agents. The global one becomes `migrated_agent_from_global_context`. cli/agent/legacy/mod.rs:36-140.

### How a path or glob is expanded
- `~` is expanded. Relative paths resolve against the current cwd. chat/context.rs:291-307.
- Glob chars `* ? [` trigger glob expansion; only files are added. chat/context.rs:313-339.
- A plain directory adds its files, not recursive. chat/context.rs:346-355.
- Each file is read whole as a string. No per-file truncation. chat/context.rs:377-382.
- Results are sorted by filename and de-duplicated by filename. chat/context.rs:197-206.
- Files are re-read on every request (no cache). The code has a TODO "Cache this return". chat/conversation.rs:799-803, 821-822.

### `/context` command (session layer)
- `/context add|rm|clear|show [--expand]`. chat/cli/context.rs:36-65.
- `/context add` only adds to the session (`ContextFilePath::Session`). It does not write the agent file. chat/context.rs:132-159.
- `/context add` fails when the path or glob matches nothing, unless `--force`. chat/context.rs:134-146.
- `/context show` prints an estimated token count per file and warns which files will be dropped. chat/cli/context.rs:182-256.

### Token limits for context files
- Token estimate = chars / 4, rounded to tens. chat/token_counter.rs:78-93.
- Default context window = 200,000 tokens when the model is unknown. chat/cli/model.rs:199-205.
- Context-file budget = 75% of the model context window. chat/context.rs:263-267.
- Over budget: files are sorted largest first, and any file that would push the total over the budget is dropped whole. chat/util/mod.rs:168-182. (So a huge file goes first; if it alone exceeds the budget it is dropped and smaller ones fill in.)
- Dropped files are not truncated. The user sees "Some context files are dropped due to size limit, please run /context show". chat/conversation.rs:520-531.
- Other hard caps: tool response 400,000 chars, user message 400,000 chars, history 10,000 messages. chat/consts.rs:6, 9, 12.

### How it is injected
- There is no system prompt parameter in this API. Context goes into one fake user message plus one fake assistant reply at the start of history. chat/conversation.rs:804-865. (The new crate says this directly: "We use context messages since the API does not allow any system prompt parameterization." crates/agent/src/agent/mod.rs:1716-1730.)
- Order inside the fake user message (chat/conversation.rs:811-848):
  1. Latest /compact summary (if any), wrapped in `--- CONTEXT ENTRY BEGIN/END ---` (headers at chat/conversation.rs:88-89).
  2. All kept context files, each as `[<full path>]\n<content>`.
  3. agentSpawn hook output.
  4. `Follow this instruction: <agent prompt>`.
- Fake assistant reply text: "I will fully incorporate this information when generating my responses, and explicitly acknowledge relevant parts of the summary when answering questions." chat/conversation.rs:853.

## 2. Hooks

Definitions: cli/agent/hook.rs. Runner: chat/cli/hooks.rs.

- Triggers: `agentSpawn`, `userPromptSubmit`, `preToolUse`, `postToolUse`, `stop`. cli/agent/hook.rs:15-26.
- Fields: `command`, `timeout_ms` (default 30,000), `max_output_size` (default 10 KB), `cache_ttl_seconds` (default 0), `matcher` (glob on tool name). cli/agent/hook.rs:9-11, 53-77.
- Matcher supports `*`, `@builtin`, MCP server patterns. chat/cli/hooks.rs:56-80.
- Input: JSON on stdin with `hook_event_name`, `cwd`, plus `prompt` when there is one, plus `tool_name`, `tool_input`, `tool_response` for tool hooks. The prompt is also put in env `USER_PROMPT` (control chars stripped, cut to 4,096). chat/cli/hooks.rs:301-321, 381-384.
- Output: stdout when exit 0, stderr otherwise. Output over the limit is cut and gets " ... truncated". chat/cli/hooks.rs:51-52, 337-357.
- Timeout: error "command timed out after N ms". chat/cli/hooks.rs:298, 357.
- Non-zero exit prints a red warning line with the stderr. chat/cli/hooks.rs:197-215.
- Caching: only exit-0 runs are cached. `agentSpawn` output never expires (runs once per session). Other triggers expire after `cache_ttl_seconds` (0 = no cache). chat/cli/hooks.rs:111-145, 245-260.

What each trigger can do:
- agentSpawn: output goes into the start-of-history context message, with the header "...You must follow any requests and consider all of the information in this section for the entire conversation". chat/conversation.rs:580-592, 1093-1119.
- userPromptSubmit: output is attached to that user message as `additional_context` (same header without "for the entire conversation"). chat/conversation.rs:594-607.
- preToolUse: exit 0 = nothing. Exit 2 = block the tool; stderr goes back to the model as a tool error "PreToolHook blocked the tool execution: ...". Other exit = warning only. chat/mod.rs:3389-3440.
- postToolUse: runs with `tool_response`. Output is not used ("We don't support processing the PostToolUse hook output yet"). chat/mod.rs:2759-2771.
- stop: runs when the assistant finishes a reply. Output ignored. chat/mod.rs:3250-3261.
- Only exit-0 output is injected. chat/conversation.rs:1094-1100.

## 3. Compaction (/compact)

Command: chat/cli/compact.rs. Core: chat/conversation.rs:630-741 and chat/mod.rs:968-1033, 1489-1770.

### Trigger
- Manual: `/compact [custom prompt] [--show-summary] [--messages-to-exclude N] [--truncate-large-messages true --max-message-length N]`. chat/cli/compact.rs:40-55.
- Automatic: only when the service returns `ContextWindowOverflow`. There is no percentage threshold. chat/mod.rs:988-1033.
- Turn off auto with setting `chat.disableAutoCompaction`. chat/cli/compact.rs:31-32; database/settings.rs:129.
- Warning only (no action) when estimated chars >= context window x 4: "This conversation is getting lengthy... please use /compact". chat/conversation.rs:880-890; chat/mod.rs:3654-3670.

### Summarization prompt (default, verbatim, chat/conversation.rs:664-681)

    [SYSTEM NOTE: This is an automated summarization request, not from the user]

    FORMAT REQUIREMENTS: Create a structured, concise summary in bullet-point format. DO NOT respond conversationally. DO NOT address the user directly.

    Your task is to create a structured summary document containing:
    1) A bullet-point list of key topics/questions covered
    2) Bullet points for all significant tools executed and their results
    3) Bullet points for any code or technical information shared
    4) A section of key insights gained

    5) REQUIRED: the ID of the currently loaded todo list, if any

    FORMAT THE SUMMARY IN THIRD PERSON, NOT AS A DIRECT RESPONSE. Example format:

    ## CONVERSATION SUMMARY
    * Topic 1: Key information
    * Topic 2: Key information

    ## TOOLS EXECUTED
    * Tool X: Result Y

    ## TODO ID
    * <id>

    Remember this is a DOCUMENT not a chat response.
    FILTER OUT CHAT CONVENTIONS (greetings, offers to help, etc).

- With a custom prompt it adds "IMPORTANT CUSTOM INSTRUCTION: <text>" and "The custom instruction above modifies what to prioritize." chat/conversation.rs:637-660.
- If an older summary exists it is appended with "This summary contains ALL relevant information from our previous conversation ... YOU MUST be sure to include this information when creating your summarization document." So summaries roll forward. chat/conversation.rs:684-692.
- The summary request gets only a dummy tool, so the model cannot call tools. chat/conversation.rs:706-717.

### What is kept
- `messages_to_exclude` newest pairs are kept as real history; everything older is replaced by the summary. Default 0 (nothing kept). chat/cli/compact.rs:93-101; chat/conversation.rs:698-699, 732-741.
- The summary is stored in `latest_summary` and re-injected at the top of every later request with "YOU MUST reference this information ... explicitly acknowledge specific details from the summary". chat/conversation.rs:811-818.
- Context files and hooks are re-read every request, so they survive compaction as real files (not as summary prose).
- If a user message was pending (auto case), it is re-sent after compaction. chat/mod.rs:1704-1709.

### Retry ladder when the summary request itself overflows (chat/mod.rs:1599-1646)
1. History of 2 or fewer pairs: truncate each user message to 25,000 chars.
2. Otherwise: first exclude the newest 1 pair from summarization.
3. Then truncate large messages to 25,000.
4. Then fail with "Your conversation is too large to continue" and suggest /compact, /usage, /clear. chat/mod.rs:968-987.

### History truncation without a summary
- If `history.len() * 2 > 10000 - 6`, the oldest pairs are dropped up to the next plain user message. If none exists, history is cleared and a pending tool result becomes "The conversation history has overflowed, clearing state". chat/conversation.rs:1121-1160.
- Tool-use invariants: unknown or ambiguous tool names in history are replaced with a dummy. chat/conversation.rs:465-479.

## 4. Knowledge base (/knowledge and the `knowledge` tool)

- Experimental. Off unless the Knowledge experiment / `chat.enableKnowledge` is on. chat/tools/knowledge.rs:91-93; chat/tool_manager.rs:727-729; database/settings.rs:29-30, 103.
- Tool description: "Store and retrieve information in knowledge base across chat sessions. Provides semantic search capabilities for files, directories, and text content." chat/tools/tool_index.json:249-251.
- Commands: show, add, remove, clear, search, update, status, cancel. `add` takes `name` + `value`; value can be a path or plain text ("otherwise it's treated as text"). chat/tools/tool_index.json:255-297.
- The model decides when to call `search`. Results come back as a tool result. Nothing is auto-injected each turn (inferred from code path chat/tools/knowledge.rs:427-428).
- Storage: per agent, under `~/.aws/amazonq/knowledge_bases/<agentName>_<hash of agent file path>`. util/knowledge_store.rs:23-49.
- Settings: `knowledge.defaultIncludePatterns`, `knowledge.defaultExcludePatterns`, `knowledge.maxFiles`, `knowledge.chunkSize`, `knowledge.chunkOverlap`, `knowledge.indexType`. database/settings.rs:31-42, 104-109.
- Defaults (crates/semantic-search-client/src/config.rs:84-97): chunk 512, overlap 128, 5 results, model `all-MiniLM-L6-v2`, 30 s timeout, max 10,000 files. Model files can be fetched from a hosted AWS URL.
- Index types (crates/semantic-search-client/src/embedding/trait_def.rs:10-38):
  - `Best` = all-MiniLM-L6-v2 embeddings (384 dims) run locally with Candle. Default except Linux ARM.
  - `Fast` = BM25 keyword index, no embeddings. Default on Linux ARM.
- Vector index = HNSW with cosine distance (M 16, ef_construction 100). crates/semantic-search-client/src/index/vector_index.rs:28-37. BM25 index in index/bm25_index.rs.
- Chunking is by whitespace words, not tokens: window of chunk_size words, step chunk_size - overlap. crates/semantic-search-client/src/processing/text_chunker.rs:14-34.
- Contexts can be persistent (saved to disk) or volatile. crates/semantic-search-client/src/client/async_implementation.rs:46, 112, 309.
- Indexing runs as background jobs with status and cancel.

## 5. Save, resume, checkpoints

- Auto-save: after every assistant reply, the whole ConversationState is written as JSON to SQLite table `conversations`, keyed by the cwd path. One conversation per directory. chat/conversation.rs:414-422; database/mod.rs:384-411.
- `q chat --resume`: loads the conversation for the cwd, skips it if history is empty, and auto-sends "In a few words, summarize our conversation so far." chat/mod.rs:718-730.
- `/save <path> [-f]` and `/load <path>`: plain JSON export/import of the state. chat/cli/persist.rs:20-75.
- Saved state includes history, transcript (capped at 10,000 lines), session context paths, latest summary, model, file line tracker, checkpoints, tangent state. chat/conversation.rs:106-151, 903-907.
- Checkpoints: a shadow bare git repo (`~/.aws/amazonq/cli-checkouts`) snapshots workspace files per turn; restore also resets history to the snapshot. chat/checkpoint.rs:35-47, 85-115; chat/conversation.rs:911-922.
- Tangent mode: stashes main history and summary, lets you side-chat, then restores. chat/conversation.rs:149-166, 233-255.

## 6. New `crates/agent` rewrite (in-progress code in the same repo)

- Same context-message idea: agent prompt, agentSpawn hooks, resources, each in CONTEXT ENTRY blocks. crates/agent/src/agent/mod.rs:1716-1793.
- Resource files are cut at 10 KB each with "...truncated" (not dropped). crates/agent/src/agent/consts.rs:8; mod.rs:1910-1950.
- Default resources now include the rules glob directly. crates/agent/src/agent/agent_config/definitions.rs:178-181.
- Compaction: same summary prompt; truncation default 25,000; `ConversationSummary` keeps the summarized state, an id and a timestamp (a snapshot, so the original is not lost). crates/agent/src/agent/compact.rs:19-20, 134+; types.rs:86-108.
- In this snapshot, a ContextWindowOverflow just errors the turn; auto-compaction is not wired yet. crates/agent/src/agent/mod.rs:864-872. (Inferred: this rewrite became the Kiro CLI V2/V3 engine; Kiro's changelog later adds threshold auto-compaction.)

## 7. Precursors to "memory"

- No memory feature exists in this code. No "memory" store, no learn/recall step. (grep for memory/memories finds only RAM/OOM text.)
- Closest pieces:
  - `knowledge` tool with free-text `add`: the model can save notes that persist across sessions per agent and search them later. This is the clearest precursor (opt-in, experimental).
  - Always-loaded files: AmazonQ.md / AGENTS.md / README.md / `.amazonq/rules/**/*.md`. Users wrote "memory" by hand into these.
  - agentSpawn hooks: a script can print any notes file into context once per session.
  - Rolling /compact summary: carries facts forward inside one conversation only.
  - Per-directory auto-saved conversation + `--resume` summary prompt.
  - TODO lists saved in `.amazonq/cli-todo-lists`; the summary prompt must keep the TODO ID so work can resume. chat/mod.rs:3825-3843.
- Gaps that Kiro later filled (see [kiro-changelog-and-issues.md](kiro-changelog-and-issues.md)): no automatic learning, no global vs repo scope for notes, no dedup, no compaction threshold, steering not re-sent after summary (Q CLI did re-send files every turn, Kiro V3 had to add a reload).
