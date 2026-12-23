#!/usr/bin/env python3
"""Check and switch the coordinator's event-push key references. Never prints a value.

The refs file holds names only, the same JSON as kv `event_push.key_refs`:
`{"secret": "ssm:/pentacle/event_push/secret:<v>", "host_secret": {"<host>": "ssm:…:<v>"}}`.

`stage`  generates one fresh random key per name in this process and stores each
         as a new SecureString version under /pentacle/event_push/ (bearer and one
         per host), then writes the refs file pinned to those versions. Prints
         names and versions only. It never reads or replaces a key in use.
`check`  loads every named key in this process and reports booleans: well formed,
         each loads, all distinct, none equal to a retired literal, which retired
         sources remain (names).
`switch` does the same, then in one transaction writes the reference row and
         deletes the retired literal rows (cells zeroed, WAL truncated), then runs an
         in-memory, non-writing admission check: the old bearer is refused
         (`unauthorized`), each old proof key is refused with the new bearer
         (`unauthorized_source_host`), and the new keys are admitted. The retired
         values are held in this process only and never written or printed.

There is no command that writes a key value back; rollback restores only
nonsecret configuration (see deploy/satellite/README.md §0.1).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import secrets
import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import push_keys  # noqa: E402
from event_push import EventPush  # noqa: E402
from machine_stats import WIRE_VERSION as STATS_WIRE_VERSION  # noqa: E402
from store import (EVENT_PUSH_KEY_REFS_KEY, EVENT_PUSH_LITERAL_HOST_PREFIX,  # noqa: E402
                   EVENT_PUSH_LITERAL_SECRET_KEY, Store)

_RETIRED_WHERE = "k = ? OR k GLOB ?"
_RETIRED_ARGS = (EVENT_PUSH_LITERAL_SECRET_KEY, EVENT_PUSH_LITERAL_HOST_PREFIX + "*")


def _retired_names(conn) -> list[str]:
    """Names (never values) of the retired literal rows."""
    return [r[0] for r in conn.execute(f"SELECT k FROM kv WHERE {_RETIRED_WHERE} ORDER BY k", _RETIRED_ARGS)]


def _switch(row: str):
    """One transaction: write the reference row, delete the retired literal rows.

    Returns the retired values (memory only, for the probe) and whether the WAL was
    checkpointed and truncated. `secure_delete` zeroes the deleted cells in place, so
    the live file keeps no freed copy.
    """
    def op(conn):
        conn.execute("PRAGMA secure_delete = ON")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            retired = {k: v for k, v in conn.execute(f"SELECT k, v FROM kv WHERE {_RETIRED_WHERE}", _RETIRED_ARGS)}
            conn.execute(f"DELETE FROM kv WHERE {_RETIRED_WHERE}", _RETIRED_ARGS)
            conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (EVENT_PUSH_KEY_REFS_KEY, row))
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return retired, bool(busy) and busy[0] == 0
    return op

SSM_ROOT = "/pentacle/event_push"
_PROBE_SHA = "0" * 40
_PROBE_PID = 1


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


async def _probe(store: Store, new: dict[str, str], old: dict[str, str]) -> dict[str, bool]:
    """Admission as the repaired coordinator decides it from the stored row; nothing is written."""
    ep = EventPush(store, None, None, recent_limit=1, host_stats_handler=None, keys=push_keys)

    async def bearer(value: str) -> str:
        reply = await ep.handle_host_stats({"request_id": "probe", "push_secret": value, "host": "probe",
                                            "wire_version": STATS_WIRE_VERSION, "satellite_sha": _PROBE_SHA})
        return reply.get("error", "")

    def proof(host: str, key: str) -> dict:
        message = ep._host_proof_message(host, _PROBE_SHA, _PROBE_PID)
        return {"host": host, "satellite_sha": _PROBE_SHA, "satellite_pid": _PROBE_PID,
                "source_host_proof": hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()}

    result: dict[str, bool] = {}
    result["new_bearer_admitted"] = await bearer(new["secret"]) not in {
        "unauthorized", "event_push_unconfigured", "ingest_disabled"}
    if "secret" in old:
        result["old_bearer_refused_unauthorized"] = await bearer(old["secret"]) == "unauthorized"
    for role, key in new.items():
        if role == "secret":
            continue
        host = role.removeprefix("host_secret.")
        result[f"new_proof_admitted.{host}"] = await ep._authenticate_source_host(proof(host, key)) == host
        if role in old:
            # With the new bearer accepted, a proof that does not authenticate is `unauthorized_source_host`.
            result[f"old_proof_refused_unauthorized_source_host.{host}"] = (
                result["new_bearer_admitted"]
                and await ep._authenticate_source_host(proof(host, old[role])) is None)
    return result


def stage(hosts: list[str], refs_path: str, *, ssm=None) -> tuple[int, dict]:
    services = str(SERVICE_DIR.parent)
    if services not in sys.path:
        sys.path.insert(0, services)
    from _shared.secret_entry_store import SecretStoreError, SsmSecretStore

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


async def run(command: str, db: str, refs_path: str, *, ssm=None) -> tuple[int, dict]:
    row = Path(refs_path).read_text(encoding="utf-8").strip()
    refs = push_keys.parse_refs_row(row)
    report: dict = {"command": command, "refs_well_formed": refs is not None}
    if refs is None:
        return 2, report
    report["env_retired_names"] = push_keys.literal_env_names()
    loads, new = await asyncio.to_thread(_load_all, refs, ssm=ssm)
    report["loads"] = loads
    report["distinct"] = len(set(new.values())) == len(new)
    store = Store(db)
    store.start()
    try:
        literal_names = await store.submit(_retired_names)
        report["retired_rows"] = literal_names
        retired = {name: await store.get(name) for name in literal_names}
        report["new_differs_from_retired"] = not (set(new.values()) & {v for v in retired.values() if v})
        retired.clear()
        ready = all(loads.values()) and report["distinct"] and report["new_differs_from_retired"]
        report["ready"] = ready and not report["env_retired_names"]
        if command == "check" or not report["ready"]:
            return (0 if report["ready"] else 1), report
        old_rows, truncated = await store.submit(_switch(row))
        old = {_retired_role(k): v for k, v in old_rows.items() if v}
        old_rows.clear()
        report["switched"] = True
        report["retired_rows_deleted"] = sorted(_retired_role(k) for k in old)
        report["wal_truncated"] = truncated
        report["probe"] = await _probe(store, new, old)
        old.clear()
        return (0 if all(report["probe"].values()) else 1), report
    finally:
        new.clear()
        store.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("stage", "check", "switch"))
    parser.add_argument("--db", help="the coordinator's sessions.db (check, switch)")
    parser.add_argument("--refs", required=True, help="JSON file of references (names only)")
    parser.add_argument("--hosts", default="", help="stage: comma-separated satellite hosts")
    args = parser.parse_args(argv)
    if args.command == "stage":
        code, report = stage([h for h in args.hosts.split(",") if h], args.refs)
    elif not args.db:
        parser.error("--db is required for check and switch")
    else:
        code, report = asyncio.run(run(args.command, args.db, args.refs))
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
