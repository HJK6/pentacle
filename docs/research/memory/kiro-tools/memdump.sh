#!/bin/bash
# memdump.sh <outfile.json>
# Dump the Kiro memories table as JSON. Read-only: it copies the database
# (and its WAL file) to a temp folder and queries the copy.
# Env: KIRO_HOME (default ~/.kiro).
KH="${KIRO_HOME:-$HOME/.kiro}"
DB=$(ls "$KH"/identities/*/memories/memories.db 2>/dev/null | head -1)
[ -z "$DB" ] && { echo "no memories.db under $KH/identities" >&2; echo "[]" > "$1"; exit 0; }
T=$(mktemp -d); cp "$DB" "$T/m.db"; [ -f "$DB-wal" ] && cp "$DB-wal" "$T/m.db-wal"
sqlite3 -json "$T/m.db" "select * from memories" > "$1"
rm -rf "$T"
python3 - "$1" <<'PY'
import json, sys
raw = open(sys.argv[1]).read().strip()
d = json.loads(raw) if raw else []
print(len(d), "memories")
for m in d:
    print(" -", m.get("title"), "|", m.get("scopes"))
PY
