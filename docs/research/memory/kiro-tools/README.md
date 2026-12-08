# Kiro study scripts

Small helpers used for [the Kiro hands-on test](../kiro-hands-on.md). Run them only against throwaway test repos, with memory turned on just for the test. They need bash, tmux, sqlite3, rsync and python3.

- `run.sh`: one headless Kiro turn; saves events, a summary with credits, a memory dump and a snapshot.
- `ix.sh`: start, prompt and quit an interactive Kiro session in tmux, saving the screen and session files.
- `memdump.sh`: read-only JSON dump of the Kiro memories table (queries a temp copy).
- `snap.sh`: file list with sizes and hashes of Kiro state, plus copies of memory and steering folders, for diffing.

Settings come from env vars: `KIRO_CLI`, `OUT_DIR` (default `./kiro-study`), `KIRO_HOME` (default `~/.kiro`), `TEST_REPO`.
