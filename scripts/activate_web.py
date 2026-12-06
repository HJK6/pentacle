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


def live_identity(target):
    loaded, pid = job_status(target)
    if not loaded:
        raise ActivationError(f"LaunchAgent {target} is already absent. Recovery requires manual inspection.")
    if pid is None or (start := process_start(pid)) is None:
        raise ActivationError(f"Cannot verify the live process for LaunchAgent {target}")
    return pid, start


def wait_for_unload(target, pid, original_start, *, timeout=30):
    deadline = time.monotonic() + timeout
    label_state = "unknown"
    observed_start = original_start
    identity = f"PID {pid} started {original_start}"
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            loaded, observed_pid = job_status(target, timeout=remaining)
        except ActivationError as error:
            raise ActivationError(f"{error}. Expected {identity}. Last observed label {label_state}") from None
        label_state = f"loaded (PID {observed_pid})" if loaded else "absent"
        if loaded and observed_pid not in (None, pid):
            raise ActivationError(f"LaunchAgent {target} changed PID during unload. Expected {identity}. Label {label_state}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            observed_start = process_start(pid, timeout=remaining)
        except ActivationError as error:
            raise ActivationError(f"{error}. Expected {identity}. Last observed label {label_state}") from None
        if observed_start not in (None, original_start):
            raise ActivationError(
                f"LaunchAgent {target} changed process identity during unload. Expected {identity}. "
                f"Label {label_state}. PID {pid} now started {observed_start}"
            )
        if not loaded and observed_start is None and time.monotonic() < deadline:
            print(f"LaunchAgent {target} is absent and {identity} has exited", flush=True)
            return
        time.sleep(max(0, min(0.25, deadline - time.monotonic())))
    process_state = "exited" if observed_start is None else "still running"
    raise ActivationError(
        f"Timed out after {timeout:g}s waiting for {target} and {identity} to unload. "
        f"Last observed label {label_state}, process {process_state}"
    )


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


def unload_job(target, identity):
    pid, start = identity
    try:
        checked_launchctl("bootout", target)
    except ActivationError as error:
        raise ActivationError(f"{error}. Last observed label loaded, PID {pid} started {start}") from None
    wait_for_unload(target, pid, start)


def bootstrap_job(target, path, contents):
    if path.read_bytes() != contents:
        replace_plist(path, contents)
    checked_launchctl("bootstrap", target.rsplit("/", 1)[0], str(path))
    print(f"Bootstrapped LaunchAgent {target}", flush=True)


def redacted_argv(contents):
    arguments = plistlib.loads(contents).get("ProgramArguments")
    if not isinstance(arguments, list):
        return "<unavailable>"
    switches = {"--profile", "--port", "--bind", "--token-file", "--token-path",
                "--auth", "--allow-login", "--operator-login", "--origin", "--help", "-h"}
    # Executable and server paths identify the release. Profile paths, login
    # names, tokens and other operands stay out of the recovery diagnostic.
    return [*arguments[:2], *(arg if isinstance(arg, str) and arg in switches else "<redacted>"
                            for arg in arguments[2:])]


def switch_web(label, path, preimage, *, app=None):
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
    identity = live_identity(target)
    if path.read_bytes() != installed:
        raise ActivationError("The installed LaunchAgent changed during activation preflight")
    try:
        unload_job(target, identity)
    except (ActivationError, OSError) as error:
        # Keep the preimage on disk and leave an uncertain unload for manual recovery.
        if path.read_bytes() != prior:
            replace_plist(path, prior)
        raise ActivationError(
            f"{error}. Installed argv {redacted_argv(installed)!r}. Staged argv {redacted_argv(contents)!r}. "
            "Recovery requires manual inspection"
        ) from None

    try:
        bootstrap_job(target, path, contents)
    except (ActivationError, OSError) as error:
        if path.read_bytes() != prior:
            replace_plist(path, prior)
        if app is None:
            raise
        try:
            # Keep one in-process rollback when a failed bootstrap left a
            # registered process we can identify and fence. An absent or
            # unknown job requires manual inspection.
            unload_job(target, live_identity(target))
            bootstrap_job(target, path, prior)
        except (ActivationError, OSError) as recovery:
            message = f"{error}. Rollback could not bootstrap the preimage ({recovery})"
            if (
                isinstance(error, ActivationError)
                and isinstance(recovery, ActivationError)
                and str(recovery).startswith("Timed out after ")
            ):
                message += f". Installed argv {redacted_argv(contents)!r}. Staged argv {redacted_argv(prior)!r}"
            raise ActivationError(message) from None
        raise ActivationError(f"{error}. Rollback bootstrapped the preimage") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--plist", type=Path, required=True)
    parser.add_argument("--preimage", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--app", type=Path, help="activate this staged release")
    action.add_argument("--restore", action="store_true", help="reactivate the captured preimage")
    args = parser.parse_args()
    try:
        switch_web(args.label, args.plist, args.preimage, app=args.app)
    except (ActivationError, OSError, ValueError, plistlib.InvalidFileException) as error:
        parser.exit(1, f"Web activation failed: {error}\n")


if __name__ == "__main__":
    main()
