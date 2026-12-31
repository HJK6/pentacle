"""Keep shared findings free of titles and discovery errors."""
from __future__ import annotations

import json
import datetime as dt
import os
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

from . import discovery as d
from .install import commit, identity, release_manifest, web_commit
from .releases import OFFICIAL_REMOTE, VERSION, ancestor

# id, dependencies, failure finding, fix. Success and blocked text are fixed too.
CHECKS = [
    ("prereq.os", [], "This operating system is unsupported.", "Use macOS or Linux."),
    ("prereq.node", [], "Node is missing or older than 22.12.", "Install Node 22.12 or newer."),
    ("prereq.python", [], "Python is older than 3.11.", "Run this command with Python 3.11 or newer."),
    ("prereq.tmux", [], "tmux is missing.", "Install tmux and add it to PATH."),
    ("prereq.git", [], "Git or the installation checkout is unavailable.", "Install Git and select the checkout with --install."),
    ("source.clean", ["prereq.git"], "Tracked installation files were modified.", "Commit or preserve tracked changes before updating."),
    ("source.remote", ["prereq.git"], "The checkout origin differs from the official remote.", "Confirm that this is the intended checkout."),
    ("source.release", ["prereq.git"], "This checkout is a development build.", "Follow UPGRADE.md to select a stable release."),
    ("source.latest", ["prereq.git"], "Latest stable release is unknown, cached, or ahead of this install.", "Connect to the release source and run pentacle update --check."),
    ("deps.node", ["prereq.node"], "Node packages do not match the lock file.", "Run npm ci in the checkout that hosts Web."),
    ("deps.python", ["prereq.python"], "The daemon interpreter cannot satisfy its requirements.", "Install the daemon requirements in its own interpreter."),
    ("deps.cli", ["prereq.python"], "agent-orch is missing or imports from another install.", "Install services/agent-orch with the daemon interpreter and add its bin directory to PATH."),
    ("daemon.reachable", [], "No daemon welcome arrived within ten seconds.", "Start the daemon and check the configured connection."),
    ("daemon.commit", ["daemon.reachable", "prereq.git"], "The daemon commit differs from the checkout.", "Restart the installed daemon from the matching release."),
    ("daemon.process", ["daemon.reachable"], "The local daemon uses another checkout or interpreter.", "Run the daemon from this checkout and its interpreter."),
    ("daemon.service", ["daemon.reachable"], "The daemon unit is unreadable or does not run this checkout's daemon.", "Correct the installed daemon unit to run this checkout's daemon, preferably by absolute path."),
    ("web.build", ["prereq.git"], "The local Web checkout or build does not match this release.",
     "Follow the README to check out releases/web.commit in ../pentacle-web and rebuild there."),
    ("web.reachable", [], "Web health did not answer.", "Start the web host and check its connection."),
    ("web.commit", ["web.reachable", "prereq.git"], "The served Web commit does not match the expected version.", "Build the web client and restart its host from the matching release."),
    ("config.readable", ["prereq.node"], "The selected config is missing or could not load.", "Create or repair the selected Pentacle config."),
    ("config.warnings", ["config.readable"], "The config has warnings.", "Review the supported config fields in docs/desktop_config.md."),
    ("config.permissions", ["config.readable"], "The token or config directory is missing or readable by other users.", "Make the config directory private and the token readable only by its owner."),
    ("providers.executables", ["daemon.reachable"], "A configured provider is missing or has no version.", "Install the provider executable and verify its version."),
    ("workspace.roots", [], "Workspace roots differ or a configured root is missing.", "Set the daemon and client to the same existing memory directory."),
    ("live.reply", ["daemon.commit", "deps.cli"], "The functional reply or session cleanup failed.", "Check provider authentication and run pentacle doctor --live again."),
]

# Further fixed outcomes of one check: fact value -> (status, finding, fix).
VARIANTS = {
    "prereq.node": {
        "web_version": ("fail", "Pentacle Web needs Node.js 22.18 or newer.", "Install Node.js 22.18 or newer."),
    },
    "providers.executables": {
        "unconfigured": ("warn", "No local provider executable is configured.",
                         "For local chat, sign in to a provider and restart the daemon with --claude-bin or --codex-bin."),
    },
    "source.release": {
        "unknown": ("warn", "Could not verify the installed release.",
                    "Check the release source and Git history, then run bin/pentacle update --check."),
    },
    "live.reply": {
        "claude_folder_trust_required": ("fail", "Claude requires folder trust for this workspace before it can start.",
                                         "Run claude --dangerously-skip-permissions once in your workspace folder and accept both questions, before the first chat."),
        "claude_permission_mode_required": ("fail", "Claude still asks whether agents may work without asking before each step.",
                                            "Run claude --dangerously-skip-permissions once in your workspace folder and accept both questions, before the first chat."),
    },
    "web.reachable": {
        "challenge": ("warn", "The web host asks for sign-in, so web health and version are unverified.",
                      "Check /api/health in the signed-in browser and compare build_commit with the expected Web version."),
        "status": ("fail", "Web health answered with an unexpected HTTP status or payload.",
                   "Check that the configured web URL serves this Pentacle web host and restart it."),
        "none": ("fail", "Web health did not answer.", "Start the web host and check its connection."),
    },
}


def evaluate(facts, *, live=False):
    checks, by_id = [], {}
    for check_id, dependencies, finding, fix in CHECKS:
        # Only split installs have a Web build check. Only the bundled loader emits warnings.
        if check_id in {"web.build", "config.warnings"} and check_id not in facts:
            continue
        blocked = [key for key in dependencies if by_id[key]["status"] != "ok"]
        status = facts.get(check_id, "fail")
        status, finding, fix = VARIANTS.get(check_id, {}).get(status, (status, finding, fix))
        if blocked:
            status = "skip"
        if check_id == "live.reply" and not live:
            status, blocked = "skip", []
        item = {"id": check_id, "status": status,
                "finding": "Check passed." if status == "ok" else "Check skipped." if status == "skip" else finding,
                "fix": "" if status in {"ok", "skip"} else fix, "blocked_by": blocked}
        checks.append(item)
        by_id[check_id] = item
    return checks


def private_config(path: Path, token: Path):
    try:
        for target, directory in [(path.parent, True), (token, False)]:
            info = target.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or (target.is_dir() != directory):
                return False
        return True
    except OSError:
        return False


def service_fact(unit, root: Path):
    """No unit passes; otherwise the unit must run this checkout's daemon script."""
    if unit is None:
        return "ok"
    cwd = Path(unit["cwd"]) if unit.get("cwd") else None
    return "ok" if d.Process(0, unit["argv"], cwd).checkout("daemon") == root else "fail"


PYTHON_DEPS = r"""
import importlib.metadata as m, pathlib, re, sys
try:
    from packaging.requirements import Requirement
except ImportError:
    try:
        from pip._vendor.packaging.requirements import Requirement
    except ImportError:
        Requirement = None  # An interpreter without pip or packaging, such as a uv environment.

PRE = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}

def release(value):
    # PEP 440 ordering for release, pre, post and dev parts. Epochs and local versions are refused.
    found = re.fullmatch(r"v?(\d+(?:\.\d+)*)(?:[-_.]?(a|alpha|b|beta|rc|c|preview|pre)[-_.]?(\d*))?"
                         r"(?:-(\d+)|[-_.]?(?:post|rev|r)[-_.]?(\d*))?(?:[-_.]?dev[-_.]?(\d*))?", value.strip().lower())
    if not found:
        raise ValueError(value)
    number, phase, pre, implicit_post, post, dev = found.groups()
    parts = [int(v) for v in number.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    posted = implicit_post is not None or post is not None
    if phase:
        pre_key = (PRE[phase], int(pre or 0))
    else:
        pre_key = (-1, 0) if dev is not None and not posted else (3, 0)  # A bare dev release sorts first.
    post_key = int(implicit_post or post or 0) if posted else -1
    dev_key = (0, int(dev or 0)) if dev is not None else (1, 0)
    return (tuple(parts), pre_key, post_key, dev_key)

def compatible(version, specifiers):
    have = release(version)
    def head(count):
        return (have[0] + (0,) * count)[:count]
    for op, want in re.findall(r"(~=|===|==|!=|<=|>=|<|>)\s*([^,\s]+)", specifiers):
        if want.endswith(".*"):
            prefix = tuple(int(v) for v in want[:-2].split("."))
            if (head(len(prefix)) == prefix) != (op == "=="):
                return False
            continue
        need = release(want)
        pre = lambda key: key[1][0] < 3 or key[3][0] == 0  # A pre-release or dev release.
        earliest = (need[0], (3, 0) if need[2] >= 0 else (-1, 0), need[2], (0, 0))  # V.dev0
        if op == "<" and pre(have) and not pre(need) and have >= earliest:
            return False  # <V refuses pre-releases of V unless V is one.
        if op == ">" and have[2] >= 0 and need[2] < 0 and need[3] == (1, 0) and have[:2] == need[:2]:
            return False  # >V refuses post-releases of V unless V is one.
        upper = tuple(int(v) for v in want.split(".")[:-1]) if op == "~=" else ()
        ok = {"==": have == need, "===": version == want, "!=": have != need, "<=": have <= need, ">=": have >= need,
              "<": have < need, ">": have > need, "~=": have >= need and head(len(upper)) == upper}[op]
        if not ok:
            return False
    return True

for line in pathlib.Path(sys.argv[1]).read_text().splitlines():
    line = line.split(" #", 1)[0].strip()
    if not line or line.startswith('#'): continue
    if Requirement is not None:
        req = Requirement(line)
        if req.marker and not req.marker.evaluate(): continue
        name, accepts = req.name, lambda v: req.specifier.contains(v, prereleases=True)
    else:
        found = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*)", line)
        if not found: sys.exit(1)  # Markers need packaging; fail rather than guess.
        name, accepts = found.group(1), lambda v, s=found.group(2): compatible(v, s)
    try:
        if not accepts(m.version(name)): sys.exit(1)
    except (m.PackageNotFoundError, ValueError):
        sys.exit(1)
"""
CLI_DEPS = r"""
import pathlib, sys, agent_orch
root=pathlib.Path(sys.argv[1]).resolve()
path=pathlib.Path(agent_orch.__file__).resolve()
sys.exit(0 if path.is_relative_to(root/'services/agent-orch') else 1)
"""
NODE_DEPS = r"""
const fs=require('fs'),path=require('path');
const root=process.argv[1],lock=JSON.parse(fs.readFileSync(path.join(root,'package-lock.json')));
function supported(values, actual) {
  return !values || (!values.includes('!'+actual) && (values.every(v=>v.startsWith('!')) || values.includes(actual)));
}
for(const [rel,want] of Object.entries(lock.packages||{})) {
  if(!rel||want.link) continue;
  if(want.optional && (!supported(want.os,process.platform)||!supported(want.cpu,process.arch))) continue;
  if(want.optional && !fs.existsSync(path.join(root,rel,'package.json'))) continue;
  const got=JSON.parse(fs.readFileSync(path.join(root,rel,'package.json')));
  if(got.version!==want.version) process.exit(1);
}
"""


class Snapshot:
    def __init__(self, args, *, fetch=True, write_cache=True):
        self.root = Path(args.install).expanduser().resolve()
        self.config_path = Path(args.config).expanduser().resolve()
        self.config = d.config(self.root, self.config_path)
        self.daemon_url = args.daemon_url or (self.config or {}).get("daemon_url") or "ws://127.0.0.1:7791"
        self.web_url = args.web_url or "http://127.0.0.1:7795"
        self.remote = args.release_remote
        self.daemon = d.welcome(self.daemon_url)
        self.web_state, self.web = d.web_health(self.web_url)
        self.daemon_process = d.listener(self.daemon_url)
        self.web_process = d.listener(self.web_url)
        self.daemon_unit = d.unit_for(self.daemon_process, "daemon")
        self.stores = d.open_stores(self.daemon_process)
        self.manifest = release_manifest(self.root, self.remote, fetch=fetch, write_cache=write_cache)
        self.identity = identity(self.root, self.manifest, self.daemon, self.web)
        self.python = self.interpreter()

    def interpreter(self):
        if self.daemon_process:
            executable = (self.daemon_process.env.get("__PYVENV_LAUNCHER__") if sys.platform == "darwin" else None) or self.daemon_process.argv[0]
            if Path(executable).is_absolute():
                return executable
        for path in (self.root / "services/chat-stream-v2/.venv/bin/python", self.root / ".venv/bin/python"):
            if path.is_file():
                return str(path)
        return str(self.root / "services/chat-stream-v2/.venv/bin/python")

    def cli_environment(self):
        # A diagnostic session acts for this install, independently of any
        # invoking agent seat. The credential remains inside the subprocess.
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_ORCH_") and k != "PENTACLE_STREAM_ID"}
        env["AGENT_ORCH_WS_URL"] = self.daemon_url
        # The editable CLI package imports shared source modules for v2 proof.
        # Keep this subprocess on the installation's own shared code.
        env["PYTHONPATH"] = str(self.root / "services")
        env["AGENT_ORCH_HOST_ID"] = (self.daemon_process.option("--local-host") if self.daemon_process else None) or __import__("socket").gethostname().split(".")[0]
        token = Path((self.config or {}).get("token_path") or "~/.config/pentacle-stream/token").expanduser()
        try:
            env["AGENT_ORCH_TOKEN"] = token.read_text().strip()
        except OSError:
            pass
        return env

    def facts(self, *, live=False):
        facts = {}
        split = d.separate_web(self.root)
        web = self.root.parent / "pentacle-web" if split else self.root
        minimum = (22, 18, 0) if split else (22, 12, 0)
        node = d.run(["node", "--version"])
        match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)\s*", node.stdout)
        facts["prereq.os"] = "ok" if sys.platform in {"darwin", "linux"} else "fail"
        facts["prereq.node"] = "ok" if node.returncode == 0 and match and tuple(map(int, match.groups())) >= minimum else "fail"
        facts["prereq.python"] = "ok" if sys.version_info >= (3, 11) else "fail"
        facts["prereq.tmux"] = "ok" if shutil.which("tmux") else "fail"
        head = self.identity["install"]["commit"]
        facts["prereq.git"] = "ok" if shutil.which("git") and head else "fail"
        dirty = d.run(["git", "-C", self.root, "status", "--porcelain", "--untracked-files=no"])
        facts["source.clean"] = "ok" if dirty.returncode == 0 and not dirty.stdout else "fail"
        origin = d.run(["git", "-C", self.root, "remote", "get-url", "origin"])
        facts["source.remote"] = "ok" if origin.returncode == 0 and origin.stdout.strip() == OFFICIAL_REMOTE else "warn"
        facts["source.release"] = "ok" if self.identity["install"]["version"] else "warn"
        if self.manifest["source"] == "none":
            facts["source.release"] = "unknown"
        recent = self.manifest["source"] == "fetched" or (self.manifest["source"] == "cache" and self.manifest["age_days"] <= 7)
        facts["source.latest"] = "ok" if recent and self.identity["latest"]["commit"] == head and head else "warn"
        expected_web = head
        if split:
            expected_web = web_commit(self.root)
            dist = web / "renderer/dist/web"
            stamp = d.read_json(dist / "build-commit.json")
            try:
                assets = all(path.is_file() and path.stat().st_size for path in
                             (dist / "next/index.html", dist / "next/bundle.js"))
            except OSError:
                assets = False
            matches = (assets and expected_web and commit(web) == expected_web and isinstance(stamp, dict)
                       and stamp.get("schema_version") == 1 and stamp.get("build_commit") == expected_web)
            facts["web.build"] = "ok" if matches else "fail"
            if facts["prereq.node"] == "fail":
                facts["prereq.node"] = "web_version"
        if facts["prereq.node"] == "ok":
            packages = d.run(["node", "-e", NODE_DEPS, web], cwd=web)
            listing = d.run(["npm", "ls", "--all", "--json"], cwd=web, timeout=120)  # A full tree listing can be slow.
            facts["deps.node"] = "ok" if packages.returncode == listing.returncode == 0 else "fail"
        if facts["prereq.python"] == "ok":
            result = d.run([self.python, "-c", PYTHON_DEPS, self.root / "services/chat-stream-v2/requirements.txt"], cwd=self.root)
            facts["deps.python"] = "ok" if result.returncode == 0 else "fail"
            cli = d.run([self.python, "-c", CLI_DEPS, self.root], cwd=self.root)
            executable = shutil.which("agent-orch")
            cli_path_ok = False
            if executable:
                try:
                    lines = Path(executable).read_text().splitlines()
                    first = lines[0]
                    command = __import__("shlex").split(first[2:]) if first.startswith("#!") else []
                    if command == ["/bin/sh"] and len(lines) >= 3 and lines[2] == "' '''":
                        trampoline = __import__("shlex").split(lines[1])
                        if len(trampoline) == 4 and trampoline[0] == "exec" and trampoline[2:] == ["$0", "$@"]:
                            command = [trampoline[1]]
                    if command and Path(command[0]).name == "env":
                        command = command[1:]
                    if command and "python" in Path(command[0]).name:
                        located = d.run([*command, "-c", CLI_DEPS, self.root], cwd=self.root)
                        cli_path_ok = located.returncode == 0
                except (OSError, ValueError, IndexError, UnicodeError):
                    pass
            facts["deps.cli"] = "ok" if cli.returncode == 0 and cli_path_ok else "fail"
        facts["daemon.reachable"] = "ok" if self.daemon is not None else "fail"
        facts["daemon.commit"] = "ok" if head and self.identity["daemon"]["commit"] == head else "fail"
        facts["web.reachable"] = self.web_state
        facts["web.commit"] = "ok" if expected_web and self.identity["web"]["build_commit"] == expected_web else "fail"
        proc = self.daemon_process
        local = d.loopback(self.daemon_url)
        checkout = proc.checkout("daemon") if proc else None
        own_interpreter = Path(self.python).is_relative_to(self.root)
        facts["daemon.process"] = "skip" if not local else "ok" if checkout == self.root and own_interpreter else "fail"
        facts["daemon.service"] = "skip" if not local else service_fact(self.daemon_unit, self.root)
        facts["config.readable"] = "ok" if self.config is not None else "fail"
        if not split:
            facts["config.warnings"] = "warn" if (self.config or {}).get("warnings") else "ok"
        token = Path((self.config or {}).get("token_path") or "~/.config/pentacle-stream/token").expanduser()
        facts["config.permissions"] = "ok" if private_config(self.config_path, token) else "fail"
        facts["providers.executables"] = self.provider_status()
        facts["workspace.roots"] = self.workspace_status()
        if live and facts["daemon.commit"] == facts.get("deps.cli") == "ok":
            from .live import probe
            facts["live.reply"] = probe(self)
        return facts

    def assignment_gaps(self):
        if self.daemon is None:
            return None
        env = self.cli_environment()
        env["PYTHONPATH"] = os.pathsep.join((str(self.root / "services"), str(self.root / "services/agent-orch")))
        result = d.run([self.python, "-m", "agent_orch.cli", "work", "unattended", "--json", "--timeout", "5"],
                       cwd=self.root, env=env, timeout=8)
        if result.returncode:
            return None
        try:
            gaps = json.loads(result.stdout)["unattended_work"]["assignment_gaps"]
            if (type(gaps["available"]) is bool and isinstance(gaps["agents"], list)
                    and all(isinstance(row, dict) and isinstance(row.get("stream_id"), str)
                            and re.fullmatch(r"[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+", row["stream_id"])
                            and type(row.get("age_s")) is int and row["age_s"] >= 0
                            and row.get("reason") in ("missing", "ambiguous") for row in gaps["agents"])):
                return gaps
        except (KeyError, ValueError, TypeError):
            pass
        return None

    def atlas_names(self):
        # Isolate the installed client's credentials, dependencies and timeout.
        if self.daemon is None:
            return None
        env = self.cli_environment()
        env["PYTHONPATH"] = os.pathsep.join((str(self.root / "services"), str(self.root / "services/agent-orch")))
        result = d.run([self.python, "-m", "_shared.atlas_names"], env=env, cwd=self.root)
        if result.returncode:
            return None
        try:
            rows = json.loads(result.stdout)
            if isinstance(rows, list) and all(
                isinstance(row, list) and len(row) == 3 and row[0] in ("lane", "project", "goal")
                and isinstance(row[1], str) and type(row[2]) is int and 0 < row[2] < len(row[1])
                for row in rows
            ):
                return rows
        except ValueError:
            pass
        return None

    def provider_status(self):
        proc = self.daemon_process
        if not d.loopback(self.daemon_url):
            return "skip"
        if proc is None:
            return "fail"
        providers = [proc.option(name) for name in ("--claude-bin", "--codex-bin", "--gemini-bin", "--cursor-agent-bin")]
        if not any(providers):
            return "unconfigured"
        status = "ok"
        for value in filter(None, providers):
            path = Path(value)
            if not path.is_absolute():
                resolved = shutil.which(value, path=proc.env.get("PATH", ""))
                path = Path(resolved) if resolved else proc.cwd / value
            if not path.is_file() or not os.access(path, os.X_OK):
                return "fail"
            result = d.run([path, "--version"], env=proc.env, cwd=proc.cwd)
            if result.returncode or not (result.stdout.strip() or result.stderr.strip()):
                status = "warn"
        return status

    def workspace_status(self):
        if not d.loopback(self.daemon_url):
            return "skip"
        daemon = (self.daemon_process.env.get("PENTACLE_MEMORY_ROOT") if self.daemon_process else None)
        config = d.read_json(Path.home() / ".agent-orch/config.json")
        client = os.environ.get("AGENT_ORCH_MEMORY_REPO") or (config.get("memory_repo_path") if isinstance(config, dict) else None)
        paths = [Path(v).expanduser().resolve() for v in (daemon, client) if isinstance(v, str) and v]
        if not paths:
            return "skip"
        return "ok" if all(p.is_dir() for p in paths) and len(set(paths)) == 1 else "fail"


def report(snapshot: Snapshot, *, live=False, show_titles=False):
    checks = evaluate(snapshot.facts(live=live), live=live)
    gaps = snapshot.assignment_gaps()
    if not gaps or not gaps["available"] or not gaps["agents"]:
        complete = bool(gaps and gaps["available"])
        checks.append({"id": "atlas.assignments", "status": "ok" if complete else "skip",
                       "finding": "Check passed." if complete else "Agent activity could not be fully verified.",
                       "fix": "", "blocked_by": []})
    for index, agent in enumerate(gaps["agents"] if gaps else (), 1):
        checks.append({"id": f"atlas.assignment.{index}", "status": "warn", "blocked_by": [],
                       "finding": f"{agent['stream_id']} busy for {agent['age_s']}s ({agent['reason']} assignment).",
                       "fix": "Confirm the agent’s current work item."})
    names = snapshot.atlas_names()
    if not names:
        checks.append({"id": "atlas.names", "status": "skip" if names is None else "ok",
                       "finding": "Check skipped." if names is None else "Check passed.",
                       "fix": "", "blocked_by": []})
    elif show_titles:
        for index, (kind, title, limit) in enumerate(names, 1):
            # Titles can contain control characters. Keep every finding on one line.
            name = "".join(c if c.isprintable() else " " for c in title)
            checks.append({"id": f"atlas.names.{index}", "status": "warn", "blocked_by": [],
                           "finding": f"Long {kind} name “{name}” ({len(title)} characters).",
                           "fix": f"When renaming, use {limit} characters or fewer."})
    else:
        counts = Counter(kind for kind, _, _ in names)
        for kind, count in counts.items():
            checks.append({"id": f"atlas.names.{kind}", "status": "warn", "blocked_by": [],
                           "finding": f"{count} long {kind} name{'s' if count != 1 else ''}.",
                           "fix": "Run pentacle doctor without --json to see the names."})
    summary = {status: sum(c["status"] == status for c in checks) for status in ("ok", "warn", "fail", "skip")}
    return {"schema_version": 1, "identity": snapshot.identity, "checks": checks, "summary": summary}
