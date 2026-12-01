"""Scheduled admission and reporting through isolated command transports."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import plistlib
import shlex
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import nightly_journey as nj
import scheduled_admission as sa

NOW = "2026-11-15T09:00:00Z"


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setattr(sa.platform, "node", lambda: "test-host.local")
    path = tmp_path / "window.json"
    path.write_text(json.dumps(dict(host="test-host", start_utc="05:30", duration_s=21600,
                                   valid_until="2026-11-30", held_until=None, issued_by="test")))
    return path


def alter(path, **patch):
    value = json.loads(path.read_text())
    value.update(patch)
    path.write_text(json.dumps(value))


def test_admission_and_exact_reserve_boundary(window):
    assert sa.admit(window, "journey", 1200, NOW) == "ADMIT"
    assert sa.admit(window, "nightly-soak", 2400, "2026-11-15T10:40:00Z") == "ADMIT"
    assert sa.admit(window, "nightly-soak", 2400, "2026-11-15T10:40:01Z") == "BLOCKED:insufficient_remaining"


@pytest.mark.parametrize("patch,now,expected", [
    ({"host": "other-host"}, NOW, "invalid"),
    ({"valid_until": "2099-01-01"}, NOW, "invalid"),
    ({"valid_until": "2026-11-14"}, NOW, "expired"),
    ({"held_until": "2026-11-15T10:00:00Z"}, NOW, "held"),
    ({}, "2026-11-15T05:29:00Z", "outside_window"),
    ({}, "2026-11-15T11:30:00Z", "outside_window"),
    ({}, "2026-11-15T11:01:00Z", "insufficient_remaining"),
    ({"duration_s": True}, NOW, "invalid"),
    ({"held_until": "2026-11-15T10:00:00"}, NOW, "invalid"),
    ({"issued_by": ""}, NOW, "invalid"),
    ({"start_utc": "25:00"}, NOW, "invalid"),
])
def test_blocked_reasons(window, patch, now, expected):
    alter(window, **patch)
    assert sa.admit(window, "journey", 1200, now) == "BLOCKED:" + expected


def test_missing_and_malformed(window):
    assert sa.admit(window.with_name("missing"), "journey", 1200, NOW) == "BLOCKED:missing"
    window.write_text("{")
    assert sa.admit(window, "journey", 1200, NOW) == "BLOCKED:invalid"


def test_reject_iso_expiration_and_support_cross_midnight(window):
    alter(window, valid_until="2026-11-15T09:00:00Z")
    assert sa.admit(window, "journey", 1200, NOW) == "BLOCKED:invalid"
    alter(window, valid_until="2026-11-15T09:29:59Z")
    assert sa.admit(window, "journey", 1200, NOW) == "BLOCKED:invalid"
    alter(window, valid_until="2026-11-30", start_utc="23:00", duration_s=10800)
    assert sa.admit(window, "journey", 1200, "2026-11-16T00:00:00Z") == "ADMIT"


def test_cli_admit_never_executes_on_block(window, monkeypatch, capsys):
    monkeypatch.setattr(nj, "fire_guard", lambda: "BLOCKED:active_gate_or_deploy")
    assert nj.main(["admit", "--job", "nightly-soak", "--window", str(window), "--now-utc", NOW]) == 2
    assert capsys.readouterr().out.strip() == "BLOCKED:active_gate_or_deploy"


@pytest.mark.parametrize("script", ["gate_env.py", "run_gate.py"])
def test_fire_guard_active_process(monkeypatch, script):
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=f"123 python python /fixture/{script} --run\n"))
    assert sa.fire_guard() == "BLOCKED:active_gate_or_deploy"


@pytest.mark.parametrize("args", ["python3.13 -u /fixture/gate_env.py --run", "/fixture/Python.app/Contents/MacOS/Python scripts/run_gate.py unit"])
def test_fire_guard_python_positions(monkeypatch, args):
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=f"123 python {args}\n"))
    assert sa.fire_guard() == "BLOCKED:active_gate_or_deploy"


@pytest.mark.parametrize("args", [
    "codex --prompt deploy gate_env.py run_gate.py",
    "claude --prompt deploy gate_env.py run_gate.py",
    "ssh fixture python /fixture/gate_env.py",
    "python /fixture/unrelated.py deploy gate_env.py",
    "python -c 'print(\"deploy\")' gate_env.py",
])
def test_fire_guard_ignores_prompt_data_and_remote_commands(monkeypatch, args):
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=f"123 program {args}\n"))
    assert sa.fire_guard() == "ADMIT"


def test_fire_guard_clear_and_unavailable(monkeypatch):
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="123 python /fixture/server.py\n"))
    assert sa.fire_guard() == "ADMIT"
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    assert sa.fire_guard() == "BLOCKED:process_table_unavailable"


def test_bound_kills_child_and_descendant(tmp_path):
    marker = tmp_path / "unwanted"
    descendant = f"import time; time.sleep(0.5); open({str(marker)!r},'w').write('escaped')"
    child = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{descendant!r}]); time.sleep(10)"
    receipt = tmp_path / "bound.json"
    assert sa.bounded([sys.executable, "-c", child], 0.15, receipt) == 2
    value = json.loads(receipt.read_text())
    assert value["terminated_at_bound"] is True and value["finished"] is True
    time.sleep(0.55)
    assert not marker.exists()


def test_bound_success(tmp_path):
    path = tmp_path / "bound.json"
    assert sa.bounded([sys.executable, "-c", "pass"], 2, path) == 0
    assert json.loads(path.read_text())["terminated_at_bound"] is False


def test_bound_contains_term_resistant_separate_sessions(tmp_path, monkeypatch):
    # A synthetic table avoids making the process-table deadline a host-speed test.
    table = {101: {"parent": 1, "group": 101, "birth": "leader"},
             102: {"parent": 101, "group": 102, "birth": "descendant"}}
    signals = []

    class Child:
        pid = 101
        returncode = None
        waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits <= 2:
                raise subprocess.TimeoutExpired("subject", timeout)
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

    child = Child()
    monkeypatch.setattr(sa.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(sa, "process_table", lambda timeout: table)
    monkeypatch.setattr(sa.os, "killpg", lambda group, signum: signals.append((group, signum)))
    receipt = tmp_path / "bound.json"
    assert sa.bounded(["subject"], 0.6, receipt) == 2
    value = json.loads(receipt.read_text())
    assert value["terminated_at_bound"] and value["finished"]
    assert set(value["killed_owned_pids"]) == {101, 102}
    assert signals == [(101, sa.signal.SIGTERM), (101, sa.signal.SIGKILL), (102, sa.signal.SIGKILL)]
    assert not value.get("cleanup_errors")


@pytest.fixture
def transports(tmp_path):
    """Each override is a real subprocess, with fake durable stores."""
    script = tmp_path / "transports.py"
    script.write_text('''import json,sqlite3,sys
from pathlib import Path
root=Path(sys.argv[1]); mode=sys.argv[2]; args=sys.argv[3:]
with (root/'calls.jsonl').open('a') as out: out.write(json.dumps([mode,args])+'\\n')
if mode=='send':
    payload=json.load(sys.stdin)
    with (root/'rpc.jsonl').open('a') as out: out.write(json.dumps(payload)+'\\n')
    kind=payload['type']
    if kind=='assistant.binding': value={'type':'assistant.binding.ok','stream_id':'fixture:assistant','session_generation':'fixture-generation'}
    elif kind=='send.receipt.get': value={'type':'send.receipt.get.ok','receipts':[]}
    else: value={'type':'send.result','delivery':'committed_pending_proof' if (root/'pending').exists() else 'landed'}
elif mode=='publish':
    stem=args[0]+'__'+args[1]
    if any(p.name==stem for p in (root/'work').glob('*/*')):
        print(json.dumps({'ok':False,'code':'VALIDATION_FAILED','explanation':'item already exists'})); sys.exit(1)
    (root/'work'/'backlog'/stem).mkdir(parents=True)
    value={'ok':True,'saved':'fixture-commit'}
else:
    delivered=None if (root/'undelivered').exists() else '2026-11-15T09:00:00Z'
    with sqlite3.connect(root/'notices.db') as db: db.execute('INSERT INTO v2_outbound_notices VALUES(?,?,?)',('notice',json.dumps({'notification_id':'alert'}),delivered))
    value={'type':'notification.create.ok','notification':{'notification_id':'card'}}
print(json.dumps(value))
''')
    with sqlite3.connect(tmp_path / "notifications.db") as db:
        db.execute("CREATE TABLE notifications(notification_id TEXT,error_context TEXT)")
        db.execute("INSERT INTO notifications VALUES(?,?)", ("alert", json.dumps({"source_notification_id": "card"})))
    with sqlite3.connect(tmp_path / "notices.db") as db:
        db.execute("CREATE TABLE v2_outbound_notices(notice_id TEXT,metadata TEXT,delivered_at TEXT)")
    def run(result, date="2026-11-15", primary="", evidence=None):
        cmd = [sys.executable, str(Path(nj.__file__)), "report", "--job", "nightly-soak", "--result", result,
               "--date", date, "--primary-error", primary, "--evidence", str(evidence or tmp_path / date),
               "--notifications-db", str(tmp_path / "notifications.db"), "--notices-db", str(tmp_path / "notices.db"), "--notice-wait-s", "0"]
        for flag, mode in (("--report-send-cmd", "send"), ("--publisher-cmd", "publish"), ("--notify-cmd", "notify")):
            cmd += [flag, shlex.join([sys.executable, str(script), str(tmp_path), mode])]
        response = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        receipt = json.loads(((evidence or tmp_path / date) / "receipt.json").read_text())
        return response, receipt
    return run


def test_fake_soak_failure_report_critical_and_dedupe(transports, tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_RELIABILITY_WRITER_CONFIG", str(tmp_path / "retired.json"))
    response, first = transports("FAIL", primary="socket timeout 123 /tmp/run-a/file")
    assert response.returncode == 0, response.stderr
    assert first["report_line"].startswith("REPORT nightly-soak date=2026-11-15 result=FAIL")
    assert first["report_delivery"]["landed"] is True
    assert first["notice_delivery"]["delivered_at"]
    assert first["item"].startswith("pentacle__nightly_soak_")
    stem = first["item"]
    calls_path = tmp_path / "calls.jsonl"
    first_calls = calls_path.read_text()
    response, retried = transports("FAIL", primary="socket timeout 123 /tmp/run-a/file")
    assert response.returncode == 0 and retried == first
    assert calls_path.read_text() == first_calls
    (tmp_path / "work" / "completed").mkdir()
    (tmp_path / "work" / "backlog" / stem).rename(tmp_path / "work" / "completed" / stem)
    response, second = transports("FAIL", date="2026-11-16", primary="socket timeout 987 /tmp/run-b/file")
    assert response.returncode == 0, response.stderr
    assert second["item"] == stem and second["publisher"]["existing"]
    assert len(list((tmp_path / "work").glob("*/*"))) == 1
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert all("critical" in args for mode, args in calls if mode == "notify")


def test_fake_admission_blocked_reports_and_alerts(transports, tmp_path):
    response, receipt = transports("BLOCKED", primary="BLOCKED:held")
    assert response.returncode == 0, response.stderr
    assert receipt["item"] == "none" and receipt["notice_delivery"]["delivered_at"]
    assert receipt["report_delivery"]["landed"]
    assert not (tmp_path / "work").exists()


def test_pass_report_never_critical_or_published_and_retry_is_idempotent(transports, tmp_path):
    response, receipt = transports("PASS")
    assert response.returncode == 0 and receipt["report_delivery"]["landed"]
    response, _ = transports("PASS")
    calls = [json.loads(line)[0] for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert calls == ["send", "send", "send"]


def test_pending_proof_retries_once_without_claiming_delivery(transports, tmp_path):
    (tmp_path / "pending").touch()
    response, receipt = transports("PASS")
    assert response.returncode == 1
    assert receipt["report_delivery"]["landed"] is False
    sends = [json.loads(s) for s in (tmp_path / "rpc.jsonl").read_text().splitlines() if json.loads(s)["type"] == "send"]
    assert len(sends) == 2 and sends[0] == sends[1]
    assert "committed_pending_proof" in receipt["reporting_errors"][0]


def test_notification_insertion_is_not_delivery(transports, tmp_path):
    (tmp_path / "undelivered").touch()
    response, receipt = transports("BLOCKED", primary="BLOCKED:held")
    assert response.returncode == 1
    assert "notice_delivery" not in receipt
    assert "delivered_at" in receipt["reporting_errors"][0]


def test_signature_strips_volatile_values_but_keeps_row_and_class():
    a = nj.signature("nightly-soak", "full", "timeout 12 /tmp/a 2026-11-15T09:00:00Z id 12ab34cd-1234-5678-9012-abcdefabcdef")
    b = nj.signature("nightly-soak", "full", "timeout 44 /tmp/b 2026-11-16T09:00:00Z id abcdefab-5678-1234-9012-abcdefabcdef")
    assert a == b
    assert a != nj.signature("nightly-soak", "other", "timeout")
    assert a != nj.signature("nightly-soak", "full", "connection refused")


def test_both_seasonal_schedules_fit_and_old_times_fail(window):
    deploy = Path(nj.__file__).parents[1] / "deploy"
    config = plistlib.loads((deploy / "com.pentacle.nightly-soak.plist").read_bytes())
    assert config["StartCalendarInterval"] == {"Hour": 2, "Minute": 55}
    observed = []
    for hour, envelope in ((1, 2400), (3, 1200)):
        for month in (1, 7):
            local = datetime(2026, month, 15, hour, tzinfo=ZoneInfo("America/Chicago"))
            instant = local.astimezone(timezone.utc)
            alter(window, valid_until=instant.date().isoformat())
            assert sa.admit(window, "journey" if hour == 3 else "nightly-soak", envelope, instant) == "ADMIT"
            observed.append(instant.strftime("%H:%M"))
    assert observed == ["07:00", "06:00", "09:00", "08:00"]
    for hour, minute in ((9, 0), (0, 23)):
        instant = datetime(2026, 7, 15, hour, minute, tzinfo=ZoneInfo("America/Chicago")).astimezone(timezone.utc)
        alter(window, valid_until=instant.date().isoformat())
        assert sa.admit(window, "nightly-soak", 2400, instant) == "BLOCKED:outside_window"


@pytest.mark.parametrize("with_links", [True, False])
def test_nightly_retry_preserves_a_completed_scorecard_receipt(transports, tmp_path, with_links):
    evidence = tmp_path / "2026-11-15"
    evidence.mkdir()
    path = evidence / "receipt.json"
    item = "pentacle__prior_incident" if with_links else "none"
    receipt = {
        "job": "nightly-soak", "date": "2026-11-15", "result": "FAIL",
        "primary_error": "socket timeout", "item": item, "finalized_at": NOW,
        "report_line": f"REPORT nightly-soak date=2026-11-15 result=FAIL receipt={path} item={item}",
        "report_delivery": {"landed": True}, "reporting_errors": [],
    }
    if with_links:
        receipt["scorecard_items"] = [item]
    path.write_text(json.dumps(receipt))

    response, retried = transports("FAIL", primary="socket timeout")
    assert response.returncode == 0 and retried == receipt
    assert not (tmp_path / "calls.jsonl").exists()


@pytest.mark.parametrize("delivery_only", [True, False])
def test_nightly_delivery_attribution_preserves_the_existing_incident(transports, tmp_path, delivery_only):
    evidence = tmp_path / "2026-11-15"
    evidence.mkdir()
    target = "pentacle__prior_incident"
    checks = {"client_delivery": {"outcome": "failed", "classification": "delivery_failure",
                                  "cause_target": target}}
    if not delivery_only:
        checks["infrastructure"] = {"outcome": "failed"}
    (evidence / "receipt.json").write_text(json.dumps({"checks": checks}))

    response, receipt = transports("FAIL", primary="delivery failed")
    assert response.returncode == 0, response.stderr
    assert receipt["report_delivery"]["landed"] and receipt["notice_delivery"]["delivered_at"]
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    notice, = [args for mode, args in calls if mode == "notify"]
    assert target in notice[notice.index("--message") + 1]
    if delivery_only:
        assert receipt["item"] == target and "publisher" not in receipt
    else:
        assert receipt["item"].startswith("pentacle__nightly_soak_") and receipt["publisher"]["ok"]


def job_venv(home):
    """A stub daily-main venv that ensure_venv reuses, because its stamp matches the checkout's requirements file."""
    requirements = home / "services/chat-stream-v2/requirements.txt"
    requirements.parent.mkdir(parents=True, exist_ok=True)
    requirements.write_text("fixture\n")
    venv = home / ".pentacle/daily-main/venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("")
    (venv / ".requirements.sha256").write_text(hashlib.sha256(requirements.read_bytes()).hexdigest() + "\n")
    return venv / "bin/python"


@pytest.mark.parametrize("free_kib, expected_rc", [(62914560, 0), (62914559, 2)])
def test_daily_launcher_checks_date_and_space_after_wait(tmp_path, free_kib, expected_rc):
    launcher = Path(nj.__file__).resolve().parents[1] / "deploy/daily-main/run-daily-main.sh"
    python = job_venv(tmp_path)
    python.write_text("""#!/bin/sh
case "$1" in
  -) exit 0;;
  */nightly_journey.py) touch "$HOME/admitted";;
  */scheduled_admission.py) echo launched; echo 'source=fixture comparison=fixture profile=merge' > "$(dirname "$5")/launch";;
  *) exit 99;;
esac
""")
    python.chmod(0o755)
    config = tmp_path / "config.zsh"
    config.write_text("""CHECKOUT="$HOME"
REPOSITORY=unused
date() {
  if [[ -e "$HOME/admitted" ]]; then print 2026-11-26T00:00:01Z; else print 2026-11-25T23:59:59Z; fi
}
df() {
  print 'Filesystem 1024-blocks Used Available'
  if [[ -e "$HOME/admitted" ]]; then print "disk 999 1 $FREE_KIB"; else print 'disk 999 1 70000000'; fi
}
""")
    result = subprocess.run(["zsh", str(launcher)], text=True, capture_output=True, timeout=10,
                            env={"HOME": str(tmp_path), "DAILY_MAIN_CONFIG": str(config),
                                 "FREE_KIB": str(free_kib)})
    assert result.returncode == expected_rc, result.stderr
    runs = tmp_path / ".pentacle/daily-main/runs"
    lines = (runs.parent / "results.log").read_text().splitlines()
    assert lines == [line for line in result.stdout.splitlines() if "daily-main result=" in line]
    assert len(lines) == 1
    if expected_rc == 0:
        assert len(list(runs.glob("attempt.*"))) == 1
        assert "result=PASS" in result.stdout and "utc=2026-11-26T00:00:01Z" in result.stdout
        assert "launched" in result.stdout.splitlines()
    else:
        assert list(runs.iterdir()) == []
        assert "result=NOT_LAUNCHED reason=free_space" in result.stdout
        assert "launched" not in result.stdout.splitlines()


@pytest.mark.parametrize("envelope, expected_rc", [(10832, 2), (10850, 0)])
def test_daily_launcher_fits_full_gate_inside_supervisor(tmp_path, monkeypatch, envelope, expected_rc):
    launcher = Path(nj.__file__).resolve().parents[1] / "deploy/daily-main/run-daily-main.sh"
    python = job_venv(tmp_path)
    python.symlink_to(sys.executable)
    repo = tmp_path / "fixture"
    gate = repo / "services/chat-stream-v2/tools/run_gate.py"
    gate.parent.mkdir(parents=True)
    gate.write_text("from pathlib import Path\nPath.home().joinpath('started').touch()\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "Seed local fixture"], check=True)
    config = tmp_path / "config.zsh"
    config.write_text('sleep 0.2\nCHECKOUT="$HOME"\nREPOSITORY="$HOME/fixture"\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DAILY_MAIN_CONFIG", str(config))
    rc = sa.bounded(["zsh", str(launcher), "--execute", str(tmp_path)], envelope, tmp_path / "bound.json")
    assert rc == expected_rc
    assert (tmp_path / "started").exists() == (expected_rc == 0)


@pytest.mark.parametrize("refusal", ["not_a_venv", "unreadable_requirements"])
def test_daily_launcher_refuses_unsafe_job_venv(tmp_path, refusal):
    launcher = Path(nj.__file__).resolve().parents[1] / "deploy/daily-main/run-daily-main.sh"
    venv = job_venv(tmp_path).parents[1]
    if refusal == "not_a_venv":
        (venv / "pyvenv.cfg").unlink()
    else:
        (tmp_path / "services/chat-stream-v2/requirements.txt").unlink()
    before = sorted(venv.rglob("*"))
    config = tmp_path / "config.zsh"
    config.write_text('CHECKOUT="$HOME"\nREPOSITORY=unused\n')
    result = subprocess.run(["zsh", str(launcher)], text=True, capture_output=True, timeout=10,
                            env={"HOME": str(tmp_path), "DAILY_MAIN_CONFIG": str(config), "BASE_PYTHON": "/usr/bin/false"})
    assert result.returncode == 70, result.stderr
    assert sorted(venv.rglob("*")) == before
    assert "result=NOT_LAUNCHED reason=venv" in result.stdout


@pytest.mark.parametrize("evidence, peer_rc, expected_rc, launch", [
    ({"passed": True}, 0, 0, "source=abc123 comparison=abc123 profile=merge"),
    ({"passed": False}, 1, 1, "source=abc123 comparison=abc123 profile=merge"),
    ({"passed": False}, 0, 1, "source=abc123 comparison=abc123 profile=merge"),
    (None, 73, 2, "reason=peer_busy"),
    (None, 1, 2, "reason=peer_unavailable"),
])
def test_daily_launcher_classifies_peer_runner_by_returned_evidence(tmp_path, evidence, peer_rc, expected_rc, launch):
    launcher = Path(nj.__file__).resolve().parents[1] / "deploy/daily-main/run-daily-main.sh"
    python = job_venv(tmp_path)
    python.symlink_to(sys.executable)
    git = tmp_path / ".local/bin/git"
    git.parent.mkdir(parents=True)
    git.write_text('#!/bin/sh\ncase "$3" in rev-parse) echo abc123;; bundle) touch "$6";; esac\n')
    peer = tmp_path / ".config/pentacle-stream/gate-peer"
    peer.parent.mkdir(parents=True)
    write = "" if evidence is None else f"echo {shlex.quote(json.dumps(evidence))} > \"$5/v2-merge-evidence.json\"\n"
    peer.write_text(f'#!/bin/sh\n[ "$1 $2 $4" = "peer-1 merge abc123" ] && [ -e "$3" ] || exit 99\n{write}exit {peer_rc}\n')
    for stub in (git, peer):
        stub.chmod(0o755)
    config = tmp_path / "config.zsh"
    config.write_text('CHECKOUT="$HOME"\nREPOSITORY=unused\nRUNNER=peer-1\nGATE_PEER_TOOL_CHECKOUT="$HOME"\n')
    run = tmp_path / "run"
    run.mkdir()
    result = subprocess.run(["zsh", str(launcher), "--execute", str(run)], text=True, capture_output=True, timeout=10,
                            env={"HOME": str(tmp_path), "DAILY_MAIN_CONFIG": str(config)})
    assert result.returncode == expected_rc, result.stderr
    assert (run / "launch").read_text().strip() == launch
