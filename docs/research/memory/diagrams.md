# Diagrams

All diagrams from the memory study, in one place. GitHub renders the `mermaid` blocks. Context for each is in [plan.md](plan.md) and [kiro-hands-on.md](kiro-hands-on.md).

## 1. Architecture: stores, readers, write path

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

## 2. Post-run loop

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

## 3. Project context: rules reach every host

```mermaid
flowchart TB
  OW["Owner states a rule"] --> RF["owner_rules.md<br/>dated, one line each"]
  RF --> C1["Claude seats<br/>--append-system-prompt"]
  RF --> C2["Codex seats<br/>developer_instructions"]
  RF --> C3["Seats on host 2<br/>synced read-only copy"]
  MI["memory index"] --> AR["archive<br/>not loaded"]
  MI --> TF["notes"]
```

## 4. Wiki: update only what a run changed

```mermaid
flowchart LR
  IX["docs/wiki/index.md"] --> RB["runbooks"]
  IX --> SY["systems"]
  IX --> HT["how-tos"]
  RUN["Run changed something"] --> CH{"Which pages?"}
  CH -->|"only those"| UP["Edit page<br/>+ date + source"]
  UP --> IX
```

## 5. How Kiro recalls (observed)

```mermaid
flowchart LR
  ST["Session starts"] --> IX["Index lines only<br/>global + this repo<br/>about 24,000 chars"]
  IX --> Q["User question"]
  Q --> D{"Line enough?"}
  D -->|yes| ACT["Acts on the line"]
  D -->|no| GET["Opens the body"]
  ACT -. "stale line" .-> WRONG["Old rule followed"]
```
