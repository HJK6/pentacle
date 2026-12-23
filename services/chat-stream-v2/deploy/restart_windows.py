"""Restart preflight helpers for plain_release.sh: read live windows, shape the record, send the override fact.

`read` runs `agent-orch restart-windows --json` once, lists any live window on
stderr, prints the reply on stdout and exits with the CLI's code (0 none, 3 live,
4 unsupported, 69 unreachable, 75 busy; anything else is unreadable). `only` exits 0
when a reply names exactly one reviewed admission row and no hold or screen lease.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

READ_SECONDS = 15
SERVICES = Path(__file__).resolve().parents[2]
UNSUPPORTED = 4
FACT_SECONDS = 60
FACT_RETRY_SECONDS = 5


def agent_orch():
    """The tooling checkout's own CLI, which knows restart-windows even when the
    installed `agent-orch` predates it; PENTACLE_RELEASE_AGENT_ORCH overrides."""
    chosen = os.environ.get("PENTACLE_RELEASE_AGENT_ORCH")
    if chosen:
        return [chosen], None
    path = os.pathsep.join(str(p) for p in (SERVICES / "agent-orch", SERVICES))
    return [sys.executable, "-m", "agent_orch.cli"], {**os.environ, "PYTHONPATH": path}


def run_cli(args, timeout):
    command, env = agent_orch()
    done = subprocess.run([*command, *args], capture_output=True, text=True, timeout=timeout, env=env)
    if done.returncode == 2 and "invalid choice: 'restart-windows'" in done.stderr:
        # An agent-orch older than this verb: the same outcome as an older daemon.
        print("restart windows: this agent-orch predates restart-windows", file=sys.stderr)
        return subprocess.CompletedProcess(done.args, UNSUPPORTED, json.dumps({"error_code": "unsupported_in_v2"}), "")
    return done


def listing(reply):
    lines = []
    for row in reply.get("admission") or []:
        lines.append(f"spawn freeze {row.get('host')} until {row.get('held_until')}: {row.get('reason') or ''}")
    for row in reply.get("holds") or []:
        lines.append(f"hold {row.get('resource')} owner {row.get('owner_stream')} "
                     f"expires {row.get('expires_at') or 'never'}: {row.get('reason') or ''}")
    for row in reply.get("screen") or []:
        lines.append(f"screen lease {row.get('host')} holder {row.get('holder_stream_id')} "
                     f"expires {row.get('expires_at')}")
    return lines


def read():
    try:
        done = run_cli(["restart-windows", "--json", "--timeout", "10"], READ_SECONDS)
    except FileNotFoundError:
        print("restart windows: agent-orch not found", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print(json.dumps({"error_code": "timeout"}))
        return 69
    try:
        reply = json.loads(done.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        reply = {}
    if done.returncode == 3:
        for line in listing(reply):
            print("  live " + line, file=sys.stderr)
    elif done.returncode not in (0, UNSUPPORTED, 69, 75):
        print(f"restart windows: agent-orch exit {done.returncode}: {done.stderr.strip()[-300:]}", file=sys.stderr)
    print(json.dumps(reply, separators=(",", ":")))
    return done.returncode


def only(expected, reply):
    """Exit 0 only when the live windows are exactly the one reviewed admission row and nothing else."""
    try:
        want, data = json.loads(expected), json.loads(reply)
        rows = data.get("admission") or []
        exact = (isinstance(want, dict) and set(want) == {"host", "held_until", "reason"}
                 and data.get("type") == "restart.windows.ok" and data.get("live") == 1 and len(rows) == 1
                 and data.get("counts") == {"admission": 1, "holds": 0, "screen": 0}
                 and want["held_until"] - data["read_at"] >= 600
                 and data.get("holds") == [] and data.get("screen") == []
                 and all(rows[0].get(key) == value for key, value in want.items())
                 and rows[0].get("provider") is None)
    except (AttributeError, KeyError, TypeError, ValueError):
        exact = False
    return 0 if exact else 1


def record(outcome, reply, reason, deployer, restarted=""):
    try:
        data = json.loads(reply) if reply else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    entry = {"outcome": outcome or None, "read_at": data.get("read_at"), "counts": data.get("counts"),
             "windows": listing(data) if data.get("type") == "restart.windows.ok" else [],
             "deployer": deployer}
    if outcome == "overridden":
        # Only a release that restarted owes the daemon's fact.
        entry.update(override_reason=reason, override_fact="pending" if restarted else "not_restarted")
    print(json.dumps(entry, separators=(",", ":")))
    return 0


def fact(target, preflight, reason, clock=time.monotonic):
    """Ask the serving daemon to raise restart_overrode_windows under its own principal.

    Right after its start the daemon answers before its alert store is ready. It has then
    recorded nothing, and the fact is one per release, so ask again within FACT_SECONDS."""
    end = clock() + FACT_SECONDS
    for attempt in range(FACT_SECONDS // FACT_RETRY_SECONDS, 0, -1):
        left = max(1, int(end - clock()))
        try:
            done = run_cli(["restart-windows", "--record-override", "--target", target,
                            "--preflight", preflight, "--reason", reason, "--timeout", str(min(30, left))], left)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"restart windows: override fact not sent: {type(exc).__name__}", file=sys.stderr)
            return 1
        if not done.returncode:
            return 0
        detail = (done.stdout.strip().splitlines() or [""])[-1]
        print(f"restart windows: override fact exit {done.returncode}: {detail[-300:]}", file=sys.stderr)
        if attempt == 1 or not _sink_unavailable(detail) or end - clock() <= FACT_RETRY_SECONDS:
            return done.returncode
        print(f"restart windows: alert store not ready; asking again in {FACT_RETRY_SECONDS} s", file=sys.stderr)
        subprocess.run(["sleep", str(FACT_RETRY_SECONDS)], check=False)


def _sink_unavailable(reply):
    try:
        return json.loads(reply).get("error_code") == "restart_override_sink_unavailable"
    except (ValueError, AttributeError):
        return False


def mark(path, fact_status, exit_code):
    """Record the fact's result and the final exit code in the written release record."""
    target = Path(path)
    record = json.loads(target.read_text())
    record["restart_windows"]["override_fact"] = fact_status
    record["exit_code"] = int(exit_code)
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as out:
        json.dump(record, out, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, target)
    return 0


def main(argv):
    if argv[:1] == ["read"] and len(argv) == 1:
        return read()
    if argv[:1] == ["only"] and len(argv) == 3:
        return only(*argv[1:])
    if argv[:1] == ["record"] and len(argv) in (5, 6):
        return record(*argv[1:])
    if argv[:1] == ["fact"] and len(argv) == 4:
        return fact(*argv[1:])
    if argv[:1] == ["mark"] and len(argv) == 4:
        return mark(*argv[1:])
    print("usage: restart_windows.py read | only EXPECTED REPLY | record OUTCOME REPLY REASON DEPLOYER [restarted] | fact TARGET PREFLIGHT REASON"
          " | mark RECORD FACT_STATUS EXIT_CODE",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
