#!/bin/bash
# snap.sh <label>
# List path, size and short sha256 of Kiro state files, and copy the memory,
# steering and workspace-trust folders, into $OUT_DIR/snapshots/<label>/.
# Diff two snapshots to see what a run changed. The auth database is not copied.
# Env: TEST_REPO (required: the test repo), OUT_DIR (default ./kiro-study),
#      KIRO_HOME (default ~/.kiro).
set -u
L="$1"; : "${TEST_REPO:?set TEST_REPO to the test repo path}"
KH="${KIRO_HOME:-$HOME/.kiro}"; OUT="${OUT_DIR:-./kiro-study}/snapshots/$L"; mkdir -p "$OUT"
sha(){ if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -c1-16; }
size(){ stat -f %z "$1" 2>/dev/null || stat -c %s "$1"; }
find "$KH" "$TEST_REPO/.kiro" -type f 2>/dev/null \
 | grep -v -E '/(crew|crew-venv[^/]*|crew-python|mates)/|/\.git/' \
 | while read -r f; do printf '%s\t%s\t%s\n' "$(size "$f")" "$(sha "$f")" "$f"; done \
 | sort -k3 > "$OUT/files.tsv"
mkdir -p "$OUT/copy"
for d in "$KH/memories" "$KH/identities" "$KH/steering" "$KH/workspace-roots" "$TEST_REPO/.kiro" "$TEST_REPO/AGENTS.md"; do
  [ -e "$d" ] && rsync -a --exclude 'data.sqlite3*' "$d" "$OUT/copy/$(echo "$d" | sed "s|$HOME/||; s|/|__|g")" 2>/dev/null
done
wc -l < "$OUT/files.tsv"
