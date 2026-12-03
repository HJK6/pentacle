"""Fail-closed readback of the Antigravity CLI's active personal identity.

The diagnostic format is qualified for agy 1.5.23. Raw diagnostics remain in
the subprocess pipe and are never returned to a caller or written to logs.
"""
from __future__ import annotations

import re
import subprocess
import sys


def identity_status(executable: str, expected: str) -> str:
    if not expected or not executable:
        return "unavailable"
    try:
        version = subprocess.run([executable, "--version"], capture_output=True,
                                 text=True, timeout=15, check=True)
        if version.stdout.strip() != "1.5.23":
            return "unavailable"
        result = subprocess.run([executable, "--log-file", "/dev/stderr", "models"],
                                capture_output=True, text=True, timeout=30, check=True)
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
    status = identity_status(sys.argv[1], sys.argv[2]) if len(sys.argv) == 3 else "unavailable"
    if status != "match":
        print("Antigravity identity " + status, file=sys.stderr)
    sys.exit(0 if status == "match" else 1)
