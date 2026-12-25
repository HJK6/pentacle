# Study brief: the questions we set out to answer

Date: 2026-12-08. This is the brief the research lead worked from, cleaned for this repo.

## Goal

Learn how Kiro does agent memory and turn it into a short, ranked list of changes that make Pentacle memory keep getting better over time.

## Known pain points going in

- Notes pile up and go stale.
- Leads only learn a rule if the front desk puts it in their brief.
- Duplicate notes exist.
- Nothing checks that a note is still true.

## Questions

1. What does Kiro memory store, when does it save, how does it recall, and what does it never do? (Docs first, then a hands-on test.)
2. How does Kiro keep rules the user states apart from things the agent learns?
3. What does Kiro Crew, the multi-agent product, add: layers, consolidation, fading, audit?
4. How does memory hold up for agents that run for days, and across compaction?
5. How does memory reach other surfaces (a second machine, a web sandbox, sub-agents)?
6. What do two open Orca proposals (`stablyai/orca issue 22963`, `stablyai/orca issue 47989`) suggest for a fleet of bots with our exact shape?
7. How does Sokudo's post-run loop (save a learning or propose a rule, user approves) compare with ours?
8. How do seven other agent tools handle a wiki, project context and a learning loop? (See [tools-survey.md](tools-survey.md).)
9. Which of our own numbers back or refute the pain points? (See [tools/memory_scan.py](tools/memory_scan.py).)

## Sources given

- https://kiro.dev/docs/memory/ , https://kiro.dev/blog/memory-in-ide-cli/ , and the Kiro pages they link (steering, specs, hooks, compaction)
- https://dev.to/bhatiagirish/kiro-memory-give-your-ai-coding-assistant-a-memory-5i8
- https://kiro.dev/docs/crew/features/memory/
- https://kiro.dev/blog/agents-run-for-days/
- https://builder.aws.com/content/3LkwXOPYzOzt8Q5lBBdrMT3N22r/i-stopped-re-explaining-my-repo-to-kiro-heres-how-memory-works-in-the-ide-cli-and-web
- The two Orca proposals above (read only)
- Sokudo comparison pages: https://sokudo.dev/compare/t3code/ and the five sibling pages

## Deliverable

A report ([report.md](report.md)) with: what Kiro does, a side-by-side with Pentacle, and 5 to 8 proposals ranked by value, each with effort, risk, a first step and a test. Plain, short writing.

## Rules the study followed

- Research only. No memory file, process file or index was changed during the study.
- Public web only for other tools. Nothing posted to any other project.
- No secrets in files or reports. The daemon's session databases were not opened.
