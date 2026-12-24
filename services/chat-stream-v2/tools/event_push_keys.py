#!/usr/bin/env python3
"""Stage, check and switch the event-push key references. Never prints a value.

The refs file holds names only, the same JSON as kv `event_push.key_refs`:
`{"secret": "ssm:/pentacle/event_push/secret:<v>", "host_secret": {"<host>": "ssm:…:<v>"}}`.

`stage`    generates one fresh random key per name in this process and stores each
           as a new SecureString version under /pentacle/event_push/ (bearer and one
           per host), then writes the refs file pinned to those versions. Prints
           names and versions only. It never reads or replaces a key in use.
`launcher` prints a satellite's two pinned reference lines from the refs file,
           for its launchd or systemd template.
`check`    loads every named key in this process, compares with the retired
           literal rows (in memory) and runs the six admission checks below
           without writing anything.
`switch`   requires the exact host set (`--hosts`) to equal the hosts the refs name
           and the hosts of the retired rows, no reference row and no hold yet, and
           all 2 + 2n checks true. Only then does it write the six results to a new
           receipt file (`--receipt`) and, in one transaction that re-verifies that
           state, set the hold (kv `event_push.hold`), write the reference row and
           delete exactly the named retired rows (cells zeroed, WAL truncated).

Exit codes (check and switch):
  0  ready (check) / committed, checkpoint complete (switch)
  2  refused, nothing written: a precondition or a check is false
  3  committed, but the WAL checkpoint did not complete: run it again
  4  refused, nothing written: already switched or not in the pre-switch state
  1  unexpected error: the state is unknown until the kv names are read
`hold`     sets the hold (no checks), to stop all admission at once.
`open`     removes the hold, only when the reference row equals the refs file and
           the newest key-state line in the daemon's effective stderr log comes from
           the given pid, which is alive, and names this row, held=yes, and every key
           loaded (the daemon's own load, under its own identity).
`dummy-stage`, `dummy-check`, `dummy-delete`
           write one made-up SecureString, load it through the same path under a
           service identity (prints loads=true/false), and delete it.

The six checks run the daemon's own `EventPush.handle_push` over a read-only view
of the database as it will be after the switch (new row, no literals, no hold):
the old bearer is refused (`unauthorized`), the new bearer passes the bearer gate,
and for each host the new proof passes and the old proof is refused
(`unauthorized_source_host`). Every probe stops at a validation before any write.

There is no command that writes a key value back; rollback restores only
nonsecret configuration (see deploy/satellite/README.md §0.1).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
if str(SERVICE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR.parent))

import push_keys  # noqa: E402
from _shared.secret_entry_store import SecretStoreError, SsmSecretStore  # noqa: E402
from event_push import EventPush  # noqa: E402
from store import (EVENT_PUSH_HOLD_KEY, EVENT_PUSH_KEY_REFS_KEY,  # noqa: E402
                   EVENT_PUSH_LITERAL_HOST_PREFIX, EVENT_PUSH_LITERAL_SECRET_KEY, Store)

SSM_ROOT = "/pentacle/event_push"
DUMMY_ROOT = "/pentacle/"
DUMMY_NAME, DUMMY_FIELD = "event_push_dummy", "secret"
_RETIRED_WHERE = "k = ? OR k GLOB ?"
_RETIRED_ARGS = (EVENT_PUSH_LITERAL_SECRET_KEY, EVENT_PUSH_LITERAL_HOST_PREFIX + "*")
EXIT_OK, EXIT_UNEXPECTED, EXIT_REFUSED, EXIT_CHECKPOINT, EXIT_NOT_PRE_SWITCH = 0, 1, 2, 3, 4
_PROBE_SHA = "0" * 40
_PROBE_PID = 1
_KEY_LINE = re.compile(r"event\.push keys: pid=(\d+) refs=(\S+) held=(yes|no)((?: \S+=\S+)+)\s*$")


def _retired_names(conn) -> list[str]:
    """Names (never values) of the retired literal rows."""
    return [r[0] for r in conn.execute(f"SELECT k FROM kv WHERE {_RETIRED_WHERE} ORDER BY k", _RETIRED_ARGS)]


class _StateChanged(Exception):
    """The pre-switch state changed between the checks and the commit; nothing was written."""


def _pre_switch(conn) -> dict:
    """Names only: the retired rows, and whether a reference row or a hold already exists."""
    present = {r[0] for r in conn.execute("SELECT k FROM kv WHERE k IN (?, ?)",
                                          (EVENT_PUSH_KEY_REFS_KEY, EVENT_PUSH_HOLD_KEY))}
    return {"retired": _retired_names(conn), "key_refs": EVENT_PUSH_KEY_REFS_KEY in present,
            "hold": EVENT_PUSH_HOLD_KEY in present}


def _switch(row: str, names: list[str]):
    """One transaction: hold on, write the reference row, delete exactly `names`.

    It re-verifies inside the transaction that the retired rows are exactly `names` and
    that no reference row or hold exists; otherwise it writes nothing. `secure_delete`
    zeroes the deleted cells in place; returns whether the WAL checkpoint completed.
    """
    def op(conn):
        conn.execute("PRAGMA secure_delete = ON")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            state = _pre_switch(conn)
            if state["retired"] != sorted(names) or state["key_refs"] or state["hold"]:
                raise _StateChanged()
            marks = ", ".join("?" * len(names))
            if conn.execute(f"DELETE FROM kv WHERE k IN ({marks})", names).rowcount != len(names):
                raise _StateChanged()
            conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", (EVENT_PUSH_KEY_REFS_KEY, row))
            conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", (EVENT_PUSH_HOLD_KEY, "key switch"))
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return bool(busy) and busy[0] == 0
    return op


def _write_receipt(path: str, receipt: dict, *, create: bool) -> None:
    """Names and booleans only; created exclusively (0600) before the commit, replaced after."""
    data = (json.dumps(receipt, sort_keys=True) + "\n").encode()
    if create:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _set_hold(on: bool):
    def op(conn):
        with conn:
            if on:
                conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (EVENT_PUSH_HOLD_KEY, "manual hold"))
            else:
                conn.execute("DELETE FROM kv WHERE k = ?", (EVENT_PUSH_HOLD_KEY,))
    return op


class _AfterSwitch:
    """The database as the repaired daemon will read it after the switch: the new
    reference row, no literal rows and no hold. Reads only; anything else fails."""

    def __init__(self, store: Store, row: str) -> None:
        self._store, self._row = store, row

    async def get(self, key: str):
        if key == EVENT_PUSH_KEY_REFS_KEY:
            return self._row
        if key in (EVENT_PUSH_HOLD_KEY, EVENT_PUSH_LITERAL_SECRET_KEY) or key.startswith(EVENT_PUSH_LITERAL_HOST_PREFIX):
            return None
        return await self._store.get(key)


def _load_all(refs: dict, *, ssm=None) -> tuple[dict[str, bool], dict[str, str]]:
    """Every key the row names, loaded here. Returns per-role booleans and the values (memory only)."""
    roles = {"secret": refs["secret"], **{f"host_secret.{h}": r for h, r in refs["host_secret"].items()}}
    loaded: dict[str, str] = {}
    ok: dict[str, bool] = {}
    for role, ref in roles.items():
        try:
            loaded[role] = push_keys.load(ref, role=role, ssm=ssm)
            ok[role] = True
        except push_keys.PushKeyError:
            ok[role] = False
    return ok, loaded


def _retired_role(key: str) -> str:
    return "secret" if key == EVENT_PUSH_LITERAL_SECRET_KEY else (
        "host_secret." + key.removeprefix(EVENT_PUSH_LITERAL_HOST_PREFIX))


async def _probe(view, refs: dict, new: dict[str, str], old: dict[str, str], *, ssm=None) -> dict[str, bool]:
    """The six admission checks, decided by `EventPush.handle_push` itself over `view`.

    Each probe stops at a validation that precedes every write: a bearer-only frame
    without events (`bad_batch`), a proven frame with a malformed usage field (`bad_usage`).
    """
    class _Keys:  # the daemon's loader, with this run's SSM client
        PushKeyError = push_keys.PushKeyError
        parse_refs_row = staticmethod(push_keys.parse_refs_row)
        literal_env_names = staticmethod(lambda: [])
        refs_digest = staticmethod(push_keys.refs_digest)

        @staticmethod
        def load(ref, *, role):
            return push_keys.load(ref, role=role, ssm=ssm)

    ep = EventPush(view, None, None, recent_limit=1, host_stats_handler=None, keys=_Keys)

    async def push(bearer: str, host: str = "probe", proof_key: str | None = None) -> str:
        msg = {"request_id": "probe", "push_secret": bearer, "host": host}
        if proof_key is not None:
            message = ep._host_proof_message(host, _PROBE_SHA, _PROBE_PID)
            msg.update(satellite_sha=_PROBE_SHA, satellite_pid=_PROBE_PID, usage="probe",
                       source_host_proof=hmac.new(proof_key.encode("utf-8"), message, hashlib.sha256).hexdigest())
        return (await ep.handle_push(msg)).get("error", "")

    result = {"new_bearer_admitted": await push(new["secret"]) == "bad_batch",
              "old_bearer_refused_unauthorized": await push(old["secret"]) == "unauthorized"}
    for host in sorted(refs["host_secret"]):
        role = f"host_secret.{host}"
        result[f"new_proof_admitted.{host}"] = await push(new["secret"], host, new[role]) == "bad_usage"
        result[f"old_proof_refused_unauthorized_source_host.{host}"] = (
            await push(new["secret"], host, old[role]) == "unauthorized_source_host")
    return result


def stage(hosts: list[str], refs_path: str, *, ssm=None) -> tuple[int, dict]:
    out = Path(refs_path)
    if out.exists() or not hosts or len(set(hosts)) != len(hosts):
        return 2, {"command": "stage", "refused": "refs file exists, or hosts missing or repeated"}
    store = ssm or SsmSecretStore()
    names = {"secret": f"{SSM_ROOT}/secret", **{h: f"{SSM_ROOT}/host_secret/{h}" for h in hosts}}
    versions: dict[str, int] = {}
    for role, name in names.items():
        try:
            versions[name] = store.write_parameter(name, secrets.token_hex(32))
        except SecretStoreError as exc:
            return 1, {"command": "stage", "staged": versions, "failed": name, "error": str(exc)}
    row = {"secret": f"ssm:{names['secret']}:{versions[names['secret']]}",
           "host_secret": {h: f"ssm:{names[h]}:{versions[names[h]]}" for h in hosts}}
    out.write_text(json.dumps(row, sort_keys=True) + "\n")
    return 0, {"command": "stage", "staged": versions, "refs": str(out)}


def launcher(refs_path: str, host: str) -> tuple[int, list[str]]:
    """The two pinned reference lines a satellite's launcher carries (names and versions)."""
    refs = push_keys.parse_refs_row(Path(refs_path).read_text(encoding="utf-8").strip())
    if refs is None or host not in refs["host_secret"]:
        return 2, []
    return 0, [f"PENTACLE_EVENT_PUSH_SECRET_REF={refs['secret']}",
               f"PENTACLE_EVENT_PUSH_HOST_SECRET_REF={refs['host_secret'][host]}"]


def daemon_key_line(log_path: str) -> dict | None:
    """The newest key-state line in the daemon's log, as facts (pid, names and booleans)."""
    found = None
    with open(log_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = _KEY_LINE.search(line)
            if match:
                found = {"pid": int(match.group(1)), "refs": match.group(2), "held": match.group(3) == "yes",
                         **dict(item.split("=", 1) for item in match.group(4).split())}
    return found


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def run(command: str, db: str, refs_path: str, *, ssm=None, log_path: str = "", pid: int = 0,
              hosts: list[str] | None = None, receipt: str = "") -> tuple[int, dict]:
    row = Path(refs_path).read_text(encoding="utf-8").strip()
    refs = push_keys.parse_refs_row(row)
    report: dict = {"command": command, "refs_well_formed": refs is not None}
    if refs is None:
        return EXIT_REFUSED, report
    store = Store(db)
    store.start()
    new: dict[str, str] = {}
    old: dict[str, str] = {}
    try:
        if command == "open":
            current = await store.get(EVENT_PUSH_KEY_REFS_KEY)
            line = daemon_key_line(log_path) if log_path else None
            report["row_matches_refs"] = current == row
            report["held"] = await store.get(EVENT_PUSH_HOLD_KEY) is not None
            report["daemon_line_found"] = line is not None
            report["daemon_line_is_this_live_pid"] = bool(line) and pid > 0 and line["pid"] == pid and _alive(pid)
            names = [f"host.{h}" for h in refs["host_secret"]]
            report["daemon_attests_row"] = bool(line) and line["refs"] == push_keys.refs_digest(row) and line["held"]
            report["daemon_loaded_all"] = bool(line) and all(line.get(k) == "loaded" for k in ["bearer", *names])
            if not all(report[k] for k in ("row_matches_refs", "held", "daemon_line_is_this_live_pid",
                                           "daemon_attests_row", "daemon_loaded_all")):
                return EXIT_REFUSED, report
            await store.submit(_set_hold(False))
            report["opened"] = True
            return EXIT_OK, report
        state = await store.submit(_pre_switch)
        report["retired_rows"] = state["retired"]
        report["pre_switch"] = not state["key_refs"] and not state["hold"] and bool(state["retired"])
        if not report["pre_switch"]:
            return EXIT_NOT_PRE_SWITCH, report
        expected_hosts = sorted(hosts or [])
        expected = [EVENT_PUSH_LITERAL_SECRET_KEY, *(EVENT_PUSH_LITERAL_HOST_PREFIX + h for h in expected_hosts)]
        report["hosts_exact"] = bool(expected_hosts) and sorted(refs["host_secret"]) == expected_hosts
        report["retired_exact"] = state["retired"] == sorted(expected)
        report["env_retired_names"] = push_keys.literal_env_names()
        loads, new = await asyncio.to_thread(_load_all, refs, ssm=ssm)
        report["loads"] = loads
        report["distinct"] = len(set(new.values())) == len(new)
        for name in state["retired"]:
            value = await store.get(name)
            if value:
                old[_retired_role(name)] = value
        report["old_keys_present"] = len(old) == len(state["retired"])
        report["new_differs_from_retired"] = not (set(new.values()) & set(old.values()))
        ready = (report["hosts_exact"] and report["retired_exact"] and report["old_keys_present"]
                 and all(loads.values()) and report["distinct"] and report["new_differs_from_retired"]
                 and not report["env_retired_names"])
        if ready:
            report["probe"] = await _probe(_AfterSwitch(store, row), refs, new, old, ssm=ssm)
            ready = len(report["probe"]) == 2 + 2 * len(expected_hosts) and all(report["probe"].values())
        report["ready"] = ready
        if command == "check" or not ready:
            return (EXIT_OK if ready else EXIT_REFUSED), report
        if not receipt or os.path.lexists(receipt):
            report["refused"] = "--receipt must name a new file"
            return EXIT_REFUSED, report
        receipt_body = {"phase": "checked", "refs": push_keys.refs_digest(row), "hosts": expected_hosts,
                        "retired_rows": state["retired"], "probe": report["probe"],
                        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        _write_receipt(receipt, receipt_body, create=True)
        try:
            truncated = await store.submit(_switch(row, state["retired"]))
        except _StateChanged:
            report["refused"] = "the pre-switch state changed before the commit; nothing was written"
            _write_receipt(receipt, {**receipt_body, "phase": "not_committed"}, create=False)
            return EXIT_NOT_PRE_SWITCH, report
        _write_receipt(receipt, {**receipt_body, "phase": "committed", "wal_truncated": truncated}, create=False)
        report.update(switched=True, held=True, wal_truncated=truncated,
                      retired_rows_deleted=sorted(old), receipt=receipt)
        return (EXIT_OK if truncated else EXIT_CHECKPOINT), report
    finally:
        new.clear()
        old.clear()
        store.stop()


async def hold(db: str) -> tuple[int, dict]:
    store = Store(db)
    store.start()
    try:
        await store.submit(_set_hold(True))
    finally:
        store.stop()
    return 0, {"command": "hold", "held": True}


def dummy(command: str, *, out: str = "", ref: str = "", ssm=None) -> tuple[int, dict]:
    store = ssm or SsmSecretStore(prefix=DUMMY_ROOT)
    name = f"{DUMMY_ROOT}{DUMMY_NAME}/{DUMMY_FIELD}"
    try:
        if command == "dummy-stage":
            if not out or Path(out).exists():
                return 2, {"command": command, "refused": "--out missing or exists"}
            version = store.write_parameter(name, "dummy-" + secrets.token_hex(16))
            Path(out).write_text(f"ssm:{name}:{version}\n")
            return 0, {"command": command, "staged": {name: version}, "ref_file": out}
        if command == "dummy-delete":
            store.delete(DUMMY_NAME, DUMMY_FIELD)
            return 0, {"command": command, "deleted": name}
    except SecretStoreError as exc:
        return 1, {"command": command, "error": str(exc)}
    try:
        push_keys.load(ref, role="dummy", ssm=ssm)
        loads = True
    except push_keys.PushKeyError:
        loads = False
    return (0 if loads else 1), {"command": command, "loads": loads}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("stage", "launcher", "check", "switch", "hold", "open",
                                            "dummy-stage", "dummy-check", "dummy-delete"))
    parser.add_argument("--db", help="the coordinator's sessions.db (check, switch, hold, open)")
    parser.add_argument("--refs", help="JSON file of references (names only)")
    parser.add_argument("--hosts", default="", help="stage, check, switch: the exact comma-separated satellite hosts")
    parser.add_argument("--receipt", default="", help="switch: a new file for the checks and commit receipt")
    parser.add_argument("--host", default="", help="launcher: the satellite host")
    parser.add_argument("--log", default="", help="open: the daemon's effective stderr log (PENTACLE_DAEMON_STDERR_PATH)")
    parser.add_argument("--pid", type=int, default=0, help="open: the serving daemon pid")
    parser.add_argument("--out", default="", help="dummy-stage: file to write the pinned dummy reference to")
    parser.add_argument("--ref", default="", help="dummy-check: the pinned dummy reference")
    args = parser.parse_args(argv)
    if args.command.startswith("dummy-"):
        code, report = dummy(args.command, out=args.out, ref=args.ref)
    elif args.command == "launcher":
        if not args.refs or not args.host:
            parser.error("--refs and --host are required")
        code, lines = launcher(args.refs, args.host)
        print("\n".join(lines))
        return code
    elif not args.refs and args.command != "hold":
        parser.error("--refs is required")
    elif args.command == "stage":
        code, report = stage([h for h in args.hosts.split(",") if h], args.refs)
    elif not args.db:
        parser.error("--db is required")
    elif args.command == "hold":
        code, report = asyncio.run(hold(args.db))
    else:
        code, report = asyncio.run(run(args.command, args.db, args.refs, log_path=args.log, pid=args.pid,
                                       hosts=[h for h in args.hosts.split(",") if h], receipt=args.receipt))
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
