# Kiro CLI memory engine: behaviour notes

Behaviour observed on a local install of Kiro CLI 3.9.0 (built 2026-12-07): what the memory tool accepts and returns, what a session is given at start, and what the local store holds after each run. The engine is proprietary; this file describes behaviour only and quotes nothing beyond a few words. "Inferred" marks our reading where the behaviour is not stated directly.

The live test that checks these notes is [kiro-hands-on.md](kiro-hands-on.md).

## 1. The tool the model sees

- One built-in tool, `memory`, with five commands: list, get, add, update, delete. No search command and no vector query.
- Inputs: a title (short dash-slug), a one-line description, a Markdown body, a type (`USER_PREFERENCE` or `SEMANTIC`), and on add an optional path inside a repo (no path means Global). Update can rename, replace the body, or (in the local-store mode) do an exact find-and-replace on part of the body.
- A `SEMANTIC` (fact) memory must belong to a repo. Only preferences can be Global.
- What the tool description asks the model to save, paraphrased: how the user wants things done (preferences, corrections, conventions), and context about them or their projects that is not in project files or docs. Conclusions from investigation only when they stay useful and would be costly to find again.
- What it asks the model not to save: one-off requests, anything already in steering or docs (a copy would go stale), session history and task progress, secrets and sensitive personal data. It says writing nothing is the default when value is unclear.
- Before writing, the model is told to check the index, stop if the fact is already there, update an existing memory on the same subject, and add only when nothing covers it. Two memories with the same information should be merged.
- The title and description are all a future session sees in the index, so the description is meant as a retrieval trigger, not a short copy of the body.

## 2. What is loaded at session start

- Once per session, a "Memory" block is placed in the first context message (inferred: not in the system prompt).
- It is an index: one line per memory with type, title and description. No bodies.
- It holds Global memories plus memories for the repos in the workspace. Other repos appear only as a scope name and a count.
- Budget about 24,000 characters for the whole index, with up to a third kept for preferences and a reserve for repo sections.
- Order: newest first, then reordered by the quality score (section 5).
- The block tells the model the index is a snapshot from session start, that memories can be out of date, and that current files and the user's latest instruction win.
- If building the index takes longer than about one second, the session starts without it.
- Recall is model-driven: the model reads the index and calls `get` when a description looks relevant. There is no separate recall instruction and no per-message retrieval.
- `list` leaves out memories already shown in the index.
- Embeddings: none on the memory path (inferred from what we observed: the index is a database query plus a character budget, and lookup is by title).
- Title lookup is case-insensitive and whitespace-collapsed. Several hits give an "ambiguous title" error.

## 3. How memories are created

Two paths.

1. **Inline.** The main agent calls add or update when its tool description says to. In supervised mode this may need tool approval (inferred).
2. **Background extraction.** A hidden sub-agent reviews the conversation:
   - Runs after a successful top-level turn, once about 10 new messages have built up since the last pass.
   - Waits for about 45 seconds of quiet first, repeating up to a ceiling. It runs anyway if the backlog reaches about 30 messages or the ceiling is hit.
   - Only one pass per session at a time. A newer one replaces an older one.
   - Sees the whole conversation. Only the memory tool can run.
   - Uses the same model as the session. At most a few model turns per pass, with a write quota.
   - Its bar, paraphrased: durable (true well after the session), useful later, non-obvious, grounded in what the user said or what was verified, actionable, and standalone (no branch names, commit ids or ticket ids). When updating, keep all other still-valid facts and do not replace general guidance with the latest incident. If nothing qualifies, change nothing.
   - It also sees memories changed since session start (including by other sessions), and is told to list a scope before adding when that scope was only partly shown.
   - It ends with a short report of which memories the main agent actually applied. That report feeds the quality score.

## 4. Updates and duplicates

- No similarity check, no automatic merge. De-duplication is left to the model through the prompt.
- Adding a second memory with an existing title is not blocked (inferred). Later get, update or delete by that title gives an "ambiguous title" error.
- Every change to type, scope, title, description or body bumps a revision number. The partial-edit mode checks the revision the model read, so a stale edit fails.
- When the revision changes, that memory's use counters reset to zero.
- Update cannot move a memory to another scope.
- Delete is explicit, plus eviction at the cap (section 5).

## 5. Limits, quality and the 1,000 cap

- Field limits: title up to 64 characters (letters, digits, dashes), description up to 250, body up to 20,000. Oversize writes are rejected, not cut.
- Write quota per background pass (about 100 writes). Failed writes do not count.
- Secret scan on every write, using a set of open-source leak-detection rules, after normalising the text. It also checks fields joined together, to catch a token split across fields. The block message tells the model not to rebuild the secret in pieces or encoded forms.
- Quality score from 0 to 100 per memory, described roughly:
  - Mostly from "observed use": the background pass reported that the memory was applied in an answer or action. This weight fades with a half-life of about 365 days.
  - A little from reads (`get` calls), fading with a half-life of about 90 days since the last read.
  - A little from a recent edit, fading with a half-life of about 90 days.
  - Use is only credited if the memory was actually shown (in the index or by `get`) at that revision, and at most once per session.
- The score orders the index and picks the eviction victim.
- Cap of 1,000 memories (Global plus repo). At the cap, a local store may evict one memory to make room, only when automatic learning is on, and only a fact (never a preference) that has been tracked for at least about a week and has a very low score. Lowest score goes first, ties to the oldest. Otherwise the add is refused and the user is told to delete one.

## 6. Scopes

- A memory is Global or belongs to one repo, named like `repo:github/<owner>/<repo>`.
- The repo comes from the git `origin` remote: walk up to find `.git` (worktrees of one repo share a scope), read the remote URL, parse it. Known hosts map to short provider names.
- No remote or no git: a path-scoped add fails. In our live run the error suggested storing the memory globally, and the model did so (see run r6 in [runs.md](runs.md)).
- The index shows the repos found in all workspace folders.

## 7. Sub-agents and untrusted workspaces

- Sub-agents can list and get, but not add, update or delete. They are told to put what they would have saved in their reply to the main agent. The background extraction agent is the exception.
- Read-only memory mode refuses all writes until a new session.
- In an untrusted workspace every write is refused and the background pass is skipped. Reading still works (inferred), unless a policy withholds the index.

## 8. Expiry and staleness

- No time-to-live and no scheduled clean-up. Nothing expires by age alone.
- Age only lowers the score (section 5), which changes index order and the eviction pick.
- Staleness is handled by prompt text only: the index is a snapshot, and stored facts should be checked against current sources.

## 9. Settings and defaults

- Local settings: memory mode (disabled, read-only, read-write) and background learning (on or off). On a free account memory is off until the user turns it on.
- Read-write plus background learning gives automatic extraction and automatic eviction. Read-write without it gives the tool and the index only. Read-only gives the index plus get and list.
- Quality scoring appeared to be on whenever memory was on.
- Account sync is opt-in (see Kiro's memory docs). With sync on, the tool does not offer partial edits, and the cloud store refuses adds at the cap instead of evicting.
