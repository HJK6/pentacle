"""Replay a sanitized Write hook and native Edit/NotebookEdit inputs (Claude Code 2.1.312)."""
import asyncio
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

import pytest

import launch
from store import STREAM_TOKEN_HASH_VERSION, UNASSIGNED
from test_loopback_privileged_rpc import scratch_daemon
from test_no_connectors import HOST, _plan
from test_work_lane_assignment import item, env, seat, front_desk
from test_lanes_foundation_phase_b import at_stage
from work_edit_gate import EditGate, guidance
from tools.edit_gate import repositories, review_line
from _shared.work_observations import read_work_candidate
from _shared.specs_service import SpecsSubsystem
from uiverbs import UIVerbs
from test_work_attendance import accept

SERVICE = Path(launch.__file__).parent
EVENTS = json.loads(Path(__file__).with_name("fixtures").joinpath("claude_edits.json").read_text())


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def repo(root, remote="https://example.org/team/code.git"):
    root.mkdir(exist_ok=True)
    git(root, "init", "-q")
    if remote:
        git(root, "remote", "add", "origin", remote)
    return root


async def replay(settings, env, path, event=EVENTS[0]):
    data = dict(event, cwd=str(path.parent))
    field = "notebook_path" if event["tool_name"] == "NotebookEdit" else "file_path"
    data["tool_input"] = {**event["tool_input"], field: str(path)}
    for entry in settings.get("hooks", {}).get("PreToolUse", []):
        if re.fullmatch(entry["matcher"], event["tool_name"]):
            hook, = entry["hooks"]
            result = await asyncio.to_thread(subprocess.run, ["/bin/sh", "-c", hook["command"]],
                env=env, text=True, input=json.dumps(data), capture_output=True, timeout=hook["timeout"])
            if result.returncode == 2:
                return result.stderr
    if event["tool_name"] == "Edit" and path.exists():
        path.write_text(path.read_text().replace(data["tool_input"]["old_string"], data["tool_input"]["new_string"]))
    else:
        path.write_text("changed")
    return ""


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["account", "bare", "no-connectors", "peer", "resume", "handoff"])
async def test_launched_route(tmp_path, monkeypatch, route):
    tree = repo(tmp_path / "code")
    memory = tree / "process"
    memory.mkdir()
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(memory))
    (tmp_path / "edit-gate.mode").write_text("enforce")
    async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, *_):
        config = tmp_path / ".agent-orch"
        config.mkdir(exist_ok=True)
        (config / "config.json").write_text(json.dumps({"memory_repo_path": str(memory),
            "chat_stream": {"url": f"ws://127.0.0.1:{daemon.port}"}}))
        cli = tmp_path / "agent-orch"
        cli.write_text(f"#!{sys.executable}\nimport sys\nsys.path[:0] = "
                       f"{[str(SERVICE.parent / 'agent-orch'), str(SERVICE.parent)]!r}\n"
                       "from agent_orch.cli import main\nsys.exit(main())\n")
        cli.chmod(0o700)
        extra = {"handoff": route == "handoff"}
        if route != "peer":
            extra["memory_root"] = memory
        if route == "peer":
            helper = tmp_path / "helper release"
            (helper / "tools").mkdir(parents=True)
            script = SERVICE / "tools/edit_gate.py"
            if script.exists():
                shutil.copy(script, helper / "tools")
            extra["peer_helper"] = {"python": sys.executable, "script": str(helper / "provider_account_host.py")}
        plan = _plan(tmp_path, managed=route not in ("bare", "no-connectors"), resume=route == "resume",
                     no_connectors=route == "no-connectors", **extra)
        await store.open_session(HOST, "seat", provider="claude", role=None)
        token = Path(plan.stream_token_file)
        token.parent.mkdir(exist_ok=True)
        token.write_text(plan.stream_token)
        token.chmod(0o600)
        await store.grant_stream_token(HOST, "seat", hashlib.sha256(plan.stream_token.encode()).hexdigest(),
                                       STREAM_TOKEN_HASH_VERSION)
        subprocess.run(["/bin/sh", "-c", plan.command], check=True,
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}, timeout=5)
        argv, env = json.loads((tmp_path / "seen.json").read_text())
        settings = json.loads(argv[argv.index("--settings")+1]) if "--settings" in argv else {}
        spec = item(memory, "example__initial")
        await accept(store, memory / "work/in_progress/example__initial", spec)
        denied = tree / "denied"
        refusal = await replay(settings, env, denied)
        assert not denied.exists(), f"{route}: no item, edit succeeded"
        assert "agent-orch spec assign" in refusal
        if route in ("bare", "resume"):
            for directory in ["scripts", "templates", "schema"]:
                shutil.copytree(SERVICE.parents[1] / "process" / directory, memory / directory)
            shutil.copy(SERVICE.parents[1] / "process/work/statuses.json", memory / "work")
            env["PATH"] = str(tmp_path) + ":" + str(Path(sys.executable).parent) + ":" + env["PATH"]
            # Execute the exact public creation and assignment commands against this daemon.
            create, assign = refusal.strip().splitlines()[-2:]
            spec = "spec_example__change"
            if route == "bare":
                subprocess.run(shlex.split(create), cwd=memory, env=env, check=True)
            else:
                subprocess.run(shlex.split(create.replace("in_progress", "analysis")), cwd=memory, env=env, check=True)
                dest = memory / "work/in_progress/example__change"
                subprocess.run(["mv", memory / "work/analysis/example__change", dest], check=True)
                for filename in ["spec.md", "summary.md"]:
                    event = dict(EVENTS[1], tool_input=dict(EVENTS[1]["tool_input"], old_string="analysis",
                                                            new_string="in_progress", replace_all=True))
                    assert not await replay(settings, env, dest / filename, event)
                    assert "status: in_progress" in (dest / filename).read_text()
                assert await replay(settings, env, denied)
            catalog = SpecsSubsystem(memory_root=memory, session_summaries=lambda: [], changed_callback=lambda _: None)
            daemon.handlers.update(UIVerbs(store, daemon.sessions, daemon.spawnctl, specs=catalog).wire_handlers())
            await accept(store, memory / "work/in_progress/example__change", spec)
            done = await asyncio.to_thread(subprocess.run, shlex.split(assign), env=env, cwd=memory,
                                           capture_output=True, text=True, timeout=12)
            assert done.returncode == 0, (done.stdout, done.stderr)
        else:
            await store.update_session(HOST, "seat", role="lead", assigned_spec_id=spec)
        stats = (await daemon._on_daemon_stats({}))["stats"]["edit_gate"]
        assert stats[route + ".refuse"] == (2 if route == "resume" else 1)
        allowed = tree / "allowed"
        await replay(settings, env, allowed)
        assert allowed.read_text() == "changed"
        assert daemon.edit_gate.counts[route + ".allow"] == 1
        if route == "account":
            await store.update_session(HOST, "seat", assigned_spec_id=UNASSIGNED)
            for event in EVENTS[1:]:
                assert await replay(settings, env, denied, event)
                assert not denied.exists()
            for state in ("observe", "off"):
                (tmp_path / "edit-gate.mode").write_text(state)
                assert not await replay(settings, env, denied)
                assert denied.read_text() == "changed"
            assert daemon.edit_gate.counts["account.would_refuse"] == 1
            (tmp_path / "edit-gate.mode").write_text("enforce")
            # Shell writes remain outside the three file tool matchers.
            subprocess.run(["/bin/sh", "-c", "echo shell > shell-file"], cwd=tree, check=True)
            assert (tree / "shell-file").read_text() == "shell\n"
            assert await replay(settings, env, tree / "source", EVENTS[1])
            # Authentication still uses the writer. A missed observation must allow the edit.
            (tmp_path / "edit-gate.mode").write_text("observe")
            started = threading.Event()

            def busy(conn):
                started.set()
                time.sleep(3)

            writer = asyncio.create_task(store.submit(busy))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                hook, = [e["hooks"][0] for e in settings["hooks"]["PreToolUse"] if "Write" in e["matcher"]]
                result = await asyncio.to_thread(subprocess.run, ["/bin/sh", "-c", hook["command"]],
                    env=env, text=True, input=json.dumps(dict(EVENTS[0], cwd=str(tree))),
                    capture_output=True, timeout=hook["timeout"])
                assert result.returncode == 0
            finally:
                await writer
            token.unlink()
            assert not await replay(settings, env, tree / "missing-credential")
        if route == "peer":
            (tmp_path / "edit-gate.mode").write_text("off")
            token.unlink()
            (helper / "tools/edit_gate.py").unlink()
            subprocess.run(["/bin/sh", "-c", plan.command], check=True,
                           env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}, timeout=5)
            assert not await replay(settings, env, denied)
            assert denied.read_text() == "changed"


def request(actor, **extra):
    auth = dict(token_verified=True, stream_id=actor[0], session_generation=actor[1])
    return dict(_auth_context=auth, route="bare", trees=[["example.org/team/code"]]) | extra


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["backlog", "analysis", "ready_for_dev", "in_progress",
                                    "needs_qa", "waiting", "blocked", "completed", "deprecated"])
async def test_each_status(env, status, tmp_path):
    identity = at_stage(env.root, "example__change", status)
    await accept(env.store, env.root / "work" / status / "example__change", identity)
    actor = await seat(env.store, "worker", assigned=identity)
    gate = EditGate(env.store, env.root)
    gate.path = tmp_path / "edit-gate.mode"
    gate.path.write_text("enforce")
    answer = await gate.check(request(actor))
    if status == "in_progress":
        assert answer["reason"] == status
        assert answer["decision"] == "allow"
    else:
        assert answer["decision"] == "refuse"
        assert f"{identity} ({status})" in answer["message"]
        assert ("Prepare outside" if status == "analysis" else "resume") in answer["message"]
        assert "spec assign" not in answer["message"]


@pytest.mark.asyncio
async def test_live_mode_and_index(env, tmp_path, caplog):
    gate = EditGate(env.store, env.root)
    gate.path = tmp_path / "edit-gate.mode"
    spec = item(env.root, "example__change")
    folder = env.root / "work/in_progress/example__change"
    actor = await seat(env.store, "direct", role=None)
    assert (await gate.check(request(actor)))["reason"] == "index_unavailable"
    await accept(env.store, folder, spec)
    caplog.set_level("INFO", logger="chat_streamd_v2.edit_gate")
    answer = await gate.check(request(actor, stream_id="host:other"))
    assert (answer["mode"], answer["decision"], answer["reason"]) == ("observe", "allow", "no_item")
    assert actor[0] in caplog.text and "would_refuse" in caplog.text and "example.org/team/code" in caplog.text
    assert gate.counts["bare.would_refuse"] == 1
    gate.path.write_text("off")
    assert (await gate.check(request(actor)))["decision"] == "allow"
    assert sum(gate.counts.values()) == 2
    gate.path.write_text("enforce")
    for bad in [(actor[0], "previous"), ("unknown:seat", actor[1])]:
        assert (await gate.check(request(bad)))["reason"] == "seat_unknown"
    assert (await gate.check(request(actor, _auth_context={})))["reason"] == "seat_unknown"
    for cause in ("repository_unknown", "memory_unknown"):
        response = await gate.check(request(actor, cause=cause))
        assert response["decision"] == "allow" and response["reason"] == cause
    other = at_stage(env.root, "example__other", "analysis")
    async def publish():
        now = time.time() + 2
        candidates = {key: [read_work_candidate(f, f.parent.name, now=now, quiet_s=0)]
                      for key, f in [(spec, folder), (other, env.root / "work/analysis/example__other")]}
        await env.store.reconcile_work_observations({"available": True, "root_configured": True,
            "candidates": candidates, "errors": {}, "scanned_at": now}, settle_s=0, sweep=True)
    await publish()
    lead = await seat(env.store, "lead", other, spec, assigned=other)
    assert (await gate.check(request(lead)))["reason"] == "in_progress"
    host, name = lead[0].split(":")
    await env.store.update_session(host, name, assigned_spec_id=UNASSIGNED)
    assert (await gate.check(request(lead)))["reason"] == "in_progress"
    for status in ["blocked", "in_progress", "needs_qa"]:
        dest = env.root / "work" / status / folder.name
        dest.parent.mkdir(exist_ok=True)
        folder.rename(dest)
        folder = dest
        await publish()
        result = await gate.check(request(lead))
        assert result["decision"] == ("allow" if status == "in_progress" else "refuse")
    await env.store.update_session(host, name, role="qa")
    assert (await gate.check(request(lead)))["review"]
    def stale(conn):
        with conn:
            conn.execute("UPDATE v2_work_item_observations SET record_json="
                         "json_set(record_json,'$.member.observation.quality','stale') WHERE spec_id=?", (spec,))
    await env.store.submit(stale)
    assert (await gate.check(request(lead)))["reason"] == "item_unknown"
    await env.store.update_session(host, name, status="closed")
    assert (await gate.check(request(lead)))["reason"] == "seat_unknown"


def commit(tree):
    (tree / "file").write_text("initial")
    git(tree, "add", "file")
    git(tree, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "initial")


@pytest.mark.asyncio
async def test_repository_rules_and_review_clone(env, tmp_path):
    memory = repo(env.root, "https://example.org/team/memory.git")
    commit(memory)
    spec = item(memory, "example__change")
    await accept(env.store, memory / "work/in_progress/example__change", spec)
    actor = await seat(env.store, "review", role="qa")
    gate = EditGate(env.store, memory)
    gate.path = tmp_path / "edit-gate.mode"
    gate.path.write_text("enforce")

    async def decide(*files):
        event = dict(EVENTS[0], tool_input=[{"file_path": str(f)} for f in files])
        trees = repositories(event, memory, time.monotonic()+4)
        assert "login" not in str(trees.values())
        return await gate.check(request(actor, trees=list(trees.values())))

    tree = repo(tmp_path / "code's checkout", "https://login:removed@example.org/team/code.git")
    commit(tree)
    linked = tmp_path / "linked"
    git(tree, "worktree", "add", "--detach", str(linked))
    saved = git(tree, "remote", "-v")
    for source in (tree, linked):
        assert (await decide(source / "file"))["decision"] == "refuse"
        command = review_line(source)
        clone = Path(shlex.split(command)[4])
        try:
            subprocess.run(command, shell=True, check=True)
            assert (await decide(clone / "file"))["reason"] == "no_remote"
            assert (await decide(source / "file"))["decision"] == "refuse"
        finally:
            shutil.rmtree(clone, ignore_errors=True)
        collision = command.replace(shlex.quote(str(clone)), shlex.quote(str(linked)))
        assert subprocess.run(collision, shell=True).returncode != 0
        assert git(tree, "remote", "-v") == saved
    link = memory / "link"
    link.symlink_to(tree)
    assert (await decide(memory / "file", link / "file"))["decision"] == "refuse"
    assert (await decide(tmp_path / "outside"))["decision"] == "allow"
    mixed = dict(EVENTS[0], tool_input=[{"file_path": str(tree / "file")}, {"file_path": str(linked / "file")}])
    assert len(repositories(mixed, memory, time.monotonic() + 4)) == 2
    assert (await decide(memory / "file"))["decision"] == "allow"
    other = repo(tmp_path / "remote", "git@example.org:team/memory")
    commit(other)
    for url in ("git@example.org:team/memory", "ssh://login@example.org/team/memory.git",
                "https://example.org/team/memory", str(memory)):
        git(other, "remote", "set-url", "origin", url)
        assert (await decide(other / "file"))["decision"] == "allow"
    git(other, "remote", "set-url", "origin", "git@example.org:team/memory.git")
    git(other, "worktree", "add", "--detach", str(tmp_path / "memory-linked"))
    assert (await decide(tmp_path / "memory-linked/file"))["reason"] == "memory"
    clone = tmp_path / "copy"
    git(tmp_path, "clone", str(other), str(clone))
    assert (await decide(clone / "file"))["reason"] == "memory"
    git(other, "remote", "rename", "origin", "first")
    git(other, "remote", "add", "second", "https://example.org/team/code")
    assert (await decide(other / "file"))["decision"] == "refuse"
    git(other, "remote", "remove", "first")
    assert (await decide(other / "file"))["decision"] == "refuse"
    git(other, "remote", "remove", "second")
    assert (await decide(clone / "file"))["reason"] == "no_remote"


@pytest.mark.asyncio
async def test_desk_identity_and_planner(env, tmp_path):
    _, _, _, desk, spec, _, composite = await front_desk(env)
    env.store.lifecycle_front_desk = {"name": composite.config.name, "env_binding": composite._env_binding()}
    folder = env.root / "work/in_progress/admission__home"
    dest = env.root / "work/blocked/admission__home"
    dest.parent.mkdir()
    folder.rename(dest)
    await accept(env.store, dest, spec)
    gate = EditGate(env.store, env.root)
    gate.path = tmp_path / "edit-gate.mode"
    gate.path.write_text("enforce")
    answer = await gate.check(request(desk))
    assert answer["decision"] == "refuse"
    assert "Commission a lead" in answer["message"] and "spec assign" not in answer["message"]
    assert "Prepare outside" in guidance("fixture:planner", "planner", {}, True)


@pytest.mark.parametrize("fault", ["loop", "missing", "limit", "unknown-root", "down", "timeout", "bad-event"])
def test_hook_errors_allow(tmp_path, fault):
    tree = repo(tmp_path / "repo", str(tmp_path / "missing"))
    memory = tmp_path / "workspace"
    memory.mkdir()
    if fault == "loop":
        git(tree, "remote", "set-url", "origin", str(tree))
    if fault == "limit":
        parent = tree
        for index in range(4):
            child = repo(tmp_path / str(index))
            git(parent, "remote", "set-url", "origin", str(child))
            parent = child
    if fault in ("down", "timeout", "unknown-root"):
        git(tree, "remote", "set-url", "origin", "ssh://login@example.org/team/repo.git")
    cli = tmp_path / "agent-orch"
    receipt = tmp_path / "sent"
    cli.write_text("#!/bin/sh\ncat > " + shlex.quote(str(receipt)) + "\n" +
                   ("exec sleep 9" if fault == "timeout" else "exit 1"))
    cli.chmod(0o700)
    data = json.dumps(dict(EVENTS[0], cwd=str(tree))) if fault != "bad-event" else "not JSON"
    root = str(memory) if fault != "unknown-root" else ""
    result = subprocess.run([sys.executable, "-I", SERVICE / "tools/edit_gate.py", "bare", root],
                            input=data, text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
                            capture_output=True, timeout=5)
    assert result.returncode == 0 and not result.stdout
    if fault == "bad-event":
        assert not receipt.exists()
    else:
        payload = json.loads(receipt.read_text())
        assert "login" not in receipt.read_text()
        assert payload["cause"] == ({"down": None, "timeout": None, "unknown-root": "memory_unknown"}
                                    .get(fault, "repository_unknown"))


def test_fleet_start_commands(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "memory_client.py").write_text(
        "import sys, json, pathlib\n"
        "assert sys.argv[1:] == ['move']\n"
        "args=json.load(sys.stdin)\n"
        "assert args['item_id']=='spec_example__change' and args['status']=='in_progress'\n"
        "assert len(args['expected'])==2\n"
        "pathlib.Path('work/backlog/example__change').rename('work/in_progress/example__change')\n")
    cli = tmp_path / "agent-orch"
    cli.write_text('#!/bin/sh\ntest -d work/in_progress/example__change && '
                   'test "$*" = "spec assign fixture:seat spec_example__change"\n')
    cli.chmod(0o700)
    at_stage(tmp_path, "example__change", "backlog")
    line = guidance("fixture:seat", None, {}, True).splitlines()[-1]
    subprocess.run(["/bin/sh", "-c", line], cwd=tmp_path, check=True,
                   env={"PATH": f"{tmp_path}:/usr/bin:/bin", "item": "work/backlog/example__change"})


@pytest.mark.parametrize("matcher", ["Bash", "Edit|Write|NotebookEdit"])
def test_unreadable_hook_never_denies(tmp_path, matcher):
    helper = tmp_path / "helper"
    (helper / "tools").mkdir(parents=True)
    plan = _plan(tmp_path, managed=True, resume=False, peer_helper={
        "python": sys.executable, "script": str(helper / "provider_account_host.py")})
    argv = shlex.split(shlex.split(plan.command)[-1])
    settings = json.loads(argv[argv.index("--settings")+1])
    hook, = [entry["hooks"][0] for entry in settings["hooks"]["PreToolUse"] if entry["matcher"] == matcher]
    script = helper / "tools" / ("search_root_guard.py" if matcher == "Bash" else "edit_gate.py")
    script.write_text("raise SystemExit(0)")
    script.chmod(0)
    result = subprocess.run(["/bin/sh", "-c", hook["command"]], capture_output=True, timeout=5)
    assert result.returncode != 2


@pytest.mark.asyncio
async def test_observation_does_not_queue_behind_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, *_):
        spec = item(tmp_path, "example__change")
        await accept(store, tmp_path / "work/in_progress/example__change", spec)
        actor = await seat(store, "direct", role=None)
        started, release = threading.Event(), threading.Event()

        def hold(conn):
            started.set()
            release.wait(4)

        writer = asyncio.create_task(store.submit(hold))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            check = daemon.handlers["work.edit.check"]
            answer = await asyncio.wait_for(check(request(actor)), 1)
            assert answer["decision"] == "allow"
            assert daemon.edit_gate.counts["bare.would_refuse"] == 1
        finally:
            release.set()
            await writer
