"""The daemon's route to a configured peer gate runner: configuration, observation, cleanup.

Both remote programs run over `HostManager.run_command` with a dedicated
(non-multiplexed) SSH connection, so a long remote command on the shared
master can never delay them. Neither carries a hold id in its argv: the queue
matches hold ids against the full listing, and cleanup names the lock owner
only by digest, so an observation cannot see itself as a run.
"""
from __future__ import annotations

import hashlib
import json

from gate_queue import PEER_LOCK, PEER_OBSERVE_SECONDS


CLEANUP_GRACE_SECONDS = 60
CLEANUP_SECONDS = CLEANUP_GRACE_SECONDS + 15

# Linux identity is boot_id plus the /proc starttime tick, which a clock step
# cannot move. Darwin keeps lstart, as the local launcher does.
_IDENTITY = r'''
import calendar, os, platform, subprocess, time
LINUX = platform.system() == "Linux"

def boot_id():
    if LINUX:
        with open("/proc/sys/kernel/random/boot_id") as handle:
            return handle.read().strip()
    raw = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.boottime"], text=True)
    return raw.split("sec = ", 1)[1].split(",", 1)[0].strip()

def proc_stat(pid):
    with open("/proc/%d/stat" % pid, "rb") as handle:
        raw = handle.read().decode("utf-8", "replace")
    return raw, raw[raw.rindex(")") + 2:].split()

def darwin_table(pids=None):
    argv = ["/bin/ps", "-ww", "-o", "pid=,ppid=,pgid=,lstart=,stat=,command="]
    argv += ["-p", ",".join(map(str, pids))] if pids else ["-ax"]
    try:
        output = subprocess.check_output(argv, env={"LC_ALL": "C", "TZ": "UTC0"}, text=True, errors="replace")
    except subprocess.CalledProcessError as exc:
        output = exc.output or ""
    rows = {}
    for line in output.splitlines():
        fields = line.split(None, 9)
        if len(fields) >= 9 and fields[0].isdigit():
            lstart = " ".join(fields[3:8])
            rows[int(fields[0])] = {
                "pid": int(fields[0]), "ppid": int(fields[1]), "pgid": int(fields[2]), "identity": lstart,
                "started": calendar.timegm(time.strptime(lstart, "%a %b %d %H:%M:%S %Y")),
                "stat": fields[8], "command": fields[9] if len(fields) > 9 else "", "window": None,
            }
    return rows
'''

PROBE = _IDENTITY + r'''
import datetime, json, socket
LOCK = %(lock)r
boot = boot_id()
processes = []
if LINUX:
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            raw, rest = proc_stat(pid)
            with open("/proc/%%d/cmdline" %% pid, "rb") as handle:
                argv = [part.decode("utf-8", "replace") for part in handle.read().split(b"\0") if part]
        except (OSError, ValueError, IndexError):
            continue
        window = None
        try:
            with open("/proc/%%d/environ" %% pid, "rb") as handle:
                for item in handle.read().split(b"\0"):
                    if item.startswith(b"PENTACLE_GATE_WINDOW="):
                        window = item.split(b"=", 1)[1].decode("utf-8", "replace")
                        break
        except OSError:
            pass
        processes.append({
            "pid": pid, "ppid": int(rest[1]), "pgid": int(rest[2]), "stat": rest[0],
            "identity": "%%s:%%s" %% (boot, rest[19]), "started": int(rest[19]),
            "command": " ".join(argv) or "[" + raw[raw.index("(") + 1:raw.rindex(")")] + "]", "window": window,
        })
else:
    processes = list(darwin_table().values())
owner = None
try:
    with open(os.path.join(LOCK, "owner")) as handle:
        owner = handle.read()
except OSError:
    pass
print(json.dumps({
    "host": socket.gethostname(), "system": platform.system(), "boot_id": boot,
    "cpu_load_1m": os.getloadavg()[0], "logical_cores": os.cpu_count(),
    "clock": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    "processes": processes, "lock": {"exists": os.path.isdir(LOCK), "owner": owner},
}))
''' % {"lock": PEER_LOCK}

CLEANUP = _IDENTITY + r'''
import hashlib, json, signal, sys
LOCK = %(lock)r
GRACE = %(grace)d
targets, digest, release = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3] == "1"
boot = boot_id()

def current(pid):
    if LINUX:
        try:
            _, rest = proc_stat(pid)
        except (OSError, ValueError, IndexError):
            return None
        return None if rest[0] == "Z" else ("%%s:%%s" %% (boot, rest[19]), int(rest[2]))
    row = darwin_table([pid]).get(pid)
    return None if row is None or row["stat"].startswith("Z") else (row["identity"], row["pgid"])

def alive(pgid):
    # A group of unreaped zombies still answers killpg(pgid, 0) (EPERM on
    # Darwin), so read the table for a live member instead.
    if LINUX:
        for name in os.listdir("/proc"):
            if name.isdigit():
                try:
                    _, rest = proc_stat(int(name))
                except (OSError, ValueError, IndexError):
                    continue
                if int(rest[2]) == pgid and rest[0] != "Z":
                    return True
        return False
    return any(row["pgid"] == pgid and not row["stat"].startswith("Z") for row in darwin_table().values())

results, groups = {}, []
for target in targets:
    seen = current(target["pid"])
    if seen is None:
        results[str(target["pid"])] = "gone"
    elif seen != (target["identity"], target["pgid"]):
        results[str(target["pid"])] = "identity_mismatch"
    else:
        try:
            os.killpg(target["pgid"], signal.SIGTERM)
            groups.append(target["pgid"])
            results[str(target["pid"])] = "killed"
        except ProcessLookupError:
            results[str(target["pid"])] = "gone"
deadline = time.monotonic() + GRACE
while any(alive(pgid) for pgid in groups) and time.monotonic() < deadline:
    time.sleep(0.5)
for pgid in groups:
    if alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

def carriers():
    """Live processes still carrying the hold, matched by digest so argv never names it."""
    def carries(tokens):
        return any(hashlib.sha256(token.encode()).hexdigest() == digest for token in tokens)
    found = []
    if LINUX:
        for name in os.listdir("/proc"):
            if not name.isdigit() or int(name) == os.getpid():
                continue
            try:
                _, rest = proc_stat(int(name))
                with open("/proc/%%s/cmdline" %% name, "rb") as handle:
                    tokens = [part.decode("utf-8", "replace") for part in handle.read().split(b"\0") if part]
            except (OSError, ValueError, IndexError):
                continue
            try:
                with open("/proc/%%s/environ" %% name, "rb") as handle:
                    tokens += [item.split(b"=", 1)[1].decode("utf-8", "replace")
                               for item in handle.read().split(b"\0") if item.startswith(b"PENTACLE_GATE_WINDOW=")]
            except OSError:
                pass
            if rest[0] != "Z" and carries(tokens):
                found.append(int(name))
    else:
        found = [pid for pid, row in darwin_table().items()
                 if pid != os.getpid() and not row["stat"].startswith("Z") and carries(row["command"].split())]
    return sorted(found)

remaining = sorted(set(carriers() + [pgid for pgid in groups if alive(pgid)])) if release else []
lock = "absent"
if os.path.isdir(LOCK):
    lock = "kept"
    try:
        with open(os.path.join(LOCK, "owner")) as handle:
            owner = handle.read()
    except OSError:
        owner = None
    if (release and owner is not None and not remaining and "identity_mismatch" not in results.values()
            and hashlib.sha256(owner.encode()).hexdigest() == digest):
        os.unlink(os.path.join(LOCK, "owner"))
        os.rmdir(LOCK)
        lock = "removed"
print(json.dumps({"results": results, "lock": lock, "remaining": remaining}))
''' % {"lock": PEER_LOCK, "grace": CLEANUP_GRACE_SECONDS}


class GatePeerRoute:
    """Adapter from the gate queue's peer seam to the daemon's HostManager."""

    def __init__(self, hosts):
        self.hosts = hosts

    def runner(self, host):
        machine = self.hosts.peers.get(host)
        if machine is None or not machine.gate_runner_profiles:
            return None
        config = {"profiles": list(machine.gate_runner_profiles)}
        if machine.gate_runner_hostname:
            config["hostname"] = machine.gate_runner_hostname
        return config

    async def _run(self, host, *argv, timeout):
        code, out, err = await self.hosts.run_command(
            host, "python3", "-c", *argv, timeout=timeout, multiplex=False, checked=True)
        if code:
            raise OSError(f"peer command exited {code}: {err.strip()[-200:]}")
        return json.loads(out)

    async def observe(self, host):
        return await self._run(host, PROBE, timeout=PEER_OBSERVE_SECONDS)

    async def cleanup(self, host, hold_id, targets, *, release_lock=True):
        digest = hashlib.sha256(hold_id.encode()).hexdigest()
        return await self._run(host, CLEANUP, json.dumps(targets), digest, "1" if release_lock else "0",
                               timeout=CLEANUP_SECONDS)
