"""Bootstrap a standalone primary, restart with the generated binding and connect a registered app."""
import asyncio
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import sys

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from main import assemble_server
from smoke.test_connection_logging_socket import _connection
from store import Store
import test_send_semantics
from test_assistant_composite_addressing import _Harness, ALIAS, HOST
from test_thread_start import clients
import thread_tags as tags

ROOT = Path(__file__).resolve().parents[3]
UI = dict(assistant_composite_v1=True, work_lanes_v1=True, work_lane_updates_v1=True)
pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def tool(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def bootstrap(h, tmp_path, monkeypatch, provider="claude"):
    """The public tool writes its real environment. Only the initial launcher is simulated."""
    import tools.live_window
    cli = tool("bootstrap_assistant")
    credential, instructions = tmp_path / "fake", tmp_path / "instructions.md"
    credential.write_text("fixture")
    credential.chmod(0o600)
    instructions.write_text("You are the assistant.")
    args = cli.parser().parse_args(["--url", "ws://127.0.0.1:1", "--credential-file", str(credential),
        "--physical-host", HOST, "--name", "Nova", "--provider", provider,
        "--private-workspace", str(tmp_path / "workspace"),
        "--instructions-file", str(instructions)])
    loop = asyncio.get_running_loop()
    server = assemble_server(store=h.store, sessions=h.sessions, comms=h.comms, local_host=HOST)
    await server.thread_ledger.initialize()

    class Launcher:
        snapshot = {}
        def rpc(self, request):
            if request["type"] == "assistant.binding":
                return dict(type="assistant.binding.ok", enabled=False)
            if request["type"].startswith("thread_ledger."):
                from test_thread_brief import OPERATOR
                call = server.thread_ledger.handle(dict(request, _auth_context=OPERATOR))
                return asyncio.run_coroutine_threadsafe(call, loop).result(timeout=10)
            if request["type"] == "spawn":
                assert request["initial_prompt"] == instructions.read_text()
                self.session = asyncio.run_coroutine_threadsafe(h.sessions.open(HOST, request["session_name"],
                    role="assistant", provider=request["provider"], pane_status="pane_alive", bootstrap_state="ready",
                    effective_model=args.model, effective_effort=args.effort), loop).result(timeout=10)
                return dict(type="spawn.ok", stream_id=HOST + ":" + request["session_name"])
            if request["type"] == "inspect_stream":
                return dict(session=self.session)
            assert request["type"] == "assistant.lifecycle"
            return dict(target=dict(eligible=True, session_generation=self.session["session_generation"]))

    @contextmanager
    def isolated(*args):
        yield Launcher()

    with monkeypatch.context() as scope:
        scope.setattr(tools.live_window, "authenticated_operator_connection", isolated)
        scope.setattr(sys, "path", sys.path.copy())
        receipt = await asyncio.to_thread(cli.bootstrap, args)
    return receipt["daemon_environment"]


async def restart(h, env):
    assert h.store.stop()
    h.store.start()
    h.composite = AssistantComposite(h.store, config=AssistantCompositeConfig.from_env(env, name=ALIAS, env_prefix=""))
    await h.composite.load_binding()
    await h.composite.ensure_projection()
    await h.sessions.refresh()
    h.server = assemble_server(store=h.store, sessions=h.sessions, comms=h.comms, local_host=HOST)
    h.server.assistant_composites = {ALIAS: h.composite}
    h.server.assistant_composite = h.sessions.assistant.front_desk = h.composite
    h.composite.sessions = h.sessions
    h.ledger = h.composite.thread_ledger = h.server.thread_ledger
    await h.ledger.initialize()
    assert not h.ledger.init_error


async def choices(h):
    return await h.store.submit(lambda c: dict(c.execute("SELECT k,v FROM kv WHERE k IN (?,?,?,?)",
        (tags.LEGACY_CUTOFF, tags.PROTECTED_HOME, tags.HOME_ROUTE, tags.ASSET_WRITES))))


@pytest.mark.asyncio
@pytest.mark.parametrize("device,provider,expected", [
    (0, "claude", "claude/claude-fable-5-2/high"),
    (0, "codex", "codex/gpt-6.3-astra/high"),
    (1, "claude", None),
])
async def test_first_registered_app(tmp_path, monkeypatch, device, provider, expected):
    from home_handover import drain
    from test_home_idea_chat import planner

    monkeypatch.chdir(tmp_path)
    bins = {p + "_bin": "/bin/echo" if p == provider else str(tmp_path / p) for p in ("claude", "codex")}
    monkeypatch.setenv("PENTACLE_MACHINES_JSON", json.dumps([dict(name=HOST, **bins)]))
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "primary.db")))
    h = _Harness(tmp_path)
    try:
        env = await bootstrap(h, tmp_path, monkeypatch, provider)
        await restart(h, env)
        stream = h.composite.config.stream_id
        assert await choices(h) == {}
        async with clients(h, tmp_path) as devices:
            async with _connection(h.server) as reader:
                await reader.hello(envelope=devices[0][1], capabilities=dict(assistant_composite_v1=True),
                                   subscribe=dict(events_mode="summary", include_subagents=True))
                assert await choices(h) == {}
            async with _connection(h.server) as app:
                frames = await app.hello(envelope=devices[device][1], capabilities=UI,
                                         subscribe=dict(all=True, include_subagents=True, events_mode="summary"))
                snapshot = frames[-1]
                assert snapshot["type"] == "snapshot"
                primary, = [s for s in snapshot["sessions"] if s["stream_id"] == stream]
                flags = primary["capabilities"]
                async def deliver(route):
                    return {"delivery": "landed"}
                h.composite.dispatch = deliver
                monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
                result = await app.rpc("send", stream_id=stream, msg_id="first", message="Hello" if device else "Investigate blue",
                    **{key: True for key in ("thread_home_v2", "protected_home_v1") if flags.get(key)})
                assert result.get("receipt_id"), result.get("error_code")
                await h.composite._run_worker()
                route = await h.store.submit(lambda c: c.execute("SELECT route_json FROM v2_assistant_composite_routes WHERE input_identity='first'").fetchone())
                assert json.loads(route[0]).get("home_thread_id"), (flags, await choices(h))
                assert flags.get("thread_home_v2") and flags.get("protected_home_v1")
                from test_assistant_home_protection import seat
                desk_id = env["PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID"]
                h.gen[desk_id] = env["PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION"]
                dispatch = await h.store.submit(lambda c: c.execute(
                    "SELECT dispatch_id FROM v2_assistant_composite_routes WHERE input_identity='first'").fetchone()[0])
                async with seat(h, desk_id) as desk:
                    args = dict(composite_stream_id=stream, dispatch_id=dispatch)
                    pending = await desk("assistant.pending-replies", **args)
                    own = pending["required_thread_tags"]["first"]
                    decision = await desk("assistant.classify", request_id="try-work", **args,
                        inputs={"first": {"tags": [own, "issue"], "places": []}})
                    assert decision.get("error_code") == "home_places_invalid", decision
                    choice = {"places": [] if device else [{"new": "Blue"}]}
                    decision = await desk("assistant.classify", request_id="new", **args, inputs={"first": choice})
                    assert decision.get("status") == "committed", decision
                    if device:
                        reply, = decision["pass"]["reply_sets"]
                        assert reply["final_command"]
                        final = await desk("assistant.publish", request_id="publish:" + dispatch, **args,
                                           reply_to_message_id="first", publish_kind="prose",
                                           response_state="final", message="Hello!", owes="none")
                        assert final.get("event_id"), final
                if expected:
                    h.planner_provider = provider
                    pane = planner(h, tmp_path, monkeypatch)
                    await drain(h.ledger)
                    item, = await h.store.submit(lambda c: c.execute(
                        "SELECT * FROM v2_home_discussions WHERE input_id='first'").fetchall())
                    assert json.loads(item["selection_json"])["planner"] == expected
                    assert item["thread_id"] and item["receipt_id"] and pane.created == 1
                    assert await h.store.get(tags.PLANNER) is None
        active = {tags.PROTECTED_HOME: "on", tags.LEGACY_CUTOFF: "on"}
        assert await choices(h) == active
        await restart(h, env)
        assert await choices(h) == active and h.ledger.protected_home
    finally:
        h.store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "default_off", "empty", "saved_planner", "explicit_off", "damaged", "route_off", "wrong_binding", "ambiguous",
])
async def test_upgrade_requires_operator_and_preserves_choices(tmp_path, monkeypatch, case):
    import sqlite3
    monkeypatch.chdir(tmp_path)
    if case == "default_off":
        monkeypatch.setitem(tags.DEFAULTS, tags.HOME_ROUTE, "off")
    path = tmp_path / "earlier.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE kv (k TEXT PRIMARY KEY,v TEXT)")
    saved = "codex/gpt-6.3-astra/medium" if case == "saved_planner" else None
    if saved:
        db.execute("INSERT INTO kv VALUES (?,?)", (tags.PLANNER, saved))
        db.commit()
    db.close()
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(path)))
    h = _Harness(tmp_path)
    try:
        env = await bootstrap(h, tmp_path, monkeypatch)
        await restart(h, env)
        if case in ("explicit_off", "damaged", "route_off"):
            key = tags.HOME_ROUTE if case == "route_off" else tags.PROTECTED_HOME
            await h.store.put(key, "bad" if case == "damaged" else "off")
        if case == "ambiguous":
            import thread_home
            def ambiguous(*args, **kw):
                raise ValueError(thread_home.AMBIGUOUS)
            monkeypatch.setattr(thread_home, "census", ambiguous)
        before = await choices(h)
        async with clients(h, tmp_path) as devices, _connection(h.server) as app:
            await app.hello(envelope=devices[0][1], capabilities=UI)
            assert await choices(h) == before
            binding = await app.rpc("assistant.binding")
            expected = {k: binding[k] for k in ("stream_id", "generation", "revision")}
            if case == "wrong_binding":
                expected["generation"] += "0"
            for attempt in range(2):
                result = await app.rpc("thread_ledger.home.enroll", expected_binding=expected)
                if case == "default_off":
                    assert result.get("error_code") == "assistant_home_saved_choice", result
                    assert await choices(h) == before == {}
                    assert not h.ledger.protected_home and not h.ledger.thread_home
                elif case in ("empty", "saved_planner"):
                    assert result.get("status") == ("enabled" if not attempt else "already_enabled"), result
                    assert await choices(h) == {tags.LEGACY_CUTOFF: "on", tags.PROTECTED_HOME: "on"}
                else:
                    assert result.get("error_code") in ("assistant_home_saved_choice", "assistant_home_review_required",
                                                        "assistant_home_binding_changed"), result
                    assert await choices(h) == before
        assert await h.store.get(tags.PLANNER) == saved
    finally:
        h.store.stop()


@pytest.mark.asyncio
async def test_registered_upgrade_command(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "prior.db"
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE kv (k TEXT PRIMARY KEY,v TEXT)")
    old.close()
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(db)))
    h = _Harness(tmp_path)
    try:
        await restart(h, await bootstrap(h, tmp_path, monkeypatch))
        async with clients(h, tmp_path) as devices:
            credential = tmp_path / "fixture"
            credential.write_text(devices[0][1])
            credential.chmod(0o600)
            cli = tool("enroll_home")
            url = f"ws://127.0.0.1:{h.server.port}"
            from inventory import InventoryEmitter
            emitter = InventoryEmitter(h.sessions, h.server.broadcast)
            h.sessions.set_inventory_emitter(emitter)
            emitter.prime()
            async with _connection(h.server) as app:
                start = await app.hello(envelope=devices[0][1], capabilities=UI,
                                        subscribe=dict(all=True, events_mode="summary"))
                stream = h.composite.config.stream_id
                def flags(frame):
                    row, = [s for s in frame["sessions"] if s["stream_id"] == stream]
                    return row["capabilities"]
                assert not flags(start[-1]).get("protected_home_v1")
                await h.store.put(tags.HOME_ROUTE, "off")
                with pytest.raises(ValueError, match="Home routing is off or a saved choice prevents enrollment"):
                    await asyncio.to_thread(cli.enroll, url, credential)
                assert await choices(h) == {tags.HOME_ROUTE: "off"}
                await h.store.put(tags.HOME_ROUTE, "on")
                assert await asyncio.to_thread(cli.enroll, url, credential) == "enabled"
                async with asyncio.timeout(3):
                    while (change := await app.recv())["type"] != "session.inventory":
                        pass
                assert flags(change)["protected_home_v1"] and flags(change)["thread_home_v2"]
                monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
                offered = {key: True for key in ("thread_home_v2", "protected_home_v1") if flags(change).get(key)}
                async def greet():
                    return await app.rpc("send", stream_id=stream, msg_id="after-enroll", message="Hello", **offered)
                sent, retry = await greet(), await greet()
                assert sent.get("receipt_id") and retry.get("receipt_id") == sent["receipt_id"]
                route, = await h.store.submit(lambda c: c.execute("""SELECT route_json
                    FROM v2_assistant_composite_routes WHERE input_identity='after-enroll'""").fetchall())
                assert json.loads(route[0]).get("home_thread_id")
                assert await asyncio.to_thread(cli.enroll, url, credential) == "already_enabled"
    finally:
        h.store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["disabled", "damaged", "stale", "history"])
async def test_disqualified_first_use_cannot_enroll_later(tmp_path, monkeypatch, case):
    import home_setup
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "fresh.db")))
    h = _Harness(tmp_path)
    try:
        env = await bootstrap(h, tmp_path, monkeypatch)
        await restart(h, env)
        assert h.ledger.home_setup_pending
        if case in ("disabled", "damaged"):
            await h.store.put(tags.HOME_ROUTE, "off" if case == "disabled" else "invalid")
        elif case == "stale":
            await h.store.put(home_setup.BIRTH, "stale")
        async with clients(h, tmp_path) as devices:
            if case == "history":
                async with _connection(h.server) as app:
                    await app.hello(envelope=devices[0][1], capabilities=dict(assistant_composite_v1=True))
                    monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
                    result = await app.rpc("send", stream_id=h.composite.config.stream_id,
                                           msg_id="older", message="Hello")
                    assert result.get("receipt_id"), result.get("error_code")
            before = await choices(h)
            async with _connection(h.server) as app:
                await app.hello(envelope=devices[0][1], capabilities=UI)
            assert await choices(h) == before
            assert not await h.store.get(home_setup.BIRTH)
        await restart(h, env)
        assert not h.ledger.home_setup_pending
        async with clients(h, tmp_path) as devices, _connection(h.server) as app:
            await app.hello(envelope=devices[0][1], capabilities=UI)
            assert await choices(h) == before
    finally:
        h.store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("installation,protected,saved", [
    ("new", False, None),  # Previous release default
    ("upgrade", False, None),
    ("upgrade", True, None),
    ("upgrade", True, "off"),
    ("upgrade", True, "on"),
])
async def test_main_reply_and_manual_thread(tmp_path, monkeypatch, installation, protected, saved):
    import sqlite3
    import home_setup
    from test_assistant_home_protection import seat
    from test_thread_start import START, STATUS

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "primary.db"
    if installation == "new":
        monkeypatch.setitem(tags.DEFAULTS, tags.HOME_ROUTE, "off")
    previous = {tags.LEGACY_CUTOFF: "on", tags.PROTECTED_HOME: "on"} if protected else {}
    if saved:
        previous[tags.HOME_ROUTE] = saved
    if installation == "upgrade":
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE kv (k TEXT PRIMARY KEY,v TEXT)")
        db.executemany("INSERT INTO kv VALUES (?,?)", previous.items())
        db.commit()
        db.close()
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(path)))
    h = _Harness(tmp_path)
    try:
        env = await bootstrap(h, tmp_path, monkeypatch)
        await restart(h, env)
        stream = h.composite.config.stream_id
        assert not h.ledger.home_setup_pending
        assert not await h.store.get(home_setup.BIRTH)
        primary = env["PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID"]
        h.gen[primary] = env["PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION"]
        delivered = []

        async def deliver(route):
            delivered.append((route["route_target"], route["input_identity"]))
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices, _connection(h.server) as app:
            frames = await app.hello(envelope=devices[0][1], capabilities=UI,
                                     subscribe=dict(all=True, include_subagents=True, events_mode="summary"))
            flags, = [s["capabilities"] for s in frames[-1]["sessions"] if s["stream_id"] == stream]
            assert bool(flags.get("protected_home_v1")) == protected
            assert await choices(h) == previous
            mode = await h.store.submit(lambda conn: tags.setting(conn, tags.HOME_ROUTE))
            assert mode == (saved or ("off" if installation == "new" else "on"))
            offered = {key: True for key in ("thread_home_v2", "protected_home_v1") if flags.get(key)}
            sent = await app.rpc("send", stream_id=stream, msg_id="first", message="Hello", **offered)
            assert sent.get("receipt_id"), sent
            await h.composite._run_worker()
            assert delivered == [(primary, "first")]
            row = await h.store.get_assistant_composite_route(stream_id=stream, input_identity="first")
            async with seat(h, primary) as desk:
                args = dict(composite_stream_id=stream, dispatch_id=row["dispatch_id"])
                pending = await desk("assistant.pending-replies", **args)
                assert pending.get("pending_inputs") == ["first"], pending
                required = pending.get("required_thread_tags", {})
                home = json.loads(row["route_json"]).get("home_thread_id")
                assert bool(home) == protected
                assert required == ({"first": "thread:" + home} if protected else {})
                choice = {"tags": ["general_question"]}
                if protected:
                    choice = {"tags": [required["first"]]}
                    if mode == "on":
                        choice = {"places": []}
                    else:
                        refused = await desk("assistant.classify", request_id="no-handover", **args,
                                             inputs={"first": dict(choice, places=[])})
                        assert refused.get("error_code") == "home_places_invalid", refused
                decision = await desk("assistant.classify", request_id="answer-here", **args, inputs={"first": choice})
                assert decision.get("status") == "committed" and not decision.get("delegated"), decision
                final = await desk("assistant.publish", request_id="publish:" + row["dispatch_id"], **args,
                                   reply_to_message_id="first",
                                   publish_kind="prose", response_state="final", message="Hello!", owes="none")
                assert final.get("event_id"), final
            history = await app.rpc("request_stream_events", stream_id=stream)
            reply, = [e for e in history["events"] if e.get("reply_to_message_id") == "first"]
            assert reply["text"] == "Hello!"
            opened = await app.rpc(START, request_id="manual", input="Check the colors")
            assert opened.get("state") == "saved", opened
            check = await app.rpc(STATUS, request_id="check", original_request_id="manual")
            assert check.get("state") == "saved" and check["thread_id"] == opened["thread_id"]
            assert check["dispatch_id"] == opened["dispatch_id"]
        await restart(h, env)
        assert await choices(h) == previous
    finally:
        h.store.stop()
