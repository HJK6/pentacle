#!/usr/bin/env python3
"""Run a bundled commit's gate on a configured peer."""
import argparse
import base64
import hashlib
import inspect
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[1]
ROOT = SERVICE.parents[1]
sys.path.insert(0, str(SERVICE))
import machines
from tools.gate_base import AUTHORITY, PIN_REF, SHA, TARGET_REF


def closed_env(scratch, venv, tier="contract", tool_bin=None, window="gate-peer", evidence=None):
    sys.path.insert(0, str(scratch / "repo" / "scripts"))
    import gate_env

    config = gate_env.load_config()
    profile = config["profiles"]["pentacle"]
    platform = "darwin" if sys.platform == "darwin" else "linux"
    path = os.pathsep.join([*([str(tool_bin)] if tool_bin else []), str(venv / "bin"), *config["search_path"][platform], *config["system_path"]])
    tools = {n: {"path": p} for n in ("node", "npm", "tmux") if (p := shutil.which(n, path=path))}
    locale = "en_US.UTF-8" if platform == "darwin" else "C.UTF-8"
    env = gate_env.build_env(
        config, profile, profile["targets"]["v2-pytest" if tier == "file" else "v2-contract"],
        checkout=scratch / "repo", toolchain=tools,
        venv=venv, home=scratch / "home", tmp=scratch / "tmp", locale_name=locale,
        evidence=evidence or scratch / "evidence", attempt_id="peer", pass_env={}, ambient={},
        # The peer serves no live daemon; the window records the queue lease, or that a direct run was deliberate.
        extra={"TMUX_TMPDIR": str(scratch / "tmp"), "PENTACLE_GATE_WINDOW": window},
    )
    if tool_bin:
        env["PATH"] = str(tool_bin) + os.pathsep + env["PATH"]
    return env


# The peer runs the gate_env profile and keeps its originals: attempt, terminal
# and tier outputs stay unredacted in a private root named by the run id, with a
# SHA-256 manifest written before anything is copied, redacted or deleted. The
# FD reads them with --inspect and removes them with --forget, or the next run
# prunes them after seven days.
_RETAIN_COMMON = r'''
import hashlib, json, re
RETAIN = Path.home() / ".local/state/pentacle-peer-gate"
KEEP_SECONDS = 7 * 86400
RUN = re.compile(r"^(hold-)?[0-9a-f]{32}$")

def digest(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(block)
    return hasher.hexdigest()

def listing(root):
    return {str(p.relative_to(root)): p for p in sorted(root.rglob("*")) if p.is_file() and p.name != "manifest.json"}
'''

REMOTE = _RETAIN_COMMON + r'''
import base64
import getpass
import io
import signal
import socket
import subprocess
import tarfile
import tempfile
import time
sys.dont_write_bytecode = True
venv, url, commit, tier, workers, run_id, min_free_mb, selected, tool_bin, purpose, spec, pin_arg, bundle_sha, subject_tree = sys.argv[1:]
TARGETS = {"contract": "v2-contract", "unit": "v2-unit", "merge": "v2-merge"}
request = json.loads(selected) if tier == "target" else None
if request:
    TARGETS[tier] = request["target"]
if not RUN.match(run_id):
    raise ValueError("invalid run id")
if tool_bin:
    relative = Path(tool_bin)
    home = Path.home().resolve()
    tool_bin = (home / relative).resolve()
    if relative.is_absolute() or not tool_bin.is_relative_to(home) or not tool_bin.is_dir():
        raise ValueError("invalid tool-bin")
def created(path):
    try:
        return float(json.loads((path / "manifest.json").read_text())["created_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return path.stat().st_mtime

def seal(exit_code, output):
    """Write runner.log and the manifest of every original, before anything leaves the root."""
    if output is not None:
        (root / "runner.log").write_bytes(output)
    terminal = next(iter(sorted(evidence.glob("attempts/*/[0-9][0-9][0-9][0-9]-terminal.json"))), None)
    try:
        outcome = json.loads(terminal.read_text()).get("outcome") if terminal else None
    except ValueError:
        outcome = None
    manifest = {"schema": "pentacle.peer-gate-retained.v1", "run_id": run_id, "commit": commit, "tier": tier,
                "target": TARGETS.get(tier, "file"), "attempt_id": terminal.parent.name if terminal else None,
                "outcome": outcome, "exit_code": exit_code, "created_at": started, "finished_at": time.time(),
                "files": {name: {"sha256": digest(path), "bytes": path.stat().st_size} for name, path in listing(root).items()}}
    if request:
        manifest.update(runner_host=socket.gethostname().split(".")[0].lower(),
                        request_sha256=hashlib.sha256(selected.encode()).hexdigest())
        if terminal and exit_code == 0:
            # Validate the originals, before transport redaction changes event bytes.
            index = json.loads((evidence / "test-attempts.v1.json").read_text())
            [attempt] = index["attempts"]
            event = json.loads(terminal.read_text())
            manifest["verified_attempt"] = (
                attempt["attempt_id"] == terminal.parent.name == event["attempt_id"]
                and attempt["target"] == request["target"]
                and attempt["series_id"] == (request["series"] or run_id)
                and attempt["spec_id"] == spec and attempt["status"] == "complete"
                and attempt["identities"]["source"] == {"sha": commit, "dirty": False}
                and attempt["primary_outcome"] == "pass" and event["stage"] == "subject_started"
                and event["effective_selection"] == request["select"])
    if pin_arg:
        manifest.update(bundle_sha256=bundle_sha, subject_tree=subject_tree)
    (root / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")

def return_evidence(paths):
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
        for path in [*paths, root / "runner.log", root / "manifest.json"]:
            data = path.read_bytes()
            # The manifest crosses byte-exact so its digest matches the original.
            for item in (getpass.getuser(), socket.gethostname()) if path.name != "manifest.json" else ():
                data = data.replace(item.encode(), b"[redacted]")
            info = tarfile.TarInfo(path.name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

class BasePinMismatch(ValueError):
    pass

root = sealed = None
lock = Path("/tmp") / "pentacle-peer-gate.lock"
try:
    lock.mkdir(mode=0o700)
except FileExistsError:
    owner = (lock / "owner").read_text() if (lock / "owner").is_file() else "unknown"
    print("busy owner=" + owner, file=sys.stderr)
    sys.exit(73)
try:
    (lock / "owner").write_text(run_id)
    if shutil.disk_usage("/tmp").free < int(min_free_mb) * 1048576:
        raise RuntimeError("insufficient scratch space")
    RETAIN.mkdir(mode=0o700, parents=True, exist_ok=True)
    RETAIN.chmod(0o700)
    started = time.time()
    for path in RETAIN.iterdir():
        if RUN.match(path.name) and path.name != run_id and path.is_dir() and started - created(path) > KEEP_SECONDS:
            shutil.rmtree(path, ignore_errors=True)
    evidence = RETAIN / run_id / "evidence"
    (RETAIN / run_id).mkdir(mode=0o700)  # one invocation per run id: an existing root would mix two runs
    root = RETAIN / run_id
    with tempfile.TemporaryDirectory(prefix="peer-gate-", dir="/tmp") as directory:
        scratch = Path(directory)
        repo = scratch / "repo"
        for name in ("home", "tmp"):
            (scratch / name).mkdir()
        bundle = scratch / "candidate.bundle"
        bundle.write_bytes(sys.stdin.buffer.read())
        git_env = {"HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"), "PATH": os.defpath,
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo if repo.exists() else scratch,
                                           env=git_env, stderr=subprocess.PIPE, text=True).strip()

        pin_path = None
        if pin_arg:
            pin_bytes = base64.b64decode(pin_arg, validate=True)
            pin = json.loads(pin_bytes)
            pin_path = root / "base-pin.json"
            pin_path.write_bytes(pin_bytes)
            if digest(bundle) != bundle_sha:
                raise BasePinMismatch("transported bundle digest does not match booking")
            ref = pin["fetched_ref"]
            if not re.fullmatch(r"refs/pentacle/gate-targets/[0-9a-f]{32}", ref):
                raise BasePinMismatch("invalid bundled gate target ref")
            advertised = {name: oid for oid, name in
                          (line.split() for line in git("bundle", "list-heads", str(bundle)).splitlines())}
            if advertised != {"HEAD": commit, ref: pin["target_tip"]}:
                raise BasePinMismatch("transported bundle lacks the booked candidate or target ref")

        git("clone", "-q", "--no-checkout", url, str(repo))
        if pin_path:
            try:
                git("fetch", "-q", "--no-tags", "--no-write-fetch-head", str(bundle), commit, f"{ref}:{ref}")
                git("checkout", "-q", "--detach", commit)
                if (git("rev-parse", "HEAD", "HEAD^{tree}").splitlines() != [commit, subject_tree]
                        or git("rev-parse", ref + "^{commit}") != pin["target_tip"]):
                    raise BasePinMismatch("peer checkout or imported gate target does not match booking")
            except subprocess.CalledProcessError as exc:
                raise BasePinMismatch("could not import the booked candidate and gate target") from exc
        else:
            git("fetch", "-q", str(bundle), commit)
            git("checkout", "-q", "--detach", commit)
        window = run_id if run_id.startswith("hold-") else "gate-peer"
        limit = None
        if tier == "file":
            evidence.mkdir()
            runner = repo / "services/chat-stream-v2/tools/run_gate.py"
            path = (repo / selected).resolve()
            suite = (repo / "services/chat-stream-v2/tests/soak").resolve()
            full_soak = selected == str(suite.relative_to(repo.resolve())) and path == suite and path.is_dir()
            if not path.is_relative_to(suite.parent) or not (path.is_file() or full_soak):
                raise ValueError("invalid test path")
            if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=git_env).strip() != commit.encode():
                raise ValueError("checkout commit mismatch")
            cmd = [str(Path(venv) / "bin/python"), "-m", "pytest", str(path), "-q", "-p", "no:cacheprovider",
                   "--junitxml", str(evidence / "file-junit.xml")]
            limit = 15000 if full_soak else 2400
            if path.is_relative_to(suite):
                cmd = [cmd[0], str(runner.with_name("scheduled_admission.py")), "--soak-sockets",
                       "--envelope-s", str(limit), "--receipt", str(evidence / "soak-bound.json"),
                       "--", *cmd, "-m", ""]
                limit += 60  # Let the bounded runner finish socket cleanup before the outer timeout.
            env = closed_env(scratch, Path(venv), tier, tool_bin, window, evidence)
            cwd = repo / "services/chat-stream-v2"
        else:
            # gate_env resolves its own toolchain from this PATH and builds its own
            # closed environment. The run id as its series carries the hold in its
            # argv, and the declared window makes its subject's whole tree carriers.
            cmd = [str(Path(venv) / "bin/python"), str(repo / "scripts/gate_env.py"), "run", "--profile", "pentacle",
                   "--workspace", str(scratch / "w"), "--target", TARGETS[tier], "--evidence-dir", str(evidence),
                   "--attempt-manifest", str(root / "attempts.json"), "--series", run_id, "--purpose", purpose,
                   "--pass-env", "PENTACLE_GATE_WINDOW", *(["--spec", spec] if spec else [])]
            if request:
                if request["series"]:
                    cmd[cmd.index("--series") + 1] = request["series"]
                for item in request["select"]:
                    cmd.extend(["--select", item])
                for key in ("shard_index", "shard_count", "timeout_seconds", "prior_attempt", "instruction_digest"):
                    if request.get(key) is not None:
                        cmd.append("--" + key.replace("_", "-") + "=" + str(request[key]))
                for key in ("changed_tests", "history_complete", "rebuild", "hook_suite"):
                    if request.get(key):
                        cmd.append("--" + key.replace("_", "-"))
                # gate_env checks the imported HEAD and current quarantine before preparation
                # and immediately before launching its subject.
                home = scratch.resolve() / "w" / "runs" / "00000000" / "home"
                cmd.extend(["--queued-commit", commit, "--queued-home-bytes", str(len(os.fsencode(home)))])
            if pin_path:
                cmd.extend(("--base-pin", str(pin_path)))
            user = getpass.getuser()
            env = {"PATH": os.pathsep.join([*([str(tool_bin)] if tool_bin else []), str(Path(venv) / "bin"), os.defpath]),
                   "HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"), "LANG": "C.UTF-8",
                   "USER": user, "LOGNAME": user, "PENTACLE_GATE_WINDOW": window}
            if request and "instruction_root" in request:
                env["AGENT_ORCH_MEMORY_REPO"] = request["instruction_root"]
                cmd.extend(["--pass-env", "AGENT_ORCH_MEMORY_REPO"])
            cwd = repo
        # From here the queue's cleanup signals this whole group. gate_env answers by
        # stopping its subject and writing its terminal, so this wrapper outlives the
        # signal to seal the root; the cleanup's SIGKILL still bounds a hang.
        signal.signal(signal.SIGTERM, lambda *_: None)
        result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=limit, umask=0o022)  # same as run_gate.py
        seal(result.returncode, result.stdout + result.stderr)
        sealed = True
        gate = evidence / "gate"
        if tier == "file":
            chosen = [p for p in sorted(evidence.iterdir()) if p.is_file() and (p.name == "file-junit.xml" or p.suffix == ".json")]
        else:
            chosen = [p for p in (gate / ("v2-" + tier + "-evidence.json"), evidence / "test-attempts.v1.json") if p.is_file()]
            chosen += sorted(evidence.glob("attempts/*/[0-9][0-9][0-9][0-9]-*.json"))
            if request and gate.is_dir():
                chosen += [p for p in sorted(gate.iterdir()) if p.is_file() and not p.is_symlink()
                           and (p.name in ("pytest.junit.xml", "quarantine.json.final", "npm-test-summary.json")
                                or p.name.endswith(("-evidence.json", ".junit.xml", ".log")))]
            if tier == "merge" and gate.is_dir():
                chosen += [p for p in sorted(gate.iterdir()) if p.is_file() and p.name.endswith((".junit.xml", ".log"))]
        return_evidence(chosen)
        sys.exit(result.returncode)
except BasePinMismatch as exc:
    refusal = root / "peer-base-pin-refusal.json"
    refusal.write_text(json.dumps({"reason": "gate_base_mismatch", "detail": str(exc),
                                  "candidate_sha": commit, "window": run_id, "base_pin": dict(pin, verified=False),
                                  "subject_started": False}) + "\n")
    seal(2, ("gate_base_mismatch: " + str(exc) + "\n").encode())
    sealed = True
    return_evidence([refusal])
    print("gate_base_mismatch: " + str(exc), file=sys.stderr)
    sys.exit(2)
except Exception as exc:
    reason = exc.cmd[1] if isinstance(exc, subprocess.CalledProcessError) else type(exc).__name__
    print("peer failure: " + str(reason), file=sys.stderr)
    sys.exit(1)
finally:
    if root is not None and not sealed:
        try:
            seal(None, None)  # a failed or timed-out run still names what it left behind
        except Exception:  # never at the cost of releasing the lock below
            pass
    try:
        if (lock / "owner").read_text() == run_id:
            (lock / "owner").unlink()
            lock.rmdir()
    except OSError:
        pass
'''

# Inspect and forget name the run only by digest, so neither is ever seen as a
# process carrying the hold.
MAINTAIN = _RETAIN_COMMON + r'''
import subprocess
action, wanted = sys.argv[1:]
SHOWN = "~/.local/state/pentacle-peer-gate/"  # never the peer's absolute home, which names its user
root = next((p for p in RETAIN.iterdir() if RUN.match(p.name) and hashlib.sha256(p.name.encode()).hexdigest() == wanted),
            None) if RETAIN.is_dir() else None
if root is None:
    print(json.dumps({"retained": False}))
    sys.exit(0 if action == "forget" else 1)

def carries(tokens):
    return any(hashlib.sha256(token).hexdigest() == wanted for token in tokens)

def live():
    try:
        if carries([(Path("/tmp") / "pentacle-peer-gate.lock" / "owner").read_bytes()]):
            return True
    except OSError:
        pass
    if os.path.isdir("/proc/self"):
        for name in os.listdir("/proc"):
            try:
                with open("/proc/%s/cmdline" % name, "rb") as handle:
                    tokens = handle.read().split(b"\0")
                with open("/proc/%s/environ" % name, "rb") as handle:
                    tokens += [item.split(b"=", 1)[1] for item in handle.read().split(b"\0")
                               if item.startswith(b"PENTACLE_GATE_WINDOW=")]
            except OSError:
                continue
            if carries(tokens):
                return True
        return False
    rows = subprocess.run(["/bin/ps", "-ax", "-ww", "-o", "command="], capture_output=True).stdout
    return any(carries(line.split()) for line in rows.splitlines())

if action == "forget":
    if live():
        print(json.dumps({"retained": True, "removed": False, "reason": "live"}))
        sys.exit(75)
    shutil.rmtree(root)
    print(json.dumps({"retained": True, "removed": True, "root": SHOWN + root.name}))
    sys.exit(0)
files = listing(root)
try:
    raw = (root / "manifest.json").read_bytes()
    manifest = json.loads(raw)
except (OSError, ValueError):
    raw, manifest = None, {"files": {}}
recorded = manifest.get("files", {})
mismatched = sorted(name for name, entry in recorded.items()
                    if name in files and entry != {"sha256": digest(files[name]), "bytes": files[name].stat().st_size})
missing = sorted(set(recorded) - set(files))
extra = sorted(set(files) - set(recorded))
report = {"root": SHOWN + root.name, "manifest_sha256": hashlib.sha256(raw).hexdigest() if raw else None,
          "ok": raw is not None and not (mismatched or missing or extra), "mismatched": mismatched,
          "missing": missing, "extra": extra, "live": live(),
          **{key: manifest.get(key) for key in ("run_id", "commit", "tier", "target", "attempt_id", "outcome", "exit_code")}}
print(json.dumps(report, indent=1, sort_keys=True))
sys.exit(0 if report["ok"] else 1)
'''

RUN_ID = re.compile(r"^(hold-)?[0-9a-f]{32}$")  # a hold, or a direct run's random id
HOLD_ID = re.compile(r"hold-[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
PIN_FIELDS = {"remote", "target_ref", "candidate_sha", "fetched_ref", "target_tip",
              "merge_base", "pinned_at", "verified"}
ATTEMPT_RECORD = re.compile(r"^[0-9]{4}-(started|prepared|subject_started|terminal)\.json$")
TIMEOUTS = {"target": 14520, "contract": 1800, "unit": 18600, "merge": 12600}  # each includes gate_env's own prepare


def _check_pin(pin, candidate):
    if not isinstance(pin, dict) or pin.keys() != PIN_FIELDS or pin["verified"] is not True:
        raise ValueError("missing or unsuccessful pre-booking base pin")
    if pin["remote"] != AUTHORITY or pin["target_ref"] != TARGET_REF:
        raise ValueError("pin does not name the authoritative target")
    if pin["candidate_sha"] != candidate:
        raise ValueError("pin candidate does not match the booked commit")
    for name, pattern in (("candidate_sha", SHA), ("target_tip", SHA), ("merge_base", SHA), ("fetched_ref", PIN_REF)):
        if not isinstance(pin[name], str) or not pattern.fullmatch(pin[name]):
            raise ValueError(f"invalid pin field {name}")
    try:
        if datetime.fromisoformat(pin["pinned_at"]).utcoffset() is None:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValueError("pin timestamp needs a timezone") from exc


def _record_pin_refusal(args, pin, window, detail):
    provenance = {"remote": AUTHORITY, "target_ref": TARGET_REF, "candidate_sha": args.commit,
                  "target_tip": None, "merge_base": None, "fetched_ref": None, "verified": False}
    if isinstance(pin, dict):
        for name, pattern in (("target_tip", SHA), ("merge_base", SHA), ("fetched_ref", PIN_REF)):
            value = pin.get(name)
            if isinstance(value, str) and pattern.fullmatch(value):
                provenance[name] = value
    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    (args.evidence_dir / "peer-base-pin-refusal.json").write_text(json.dumps({
        "reason": "gate_base_mismatch", "detail": detail, "window": window,
        "base_pin": provenance, "subject_started": False,
    }) + "\n")


def _held_bundle(args, window, origin):
    pin = None
    try:
        if not args.base_pin or len(args.base_pin) > 4096:
            raise ValueError("held merge requires a pre-booking base pin")
        pin = json.loads(base64.b64decode(args.base_pin, validate=True))
        _check_pin(pin, args.commit)
        if origin != AUTHORITY:
            raise ValueError("held peer clone requires the authoritative repository")
        if not SHA.fullmatch(args.subject_tree or ""):
            raise ValueError("held merge requires the booked subject tree")
        bundle = Path(args.bundle).read_bytes()
        if not SHA256.fullmatch(args.bundle_sha256 or "") or hashlib.sha256(bundle).hexdigest() != args.bundle_sha256:
            raise ValueError("bundle digest does not match booking")
        # Verify the very bytes that cross SSH, even if the supplied path is later replaced.
        with tempfile.TemporaryDirectory(prefix="peer-bundle-") as directory:
            snapshot = Path(directory) / "candidate.bundle"
            snapshot.write_bytes(bundle)
            heads = _bundle_heads(snapshot)
        if heads != {"HEAD": args.commit, pin["fetched_ref"]: pin["target_tip"]}:
            raise ValueError("bundle lacks the booked candidate or target ref")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _record_pin_refusal(args, pin, window, str(exc))
        raise ValueError("gate_base_mismatch: " + str(exc)) from exc
    return bundle


def _bundle_heads(path):
    cmd = ["git", "-C", str(ROOT), "bundle"]
    verify = subprocess.run([*cmd, "verify", path], capture_output=True)
    heads = subprocess.run([*cmd, "list-heads", path], capture_output=True, text=True)
    if verify.returncode or heads.returncode:
        raise ValueError("bundle does not contain commit")
    return {name: oid for oid, name in (line.split() for line in heads.stdout.splitlines())}


def _maintain(args):
    hold = args.inspect or args.forget
    if not RUN_ID.match(hold):
        print("peer failure: invalid run id", file=sys.stderr)
        return 2
    peer = next((m for m in machines.load_machines() if m.name == args.peer and m.ssh_target), None)
    if peer is None:
        print("peer failure: unknown peer " + args.peer, file=sys.stderr)
        return 2
    command = shlex.join(["python3", "-c", "import os, shutil, sys\nfrom pathlib import Path\n" + MAINTAIN,
                          "inspect" if args.inspect else "forget", hashlib.sha256(hold.encode()).hexdigest()])
    try:
        result = subprocess.run(machines.ssh_command(peer.ssh_target, command, multiplex=False),
                                capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        print("peer failure: " + type(exc).__name__, file=sys.stderr)
        return 1
    sys.stdout.write(result.stdout.decode(errors="replace"))
    sys.stderr.write(result.stderr.decode(errors="replace"))
    return result.returncode


def _gate_request(args):
    """Recheck the issuing checkout and the closed request after waiting for a lease."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import gate_env
    data = json.loads(args.gate_request)
    if not isinstance(data, dict) or data.get("target") not in gate_env.routing.PORTABLE:
        raise ValueError("invalid peer target")
    try:
        gate_env.require_queued_source(gate_env.source_identity(ROOT), args.commit)
        gate_env.require_live_quarantine(ROOT)
    except gate_env.SetupFailure as exc:
        raise ValueError(str(exc)) from exc
    profile = gate_env.load_config()["profiles"]["pentacle"]
    target = profile["targets"][data["target"]]
    if (not args.spec or not isinstance(data.get("select"), list)
            or not all(isinstance(item, str) and not item.startswith("-") for item in data["select"])
            or ("instruction_root" in data and (data["target"] != "cli-pytest"
                or not SHA256.fullmatch(data.get("instruction_digest", ""))))):
        raise ValueError("invalid peer selection")
    settings = gate_env.routing.settings()
    if settings["peer"] != args.peer or data.get("settings_digest") != gate_env.ga.digest_of(settings):
        raise ValueError("issuer routing settings changed after admission")
    return data, target


def _check_target_result(args, request, target, evidence, run_id, hostname):
    """Never substitute the admission receipt for a successful peer terminal."""
    manifest = json.loads(evidence["manifest.json"])
    expected = dict(run_id=run_id, target=request["target"], commit=args.commit, outcome="pass",
                    exit_code=0, subject_tree=args.subject_tree, bundle_sha256=args.bundle_sha256,
                    runner_host=hostname.split(".")[0].lower(), verified_attempt=True,
                    request_sha256=hashlib.sha256(args.gate_request.encode()).hexdigest())
    if any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError("peer manifest identity or verdict mismatch")
    if target["kind"] == "run_gate":
        result = json.loads(evidence["v2-" + target["gate"] + "-evidence.json"])
        if result["sha"] != args.commit:
            raise ValueError("runner evidence commit mismatch")
    elif target["kind"] == "pytest_files":
        ET.fromstring(evidence["pytest.junit.xml"])
        if target.get("quarantine_suite") and not request.get("hook_suite"):
            if json.loads(evidence["quarantine.json.final"]).get("complete") is not True:
                raise ValueError("incomplete peer pytest witness")
    else:
        json.loads(evidence["npm-test-summary.json"])
    if not manifest.get("attempt_id") or not any(
            key.endswith("-terminal.json") and json.loads(value).get("outcome") == "pass"
            for key, value in evidence.items()):
        raise ValueError("missing successful peer attempt")
    print("runner host=" + manifest["runner_host"] + " target=" + request["target"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog="Remove a stale lock only after owner verification.")
    parser.add_argument("--peer", required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--inspect", metavar="RUN", help="verify a retained run against its manifest (read-only)")
    action.add_argument("--forget", metavar="RUN", help="remove a retained run; refused while it is live, so verify it with --inspect first")
    maintaining = bool({"--inspect", "--forget"} & {arg.split("=", 1)[0] for arg in (argv or sys.argv[1:])})
    for name in ("bundle", "commit", "venv"):
        parser.add_argument("--" + name, required=not maintaining)
    parser.add_argument("--tier", choices=("unit", "contract", "file", "merge", "target"), required=not maintaining)
    parser.add_argument("--gate-request", help=argparse.SUPPRESS)
    parser.add_argument("--attempt-manifest", type=Path)
    parser.add_argument("--path")
    parser.add_argument("--tool-bin", help="peer-home-relative tool directory")
    parser.add_argument("--evidence-dir", type=Path, required=not maintaining)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=2,
                        help="accepted for compatibility; the gate_env target sets unit workers")
    parser.add_argument("--purpose", choices=("acceptance", "diagnostic", "negative_control"),
                        help="gate_env attempt purpose (default: acceptance under a lease, else diagnostic)")
    parser.add_argument("--spec", help="gate_env attempt spec id")
    parser.add_argument("--base-pin", help="base64-encoded original pin from before booking a held merge")
    parser.add_argument("--bundle-sha256", help="SHA-256 of the bundle frozen before booking a held merge")
    parser.add_argument("--subject-tree", help="tree SHA-1 of the subject frozen before booking a held merge")
    args = parser.parse_args(argv)
    if args.inspect or args.forget:
        return _maintain(args)
    try:
        if (args.tier == "file") != bool(args.path) or (args.path and
                not args.path.startswith("services/chat-stream-v2/tests/")):
            raise ValueError("invalid path for tier")
        # Under a peer lease the hold id names the remote run, its lock and its window, which is
        # how the issuing queue binds and cleans up this execution.
        leased = os.environ.get("PENTACLE_GATE_HOST")
        if leased is not None and leased != args.peer:
            raise ValueError(f"gate host {leased} does not match --peer {args.peer}")
        window = os.environ.get("PENTACLE_GATE_WINDOW", "")
        routed = args.tier == "target"
        if routed != bool(args.gate_request) or (routed and (not leased or not HOLD_ID.fullmatch(window))):
            raise ValueError("a routed target requires a peer lease and a gate request")
        if routed:
            request, target = _gate_request(args)
        held_merge = args.tier in ("target", "merge") and (leased is not None or window.startswith("hold-"))
        if held_merge and (not leased or not HOLD_ID.fullmatch(window)):
            detail = "held peer merge requires a native host and hold"
            _record_pin_refusal(args, None, window, detail)
            raise ValueError("gate_base_mismatch: " + detail)
        if not held_merge and any((args.base_pin, args.bundle_sha256, args.subject_tree)):
            raise ValueError("base pin booking arguments require a held peer merge")
        run_id = window if leased and window.startswith("hold-") else os.urandom(16).hex()
        origin = subprocess.check_output(["git", "-C", str(ROOT), "remote", "get-url", "origin"], text=True).strip()
        if held_merge:
            bundle = _held_bundle(args, window, origin)
        else:
            if args.commit not in _bundle_heads(args.bundle).values():
                raise ValueError("bundle does not contain commit")
            bundle = Path(args.bundle).read_bytes()
        peer = next(m for m in machines.load_machines() if m.name == args.peer and m.ssh_target)
        code = "import os, shutil, sys\nfrom pathlib import Path\n" + inspect.getsource(closed_env) + "\n" + REMOTE
        floor = json.loads((ROOT / "scripts/gate-env.json").read_text())["min_free_mb"]
        purpose = args.purpose or ("acceptance" if leased else "diagnostic")
        if args.spec and not re.match(r"^[A-Za-z0-9._:-]{1,128}$", args.spec):
            raise ValueError("invalid spec id")
        command = shlex.join(["python3", "-c", code, args.venv, origin, args.commit, args.tier,
                              str(args.workers), run_id, str(floor), args.gate_request or args.path or "", args.tool_bin or "",
                              purpose, args.spec or "", args.base_pin or "", args.bundle_sha256 or "",
                              args.subject_tree or ""])
        timeout = (15600 if args.path == "services/chat-stream-v2/tests/soak" else 2700) if args.tier == "file" \
            else TIMEOUTS[args.tier]
        result = subprocess.run(machines.ssh_command(peer.ssh_target, command, multiplex=False),
                                input=bundle, capture_output=True, timeout=timeout)
        evidence = {}
        if routed:
            args.evidence_dir = args.evidence_dir / run_id
        if result.stdout:
            args.evidence_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:gz") as archive:
                for item in archive:
                    if item.isfile() and Path(item.name).name == item.name and (
                        item.name in ("v2-" + args.tier + "-evidence.json", "runner.log", "manifest.json",
                                      "peer-base-pin-refusal.json") or
                        (args.tier != "file" and (item.name == "test-attempts.v1.json" or ATTEMPT_RECORD.match(item.name))) or
                        (args.tier == "file" and (item.name == "file-junit.xml" or item.name.endswith(".json"))) or
                        (routed and item.name in ("pytest.junit.xml", "quarantine.json.final", "npm-test-summary.json")) or
                        (routed and item.name.endswith("-evidence.json")) or
                        (args.tier in ("merge", "target") and item.name.endswith((".junit.xml", ".log")))
                    ):
                        data = archive.extractfile(item).read()
                        for name in (args.peer, peer.ssh_target) if item.name != "manifest.json" else ():
                            data = data.replace(name.encode(), b"[redacted]")
                        evidence[item.name] = data
                        (args.evidence_dir / item.name).write_bytes(data)
        print("peer run id=" + run_id)
        if "manifest.json" in evidence:
            print("peer manifest sha256=" + hashlib.sha256(evidence["manifest.json"]).hexdigest())
        if args.tier == "file" and result.returncode != 73:
            junit = evidence.get("file-junit.xml")
            if result.returncode not in (0, 1) or not junit:
                raise ValueError(result.stderr.decode(errors="replace").strip() or "missing file verdict")
            if args.path.split("/")[:4] == ["services", "chat-stream-v2", "tests", "soak"]:
                suite = ET.fromstring(junit).find("testsuite")
                counts = {key: int(suite.get(key, 0)) for key in ("tests", "errors", "failures", "skipped")} if suite is not None else {}
                if (not counts or not counts["tests"] or (counts["tests"] <= counts["errors"] and not counts["failures"]) or counts["skipped"]
                        or (not result.returncode and (counts["errors"] or counts["failures"]))):
                    raise ValueError("incomplete soak verdict")
        if routed and not result.returncode:
            _check_target_result(args, request, target, evidence, run_id,
                                 getattr(peer, "gate_runner_hostname", None) or args.peer)
        if routed and args.attempt_manifest and "manifest.json" in evidence:
            from gate_attempts import register_in_manifest
            manifest = json.loads(evidence["manifest.json"])
            if manifest.get("attempt_id"):
                register_in_manifest(args.attempt_manifest, dict(
                    attempt_id=manifest["attempt_id"], spec_id=args.spec, series_id=request["series"] or run_id,
                    host=manifest["runner_host"], evidence_root=f"~/.local/state/pentacle-peer-gate/{run_id}/evidence",
                    export_root=str(args.evidence_dir)))
        if result.returncode:
            print(args.tier + " FAIL: " + result.stderr.decode(errors="replace"), file=sys.stderr)
            return result.returncode
        if args.tier not in ("target", "file") and json.loads(evidence["v2-" + args.tier + "-evidence.json"])["sha"] != args.commit:
            raise ValueError("runner evidence commit mismatch")
        print(args.tier + " PASS")
        return 0
    except (OSError, ValueError, TypeError, KeyError, StopIteration, subprocess.SubprocessError, tarfile.TarError, ET.ParseError) as exc:
        outcome = "file NO VERDICT: " if args.tier == "file" else "peer failure: "
        print(outcome + (type(exc).__name__ if isinstance(exc, subprocess.TimeoutExpired) else str(exc)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
