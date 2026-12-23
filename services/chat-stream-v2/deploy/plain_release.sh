#!/bin/zsh
# Switch a clean runtime checkout, restart once, and prove or put back.
set -u
SCRIPT_DIR=${0:A:h}

say() { print -r -- "$(date '+%H:%M:%S') $*"; }
refuse() { say "REFUSED: $*"; exit 2; }
human() { say "NEEDS A HUMAN: $*"; exit 5; }

USAGE='usage: plain_release.sh TARGET [--dry-run] [--override-windows REASON]'
(( $# >= 1 )) || refuse "$USAGE"
TARGET=$1
shift
DRY= OVERRIDE_WINDOWS=
while (( $# )); do
  case $1 in
    --dry-run) DRY=--dry-run; shift;;
    --override-windows)
      (( $# >= 2 )) && [[ -n "${2//[[:space:]]/}" ]] || refuse "--override-windows needs a non-empty reason"
      # The daemon's fact refuses longer text; refuse here, before any restart.
      (( ${#2} <= 2000 )) || refuse "--override-windows reason is over 2000 characters"
      OVERRIDE_WINDOWS=$2; shift 2;;
    *) refuse "unknown argument: $1";;
  esac
done
[[ "$TARGET" =~ '^[0-9a-f]{40}$' ]] || refuse "target must be a different full sha"

RT=${PENTACLE_RELEASE_RUNTIME_CHECKOUT:-}
UNIT=${PENTACLE_RELEASE_LAUNCHD_LABEL:-}
PY=${PENTACLE_RELEASE_RUNTIME_PYTHON:-}
DAEMON_URL=${PENTACLE_RELEASE_DAEMON_URL:-}
PROBE=$SCRIPT_DIR/welcome_probe.py
# Only the helper wrapper sets this; it is a path, never evaluated as code.
PUTBACK_WORK=${PENTACLE_RELEASE_PUTBACK_WORK:-}
# Held recovery only: JSON naming the one admission row that may be overridden. Any other live window,
# and any window read that is not a clean success, refuses even with --override-windows.
ONLY_WINDOW=${PENTACLE_RELEASE_ONLY_WINDOW:-}
[[ -n "$RT" && -n "$UNIT" && -n "$PY" && -n "$DAEMON_URL" ]] ||
  refuse "set PENTACLE_RELEASE_RUNTIME_CHECKOUT, PENTACLE_RELEASE_LAUNCHD_LABEL, PENTACLE_RELEASE_RUNTIME_PYTHON and PENTACLE_RELEASE_DAEMON_URL"
[[ "$UNIT" =~ '^[A-Za-z0-9_.-]+$' && "$PY" == /* && -f "$PY" && -x "$PY" ]] || refuse "invalid launchd label or interpreter"
LABEL=gui/$(id -u)/$UNIT
WAIT_S=90
# Set: the one stop becomes bootout, DB preimage clone into this new directory, bootstrap.
PREIMAGE_DIR=${PENTACLE_RELEASE_PREIMAGE_DIR:-}
CANDIDATE_PLIST=${PENTACLE_RELEASE_CANDIDATE_PLIST:-}
PLIST=$HOME/Library/LaunchAgents/$UNIT.plist
LAUNCH_STATE=
[[ -z "$CANDIDATE_PLIST" || -n "$PREIMAGE_DIR" ]] ||
  refuse "a candidate LaunchAgent requires a stopped-store preimage"
if [[ -n "$PREIMAGE_DIR" ]]; then
  [[ "$PREIMAGE_DIR" == /* ]] || refuse "preimage dir must be an absolute path that does not exist yet, nor its .log"
  PREIMAGE_DIR=${PREIMAGE_DIR:a}
  [[ ! -e "$PREIMAGE_DIR" && ! -L "$PREIMAGE_DIR" && ! -e "$PREIMAGE_DIR.log" ]] ||
    refuse "preimage dir must be an absolute path that does not exist yet, nor its .log"
  [[ -d "${PREIMAGE_DIR:h}" ]] || refuse "preimage dir parent ${PREIMAGE_DIR:h} must be an existing directory"
  [[ -f "$PLIST" ]] || refuse "preimage release needs the launchd plist $PLIST"
  PREIMAGE_DB=$("$PY" -c '
import pathlib, plistlib, sys
argv = plistlib.loads(pathlib.Path(sys.argv[1]).read_bytes())["ProgramArguments"]
print(argv[argv.index("--db") + 1])
' "$PLIST" 2>/dev/null) && [[ "$PREIMAGE_DB" == /* && ${PREIMAGE_DB:t} == sessions.db ]] ||
    refuse "the launchd plist names no absolute --db ending in sessions.db"
fi

if [[ -n "$OVERRIDE_WINDOWS" ]]; then
  [[ -n "${PENTACLE_RELEASE_RECORD_DIR:-}" && -d "$PENTACLE_RELEASE_RECORD_DIR" && -w "$PENTACLE_RELEASE_RECORD_DIR" ]] ||
    refuse "--override-windows needs PENTACLE_RELEASE_RECORD_DIR, an existing writable directory, so the override is recorded"
fi

pid_of() { launchctl print "$LABEL" 2>/dev/null | awk '$1=="pid" && $3 ~ /^[1-9][0-9]*$/ {print $3; exit}'; }
serving() { "$PY" "$PROBE" "$DAEMON_URL" 2>/dev/null; }
wait_for() {
  local deadline=$(( $(date +%s) + WAIT_S )) pid
  while (( $(date +%s) < deadline )); do
    pid=$(pid_of)
    if [[ -n "$pid" && "$pid" != "$2" && "$(serving)" == "$1" ]]; then
      return 0
    fi
    sleep 1
  done
  return 1
}
# Preimage path only: bounded wait for the old pid to exit after bootout.
old_pid_gone() {
  local i
  for i in {1..60}; do ps -p "$OLD_PID" >/dev/null 2>&1 || return 0; sleep 0.5; done
  ! ps -p "$OLD_PID" >/dev/null 2>&1
}
release_launchd() { "$PY" "$SCRIPT_DIR/release_launchd.py" "$@"; }
# Peers follow the release: when the installed LaunchAgent's machines configuration names remote
# satellites, the event-push pin moves last, on merge gate evidence for the exact commit this run ends on.
PIN_EVIDENCE=${PENTACLE_RELEASE_GATE_EVIDENCE:-}
PIN_DB= PIN_PEERS= PIN_RECORD= PIN_BACK=
PIN_ENV=(-u PENTACLE_MACHINES_FILE -u PENTACLE_MACHINES_JSON -u PENTACLE_SATELLITE_HOSTS)
pin_peers() {
  local out
  out=$("$PY" -c '
import os, pathlib, plistlib, sys
plist = pathlib.Path(sys.argv[1])
job = plistlib.loads(plist.read_bytes()) if plist.is_file() else {}
keys = ("PENTACLE_MACHINES_FILE", "PENTACLE_MACHINES_JSON", "PENTACLE_SATELLITE_HOSTS")
env = {k: v for k, v in (job.get("EnvironmentVariables") or {}).items() if k in keys}
for key in keys:
    os.environ.pop(key, None)
os.environ.update(env)
sys.path[:0] = [sys.argv[2], str(pathlib.Path(sys.argv[2]).parent)]
from machines import configured_host_names
peers = configured_host_names("PENTACLE_SATELLITE_HOSTS", remote_only=True)
if peers:
    argv = job["ProgramArguments"]
    print(argv[argv.index("--db") + 1], ",".join(peers), *(f"{k}={v}" for k, v in env.items()), sep="\n")
' "$PLIST" "${SCRIPT_DIR:h}") || refuse "cannot read the satellites and --db of the installed LaunchAgent $PLIST"
  [[ -n "$out" ]] || return 0
  local lines=("${(@f)out}")
  PIN_DB=$lines[1] PIN_PEERS=$lines[2] PIN_ENV+=("${(@)lines[3,-1]}")
}
pin_evidence() {
  [[ -n "$PIN_EVIDENCE" ]] ||
    refuse "peers $PIN_PEERS follow this release: set PENTACLE_RELEASE_GATE_EVIDENCE to the merge gate evidence for $1"
  env "${PIN_ENV[@]}" PYTHONPATH="${SCRIPT_DIR:h}:${SCRIPT_DIR:h:h}" "$PY" -c '
import pathlib, sys
from tools.event_push_pin import DeployError, _load_gate_evidence
try:
    _load_gate_evidence(pathlib.Path(sys.argv[1]), sys.argv[2])
except DeployError as exc:
    sys.exit(f"{exc}: {sys.argv[1]}")
' "$PIN_EVIDENCE" "$1" || refuse "peer pin needs passing merge gate evidence for $1"
  say "peers: $PIN_PEERS follow $1 (gate evidence ok)"
}
# Stage or roll back the pin once. It never restarts or puts back the daemon; failure is reported (exit 8).
# A signal stops only the pin tool, so the record is still written.
pin_move() {
  local out rc summary
  say "peers: moving the pin ($*) for $PIN_PEERS"
  trap : INT TERM HUP
  out=$(env "${PIN_ENV[@]}" "$PY" "${SCRIPT_DIR:h}/tools/event_push_pin.py" --db "$PIN_DB" "$@" \
    --gate-evidence "$PIN_EVIDENCE" --url "$DAEMON_URL" --runtime-settings-dir "$RT/services/_shared"); rc=$?
  trap 'exit 130' INT TERM HUP
  PIN_RECORD=$("$PY" -c '
import json, sys
try:
    result = json.loads(sys.argv[2].splitlines()[-1])
except (ValueError, IndexError):
    result = {}
result = result if isinstance(result, dict) else {}
rc = int(sys.argv[1])
# Required peers are proven or the tool failed. Optional peers never decide the release,
# but each must be explicitly delivered, pending or failed; anything else is a failure.
# A quota-limited canary skipped the zero-gaps proof.
PENDING = {"behind", "admitted_undelivered", "open_obligation", "never_observed"}
FAILED = {"new_gaps_on_pin", "contradictory"}
opt, reasons = result.get("optional"), result.get("reasons")
explicit = optional = False
if isinstance(opt, dict) and isinstance(reasons, dict):
    pend, fail, done = opt.get("pending"), opt.get("failed"), opt.get("delivered")
    if isinstance(pend, list) and isinstance(fail, dict) and isinstance(done, list):
        hosts = [*pend, *fail, *done]
        explicit = (all(isinstance(h, str) and h for h in hosts) and len(set(hosts)) == len(hosts)
                    and set(hosts) == set(reasons) and all(reasons[h] in PENDING for h in pend)
                    and all(fail[h] in FAILED and reasons[h] == fail[h] for h in fail)
                    and all(reasons[h] == "delivered" for h in done)
                    and result.get("recovery_required") == [h for h in pend if reasons[h] == "open_obligation"]
                    and result.get("pending") == [*pend, *fail] and isinstance(result.get("obligations"), dict)
                    and set(result["obligations"]) == set(reasons)  # null: no record; delivered needs null
                    and all(result["obligations"][h] is None for h in done)
                    and not result.get("quota_exhausted"))
        optional = bool(pend or fail)
bare_rollback = rc == 0 and result.get("action") == "rollback" and "status" not in result
status = ("PASS" if bare_rollback or (rc == 0 and explicit and not optional and result.get("status") == "PASS")
          else "PARTIAL" if rc == 2 and explicit and optional and result.get("status") == "PARTIAL" else "failed")
print(status, *(["pending:", *result["pending"]] if result.get("pending") else []),
      *(f"{host}={reason}" for host, reason in (reasons.items() if isinstance(reasons, dict) else ())))
print(json.dumps({**result, "status": status, "exit_code": rc}))
' "$rc" "$out")
  summary=${PIN_RECORD%%$'\n'*} PIN_RECORD=${PIN_RECORD#*$'\n'}
  say "peer pin $summary"
  [[ $summary != failed* ]] && return 0
  say "peer pin failed (rc=$rc); the daemon keeps serving and the pin may be staged: inspect it before any retry"
  return 8
}
pin_back_due() {
  local pins
  pins=$("$PY" -c '
import pathlib, sqlite3, sys
keys = ("event_push.target_sha", "event_push.target_sha.previous")
db = sqlite3.connect(pathlib.Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True)
rows = dict(db.execute("SELECT k, v FROM kv WHERE k IN (?, ?)", keys))
print(*(rows.get(key) or "-" for key in keys))
' "$PIN_DB") || refuse "cannot read the peer pin from $PIN_DB"
  [[ "$pins" == "$PRIOR $TARGET" ]]
}
# Restart preflight: read live claims before any mutation. Point-in-time; see docs/plain_daemon_release.md.
WINDOWS_OUTCOME= WINDOWS_JSON=
check_windows() {
  local attempt rc
  for attempt in 1 2 3 4; do
    WINDOWS_JSON=$("$PY" "$SCRIPT_DIR/restart_windows.py" read); rc=$?
    (( rc == 75 && attempt < 4 )) || break
    say "restart windows: store busy; retry $attempt of 3 in 2 s"
    sleep 2
  done
  if [[ -n "$ONLY_WINDOW" ]] && (( rc != 3 )); then
    refuse "expected the reviewed hold as the only live restart window (rc=$rc)"
  fi
  case $rc in
    0) WINDOWS_OUTCOME=clear; say "restart windows: none live";;
    3) if [[ -n "$ONLY_WINDOW" ]] && ! "$PY" "$SCRIPT_DIR/restart_windows.py" only "$ONLY_WINDOW" "$WINDOWS_JSON"; then
         refuse "a live restart window other than the one reviewed hold; held recovery does not override it"
       fi
       if [[ -z "$OVERRIDE_WINDOWS" ]]; then
         refuse "live restart windows above; wait for them or pass --override-windows REASON"
       fi
       WINDOWS_OUTCOME=overridden
       say "WARNING: overriding live restart windows: $OVERRIDE_WINDOWS";;
    4) WINDOWS_OUTCOME=unsupported
       say "WARNING: restart windows unsupported: the serving daemon predates restart.windows; proceeding";;
    75) WINDOWS_OUTCOME=busy; say "WARNING: restart windows store busy after 3 retries; proceeding";;
    69) WINDOWS_OUTCOME=unreachable; say "WARNING: restart windows unreachable; proceeding";;
    *) refuse "restart windows unreadable (rc=$rc); nothing changed. Fix the read: --override-windows covers only live windows";;
  esac
}
# Preimage and no-pid put-back: check out the prior (or $1) and start it, whether or not the job is still loaded.
start_prior() {
  local sha=${1:-$PRIOR}
  if [[ -n "$LAUNCH_STATE" ]]; then
    if [[ -n "${2:-}" ]]; then
      release_launchd stop "$LABEL" "$2" || return 1
    else
      release_launchd stop "$LABEL" || return 1
    fi
    if [[ -n "$PUTBACK_WORK" ]]; then
      "$PY" "$SCRIPT_DIR/helper_release.py" restore-policy --work "$PUTBACK_WORK" || return 1
    fi
    release_launchd install "$PLIST" "$LAUNCH_STATE" prior || return 1
    git -C "$RT" checkout -q --detach "$sha" || return 1
    launchctl bootstrap "gui/$(id -u)" "$PLIST" || say "bootstrap returned nonzero; checking what serves"
    wait_for "$sha" "${2:-$OLD_PID}" || return 1
    release_launchd verify "$PLIST" "$LAUNCH_STATE" prior "$(pid_of)"
    return $?
  fi
  git -C "$RT" checkout -q --detach "$sha" || return 1
  if launchctl print "$LABEL" >/dev/null 2>&1; then
    launchctl kickstart -k "$LABEL" || say "kickstart returned nonzero; checking what serves"
  else
    launchctl bootstrap "gui/$(id -u)" "$PLIST" || say "bootstrap returned nonzero; checking what serves"
  fi
  wait_for "$sha" "$OLD_PID"
}

PRIOR=$(git -C "$RT" rev-parse --verify HEAD) || refuse "runtime checkout unreadable"
[[ "$TARGET" != "$PRIOR" ]] || refuse "target must be a different full sha"
changes=$(git -C "$RT" status --porcelain) || refuse "runtime checkout unreadable"
[[ -z "$changes" ]] || refuse "runtime checkout is not clean"
check_windows
OLD_PID=$(pid_of)
if [[ -z "$OLD_PID" && -z "$PUTBACK_WORK" ]]; then
  [[ -z "$CANDIDATE_PLIST" ]] || refuse "a candidate LaunchAgent requires a serving prior PID"
  # No daemon runs, so nothing serves to compare: put back the named commit and start it.
  git -C "$RT" cat-file -e "$TARGET^{commit}" 2>/dev/null || refuse "target not in the runtime checkout"
  # Only a commit already behind this checkout goes back unchecked; a forward one needs the full release.
  git -C "$RT" merge-base --is-ancestor "$TARGET" "$PRIOR" || refuse "start the daemon, then release"
  git -C "$RT" diff --quiet "$PRIOR" "$TARGET" -- services/chat-stream-v2/requirements.txt ||
    refuse "requirements changed"
  say "no running daemon pid: put back $TARGET over $PRIOR"
  pin_peers
  [[ -n "$PIN_PEERS" ]] && pin_back_due && { pin_evidence "$TARGET"; PIN_BACK=1; }
  if [[ "$DRY" == --dry-run ]]; then
    say "DRY RUN: no checkout or start"
    exit 0
  fi
  if start_prior "$TARGET"; then
    say "PUT BACK: pid $(pid_of) serves $TARGET"
    [[ -z "$PIN_BACK" ]] || pin_move --rollback || exit 8
    exit 0
  fi
  human "put back $TARGET is not serving (serving='$(serving)', pid='$(pid_of)')"
fi
[[ "$(serving)" == "$PRIOR" ]] || refuse "daemon is not serving the checked-out commit $PRIOR"
git -C "$RT" fetch -q --prune origin || refuse "fetch failed"
git -C "$RT" cat-file -e "$TARGET^{commit}" 2>/dev/null || refuse "target not in origin"
refs=$(git -C "$RT" for-each-ref --contains "$TARGET" refs/remotes/origin) ||
  refuse "origin reachability check failed"
[[ -n "$refs" ]] || refuse "target not contained in an origin ref"
git -C "$RT" merge-base --is-ancestor "$PRIOR" "$TARGET" || refuse "prior is not an ancestor of target"
git -C "$RT" diff --quiet "$PRIOR" "$TARGET" -- services/chat-stream-v2/requirements.txt ||
  refuse "requirements changed"
if [[ -z "$PUTBACK_WORK" ]]; then
  PYTHONPATH="${SCRIPT_DIR:h}:${SCRIPT_DIR:h:h}" "$PY" -c '
import subprocess, sys
from deploy.coordinated_runtime import code_identity_at
run = lambda args, cwd: subprocess.run(args, cwd=cwd, capture_output=True, text=True)
sys.exit(3 * (code_identity_at(sys.argv[1], sys.argv[2], run) != code_identity_at(sys.argv[1], sys.argv[3], run)))
' "$RT" "$PRIOR" "$TARGET"; helper_rc=$?
  # Accounts are off only when neither the on-disk plist nor the loaded job names a policy.
  if (( helper_rc == 3 )) && job=$(launchctl print "$LABEL" 2>/dev/null) && print -r -- "$job" | "$PY" -c '
import pathlib, plistlib, re, sys
env, job = plistlib.loads(pathlib.Path(sys.argv[1]).read_bytes())["EnvironmentVariables"], sys.stdin.read()
sys.exit(not isinstance(env, dict) or bool(env.get("PENTACLE_PROVIDER_ACCOUNT_POLICY"))
         or not re.search(r"^\s*environment = \{$", job, re.M) or bool(re.search(r"^\s*PENTACLE_PROVIDER_ACCOUNT_POLICY => *\S", job, re.M)))
' "$HOME/Library/LaunchAgents/$UNIT.plist" 2>/dev/null; then
    helper_rc=0
    say "helper identity changed; install has no account policy, so a plain release"
  fi
  (( helper_rc == 0 )) || refuse "needs the helper release"
fi
OLD_PID=$(pid_of)
[[ -n "$OLD_PID" ]] || refuse "no running daemon pid"
pin_peers
[[ -z "$PIN_PEERS" ]] || pin_evidence "$TARGET"
if [[ -n "$CANDIDATE_PLIST" ]]; then
  LAUNCH_STATE=$PREIMAGE_DIR.launchd
  [[ ! -e "$LAUNCH_STATE" && ! -L "$LAUNCH_STATE" ]] || refuse "LaunchAgent preimage already exists"
  if [[ "$DRY" == --dry-run ]]; then
    release_launchd capture "$LABEL" "$OLD_PID" "$PLIST" "$CANDIDATE_PLIST" "$LAUNCH_STATE" --check-only ||
      refuse "candidate LaunchAgent preflight failed"
  else
    release_launchd capture "$LABEL" "$OLD_PID" "$PLIST" "$CANDIDATE_PLIST" "$LAUNCH_STATE" ||
      refuse "could not capture the prior and candidate LaunchAgent"
  fi
fi
say "preflight ok: prior=$PRIOR target=$TARGET pid=$OLD_PID"
if [[ "$DRY" == --dry-run ]]; then
  say "DRY RUN: no checkout or restart"
  exit 0
fi

PREFLIGHT=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)
STOP_TIME= SERVING_TIME= NEW_PID= BOOT_ID= PROBE_VERDICT=skipped PROBE_PID= PROBE_FILE= PROBE_WAIT_S=
PREIMAGE_RC= PREIMAGE_OUT= PREIMAGE_RECOVERY= BOOTED_OUT=
DEPLOYER=${AGENT_ORCH_STREAM_ID:-$(id -un)@$(hostname -s)}
windows_record() {
  "$PY" "$SCRIPT_DIR/restart_windows.py" record "$WINDOWS_OUTCOME" "$WINDOWS_JSON" "$OVERRIDE_WINDOWS" "$DEPLOYER" \
    "${STOP_TIME:+restarted}"
}
finish() {
  local code=$? outcome
  trap - EXIT
  local recovered=
  if [[ -n "$LAUNCH_STATE" && -n "$BOOTED_OUT" && -z "$SERVING_TIME" ]] && (( code != 5 )); then
    trap '' INT TERM HUP
    local stopping_pid=$(pid_of)
    # Bootout can remove the label before the original process exits.
    if start_prior "$PRIOR" "${stopping_pid:-$OLD_PID}"; then
      NEW_PID=$(pid_of)
      SERVING_TIME=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)
      PREIMAGE_RECOVERY="exit $code after bootout; captured prior LaunchAgent and SHA are serving"
      say "PRIOR RESTORED: pid $NEW_PID serves $PRIOR after exit $code"
      (( code == 130 )) && recovered=4
    else
      PREIMAGE_RECOVERY="exit $code after bootout; could not safely start or prove the captured prior" recovered=5
      say "NEEDS A HUMAN: $PREIMAGE_RECOVERY"
    fi
    trap 'exit 130' INT TERM HUP
  elif [[ -z "$LAUNCH_STATE" && -n "$BOOTED_OUT" ]] && ! launchctl print "$LABEL" >/dev/null 2>&1; then
    # Never leave the daemon down: a signal or a failed step after bootout left no job loaded.
    trap '' INT TERM HUP
    say "exit $code left $UNIT unloaded after bootout; starting $PRIOR"
    local policy_ok=1
    if [[ -n "$PUTBACK_WORK" ]]; then
      "$PY" "$SCRIPT_DIR/helper_release.py" restore-policy --work "$PUTBACK_WORK" || policy_ok=
    fi
    if ! old_pid_gone; then
      git -C "$RT" checkout -q --detach "$PRIOR" || say "could not check out prior"
      PREIMAGE_RECOVERY="exit $code after bootout; old pid $OLD_PID still running, prior checked out, nothing started" recovered=5
    elif start_prior; then
      NEW_PID=$(pid_of)
      SERVING_TIME=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)
      PREIMAGE_RECOVERY="exit $code after bootout; prior bootstrapped and serving"
      say "PRIOR RESTORED: pid $NEW_PID serves $PRIOR after exit $code"
      (( code == 130 )) && recovered=4
    else
      PREIMAGE_RECOVERY="exit $code after bootout; prior did not come back" recovered=5
    fi
    if [[ -z "$policy_ok" ]]; then
      PREIMAGE_RECOVERY+="; policy restore failed" recovered=5
    fi
    (( recovered == 5 )) && say "NEEDS A HUMAN: $PREIMAGE_RECOVERY (serving='$(serving)', pid='$(pid_of)')"
    trap 'exit 130' INT TERM HUP
  fi
  if [[ -n "$PROBE_PID" ]]; then
    (( code == 130 )) && kill "$PROBE_PID" 2>/dev/null
    wait "$PROBE_PID"; local probe_run=$?
    local start=$SECONDS verify_output verify_rc
    while true; do
      verify_output=$("$PY" "$SCRIPT_DIR/restart_probe.py" verify "$PROBE_FILE"); verify_rc=$?
      print -r -- "$verify_output"
      if print -r -- "$verify_output" | grep -Eq 'delivery_rows=([2-9]|[1-9][0-9]+)( |$)'; then break; fi
      if (( verify_rc == 0 && probe_run == 0 )); then PROBE_VERDICT=passed; break; fi
      if (( SECONDS - start >= 180 || probe_run != 0 )); then break; fi
      sleep 5
    done
    PROBE_WAIT_S=$(( SECONDS - start )); say "probe wait: $PROBE_WAIT_S s"
    if [[ "$PROBE_VERDICT" != passed ]]; then
      PROBE_VERDICT=failed
      (( code == 0 )) && code=6
    fi
  fi
  [[ -n "$recovered" ]] && code=$recovered
  # Last step: only a proven forward release moves the peers' pin.
  if [[ -n "$PIN_PEERS" ]] && (( code == 0 )); then
    pin_move --stage "$TARGET" || code=8
  fi
  case $code in 0|6|8) outcome=released;; 2) outcome=refused;; 4) outcome=put_back;; *) outcome=needs_human;; esac
  if [[ -n "$NEW_PID" ]]; then
  BOOT_ID=$(launchctl print "$LABEL" | "$PY" -c '
import json, pathlib, re, sys
text = sys.stdin.read(); m = re.search(r"PENTACLE_DAEMON_STDOUT_PATH => (.+)", text) or re.search(r"stdout path = (.+)", text)
try:
    lines = pathlib.Path(m.group(1).strip()).read_text().splitlines()
    for line in reversed(lines):
        if line.startswith("generation=") and " chat_streamd_v2 listening on " in line:
            identity, _ = json.JSONDecoder().raw_decode(line[11:])
            if identity.get("pid") == int(sys.argv[1]): print(identity["boot_uuid"]); break
except (OSError, ValueError, AttributeError, KeyError): pass
' "$NEW_PID")
  fi
  [[ -n "$STOP_TIME" && -z "$NEW_PID" ]] && NEW_PID=$(pid_of)
  local record_ok=
  if [[ -n "${PENTACLE_RELEASE_RECORD_DIR:-}" ]]; then
    local -a preimage=()
    # A signal during the clone exits before PREIMAGE_OUT is read; the log still holds the result.
    [[ -n "$PREIMAGE_DIR" && -z "$PREIMAGE_OUT" && -f "$PREIMAGE_DIR.log" ]] && PREIMAGE_OUT=$(<"$PREIMAGE_DIR.log")
    [[ -n "$PREIMAGE_DIR" ]] && preimage=("$PREIMAGE_DIR" "$PREIMAGE_RC" "$PREIMAGE_OUT" "$PREIMAGE_RECOVERY")
    PENTACLE_RELEASE_WINDOWS_RECORD=$(windows_record) PENTACLE_RELEASE_PIN_RECORD=$PIN_RECORD "$PY" -c '
import json, os, pathlib, sys, tempfile
keys = ("target", "prior", "outcome", "exit_code", "preflight", "stop", "serving", "old_pid", "new_pid", "boot_id", "probe_verdict", "probe_path", "probe_wait_s")
values = [v or None for v in sys.argv[2:15]]
for i in (3, 7, 8, 12): values[i] = int(values[i]) if values[i] is not None else None
path = pathlib.Path(sys.argv[1]) / (values[4] + "-" + values[0][:12] + ".json")
record = dict(zip(keys, values))
record["restart_windows"] = json.loads(os.environ["PENTACLE_RELEASE_WINDOWS_RECORD"])
record["pin"] = json.loads(os.environ["PENTACLE_RELEASE_PIN_RECORD"] or "null")
if len(sys.argv) > 15:
    directory, rc, output, recovery = sys.argv[15:]
    try:
        receipt = json.loads(output)
    except ValueError:
        receipt = output or None
    record.update(preimage_dir=directory, preimage_rc=int(rc) if rc else None, preimage=receipt,
                  preimage_recovery=recovery or None)
with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
    json.dump(record, f, indent=2); f.write("\n")
os.replace(f.name, path)
' "$PENTACLE_RELEASE_RECORD_DIR" "$TARGET" "$PRIOR" "$outcome" "$code" "$PREFLIGHT" "$STOP_TIME" "$SERVING_TIME" "$OLD_PID" "$NEW_PID" "$BOOT_ID" "$PROBE_VERDICT" "$PROBE_FILE" "$PROBE_WAIT_S" "${preimage[@]}" &&
      record_ok=1 || say "WARNING: release record could not be written"
  else
    say "WARNING: PENTACLE_RELEASE_RECORD_DIR unset; no release record"
  fi
  # An override that restarted: record first, then the daemon's fact. Missing
  # evidence never reruns the restart; it turns an otherwise clean release into
  # 7 and is reported beside any other outcome, which keeps its own code.
  if [[ "$WINDOWS_OUTCOME" == overridden && -n "$STOP_TIME" ]]; then
    local missing=() fact_status=recorded
    [[ -n "$record_ok" ]] || missing+=("release record not written")
    local attempt fact_rc
    for attempt in {1..12}; do
      "$PY" "$SCRIPT_DIR/restart_windows.py" fact "$TARGET" "$PREFLIGHT" "$OVERRIDE_WINDOWS"; fact_rc=$?
      # Right after the start the daemon answers before its alert store is ready.
      (( fact_rc == 75 && attempt < 12 )) || break
      say "restart windows: alert store not ready; retry $attempt of 11 in 5 s"
      sleep 5
    done
    if (( fact_rc )); then
      fact_status=failed missing+=("restart_overrode_windows fact not recorded by the serving daemon")
    fi
    (( code == 0 && ${#missing} )) && code=7
    if [[ -n "$record_ok" ]] && ! "$PY" "$SCRIPT_DIR/restart_windows.py" mark \
        "$PENTACLE_RELEASE_RECORD_DIR/$PREFLIGHT-${TARGET[1,12]}.json" "$fact_status" "$code"; then
      missing+=("release record not updated with the fact result")
      (( code == 0 )) && code=7
    fi
    (( ${#missing} )) && say "WARNING: override evidence incomplete (exit $code): ${(j:; :)missing}"
  fi
  exit "$code"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP
if [[ -n "${PENTACLE_RELEASE_PROBE_TARGET:-}" ]]; then
  if [[ -n "${PENTACLE_RELEASE_RECORD_DIR:-}" ]]; then
    PROBE_FILE="$PENTACLE_RELEASE_RECORD_DIR/$PREFLIGHT-${TARGET[1,12]}.probe.jsonl"
  else
    PROBE_FILE=$(mktemp) || refuse "could not create probe file"
    say "probe file: $PROBE_FILE"
  fi
  "$PY" "$SCRIPT_DIR/restart_probe.py" run "$PENTACLE_RELEASE_PROBE_TARGET" 10 "$PROBE_FILE" &
  PROBE_PID=$!
  sleep 5
fi
T0=$(date +%s)
if ! git -C "$RT" checkout -q --detach "$TARGET"; then
  git -C "$RT" checkout -q --detach "$PRIOR" || human "failed checkout and could not check out prior"
  refuse "checkout failed, nothing restarted"
fi
STOP_TIME=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)
if [[ -z "$PREIMAGE_DIR" ]]; then
launchctl kickstart -k "$LABEL" || say "kickstart returned nonzero; checking what serves"
else
  # A dead stdout reader must not kill the run while the daemon is down: writes fail instead.
  trap '' PIPE
  BOOTED_OUT=1
  if ! release_launchd stop "$LABEL" "$OLD_PID"; then
    # Starting another daemon beside the old process would share the DB.
    BOOTED_OUT=
    git -C "$RT" checkout -q --detach "$PRIOR" || human "old pid $OLD_PID outlived bootout and could not check out prior"
    human "could not prove $UNIT and pid $OLD_PID stopped after bootout; prior checked out, nothing started"
  fi
  # A plain foreground command: zsh runs the signal trap only after the clone has returned.
  "$PY" "$SCRIPT_DIR/preimage_clone_pair.py" "$PREIMAGE_DIR" "$PREIMAGE_DB" >"$PREIMAGE_DIR.log" 2>&1
  PREIMAGE_RC=$?
  PREIMAGE_OUT=$(<"$PREIMAGE_DIR.log")
  if (( PREIMAGE_RC != 0 )); then
    say "preimage clone failed (rc=$PREIMAGE_RC): $PREIMAGE_OUT; starting $PRIOR again"
    if [[ -z "$LAUNCH_STATE" && -n "$PUTBACK_WORK" ]] && ! "$PY" "$SCRIPT_DIR/helper_release.py" restore-policy --work "$PUTBACK_WORK"; then
      start_prior || say "prior is not serving either (serving='$(serving)', pid='$(pid_of)')"
      human "pre-putback step failed; $PRIOR was started under the candidate policy"
    fi
    start_prior || human "clone failed and prior is not serving (serving='$(serving)', pid='$(pid_of)')"
    NEW_PID=$(pid_of)
    SERVING_TIME=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)
    refuse "preimage clone failed; pid $NEW_PID serves $PRIOR again, release stopped"
  fi
  say "preimage cloned into $PREIMAGE_DIR"
  if [[ -n "$LAUNCH_STATE" ]] && ! release_launchd install "$PLIST" "$LAUNCH_STATE" candidate; then
    say "could not install candidate LaunchAgent; restoring $PRIOR"
    exit 4
  fi
  launchctl bootstrap "gui/$(id -u)" "$PLIST" || say "bootstrap returned nonzero; checking what serves"
fi
if wait_for "$TARGET" "$OLD_PID" &&
    { [[ -z "$LAUNCH_STATE" ]] || release_launchd verify "$PLIST" "$LAUNCH_STATE" candidate "$(pid_of)"; }; then
  NEW_PID=$(pid_of)
  SERVING_TIME=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)

  say "RELEASED: pid $(pid_of) serves $TARGET after $(( $(date +%s) - T0 )) s"
  exit 0
fi

say "target serving verification failed (serving='$(serving)', pid='$(pid_of)'); restoring $PRIOR"
MID_PID=$(pid_of)
if [[ -n "$LAUNCH_STATE" ]]; then
  start_prior "$PRIOR" "$MID_PID" || human "could not safely restore the captured prior LaunchAgent"
  NEW_PID=$(pid_of)
  SERVING_TIME=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)
  say "PRIOR RESTORED: pid $NEW_PID serves $PRIOR; release failed"
  exit 4
fi
if [[ -n "$PUTBACK_WORK" ]]; then
  "$PY" "$SCRIPT_DIR/helper_release.py" restore-policy --work "$PUTBACK_WORK" ||
    human "pre-putback step failed"
fi
git -C "$RT" checkout -q --detach "$PRIOR" || human "could not check out prior"
if [[ -n "$PREIMAGE_DIR" ]] && ! launchctl print "$LABEL" >/dev/null 2>&1; then
  # The target bootstrap left no loaded job, so kickstart would find nothing to restart.
  launchctl bootstrap "gui/$(id -u)" "$PLIST" || say "bootstrap returned nonzero; checking what serves"
else
launchctl kickstart -k "$LABEL" || say "kickstart returned nonzero; checking what serves"
fi
if wait_for "$PRIOR" "${MID_PID:-$OLD_PID}"; then
  NEW_PID=$(pid_of)
  SERVING_TIME=$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)
  say "PRIOR RESTORED: pid $(pid_of) serves $PRIOR; release failed"
  exit 4
fi
human "neither build is serving (serving='$(serving)', pid='$(pid_of)', checkout=$(git -C "$RT" rev-parse HEAD))"
