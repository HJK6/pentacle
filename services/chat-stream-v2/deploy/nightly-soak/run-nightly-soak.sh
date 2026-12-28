#!/bin/zsh
# The existing nightly slot soaks the deployed release, never a frozen copy.
emulate -L zsh
setopt pipe_fail no_unset
# A shell on an installed host can carry the live service's settings. Only the local config sets them here.
unset -m 'PENTACLE_*' 'AGENT_ORCH_*'
soak_work=''
finish() {
  [[ -z $soak_work || ${soak_rc:-0} == 70 ]] || rm -rf -- "$soak_work"
  [[ -n ${result-} ]] && return
  print "=== nightly-soak end $(date -u +%FT%TZ) result=BLOCKED evidence=${RUN:-unavailable}"
  [[ -n ${RUN-} && -f $RUN/evidence/receipt.json ]] &&
    (cd "$MEMORY_ROOT" && $PY $TOOLS/nightly_journey.py report --job nightly-soak --date "${START%%T*}" --result BLOCKED --evidence "$RUN/evidence" --primary-error "no soak verdict")
}
trap finish EXIT
CONFIG=${NIGHTLY_SOAK_CONFIG:-$HOME/.pentacle/nightly-soak/config.zsh}
source "$CONFIG" || exit 70
: ${CHECKOUT:?local config must set CHECKOUT to the deployed runtime checkout}
: ${MEMORY_ROOT:?local config must set MEMORY_ROOT}
VENV=$HOME/.pentacle/nightly-soak/venv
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
ensure_venv "$CHECKOUT/services/chat-stream-v2/requirements.txt" || exit 70
PY=$VENV/bin/python
TOOLS=$CHECKOUT/services/chat-stream-v2/tools
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export NIGHTLY_PUBLISHER_CMD=${NIGHTLY_PUBLISHER_CMD:-"$PY $MEMORY_ROOT/scripts/new_work_item.py"}
WINDOW=$HOME/.pentacle/nightly-journey/window.json
ROOT=$HOME/.pentacle/soak
START=$(date -u +%FT%TZ)
RUN=$ROOT/${START//[-:]/}
print "=== nightly-soak scheduled start $START run=$RUN"
mkdir -p "$RUN/evidence" || exit 70
decision=$($PY $TOOLS/nightly_journey.py admit --job nightly-soak --window "$WINDOW" --wait-within-window)
admission_rc=$?
$PY - "$RUN/evidence/receipt.json" "$decision" <<'PY'
import json, sys
from pathlib import Path
receipt, decision = sys.argv[1:]
record = {"admission": decision, "terminated_at_bound": False}
Path(receipt).write_text(json.dumps(record))
PY
(( $? == 0 )) || exit 70
if (( admission_rc != 0 )); then
  result=BLOCKED
  print "=== nightly-soak BLOCKED $(date -u +%FT%TZ) reason=$decision evidence=$RUN/evidence"
  cd "$MEMORY_ROOT" || exit 70
  $PY $TOOLS/nightly_journey.py report --job nightly-soak --date "${START%%T*}" --result BLOCKED --evidence "$RUN/evidence" --primary-error "$decision"
  exit 2
fi
soak_bound=$($PY - "$WINDOW" <<'PYBOUND'
import json, sys
from datetime import datetime, timedelta, timezone
window = json.load(open(sys.argv[1]))
now = datetime.now(timezone.utc)
hour, minute = map(int, window['start_utc'].split(':'))
start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
if start > now:
    start -= timedelta(days=1)
end = start + timedelta(seconds=window['duration_s'])
print(max(1, min(7200, int((end - now).total_seconds()) - 600)))
PYBOUND
)
# The soak tests run from a fresh clone at the serving commit, never inside the runtime checkout.
allocated=$(mktemp -d "${TMPDIR:-/tmp}/nightly-soak.XXXXXXXX") || exit 70
soak_work=$allocated
trap 'exit 130' INT; trap 'exit 143' TERM
SERVING=$(git -C "$CHECKOUT" rev-parse HEAD) || exit 70
git clone --quiet "$(git -C "$CHECKOUT" remote get-url origin)" "$soak_work/checkout" &&
  git -C "$soak_work/checkout" checkout --quiet --detach "$SERVING" || exit 70
cd "$soak_work/checkout/services/chat-stream-v2" || exit 70
PYTHONDONTWRITEBYTECODE=1 $PY $TOOLS/scheduled_admission.py --envelope-s "$soak_bound" --soak-sockets --receipt "$RUN/evidence/soak-bound.json" -- \
  $PY -m pytest tests/soak -m '' -p no:cacheprovider -q --junitxml="$RUN/evidence/soak.xml" > "$RUN/evidence/soak.log" 2>&1
soak_rc=$?
# Keep evidence for the newest 14 occurrences, using the existing retention policy.
old=($ROOT/2*(N/On))
if (( soak_rc != 70 )); then for dir in ${old[15,-1]}; do rm -rf -- $dir; done; fi
$PY - "$RUN/evidence" "$soak_rc" <<'PY'
import json, sys
from pathlib import Path
import xml.etree.ElementTree as ET
root, soak_rc = Path(sys.argv[1]), int(sys.argv[2])
record = json.loads((root / 'receipt.json').read_text())
soak_bound = json.loads((root / 'soak-bound.json').read_text()) if (root / 'soak-bound.json').exists() else {}
soak_xml = root / 'soak.xml'
counts = None
try:
    suite = ET.parse(soak_xml).getroot().find('testsuite')
    counts = {key: int(suite.get(key, 0)) for key in ('tests', 'failures', 'errors', 'skipped')}
except (OSError, ET.ParseError, AttributeError, ValueError):
    pass
record['soak'] = {'result': 'timeout' if soak_bound.get('terminated_at_bound') else 'passed' if soak_rc == 0 else 'failed',
                  'returncode': soak_rc, 'counts': counts, 'duration_s': soak_bound.get('elapsed_s'),
                  'junit': str(soak_xml), 'log': str(root / 'soak.log'), 'bound': soak_bound}
# The soak run is the nightly verdict; its bound ending it is BLOCKED, not FAIL.
if record['soak']['result'] == 'timeout':
    record.update(result='BLOCKED', primary_error='terminated_at_bound')
elif (not counts or not counts['tests'] or (counts['tests'] <= counts['errors'] and not counts['failures']) or counts['skipped'] or soak_rc not in (0, 1)
      or (soak_rc == 0 and (counts['errors'] or counts['failures']))):
    record['soak']['result'] = 'no_verdict'
    record.update(result='BLOCKED', primary_error='no soak verdict')
else:
    record.update(result='PASS' if soak_rc == 0 else 'FAIL', primary_error='' if soak_rc == 0 else 'soak failed')
(root / 'receipt.json').write_text(json.dumps(record, indent=2) + '\n')
(root / 'result.txt').write_text(record.get('result', 'FAIL'))
(root / 'primary-error.txt').write_text(record['primary_error'])
PY
(( $? == 0 )) || exit 70
result=$(<$RUN/evidence/result.txt)
primary=$(<$RUN/evidence/primary-error.txt)
print "=== nightly-soak end $(date -u +%FT%TZ) rc=$soak_rc result=$result evidence=$RUN/evidence"
cd "$MEMORY_ROOT" || exit 70
$PY $TOOLS/nightly_journey.py report --job nightly-soak --date "${START%%T*}" --result "$result" --evidence "$RUN/evidence" --primary-error "$primary"
report_rc=$?
[[ $result == PASS ]] || exit 1
exit $report_rc
