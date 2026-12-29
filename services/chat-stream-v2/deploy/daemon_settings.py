"""List daemon environment names and whether each has a nonempty value."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sys

from install_daemon_service import LABEL
from release_launchd import plist_parts

NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can quote the entire argument, including an accidental assignment.
        self.exit(2, "Usage: daemon_settings.py [--file PATH] [NAME ...]\n")


def default_file():
    if sys.platform == "darwin":
        label = os.environ.get("PENTACLE_RELEASE_LAUNCHD_LABEL") or LABEL
        return Path.home() / "Library/LaunchAgents" / f"{label}.plist"
    return Path.home() / ".config/pentacle/daemon.env"


def env_presence(data):
    """The service documents one KEY=VALUE per line. Reject continuations as a unit."""
    result = {}
    for raw in data.decode("utf-8").split("\n"):
        line = raw.removesuffix("\r").strip(" \t")
        if not line or line.startswith(("#", ";")):
            continue
        name, separator, value = line.partition("=")
        value = value.strip(" \t")
        if not separator or value.endswith("\\") or "\x00" in line:
            raise ValueError
        if value.startswith(("'", '"')):
            pattern = r"'[^']*'" if value[0] == "'" else r'"(?:[^"\\]|\\.)*"'
            if not re.fullmatch(pattern, value):
                raise ValueError
            value = value[1:-1]
        result[name.strip(" \t")] = bool(value)
    return result


def read_settings(path):
    if not path.is_file():
        raise ValueError
    if path.suffix == ".plist":
        _, env = plist_parts(path.read_bytes())
        return {name: bool(value) for name, value in env.items()}
    if path.suffix == ".env":
        return env_presence(path.read_bytes())
    raise ValueError


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--file", type=Path, help="LaunchAgent .plist or daemon .env file")
    parser.add_argument("names", metavar="NAME", nargs="*", help="check only these names")
    args = parser.parse_args()
    try:
        settings = read_settings(args.file or default_file())
        if not all(NAME.fullmatch(name) for name in (*settings, *args.names)):
            raise ValueError
    except Exception:
        # Even parser exceptions and OS errors can contain values, lines or file names.
        sys.exit("Cannot read daemon settings. Check the file and format.")
    for name in sorted(set(args.names or settings)):
        print(name, "set" if settings.get(name) else "not set", sep="\t")


if __name__ == "__main__":
    main()
