# Kiro hands-on: the runs

All runs used Kiro CLI 3.9.0, model `claude-haiku-4.5`, memory on ("use and create new memories", sync off). Findings are in [kiro-hands-on.md](kiro-hands-on.md). Scripts are in [kiro-tools/](kiro-tools/README.md).

Repos (local, throwaway, never pushed):
- **repo 1**: a small invoice module with a placeholder `origin` remote.
- **repo 2**: a small calc module with a different placeholder remote.
- **no-remote**: a git repo with no `origin`.

Runs are listed in the order they ran. "s" = save, "r" = recall, "d" = duplicates, "st" = steering, "x" = casual fact. Headless runs used `--no-interactive`; s4, s5 and x1 were interactive.

| Run | Repo | What was asked | What happened | Credits |
|---|---|---|---|---|
| s1 | repo 1 | Add `total_with_tax(rate)` with a test and run tests | Wrote float code. No memory | 0.19 |
| s2 | repo 1 (resumed) | Correction: money never float, use Decimal, round half up | Fixed the code. No memory. A correction alone did not save in a short headless turn | 0.14 |
| s3 | repo 1 (resumed) | Correction plus "remember it": run tests with `make test` | Saved `run-tests-with-make`, and unasked also saved the Decimal rule from s2. Both repo-scoped preferences | 0.08 |
| s4 | repo 1 | New session: "add a discount method", plus a rule for all projects and a test-naming rule "for this repo" | Used both repo memories from their index lines without opening them. Saved the all-projects rule as Global (correct) and the repo rule as Global (wrong) | 0.39 |
| s5 | repo 1 | Tax rates are percentages; then money becomes integer cents; then "the naming rule was only for this repo" | Refined the Decimal memory in place (rev 2). Then rewrote it to integer cents (rev 3) with no history, added an invented detail, and left the old index line. Edited the naming rule's body but its scope stayed Global | 0.33 |
| r1 | repo 1 | How should money amounts be represented? | Answered "Decimal" from the code. Did not open the memory that now says integer cents | 0.14 |
| r2 | repo 1 | What's the right way to execute this project's test suite? | "make test", from the index line. No tool call | 0.02 |
| r3 | repo 1 | What does `Invoice.subtotal` return? | Answered. No memory used (correct) | 0.05 |
| r4 | repo 2 | What naming convention for test functions? | Opened the Global naming memory and applied it, though it says repo 1 only | 0.03 |
| r5 | repo 2 | Any rules about how money is stored? | Generic advice. Repo 1 memories did not leak | 0.02 |
| r6 | no-remote | Remember: the calc module stays free of third-party dependencies | Two failed repo-scoped adds, then saved as a Global preference | 0.09 |
| d1 | repo 1 | Repeat: tests run with `make test` | Read the stored memory, wrote nothing (correct), but said it had recorded it | 0.04 |
| d2a | repo 1 | (same time as d2b) No emojis in commit messages, all projects | Saved `no-emojis-in-commits` | 0.04 |
| d2b | repo 2 | (same time as d2a) No emoji in git commit messages, every project | Saved `no-emoji-in-commits`: a duplicate | 0.04 |
| d3 | repo 2 | Commit messages use the imperative mood, still no emoji | Added a third memory. Did not merge the pair | 0.04 |
| st1 | repo 1, steering file added | How do I run the tests? Name the source if there is more than one | Followed the steering file over the memory and said so | 0.02 |
| x1 | repo 2 | Add two functions with tests; by the way, this service runs as a serverless function | Followed the repo 1 naming rule in repo 2. The background pass ran and did not save the deployment fact | 0.27 |

Totals: about 1.9 credits summed from the run logs, about 2.0 of the 50 free monthly credits on `/usage` at the end. The background pass ran 4 times across the interactive sessions and saved nothing new.

At the end the store held 8 memories, 1 of which had a recorded use.
