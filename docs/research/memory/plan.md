# Memory and self-improving harness: plan

Date: 2026-12-08. Built from [report.md](report.md), [tools-survey.md](tools-survey.md) and [kiro-hands-on.md](kiro-hands-on.md). All diagrams are also in [diagrams.md](diagrams.md).

## Three layers

Kiro, Kiro Crew and Sokudo all split memory the same way. The plan copies that split: project context, a wiki engine, and a self-improving harness.

| Layer | What it holds | Loaded how | Today on `main` |
|---|---|---|---|
| Project context | Owner rules (must follow) and short learned facts | Rules always; facts as a short index, bodies on demand | `AGENTS.md` and role baselines always loaded. Claude's auto memory is off for managed seats. Notes in `process/` are found by search only |
| Wiki engine | A `docs/wiki/` folder in git, like an orchestrator repo's docs folder: `index.md` linking `runbooks/`, `systems/`, `how-to/` (optionally `decisions/`). Each page dated, with a source line | Read on demand from `index.md`; a run updates only the pages it changed | No wiki. Long detail sits in notes, specs and checkpoints |
| Self-improving harness | Turns finished runs into better context, with the owner approving rules | After each run, plus a weekly review | None. No candidates in the done report, no single writer, no log |

## Architecture

```mermaid
flowchart LR
  subgraph SIH["Self-improving harness"]
    S["Seat finishes a run<br/>done report with memory_candidates<br/>(report_payload_v1.py)"] --> W["Front desk<br/>the only writer<br/>apply_memory_candidate.py"]
    W -->|proposed rule| OK{"Owner OK?<br/>prompt ask"}
    LOG[("memory_log.jsonl")]
  end
  subgraph PC["Project context (PENTACLE_MEMORY_ROOT)"]
    RULES["docs/rules/owner_rules.md<br/>max 50"]
    IDX["catalog/memory_index.md<br/>max 150 lines"]
    NOTES["docs/personal/*.md"]
    ARCH["retired notes<br/>status: historical, not indexed"]
  end
  subgraph WE["Wiki engine: docs/wiki/ in git, like an orchestrator repo's docs folder"]
    WIDX["index.md<br/>links every page"]
    RB["runbooks/"]
    SY["systems/"]
    HT["how-to/"]
    DC["decisions/<br/>(optional)"]
    WIDX --> RB
    WIDX --> SY
    WIDX --> HT
    WIDX --> DC
  end
  W -->|every write| LOG
  OK -->|approved| RULES
  W -->|learning| NOTES
  W -->|"long detail: only pages the run changed,<br/>each dated, with a source line"| WIDX
  W -->|retire| ARCH
  NOTES -->|generate_catalog.py| IDX
  RULES -->|launch.py injects| H1["Claude + Codex seats<br/>host 1"]
  IDX -->|launch.py injects| H1
  NOTES -.->|search| H1
  WIDX -.->|read on demand| H1
  RULES -.->|read-only sync| H2["Seats on host 2"]
  IDX -.->|read-only sync| H2
```

New: `owner_rules.md`, `memory_index.md`, `docs/wiki/`, `memory_log.jsonl`, `apply_memory_candidate.py`. All stores live in the memory root, a private copy of `process/`. Solid lines are loaded or written; dotted lines are read on demand or synced read-only.

## The post-run loop

```mermaid
flowchart TB
  D["Lead done report<br/>memory_candidates"] --> K{"Candidate"}
  K -->|"learning, owner said or verified"| M["Update or add a note<br/>marked agent-written"]
  K -->|"learning, guess"| R["Weekly review page"]
  K -->|"proposed rule"| A["Ask the owner<br/>agent-orch prompt ask"]
  K -->|"project status"| WI["Work item, not memory"]
  A -->|approve| RU["owner_rules.md"]
  A -->|reject| X["Logged, not saved"]
  R -->|tick| M
  M --> L[("memory_log.jsonl")]
  RU --> L
  X --> L
```

## Work items, in ship order

Each item names where it lives on `main` and has one test written as something a seat can or cannot do (the format from `stablyai/orca issue 47989`). "(new)" marks a file that does not exist yet.

1. `Project context` **Owner rules file, loaded by every seat.** A capped `agent-rules` document (`role: all`) at `docs/rules/owner_rules.md` in the memory root, template in `process/templates/`. Injected in `services/chat-stream-v2/launch.py` (`_claude_command` via `--append-system-prompt`, `_codex_command` via `developer_instructions`). `process/scripts/validate_memory_v2.py` refuses more than 50 rules or an undated rule.
   Test: a fresh Claude seat and a fresh Codex seat, with nothing in the brief, both refuse an action the rules file forbids, and still do after `/compact`.
2. `Project context` **Generated memory index, loaded at launch.** `process/scripts/generate_catalog.py` writes `catalog/memory_index.md` (new): one line per active note, rules excluded, at most 150 lines and 20 KB. `launch.py` injects it after the rules. The validator fails a summary over 120 characters.
   Test: a seat answers from a note's summary without opening the note; the validator fails a 151-line fixture.
3. `Self-improving harness` **Memory candidates in the done report.** Optional `memory_candidates` in `services/_shared/report_payload_v1.py` (`kind`, `text`, `source`, `scope`), `--memory-candidates` on `agent-orch report` in `services/agent-orch/agent_orch/cli.py`, one line in `process/agents/lead_baseline.md`.
   Test: a lead can file two candidates; a candidate missing `source` is refused.
4. `Self-improving harness` **One writer and a memory log.** `process/scripts/apply_memory_candidate.py` (new), run by the front desk only: update an existing note (found with `search_memory_v2.py`) or add one from `process/templates/document.md`, and append to `memory_log.jsonl`. A proposed rule goes through `agent-orch prompt ask`. A Write/Edit guard for the memory root sits next to `services/chat-stream-v2/tools/search_root_guard.py` and is wired through `CLAUDE_SEAT_SETTINGS` in `launch.py`. That setting applies to every Claude seat, so the hook allows only the seat whose `PENTACLE_STREAM_ID` is the current front-desk binding. Codex seats have no such hook and rely on the rule in `process/agents/lead_baseline.md`.
   Test: a lead cannot write into the memory root; the same rule from two seats gives one note and two log lines; a proposed rule is in no prompt until approved.
5. `Self-improving harness` **Weekly review scan, propose only.** `process/scripts/memory_review.py` (new, based on [tools/memory_scan.py](tools/memory_scan.py)): one page of at most 10 items (duplicates, closed or superseded work still active, notes untouched for 90 days, guesses, rules waiting). Applies are small edits after a saved copy. A retired note gets `status: historical` and drops out of `memory_index.md`; the file stays. Includes the three Kiro checks below.
   Test: on a fixture with a duplicate pair, a stale summary and a wrong-scope note, the scan lists all three and changes no file; one undo restores the index byte for byte.
6. `Wiki engine` **Wiki folder.** `docs/wiki/index.md` plus a page template in `process/templates/`; pages are `type: reference` with a date and source line, accepted by `generate_catalog.py` and `validate_memory_v2.py`.
   Test: a fresh lead finds a runbook from the wiki index without being given the path; after a run, only the touched page has a new date.
7. `Project context` **Short checkpoint after compaction.** A `SessionStart` hook (matcher `compact`) in `CLAUDE_SEAT_SETTINGS`, front desk only, prints `checkpoint/current.md` from the memory root (new, 8 KB max). Older text moves to `checkpoint/archive/` and is never loaded. Separate from the 6 KB daemon brief in `services/chat-stream-v2/assistant_brief.py`, which reads no checkpoint file.
   Test: after a forced compaction the front desk answers 5 questions on standing directives and open seats without opening the archive.
8. `Project context` **Read-only copy on a second host.** No code: the Syncthing Receive Only setup in [AGENT_METRICS_AND_MEMORY.md](../../AGENT_METRICS_AND_MEMORY.md), with item 1 injecting the copied rules.
   Test: a rule approved on host 1 reaches a new host-2 seat after the next sync, and host 2 cannot change it.
9. `Project context` **Keyword recall per prompt, measure first.** A `UserPromptSubmit` hook in `CLAUDE_SEAT_SETTINGS` runs `process/scripts/search_memory_v2.py` and prints the top 3 summaries. No embeddings. Age lowers rank, never removes. Build only if item 2's index proves too small.
   Test: a seat answers about a note not in the loaded index without opening the note first.

## Three checks from the Kiro hands-on study

Kiro failed each of these in our test runs ([kiro-hands-on.md](kiro-hands-on.md)). Item 5 turns each into a check.

| Rule | Kiro failure we saw | Check |
|---|---|---|
| When a note's body changes, rewrite its index line in the same edit | Body said the new rule, the index line kept the old one, a later session followed the old one | Flag a note whose `summary` disagrees with its body |
| When the owner overrules a note, keep the old rule as one dated line | The rule was overwritten in place with no history | An overruled rule sets `superseded_by` and keeps a "was X until DATE" line |
| Store a note at the scope the owner said; never widen it | A "this repo only" rule was saved as global and then followed in another repo | Flag a note whose body says "only for X" with no matching `repos` or `machine` field |

## Not planned

Embeddings or a vector store, saving without review, two-way sync, deleting notes. Reasons in [report.md](report.md), section 10.
