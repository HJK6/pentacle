#!/usr/bin/env python3
"""Supported gate environment: prepare an owned toolchain, preflight it from the
child's own execution context, then run one closed-mapping target.

    python3 scripts/gate_env.py prepare --profile pentacle --workspace OWNED_ROOT --evidence-dir E ...
    python3 scripts/gate_env.py run --profile pentacle --workspace OWNED_ROOT --evidence-dir E \
        --target v2-unit --spec SPEC --series ID --purpose acceptance --attempt-manifest PATH
    python3 scripts/gate_env.py queue --profile pentacle --workspace OWNED_ROOT \
        --target v2-merge --spec SPEC --expect-seconds 900

Profiles and targets come only from scripts/gate-env.json (closed mapping, no
shell strings). The child environment is built from an allow-list; nothing is
inherited. Every invocation writes a `started` receipt before any other work, and
setup failures, cancellation and crashes stay visible (scripts/lib/gate_attempts.py).
Stdlib only; runs on any python3 >= 3.9, the prepared venv carries 3.13.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import gate_attempts as ga  # noqa: E402
import gate_routing as routing  # noqa: E402
from instruction_snapshot import ENV_NAME, instruction_snapshot  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
CONFIG_PATH = HERE / "gate-env.json"
EXIT = {"pass": 0, "product_failure": 1, "setup_failure": 3, "cancelled": 130}
SETUP_FAILURE_CODES = ("config", "identity_args", "toolchain", "locale", "layout", "dependencies", "capability", "preflight", "cache", "selection")
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_PIN = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*==\s*([A-Za-z0-9_.!+-]+)\s*$")
_BARE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*(?:[<>=!~]=?.*)?$")


class SetupFailure(Exception):
    """One or more independent setup faults, reported together."""

    def __init__(self, failures: List[Dict[str, str]]) -> None:
        super().__init__("; ".join(f["code"] + ": " + f["detail"] for f in failures))
        self.failures = failures


def fail(code: str, detail: str, remediation: str = "") -> Dict[str, str]:
    return {"code": code, "detail": detail, "remediation": remediation}


# ----------------------------------------------------------------- config

def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    """Fail closed on anything malformed."""
    try:
        config = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise SetupFailure([fail("config", "cannot read gate-env.json (%s)" % type(exc).__name__)])
    problems = []
    if config.get("schema") != "pentacle.gate-env.v1":
        problems.append("schema")
    for key in ("toolchain", "profiles", "capability_sets", "search_path", "locales", "system_path"):
        if not isinstance(config.get(key), (dict, list)):
            problems.append(key)
    tools = config.get("tools")
    if not isinstance(tools, dict):
        problems.append("tools")
    else:
        tmux = tools.get("tmux")
        exact = tmux.get("exact_major_minor") if isinstance(tmux, dict) else None
        if (not isinstance(exact, dict) or set(exact) != {"darwin", "linux"}
                or any(not isinstance(v, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", v) for v in exact.values())):
            problems.append("tools.tmux.exact_major_minor")
        zsh = tools.get("zsh")
        minimum = zsh.get("minimum") if isinstance(zsh, dict) else None
        if not isinstance(minimum, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", minimum):
            problems.append("tools.zsh.minimum")
        chrome = tools.get("chrome")
        major = chrome.get("minimum_major") if isinstance(chrome, dict) else None
        if type(major) is not int or major <= 0:
            problems.append("tools.chrome.minimum_major")
        if tools.get("lsof") != "presence":
            problems.append("tools.lsof")
    umask = config.get("umask")
    if not isinstance(umask, str) or not re.fullmatch(r"0[0-7]{2}", umask):
        problems.append("umask")
    deadline = config.get("deadline")
    if not isinstance(deadline, dict) or any(not isinstance(deadline.get(k), int) or isinstance(deadline.get(k), bool) or deadline[k] < 0 for k in ("preflight_s", "reserve_s", "slack_s")):
        problems.append("deadline")
    elif "merge_check_bounds_s" in deadline:
        bounds = deadline.get("merge_check_bounds_s")
        if (not isinstance(bounds, dict) or set(bounds) != {"merge_base", "daemon_contract", "coverage"}
                or any(type(v) is not int or v <= 0 for v in bounds.values())
                ):
            problems.append("merge deadline bounds")
    for key in ("reserve_s", "max_tmpdir_bytes", "min_free_mb"):
        if not isinstance(config.get(key), int) or isinstance(config.get(key), bool) or config[key] < 0:
            problems.append(key)
    if not problems:
        for pname, profile in config["profiles"].items():
            if not _NAME.match(pname) or not isinstance(profile.get("targets"), dict) or not profile["targets"]:
                problems.append("profile " + pname)
                continue
            # Compatibility names share the canonical target's one configuration.
            for tname, target in list(profile["targets"].items()):
                if isinstance(target, dict) and set(target) == {"alias"}:
                    name = target["alias"]
                    profile["targets"][tname] = profile["targets"].get(name, {}) if isinstance(name, str) else {}
            for tname, target in profile["targets"].items():
                if not _NAME.match(tname) or target.get("kind") not in ("run_gate", "pytest_files", "npm_test", "web_gate"):
                    problems.append("target " + tname)
                    continue
                if not isinstance(target.get("timeout_s"), int) or target["timeout_s"] <= 0 or target["timeout_s"] > target.get("max_timeout_s", 0):
                    problems.append("timeout of " + tname)
                if target.get("capabilities") and target["capabilities"] not in config["capability_sets"]:
                    problems.append("capability set of " + tname)
                if target.get("npm_build") and (not isinstance(target["npm_build"], list) or any(b not in ("prestart", "build:web") for b in target["npm_build"])):
                    problems.append("npm_build of " + tname)
                required = target.get("required_select", [])
                if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
                    problems.append("required_select of " + tname)
                limits = target.get("tier_timeouts")
                if limits is not None and (target.get("gate") != "merge" or not isinstance(limits, dict) or set(limits) != {"contract", "unit", "smoke"} or any(type(v) is not int or v <= 0 for v in limits.values()) or sum(limits.values()) != target["timeout_s"]):
                    problems.append("tier_timeouts of " + tname)

    if problems:
        raise SetupFailure([fail("config", "malformed gate-env.json: " + ", ".join(problems), "restore the checked-in scripts/gate-env.json")])
    return config


def file_digest(path: Path) -> str:
    return ga.sha256_file(path)


# ---------------------------------------------------------- toolchain

def _version(run, exe: str, flag: str = "--version", env: Optional[Dict[str, str]] = None) -> Optional[str]:
    try:
        out = run([exe, flag], capture_output=True, text=True, timeout=15, env=env if env is not None else {"PATH": "%s:/usr/bin:/bin" % os.path.dirname(exe)})
    except (OSError, subprocess.SubprocessError):
        return None
    text = (out.stdout + out.stderr).strip()
    match = re.search(r"(\d+(?:\.\d+)+)", text)
    return match.group(1) if out.returncode == 0 and match else None


def executable_identity(path: str, version: Optional[str]) -> Dict[str, Any]:
    real = os.path.realpath(path)
    return {"path": path, "realpath": real, "version": version, "sha256": file_digest(Path(real))}


def candidate_dirs(config: Dict[str, Any], ambient_path: str, system: str) -> List[str]:
    dirs = [d for d in ambient_path.split(os.pathsep) if d.startswith("/")]
    dirs += config["search_path"].get(system, [])
    dirs += config["system_path"]
    return list(dict.fromkeys(dirs))


def find_exe(name: str, dirs: List[str], *, want_major: Optional[str] = None, run=subprocess.run, flag: str = "--version") -> Tuple[Optional[Dict[str, str]], List[str]]:
    """First real executable named `name` (optionally a version prefix). Returns
    (resolved, rejected-descriptions); resolved symlinks are followed."""
    rejected = []
    for folder in dirs:
        path = Path(folder) / name
        if not (path.is_file() and os.access(path, os.X_OK)):
            continue
        version = _version(run, str(path), flag)
        if version is None:
            rejected.append("%s does not report a version" % path)
            continue
        if want_major and not (version == want_major or version.startswith(want_major + ".")):
            rejected.append("%s is %s" % (path, version))
            continue
        return executable_identity(str(path), version), rejected
    return None, rejected


def resolve_toolchain(config: Dict[str, Any], needs: List[str], *, ambient_path: Optional[str] = None,
                      system: Optional[str] = None, run=subprocess.run) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    system = "darwin" if (system or sys.platform) == "darwin" else "linux"
    dirs = candidate_dirs(config, os.environ.get("PATH", "") if ambient_path is None else ambient_path, system)
    found: Dict[str, Any] = {}
    failures = []
    wanted = {"python": ("python3.13" if config["toolchain"]["python"] == "3.13" else "python3", config["toolchain"]["python"]),
              "node": ("node", config["toolchain"]["node"])}
    for key in ("python", "node"):
        if key in needs:
            exe, major = wanted[key]
            hit, rejected = find_exe(exe, dirs, want_major=major, run=run)
            if hit is None and key == "python":
                hit, more = find_exe("python3", dirs, want_major=major, run=run)
                rejected += more
            if hit is None:
                failures.append(fail("missing_node" if key == "node" else "toolchain", "no %s %s executable found (%s)" % (key, major, "; ".join(rejected) or "none on search path"),
                                     "install %s %s or add its directory to PATH" % (key, major)))
            else:
                found[key] = hit
    if "npm" in needs:
        folders = ([str(Path(found["node"]["path"]).parent)] if "node" in found else []) + dirs
        hit, rejected = find_exe("npm", list(dict.fromkeys(folders)), run=run)
        if hit is None:
            failures.append(fail("toolchain", "no working npm executable found (%s)" % ("; ".join(rejected) or "none on search path"),
                                 "install npm alongside node %s; paths are never guessed" % config["toolchain"]["node"]))
        else:
            found["npm"] = hit
    if "tmux" in needs:
        hit, rejected = find_exe("tmux", dirs, run=run, flag="-V")
        if hit is None:
            required = config["tools"]["tmux"]["exact_major_minor"][system]
            failures.append(fail("toolchain", "tmux installed: %s; required: %s.x (exact major.minor)" %
                                 ("; ".join(rejected) or "missing", required),
                                 "install the platform tmux version in scripts/gate-env.json"))
        else:
            found["tmux"] = hit
    return found, failures


def pick_locale(config: Dict[str, Any], *, run=subprocess.run) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
    try:
        listing = run(["/usr/bin/locale", "-a"], capture_output=True, text=True, timeout=10, env={"PATH": "/usr/bin:/bin"}).stdout.split()
    except (OSError, subprocess.SubprocessError):
        listing = []
    norm = lambda s: s.lower().replace("utf-8", "utf8")  # noqa: E731
    available = {norm(l) for l in listing}
    for candidate in config["locales"]:
        if norm(candidate) in available:
            return candidate, None
    return None, fail("locale", "none of %s is an installed UTF-8 locale" % config["locales"], "install a UTF-8 locale; the ambient LANG is never trusted")


# -------------------------------------------------------------- layout

def scratch_paths(workspace: Path, tmp_root: Path, attempt_id: str) -> Tuple[Path, Path, Path]:
    """(HOME, TMPDIR, basetemp). HOME sits in the workspace; TMPDIR is short for socket paths and
    holds the pytest basetemp, so harness isolation guards (roots under the OS temp base) accept it."""
    tmp = tmp_root / attempt_id[:8]
    return workspace / "runs" / attempt_id[:8] / "home", tmp, tmp / "b"

def _inside(child: Path, parent: Path) -> bool:
    child, parent = Path(os.path.realpath(child)), Path(os.path.realpath(parent))
    return child == parent or parent in child.parents


def check_layout(checkout: Path, workspace: Path, evidence: Path, home: Path, tmp: Path, basetemp: Path, max_tmp: int) -> List[Dict[str, str]]:
    failures = []
    for label, path in (("workspace", workspace), ("evidence", evidence), ("TMPDIR", tmp)):
        if _inside(path, checkout):
            failures.append(fail("layout", "%s is inside the source checkout (it would dirty the gate's clean-tree check)" % label, "use a directory outside the checkout"))
    for a_label, a, b_label, b in (("evidence", evidence, "home", home), ("evidence", evidence, "tmp", tmp), ("evidence", evidence, "basetemp", basetemp),
                                   ("home", home, "basetemp", basetemp), ("home", home, "tmp", tmp)):
        if _inside(a, b) or _inside(b, a):
            failures.append(fail("layout", "%s and %s are nested; pytest may delete basetemp and HOME must never live under it" % (a_label, b_label), "keep them as siblings"))
    if not _inside(basetemp, tmp):
        failures.append(fail("layout", "basetemp is not under TMPDIR; the harness isolation guards only accept roots under the OS temp base", "keep basetemp inside the owned TMPDIR"))
    if len(str(tmp).encode()) > max_tmp:
        failures.append(fail("layout", "TMPDIR %r is %d bytes (>%d): unix and tmux socket paths would overflow" % (str(tmp), len(str(tmp).encode()), max_tmp), "pass a shorter --tmp-root"))
    return failures


# --------------------------------------------------------- environment

def build_env(config: Dict[str, Any], profile: Dict[str, Any], target: Dict[str, Any], *, checkout: Path, toolchain: Dict[str, Any],
              venv: Optional[Path], home: Path, tmp: Path, locale_name: str, evidence: Path, attempt_id: str,
              pass_env: Dict[str, str], ambient: Dict[str, str], tier_timeout_s: Optional[int] = None, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Closed allow-list: nothing from `ambient` except individually declared names."""
    dirs = []
    if venv is not None:
        dirs.append(str(venv / "bin"))
    for key in ("node", "npm", "tmux"):
        if key in toolchain:
            dirs.append(str(Path(toolchain[key]["path"]).parent))
    dirs += config["system_path"]
    env = {
        "PATH": os.pathsep.join(dict.fromkeys(dirs)),
        "HOME": str(home), "TMPDIR": str(tmp), "TMP": str(tmp), "TEMP": str(tmp),
        "LANG": locale_name, "LC_ALL": locale_name,
        "SHELL": "/bin/sh", "TERM": "dumb", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PENTACLE_TEST_STRICT_CAPABILITIES": "1" if target.get("strict_capabilities", True) else "0",
        "PENTACLE_GATE_ATTEMPT_ID": attempt_id,
        "PENTACLE_GATE_EVIDENCE_DIR": str(evidence),
    }
    if "python" in target.get("needs", []):
        env["V2_PYTHON_BIN"] = str(venv / "bin" / "python") if venv else ""
        env["PYTHONPATH"] = os.pathsep.join(str(checkout / p) for p in profile.get("pythonpath", []))
    for tier, limit in target.get("tier_timeouts", {}).items():
        env["V2_%s_TIMEOUT_S" % tier.upper()] = str(limit)
    if target["kind"] == "web_gate":
        env["PENTACLE_PYTHON"] = str(venv / "bin" / "python") if venv else ""
        env["PENTACLE_WEB_GATE_REPORT_ROOT"] = str(evidence / "gate" / "web")
    if target["kind"] == "npm_test":
        env["PENTACLE_TEST_FILE_TIMEOUT_MS"] = str(target.get("test_file_timeout_ms", 60000))
        if venv is not None:
            env["PENTACLE_PYTHON"] = str(venv / "bin" / "python")
            env["PENTACLE_WEB_GATE_REPORT_ROOT"] = str(evidence / "gate" / "web")
        env["PENTACLE_TEST_RUN_TIMEOUT_MS"] = str(int(target["timeout_s"]) * 1000)
    allowed = set(target.get("pass_env", []))
    for name, value in pass_env.items():
        if not _ENV_NAME.match(name) or name not in allowed:
            raise SetupFailure([fail("selection", "environment name %r is not declared for this target" % name, "declare it under pass_env in gate-env.json")])
        env[name] = value
    if target.get("pytest_addopts"):
        env["PYTEST_ADDOPTS"] = target["pytest_addopts"]
    if extra:
        env.update(extra)
    # ambient is accepted only so tests can prove nothing leaks; it is never read here.
    del ambient
    return {k: v for k, v in env.items() if v != "" or k in ("V2_PYTHON_BIN",)}


# ------------------------------------------------ prepared environment

def parse_requirements(paths: List[Path]) -> Tuple[Dict[str, str], List[str]]:
    pins: Dict[str, str] = {}
    bare: List[str] = []
    for path in paths:
        for raw in path.read_text("utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            pin = _PIN.match(line)
            if pin:
                pins[pin.group(1).lower().replace("_", "-")] = pin.group(2)
            else:
                bare_match = _BARE.match(line)
                if bare_match:
                    bare.append(bare_match.group(1).lower().replace("_", "-"))
    return pins, bare


def prepared_key(config: Dict[str, Any], profile_name: str, profile: Dict[str, Any], toolchain: Dict[str, Any], checkout: Path, needs_npm: bool) -> str:
    inputs = {
        "profile": [profile_name, profile], "toolchain_cfg": config["toolchain"],
        "tools": {k: [v["version"], v["sha256"]] for k, v in sorted(toolchain.items()) if k in ("python", "node", "npm")},
        "requirements": {p: file_digest(checkout / p) for p in profile.get("python_requirements", [])},
        "npm_lock": file_digest(checkout / profile["package_lock"]) if needs_npm and profile.get("package_lock") else None,
        "platform": [platform.system(), platform.machine()],
    }
    return ga.digest_of(inputs)[:16]


def freeze(run, venv_python: Path, env: Dict[str, str]) -> Dict[str, str]:
    code = "import importlib.metadata as m,json;print(json.dumps(sorted((d.metadata['Name'].lower().replace('_','-'),d.version) for d in m.distributions())))"
    out = run([str(venv_python), "-I", "-c", code], capture_output=True, text=True, timeout=60, env=env)
    if out.returncode:
        raise RuntimeError("venv inspection failed")
    return dict(json.loads(out.stdout))


def ensure_python_env(run, config: Dict[str, Any], profile: Dict[str, Any], toolchain: Dict[str, Any], checkout: Path, prepared: Path,
                      env: Dict[str, str], rebuild: bool, log) -> Tuple[Optional[Path], Dict[str, Any], List[Dict[str, str]]]:
    """Create/reuse the owned venv. Reuse requires the recorded dependency identity to still match."""
    venv, ready = prepared / "venv", prepared / "python-ready.json"
    info: Dict[str, Any] = {}
    if rebuild and prepared.exists():
        shutil.rmtree(prepared)
    if ready.exists():
        try:
            recorded = json.loads(ready.read_text("utf-8"))
            actual = ga.digest_of(freeze(run, venv / "bin" / "python", env))
        except (OSError, ValueError, RuntimeError):
            return None, info, [fail("cache", "prepared Python environment is unreadable", "rerun with --rebuild (removes only %s)" % prepared)]
        if recorded.get("dependency_digest") != actual:
            return None, info, [fail("cache", "prepared Python environment no longer matches its recorded dependencies", "rerun with --rebuild (removes only %s)" % prepared)]
        info = {"reused": True, "dependency_digest": actual}
        return venv, info, []
    prepared.mkdir(parents=True, exist_ok=True)
    log("creating venv with %s" % toolchain["python"]["version"])
    steps = [[toolchain["python"]["path"], "-m", "venv", str(venv)]]
    pip = [str(venv / "bin" / "python"), "-m", "pip", "install", "--no-input", "--disable-pip-version-check"]
    for req in profile.get("python_requirements", []):
        pip += ["-r", str(checkout / req)]
    for editable in profile.get("python_editable", []):
        pip += ["-e", str(checkout / editable)]
    steps.append(pip)
    pip_env = dict(env, PIP_NO_INPUT="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    for step in steps:
        out = run(step, capture_output=True, text=True, timeout=1500, env=pip_env, cwd=str(checkout))
        if out.returncode:
            tail = (out.stdout + out.stderr).strip().splitlines()[-5:]
            shutil.rmtree(prepared, ignore_errors=True)
            return None, info, [fail("dependencies", "%s failed: %s" % (" ".join(step[:4]), " | ".join(tail)[:400]), "fix the dependency declaration or network, then rerun")]
    frozen = freeze(run, venv / "bin" / "python", env)
    digest = ga.digest_of(frozen)
    atomic = json.dumps({"dependency_digest": digest, "packages": len(frozen)}, sort_keys=True).encode()
    ga.atomic_write(ready, atomic)
    return venv, {"reused": False, "dependency_digest": digest}, []


def ensure_npm_env(run, checkout: Path, prepared: Path, env: Dict[str, str], profile: Dict[str, Any], rebuild: bool, log) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    lock = checkout / profile["package_lock"]
    marker, installed = prepared / "npm-ready.json", checkout / "node_modules" / ".package-lock.json"
    want = file_digest(lock)
    if marker.exists() and installed.exists() and not rebuild:
        try:
            recorded = json.loads(marker.read_text("utf-8"))
        except (OSError, ValueError):
            recorded = {}
        if recorded.get("lock") == want and recorded.get("installed") == file_digest(installed):
            return {"reused": True, "lock": want}, []
        return {}, [fail("cache", "node_modules no longer matches the lockfile it was prepared from", "rerun with --rebuild")]
    log("npm ci")
    out = run(["npm", "ci"], capture_output=True, text=True, timeout=1500, env=env, cwd=str(checkout))
    if out.returncode:
        return {}, [fail("dependencies", "npm ci failed: " + " | ".join((out.stdout + out.stderr).strip().splitlines()[-5:])[:400], "inspect the npm log; no manual node_modules edits")]
    prepared.mkdir(parents=True, exist_ok=True)
    ga.atomic_write(marker, json.dumps({"lock": want, "installed": file_digest(installed) if installed.exists() else None}, sort_keys=True).encode())
    return {"reused": False, "lock": want,
            "ci_output_tail": " | ".join((out.stdout + out.stderr).strip().splitlines()[-5:])[-400:]}, []


# ------------------------------------------------------------ preflight

CAPABILITY_SCRIPT = (
    "import json,sys; sys.path.insert(0, sys.argv[1]); import capabilities as c; r=c.Registry(); "
    "print(json.dumps({n:[r.check(n).status, r.check(n).reason] for n in json.loads(sys.argv[2])}))"
)


def check_dependencies(run, venv_python: Path, env: Dict[str, str], requirements: List[Path]) -> List[Dict[str, str]]:
    pins, bare = parse_requirements(requirements)
    try:
        installed = freeze(run, venv_python, env)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
        return [fail("dependencies", "cannot inspect the prepared venv from the child environment", "rerun with --rebuild")]
    failures = []
    for name, version in pins.items():
        if installed.get(name) != version:
            failures.append(fail("dependencies", "%s declared ==%s but prepared env has %s" % (name, version, installed.get(name, "nothing")), "rerun with --rebuild"))
    for name in bare:
        if name not in installed:
            failures.append(fail("dependencies", "%s is declared but not installed" % name, "rerun with --rebuild"))
    return failures


def check_capabilities(run, venv_python: Path, env: Dict[str, str], tests_dir: Path, names: List[str]) -> List[Dict[str, str]]:
    try:
        out = run([str(venv_python), "-c", CAPABILITY_SCRIPT, str(tests_dir), json.dumps(names)], capture_output=True, text=True, timeout=120, env=env, cwd=str(tests_dir.parent))
        result = json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        result = None
    if result is None:
        return [fail("capability", "capability probes could not run from the child environment", "check the prepared venv imports pytest")]
    return [fail("capability", "%s is %s: %s" % (name, status, reason), "strict gates need every required capability; fix the host, never opt out")
            for name, (status, reason) in result.items() if status != "available"]


def check_process_listing(run, env: Dict[str, str]) -> List[Dict[str, str]]:
    """The node runner on darwin shells out to `ps -A -o pid=,pgid=,stat=` by name."""
    if sys.platform.startswith("linux"):
        return [] if os.access("/proc/self/stat", os.R_OK) else [fail("capability", "/proc is not readable", "run on a host with a readable /proc")]
    try:
        out = run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return [fail("capability", "process identity cannot be verified without ps (%s)" % type(exc).__name__, "rerun outside the sandbox")]
    rows = [l.split() for l in out.stdout.splitlines() if l.strip()]
    if out.returncode or not any(len(r) == 3 and r[0] == str(os.getpid()) or (len(r) == 3 and r[0].isdigit()) for r in rows):
        return [fail("capability", "process identity cannot be verified without ps (rc=%s)" % out.returncode, "rerun outside the sandbox")]
    return []


def check_node_npm(run, toolchain: Dict[str, Any], env: Dict[str, str]) -> List[Dict[str, str]]:
    failures = []
    for tool in ("node", "npm"):
        if tool in toolchain and _version(run, tool, "--version", env=env) is None:
            failures.append(fail("missing_node" if tool == "node" else "toolchain", "%s does not run from the child PATH" % tool, "fix the owned PATH resolution"))
    return failures


def check_host_tools(run, config, target, env, *, system):
    """Qualify the binaries reached through the actual child PATH."""
    rules = config["tools"]
    probes = []
    if "tmux" in target.get("needs", []):
        probes.append(("tmux", "-V", rules["tmux"]["exact_major_minor"][system]))
    if target.get("capabilities") == "v2_host":
        probes.append(("zsh", "--version", rules["zsh"]["minimum"]))

    found, failures = {}, []
    for name, flag, required in probes:
        path = shutil.which(name, path=env["PATH"])
        version = _version(run, path, flag, env=env) if path else None
        pair = tuple(map(int, version.split(".")[:2])) if version else ()
        wanted = tuple(map(int, required.split(".")))
        matches = pair == wanted if name == "tmux" else pair >= wanted
        if matches:
            found[name] = executable_identity(path, version)
        else:
            installed = version or ("unreadable" if path else "missing")
            requirement = required + " (exact major.minor)" if name == "tmux" else required + " or newer"
            failures.append(fail("toolchain", "%s installed: %s; required: %s" % (name, installed, requirement),
                                 "install qualified %s and ensure it resolves on the gate child PATH" % name))
    if target.get("capabilities") == "v2_host" and not shutil.which("lsof", path=env["PATH"]):
        failures.append(fail("toolchain", "lsof installed: missing; required: executable on the gate child PATH",
                             "install lsof and ensure it resolves on the gate child PATH"))
    return found, failures


def check_chrome(run, checkout, env, minimum):
    # Use the browser harness's own resolver, then bind its selection by absolute
    # path so every browser consumer launches the binary that was checked.
    try:
        probe = run(["node", "-e", "console.log(require('./test/e2e/web_gate').resolveChrome())"],
                    cwd=str(checkout), env=env, capture_output=True, text=True, timeout=30)
        selected = probe.stdout.strip() if probe.returncode == 0 else ""
        path = shutil.which(selected, path=env["PATH"]) if selected else None
    except (OSError, subprocess.SubprocessError):
        path = None
    version = _version(run, path, env=env) if path else None
    if version and int(version.split(".")[0]) >= minimum:
        return executable_identity(path, version), []
    installed = version or ("unreadable" if path else "unavailable through the browser resolver")
    return None, [fail("toolchain", "Chrome/Chromium installed: %s; required: major %d or newer" % (installed, minimum),
                       "install a qualified Chrome or Chromium executable visible to the web gate")]


def discover_npm_files(run, node_path, checkout: Path, selection: List[str]) -> set[str]:
    """Ask the shared JS runner which files its normal npm selection will launch."""
    script = ("const { discover } = require('./scripts/lib/test-runner');"
              "process.stdout.write(JSON.stringify(discover(process.cwd(), JSON.parse(process.argv[1]))));")
    argv = [node_path, "-e", script, json.dumps(selection)]
    try:
        result = run(argv, cwd=str(checkout), env={}, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupFailure([fail("selection", "npm runner file discovery could not run (%s)" % type(exc).__name__,
                                 "verify Node can load the shared npm runner from this checkout")]) from exc
    if result.returncode:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        detail = lines[0][:300] if lines else "exit %d" % result.returncode
        raise SetupFailure([fail("selection", "npm runner file discovery failed: %s" % detail,
                                 "verify Node can load the shared npm runner from this checkout")])
    try:
        files = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise SetupFailure([fail("selection", "npm runner file discovery returned invalid JSON",
                                 "verify the shared npm runner discovery result")]) from exc
    if not isinstance(files, list) or any(not isinstance(file, str) for file in files):
        raise SetupFailure([fail("selection", "npm runner file discovery returned an invalid file list",
                                 "verify the shared npm runner discovery result")])
    return {os.path.normpath(file) for file in files}


def check_scratch(evidence: Path, home: Path, tmp: Path, min_free_mb: int, timeout_s: int, reserve_s: int) -> List[Dict[str, str]]:
    failures = []
    for label, path in (("evidence", evidence), ("home", home), ("tmp", tmp)):
        try:
            probe = path / (".w-%d" % os.getpid())
            probe.write_text("x")
            probe.unlink()
        except OSError as exc:
            failures.append(fail("layout", "%s directory %s is not writable (%s)" % (label, path, type(exc).__name__), "pick a writable owned location"))
    free_mb = shutil.disk_usage(str(evidence)).free // (1024 * 1024)
    if free_mb < min_free_mb:
        failures.append(fail("layout", "only %d MB free (< %d)" % (free_mb, min_free_mb), "free disk before launch"))
    if timeout_s <= 0 or reserve_s < 0:
        failures.append(fail("layout", "invalid deadline", "use a positive --timeout-seconds"))
    return failures


def run_preflight_script(run, script: Path, env: Dict[str, str], *, loopback: bool = True) -> List[Dict[str, str]]:
    try:
        out = run(["/bin/bash", str(script), *([] if loopback else ["--host-only"])], capture_output=True, text=True, timeout=45, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return [fail("preflight", "%s could not run (%s)" % (script.name, type(exc).__name__))]
    if out.returncode:
        return [fail("preflight", "%s: %s" % (script.name, (out.stderr or out.stdout).strip().splitlines()[0] if (out.stderr or out.stdout).strip() else "rc=%d" % out.returncode),
                     "see the script's remediation text")]
    return []


# ------------------------------------------------------------ selection

def validate_selection(target: Dict[str, Any], select: List[str], checkout: Path) -> List[str]:
    spec = target.get("select")
    if not select:
        if target.get("quarantine_defaults"):
            try:
                from quarantine_list import load_quarantine
                data = load_quarantine(checkout)
                select = sorted({row['id'].removeprefix('daemon::').split('::', 1)[0]
                                 for row in data['nonblocking_tests'] if row['id'].startswith('daemon::tests/')})
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise SetupFailure([fail("selection", "quarantine inventory unavailable: %s" % exc, "")]) from exc
            if not select:
                return []
        if spec and "default_patterns" not in target:
            # A bare pytest target would collect its whole rootdir; a focused target never defaults to the full suite.
            raise SetupFailure([fail("selection", "this target requires at least one --select", "name the test files (and optional ::nodes) to run; use a v2-unit/v2-merge target for the full suite")])
        if not select:
            return list(target.get("default_patterns", []))
    if not spec:
        raise SetupFailure([fail("selection", "this target takes no --select", "")])
    pattern = re.compile(spec["pattern"])
    out = []
    root = checkout / spec.get("root", "")
    for item in [*select, *target.get("required_select", [])]:
        original = item
        file_part, separator, node = item.partition("::")
        file_path = Path(file_part)
        if file_path.is_absolute():
            try:
                file_part = str(file_path.resolve().relative_to(root.resolve()))
            except ValueError:
                pass
        elif spec.get("root") and file_part.startswith(spec["root"] + "/"):
            file_part = file_part[len(spec["root"]) + 1:]
        elif not file_part.startswith("tests/") and (root / "tests" / file_part).is_file():
            file_part = "tests/" + file_part
        item = file_part + (separator + node if separator else "")
        if item != original:
            print("[gate-env] selector normalized: %s" % item, flush=True)
        if item.startswith("-") or ".." in Path(item).parts or item.startswith("/") or not pattern.match(item):
            raise SetupFailure([fail("selection", "selector %r does not match the target's declared pattern" % item, "")])
        file_part = item.split("::", 1)[0]
        declared_directory = file_part in target.get("directory_select", []) and (root / file_part).is_dir()
        if "*" not in file_part and not (root / file_part).is_file() and not declared_directory:
            raise SetupFailure([fail("selection", "selector %r names no existing file" % item, "")])
        if not any(item == chosen or item.startswith(chosen + "::")
                   or ((root / chosen).is_dir() and item.startswith(chosen + "/")) for chosen in out):
            out.append(item)
    return out


# --------------------------------------------------------- classification

def junit_counts(path: Path) -> Optional[Dict[str, int]]:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
    return {k: sum(int(s.attrib.get(k, "0") or 0) for s in suites) for k in ("tests", "failures", "errors", "skipped")}


def classify_run_gate(evidence_json: Path, returncode: int, timed_out: bool, cancelled: bool) -> Tuple[str, Optional[Dict[str, str]], Dict[str, Any]]:
    """Fold run_gate evidence. Reads the runner's own `primary_outcome` (falling back to `reason` for
    older runners) and keeps its reporting/cleanup facts as secondaries instead of erasing them."""
    interrupted = ("cancelled", {"stage": "subject", "code": "cancelled"}, {}) if cancelled else (
        "timeout_unclassified", {"stage": "subject", "code": "wall_deadline"}, {})
    try:
        data = json.loads(evidence_json.read_text("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid gate evidence")
    except (OSError, ValueError):
        return interrupted if timed_out or cancelled else ("harness_failure", {"stage": "subject", "code": "no_gate_evidence"}, {})
    if timed_out or cancelled:
        source = data.get("source") or {}
        try:
            root = Path(data["repo_root"])
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=10).strip()
            status = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root, text=True, timeout=10)
            if (not data.get("blocking_frozen") or not data.get("finished") or not data.get("tiers")
                    or sha != data.get("sha") or sha != source.get("sha_before") or sha != source.get("sha_after")
                    or status or status != source.get("status_after") or status != source.get("status_before")):
                raise ValueError("unverified frozen verdict")
            returncode = 0 if data.get("passed") else 1
        except (OSError, KeyError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            return interrupted
    tiers = data.get("tiers", [])
    secondary: Dict[str, Any] = {"advisory": "interrupted" if cancelled else "timed_out"} if timed_out or cancelled else {}
    reporting = sorted({r for t in tiers for r in (t.get("secondary_outcomes") or [])})
    if reporting:
        secondary["reporting"] = reporting
    if data.get("finished") is False:
        return "incomplete", {"stage": "subject", "code": "evidence_not_finished"}, secondary
    first = next((t for t in tiers if not t.get("passed")), None)
    if first is None and returncode == 0:
        return "pass", None, dict(secondary, tiers=[t.get("tier") for t in tiers])
    if first is None:
        return "harness_failure", {"stage": "subject", "code": "rc_%d_without_failed_tier" % returncode}, secondary
    reason = first.get("primary_outcome") or first.get("reason") or "unknown"
    counts = first.get("counts") or {}
    ff = {"stage": first.get("tier", "subject"), "code": reason}
    kind = (first.get("termination") or {}).get("kind")
    if kind == "external_signal" or reason == "terminated":
        return "cancelled", ff, secondary
    if reason == "deadline_envelope_exceeded":
        return "setup_failure", ff, secondary
    if reason in ("ambient_tmux", "tmux_missing", "preflight_failed", "dirty_worktree", "live_daemon_host_needs_window", "invalid_soak_tier", "invalid_basetemp", "quarantine_invalid", "gate_base_mismatch", "gate_base_unavailable") or reason.startswith("manifest_error"):
        return "setup_failure", ff, secondary
    if reason == "timeout":
        return "timeout_unclassified", ff, secondary
    if kind == "subject_signal":
        return "harness_failure", ff, secondary  # killed by a signal the runner did not send
    if reason == "test_failures":
        return ("product_failure" if counts.get("failures") or counts.get("errors") else "unknown"), ff, secondary
    if reason == "coverage_loss":
        return "product_failure", ff, secondary
    if reason == "coverage_inconclusive":
        return "harness_failure", ff, secondary
    if reason in ("missing_junit", "invalid_junit", "no_tests_collected", "source_changed_during_gate", "contract_skipped", "contract_launch_failed", "soak_skipped", "evidence_incomplete", "usage_manifest_invalid", "usage_manifest_timeout"):
        return "harness_failure", ff, secondary
    return "unknown", ff, secondary


def classify_pytest(junit: Path, returncode: int, timed_out: bool, cancelled: bool) -> Tuple[str, Optional[Dict[str, str]], Dict[str, Any]]:
    if cancelled:
        return "cancelled", {"stage": "subject", "code": "cancelled"}, {}
    if timed_out:
        return "timeout_unclassified", {"stage": "subject", "code": "wall_deadline"}, {}
    counts = junit_counts(junit)
    if counts is None:
        return "harness_failure", {"stage": "subject", "code": "missing_junit"}, {}
    if counts["tests"] == 0:
        return "harness_failure", {"stage": "subject", "code": "no_tests_collected"}, {"counts": counts}
    if returncode == 0 and not counts["failures"] and not counts["errors"]:
        return "pass", None, {"counts": counts}
    if counts["failures"]:
        return "product_failure", {"stage": "subject", "code": "test_failures"}, {"counts": counts}
    return "unknown", {"stage": "subject", "code": "errors_without_assertions"}, {"counts": counts}


def classify_quarantine_pytest(junit: Path, final: Path, returncode: int, timed_out: bool, cancelled: bool):
    try:
        witness = json.loads(final.read_text())
        root = Path(witness['repo_root'])
        source = {'sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True, timeout=10).strip(),
                  'dirty': bool(subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=all'], cwd=root, text=True, timeout=10).strip())}
        if (witness.get('complete') is not True or ((cancelled or timed_out) and source['dirty']) or source != witness['source_before'] or source != witness['source_after']
                or str(junit.resolve()) != witness['junit'] or hashlib.sha256(junit.read_bytes()).hexdigest() != witness['junit_sha256']):
            raise ValueError('unverified blocking witness')
        outcome, failure, secondary = classify_pytest(junit, witness['blocking_returncode'], False, False)
        if cancelled or timed_out:
            secondary['advisory'] = 'interrupted' if cancelled else 'timed_out'
        elif returncode != witness['blocking_returncode']:
            return 'harness_failure', {'stage': 'subject', 'code': 'blocking_returncode_mismatch'}, secondary
        return outcome, failure, secondary
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        outcome, failure, secondary = classify_pytest(junit, returncode, timed_out, cancelled)
        if outcome == 'product_failure' or timed_out or cancelled:
            return outcome, failure, secondary
        return 'harness_failure', {'stage': 'subject', 'code': 'blocking_witness_invalid'}, secondary


def classify_npm(summary: Path, returncode: int, timed_out: bool, cancelled: bool) -> Tuple[str, Optional[Dict[str, str]], Dict[str, Any]]:
    if cancelled:
        return "cancelled", {"stage": "subject", "code": "cancelled"}, {}
    if timed_out:
        return "timeout_unclassified", {"stage": "subject", "code": "wall_deadline"}, {}
    try:
        data = json.loads(summary.read_text("utf-8"))
    except (OSError, ValueError):
        return "harness_failure", {"stage": "subject", "code": "no_runner_summary"}, {}
    rows = data.get("files", [])
    secondary: Dict[str, Any] = {"files": len(rows)}
    unclean = [r["file"] for r in rows if (r.get("cleanup") or {}).get("status") not in (None, "clean", "not_started")]
    if unclean:
        secondary["cleanup"] = "failed"
    if data.get("runner_errors") or data.get("directory_cleanup_errors"):
        return "harness_failure", {"stage": "subject", "code": "runner_errors"}, secondary
    if any(r.get("status") == "timeout" for r in rows):
        return "timeout_unclassified", {"stage": "subject", "code": "file_timeout"}, secondary
    failed_rows = [r for r in rows if r.get("status") == "fail"]
    incomplete = [r["file"] for r in failed_rows if r.get("reason") == "node_completion_incomplete"]
    if incomplete:
        secondary["incomplete_files"] = incomplete
        secondary["observed_assertions"] = [fact for row in failed_rows for fact in row.get("failures", [])]
        if len(incomplete) == len(failed_rows):
            return "harness_failure", {"stage": "subject", "code": "node_completion_incomplete"}, secondary
    if failed_rows:
        return ("cleanup_failure" if unclean and all((r.get("execution") or {}).get("exitCode") == 0 for r in rows if r.get("status") == "fail") else "product_failure"), \
            {"stage": "subject", "code": "test_failures"}, secondary
    if data.get("exit_code") == 0 and returncode == 0:
        return "pass", None, secondary
    return "unknown", {"stage": "subject", "code": "rc_%d" % returncode}, secondary


def classify_web(summary: Path, returncode: int, timed_out: bool) -> Tuple[str, Optional[Dict[str, str]], Dict[str, Any]]:
    if timed_out:
        return "timeout_unclassified", {"stage": "subject", "code": "wall_deadline"}, {}
    try:
        data = json.loads(summary.read_text("utf-8"))
    except (OSError, ValueError):
        return "harness_failure", {"stage": "subject", "code": "missing_web_summary"}, {}
    phases = data.get("phases", [])
    failed = next((p for p in phases if p.get("returncode") != 0), None)
    if not failed and returncode == 0 and len(phases) == 2:
        return "pass", None, {"phases": len(phases)}
    if failed and failed.get("failed_scenarios"):
        return "product_failure", {"stage": "subject", "code": "test_failures"}, {
            key: failed[key] for key in ("scenarios_passed", "scenarios_failed", "failed_scenarios") if key in failed}
    # A nonzero browser exit without assertion evidence is not a product assertion.
    return "harness_failure", {"stage": "subject", "code": "web_gate_failed"}, {"phases": phases}


# ---------------------------------------------------------------- runner

def source_identity(checkout: Path) -> Dict[str, Any]:
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(checkout), check=True, capture_output=True, text=True, timeout=15, env=env).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=str(checkout), check=True, capture_output=True, text=True, timeout=60, env=env).stdout.strip())
        return {"sha": sha or UNKNOWN, "dirty": dirty}
    except (OSError, subprocess.SubprocessError):
        return {"sha": UNKNOWN, "dirty": None}


UNKNOWN = ga.UNKNOWN


def harness_identity() -> str:
    h = hashlib.sha256()
    for p in (Path(__file__), HERE / "lib" / "gate_attempts.py", HERE / "lib" / "instruction_snapshot.py",
              HERE / "lib" / "gate_prelease.py", HERE / "lib" / "gate_routing.py", CONFIG_PATH):
        h.update(p.read_bytes())
    return h.hexdigest()


def evidence_refs(folder: Path) -> List[Dict[str, Any]]:
    refs = []
    if folder.is_dir():
        for p in sorted(folder.iterdir()):
            if p.is_file() and p.stat().st_size <= 64 * 1024 * 1024:
                refs.append({"host": socket.gethostname().split(".")[0], "path": str(p), "sha256": file_digest(p), "bytes": p.stat().st_size})
    return refs


def stop_group(proc: subprocess.Popen, grace: float = 20.0) -> None:
    # Every subject is launched with start_new_session=True: its PID is the
    # retained group identity even after wait() has reaped the session leader.
    pgid = proc.pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            proc.poll()
            return
        except PermissionError:
            return  # caller records surviving group as an unproved cleanup
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            proc.poll()  # reap the leader without mistaking it for the group
            if not group_alive(pgid):
                return
            time.sleep(min(0.02, max(0, deadline - time.monotonic())))
    proc.poll()



class OwnedProcesses:
    """The gate owner manifest (tools/gate_owner_manifest.py) for a subject the entrypoint launches directly.

    Test fixtures record the daemons/tmux servers they start into it (V2_GATE_OWNER_MANIFEST); `stop` reaps
    exactly those after the subject ends, is cancelled or times out, so teardown never depends on one process group."""

    ENV = "V2_GATE_OWNER_MANIFEST"

    def __init__(self, service_dir: Path, path: Path) -> None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("gate_owner_manifest_for_gate_env", service_dir / "tools" / "gate_owner_manifest.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)  # type: ignore[union-attr]
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.module.reap_manifest(path)  # a stale manifest from a dead owner is reaped, a live one raises
        self.run_id = self.module.initialize_manifest(path)

    def stop(self) -> bool:
        """True when every recorded entry of this run was reaped and the manifest is gone."""
        try:
            self.module.mark_owner_stopping(self.path)
            self.module.reap_manifest(self.path, self.run_id)
        except Exception:  # a manifest that cannot be read is an unproven teardown, not a crash
            return False
        return not self.path.exists()


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Cancelled(BaseException):
    pass


def require_queued_source(source, expected=None):
    sha = source["sha"]
    if source["dirty"] is not False or not re.fullmatch(r"[0-9a-f]{40}", sha) or (expected and sha != expected):
        raise SetupFailure([fail("prelease_source", f"need clean checked-out HEAD {expected or sha}; found {sha}")])
    return sha


def require_live_quarantine(checkout):
    from quarantine_list import load_quarantine

    try:
        load_quarantine(checkout)
    except (OSError, ValueError) as exc:
        raise SetupFailure([fail("quarantine_invalid", str(exc))]) from exc


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("prepare", "run", "queue"))
    parser.add_argument("--profile", required=True)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--evidence-dir", type=Path)
    parser.add_argument("--target")
    parser.add_argument("--select", action="append", default=[], help="run only: test files/nodes; required for pytest targets (never defaults to the full suite)")
    parser.add_argument("--changed-tests", action="store_true")
    parser.add_argument("--base-pin", type=Path, help="authoritative base pin created before booking a queued gate")
    parser.add_argument("--expect-seconds", type=int, help="queue: expected full gate runtime")
    parser.add_argument("--max-seconds", type=int, default=8400, help="queue: full gate runtime limit")
    parser.add_argument("--queued-commit", help=argparse.SUPPRESS)
    parser.add_argument("--queued-home-bytes", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--shard-index", type=int)
    parser.add_argument("--shard-count", type=int)
    parser.add_argument("--pass-env", action="append", default=[], metavar="NAME")
    parser.add_argument("--spec")
    parser.add_argument("--series")
    parser.add_argument("--purpose", choices=ga.PURPOSES)
    parser.add_argument("--attempt-manifest", type=Path)
    parser.add_argument("--prior-attempt")
    parser.add_argument("--history-complete", action="store_true", help="assert complete first-invocation history for this new stable series; never for a retry")
    parser.add_argument("--timeout-seconds", type=int)
    parser.add_argument("--tmp-root", type=Path)
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--checkout", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    parser.add_argument("--hook-suite", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--instruction-digest", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    fleet = None
    routing_error = None
    if routing.SETTING in os.environ and args.command != "prepare":
        if os.environ.get("PENTACLE_GATE_HOST"):
            parser.error("peer bookings must use the held peer transport")
        if args.queued_commit:
            if not re.fullmatch(r"hold-[0-9a-f]{32}", os.environ.get(routing.WINDOW, "")):
                parser.error("queue handoff requires a lease")
        elif args.command == "queue" or args.target != "web-gate":
            if os.environ.get(routing.WINDOW):
                parser.error("already under a lease, invoke gate_env directly outside gate run")
            try:
                fleet = routing.configure(args)
            except (OSError, ValueError, TypeError) as exc:
                routing_error = str(exc)
            if args.command == "run":
                if argv[0] != "run":
                    parser.error("place run before wrapper options")
                args.command = argv[0] = "queue"
    queuing = args.command == "queue"
    if queuing and argv[0] != "queue":
        parser.error("place queue before wrapper options")
    if args.queued_commit is not None or args.queued_home_bytes is not None:
        if args.command != "run" or not args.queued_commit or not args.queued_home_bytes:
            parser.error("invalid queue handoff")

    workspace = args.workspace.resolve()
    checkout = args.checkout.resolve()
    attempt_id = ga.new_attempt_id()
    default_tmp_root = Path("/tmp/ge-%d" % os.getuid()).resolve()
    tmp_root = (args.tmp_root or default_tmp_root).resolve()
    evidence = (args.evidence_dir or workspace / "evidence" / attempt_id).resolve()
    requested_workspace, requested_tmp_root, requested_evidence = workspace, tmp_root, evidence
    warnings = []

    def warn_default(option, requested, effective):
        warnings.append({"option": option, "requested": requested, "effective": effective})
        print("[gate-env] warning: %s requested %s; using %s" % (option, requested, effective), flush=True)

    try:
        max_tmp = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))["max_tmpdir_bytes"]
        if type(max_tmp) is not int or max_tmp <= 0:
            max_tmp = 48
    except (OSError, ValueError, KeyError, TypeError):
        max_tmp = 48  # load_config reports a malformed configuration below.
    home, tmp, basetemp = scratch_paths(workspace, tmp_root, attempt_id)
    if check_layout(checkout, workspace, evidence, home, tmp, basetemp, max_tmp):
        short = attempt_id[:8]
        workspace = Path("/tmp/gw-%d-%s" % (os.getuid(), short)).resolve()
        tmp_root = default_tmp_root
        evidence = Path(tempfile.mkdtemp(prefix="gv-", dir="/tmp")).resolve()
        home, tmp, basetemp = scratch_paths(workspace, tmp_root, attempt_id)
        print("[gate-env] using owned temporary workspace and evidence: %s %s" % (workspace, evidence), flush=True)
    if args.attempt_manifest and (_inside(args.attempt_manifest.resolve(), checkout) or
                                  (evidence != requested_evidence and _inside(args.attempt_manifest.resolve(), requested_evidence))):
        args.attempt_manifest = evidence / "attempt-manifest.json"
        print("[gate-env] using temporary attempt manifest: %s" % args.attempt_manifest, flush=True)
    try:
        evidence.mkdir(parents=True, exist_ok=True)
    except OSError:
        prior_evidence = evidence
        evidence = Path(tempfile.mkdtemp(prefix="gv-", dir="/tmp")).resolve()
        if args.attempt_manifest and _inside(args.attempt_manifest.resolve(), prior_evidence):
            args.attempt_manifest = evidence / "attempt-manifest.json"
        print("[gate-env] using temporary evidence directory: %s" % evidence, flush=True)

    for option, requested, effective in (("--workspace", requested_workspace, workspace),
                                         ("--tmp-root", requested_tmp_root, tmp_root),
                                         ("--evidence-dir", requested_evidence, evidence)):
        if requested != effective:
            warn_default(option, str(requested), str(effective))

    missing_identity = [n for n, v in (("spec", args.spec), ("series", args.series), ("purpose", args.purpose)) if not v]
    identity = {
        "spec_id": args.spec or UNKNOWN, "series_id": (args.series + ".prelease" if queuing and args.series else args.series or UNKNOWN),
        "purpose": args.purpose or UNKNOWN,
        "prior_attempt_id": args.prior_attempt, "command": args.command, "profile": args.profile, "target": args.target,
        "host": socket.gethostname().split(".")[0],
        "owner_stream_id": os.environ.get("AGENT_ORCH_STREAM_ID") or UNKNOWN,
        "owner_generation": os.environ.get("PENTACLE_SESSION_GENERATION") or UNKNOWN,
        "history": "unknown" if missing_identity else ("continues" if args.prior_attempt else "first_observed"),
        "history_complete": bool(args.history_complete and not missing_identity and not args.prior_attempt),
        "requested_at": ga.utc_now(),
        "identities": {"source": source_identity(checkout), "harness": harness_identity(), "config": None, "profile": None},
        "selected": {"select": list(args.select), "pass_env_names": list(args.pass_env)},
    }
    writer = ga.AttemptWriter(evidence, attempt_id, identity=identity)
    writer.emit("started")
    print("[gate-env] attempt=%s evidence=%s" % (attempt_id, evidence))

    state: Dict[str, Any] = {"outcome": "harness_failure", "first_failure": {"stage": "setup", "code": "crash"}, "secondary": {}, "evidence": [], "extra": {}}
    cancelled = {"hit": False}
    run_dir = home.parent

    def on_signal(_n, _f):
        cancelled["hit"] = True
        raise Cancelled()

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    proc = None
    owner: Optional[OwnedProcesses] = None
    target: Optional[Dict[str, Any]] = None
    resolved_selection: Optional[List[str]] = None
    instruction_input = None
    scratch_allocated = False
    queue_command = None
    try:
        if routing_error:
            raise SetupFailure([fail("routing", routing_error)])
        if args.history_complete and (missing_identity or args.prior_attempt):
            raise SetupFailure([fail("identity_args", "--history-complete requires full identity and no prior attempt")])
        if args.command in ("run", "queue") and not args.target:
            raise SetupFailure([fail("identity_args", f"{args.command} needs --target")])
        config = load_config(CONFIG_PATH)
        child_umask = int(config["umask"], 8)
        run_child = partial(subprocess.run, umask=child_umask)
        profile = config["profiles"].get(args.profile)
        if profile is None:
            raise SetupFailure([fail("config", "unknown profile %r" % args.profile, "choose one of %s" % sorted(config["profiles"]))])
        target = None
        if args.target:
            target = profile["targets"].get(args.target)
            if target is None:
                raise SetupFailure([fail("config", "unknown target %r" % args.target, "choose one of %s" % sorted(profile["targets"]))])
        if args.shard_index is not None or args.shard_count is not None:
            if (args.command not in ("run", "queue") or not target or not target.get("shardable")
                    or args.shard_index is None or args.shard_count is None
                    or not 0 <= args.shard_index < args.shard_count):
                raise SetupFailure([fail("selection", "sharding requires a shardable target and 0 <= index < count")])
        if args.command == "prepare":
            # prepare never launches a subject: it provisions and preflights --target's needs (or every target's when none is named).
            if args.select:
                raise SetupFailure([fail("selection", "prepare takes no --select (it launches nothing)", "use `run` to execute a selection")])
            if target is not None:
                target = dict(target, kind="prepare")
        if target is None:  # prepare without a target: the union of every target's needs
            target = {"kind": "prepare", "needs": sorted({n for t in profile["targets"].values() for n in t.get("needs", [])}),
                      "npm_ci": any(t.get("npm_ci") for t in profile["targets"].values()), "timeout_s": 600, "max_timeout_s": 600}
        needs_base = target["kind"] == "run_gate" and (target.get("gate") == "merge" or args.changed_tests)
        if args.base_pin is not None and (queuing or not (args.queued_commit or needs_base)):
            raise SetupFailure([fail("selection", "--base-pin requires run with the daemon merge gate or --changed-tests; queue creates its own pin")])
        if queuing or args.queued_commit:
            if checkout != REPO_ROOT:
                raise SetupFailure([fail("prelease_source", "use gate_env.py from the queue candidate's own checkout")])
            sys.path.insert(0, str(HERE))
            if args.queued_commit:
                require_queued_source(identity["identities"]["source"], args.queued_commit)
                if len(os.fsencode(home)) != args.queued_home_bytes:
                    raise SetupFailure([fail("prelease_ssh_path", "gate HOME byte length changed while waiting")])
                require_live_quarantine(checkout)
            else:
                if args.profile != "pentacle" or not (fleet or target.get("gate") in ("merge", "unit") or args.target == "cli-pytest"):
                    raise SetupFailure([fail("selection", "queue supports daemon merge/unit and cli-pytest")])
                if (not args.spec or not args.expect_seconds
                        or not 0 < args.expect_seconds <= args.max_seconds <= 14400):
                    raise SetupFailure([fail("identity_args", "queue needs --spec and positive --expect-seconds within --max-seconds")])
                queued_sha = require_queued_source(identity["identities"]["source"])
                sys.path.insert(0, str(checkout / "services/chat-stream-v2/tools"))
                from gate_base import BaseError, BASE_TIMEOUT_S, fetch_pin
                try:
                    queued_pin = fetch_pin(checkout, queued_sha, BASE_TIMEOUT_S)
                except BaseError as exc:
                    state["extra"]["base_pin"] = exc.evidence
                    raise SetupFailure([fail(exc.reason, str(exc))]) from exc
        identity["identities"]["config"] = ga.digest_of(config)
        identity["identities"]["profile"] = ga.digest_of(profile)
        timeout_s = args.timeout_seconds if args.timeout_seconds is not None else target["timeout_s"]
        if timeout_s <= 0:
            timeout_s = target["timeout_s"]
        elif timeout_s > target["max_timeout_s"]:
            timeout_s = target["max_timeout_s"]
        if args.timeout_seconds is not None and timeout_s != args.timeout_seconds:
            warn_default("--timeout-seconds", args.timeout_seconds, timeout_s)
        selection = validate_selection(target, args.select, checkout) if target["kind"] != "prepare" else []
        resolved_selection = list(selection)  # retained even when setup fails before prepared
        if args.hook_suite:
            if args.target not in ("cli-pytest", "shared-pytest") or selection != ["tests"]:
                raise SetupFailure([fail("selection", "hook suite requires a complete CLI or shared suite")])
            # The optional hook has always made all cases blocking, including quarantined cases.
            target = dict(target, quarantine_suite=None)
        subject_target = target
        if queuing:
            # Reuse the full gate's venv key. The admission checks do not probe tmux or launch tiers.
            target = dict(target, kind="prepare", capabilities=None, preflight_script=None,
                          npm_ci=False, npm_build=[], process_listing=False,
                          needs=[name for name in target["needs"] if name != "tmux"])
        # This explicitly selected integration file boots the same fixture as web-gate.
        # Reuse its declared prerequisites before preparing the exact child context.
        selected_files = set()
        if subject_target["kind"] == "npm_test":
            node_tools, tool_failures = resolve_toolchain(config, ["node"])
            if tool_failures:
                raise SetupFailure(tool_failures)
            selected_files = discover_npm_files(run_child, node_tools["node"]["path"], checkout, selection)
        interrupt_selected = "test/e2e/web_gate_interrupt.test.js" in selected_files
        web_selected = bool(selected_files & {
            "test/e2e/web_gate_interrupt.test.js", "test/e2e/web_wrap_paste_gate.test.js",
            "test/e2e/web_wrap_paste_served.test.js"})
        browser_needed = args.target == "web-gate" or web_selected or bool(selected_files & {
            "test/e2e/console_capture.test.js", "test/e2e/viewport_live.test.js", "test/e2e/web_gate.js"})
        needs_browser = browser_needed
        if queuing:
            web_selected = interrupt_selected = browser_needed = False
        if web_selected:
            web = profile["targets"]["web-gate"]
            target = dict(target, npm_build=web["npm_build"], test_file_timeout_ms=web["timeout_s"] * 1000)
        if interrupt_selected:
            target = dict(target, **{key: web[key] for key in ("needs", "capabilities", "npm_build")},
                          test_file_timeout_ms=web["timeout_s"] * 1000)
        pass_env = {}
        for name in args.pass_env:
            if name not in os.environ:
                raise SetupFailure([fail("selection", "pass-env %s is not set in the caller's environment" % name)])
            pass_env[name] = os.environ[name]

        if args.target == "cli-pytest" and ENV_NAME in pass_env:
            try:
                instruction_input = instruction_snapshot(pass_env.get(ENV_NAME))
            except ValueError as exc:
                raise SetupFailure([fail("dependencies", str(exc), "supply the frozen read-only CLI instruction snapshot")]) from exc

        if args.instruction_digest and (not instruction_input or
                                        instruction_input["manifest"]["sha256"] != args.instruction_digest):
            raise SetupFailure([fail("dependencies", "peer instruction snapshot mismatch")])
        failures = check_layout(checkout, workspace, evidence, home, tmp, basetemp, config["max_tmpdir_bytes"])
        if failures:
            raise SetupFailure(failures)
        scratch_allocated = True
        for d in (home, basetemp, tmp, tmp_root):
            d.mkdir(parents=True, exist_ok=True)
        toolchain, tool_fail = resolve_toolchain(config, target.get("needs", []))
        failures += tool_fail
        locale_name, locale_fail = pick_locale(config)
        if locale_fail:
            failures.append(locale_fail)
        if failures:
            raise SetupFailure(failures)  # nothing below is safe without a toolchain/layout

        prepared_dir = workspace / "prepared" / prepared_key(config, args.profile, profile, toolchain, checkout, bool(target.get("npm_ci")))
        env = build_env(config, profile, target, checkout=checkout, toolchain=toolchain, venv=None, home=home, tmp=tmp, locale_name=locale_name,
                        evidence=evidence, attempt_id=attempt_id, pass_env=pass_env, ambient=dict(os.environ))
        system = "darwin" if sys.platform == "darwin" else "linux"
        runner_preflight = target.get("kind") == "run_gate"
        if runner_preflight:
            env["V2_PYTHON_BIN"] = toolchain["python"]["path"]
            failures += run_preflight_script(run_child, checkout / "services/chat-stream-v2/tools/gate_preflight.sh", env,
                                             loopback=target.get("gate") in ("contract", "merge", "smoke", "soak"))
            if failures:
                raise SetupFailure(failures)
        if not queuing:
            _, failures = check_host_tools(run_child, config, target, env, system=system)
            if failures:
                raise SetupFailure(failures)
        log = lambda m: print("[gate-env] " + m, flush=True)  # noqa: E731
        log("Python bytecode writes disabled for disposable fixtures")
        venv = None
        dep_info: Dict[str, Any] = {}
        if "python" in target.get("needs", []):
            venv, dep_info, f = ensure_python_env(run_child, config, profile, toolchain, checkout, prepared_dir, env, args.rebuild, log)
            failures += f
        npm_info: Dict[str, Any] = {}
        if target.get("npm_ci") and not failures:
            npm_info, f = ensure_npm_env(run_child, checkout, prepared_dir, env, profile, args.rebuild, log)
            failures += f
        if failures:
            raise SetupFailure(failures)
        for build in target.get("npm_build", []):
            out = run_child(["npm", "run", build], cwd=str(checkout), env=env, capture_output=True, text=True, timeout=300)
            build_log = evidence / ("build-%s.log" % build.replace(":", "-"))
            build_log.write_text(out.stdout + out.stderr)
            if out.returncode:
                raise SetupFailure([fail("dependencies", "npm run %s failed; see %s" % (build, build_log.name))])

        env = build_env(config, profile, target, checkout=checkout, toolchain=toolchain, venv=venv, home=home, tmp=tmp, locale_name=locale_name,
                        evidence=evidence, attempt_id=attempt_id, pass_env=pass_env, ambient=dict(os.environ))
        if queuing:
            from gate_prelease import check_residue, check_selectors, check_ssh_path, notify_owners, quarantine_checks

            log_dir = evidence / ("prelease-" + attempt_id)
            log_dir.mkdir()
            python = venv / "bin" / "python"
            checked_quarantine = quarantine_checks(checkout, queued_pin["target_tip"], args.expect_seconds)
            errors = checked_quarantine["errors"]
            if errors.get("main"):
                log("main quarantine warning: " + errors["main"])
            checks = [check_ssh_path(python, checkout / profile["service_dir"], env, log_dir)]
            checks.extend(check_residue(python, checkout, env, log_dir, queued_pin))
            # Pytest's quarantine hooks also refuse a bad candidate inventory. Keep that refusal distinct.
            if errors.get("candidate"):
                failures.append(fail("quarantine_invalid", errors["candidate"]))
            else:
                checks.extend(check_selectors(python, checkout, env, basetemp, log_dir))
            state["extra"].update(base_pin=queued_pin, prelease_checks=checks, quarantine=checked_quarantine,
                                  deliveries=notify_owners(checked_quarantine["warnings"]))
            state["evidence"] = evidence_refs(log_dir)
            failures.extend(fail("prelease_" + row["check"], row["detail"] + "; see " + row["log"],
                                 "use a shorter --workspace" if row["check"] == "ssh-path" else "")
                            for row in checks if not row["passed"])
            if failures:
                raise SetupFailure(failures)
            require_queued_source(source_identity(checkout), queued_sha)
            require_live_quarantine(checkout)
            # Carry this admission's authoritative pin through the wait.
            frozen_pin = log_dir / "base-pin.json"
            with frozen_pin.open("x", encoding="utf-8") as output:
                json.dump(queued_pin, output)
            child_args = ["run", *argv[1:], "--workspace", str(workspace), "--tmp-root", str(tmp_root),
                          "--evidence-dir", str(evidence), "--base-pin", str(frozen_pin),
                          "--queued-commit", queued_sha, "--queued-home-bytes", str(len(os.fsencode(home)))]
            if fleet:
                child_args += ["--spec", args.spec]
            if args.attempt_manifest:
                child_args += ["--attempt-manifest", str(args.attempt_manifest.resolve())]
            runner = []
            child = [sys.executable, str(Path(__file__).resolve()), *child_args]
            if fleet:
                try:
                    placement, runner, remote = routing.route(
                        fleet, args, subject_target, selection, selected_files, checkout, queued_pin,
                        frozen_pin, evidence, instruction_input, needs_browser)
                except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
                    raise SetupFailure([fail("routing", str(exc))]) from exc
                state["extra"]["placement"] = placement
                log("placement=" + json.dumps(placement, sort_keys=True))
                if remote:
                    child = remote
            queue_command = ["agent-orch", "gate", "run", *runner, "--spec", args.spec, "--commit", queued_sha,
                             "--expect-seconds", str(args.expect_seconds), "--max-seconds", str(args.max_seconds),
                             "--", *child]
            state["evidence"] = evidence_refs(log_dir)
        if runner_preflight:
            env["PENTACLE_GATE_PREFLIGHT_DONE"] = str(os.getpid())
            window = os.environ.get("PENTACLE_GATE_WINDOW", "")
            if re.fullmatch(r"hold-[0-9a-f]{32}", window):
                env["PENTACLE_GATE_WINDOW"] = window
        service_dir = checkout / profile["service_dir"]
        # Preflight from the child's own context; every independent fault in one pass.
        failures += check_scratch(evidence, home, tmp, config["min_free_mb"], timeout_s, config["reserve_s"])
        failures += check_node_npm(run_child, toolchain, env)
        if not queuing:
            verified_tools, tool_fail = check_host_tools(run_child, config, target, env, system=system)
            failures += tool_fail
            toolchain.update(verified_tools)
        if browser_needed:
            chrome, tool_fail = check_chrome(run_child, checkout, env, config["tools"]["chrome"]["minimum_major"])
            failures += tool_fail
            if chrome:
                toolchain["chrome"] = chrome
                env["PENTACLE_CHROME"] = chrome["path"]
        if venv is not None:
            failures += check_dependencies(run_child, venv / "bin" / "python", env, [checkout / r for r in profile["python_requirements"]])
            caps = config["capability_sets"].get(target.get("capabilities") or "", [])
            if runner_preflight:
                caps = [name for name in caps if name in ("lsof descriptor readable", "environment: isolated Python dependencies")]
            if caps and not failures:
                unavailable = check_capabilities(run_child, venv / "bin" / "python", env, service_dir / "tests", caps)
                if target.get("strict_capabilities", True):
                    failures += unavailable
                else:
                    for item in unavailable:
                        log("capability unavailable: " + item["detail"])
        if target.get("process_listing"):
            # Node's runner currently needs process listing to reap its owned groups.
            failures += check_process_listing(run_child, env)
        if args.command == "run" and (args.target == "web-gate" or web_selected):
            # Optional npm dependencies can be silently dropped by a successful install.
            # Probe from the exact checkout on both fresh and reused preparations.
            terminal_failure = None
            try:
                probe = run_child(["node", "-e", "require('node-pty')"],
                                  cwd=str(checkout), env=env, capture_output=True, text=True, timeout=10)
                if probe.returncode:
                    terminal_failure = "node-pty is unavailable: " + probe.stderr[-400:]
            except (OSError, subprocess.TimeoutExpired) as exc:
                tail = getattr(exc, "stderr", "") or ""
                if isinstance(tail, bytes):
                    tail = tail.decode("utf-8", errors="replace")
                terminal_failure = "node-pty probe failed (%s): %s" % (type(exc).__name__, tail[-400:])
            if terminal_failure:
                if not npm_info.get("reused") and "ci_output_tail" in npm_info:
                    state["extra"]["npm"] = {"ci_output_tail": npm_info["ci_output_tail"]}
                failures.append(fail("dependencies", terminal_failure))
        if web_selected and not (checkout / "renderer/dist/web/next/index.html").is_file():
            failures.append(fail("dependencies", "selected web integration needs the web build"))
        if target.get("preflight_script") and not runner_preflight and not failures:
            failures += run_preflight_script(run_child, checkout / target["preflight_script"], env)
        if failures:
            raise SetupFailure(failures)
        writer.emit("prepared", toolchain={k: {"version": v["version"], "sha256": v["sha256"], "realpath": v["realpath"]} for k, v in toolchain.items()},
                    locale=locale_name, dependency=dep_info, npm=npm_info, prepared_key=prepared_dir.name,
                    effective_selection=selection, umask=config["umask"],
                    **({"warnings": warnings} if warnings else {}),
                    **({"passed_environment": {ENV_NAME: instruction_input}} if instruction_input else {}),
                    env_names=sorted(env), capabilities_checked=config["capability_sets"].get(target.get("capabilities") or "", []))
        log("preflight ok")

        if target["kind"] == "prepare":
            state.update(outcome="pass", first_failure=None)
        else:
            if args.queued_commit:
                require_queued_source(source_identity(checkout), args.queued_commit)
                require_live_quarantine(checkout)
            command, results = build_command(config, target, venv, checkout, service_dir, evidence, basetemp, selection, timeout_s, env,
                                             **({"changed_tests": True} if args.changed_tests else {}),
                                             **({"shard_index": args.shard_index, "shard_count": args.shard_count}
                                                if args.shard_index is not None else {}))
            if args.base_pin is not None and needs_base:
                command.extend(("--base-pin", str(args.base_pin.absolute())))
            if target["kind"] == "pytest_files":  # establish ownership before claiming a subject start
                owner = OwnedProcesses(service_dir, basetemp / ".owned.json")
                env[OwnedProcesses.ENV] = str(owner.path)
            writer.emit("subject_started", command_kind=target["kind"], argv_digest=ga.digest_of(command), timeout_s=timeout_s)
            t_start = time.monotonic()
            proc = subprocess.Popen(command, cwd=str(results["cwd"]), env=env, start_new_session=True, umask=child_umask)
            timed_out = False
            try:
                proc.wait(timeout=results.get("wall_s", timeout_s + config["reserve_s"]))
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_group(proc)
            pgid = proc.pid
            if group_alive(pgid):
                state["secondary"]["cleanup"] = "survivors_terminated"
                stop_group(proc)
                if group_alive(pgid):
                    state["secondary"]["cleanup"] = "failed"
            outcome, ff, more = results["classify"](proc.returncode, timed_out)
            state.update(outcome=outcome, first_failure=ff)
            state["secondary"].update(more)
            state["extra"] = {"subject_elapsed_s": round(time.monotonic() - t_start, 3), "returncode": proc.returncode}
            if outcome == "pass" and state["secondary"].get("cleanup") == "failed":
                state["outcome"] = "cleanup_failure"
        if not queuing:
            state["evidence"] = evidence_refs(evidence / "gate")
    except SetupFailure as exc:
        state.update(outcome="setup_failure", first_failure={"stage": "setup", "code": exc.failures[0]["code"]},
                     extra=dict(state["extra"], failures=exc.failures))
    except Cancelled:
        state.update(outcome="cancelled", first_failure={"stage": "subject" if proc else "setup", "code": "cancelled"})
        if proc is not None:
            if proc.poll() is None or group_alive(proc.pid):
                stop_group(proc)
            if group_alive(proc.pid):
                state["secondary"]["cleanup"] = "failed"
            if target["kind"] == "run_gate" or target.get("quarantine_suite"):
                outcome, failure, more = results["classify"](proc.returncode, False, cancelled=True)
                state.update(outcome=outcome, first_failure=failure)
                state["secondary"].update(more)
            state["evidence"] = evidence_refs(evidence / "gate")
    except BaseException as exc:  # a crash still leaves a terminal receipt when it can
        if proc is not None and proc.poll() is None:
            stop_group(proc)
        state.update(outcome="harness_failure", first_failure={"stage": "setup", "code": "unexpected_" + type(exc).__name__})
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        retention_reasons: List[str] = []
        unresolved_paths: List[str] = []
        subject_cleanup_failed = state["secondary"].get("cleanup") == "failed"
        if owner is not None and not owner.stop():
            state["secondary"]["cleanup"] = "failed"
            state["secondary"]["owned_processes"] = "unreaped"
            retention_reasons.append("owner_stop_failed")
        if subject_cleanup_failed:
            retention_reasons.append("subject_cleanup_failed")
        try:
            manifest = basetemp / ".owned.json"
            if scratch_allocated and (manifest.is_symlink() or manifest.exists()):
                retention_reasons.append("owner_manifest_unresolved")
                unresolved_paths.append(str(manifest))
            if scratch_allocated and target and target.get("kind") == "run_gate":
                tiers = ("contract", "unit", "smoke") if target.get("gate") == "merge" else (target.get("gate"),)
                for tier in tiers:
                    if tier in ("contract", "unit", "smoke", "soak"):
                        for directory in (tier, tier + "-advisory"):
                            tier_root = basetemp / directory
                            if tier_root.is_symlink() or tier_root.exists():
                                retention_reasons.append("tier_root_unresolved:" + directory)
                                unresolved_paths.append(str(tier_root))
        except OSError as exc:
            retention_reasons.append("scratch_observation_failed:" + type(exc).__name__)
        if retention_reasons:
            state["secondary"]["cleanup"] = "failed"
            state["secondary"]["retained_scratch"] = {
                "paths": [str(run_dir), str(tmp)], "reasons": retention_reasons,
                "unresolved_paths": unresolved_paths}
        elif scratch_allocated:
            # Delete owned HOME/basetemp/TMPDIR only after verified cleanup.
            # Evidence and the prepared cache stay in their existing locations.
            for d in (run_dir, tmp):
                try:
                    shutil.rmtree(d)
                except FileNotFoundError:
                    pass
                except OSError:
                    state["secondary"]["cleanup"] = "failed"
        if state["secondary"].get("cleanup") == "failed" and state["outcome"] == "pass":
            state["outcome"] = "cleanup_failure"
        if instruction_input is not None:
            try:
                if instruction_snapshot(instruction_input["root"]) != instruction_input:
                    raise ValueError("instruction snapshot identity changed")
                state["secondary"]["passed_environment"] = {ENV_NAME: instruction_input}
            except ValueError as exc:
                state.update(outcome="harness_failure", first_failure={"stage": "cleanup", "code": "instruction_input_drift"})
                state["secondary"]["instruction_input_error"] = str(exc)
        if not writer.terminal:
            try:
                writer.emit("terminal", outcome=state["outcome"], first_failure=state["first_failure"], secondary=state["secondary"],
                            evidence=state["evidence"], detail=state["extra"], stage=writer._state,
                            **({"warnings": warnings} if warnings else {}),
                            **({"effective_selection": resolved_selection} if resolved_selection is not None else {}))
            except ga.AttemptError as exc:
                print("[gate-env] could not write terminal receipt: %s" % exc, file=sys.stderr)
        try:
            ga.write_index(evidence)
            if args.attempt_manifest and not queuing:
                ga.register_in_manifest(args.attempt_manifest, {"attempt_id": attempt_id, "spec_id": identity["spec_id"], "series_id": identity["series_id"],
                                                                "evidence_root": str(evidence), "host": identity["host"]})
        except (OSError, ga.AttemptError) as exc:
            print("[gate-env] index/manifest not updated (events are authoritative): %s" % exc, file=sys.stderr)

    if state["outcome"] == "setup_failure":
        if queuing and routing.SETTING in os.environ:
            print(f"[gate-env] no local fallback. Use a clean checkout and verified seat: python3 scripts/gate_env.py "
                  f"queue --profile pentacle --target {args.target} --workspace WORKSPACE --spec SPEC "
                  "--expect-seconds SECONDS with the original selectors", file=sys.stderr)
        for f in state["extra"].get("failures", []):
            print("[gate-env] SETUP FAILURE %s: %s" % (f["code"], f["detail"]) + (" -> " + f["remediation"] if f["remediation"] else ""), file=sys.stderr)
    if missing_identity:
        print("[gate-env] note: missing %s; attempt recorded as unknown history and excluded from acceptance denominators" % ", ".join(missing_identity), file=sys.stderr)
    print("[gate-env] outcome=%s attempt=%s" % (state["outcome"], attempt_id), flush=True)
    if queue_command and state["outcome"] == "pass":
        try:
            os.chdir(checkout)
            os.execvp(queue_command[0], queue_command)
        except OSError as exc:
            print(f"[gate-env] cannot start agent-orch gate: {exc}", file=sys.stderr)
            return 127 if isinstance(exc, FileNotFoundError) else 126
    return EXIT.get(state["outcome"], 1)


def profile_root(service_dir: Path, checkout: Path) -> str:
    return str(service_dir.relative_to(checkout))


def build_command(config: Dict[str, Any], target: Dict[str, Any], venv: Optional[Path], checkout: Path, service_dir: Path, evidence: Path, basetemp: Path,
                  selection: List[str], timeout_s: int, env: Dict[str, str], *, shard_index: Optional[int] = None,
                  shard_count: Optional[int] = None, changed_tests: bool = False) -> Tuple[List[str], Dict[str, Any]]:
    gate_dir = evidence / "gate"
    gate_dir.mkdir(parents=True, exist_ok=True)
    kind = target["kind"]
    if kind == "run_gate":
        tiers = 3 if target["gate"] == "merge" else 1
        limits = target.get("tier_timeouts")
        tier_s = max(1, timeout_s // tiers)
        runner = service_dir / "tools" / "run_gate.py"
        command = [str(venv / "bin" / "python"), str(runner), target["gate"], "--evidence-dir", str(gate_dir),
                   "--basetemp", str(basetemp)]
        if "unit_workers" in target:
            command += ["--unit-workers", str(target["unit_workers"])]
        if not limits:
            command += ["--timeout-seconds", str(tier_s)]
        wall_s = timeout_s + config["reserve_s"]
        if "--deadline-seconds" in runner.read_text("utf-8"):  # runner owns the finite envelope when it supports one
            budget = config["deadline"]
            preflights = 1
            # The runner measures the envelope from its own start, so launch/git-status time eats a bare sum: keep a start margin.
            deadline_s = (sum(limits.values()) if limits else tier_s * tiers) + budget["preflight_s"] * preflights + budget["reserve_s"] + budget["slack_s"]
            if target["gate"] == "merge":
                deadline_s += sum(budget.get("merge_check_bounds_s", {}).values())
            command += ["--deadline-seconds", str(deadline_s), "--deadline-reserve-seconds", str(budget["reserve_s"])]
            wall_s = deadline_s + budget["slack_s"]
        if changed_tests:
            command += ["--changed-tests"]
        if shard_index is not None:
            command += ["--shard-index", str(shard_index), "--shard-count", str(shard_count)]
        out = gate_dir / ("v2-%s-evidence.json" % target["gate"])
        return command, {"cwd": checkout, "wall_s": wall_s, "classify": lambda rc, to, cancelled=False: classify_run_gate(out, rc, to, cancelled)}
    if kind == "pytest_files":
        junit = gate_dir / "pytest.junit.xml"
        if target.get("quarantine_suite"):
            command = [str(venv / "bin" / "python"), str(checkout / "scripts/quarantine_pytest.py"),
                       "--root", str(checkout), "--suite", target["quarantine_suite"], "--junit", str(junit),
                       "--basetemp", str(basetemp / "pytest"), "--manifest", str(gate_dir / "quarantine.json"),
                       *(["--strict-capabilities"] if target.get("strict_capabilities", True) else []),
                       "--", *selection]
            return command, {"cwd": checkout / target.get("select", {}).get("root", profile_root(service_dir, checkout)),
                             "classify": lambda rc, to, cancelled=False: classify_quarantine_pytest(junit, gate_dir / "quarantine.json.final", rc, to, cancelled)}
        command = [str(venv / "bin" / "python"), "-m", "pytest", *selection, "-q", "-rs",
                   *(["--strict-capabilities"] if target.get("strict_capabilities", True) else []),
                   "--junitxml=%s" % junit, "--basetemp", str(basetemp / "pytest")]
        return command, {"cwd": checkout / target.get("select", {}).get("root", profile_root(service_dir, checkout)), "classify": lambda rc, to: classify_pytest(junit, rc, to, False)}
    if kind == "web_gate":
        summary = gate_dir / "web-summary.json"
        command = [str(venv / "bin" / "python"), str(checkout / "scripts" / "gate_web.py"), str(summary)]
        return command, {"cwd": checkout, "classify": lambda rc, to: classify_web(summary, rc, to)}
    summary = gate_dir / "npm-test-summary.json"
    env["PENTACLE_TEST_SUMMARY_PATH"] = str(summary)
    command = ["node", "scripts/run-tests.js", *selection]
    return command, {"cwd": checkout, "classify": lambda rc, to: classify_npm(summary, rc, to, False)}


if __name__ == "__main__":
    raise SystemExit(main())
