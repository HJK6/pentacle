"""Bound launchd stops and preserve exact LaunchAgent configuration on put-back."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile
from time import monotonic, sleep

STOP_SECONDS = 15
POLL_SECONDS = 0.25


class RestartError(RuntimeError):
    pass


def job(label, timeout=2, run=None):
    result = (run or subprocess.run)(("launchctl", "print", label), capture_output=True, text=True, timeout=timeout)
    if result.returncode == 0:
        return result.stdout
    unit = label.rsplit("/", 1)[-1]
    if result.returncode == 113 and f'Could not find service "{unit}" ' in result.stderr:
        return None
    raise RestartError(f"indeterminate launchd status for {label} (exit {result.returncode})")


def job_pid(text):
    if text is None:
        return None
    matches = re.findall(r"^[ \t]*pid = ([1-9][0-9]*)[ \t]*$", text, re.M)
    if len(matches) > 1:
        raise RestartError("ambiguous launchd PID")
    return int(matches[0]) if matches else None


def process_alive(pid, timeout, run=None):
    result = (run or subprocess.run)(("ps", "-p", str(pid)), capture_output=True, timeout=timeout)
    if result.returncode not in (0, 1) or result.stderr:
        raise RestartError(f"indeterminate process status for PID {pid}")
    return result.returncode == 0


def stop(label, expected_pid=None, *, run=None):
    """Stop one owned job, then require both its label and known PID to exit.

    `run` stands in for `subprocess.run` when a caller supplies its own command runner."""
    state = job(label, run=run)
    current = job_pid(state)
    if expected_pid is not None and current not in (expected_pid, None):
        raise RestartError(f"{label} PID changed before stop")
    pid = expected_pid or current
    if state is not None:
        (run or subprocess.run)(("launchctl", "bootout", label), capture_output=True, timeout=45)
    deadline = monotonic() + STOP_SECONDS
    while (remaining := deadline - monotonic()) > 0:
        state = job(label, min(2, remaining), run)
        remaining = deadline - monotonic()
        if state is None and remaining > 0 and (pid is None or not process_alive(pid, min(2, remaining), run)):
            return
        sleep(min(POLL_SECONDS, max(0, deadline - monotonic())))
    if pid is not None and state is None:
        # A rerun cannot see this process: the job that named it is gone.
        raise RestartError(f"PID {pid} still running after bootout; end it before running this again")
    raise RestartError(f"{label} still loaded after bootout")


def replace_bytes(path, data, mode):
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def read_plist(path):
    if not path.is_absolute() or not stat.S_ISREG(path.lstat().st_mode):
        raise RestartError("LaunchAgent must be an absolute regular file")
    return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)


def plist_parts(data):
    config = plistlib.loads(data)
    if not isinstance(config, dict):
        raise RestartError("LaunchAgent is not a plist dictionary")
    env = config.pop("EnvironmentVariables", {})
    if not isinstance(env, dict) or any(not isinstance(value, str) for value in env.values()):
        raise RestartError("LaunchAgent EnvironmentVariables must contain strings")
    return config, env


def check_loaded(label, pid, expected):
    text = job(label)
    if text is None or job_pid(text) != pid:
        raise RestartError("LaunchAgent PID changed during mode readback")
    job_env = re.search(r"^[ \t]*environment = \{\n(.*?)^[ \t]*\}", text, re.M | re.S)
    env = job_env[1] if job_env else ""
    for key, value in expected.items():
        actual = re.findall(rf"^[ \t]*{re.escape(key)} => ([^\n]*)$", env, re.M)
        if actual != ([] if value is None else [value]):
            raise RestartError(f"loaded LaunchAgent value for {key} differs from the captured plist")


def capture(label, pid, plist, candidate, directory, *, check_only=False):
    prior_bytes, mode = read_plist(plist)
    candidate_bytes, _ = read_plist(candidate)
    prior_config, prior_env = plist_parts(prior_bytes)
    candidate_config, candidate_env = plist_parts(candidate_bytes)
    if prior_config != candidate_config or prior_config.get("Label") != label.rsplit("/", 1)[-1]:
        raise RestartError("candidate must keep the LaunchAgent label and change only EnvironmentVariables")
    keys = sorted(key for key in prior_env.keys() | candidate_env.keys() if prior_env.get(key) != candidate_env.get(key))
    if not keys:
        raise RestartError("candidate LaunchAgent has no changed environment values")
    check_loaded(label, pid, {key: prior_env.get(key) for key in keys})
    if not check_only:
        directory.mkdir(mode=0o700)
        (directory / "prior.plist").write_bytes(prior_bytes)
        (directory / "candidate.plist").write_bytes(candidate_bytes)
        (directory / "config.json").write_text(json.dumps({
            "label": label, "mode": mode, "keys": keys,
            "prior": sha256(prior_bytes).hexdigest(), "candidate": sha256(candidate_bytes).hexdigest(),
        }) + "\n")


def captured(directory, side, state):
    data = (directory / f"{side}.plist").read_bytes()
    if sha256(data).hexdigest() != state[side]:
        raise RestartError(f"captured {side} LaunchAgent differs from its digest")
    return data


def install(plist, directory, side):
    state = json.loads((directory / "config.json").read_bytes())
    expected = captured(directory, side, state)
    current, mode = read_plist(plist)
    if sha256(current).hexdigest() not in (state["prior"], state["candidate"]) or mode != state["mode"]:
        raise RestartError("installed LaunchAgent has drifted from the captured release")
    if job(state["label"]) is not None:
        raise RestartError("LaunchAgent still loaded at configuration write")
    if current != expected:
        replace_bytes(plist, expected, state["mode"])


def verify(plist, directory, side, pid):
    state = json.loads((directory / "config.json").read_bytes())
    expected = captured(directory, side, state)
    actual, mode = read_plist(plist)
    if actual != expected or mode != state["mode"]:
        raise RestartError("installed LaunchAgent differs from captured bytes or permissions")
    _, env = plist_parts(actual)
    check_loaded(state["label"], pid, {key: env.get(key) for key in state["keys"]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    stopping = commands.add_parser("stop")
    stopping.add_argument("label")
    stopping.add_argument("pid", type=int, nargs="?")
    capturing = commands.add_parser("capture")
    capturing.add_argument("label")
    capturing.add_argument("pid", type=int)
    capturing.add_argument("plist", type=Path)
    capturing.add_argument("candidate", type=Path)
    capturing.add_argument("directory", type=Path)
    capturing.add_argument("--check-only", action="store_true")
    for name in ("install", "verify"):
        operation = commands.add_parser(name)
        operation.add_argument("plist", type=Path)
        operation.add_argument("directory", type=Path)
        operation.add_argument("side", choices=("candidate", "prior"))
        if name == "verify":
            operation.add_argument("pid", type=int)
    args = vars(parser.parse_args())
    command = args.pop("command")
    try:
        if command == "stop":
            stop(args["label"], args["pid"])
        else:
            {"capture": capture, "install": install, "verify": verify}[command](**args)
    except (OSError, RestartError, ValueError, plistlib.InvalidFileException, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, RestartError):
            raise SystemExit(f"STOP: {exc}") from None
        raise SystemExit(f"STOP: launchd recovery could not complete ({type(exc).__name__})") from None


if __name__ == "__main__":
    main()
