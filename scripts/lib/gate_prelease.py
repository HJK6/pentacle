"""Fast admission checks for the Pentacle queue launcher."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from quarantine_list import ExpiredQuarantine, QUARANTINE_PATH, load_quarantine, validate_quarantine


CLI_NODES = (
    "tests/test_send_boundary_cli.py::test_dispatch_table_covers_parser_and_preargparse_report_route",
)
DAEMON_NODES = (
    "tests/test_feature_rules.py::test_tree_matches_the_pin",
    "tests/test_capabilities.py::test_fixture_manifest_is_explicitly_synthetic_and_hash_pinned",
    "tests/test_merge_gate_polling.py::test_h5_synthetic_fixture_manifest_is_complete_and_hash_pinned",
)
_STREAM_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*:[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_RESIDUE_PATH = "scripts/check_public_residue.py"
_FLEET_CHECKER_COMMIT = "d67cb3bc0e13a09d52a456e5bb63bdb45739f971"
_FLEET_CHECKER_SHA256 = "6816589b7e3f41c0a411215a9e55581c7bede0079cb69cc7b20219fa4e34891c"


def quarantine_checks(checkout, target_tip, expected_seconds, *, now=None):
    """Check candidate eligibility and find owner warnings in both snapshots."""
    now = now if now is not None else datetime.now(timezone.utc)
    today = now.date()
    finish = now + timedelta(seconds=expected_seconds)
    horizon = max(now + timedelta(days=1), finish)
    errors = {}
    snapshots = {}
    try:
        snapshots["candidate"] = load_quarantine(checkout, today=today)
    except ExpiredQuarantine as exc:
        errors["candidate"] = str(exc)
        snapshots["candidate"] = exc.data
    except (OSError, ValueError) as exc:
        errors["candidate"] = str(exc)

    try:
        main = subprocess.run(
            ["git", "--no-replace-objects", "show", f"{target_tip}:{QUARANTINE_PATH}"],
            cwd=checkout, capture_output=True, check=True, timeout=10,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )
        snapshots["main"] = validate_quarantine(json.loads(main.stdout), today=today)
    except ExpiredQuarantine as exc:
        errors["main"] = str(exc)
        snapshots["main"] = exc.data
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        errors["main"] = f"cannot validate quarantine at main {target_tip} ({type(exc).__name__})"

    expiring = {}
    for source, snapshot in snapshots.items():
        for row in snapshot["nonblocking_tests"]:
            expiry = datetime.combine(date.fromisoformat(row["expires"]), time(), timezone.utc)
            if now < expiry <= horizon:
                key = (row["owner"], row["id"], expiry.isoformat())
                expiring.setdefault(key, []).append(source)

    return {
        "utc": now.isoformat(), "planned_finish_utc": finish.isoformat(),
        "errors": errors,
        "warnings": [
            {"owner": owner, "id": identity, "expires_utc": expires, "sources": sources}
            for (owner, identity, expires), sources in expiring.items()
        ],
    }


def notify_owners(warnings):
    """Send one warning per named owner through the existing tell route."""
    by_owner = {}
    for row in warnings:
        by_owner.setdefault(row["owner"], []).append(row)
    deliveries = []
    for owner, rows in by_owner.items():
        assistant = os.environ.get("PENTACLE_ASSISTANT_PRIMARY_NAME", "").strip() or "assistant"
        recipient = owner if _STREAM_ID.fullmatch(owner) else assistant
        entries = ", ".join(
            f"{row['id']!r} at {row['expires_utc']} ({'/'.join(row['sources'])})" for row in rows
        )
        message = f"GATE quarantine expiry for {owner!r}: {entries}. Entries are still eligible at this check."
        print(f"[gate-env] {message}", flush=True)
        delivery = {"owner": owner, "recipient": recipient, "status": "failed"}
        try:
            result = subprocess.run(
                ["agent-orch", "tell", "--timeout", "5", "--", recipient, message],
                capture_output=True, check=True, timeout=10,
            )
            response = json.loads(result.stdout)
            if response.get("type") == "tell.ok":
                delivery["status"] = response.get("delivery_status") or "accepted"
                delivery["tell_id"] = response.get("tell_id")
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            pass
        if delivery["status"] != "delivered":
            print(f"[gate-env] quarantine warning delivery for {owner!r}: {delivery['status']}", flush=True)
        deliveries.append(delivery)
    return deliveries


def check_ssh_path(python, service_dir, env, evidence):
    """Resolve the same socket name the host preflight will bind, with its own HOME."""
    code = (
        "import os; from tools.gate_host_preflight import ssh_probe_path; "
        "print(len(os.fsencode(ssh_probe_path())))"
    )
    result = run_check([str(python), "-c", code], service_dir, env, evidence, "ssh-path", timeout=10)
    if result["passed"]:
        result["bytes"] = int((evidence / "ssh-path.log").read_text().strip())
    return result


def check_selectors(python, checkout, env, basetemp, evidence):
    results = []
    for service, nodes in (("agent-orch", CLI_NODES), ("chat-stream-v2", DAEMON_NODES)):
        command = [
            str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
            f"--basetemp={basetemp / service}", *nodes,
        ]
        result = run_check(command, checkout / "services" / service, env, evidence, service, timeout=60)
        results.append(dict(result, nodes=list(nodes)))
    return results


def check_residue(python, checkout, env, evidence, base_pin):
    guard_env = {**env, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
    public = _residue_check(python, checkout / _RESIDUE_PATH, [], checkout, guard_env,
                            evidence, "public_residue")
    fleet_checker = evidence / "fleet-checker.py"
    try:
        source = subprocess.run(
            ["git", "show", f"{_FLEET_CHECKER_COMMIT}:{_RESIDUE_PATH}"],
            cwd=checkout, env=guard_env, capture_output=True, check=True, timeout=10,
        ).stdout
        if hashlib.sha256(source).hexdigest() != _FLEET_CHECKER_SHA256:
            raise ValueError("approved checker digest mismatch")
        fleet_checker.write_bytes(source)
    except (OSError, subprocess.SubprocessError, ValueError):
        log = evidence / "fleet_residue.log"
        detail = "cannot read and verify the approved fleet residue checker"
        log.write_text(detail + "\n", encoding="utf-8")
        return [public, {"check": "fleet_residue", "passed": False, "log": str(log), "detail": detail}]
    base, tip = base_pin["merge_base"], base_pin["candidate_sha"]
    fleet = _residue_check(python, fleet_checker, ["--fleet-base", base, "--fleet-tip", tip],
                           checkout, guard_env, evidence, "fleet_residue", pins={"base": base, "tip": tip})
    return [public, fleet]


def _residue_check(python, checker, args, checkout, env, evidence, label, *, pins=None):
    command = [str(python), str(checker), "--root", str(checkout), *args]
    result = run_check(command, checkout, env, evidence, label, timeout=60)
    try:
        report = json.loads(Path(result["log"]).read_text(encoding="utf-8"))
        hits = report["rule_hits"]
        rules = sorted({hit["rule"] for hit in hits})
        count = report["unexcepted_match_count"]
        if (not isinstance(hits, list) or report["passed"] is not result["passed"]
                or report["passed"] != (not hits) or type(count) is not int or count != len(hits)
                or any(not re.fullmatch(r"[a-z_]+", rule) for rule in rules)
                or any(report[key] != value for key, value in (pins or {}).items())):
            raise ValueError("unverified residue receipt")
    except (OSError, ValueError, KeyError, TypeError):
        return dict(result, passed=False, detail="residue checker did not return a valid receipt")
    return dict(result, detail=", ".join(rules) if rules else "no residue found")


def run_check(command, cwd, env, evidence, label, *, timeout):
    log = evidence / f"{label}.log"
    with log.open("w+", encoding="utf-8") as output:
        try:
            result = subprocess.run(
                command, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            output.write(f"{type(exc).__name__}\n")
            return {"check": label, "passed": False, "log": str(log), "detail": type(exc).__name__}
        output.seek(0)
        lines = output.read().splitlines()
    return {"check": label, "passed": result.returncode == 0, "log": str(log),
            "detail": lines[-1] if lines else f"exit {result.returncode}"}
