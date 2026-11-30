#!/bin/zsh
# Source-only launcher. The operator supplies the schedule and local config.
emulate -L zsh
setopt pipe_fail no_unset
ROOT=$HOME/.pentacle/daily-main
RUN=
detail=reason=setup
alert() {  # one tell to the front desk through the existing delivery; its key is the per-attempt result line
  [[ -n ${PY:-} ]] && "$PY" - "$TOOLS" "$@" <<'EOF'
import os, sys
sys.path.insert(0, sys.argv[1])
import nightly_journey
line, receipt = sys.argv[2:]
send = os.environ.get("NIGHTLY_REPORT_SEND_CMD")
rpc = (lambda payload: nightly_journey.command_json(send, payload=payload)) if send else nightly_journey.operator_rpc
nightly_journey.deliver_report({"job": "daily-main", "date": line, "report_line": line}, receipt, rpc)
EOF
}
finish() {
  local rc=$1 result=NOT_LAUNCHED line
  if [[ -n $RUN && -s $RUN/launch ]]; then
    detail=$(<"$RUN/launch")
    if [[ $detail == source=* ]]; then
      if (( rc == 0 )); then result=PASS; else result=FAIL; fi
    fi
  fi
  line="=== daily-main result=$result $detail${RUNNER:+ runner=$RUNNER} rc=$rc evidence=$RUN utc=$(date -u +%FT%TZ)"
  print -r -- "$line" | tee -a "$ROOT/results.log"
  [[ $result == PASS ]] || alert "$line" "${RUN:-$ROOT}/alert.json" ||
    print -r -- "=== daily-main alert=failed evidence=$RUN" >> "$ROOT/results.log"
}
if [[ ${1:-} != --execute ]]; then
  trap 'finish $?' EXIT
  mkdir -p "$ROOT/runs" || exit 70
fi
source "${DAILY_MAIN_CONFIG:-$ROOT/config.zsh}" || exit 70
: ${CHECKOUT:?set CHECKOUT to the service checkout}
: ${REPOSITORY:?set REPOSITORY to the public repository URL}
VENV=$ROOT/venv
BASE_PYTHON=${BASE_PYTHON:-/opt/homebrew/opt/python@3.13/bin/python3.13}
ensure_venv() {  # the job's own venv, matching the requirements file in $1; never the runtime checkout's venv
  local want; want=$(shasum -a 256 "$1" | cut -d' ' -f1) || return 70
  [[ -n $want ]] || return 70
  [[ -x $VENV/bin/python && $(cat "$VENV/.requirements.sha256" 2>/dev/null) == $want ]] && return 0
  [[ ! -e $VENV || -f $VENV/pyvenv.cfg ]] || return 70  # remove only a real venv
  rm -rf -- "$VENV" && "$BASE_PYTHON" -m venv "$VENV" &&
    "$VENV/bin/python" -m pip install -q --disable-pip-version-check -r "$1" &&
    print -r -- "$want" > "$VENV/.requirements.sha256"
}
detail=reason=venv
[[ ${1:-} == --execute ]] || ensure_venv "$CHECKOUT/services/chat-stream-v2/requirements.txt" || exit 70
PY=$VENV/bin/python
TOOLS=$CHECKOUT/services/chat-stream-v2/tools
WINDOW=$HOME/.pentacle/nightly-journey/window.json
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if [[ ${1:-} == --execute ]]; then
  RUN=$2
  if [[ -n ${RUNNER:-} ]]; then  # the gate runs on the peer; classify by whether its evidence came back
    print reason=checkout > "$RUN/launch" || exit 70
    git -C "$GATE_PEER_TOOL_CHECKOUT" fetch -q origin +refs/heads/main:refs/remotes/origin/main || exit 2
    SHA=$(git -C "$GATE_PEER_TOOL_CHECKOUT" rev-parse origin/main) || exit 70
    git -C "$GATE_PEER_TOOL_CHECKOUT" bundle create -q "$RUN/main.bundle" origin/main~1..origin/main || exit 70
    print reason=peer_unavailable > "$RUN/launch" || exit 70
    env -u TMUX GATE_PEER_TOOL_CHECKOUT="$GATE_PEER_TOOL_CHECKOUT" GATE_PEER_DEADLINE_SECONDS=10800 \
      "$HOME/.config/pentacle-stream/gate-peer" "$RUNNER" merge "$RUN/main.bundle" "$SHA" "$RUN"
    rc=$?
    if [[ -s $RUN/v2-merge-evidence.json ]]; then
      print "source=$SHA comparison=$SHA profile=merge" > "$RUN/launch" || exit 70
      "$PY" -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])).get("passed") is not True)' "$RUN/v2-merge-evidence.json" || exit 1
      exit $rc
    fi
    (( rc == 73 )) && print reason=peer_busy > "$RUN/launch"
    exit 2
  fi
  WORK=$(mktemp -d "${TMPDIR:-/tmp}/daily-main.XXXXXXXX") || exit 70
  trap 'rm -rf -- "$WORK"' EXIT
  print reason=checkout > "$RUN/launch" || exit 70
  git clone --quiet --no-local --branch main "$REPOSITORY" "$WORK/checkout" || exit 2
  cd "$WORK/checkout" || exit 70
  SHA=$(git rev-parse origin/main) && git checkout --quiet --detach "$SHA" || exit 70
  [[ -r services/chat-stream-v2/tools/run_gate.py ]] || exit 70
  print reason=checkout_overhead > "$RUN/launch" || exit 70
  "$PY" -c 'import os, sys, time; sys.exit(float(os.environ["PENTACLE_SCHEDULED_TERM_AT"]) - time.monotonic() < 10805)' || exit 2
  print "source=$SHA comparison=$SHA profile=merge" > "$RUN/launch" || exit 70
  "$PY" services/chat-stream-v2/tools/run_gate.py merge --unit-workers 2 --deadline-seconds 10800 --evidence-dir "$RUN"
  exit $?
fi
detail=reason=admission
decision=$("$PY" "$TOOLS/nightly_journey.py" admit --job daily-main --window "$WINDOW" --wait-within-window) || {
  [[ $decision == BLOCKED:* ]] && detail="reason=${decision#BLOCKED:}"
  exit 2
}
detail=reason=free_space
[[ -n ${RUNNER:-} ]] || (( $(df -Pk "$ROOT" | awk 'NR==2 {print $4}') >= 62914560 )) || exit 2
detail=reason=setup
RUN=$(mktemp -d "$ROOT/runs/attempt.XXXXXXXX") || exit 70
"$PY" "$TOOLS/scheduled_admission.py" --envelope-s 11400 --receipt "$RUN/bound.json" -- /bin/zsh "$0" --execute "$RUN"
