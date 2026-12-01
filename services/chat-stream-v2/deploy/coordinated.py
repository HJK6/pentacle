"""Private JSON and digest helpers shared by releases and smoke tooling."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat


class Invalid(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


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
