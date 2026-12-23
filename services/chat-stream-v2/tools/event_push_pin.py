#!/usr/bin/env python3
"""Perform exactly one Nexus-gated v2 event.push pin-window action.

This is deliberately not a deployer: it neither checks out code nor restarts a
daemon or satellite. The plain daemon release runs it as its last step; by hand,
invoke it only inside an authorized deploy/rollback window.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import tempfile
from pathlib import Path


SERVICE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVICE_DIR.parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

sys.path.insert(0, str(SERVICE_DIR.parent))
from _shared.spawn_profiles import resolve_test_profile

from store import EVENT_PUSH_OBLIGATION_PREFIX, UNDRAINED_RANGES_SQL, Store  # noqa: E402
from machines import configured_host_names, load_machines  # noqa: E402


SATELLITE_HOSTS = configured_host_names("PENTACLE_SATELLITE_HOSTS", remote_only=True)
OPTIONAL_SATELLITE_HOSTS = tuple(machine.name for machine in load_machines() if machine.smoke_optional)
SATELLITE_READBACK_INTERVAL_SECONDS = 2
SATELLITE_READBACK_DEADLINE_SECONDS = 420
SATELLITE_ONLINE_SECONDS = 60
# A daemon that has just started can hold the database's write lock well beyond SQLite's own 5 s wait.
STORE_BUSY_RETRY_SECONDS = 2
STORE_BUSY_DEADLINE_SECONDS = 180


class DeployError(RuntimeError):
    pass


def _tree_match(gated: object, sha: str) -> dict[str, str]:
    """Merge evidence for a parent whose tree is the release commit's tree is evidence for the release.

    "Same gate" is checked as the same gate kind, tiers and validator only: canonical
    merge evidence names no profile or runner. Tighten this if such a field is added.
    """
    refused = DeployError("gate evidence sha does not match deploy sha")
    if not isinstance(gated, str) or len(gated) != 40 or set(gated) - set("0123456789abcdef"):
        raise refused
    def git(*args: str) -> list[str]:
        try:
            return subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True,
                                  timeout=10, check=True).stdout.split()
        except (OSError, subprocess.SubprocessError):
            raise refused from None
    trees = git("rev-parse", f"{gated}^{{tree}}", f"{sha}^{{tree}}")
    if gated not in git("rev-parse", f"{sha}^@") or len(trees) != 2 or trees[0] != trees[1]:
        raise refused
    return {"gated_commit": gated, "gated_tree": trees[0], "release_commit": sha, "release_tree": trees[1],
            "same_gate": "gate kind, tiers and validator; the evidence names no profile or runner"}


def _load_gate_evidence(path: Path, sha: str) -> dict[str, object]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DeployError(f"invalid gate evidence: {exc}") from exc
    required = {"schema", "gate", "sha", "source", "tiers", "passed"}
    missing = sorted(required - set(raw))
    if missing:
        raise DeployError(f"gate evidence missing fields: {', '.join(missing)}")
    if raw.get("sha") != sha:
        sha = _tree_match(raw.get("sha"), sha)["gated_commit"]
    if raw.get("schema") != "pentacle.v2.gate-evidence.v1" or raw.get("gate") != "merge":
        raise DeployError("gate evidence is not canonical v2 merge evidence")
    if raw.get("passed") is not True:
        raise DeployError("gate evidence is not passing")
    source = raw.get("source")
    if not isinstance(source, dict) or source.get("sha_before") != sha or source.get("sha_after") != sha:
        raise DeployError("gate evidence source SHA does not match deploy SHA")
    if source.get("clean_before") is not True or source.get("clean_after") is not True:
        raise DeployError("gate evidence source was not clean")
    tiers = raw.get("tiers")
    if not isinstance(tiers, list):
        raise DeployError("gate evidence tiers must be a list")
    required_tiers = {"unit", "smoke"}
    passed_tiers = set()
    for item in tiers:
        if not isinstance(item, dict) or not isinstance(item.get("tier"), str) or not item["tier"]:
            raise DeployError("gate evidence tier row is malformed")
        tier = item["tier"]
        if tier in passed_tiers:
            raise DeployError(f"gate evidence repeats tier {tier}")
        if item.get("passed") is not True:
            raise DeployError(f"gate evidence top-level pass contradicts failing tier {tier}")
        counts = item.get("counts")
        if (
            ("returncode" in item and (type(item["returncode"]) is not int or item["returncode"] != 0))
            or ("timed_out" in item and item["timed_out"] is not False)
            or (counts is not None and (
                not isinstance(counts, dict)
                or type(counts.get("failures")) is not int or counts["failures"] != 0
                or type(counts.get("errors")) is not int or counts["errors"] != 0
            ))
        ):
            raise DeployError(f"gate evidence tier {tier} contradicts passed")
        passed_tiers.add(tier)
    if not required_tiers.issubset(passed_tiers):
        raise DeployError("gate evidence is missing a passing v2 unit or smoke tier")
    return raw


def _require_gate_evidence(path: Path | None, candidate: str) -> dict[str, str]:
    if path is None:
        raise ValueError("--gate-evidence is required for a nonempty release target")
    gated = _load_gate_evidence(path, candidate)["sha"]
    if gated == candidate:
        return {"gated_commit": gated, "release_commit": candidate}
    return _tree_match(gated, candidate)


def _smoke_quota_note(smoke: subprocess.CompletedProcess[str]) -> list[dict]:
    """Accept a real PASS or a quota-only UNTESTED result; reject other outcomes."""
    try:
        payload = json.loads(smoke.stdout)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        failures = payload.get("failures")
        untested = payload.get("untested")
        passed = (
            smoke.returncode == 0 and payload.get("status") == "PASS"
            and payload.get("ok") is True and failures == [] and untested == []
        )
        quota_only = (
            smoke.returncode == 2 and payload.get("status") == "UNTESTED"
            and payload.get("ok") is False and failures == []
            and isinstance(untested, list) and bool(untested)
            and all(isinstance(row, dict) and row.get("class") == "untested"
                    and row.get("reason") == "quota_exhausted" for row in untested)
        )
        if passed or quota_only:
            return untested if quota_only else []
    detail = smoke.stderr.strip() or smoke.stdout.strip() or "missing smoke result"
    raise RuntimeError(f"post-deploy spawn smoke failed: {detail}")


def _incarnation_to_replace(row: dict, target: str):
    """A peer already admitted on the target has no reason to restart, so no new process is demanded."""
    if row.get('admitted') is True and row.get('sha') == target:
        return None
    return row.get('incarnation')


async def _participants(store, target: str) -> list[dict]:
    """Every configured satellite from its live runtime row, read just before the pin moves.

    A required host must be pushing now. An optional (smoke_optional) host is never
    a participant: it never vetoes, is never waited for or canaried, and is
    reported afterwards by _optional_outcome; the store carries its debt.
    """
    rows = []
    for host in SATELLITE_HOSTS:
        if host in OPTIONAL_SATELLITE_HOSTS:
            continue
        raw = await store.get(f'event_push.runtime.{host}')
        try:
            row = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            row = {}
        stamp = row.get('observed_at_epoch') if isinstance(row, dict) else None
        online = type(stamp) in (int, float) and time.time() - SATELLITE_ONLINE_SECONDS <= stamp <= time.time() + 5
        required = host not in OPTIONAL_SATELLITE_HOSTS
        if required and not online:
            raise ValueError(f'required satellite {host} has no runtime observation in the last '
                             f'{SATELLITE_ONLINE_SECONDS} s')
        if online and row.get('recovery_gaps'):
            # A gapped satellite refuses to self-update, and a moved pin refuses its pushes: it would go deaf.
            raise ValueError(f'satellite {host} reports recovery gaps; clear them before moving the pin')
        rows.append({'host': host, 'required': required, 'online': online,
                     'previous_incarnation': _incarnation_to_replace(row, target) if online else None})
    return rows


def _parsed(raw):
    try:
        return json.loads(raw) if raw is not None else None
    except (TypeError, ValueError, RecursionError):
        return None


def _optional_reason(raw, record_raw, undrained, target, since, prior_incarnation, now):
    """One optional host's honest state after the pin write, from observed rows only."""
    if raw is None and record_raw is None:
        return 'never_observed', {}
    row, record = _parsed(raw), _parsed(record_raw)
    if raw is not None and not isinstance(row, dict):
        return 'contradictory', {'detail': 'runtime row is not a JSON object'}
    row = row or {}
    for field in ('observed_at_epoch', 'last_seen_at_epoch', 'useful_observed_at_epoch'):
        stamp = row.get(field)
        if stamp is not None and (type(stamp) not in (int, float) or stamp > now + 5):
            return 'contradictory', {'detail': field}
    useful_stamp = row.get('useful_observed_at_epoch')
    if type(row.get('useful_events')) is int and row['useful_events'] > 0 and useful_stamp is None:
        return 'contradictory', {'detail': 'useful_observed_at_epoch'}
    if row.get('admitted') is True and row.get('sha') != row.get('target_sha'):
        return 'contradictory', {'detail': 'admitted'}
    gaps, pending = row.get('recovery_gaps'), row.get('recovery_pending')
    record_ok = isinstance(record, dict) and record.get('v') == 1
    record_gaps = record.get('gaps') if record_ok and isinstance(record.get('gaps'), list) else []
    carried = {json.dumps(gap, sort_keys=True) for gap in record_gaps}
    on_pin = bool(row.get('observation_generation')) and row.get('sha') == target == row.get('target_sha')
    if on_pin and isinstance(gaps, list) and any(json.dumps(gap, sort_keys=True) not in carried for gap in gaps):
        return 'new_gaps_on_pin', {}
    # Nothing clears a record in this stage, so any record (even of unknown history) stays open.
    if record_raw is not None or (isinstance(gaps, list) and gaps) or (type(pending) is int and pending > 0) or undrained:
        return 'open_obligation', {}
    admitted = (row.get('sha') == target and row.get('admitted') is True and bool(row.get('incarnation'))
                and row.get('incarnation') != prior_incarnation)
    if (admitted and on_pin and gaps == [] and pending == 0 and type(row.get('useful_events')) is int
            and row['useful_events'] > 0 and since <= useful_stamp <= now + 5):
        return 'delivered', {}
    if admitted:
        return 'admitted_undelivered', {}
    seen = row.get('last_seen_at_epoch')
    return 'behind', {'pushed_after_move': type(seen) in (int, float) and seen >= since}


async def _optional_outcome(store, hosts, target, since, prior):
    """Read-only report for the optional hosts; their failures never decide the release."""
    result = {'pending': [], 'failed': {}, 'delivered': [], 'details': {}}
    reasons, obligations = {}, {}
    for host in hosts:
        raw = await store.get(f'event_push.runtime.{host}')
        record_raw = await store.get(EVENT_PUSH_OBLIGATION_PREFIX + host)
        undrained = await store.submit(lambda conn, host=host: conn.execute(UNDRAINED_RANGES_SQL, (host,)).fetchall())
        reason, detail = _optional_reason(raw, record_raw, undrained, target, since, prior.get(host), time.time())
        reasons[host] = reason
        if reason in ('new_gaps_on_pin', 'contradictory'):
            result['failed'][host] = reason
        elif reason == 'delivered':
            result['delivered'].append(host)
        else:
            result['pending'].append(host)
        result['details'][host] = {**detail, 'row': raw}
        obligations[host] = None  # present for every optional host; null means no stored record
        if record_raw is not None:
            record = _parsed(record_raw)
            record = record if isinstance(record, dict) else {}
            obligations[host] = {'sha256': hashlib.sha256(str(record_raw).encode()).hexdigest(),
                                 **{field: len(record[field]) if isinstance(record.get(field), list) else None
                                    for field in ('gaps', 'undrained', 'unparsed', 'pins')},
                                 'pending': record.get('pending')}
    recovery_required = [host for host in result['pending'] if reasons[host] == 'open_obligation']
    return result, reasons, recovery_required, obligations


async def _observe(store, participants, target, since, deadline, *, useful):
    last = {}
    while True:
        for participant in participants:
            host = participant['host']
            raw = await store.get(f'event_push.runtime.{host}')
            try:
                row = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                row = {}
            if not isinstance(row, dict):
                row = {}
            row['process_state'] = 'connected' if row.get('observed_at') else 'not_observed'
            stamp = row.get('observed_at_epoch')
            ready = (participant['online'] and row.get('sha') == target
                and row.get('admitted') is True and bool(row.get('incarnation'))
                and row['incarnation'] != participant.get('previous_incarnation')
                and type(stamp) in (int, float) and since <= stamp <= time.time() + 5)
            if useful:
                event_stamp = row.get('useful_observed_at_epoch')
                ready = (ready and type(row.get('useful_events')) is int and row['useful_events'] > 0
                    and type(event_stamp) in (int, float) and event_stamp >= since
                    and row.get('recovery_pending') == 0 and row.get('recovery_gaps') == [])
            last[host] = {**row, 'ready': bool(ready), 'required': participant['required']}
        if all(last[row['host']]['ready'] for row in participants if row['required']):
            return last
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise RuntimeError('satellite runtime activation deadline: target=' + target
                               + ' last_observed=' + json.dumps(last, sort_keys=True))
        await asyncio.sleep(min(SATELLITE_READBACK_INTERVAL_SECONDS, remaining))


async def _open(store) -> None:
    """Start the store, waiting for a daemon that still holds the database. Nothing about the
    peers has been read yet, so the checks before the pin move stay fresh."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STORE_BUSY_DEADLINE_SECONDS
    while True:
        try:
            return await asyncio.to_thread(store.start)
        except (TimeoutError, sqlite3.OperationalError) as exc:
            # TimeoutError: its worker is still opening, and the next start waits for that same one.
            busy = isinstance(exc, TimeoutError) or (getattr(exc, "sqlite_errorcode", None) or 0) & 255 in (
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            if not busy or deadline - loop.time() <= STORE_BUSY_RETRY_SECONDS:
                raise
            print(f"store busy ({exc}); trying again in {STORE_BUSY_RETRY_SECONDS} s", file=sys.stderr)
            await asyncio.sleep(STORE_BUSY_RETRY_SECONDS)


async def _run(
    db: str, *, stage: str | None, rollback: bool, gate_evidence: Path | None = None,
    url: str = 'ws://127.0.0.1:7791', accounts: list[str] | None = None, settings_dir: Path | None = None,
) -> dict[str, object]:
    if not rollback and not SATELLITE_HOSTS:
        raise ValueError('no satellite hosts configured; refusing to change the target pin')
    profile_directory = tempfile.TemporaryDirectory(prefix="pentacle-satellite-test-profile-")
    profile_path = Path(profile_directory.name) / "test-profile.json"
    store = Store(db)
    try:
        await _open(store)
        target = await store.get('event_push.target_sha.previous') if rollback else stage
        if target:
            gate = _require_gate_evidence(gate_evidence, target)
            participants = await _participants(store, target)
            optional = [host for host in SATELLITE_HOSTS if host in OPTIONAL_SATELLITE_HOSTS]
            prior = {}
            for host in optional:
                row = _parsed(await store.get(f'event_push.runtime.{host}'))
                prior[host] = _incarnation_to_replace(row, target) if isinstance(row, dict) else None
            profile = resolve_test_profile(settings_dir)
            profile_path.write_text(json.dumps(profile))
            profile_path.chmod(0o600)
            from tools.spawn_fleet_smoke import account_map
            selected_accounts = account_map(accounts or [], tuple((p['host'], 'codex', 'promptless') for p in participants))
        elif not rollback:
            raise ValueError('a nonempty exact target is required')
        since = time.time()
        if rollback:
            restored = await store.rollback_event_push_target_sha()
            if not target:
                return {'action': 'rollback', 'target_sha': restored,
                        'readback': await store.get('event_push.target_sha')}
            previous = None
        else:
            previous = await store.stage_event_push_target_sha(target)
        deadline = asyncio.get_running_loop().time() + SATELLITE_READBACK_DEADLINE_SECONDS
        booted = await _observe(store, participants, target, since, deadline, useful=False)
        quota = []
        smoke_results = {}
        for participant in participants:
            host = participant['host']
            if not booted[host]['ready']:
                continue
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError('satellite deadline before affected Codex canary')
            # Existing single-host Codex canary only; never the default fleet matrix.
            smoke = subprocess.run(
                [sys.executable, str(SERVICE_DIR / 'tools' / 'spawn_fleet_smoke.py'), url, host,
                 '--test-profile-snapshot', str(profile_path),
                 *(['--account', f"{host}/codex={selected_accounts[(host, 'codex')]}" ]
                   if selected_accounts else [])],
                cwd=REPO_ROOT, text=True, capture_output=True, check=False,
            )
            notes = _smoke_quota_note(smoke)
            quota.extend(notes)
            smoke_results[host] = json.loads(smoke.stdout)
        # A quota-limited canary has no useful journey proof. Keep it partial,
        # without spending another deadline waiting for events it cannot produce.
        # The existing canary owns its protocol deadlines and finally cleanup;
        # never kill it at the tail of a satellite checkout deadline.
        deadline = asyncio.get_running_loop().time() + SATELLITE_READBACK_DEADLINE_SECONDS
        observed = booted if quota else await _observe(store, participants, target, since, deadline, useful=True)
        pending = [row['host'] for row in participants if not observed[row['host']]['ready']]
        optional_result, reasons, recovery_required, obligations = await _optional_outcome(
            store, optional, target, since, prior)
        pending += [*optional_result['pending'], *optional_result['failed']]
        partial = bool(quota or pending)
        if quota:
            print('pin staged; partial: Codex quota exhausted; restore quota before validation', file=sys.stderr)
        return {'action': 'rollback' if rollback else 'stage', 'previous': previous, 'gate': gate,
                'target_sha': target, 'readback': await store.get('event_push.target_sha'),
                'status': 'PARTIAL' if partial else 'PASS', 'satellites': observed, 'test_profile': profile,
                'pending': pending, 'quota_exhausted': quota, 'smoke': smoke_results,
                'optional': optional_result, 'reasons': reasons, 'recovery_required': recovery_required,
                'obligations': obligations}
    finally:
        store.stop()
        profile_directory.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="path to the deployed v2 sessions.db")
    parser.add_argument("--gate-evidence", type=Path,
                        help="canonical local merge evidence for the exact stage or rollback SHA")
    parser.add_argument('--url', default='ws://127.0.0.1:7791', help='affected Codex canary endpoint')
    parser.add_argument('--account', action='append', default=[], help='PROVIDER=ALIAS or HOST/PROVIDER=ALIAS')
    parser.add_argument('--runtime-settings-dir', type=Path, help='directory of the settings the daemon runs from '
                        '(its spawn_defaults files); default: this tool\'s own tree')
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--stage", metavar="SHA", help="exact deployed 40-character SHA")
    action.add_argument("--rollback", action="store_true", help="restore the captured preceding pin")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(_run(args.db, stage=args.stage, rollback=args.rollback,
                                  gate_evidence=args.gate_evidence, url=args.url, accounts=args.account,
                                  settings_dir=args.runtime_settings_dir))
    except (DeployError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))
    return 2 if result.get("status") == "PARTIAL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
