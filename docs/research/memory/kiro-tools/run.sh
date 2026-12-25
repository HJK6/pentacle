#!/bin/bash
# run.sh <label> <repo-dir> <model> [extra kiro flags...] -- <prompt>
# One headless Kiro CLI (V3 engine) turn. Saves the prompt, the stream-json
# events, a short summary with credits, a memory dump and a state file listing
# under $OUT_DIR/runs/<label>/. Use throwaway test repos only.
#
# Env: KIRO_CLI (default: kiro-cli on PATH), OUT_DIR (default ./kiro-study),
#      TEST_REPO and KIRO_HOME are passed through to snap.sh.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
K="${KIRO_CLI:-kiro-cli}"
OUT_DIR="${OUT_DIR:-./kiro-study}"; mkdir -p "$OUT_DIR"; OUT_DIR="$(cd "$OUT_DIR" && pwd)"; export OUT_DIR
[ $# -ge 4 ] || { echo "usage: run.sh <label> <repo-dir> <model> [flags...] -- <prompt>" >&2; exit 2; }
L="$1"; CWD="$2"; MODEL="$3"; shift 3; EXTRA=()
while [ $# -gt 0 ] && [ "$1" != "--" ]; do EXTRA+=("$1"); shift; done
[ $# -gt 0 ] || { echo "run.sh: missing -- before the prompt" >&2; exit 2; }
shift; P="$*"
O="$OUT_DIR/runs/$L"; mkdir -p "$O"; printf '%s\n' "$P" > "$O/prompt.txt"
echo "cwd=$CWD model=$MODEL extra=${EXTRA[*]:-} started=$(date -u +%FT%TZ)" > "$O/meta.txt"
(cd "$CWD" && "$K" chat --v3 --no-interactive --trust-all-tools --trust-workspace --model "$MODEL" \
  --output-format stream-json ${EXTRA[@]+"${EXTRA[@]}"} "$P") > "$O/events.jsonl" 2> "$O/stderr.txt"
echo "exit=$? ended=$(date -u +%FT%TZ)" >> "$O/meta.txt"
python3 - "$O" "$OUT_DIR/credits.tsv" <<'PY'
import json, os, sys
o, led = sys.argv[1], sys.argv[2]
cr = 0.0; sid = None; tools = []; final = ""
for line in open(os.path.join(o, "events.jsonl")):
    try:
        e = json.loads(line)
    except ValueError:
        continue
    d = e.get("data", {})
    if e.get("type") == "metadata":
        for m in d.get("meteringUsage", []):
            cr += m.get("value", 0)
    if e.get("type") == "runFinished":
        final = d.get("finalText", ""); sid = d.get("sessionId")
    u = d.get("update", {}) if isinstance(d, dict) else {}
    if u.get("sessionUpdate") == "tool_call":
        tools.append((u.get("title") or "")[:140])
open(os.path.join(o, "summary.txt"), "w").write(
    "session=%s\ncredits=%.4f\ntools:\n%s\n\nfinal:\n%s\n"
    % (sid, cr, "\n".join(" - " + t for t in tools), final))
open(led, "a").write("%s\t%s\t%.4f\n" % (os.path.basename(o), sid, cr))
tot = sum(float(l.split("\t")[2]) for l in open(led))
print("credits this run %.4f  running total %.4f" % (cr, tot))
PY
"$HERE/memdump.sh" "$O/memories.json"
[ -n "${TEST_REPO:-}" ] && "$HERE/snap.sh" "$L" > /dev/null
head -40 "$O/summary.txt"
