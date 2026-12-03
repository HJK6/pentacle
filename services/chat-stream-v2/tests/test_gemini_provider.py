"""Offline provider boundaries. Never executes an installed Gemini CLI."""
import asyncio
import json
import os
from pathlib import Path
import pty
import signal
import subprocess
import sys
import time

import pytest

import launch
from machines import MachineConfig
from _shared import spawn_profiles
from gemini_jsonl_norm import normalize_gemini_jsonl_records
from ingest import _identity_key
from provider_accounts import transcript_allowed
from boot_ready import submission_proven_after, gemini_prompt_ready

SID = "a1b2c3d4-1111-2222-3333-444455556666"
OTHER = "a1b2c3d4-9999-2222-3333-444455556666"
FIXTURES = Path(__file__).parent / "fixtures"


def test_machine_positional_compatibility_and_configured_binary():
    cfg = MachineConfig("local", None, "tmux", "/tools/claude", "/tools/codex", "/projects", "/work")
    assert (cfg.codex_bin, cfg.projects_root, cfg.cwd) == ("/tools/codex", "/projects", "/work")
    cfg = MachineConfig("local", None, claude_bin="/tools/claude", codex_bin="/tools/codex",
                        projects_root="/projects", cwd="/work", gemini_bin="/tools/custom-gemini")
    assert launch.machine_from_config(cfg, provider="gemini").gemini_bin == "/tools/custom-gemini"


def test_remote_gemini_refuses_until_native_ingest_is_supported():
    cfg = MachineConfig("remote", "example.invalid", cwd="/work", projects_root="/projects",
                        gemini_bin="/tools/gemini")
    with pytest.raises(ValueError, match="gemini_remote_unsupported"):
        launch.machine_from_config(cfg, provider="gemini")


def test_legacy_two_provider_config_and_picker_stay_compatible(monkeypatch, tmp_path):
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text())
    config["providers"].pop("gemini", None)
    config["providers"].pop("cursor", None)
    path = tmp_path / "defaults.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        cat = spawn_profiles.catalog()
        assert set(cat["profiles"]["desktop_manual"]) == {"claude", "codex"}
        assert set(cat["available_models"]) == {"claude", "codex"}
        assert spawn_profiles.resolve_spawn(provider="codex")["model"] == config["providers"]["codex"]["model"]
        assert spawn_profiles.resolve_spawn(provider="claude")["model"] == config["providers"]["claude"]["model"]
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_gemini_effort_is_cli_default_only():
    assert spawn_profiles.resolve_spawn(provider="gemini")["effort"] == "default"
    for model in spawn_profiles.MODELS["gemini"]:
        assert spawn_profiles.MODELS["gemini"][model]["efforts"] == ("default",)
        with pytest.raises(spawn_profiles.SpawnProfileError):
            spawn_profiles.resolve_spawn(provider="gemini", model=model, effort="high")


def test_agy_identity_and_tty_launch_fail_closed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "working dir"
    cwd.mkdir()
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n" + '''import json,os,sys
from pathlib import Path
home=Path(os.environ['HOME'])
args=sys.argv[1:]
if any(key in os.environ for key in ('GEMINI_API_KEY','GOOGLE_API_KEY','AGY_ADC_AUTH')):
 (home/'bad_env').write_text('alternate authentication leaked')
if args == ['--version']:
 print('1.5.23')
elif args == ['--log-file','/dev/stderr','models']:
 identity=(home/'identity').read_text()
 if identity != 'missing':
  print('applyAuthResult: email='+identity+', authMethod=consumer, quotaProject=',file=sys.stderr)
  print('OAuth: authenticated successfully as '+identity,file=sys.stderr)
else:
 (home/'invocation').write_text(json.dumps({'argv':args,'cwd':os.getcwd(),'tty':os.isatty(1)}))
''')
    binary.chmod(0o700)
    machine = launch.local_machine("local", cwd=str(cwd), gemini_bin=str(binary),
                                   gemini_account_email="expected@example.invalid",
                                   gemini_account_home=str(home), gemini_account_uid=str(os.getuid()))
    (home / "identity").write_text("expected@example.invalid")
    plan = launch.build_launch(machine, provider="gemini", tmux_session="test",
                               launch_model="gemini-4-hydrogen-low", launch_effort="low")
    assert not plan.session_id and not plan.jsonl_path
    for identity in ("other@example.invalid", "missing"):
        (home / "identity").write_text(identity)
        assert _run(plan, home) != 0
        assert not (home / "invocation").exists()
    (home / "identity").write_text("expected@example.invalid")
    assert _run(plan, home, extra_env={"GEMINI_API_KEY": "fixture", "GOOGLE_API_KEY": "fixture",
                                       "AGY_ADC_AUTH": "1"}) == 0
    assert not (home / "bad_env").exists()
    assert json.loads((home / "invocation").read_text()) == {
        "argv": ["--model", "gemini-4-hydrogen-low", "--effort", "low"],
        "cwd": str(cwd), "tty": True}
    neon = launch.build_launch(machine, provider="gemini", tmux_session="test",
                                launch_model="gemini-4-neon-low", launch_effort="low")
    assert _run(neon, home) == 0
    assert json.loads((home / "invocation").read_text())["argv"] == [
        "--model", "gemini-4-neon-low", "--effort", "low"]
    from dataclasses import replace
    (home / "invocation").unlink()
    wrong_home = replace(machine, gemini_account_home=str(tmp_path / "different"))
    refused = launch.build_launch(wrong_home, provider="gemini", tmux_session="test",
                                  launch_model="gemini-4-hydrogen-low", launch_effort="low")
    assert _run(refused, home) != 0
    assert not (home / "invocation").exists()
    for model, effort in (("gemini-4-carbon-low", "low"), ("gemini-4-hydrogen-low", "high"),
                          ("gemini-3.1-pro-preview", "default")):
        with pytest.raises(ValueError, match="agy_launch_unsupported"):
            launch.build_launch(machine, provider="gemini", tmux_session="test",
                                launch_model=model, launch_effort=effort)


def _recording(home, project, sid=SID):
    path = home / ".gemini" / "tmp" / project / "chats" / f"session-2026-10-23T00-00-{sid[:8]}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessionId": sid, "projectHash": project}) + "\n")
    return path


def _fake_machine(tmp_path, monkeypatch, *, create=True, delay=.8):
    home = tmp_path / "home with spaces"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cwd = tmp_path / "work with spaces"
    cwd.mkdir()
    binary = tmp_path / "fake gemini"
    binary.write_text(f"#!{sys.executable}\n" + '''import json,os,sys,time
from pathlib import Path
home=Path(os.environ['HOME'])
args=sys.argv[1:]
(home/'argv.json').write_text(json.dumps({'argv':args,'tty':os.isatty(1),'cwd':os.getcwd()}))
sid=args[args.index('--session-id')+1] if '--session-id' in args else args[args.index('--resume')+1]
''' + ('''p=home/'.gemini/tmp/fake project/chats'/('session-2026-10-23T00-00-'+sid[:8]+'.jsonl')
p.parent.mkdir(parents=True,exist_ok=True)
p.write_text(json.dumps({'sessionId':sid,'projectHash':'fake'})+'\\n')
''' if create else "") + f"time.sleep({delay})\n")
    binary.chmod(0o700)
    monkeypatch.setattr(launch.uuid, "uuid4", lambda: SID)
    return home, launch.local_machine("local", cwd=str(cwd), gemini_bin=str(binary))


def _plan(machine, **kwargs):
    return launch.build_launch(machine, provider="gemini", tmux_session="fake-gemini",
                               launch_model="gemini-3.1-pro-preview", launch_effort="default", **kwargs)


def _run(plan, home, *, timeout=6, extra_env=None):
    master, slave = pty.openpty()
    proc = subprocess.Popen(["/bin/sh", "-c", plan.command], env={"HOME": str(home), "PATH": "/usr/bin:/bin:/opt/homebrew/bin", **(extra_env or {})},
                            stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        rc = proc.wait(timeout=timeout)
        # The owned shell watcher must stop after the provider exits.
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(.05)
        else:
            pytest.fail("Gemini launch left an owned helper running after provider exit")
        return rc
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        os.close(master)


def test_fake_launch_preserves_tty_argv_and_links_native_recording(tmp_path, monkeypatch):
    home, machine = _fake_machine(tmp_path, monkeypatch)
    plan = _plan(machine)
    assert _run(plan, home) == 0
    receipt = json.loads((home / "argv.json").read_text())
    assert receipt == {"argv": ["--model", "gemini-3.1-pro-preview", "--session-id", SID], "tty": True, "cwd": machine.cwd}
    assert Path(plan.jsonl_path).is_symlink()
    assert json.loads(Path(plan.jsonl_path).read_text())["sessionId"] == SID
    assert transcript_allowed(plan.jsonl_path, "gemini")


def test_watcher_uses_full_id_and_handles_spaces(tmp_path, monkeypatch):
    home, machine = _fake_machine(tmp_path, monkeypatch, create=False)
    _recording(home, "a decoy", OTHER)
    valid = _recording(home, "z correct", SID)
    plan = _plan(machine)
    assert _run(plan, home) == 0
    assert Path(plan.jsonl_path).resolve() == valid


def test_watcher_refuses_ambiguous_recordings(tmp_path, monkeypatch):
    home, machine = _fake_machine(tmp_path, monkeypatch, create=False)
    _recording(home, "one")
    _recording(home, "two")
    plan = _plan(machine)
    assert _run(plan, home) == 0
    assert not Path(plan.jsonl_path).is_symlink()


def test_no_recording_provider_exit_cleans_watcher(tmp_path, monkeypatch):
    home, machine = _fake_machine(tmp_path, monkeypatch, create=False, delay=.1)
    plan = _plan(machine)
    assert _run(plan, home) == 0
    assert not Path(plan.jsonl_path).exists()


def test_absent_binary_does_not_start_watcher(tmp_path, monkeypatch):
    home, machine = _fake_machine(tmp_path, monkeypatch, create=False)
    from dataclasses import replace
    machine = replace(machine, gemini_bin=str(tmp_path / "absent-gemini"))
    assert _run(_plan(machine), home) != 0
    assert not (home / "argv.json").exists()


def test_resume_uses_exact_recorded_path_and_distinct_cwd(tmp_path, monkeypatch):
    home, machine = _fake_machine(tmp_path, monkeypatch, create=False)
    native = _recording(home, "resume project")
    resume_cwd = tmp_path / "resume cwd"
    resume_cwd.mkdir()
    plan = _plan(machine, resume_session_id=SID, resume_jsonl_path=str(native), resume_cwd=str(resume_cwd))
    assert plan.jsonl_path == str(native)
    assert _run(plan, home) == 0
    receipt = json.loads((home / "argv.json").read_text())
    assert receipt["cwd"] == str(resume_cwd)
    assert receipt["argv"][-2:] == ["--resume", SID]


def test_session_id_and_resume_validation(tmp_path, monkeypatch):
    home, machine = _fake_machine(tmp_path, monkeypatch, create=False)
    with pytest.raises(ValueError, match="gemini_session_id_invalid"):
        _plan(machine, resume_session_id="bad; touch should-never-exist", resume_jsonl_path=str(home / "record.jsonl"))
    with pytest.raises(ValueError, match="gemini_resume_recording_required"):
        _plan(machine, resume_session_id=SID)


def test_transcript_policy_rejects_outside_root_link(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{}\n')
    stable = tmp_path / "project/.gemini/sessions/session.jsonl"
    stable.parent.mkdir(parents=True)
    stable.symlink_to(outside)
    assert not transcript_allowed(str(stable), "gemini")
    native = _recording(tmp_path, "correct")
    stable.unlink()
    stable.symlink_to(native)
    assert transcript_allowed(str(stable), "gemini")
    assert not transcript_allowed(str(stable), "gemini", {"provider":"claude", "transcript_root":str(tmp_path)})


def test_native_snapshots_and_late_tool_patches_deduplicate():
    records = [
        {"id":"g1", "type":"gemini", "content":"Checking", "toolCalls":[{"id":"t1", "name":"read_file", "args":{"path":"a"}}]},
        {"id":"g1", "type":"gemini", "content":"Checking", "toolCalls":[{"id":"t1", "name":"read_file", "args":{"path":"a"}, "result":[{"functionResponse":{"response":{"output":"ok"}}}]}]},
        {"$patch":{"updates":[{"id":"g1", "toolCalls":[{"id":"t1", "result":[{"functionResponse":{"response":{"output":"ok"}}}]}]}]}},
    ]
    events = normalize_gemini_jsonl_records(records, host="local", session_name="test", default_session_id=SID)
    unique = {_identity_key(e): e for e in events}
    assert sorted(e["kind"] for e in unique.values()) == ["ASSIST_TEXT", "TOOL_RESULT", "TOOL_USE"]
    assert [e["text"] for e in unique.values() if e["kind"] == "TOOL_RESULT"] == ["ok"]
    patch_only = normalize_gemini_jsonl_records(records[2:], host="local", session_name="test", default_session_id=SID)
    assert len(patch_only) == 1 and patch_only[0]["kind"] == "TOOL_RESULT"


@pytest.mark.parametrize("record", [None, [], {"type":"gemini", "toolCalls":3},
    {"type":"gemini", "toolCalls":[{"result":[{"functionResponse":"bad"}]}]}, {"$patch":[]}, {"$rewindTo":"u1"}])
def test_malformed_or_unsupported_native_records_do_not_crash(record):
    normalize_gemini_jsonl_records([record], host="local", session_name="test", default_session_id=SID)


def test_wrapped_echo_and_unrelated_or_error_evidence_do_not_false_confirm():
    idle = (FIXTURES / "gemini_idle_pane.txt").read_text()
    prompt = "a long prompt with\nmultiple wrapped lines"
    wrapped = idle.replace(" >   Type", " > a long prompt with\n   multiple wrapped lines\n >   Type")
    assert submission_proven_after(wrapped, idle, prompt, "gemini")
    stale = idle.replace(" >   Type", " > target prompt\n >   Type")
    unrelated = stale.replace(" >   Type", " > unrelated prompt\n >   Type")
    assert not submission_proven_after(unrelated, stale, "target prompt", "gemini")
    draft = (FIXTURES / "gemini_draft_pane.txt").read_text() + "\nAPI Error: old issue\n"
    assert not submission_proven_after(draft, idle, "PREDICATE_TEST_ONE", "gemini")
    assert not gemini_prompt_ready("Authentication required\n> login\n")


def test_watcher_stops_at_poll_budget_while_provider_is_alive(tmp_path, monkeypatch):
    from dataclasses import replace
    home, machine = _fake_machine(tmp_path, monkeypatch, create=False, delay=2)
    binary = Path(machine.gemini_bin)
    binary.write_text(binary.read_text().replace(
        'time.sleep(2)\n',
        "while not (home/'polls').exists() or len((home/'polls').read_text()) < 240:\n"
        " time.sleep(.01)\n",
    ))
    tools = tmp_path / "tools"
    tools.mkdir()
    sleep = tools / "sleep"
    sleep.write_text('#!/bin/sh\nprintf x >> "$HOME/polls"\n')
    sleep.chmod(0o700)
    machine = replace(machine, agent_orch_bin_dir=str(tools))
    plan = _plan(machine)
    assert _run(plan, home) == 0
    # The provider may exit before all polls run on a busy host; it must not
    # exceed the watcher's poll budget while it remains alive.
    assert 1 <= len((home / "polls").read_text()) <= 240
    assert not Path(plan.jsonl_path).exists()


def test_managed_account_mode_does_not_fallback_or_rebind_other_providers():
    from test_account_runtime import setup
    from provider_accounts import AccountError
    async def run():
        store, runtime = await setup()
        try:
            before = await runtime.run(lambda accounts: accounts.defaults())
            with pytest.raises(AccountError):
                await runtime.choose_launch(host="host-a", provider="gemini", model="gemini-3.1-pro-preview", effort="default", message={})
            assert await runtime.run(lambda accounts: accounts.defaults()) == before
            assert (await runtime.choose_launch(host="host-a", provider="codex", model="fixture", effort="high", message={})).provider == "codex"
        finally:
            store.stop()
    asyncio.run(run())


def test_bootstrap_parser_accepts_explicit_gemini_without_side_effects(tmp_path):
    import importlib.util
    path = Path(__file__).resolve().parents[3] / "tools/bootstrap_assistant.py"
    spec = importlib.util.spec_from_file_location("gemini_bootstrap_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    args = module.parser().parse_args([
        "--credential-file", str(tmp_path / "unused"), "--physical-host", "local", "--name", "fixture",
        "--provider", "gemini", "--model", "gemini-3.1-pro-preview", "--effort", "default",
        "--private-workspace", str(tmp_path), "--url", "ws://localhost:1",
        "--instructions-file", str(tmp_path / "instructions.md"),
    ])
    assert args.provider == "gemini"
    assert not (tmp_path / "unused").exists()
    args.credential_file.write_text("synthetic-credential")
    args.credential_file.chmod(0o600)
    args.instructions_file.write_text("Synthetic assistant instructions")
    args.dry_run = True
    result = module.bootstrap(args)
    assert result["requested_tuple"]["provider"] == "gemini"
    assert result["mutated"] is False


def test_daemon_tuple_resolution_carries_native_identity_and_configured_binary(tmp_path, monkeypatch):
    from spawnctl import SpawnCtl
    home, machine = _fake_machine(tmp_path, monkeypatch)
    ctl = SpawnCtl(store=None, sessions=None, tmux=object(), machine=machine, hosts=None)
    command, resolution, overrides = asyncio.run(ctl._resolve_launch(
        {"provider":"gemini", "model":"gemini-3.1-pro-preview", "effort":"default"}, "local", "v2-fixture"))
    assert resolution["actual_launch_tuple"] == {"provider":"gemini", "model":"gemini-3.1-pro-preview", "effort":"default"}
    assert overrides["claude_session_id"] == SID
    assert overrides["jsonl_path"].endswith(f"/.gemini/sessions/{SID}.jsonl")
    assert overrides["observer_binding"]["executable"] == machine.gemini_bin
    assert "--session-id" in command


def test_agy_admission_rejects_unsupported_requests_before_launch(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import spawnctl
    from sessions import VerbError
    machine = launch.local_machine("local", cwd=str(tmp_path), gemini_bin=str(tmp_path / "agy"),
                                   gemini_account_email="expected@example.invalid",
                                   gemini_account_home=str(tmp_path), gemini_account_uid=str(os.getuid()))
    ctl = spawnctl.SpawnCtl(store=None, sessions=SimpleNamespace(local_host="local"),
                            tmux=object(), machine=machine, hosts=None)
    class Runtime:
        def manages(self, host):
            return False
        async def enrolled(self, host):
            return False
        async def authorize_choice(self, message):
            if not message.get("_authorized"):
                from provider_accounts import AccountError
                raise AccountError("account_control_unauthorized")
    ctl.account_runtime = Runtime()
    def resolve_spawn(*, provider, model, effort, **kwargs):
        return {"provider": provider, "model": model, "effort": effort,
                "spawn_profile": "fixture", "catalog_version": "fixture", "resolution_source": "fixture"}
    monkeypatch.setattr(spawnctl, "resolve_spawn", resolve_spawn)
    base = {"provider": "gemini", "model": "gemini-4-hydrogen-low", "effort": "low",
            "account": "ours", "_authorized": True}
    for changes in ({"account": "other"}, {"account": None}, {"_authorized": False},
                    {"model": "gemini-4-carbon-low"}, {"effort": "high"},
                    {"initial_prompt": "hello"}, {"initial_prompt_blob_sha": "sha"},
                    {"_native_initial_prompt_path": "/tmp/brief"}, {"resume_session_id": "id"},
                    {"handoff": True}, {"command": "echo bypass"}, {"ready_marker": "x"}):
        # Handoff resolves through a separate path before this gate; test the
        # other disallowed requests here and its rejection at its own seam.
        if changes.get("handoff"):
            continue
        with pytest.raises(VerbError):
            asyncio.run(ctl._resolve_launch({**base, **changes}, "local", "fixture"))
    with pytest.raises(VerbError):
        asyncio.run(ctl._resolve_launch(base, "remote", "fixture"))
    _, resolution, overrides = asyncio.run(ctl._resolve_launch(base, "local", "fixture"))
    assert resolution["account"] == overrides["observer_binding"]["account_alias"] == "ours"


def test_agy_readiness_requires_exact_idle_model_and_no_trust_prompt():
    from boot_ready import agy_prompt_ready
    pane = "> Auto mode: edits & safe commands auto-approved\n? for shortcuts  auto · Gemini 4 Hydrogen · low\n"
    assert agy_prompt_ready(pane, "gemini-4-hydrogen-low")
    assert not agy_prompt_ready(pane, "gemini-4-neon-low")
    assert not agy_prompt_ready(pane + "Do you trust this folder?", "gemini-4-hydrogen-low")
    assert not agy_prompt_ready(pane.replace("> Auto mode:", "> a draft"), "gemini-4-hydrogen-low")


def test_parallel_tool_results_do_not_include_sibling_outputs():
    """Upstream patches can attach a whole multi-tool user turn to each call."""
    parts = [
        {"functionResponse":{"id":"tool-a", "response":{"output":"output A"}}},
        {"functionResponse":{"id":"tool-b", "response":{"output":"output B"}}},
        {"text":"shared turn context"},
    ]
    calls = [{"id":tid, "name":"read_file", "result":parts} for tid in ("tool-a", "tool-b")]
    records = [{"type":"gemini", "id":"g1", "toolCalls":calls},
               {"$patch":{"updates":[{"id":"g1", "toolCalls":calls}]}}]
    events = normalize_gemini_jsonl_records(records, host="local", session_name="fixture", default_session_id=SID)
    results = [e for e in events if e["kind"] == "TOOL_RESULT"]
    assert len(results) == 4
    for event in results:
        expected = "output A" if event["raw"]["tool_use_id"] == "tool-a" else "output B"
        assert event["text"] == expected


def test_text_only_tool_result_fallback_is_preserved():
    record = {"type":"gemini", "id":"g1", "toolCalls":[
        {"id":"t1", "name":"read_file", "result":[{"text":"plain tool output"}]},
    ]}
    events = normalize_gemini_jsonl_records([record], host="local", session_name="fixture", default_session_id=SID)
    assert [e["text"] for e in events if e["kind"] == "TOOL_RESULT"] == ["plain tool output"]
