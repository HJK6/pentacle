#!/bin/bash
# Drive an interactive Kiro CLI (V3 engine) session in tmux.
#   ix.sh start <label> <repo-dir> [model]  start the session (default model claude-haiku-4.5)
#   ix.sh say   <label> <prompt...>         send a prompt, wait for the turn to end, save the screen
#   ix.sh quit  <label>                     /quit, save the screen and copy the session files
# Output goes to $OUT_DIR/runs/<label>/. Use throwaway test repos only.
#
# Env: KIRO_CLI (default: kiro-cli on PATH), OUT_DIR (default ./kiro-study),
#      KIRO_HOME (default ~/.kiro), TMUX_SESSION (default kirohands).
K="${KIRO_CLI:-kiro-cli}"; OUT_DIR="${OUT_DIR:-./kiro-study}"
KH="${KIRO_HOME:-$HOME/.kiro}"; T="${TMUX_SESSION:-kirohands}"
cmd=$1; L=$2; shift 2; O="$OUT_DIR/runs/$L"; mkdir -p "$O"
count(){ tmux capture-pane -t "$T" -p -S -3000 | grep -c 'Credits: turn'; }
case $cmd in
start) CWD=$1; M=${2:-claude-haiku-4.5}; echo "$CWD" > "$O/cwd.txt"
  tmux new-session -d -s "$T" -x 200 -y 60 -c "$CWD" "$K chat --v3 --model $M --trust-all-tools"; sleep 7
  # accept the first-run terms and the workspace trust prompt if shown
  if tmux capture-pane -t "$T" -p | grep -q 'Yes, I accept'; then tmux send-keys -t "$T" Down; sleep 0.3; tmux send-keys -t "$T" Enter; sleep 4; fi
  if tmux capture-pane -t "$T" -p | grep -q 'Trust, continue'; then tmux send-keys -t "$T" Enter; sleep 4; fi
  tmux capture-pane -t "$T" -p | grep -v '^\s*$' | tail -3 ;;
say) P="$*"; n=$(count); printf '%s\n' "$P" >> "$O/prompts.txt"
  tmux send-keys -t "$T" -l "$P"; sleep 0.5; tmux send-keys -t "$T" Enter
  for i in $(seq 1 120); do sleep 2; [ "$(count)" -gt "$n" ] && break; done
  sleep 1; tmux capture-pane -t "$T" -p -S -3000 > "$O/screen.txt"
  grep -v '^\s*$' "$O/screen.txt" | tail -40 ;;
quit) tmux capture-pane -t "$T" -p -S -3000 > "$O/screen.txt"
  tmux send-keys -t "$T" -l "/quit"; sleep 0.3; tmux send-keys -t "$T" Enter; sleep 3
  tmux kill-session -t "$T" 2>/dev/null
  W=$(ls -td "$KH"/sessions/*/sess_* 2>/dev/null | head -1)
  [ -n "$W" ] && cp "$W/messages.jsonl" "$O/session-messages.jsonl" && cp "$W/session.json" "$O/session.json" && echo "saved $W" ;;
*) echo "usage: ix.sh start|say|quit <label> ..." >&2; exit 2 ;;
esac
