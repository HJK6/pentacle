"""`agent-orch secret run` and `secret list`: use an entered secret without seeing it.

`run` reads the card's fields from the store directly and puts the ones named by `--env` in the
command's environment, and nowhere else: not its arguments, not this process's environment. The
command gets no terminal. Its output is passed through with every value, and its base64 and
URL-encoded forms (and for two fields the base64 of `first:second`), replaced by `[secret]`,
also when split across two reads. That catches accidents only: a command can still transform a
value and print it. There is no verb that prints a value.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import urllib.parse
from typing import Any, BinaryIO, Mapping, Sequence, TextIO

import _shared  # noqa: F401 - puts the shared package on the path as in a release
from _shared.question_card import valid_secret_name
from _shared.secret_entry_store import SecretStoreError, SecretStoreUnavailable, SsmSecretStore

MARK = b"[secret]"
SHORT_VALUE = 8
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def default_store() -> Any:
    return SsmSecretStore()


def redaction_forms(values: Sequence[str]) -> list[bytes]:
    """Every byte string to hide: each value, its base64 and URL-encoded forms, and for two fields the
    base64 of `first:second` in both orders."""
    forms: set[bytes] = set()

    def add(text: str) -> None:
        raw = text.encode("utf-8")
        encoded = base64.b64encode(raw)
        forms.update({raw, encoded, encoded.rstrip(b"="), base64.urlsafe_b64encode(raw),
                      urllib.parse.quote(text, safe="").encode(), urllib.parse.quote_plus(text).encode(),
                      json.dumps(text)[1:-1].encode()})

    for value in values:
        add(value)
    if len(values) == 2:
        for first, second in itertools.permutations(values):
            add(f"{first}:{second}")
    forms.discard(b"")
    return sorted(forms, key=len, reverse=True)


class Redactor:
    """Replaces every form with `[secret]` in a stream of chunks, holding back the tail that could start one."""

    def __init__(self, forms: Sequence[bytes]) -> None:
        forms = [form for form in forms if form]
        self._regex = re.compile(b"|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True))) \
            if forms else None
        self._hold = max((len(form) for form in forms), default=1) - 1
        self._buffer = b""

    def feed(self, chunk: bytes) -> bytes:
        if self._regex is None:
            return chunk
        data = self._buffer + chunk
        cut = max(0, len(data) - self._hold)
        out: list[bytes] = []
        position = 0
        for match in self._regex.finditer(data):
            if match.start() >= cut:
                break
            out += [data[position:match.start()], MARK]
            position = match.end()
        release = max(cut, position)
        out.append(data[position:release])
        self._buffer = data[release:]
        return b"".join(out)

    def flush(self) -> bytes:
        data, self._buffer = self._buffer, b""
        return self._regex.sub(MARK, data) if self._regex is not None else data


def _pump(fd: int, redactor: Redactor, sink: BinaryIO) -> None:
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            chunk = b""
        if not chunk:
            break
        sink.write(redactor.feed(chunk))
        sink.flush()
    sink.write(redactor.flush())
    sink.flush()


def run_secret(name: str, env: Mapping[str, str], argv: Sequence[str], *, store: Any,
               out: BinaryIO, err: BinaryIO, warn: TextIO) -> int:
    """Run ``argv`` with each ``VAR=field`` of ``env`` taken from the named secret; return its exit status."""
    if not valid_secret_name(name):
        warn.write("agent-orch secret run: not a secret name: one to four parts joined by /, "
                   "each of lower-case letters, digits and dashes\n")
        return 2
    bad = [var for var in env if not _ENV_NAME.fullmatch(var)]
    if bad or not env or not argv:
        warn.write("agent-orch secret run: give --env VAR=field with a valid variable name and a command after --\n")
        return 2
    try:
        fields = store.get_fields(name)
    except SecretStoreUnavailable as exc:
        # Fixed, value-free message: name the missing dependency instead of "could not be read".
        warn.write(f"agent-orch secret run: {exc}\n")
        return 1
    except SecretStoreError:
        warn.write("agent-orch secret run: the secret store could not be read\n")
        return 1
    except Exception:  # noqa: BLE001 - the library's text may quote a value
        warn.write("agent-orch secret run: the secret store could not be read\n")
        return 1
    if not fields:
        warn.write(f"agent-orch secret run: no secret named {name} is saved\n")
        return 2
    missing = [field for field in env.values() if field not in fields]
    if missing:
        warn.write(f"agent-orch secret run: {name} has no field {missing[0]}; "
                   f"it has {', '.join(sorted(fields))}\n")
        return 2
    if any(len(fields[field]) < SHORT_VALUE for field in set(env.values())):
        warn.write(f"agent-orch secret run: a value of {name} is under {SHORT_VALUE} characters; "
                   "a value this short cannot be hidden reliably in output\n")
    child_env = {**os.environ, **{var: fields[field] for var, field in env.items()}}
    forms = redaction_forms(list(fields.values()))
    try:
        # No terminal: stdin is empty and the child has its own session, so it has no controlling tty.
        child = subprocess.Popen(list(argv), env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, start_new_session=True)
    except OSError:
        warn.write(f"agent-orch secret run: cannot run {argv[0]}\n")
        return 127
    finally:
        child_env.clear()
        fields.clear()
    threads = [threading.Thread(target=_pump, args=(child.stdout.fileno(), Redactor(forms), out), daemon=True),
               threading.Thread(target=_pump, args=(child.stderr.fileno(), Redactor(forms), err), daemon=True)]
    for thread in threads:
        thread.start()
    try:
        status = child.wait()
    except KeyboardInterrupt:
        child.send_signal(signal.SIGTERM)
        status = child.wait()
    for thread in threads:
        thread.join()
    child.stdout.close()
    child.stderr.close()
    return 128 - status if status < 0 else status


def parse_env(pairs: Sequence[str]) -> dict[str, str] | None:
    env: dict[str, str] = {}
    for pair in pairs or []:
        var, sep, field = pair.partition("=")
        if not sep or not var or not field:
            return None
        env[var] = field
    return env


def split_run_arguments(args: Any) -> tuple[list[str], list[str]]:
    """`--env` pairs and the command. The parser hands everything after the name to the command, so any
    `--env VAR=field` before the `--` is taken out of it here, as if it had been parsed."""
    pairs = list(getattr(args, "env", None) or [])
    rest = list(getattr(args, "command", None) or [])
    while rest and rest[0] == "--env" and len(rest) > 1:
        pairs.append(rest[1])
        rest = rest[2:]
    if rest and rest[0] == "--":
        rest = rest[1:]
    return pairs, rest


def run_command(args: Any) -> int:
    pairs, command = split_run_arguments(args)
    env = parse_env(pairs)
    if env is None:
        print("agent-orch secret run: --env wants VAR=field", file=sys.stderr)
        return 2
    return run_secret(args.name, env, command, store=default_store(), out=sys.stdout.buffer,
                      err=sys.stderr.buffer, warn=sys.stderr)


def list_command(args: Any) -> int:
    try:
        entries = default_store().list_entries()
    except SecretStoreUnavailable as exc:
        print(f"agent-orch secret list: {exc}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001
        print("agent-orch secret list: the secret store could not be read", file=sys.stderr)
        return 1
    if not entries:
        print("No entered secrets.")
        return 0
    width = max(len(entry["name"]) for entry in entries)
    for entry in entries:
        print(f"{entry['name']:<{width}}  {','.join(entry['fields']):<24}  {entry['saved_at']}")
    return 0
