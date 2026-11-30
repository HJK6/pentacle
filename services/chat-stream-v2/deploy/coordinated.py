"""Private-file, JSON and receipt helpers shared by the release tooling.

The sealed-receipt helpers stay because existing receipts are still verified.
This module never imports code from the daemon checkout it switches.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid


RECEIPT_SCHEMA = "pentacle.coordinated-deploy.receipt.v2"


class Invalid(RuntimeError):
    pass


class HelperProofFailure(Invalid):
    """A refused helper child, with safe diagnostic text only."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def strict_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise Invalid("duplicate JSON key")
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=unique)


def absolute(value):
    if not isinstance(value, str) or not value or "\0" in value:
        raise Invalid("invalid absolute path")
    path = Path(value)
    if not path.is_absolute() or path != path.resolve():
        raise Invalid("path must be absolute and have no symlink components")
    return path


def private_file(path):
    path = absolute(str(path))
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise Invalid("private input must be an owner-only regular file")
    return path


def read_json(path):
    try:
        value = strict_json(private_file(path).read_bytes())
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (OSError, ValueError, TypeError) as exc:
        raise Invalid("missing or invalid private JSON input") from exc


def atomic_bytes(path, data, *, mode=0o600):
    path = Path(path)
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_json(path, value):
    atomic_bytes(path, canonical(value) + b"\n")


def host_scope(machines_file, excluded):
    payload = strict_json(Path(machines_file).read_bytes())
    rows = payload.get("machines") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        raise Invalid("installed machine catalog is empty")
    hosts, local, optional = [], [], []
    for row in rows:
        if not isinstance(row, dict) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", str(row.get("name", ""))):
            raise Invalid("invalid installed host")
        name = row["name"]
        if name in hosts or type(row.get("smoke_optional", False)) is not bool:
            raise Invalid("duplicate host or invalid optional marker")
        hosts.append(name)
        if row.get("ssh_target") is None:
            local.append(name)
        elif not isinstance(row["ssh_target"], str) or not row["ssh_target"].strip() or row["ssh_target"].startswith("-"):
            raise Invalid("invalid installed transport")
        if row.get("smoke_optional") is True:
            optional.append(name)
    if not local:
        raise Invalid("installed local host is missing")
    if not isinstance(excluded, list):
        raise Invalid("excluded_hosts must be a list")
    names = []
    for row in excluded:
        if not isinstance(row, dict) or set(row) != {"host", "reason", "authority"}:
            raise Invalid("exclusion requires host, reason and authority")
        name = row["host"]
        if name in names or name not in optional or name in local:
            raise Invalid("only unique configured optional remote hosts may be excluded")
        if any(not isinstance(row[key], str) or not row[key].strip() or len(row[key]) > 1024 for key in ("reason", "authority")):
            raise Invalid("exclusion requires reason and authority")
        names.append(name)
    return {"hosts": hosts, "local_hosts": local, "optional_hosts": optional,
            "required_hosts": [h for h in hosts if h in local or h not in optional],
            "included_hosts": [h for h in hosts if h not in names],
            "excluded_hosts": copy.deepcopy(excluded), "machines": rows}


def smoke_account_map(entries, scope):
    from tools.spawn_fleet_smoke import account_map
    if not isinstance(entries, list) or any(not isinstance(v, str) for v in entries):
        raise Invalid('smoke_accounts must be an array of account declarations')
    cells = tuple((h, p, m) for h in scope['included_hosts']
                  for p in ('claude', 'codex') for m in ('prompted', 'promptless'))
    try:
        return account_map(entries, cells)
    except ValueError as exc:
        raise Invalid('invalid smoke_accounts: ' + str(exc)) from exc


def seal_receipt(receipt):
    receipt = copy.deepcopy(receipt)
    receipt["receipt_sha256"] = digest(receipt)
    return receipt


def load_receipt(path):
    receipt = read_json(path)
    sealed = dict(receipt)
    expected = sealed.pop("receipt_sha256", None)
    if receipt.get("schema") != RECEIPT_SCHEMA or expected != digest(sealed):
        raise Invalid("invalid sealed coordinated receipt")
    return receipt
