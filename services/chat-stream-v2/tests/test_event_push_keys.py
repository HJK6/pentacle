"""Event-push keys load in process from a reference; no value reaches env, argv, logs or kv.

Every key here is made up. See deploy/satellite/README.md §0.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import plistlib
import secrets
import sys
import time
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_DIR))

import event_push  # noqa: E402
import push_keys  # noqa: E402
from event_push import EventPush  # noqa: E402
from machine_stats import WIRE_VERSION as STATS_WIRE_VERSION  # noqa: E402
from satellite import SatelliteConfig  # noqa: E402
from store import Store  # noqa: E402

DEPLOY = SERVICE_DIR / "deploy"
SHA = "a" * 40


def _made_up() -> str:
    return "fixture-" + secrets.token_hex(16)


def _key_file(folder: Path, name: str, value: str, *, mode: int = 0o600, folder_mode: int = 0o700) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(folder_mode)
    path = folder / name
    path.write_text(value + "\n")
    path.chmod(mode)
    return f"file:{path}"


def _refs(secret: str, hosts: dict[str, str]) -> str:
    return json.dumps({"secret": secret, "host_secret": hosts})


def _stats(value: str) -> dict:
    return {"request_id": "r", "push_secret": value, "host": "census", "wire_version": STATS_WIRE_VERSION,
            "satellite_sha": SHA}


def _proof(host: str, key: str) -> dict:
    message = EventPush._host_proof_message(host, SHA, 7)
    return {"host": host, "satellite_sha": SHA, "satellite_pid": 7,
            "source_host_proof": hmac.new(key.encode(), message, hashlib.sha256).hexdigest()}


async def _with_store(tmp_path: Path, body):
    store = Store(str(tmp_path / "sessions.db"))
    store.start()
    try:
        return await body(store)
    finally:
        store.stop()


def _db_bytes(tmp_path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in tmp_path.glob("sessions.db*"))


@pytest.fixture(autouse=True)
def _no_key_state_reuse(monkeypatch):
    monkeypatch.setattr(event_push, "KEY_STATE_TTL_S", 0.0)


# -- coordinator -------------------------------------------------------------


def test_literal_kv_rows_are_refused_not_used(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    bearer, host_key = _made_up(), _made_up()

    ref = _key_file(tmp_path / "k", "b", _made_up())

    async def body(store):
        await store.put("event_push.secret", bearer)
        await store.put("event_push.host_secret.worker-one", host_key)
        await store.put("event_push.key_refs", _refs(ref, {"worker-one": _key_file(tmp_path / "k", "h", _made_up())}))
        ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
        reply = await ep.handle_host_stats(_stats(bearer))
        assert reply["error"] == "event_push_unconfigured"
        assert await ep._authenticate_source_host(_proof("worker-one", host_key)) is None

    with caplog.at_level(logging.ERROR):
        asyncio.run(_with_store(tmp_path, body))
    assert "kv event_push.secret" in caplog.text and "kv event_push.host_secret.worker-one" in caplog.text
    assert bearer not in caplog.text and host_key not in caplog.text


def test_value_variables_in_coordinator_env_are_refused(tmp_path, monkeypatch, caplog):
    bearer = _made_up()
    monkeypatch.setenv("PENTACLE_EVENT_PUSH_SECRET", bearer)

    async def body(store):
        ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
        assert (await ep.handle_host_stats(_stats(bearer)))["error"] == "event_push_unconfigured"

    with caplog.at_level(logging.ERROR):
        asyncio.run(_with_store(tmp_path, body))
    assert "env PENTACLE_EVENT_PUSH_SECRET" in caplog.text and bearer not in caplog.text


def test_one_reference_row_switches_all_three_and_retires_the_old(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_HOST_SECRET", raising=False)
    keys = tmp_path / "keys"
    old = {"b": _made_up(), "a": _made_up(), "m": _made_up()}
    new = {"b": _made_up(), "a": _made_up(), "m": _made_up()}
    old_row = _refs(_key_file(keys, "b1", old["b"]), {"worker-one": _key_file(keys, "a1", old["a"]),
                                                       "worker-two": _key_file(keys, "m1", old["m"])})
    new_row = _refs(_key_file(keys, "b2", new["b"]), {"worker-one": _key_file(keys, "a2", new["a"]),
                                                       "worker-two": _key_file(keys, "m2", new["m"])})

    async def body(store):
        ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
        await store.put("event_push.key_refs", old_row)
        assert (await ep.handle_host_stats(_stats(old["b"])))["error"] == "bad_stats"  # past auth
        assert await ep._authenticate_source_host(_proof("worker-two", old["m"])) == "worker-two"
        await store.put("event_push.key_refs", new_row)  # no restart
        assert (await ep.handle_host_stats(_stats(old["b"])))["error"] == "unauthorized"
        assert (await ep.handle_host_stats(_stats(new["b"])))["error"] == "bad_stats"
        for host, short in (("worker-one", "a"), ("worker-two", "m")):
            assert await ep._authenticate_source_host(_proof(host, old[short])) is None
            assert await ep._authenticate_source_host(_proof(host, new[short])) == host
        assert not set(old.values()) & set(ep._resolved_keys.values())

    asyncio.run(_with_store(tmp_path, body))


def test_without_a_wired_key_loader_every_push_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    bearer = _made_up()

    async def body(store):
        await store.put("event_push.key_refs", _refs(_key_file(tmp_path / "k", "b", bearer), {}))
        ep = EventPush(store, None, None, recent_limit=20)
        assert (await ep.handle_host_stats(_stats(bearer)))["error"] == "event_push_unconfigured"

    asyncio.run(_with_store(tmp_path, body))


def test_daemon_wires_the_key_loader():
    import ast
    tree = ast.parse((SERVICE_DIR / "main.py").read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "EventPush"]
    assert any(k.arg == "keys" and getattr(k.value, "id", "") == "push_keys" for c in calls for k in c.keywords)


def test_reference_row_must_name_three_distinct_well_formed_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    ref = _key_file(tmp_path / "k", "b", _made_up())
    bad_rows = [
        "not json", json.dumps({"secret": ref}),
        _refs(ref, {"worker-two": ref}),                       # one key reused
        _refs(_made_up(), {}),                             # a value where a name belongs
        _refs("file:relative/path", {}), _refs("ssm:no-leading-slash", {}),
        _refs("ssm:/pentacle/event_push/secret", {}),        # SSM without a pinned version
    ]

    async def body(store):
        ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
        for row in bad_rows:
            await store.put("event_push.key_refs", row)
            assert await ep._secret() is None, row

    asyncio.run(_with_store(tmp_path, body))


def test_ssm_reference_reads_securestring_in_process(monkeypatch):
    calls = []
    value = _made_up()

    class Client:
        def get_parameter(self, **kwargs):
            calls.append(kwargs)
            return {"Parameter": {"Value": value}}

    import boto3
    monkeypatch.setattr(boto3, "client", lambda service, **_: Client())
    assert push_keys.load("ssm:/pentacle/event_push/secret:3", role="bearer") == value
    assert calls == [{"Name": "/pentacle/event_push/secret:3", "WithDecryption": True}]

    class Failing:
        def get_parameter(self, **kwargs):
            raise RuntimeError(f"library text quoting {value}")

    monkeypatch.setattr(boto3, "client", lambda service, **_: Failing())
    with pytest.raises(push_keys.PushKeyError) as caught:
        push_keys.load("ssm:/pentacle/event_push/secret", role="bearer")
    assert value not in str(caught.value) and caught.value.__cause__ is None


@pytest.mark.parametrize("mode,folder_mode", [(0o644, 0o700), (0o600, 0o755), (0o640, 0o700)])
def test_key_file_must_be_owner_only(tmp_path, mode, folder_mode):
    value = _made_up()
    ref = _key_file(tmp_path / "k", "key", value, mode=mode, folder_mode=folder_mode)
    with pytest.raises(push_keys.PushKeyError) as caught:
        push_keys.load(ref, role="bearer")
    assert value not in str(caught.value) and str(tmp_path) not in str(caught.value)


def test_key_file_symlink_and_pasted_value_are_refused(tmp_path):
    value = _made_up()
    ref = _key_file(tmp_path / "k", "key", value)
    link = tmp_path / "k" / "link"
    link.symlink_to(tmp_path / "k" / "key")
    with pytest.raises(push_keys.PushKeyError):
        push_keys.load(f"file:{link}", role="bearer")
    with pytest.raises(push_keys.PushKeyError) as caught:
        push_keys.load(value, role="bearer")
    assert value not in str(caught.value)
    assert push_keys.load(ref, role="bearer") == value


# -- satellite ---------------------------------------------------------------


def test_satellite_refuses_value_variables_and_loads_references(tmp_path):
    bearer, host_key = _made_up(), _made_up()
    env = {"PENTACLE_SATELLITE_HOST": "worker-two",
           "PENTACLE_EVENT_PUSH_SECRET_REF": _key_file(tmp_path / "k", "b", bearer),
           "PENTACLE_EVENT_PUSH_HOST_SECRET_REF": _key_file(tmp_path / "k", "h", host_key)}
    cfg = SatelliteConfig.from_env(env)
    assert (cfg.push_secret, cfg.host_secret) == ("", "")
    loaded = cfg.load_keys(env)
    assert (loaded.push_secret, loaded.host_secret) == (bearer, host_key)
    for name in ("PENTACLE_EVENT_PUSH_SECRET", "PENTACLE_EVENT_PUSH_HOST_SECRET"):
        legacy = {**env, name: bearer}
        assert SatelliteConfig.from_env(legacy).push_secret == ""
        with pytest.raises(push_keys.PushKeyError) as caught:
            SatelliteConfig.from_env(legacy).load_keys(legacy)
        assert name in str(caught.value) and bearer not in str(caught.value)
    with pytest.raises(push_keys.PushKeyError):
        SatelliteConfig.from_env({"PENTACLE_SATELLITE_HOST": "worker-two"}).load_keys({})
    unpinned = {**env, "PENTACLE_EVENT_PUSH_SECRET_REF": "ssm:/pentacle/event_push/secret"}
    with pytest.raises(push_keys.PushKeyError, match="must name a version"):
        SatelliteConfig.from_env(unpinned).load_keys(unpinned)


def test_satellite_refusal_shows_at_start_in_its_log(tmp_path):
    import subprocess
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PENTACLE_SATELLITE_HOST": "worker-two",
           "PENTACLE_SATELLITE_WS": "ws://127.0.0.1:9", "PENTACLE_EVENT_PUSH_SECRET_REF": "ssm:/pentacle/event_push/secret",
           "PENTACLE_EVENT_PUSH_HOST_SECRET_REF": _key_file(tmp_path / "k", "h", _made_up())}
    done = subprocess.run([sys.executable, str(SERVICE_DIR / "satellite.py")], env=env, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 2
    assert "refusing to start: bearer: the SSM reference must name a version" in done.stderr + done.stdout


def test_launchers_carry_no_key_value_or_env_file():
    plist = plistlib.loads((DEPLOY / "satellite" / "com.pentacle.satellite.plist").read_bytes())
    assert plist["ProgramArguments"][0].endswith("/.venv/bin/python")
    assert not any("bash" in a or "set -a" in a or "satellite.env" in a for a in plist["ProgramArguments"])
    env = plist["EnvironmentVariables"]
    assert not set(env) & set(push_keys.LITERAL_ENV)
    # Both launchers carry the exact staged versions, filled from the refs file.
    assert (env["PENTACLE_EVENT_PUSH_SECRET_REF"], env["PENTACLE_EVENT_PUSH_HOST_SECRET_REF"]) == (
        "__PUSH_SECRET_REF__", "__HOST_SECRET_REF__")
    unit = (DEPLOY / "satellite" / "pentacle-satellite.service").read_text()
    directives = [line for line in unit.splitlines() if line and not line.startswith("#")]
    assert "Environment=PENTACLE_EVENT_PUSH_SECRET_REF=__PUSH_SECRET_REF__" in directives
    assert "Environment=PENTACLE_EVENT_PUSH_HOST_SECRET_REF=__HOST_SECRET_REF__" in directives
    assert not any(line.startswith("EnvironmentFile") for line in directives)
    assert not any(f"{name}=" in line for line in directives for name in push_keys.LITERAL_ENV)
    daemon = plistlib.loads((DEPLOY / "daemon" / "com.pentacle.chat-streamd-v2.plist").read_text()
                            .replace("__PENTACLE_PROGRAM_ARGUMENTS__", "").encode())
    assert not any("SECRET" in key for key in daemon.get("EnvironmentVariables", {}))


# -- switch tool -------------------------------------------------------------


def _run_tool(command, db, refs_path):
    from tools import event_push_keys
    return asyncio.run(event_push_keys.run(command, str(db), str(refs_path)))


def test_switch_tool_checks_switches_and_proves_old_keys_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_HOST_SECRET", raising=False)
    old = {"secret": _made_up(), "worker-one": _made_up(), "worker-two": _made_up()}
    new = {"secret": _made_up(), "worker-one": _made_up(), "worker-two": _made_up()}

    async def seed(store):
        await store.put("event_push.secret", old["secret"])
        await store.put("event_push.host_secret.worker-one", old["worker-one"])
        await store.put("event_push.host_secret.worker-two", old["worker-two"])
        await store.put("unrelated.setting", "kept")

    asyncio.run(_with_store(tmp_path, seed))
    keys = tmp_path / "keys"
    refs_path = tmp_path / "refs.json"
    refs_path.write_text(_refs(_key_file(keys, "s", new["secret"]),
                               {h: _key_file(keys, h, new[h]) for h in ("worker-one", "worker-two")}))
    db = tmp_path / "sessions.db"
    code, report = _run_tool("check", db, refs_path)
    assert code == 0 and report["ready"] and report["retired_rows"] == [
        "event_push.host_secret.worker-one", "event_push.host_secret.worker-two", "event_push.secret"]
    code, report = _run_tool("switch", db, refs_path)
    assert code == 0, report
    assert report["probe"] == {
        "new_bearer_admitted": True, "old_bearer_refused_unauthorized": True,
        "new_proof_admitted.worker-one": True, "new_proof_admitted.worker-two": True,
        "old_proof_refused_unauthorized_source_host.worker-one": True,
        "old_proof_refused_unauthorized_source_host.worker-two": True,
    }
    assert report["wal_truncated"] is True and report["held"] is True
    # A retry has no retired rows left, so it cannot repeat the old-key checks and is refused.
    retry_code, retry = _run_tool("switch", db, refs_path)
    assert retry_code == 2 and retry["old_keys_present"] is False and "switched" not in retry
    text = json.dumps(report) + json.dumps(retry)
    data = _db_bytes(tmp_path)
    for value in [*old.values(), *new.values()]:
        assert value not in text
        assert value.encode() not in data  # freed cells zeroed, WAL truncated

    async def readback(store):
        assert await store.get("unrelated.setting") == "kept"
        return (await store.get("event_push.key_refs"), await store.submit(event_push_keys._retired_names),
                await store.get("event_push.hold"))

    from tools import event_push_keys
    row, literals, hold = asyncio.run(_with_store(tmp_path, readback))
    assert literals == [] and json.loads(row) == json.loads(refs_path.read_text()) and hold


def test_switch_needs_every_old_key_before_it_writes(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)

    async def seed(store):
        await store.put("event_push.secret", _made_up())  # worker-one's old proof key is missing

    asyncio.run(_with_store(tmp_path, seed))
    refs_path = tmp_path / "refs.json"
    keys = tmp_path / "keys"
    refs_path.write_text(_refs(_key_file(keys, "s", _made_up()), {"worker-one": _key_file(keys, "a", _made_up())}))
    code, report = _run_tool("switch", tmp_path / "sessions.db", refs_path)
    assert code == 2 and report["old_keys_present"] is False and "probe" not in report and "switched" not in report

    async def untouched(store):
        return await store.get("event_push.key_refs"), await store.get("event_push.hold")

    assert asyncio.run(_with_store(tmp_path, untouched)) == (None, None)


def test_hold_refuses_every_push_across_restart_until_open(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_HOST_SECRET", raising=False)
    from tools import event_push_keys
    keys = tmp_path / "keys"
    bearer, proof = _made_up(), _made_up()
    row = _refs(_key_file(keys, "s", bearer), {"worker-one": _key_file(keys, "a", proof)})
    refs_path = tmp_path / "refs.json"
    refs_path.write_text(row)
    log_path = tmp_path / "daemon.log"

    async def held(store):
        await store.put("event_push.key_refs", row)
        await store.put("event_push.hold", "key switch")
        for _restart in range(2):  # a fresh daemon reads the same hold
            ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
            with caplog.at_level(logging.INFO, logger=event_push.log.name):
                report = await ep.report_key_state()
            assert report["held"] is True and report["bearer"] == "loaded" and report["host.worker-one"] == "loaded"
            assert (await ep.handle_host_stats(_stats(bearer)))["error"] == "event_push_held"
            assert (await ep.handle_push({"request_id": "r", "push_secret": bearer, "host": "worker-one",
                                          **_proof("worker-one", proof)}))["error"] == "event_push_held"
        assert await store.get("event_push.runtime.worker-one") is None  # a held push records nothing

    asyncio.run(_with_store(tmp_path, held))
    log_path.write_text(caplog.text)
    assert bearer not in caplog.text and proof not in caplog.text
    db = str(tmp_path / "sessions.db")
    # Without the daemon's own line for the serving pid, the hold stays.
    code, report = asyncio.run(event_push_keys.run("open", db, str(refs_path), log_path=str(log_path), pid=os.getpid() + 1))
    assert code == 1 and report["daemon_line_found"] is False
    code, report = asyncio.run(event_push_keys.run("open", db, str(refs_path), log_path=str(log_path), pid=os.getpid()))
    assert code == 0 and report["opened"] is True

    async def admitted(store):
        assert await store.get("event_push.hold") is None
        ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
        assert (await ep.handle_host_stats(_stats(bearer)))["error"] == "bad_stats"  # past the bearer gate

    asyncio.run(_with_store(tmp_path, admitted))


def test_open_refuses_when_the_daemon_could_not_load_a_key(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    from tools import event_push_keys
    keys = tmp_path / "keys"
    row = _refs(_key_file(keys, "s", _made_up()), {"worker-one": f"file:{keys}/missing"})
    refs_path = tmp_path / "refs.json"
    refs_path.write_text(row)

    async def start(store):
        await store.put("event_push.key_refs", row)
        await store.put("event_push.hold", "key switch")
        with caplog.at_level(logging.INFO, logger=event_push.log.name):
            return await EventPush(store, None, None, recent_limit=20, keys=push_keys).report_key_state()

    report = asyncio.run(_with_store(tmp_path, start))
    assert report["host.worker-one"] == "unreadable"
    lines = [r for r in caplog.records if r.getMessage().startswith("event.push keys:")]
    assert lines and lines[-1].levelno == logging.ERROR  # refused at start, before any traffic
    (tmp_path / "daemon.log").write_text(caplog.text)
    code, report = asyncio.run(event_push_keys.run("open", str(tmp_path / "sessions.db"), str(refs_path),
                                                   log_path=str(tmp_path / "daemon.log"), pid=os.getpid()))
    assert code == 1 and report["daemon_loaded_all"] is False


def test_daemon_checks_keys_at_start():
    import ast
    tree = ast.parse((SERVICE_DIR / "main.py").read_text())
    assert any(isinstance(n, ast.Attribute) and n.attr == "report_key_state"
               and getattr(n.value, "id", "") == "event_push" for n in ast.walk(tree))


def test_launcher_lines_pin_the_staged_versions(tmp_path):
    from tools import event_push_keys
    refs_path = tmp_path / "refs.json"
    refs_path.write_text(json.dumps({"secret": "ssm:/pentacle/event_push/secret:7",
                                     "host_secret": {"worker-one": "ssm:/pentacle/event_push/host_secret/worker-one:7",
                                                     "worker-two": "ssm:/pentacle/event_push/host_secret/worker-two:9"}}))
    assert event_push_keys.launcher(str(refs_path), "worker-two") == (0, [
        "PENTACLE_EVENT_PUSH_SECRET_REF=ssm:/pentacle/event_push/secret:7",
        "PENTACLE_EVENT_PUSH_HOST_SECRET_REF=ssm:/pentacle/event_push/host_secret/worker-two:9"])
    assert event_push_keys.launcher(str(refs_path), "worker-three") == (2, [])


def test_dummy_parameter_stage_check_delete(tmp_path):
    from tools import event_push_keys
    stored, deleted = {}, []

    class Ssm:
        def write_parameter(self, name, value):
            stored[name] = value
            return 1

        def read_parameter(self, name):
            return stored[name.rsplit(":", 1)[0]]

        def delete(self, name, field_id):
            deleted.append(f"/pentacle/{name}/{field_id}")

    out = tmp_path / "dummy.ref"
    code, report = event_push_keys.dummy("dummy-stage", out=str(out), ssm=Ssm())
    assert code == 0 and out.read_text().strip() == "ssm:/pentacle/event_push_dummy/secret:1"
    code, report = event_push_keys.dummy("dummy-check", ref=out.read_text().strip(), ssm=Ssm())
    assert (code, report) == (0, {"command": "dummy-check", "loads": True})
    assert event_push_keys.dummy("dummy-stage", out=str(out), ssm=Ssm())[0] == 2  # never twice
    assert event_push_keys.dummy("dummy-delete", ssm=Ssm())[0] == 0 and deleted == ["/pentacle/event_push_dummy/secret"]
    assert not any(v in json.dumps(report) + out.read_text() for v in stored.values())


def test_stage_writes_fresh_securestrings_and_a_pinned_refs_file(tmp_path, capsys):
    from tools import event_push_keys
    written = {}

    class Ssm:
        def write_parameter(self, name, value):
            written[name] = value
            return 4

    refs_path = tmp_path / "refs.json"
    code, report = event_push_keys.stage(["worker-one", "worker-two"], str(refs_path), ssm=Ssm())
    assert code == 0 and set(written) == {"/pentacle/event_push/secret", "/pentacle/event_push/host_secret/worker-one",
                                          "/pentacle/event_push/host_secret/worker-two"}
    assert len(set(written.values())) == 3 and all(len(v) == 64 for v in written.values())
    assert json.loads(refs_path.read_text()) == {
        "secret": "ssm:/pentacle/event_push/secret:4",
        "host_secret": {"worker-one": "ssm:/pentacle/event_push/host_secret/worker-one:4",
                        "worker-two": "ssm:/pentacle/event_push/host_secret/worker-two:4"}}
    text = json.dumps(report) + refs_path.read_text()
    assert not any(v in text for v in written.values())
    assert event_push_keys.stage(["worker-two"], str(refs_path), ssm=Ssm())[0] == 2  # never overwrites a refs file


def test_switch_tool_refuses_a_new_key_equal_to_a_retired_one(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    reused = _made_up()

    async def seed(store):
        await store.put("event_push.secret", reused)

    asyncio.run(_with_store(tmp_path, seed))
    refs_path = tmp_path / "refs.json"
    refs_path.write_text(_refs(_key_file(tmp_path / "k", "s", reused), {}))
    code, report = _run_tool("switch", tmp_path / "sessions.db", refs_path)
    assert code == 1 and report["new_differs_from_retired"] is False and "switched" not in report


# -- census: no made-up value in env, argv, logs or kv ------------------------


def test_census_real_satellite_and_coordinator_leave_no_value_outside_memory(tmp_path, monkeypatch, caplog):
    websockets = pytest.importorskip("websockets")
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_HOST_SECRET", raising=False)
    bearer, host_key, broken = _made_up(), _made_up(), _made_up()
    keys = tmp_path / "home" / ".config" / "pentacle" / "event_push"
    bearer_ref = _key_file(keys, "secret", bearer)
    host_ref = _key_file(keys, "host", host_key)
    # A child the satellite runs inherits its environment and gets its argv: record both.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    census = tmp_path / "children.txt"
    (fake_bin / "tmux").write_text(f'#!/bin/sh\n{{ env; echo "ARGV $*"; }} >> "{census}"\nexit 1\n')
    (fake_bin / "tmux").chmod(0o755)
    frames: list[dict] = []

    async def scenario():
        async def handler(ws):
            async for raw in ws:
                msg = json.loads(raw)
                frames.append(msg)
                await ws.send(json.dumps({"type": f"{msg.get('type')}.error",
                                          "request_id": msg.get("request_id"), "error": "unauthorized"}))

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            env = {"PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
                   "TMUX_TMPDIR": str(tmp_path), "PENTACLE_SATELLITE_HOST": "census-host",
                   "PENTACLE_SATELLITE_WS": f"ws://127.0.0.1:{port}", "PENTACLE_SATELLITE_NO_AUTOUPDATE": "1",
                   "PENTACLE_SATELLITE_INTERVAL_S": "0.2", "PENTACLE_SATELLITE_FIRST_DELAY_S": "0",
                   "PENTACLE_EVENT_PUSH_SECRET_REF": bearer_ref, "PENTACLE_EVENT_PUSH_HOST_SECRET_REF": host_ref}
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(SERVICE_DIR / "satellite.py"), cwd=str(SERVICE_DIR), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not (frames and census.exists()):
                await asyncio.sleep(0.2)
            await asyncio.sleep(0.5)
            proc_views = b""
            for name in ("environ", "cmdline"):
                path = Path(f"/proc/{proc.pid}/{name}")
                if path.exists():
                    proc_views += path.read_bytes()
            proc.terminate()
            out, err = await proc.communicate()
            return out + err + proc_views

        # Coordinator side, same values: admit, refuse, and fail one load whose file holds a value.

    satellite_output = asyncio.run(scenario())

    async def coordinator(store):
        await store.put("event_push.key_refs", _refs(bearer_ref, {"census-host": host_ref}))
        ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
        assert (await ep.handle_host_stats(_stats(bearer)))["error"] == "bad_stats"
        assert (await ep.handle_host_stats(_stats(_made_up())))["error"] == "unauthorized"
        assert await ep._authenticate_source_host(_proof("census-host", host_key)) == "census-host"
        await store.put("event_push.key_refs", _refs(
            _key_file(tmp_path / "loose", "b", broken, mode=0o644), {"census-host": host_ref}))
        assert (await ep.handle_host_stats(_stats(broken)))["error"] == "event_push_unconfigured"

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_with_store(tmp_path, coordinator))

    # Positive controls: the satellite loaded the key and ran children; the census saw its settings.
    assert frames and frames[0]["push_secret"] == bearer
    children = census.read_text()
    assert "PENTACLE_SATELLITE_HOST=census-host" in children and "ARGV list-panes" in children
    places = {"child env and argv": children.encode(), "satellite output and /proc": satellite_output,
              "coordinator logs": caplog.text.encode(), "kv and db files": _db_bytes(tmp_path),
              "test process env": "\0".join(f"{k}={v}" for k, v in os.environ.items()).encode()}
    for value in (bearer, host_key, broken):
        for place, data in places.items():
            assert value.encode() not in data, place


# -- pin order rehearsal (fakes: clock, satellites, keys) ---------------------


def test_pin_order_rehearsal_with_hold_open_and_restart_during_the_wait(tmp_path, monkeypatch, caplog):
    """The window's order, ruling-2 point 3: let stopped observations expire, switch (hold on),
    release (the pin step refuses before writing, pin stays P), daemon attests, open, the required
    satellite at M with auto-update off (mismatched pushes count as observations), stage the pin, read it
    back, restart it during the wait. A second branch without the restart times out with
    the pin staged, to be read back before any retry."""
    from tools import event_push_keys, event_push_pin
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_SECRET", raising=False)
    monkeypatch.delenv("PENTACLE_EVENT_PUSH_HOST_SECRET", raising=False)
    monkeypatch.setattr(event_push_pin, "SATELLITE_HOSTS", ("worker-one",))
    monkeypatch.setattr(event_push_pin, "OPTIONAL_SATELLITE_HOSTS", ())
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    prior, target = "1" * 40, "2" * 40
    old = {"secret": _made_up(), "worker-one": _made_up()}
    new = {"secret": _made_up(), "worker-one": _made_up()}
    keys = tmp_path / "keys"
    refs_path = tmp_path / "refs.json"
    refs_path.write_text(_refs(_key_file(keys, "s", new["secret"]), {"worker-one": _key_file(keys, "a", new["worker-one"])}))
    db = str(tmp_path / "sessions.db")

    def frame(sha: str, incarnation: str, pid: int) -> dict:
        message = EventPush._host_proof_message("worker-one", sha, pid)
        return {"request_id": incarnation, "push_secret": new["secret"], "host": "worker-one", "events": [],
                "satellite_sha": sha, "satellite_pid": pid, "satellite_incarnation": incarnation,
                "source_host_proof": hmac.new(new["worker-one"].encode(), message, hashlib.sha256).hexdigest()}

    async def before(store):
        await store.put("event_push.target_sha", prior)
        await store.put("event_push.secret", old["secret"])
        await store.put("event_push.host_secret.worker-one", old["worker-one"])
        await store.put("event_push.runtime.worker-one", json.dumps(  # last push before it was stopped
            {"sha": prior, "pid": 5, "incarnation": "old-boot", "admitted": True, "observed_at": "t0",
             "observed_at_epoch": clock[0], "recovery_gaps": []}))
        clock[0] += 30
        assert (await event_push_pin._participants(store))[0]["online"]  # still eligible: too early to release
        clock[0] += 31
        with pytest.raises(ValueError, match="no runtime observation in the last 60 s"):
            await event_push_pin._participants(store)  # the release's pin step refuses before writing (exit 8)
        assert await store.get("event_push.target_sha") == prior  # read back: pin still P

    asyncio.run(_with_store(tmp_path, before))
    code, report = asyncio.run(event_push_keys.run("switch", db, str(refs_path)))
    assert code == 0 and report["held"] and all(report["probe"].values())

    async def window(store, *, restart: bool):
        ep = EventPush(store, None, None, recent_limit=20, keys=push_keys)
        with caplog.at_level(logging.INFO, logger=event_push.log.name):
            await ep.report_key_state()  # the daemon's start line
        assert (await ep.handle_push(frame(target, "boot-1", 11)))["error"] == "event_push_held"
        (tmp_path / "daemon.log").write_text(caplog.text)
        opened = await event_push_keys.run("open", db, str(refs_path), log_path=str(tmp_path / "daemon.log"),
                                           pid=os.getpid())
        assert opened[0] == 0, opened
        ep._key_state = None
        # The required satellite at M, auto-update off: refused as mismatched, but observed.
        reply = await ep.handle_push(frame(target, "boot-1", 11))
        assert reply["error"] == "satellite_version_mismatch"
        participants = await event_push_pin._participants(store)
        assert participants[0]["online"] and participants[0]["previous_incarnation"] == "boot-1"
        since = time.time()
        await store.stage_event_push_target_sha(target)
        assert await store.get("event_push.target_sha") == target  # confirm the pin reads M before the restart
        deadline = asyncio.get_running_loop().time() + 2.0

        async def restarted():
            await asyncio.sleep(0.05)
            clock[0] += 1
            assert (await ep.handle_push(frame(target, "boot-2", 12)))["type"] == "event.push.ok"

        if not restart:
            with pytest.raises(RuntimeError, match="activation deadline"):
                await event_push_pin._observe(store, participants, target, since,
                                              asyncio.get_running_loop().time() + 0.3, useful=False)
            return await store.get("event_push.target_sha")  # exit 8: read back before any retry
        task = asyncio.create_task(restarted())
        observed = await event_push_pin._observe(store, participants, target, since, deadline, useful=False)
        await task
        return observed["worker-one"]["ready"]

    async def first(store):
        return await window(store, restart=True)

    assert asyncio.run(_with_store(tmp_path, first)) is True

    # Second branch, from the same point on a fresh copy: nobody restarts, the wait times out.
    for path in tmp_path.glob("sessions.db*"):
        path.unlink()
    clock[0] += 120
    asyncio.run(_with_store(tmp_path, before))
    assert asyncio.run(event_push_keys.run("switch", db, str(refs_path)))[0] == 0

    async def second(store):
        return await window(store, restart=False)

    assert asyncio.run(_with_store(tmp_path, second)) == target
    assert not any(v in caplog.text for v in [*old.values(), *new.values()])
