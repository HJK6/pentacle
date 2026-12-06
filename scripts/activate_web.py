#!/usr/bin/env python3
"""Switch an owner-staged Pentacle Web release in a macOS LaunchAgent."""
import argparse
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import time


class ActivationError(Exception):
    """The LaunchAgent could not be switched safely."""


def launchctl(*args, timeout=10):
    try:
        return subprocess.run(
            ["/bin/launchctl", *args], capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise ActivationError(f"launchctl {args[0]} timed out") from None


def job_status(target, *, timeout=10):
    result = launchctl("print", target, timeout=timeout)
    if result.returncode == 0:
        pid = re.search(r"^\s*pid\s*=\s*([1-9][0-9]*)\s*$", result.stdout, re.MULTILINE)
        return True, int(pid[1]) if pid else None
    detail = (result.stdout + result.stderr).strip()
    if result.returncode == 113 and "Could not find service" in detail:
        return False, None
    raise ActivationError(f"Cannot determine launchd state for {target}: {detail or result.returncode}")


def process_start(pid, *, timeout=10):
    try:
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ActivationError(f"Timed out inspecting PID {pid}") from None
    start = result.stdout.strip()
    if result.returncode == 0 and start:
        return start
    if result.returncode == 1 and not start and not result.stderr.strip():
        return None
    raise ActivationError(f"Cannot determine process start time for PID {pid}")


def wait_for_unload(target, processes, *, timeout=30):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        loaded, _ = job_status(target, timeout=remaining)
        if not loaded:
            for pid, original_start in processes.items():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or process_start(pid, timeout=remaining) == original_start:
                    break
            else:
                if time.monotonic() < deadline:
                    print(f"LaunchAgent {target} is absent and its original processes have exited", flush=True)
                    return
        time.sleep(max(0, min(0.25, deadline - time.monotonic())))
    raise ActivationError(f"Timed out after {timeout:g}s waiting for {target} and its original processes to unload")


def checked_launchctl(*args):
    result = launchctl(*args)
    if result.returncode != 0:
        detail = (result.stdout + result.stderr).strip()
        raise ActivationError(f"launchctl {args[0]} failed ({result.returncode}): {detail}")


def candidate_plist(descriptor, app):
    arguments = descriptor.get("ProgramArguments")
    previous = descriptor.get("WorkingDirectory")
    if (
        not isinstance(arguments, list) or len(arguments) < 2
        or not all(isinstance(value, str) for value in arguments)
        or not isinstance(previous, str)
        or not Path(arguments[0]).is_absolute()
        or descriptor.get("Program", arguments[0]) != arguments[0]
        or Path(arguments[1]) != Path(previous) / "server"
    ):
        raise ActivationError("Expected a web LaunchAgent with the Node and server paths in the first two arguments")
    if any(argument in ("--help", "-h") for argument in arguments[2:]):
        raise ActivationError("Web LaunchAgent arguments cannot request help")
    arguments[1] = str(app / "server")
    descriptor["WorkingDirectory"] = str(app)
    replacement = plistlib.dumps(descriptor, sort_keys=False)
    staged = plistlib.loads(replacement)
    environment = {**os.environ, **staged.get("EnvironmentVariables", {})}
    try:
        result = subprocess.run(
            [*staged["ProgramArguments"], "--help"], cwd=staged["WorkingDirectory"],
            env=environment, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ActivationError("Could not run the candidate web server argument parser") from None
    if result.returncode != 0 or not result.stdout.startswith("usage: node server"):
        raise ActivationError("Candidate web LaunchAgent arguments failed the server parser")
    print("Candidate web LaunchAgent arguments parsed", flush=True)
    return replacement


def replace_plist(path, contents):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".web-plist-", delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(contents)
            stream.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def reload_job(target, path, contents, loaded, processes):
    if loaded:
        checked_launchctl("bootout", target)
    wait_for_unload(target, processes)
    if path.read_bytes() != contents:
        replace_plist(path, contents)
    checked_launchctl("bootstrap", target.rsplit("/", 1)[0], str(path))
    print(f"Bootstrapped LaunchAgent {target}", flush=True)


def switch_web(label, path, preimage, *, app=None, previous_process=None):
    path = path.absolute()
    if path.resolve() == preimage.resolve():
        raise ActivationError("The LaunchAgent preimage must be a separate file")
    prior = preimage.read_bytes()
    original = plistlib.loads(prior)
    installed = path.read_bytes()
    current = plistlib.loads(installed)
    if any(not isinstance(value, dict) or value.get("Label") != label for value in (original, current)):
        raise ActivationError("The LaunchAgent label must match the installed plist and the preimage")
    if app is not None and installed != prior:
        raise ActivationError("The installed LaunchAgent changed since its preimage was taken")
    contents = prior if app is None else candidate_plist(original, app.resolve(strict=True))

    target = f"gui/{os.getuid()}/{label}"
    loaded, pid = job_status(target)
    if not loaded and previous_process is None:
        raise ActivationError(
            "LaunchAgent is already absent. Supply the previous process identity captured before bootout "
            "with --previous-process PID LSTART"
        )
    processes = {}
    if previous_process is not None:
        previous_pid, previous_start = previous_process
        processes[previous_pid] = previous_start
    if pid is not None and (start := process_start(pid)) is not None:
        processes[pid] = start
    if path.read_bytes() != installed:
        raise ActivationError("The installed LaunchAgent changed during activation preflight")
    try:
        reload_job(target, path, contents, loaded, processes)
    except (ActivationError, OSError) as error:
        # Restore the descriptor even if the manager is unhealthy. Bootstrap
        # the preimage only once and only after fenced recovery.
        if app is None:
            if path.read_bytes() != prior:
                replace_plist(path, prior)
            raise
        try:
            if path.read_bytes() != prior:
                replace_plist(path, prior)
            loaded, pid = job_status(target)
            if pid is not None and (start := process_start(pid)) is not None:
                processes[pid] = start
            reload_job(target, path, prior, loaded, processes)
        except (ActivationError, OSError) as recovery:
            raise ActivationError(f"{error}. Rollback could not bootstrap the preimage ({recovery})") from None
        raise ActivationError(f"{error}. Rollback bootstrapped the preimage") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--plist", type=Path, required=True)
    parser.add_argument("--preimage", type=Path, required=True)
    parser.add_argument(
        "--previous-process", nargs=2, metavar=("PID", "LSTART"),
        help="process identity captured before bootout, required when retrying an absent label",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--app", type=Path, help="activate this staged release")
    action.add_argument("--restore", action="store_true", help="reactivate the captured preimage")
    args = parser.parse_args()
    try:
        previous_process = None
        if args.previous_process:
            pid_text, start = args.previous_process
            if not pid_text.isascii() or not pid_text.isdecimal() or int(pid_text) <= 0 or not start.strip():
                raise ActivationError("--previous-process requires a positive PID and a nonempty start time")
            previous_process = int(pid_text), start.strip()
        switch_web(args.label, args.plist, args.preimage, app=args.app, previous_process=previous_process)
    except (ActivationError, OSError, ValueError, plistlib.InvalidFileException) as error:
        parser.exit(1, f"Web activation failed: {error}\n")


if __name__ == "__main__":
    main()
