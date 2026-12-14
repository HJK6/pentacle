"""A held machine can install a helper before its CLIs catch up."""
import json
import sys
import time
from types import SimpleNamespace

import pytest

from deploy import helper_release as helper
from deploy.coordinated import Invalid
from provider_accounts import AccountError, Binding
from provider_cli_maintenance import hold, hold_digest
from provider_cli_pin import check
from test_deploy_account_admission import history  # noqa: F401
from test_plain_release import PREFIX, change, clean_prior, invoke, rig  # noqa: F401

HOST = "host-a"


def freeze(ledger, *, host=HOST, provider=None, seconds=3600):
    now = time.time()
    with ledger.conn:
        ledger.conn.execute("INSERT OR REPLACE INTO v2_spawn_admission_hold"
                            "(host,held_until,reason,set_at,provider) VALUES (?,?,?,?,?)",
                            (host, now + seconds, "update helper", now, provider))
    return hold_digest(hold(ledger, host))


@pytest.fixture
def install(history, tmp_path, monkeypatch):
    _, ledger, database, _, _ = history
    with ledger.conn:
        ledger.conn.execute("UPDATE v2_account_bindings SET data=json_set(data,'$.version','codex-cli 0.100.0') "
                            "WHERE host=? AND provider='codex' AND active=1", (HOST,))
    args = SimpleNamespace(work=tmp_path / "work", target="d" * 40, label="fixture", runtime=tmp_path,
                           hosts=[HOST], command="release", dry_run=False, override_windows="update helper",
                           hold_digest=freeze(ledger))
    policy = tmp_path / "policy"
    policy.write_text(json.dumps({"enabled": True, "managed_hosts": [HOST], "executors": {
        HOST: {"script": str(tmp_path / helper.cr.HELPER), "python": sys.executable}}}))
    machines = tmp_path / "machines"
    machines.write_text(json.dumps([{"name": HOST}]))
    installer = helper.cr.load_installer(helper.SERVICE.parents[1])
    monkeypatch.setattr(helper, "environment", lambda label: (policy, machines, database))
    monkeypatch.setattr(helper, "run", lambda *a: SimpleNamespace(stdout=args.target))
    monkeypatch.setattr(helper.cr, "code_identity_at", lambda *a: "c" * 64)
    monkeypatch.setattr(helper.cr, "load_installer", lambda *a: installer)
    monkeypatch.setattr(installer, "_archive", lambda *a, **k: {"archive_sha256": "b" * 64})
    monkeypatch.setattr(installer, "_remote", lambda *a, **k: "")
    monkeypatch.setattr(installer, "stage_helper_source", lambda *a: str(tmp_path / args.target))
    calls = []
    monkeypatch.setattr(installer, "verify_helper_source", lambda *a: calls.append("source"))
    closure = {"identity": "c" * 64, "python": sys.executable}

    def remote(self, target, argv):
        calls.append(argv[1] if argv[1] == "-I" else argv[2])
        if argv[1] == "-I":
            return closure
        raise AccountError("provider_cli_pin_mismatch")

    monkeypatch.setattr(helper.cr.Runtime, "remote_json", remote)
    monkeypatch.setattr(helper, "plain", lambda *a, **k: 0)
    return SimpleNamespace(args=args, policy=policy, before=policy.read_bytes(), ledger=ledger,
                           calls=calls, closure=closure, installer=installer)


@pytest.mark.parametrize("dry_run", [False, True])
def test_held_install_leaves_cli_verification_pending(install, dry_run):
    args = install.args
    args.dry_run = dry_run
    before = list(install.ledger.conn.iterdump())
    assert helper.release(args) == 0
    assert install.calls == ["source", "-I"]
    state = helper.read(args.work / "state.json")
    assert state["hosts"][HOST]["proof"]["artifacts"] == []
    assert state["hold_digest"] == args.hold_digest and state["cli_verification"] == "pending"
    assert (install.policy.read_bytes() == install.before) == dry_run
    assert list(install.ledger.conn.iterdump()) == before
    row = install.ledger.conn.execute("SELECT data FROM v2_account_bindings WHERE host=? AND provider='codex' AND active=1", (HOST,)).fetchone()
    with pytest.raises(AccountError, match="provider_cli_pin_mismatch"):
        check(install.ledger, Binding(**json.loads(row[0])))


def test_unheld_release_still_verifies_cli(install):
    install.args.hold_digest = None
    with install.ledger.conn:
        install.ledger.conn.execute("DELETE FROM v2_spawn_admission_hold")
    assert helper.release(install.args) == 3
    assert install.calls == ["source", "-I", "verify-artifact"]
    assert install.policy.read_bytes() == install.before


@pytest.mark.parametrize("failure", ["identity", "python", "source", "lost", "replaced", "default", "restart"])
def test_bad_helper_or_lost_hold_keeps_prior(install, monkeypatch, failure):
    if failure in ("identity", "python"):
        install.closure[failure] = "unexpected"
    elif failure == "source":
        def refuse(*args):
            raise Invalid("bad archive")
        monkeypatch.setattr(install.installer, "verify_helper_source", refuse)
    elif failure == "restart":
        monkeypatch.setattr(helper, "plain", lambda *a, dry_run=False, **k: 0 if dry_run else 2)
    else:
        def drift(*args):
            if failure == "default":
                install.ledger.set_default(host=HOST, provider="codex", alias="spare")
            elif failure == "replaced":
                freeze(install.ledger, seconds=7200)
            else:
                with install.ledger.conn:
                    install.ledger.conn.execute("DELETE FROM v2_spawn_admission_hold")
        monkeypatch.setattr(install.installer, "verify_helper_source", drift)
    assert helper.release(install.args) == (2 if failure == "restart" else 3)
    assert install.policy.read_bytes() == install.before


@pytest.mark.parametrize("case", ["absent", "wrong", "expired", "short", "permanent", "scoped", "other", "multiple", "implicit"])
def test_requires_one_matching_host_hold(install, case):
    args = install.args
    if case == "absent":
        with install.ledger.conn:
            install.ledger.conn.execute("DELETE FROM v2_spawn_admission_hold")
    elif case == "wrong":
        args.hold_digest = "0" * 64
    elif case in ("expired", "short"):
        args.hold_digest = freeze(install.ledger, seconds=-1 if case == "expired" else 10)
    elif case == "permanent":
        args.hold_digest = freeze(install.ledger, seconds=8 * 86400)
    elif case == "scoped":
        args.hold_digest = freeze(install.ledger, provider="codex")
    elif case == "other":
        freeze(install.ledger, host="host-b")
    else:
        args.hosts = None if case == "implicit" else [HOST, "host-b"]
    assert helper.release(args) == 2
    assert not install.calls and install.policy.read_bytes() == install.before


@pytest.mark.parametrize("windows", ["owned", "clear", "owned_plus_lease", "owned_plus_screen", "other_row",
                                    "changed_row", "two_rows", "unsupported", "unreachable"])
def test_restart_requires_exactly_the_reviewed_window(rig, tmp_path, windows):
    env, rt, state, shas = rig
    records = tmp_path / "records"
    records.mkdir()
    env[PREFIX + "RECORD_DIR"] = str(records)
    env[PREFIX + "ONLY_WINDOW"] = json.dumps({"host": HOST, "held_until": 1797248425.5, "reason": "owned hold"})
    change(state, windows=windows)
    result = invoke(env, shas["target"], "--override-windows", "update helper")
    if windows == "owned":
        assert result.returncode == 0 and "RELEASED" in result.stdout
    else:
        assert result.returncode == 2, result
        clean_prior(rt, state, shas["prior"])


def test_plain_gets_the_window_only_from_the_wrapper(monkeypatch):
    seen = []
    key = PREFIX + "ONLY_WINDOW"
    monkeypatch.setenv(key, "inherited")
    monkeypatch.setattr(helper.subprocess, "Popen",
                        lambda argv, env: seen.append(env.get(key)) or SimpleNamespace(wait=lambda: 0))
    row = {"host": HOST, "held_until": 1234, "reason": "fixture"}
    helper.plain(SimpleNamespace(target="a" * 40, owned_window=row, override_windows="update"))
    helper.plain(SimpleNamespace(target="a" * 40))
    assert json.loads(seen[0]) == row and seen[1] is None


def test_rehearse_has_no_hold_option(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["helper_release", "rehearse", "a" * 40, "--work", str(tmp_path),
                                     "--hosts", HOST, "--hold-digest", "b" * 64])
    with pytest.raises(SystemExit):
        helper.main()
    assert "unrecognized arguments: --hold-digest" in capsys.readouterr().err


def test_held_release_passes_the_same_ledger_window_twice(install, monkeypatch):
    seen = []
    monkeypatch.setattr(helper, "plain", lambda args, **kwargs: seen.append(args.owned_window) or 0)
    assert helper.release(install.args) == 0
    row = hold(install.ledger, HOST)
    assert seen == [{key: row[key] for key in ("host", "held_until", "reason")}] * 2
