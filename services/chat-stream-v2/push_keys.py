"""push_keys.py — load an event-push key in this process from where it is stored.

A key is named by a reference, never carried as a value: `ssm:<parameter name>`
(an AWS SSM SecureString, optionally `name:version`) or `file:<absolute path>`
(a regular file owned by this user, mode 0600, in a folder of mode 0700; `~/`
expands to this user's home). Exactly one reference per key and no fallback.
Satellites and the kv reference row accept SSM references only when pinned to a
version (`is_pinned`), so a later stage never changes what a restart loads.

The value is returned to the caller only. It never goes into the environment,
an argument, a log line or an error: every error here is `PushKeyError` with a
fixed message naming the key's role, not the reference text (a value pasted
where a reference belongs must not be echoed back).

`LITERAL_ENV` are the retired variables that once carried values. A process
that finds one of them set refuses to use any key until it is removed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

LITERAL_ENV = ("PENTACLE_EVENT_PUSH_SECRET", "PENTACLE_EVENT_PUSH_HOST_SECRET")
_SSM_NAME = re.compile(r"/[A-Za-z0-9_.\-/]+(?::[1-9][0-9]*)?")
_MAX_FILE_BYTES = 4096


class PushKeyError(Exception):
    """A key could not be loaded. The message is fixed and holds no reference or value."""


def literal_env_names(environ: Any = None) -> list[str]:
    """Names of the retired value variables present in an environment."""
    env = os.environ if environ is None else environ
    return [name for name in LITERAL_ENV if name in env]


def is_reference(ref: Any) -> bool:
    if not isinstance(ref, str):
        return False
    if ref.startswith("ssm:"):
        return _SSM_NAME.fullmatch(ref[4:]) is not None
    if ref.startswith("file:"):
        return os.path.isabs(os.path.expanduser(ref[5:]))
    return False


def is_pinned(ref: Any) -> bool:
    """A reference that always names the same value: a file, or an SSM name with `:<version>`."""
    return is_reference(ref) and (ref.startswith("file:") or ":" in ref[4:])


def refs_digest(row: Any) -> str:
    """A short digest of the reference row (names only), to match the daemon's key-state line."""
    return hashlib.sha256(row.encode("utf-8")).hexdigest()[:16] if isinstance(row, str) and row else "none"


def parse_refs_row(row: Any) -> dict[str, Any] | None:
    """The kv reference row `{"secret": ref, "host_secret": {host: ref}}`, every ref pinned
    and each key stored on its own; else None."""
    try:
        refs = json.loads(row) if row else None
    except (TypeError, ValueError):
        return None
    if not isinstance(refs, dict) or set(refs) != {"secret", "host_secret"}:
        return None
    hosts = refs["host_secret"]
    if (not is_pinned(refs["secret"]) or not isinstance(hosts, dict)
            or not all(isinstance(h, str) and h and is_pinned(r) for h, r in hosts.items())
            or len({refs["secret"], *hosts.values()}) != 1 + len(hosts)):
        return None
    return refs


def load(ref: Any, *, role: str, ssm: Any = None) -> str:
    """The key `ref` names. `ssm` is an `SsmSecretStore` (a fake in tests)."""
    if not is_reference(ref):
        raise PushKeyError(f"{role}: the reference is not ssm:<parameter name> or file:<absolute path>")
    if ref.startswith("ssm:"):
        return _load_ssm(ref[4:], role=role, ssm=ssm)
    return _load_file(Path(os.path.expanduser(ref[5:])), role=role)


def _load_ssm(name: str, *, role: str, ssm: Any) -> str:
    services = str(Path(__file__).resolve().parents[1])
    if services not in sys.path:
        sys.path.insert(0, services)
    from _shared.secret_entry_store import SecretStoreError, SsmSecretStore

    failed = False
    value = ""
    try:
        value = (ssm or SsmSecretStore()).read_parameter(name)
    except SecretStoreError:
        failed = True
    if failed:
        # Raised outside the handler so no chained cause travels with it.
        raise PushKeyError(f"{role}: the SSM parameter could not be read")
    return value.strip()


def _load_file(path: Path, *, role: str) -> str:
    refused = PushKeyError(
        f"{role}: the key file must be a regular file owned by this user, mode 0600, in a folder of mode 0700")
    uid = os.geteuid()
    try:
        folder = path.parent.lstat()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        raise refused from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISDIR(folder.st_mode) or folder.st_uid != uid or folder.st_mode & 0o077
                or not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o177
                or info.st_size > _MAX_FILE_BYTES):
            raise refused
        data = os.read(fd, _MAX_FILE_BYTES + 1)
    except OSError:
        raise refused from None
    finally:
        os.close(fd)
    try:
        value = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise refused from None
    if not value or "\n" in value:
        raise refused
    return value
