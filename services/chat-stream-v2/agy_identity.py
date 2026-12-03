"""Fail-closed readback of the Antigravity CLI's active personal identity.

The diagnostic format is qualified for agy 1.5.23. Raw diagnostics remain in
the subprocess pipe and are never returned to a caller or written to logs.
"""
from __future__ import annotations

import re
import os
import subprocess
import sys


def identity_status(executable: str, expected: str, home: str, uid: str, env: dict[str, str]) -> str:
    if (not expected or not executable or not os.path.isabs(home) or not uid.isdecimal()
            or os.getuid() != int(uid) or os.path.realpath(env.get("HOME", "")) != os.path.realpath(home)):
        return "unavailable"
    try:
        version = subprocess.run([executable, "--version"], capture_output=True,
                                 text=True, timeout=15, check=True, env=env)
        if version.stdout.strip() != "1.5.23":
            return "unavailable"
        result = subprocess.run([executable, "--log-file", "/dev/stderr", "models"],
                                capture_output=True, text=True, timeout=30, check=True, env=env)
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    text = result.stderr + "\n" + result.stdout
    metadata = re.findall(r"applyAuthResult: email=([^,\s]+), authMethod=([^,\s]+),", text)
    success = re.findall(r"OAuth: authenticated successfully as ([^\s]+)", text)
    if len(metadata) != 1 or len(success) != 1:
        return "unavailable"
    if metadata[0] != (expected, "consumer") or success[0] != expected:
        return "mismatch"
    return "match"


if __name__ == "__main__":
    allowed = ("HOME", "USER", "LOGNAME", "PATH", "SHELL", "TERM", "LANG", "LC_ALL",
               "TMPDIR", "TZ", "PENTACLE_HOST_ID", "AGENT_ORCH_HOST_ID", "PENTACLE_STREAM_ID",
               "AGENT_ORCH_STREAM_ID", "AGENT_ORCH_STREAM_TOKEN_FILE")
    clean_env = {key: os.environ[key] for key in allowed if key in os.environ}
    status = identity_status(*sys.argv[1:5], clean_env) if len(sys.argv) == 6 else "unavailable"
    if status != "match":
        print("Antigravity identity " + status, file=sys.stderr)
        sys.exit(1)
    executable, model = sys.argv[1], sys.argv[5]
    if model not in {"gemini-4-hydrogen-low", "gemini-4-neon-low"}:
        sys.exit(1)
    os.execve(executable, [executable, "--model", model, "--effort", "low"], clean_env)
