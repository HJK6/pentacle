"""First use contract against the real CLI, ledger and shared spawn catalog."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from _shared import spawn_profiles as profiles
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from main import assemble_server, assemble_sessions
from spawnctl import SpawnCtl
from store import Store
from test_assistant_batched_replies import daemon, query
from test_assistant_lane_rulings import PaneTmux
from test_assistant_owed import auth
from test_thread_brief import OPERATOR
from test_thread_leads import ADVISOR, OTHER, binding, seat
from test_thread_publish_tags import run

KEY = "thread.new_idea.planner"
DEFAULT = "claude/claude-fable-5-2/high"
THREE = "claude/opus/high"
FOUR = "codex/gpt-6.3-astra/high/fixture-account"
BAD = ("", "claude/opus", FOUR + "/extra", "unknown/opus/high", "claude/unknown/high",
       "claude/gpt-6.3-astra/high", "claude/opus/unknown", "codex/gpt-6.1-sol/high",
       "/opus/high", "claude//high", "claude/opus/", THREE + "/", THREE + "/  ",
       "  /opus/high", "claude/  /high", "claude/opus/  ")


async def get(h, caller=OPERATOR):
    return (await h.ledger.request("setting.get", {"name": KEY}, caller))["value"]


async def put(h, value, caller=OPERATOR):
    return (await h.ledger.request("setting.set", {"name": KEY, "value": value}, caller))["value"]


def test_unset_cli(tmp_path):
    machines = '[{"name":"fixture-host","claude_bin":"/bin/echo","codex_bin":"/bin/echo"}]'
    with daemon(tmp_path, extra_env={"PENTACLE_MACHINES_JSON": machines}) as (_, cli):
        assert not query(tmp_path, "SELECT v FROM kv WHERE k=?", (KEY,))
        result = cli("thread-ledger", "setting", "get", KEY, "--json")
        assert (result["name"], result["value"]) == (KEY, DEFAULT)
        assert not query(tmp_path, "SELECT v FROM kv WHERE k=?", (KEY,))


@pytest.mark.parametrize("installed, hidden, expected", [
    ({"claude", "codex"}, None, DEFAULT),
    ({"claude"}, None, DEFAULT),
    ({"codex"}, None, "codex/gpt-6.3-astra/high"),
    ({"claude", "codex"}, "claude", "codex/gpt-6.3-astra/high"),
])
def test_unset_uses_local_launcher_and_model(tmp_path, monkeypatch, installed, hidden, expected):
    import machines

    config = deepcopy(profiles.load_spawn_config())
    config["available_models"] = {hidden: []} if hidden else {}
    monkeypatch.setattr(profiles, "load_spawn_config", lambda: config)
    peer = machines.MachineConfig("other", "remote", claude_bin="/bin/echo", codex_bin="/bin/echo")
    bins = {key + "_bin": "/bin/echo" if key in installed else str(tmp_path / key) for key in ("claude", "codex")}
    local = machines.MachineConfig("local", None, **bins)
    monkeypatch.setattr(machines, "load_machines", lambda: (peer, local))

    async def body(h):
        assert await get(h) == expected
        assert await h.store.get(KEY) is None
        assert await put(h, FOUR) == await get(h) == FOUR
        assert await put(h, THREE) == await get(h) == THREE
    run(tmp_path, body)


def test_cli_write(tmp_path):
    with daemon(tmp_path) as (_, cli):
        def command(action, *values):
            return cli("thread-ledger", "setting", action, KEY, *values, "--json")["value"]
        for value in DEFAULT, THREE, FOUR:
            assert command("set", value) == command("get") == value
            assert query(tmp_path, "SELECT v FROM kv WHERE k=?", (KEY,)) == [{"v": value}]


def test_setup_saves_the_model_of_the_assistant_only_without_a_choice(tmp_path, capsys):
    """The setup command against a real daemon and its operator login."""
    from test_home_setup import tool
    setup = tool("bootstrap_assistant")
    credential = tmp_path / "operator.token"

    def remember(args, model, effort="high"):
        return setup.remember_model(args, credential, dict(provider="claude", model=model, effort=effort))
    with daemon(tmp_path) as (state, cli):
        credential.write_text(state["credential"])
        credential.chmod(0o600)
        args = SimpleNamespace(url=f"ws://127.0.0.1:{state['port']}", timeout=90, physical_host="another-host")
        saved = lambda: [row["v"] for row in query(tmp_path, "SELECT v FROM kv WHERE k=?", (KEY,))]
        # Threads start on the computer of the service, so an assistant elsewhere does not choose for them.
        remember(args, "claude-opus-5-6")
        assert saved() == []
        args.physical_host = "fixture-host"
        assert remember(args, "unknown") is None and saved() == []
        assert "could not be saved" in capsys.readouterr().err
        assert remember(args, "claude-opus-5-6", "medium") == "claude/claude-opus-5-6/medium"
        assert saved() == [cli("thread-ledger", "setting", "get", KEY, "--json")["value"]] == ["claude/claude-opus-5-6/medium"]
        assert remember(args, "claude-sonnet-5-6") == "claude/claude-opus-5-6/medium"
        assert cli("thread-ledger", "setting", "set", KEY, FOUR, "--json")["value"] == FOUR
        assert remember(args, "claude-opus-5-6") == FOUR and saved() == [FOUR]


@pytest.fixture
def local_launchers(monkeypatch):
    monkeypatch.setenv("PENTACLE_MACHINES_JSON", '[{"name":"fixture","claude_bin":"/bin/echo","codex_bin":"/bin/echo"}]')


def test_valid_then_invalid_unchanged(tmp_path, local_launchers):
    with pytest.raises(profiles.SpawnProfileError) as retired:
        profiles.resolve_fresh_spawn(provider="codex", model="gpt-6.1-sol", effort="high")
    assert retired.value.code == "spawn_model_retired"

    async def body(h):
        assert await get(h) == DEFAULT
        assert await put(h, THREE) == await get(h, auth(h)) == THREE
        assert await put(h, FOUR, auth(h)) == await get(h) == FOUR
        for value in BAD:
            with pytest.raises(ValueError, match="^thread_setting_invalid$"):
                await put(h, value)
            assert await h.store.submit(lambda c: c.execute(
                "SELECT v FROM kv WHERE k=?", (KEY,)).fetchone()[0]) == FOUR, value
            assert await get(h) == FOUR, value
    run(tmp_path, body)


def test_reads_after_catalog_retirement(tmp_path, monkeypatch):
    catalog = deepcopy(profiles.load_spawn_config())
    seen_hosts = []
    loads = []
    resolve_default = profiles._default_tuple

    def observe_host(provider, host, config=None):
        seen_hosts.append(host)
        return resolve_default(provider, host, config)

    def load():
        loads.append(True)
        return catalog

    monkeypatch.setattr(profiles, "_default_tuple", observe_host)
    monkeypatch.setattr(profiles, "load_spawn_config", load)

    async def body(h):
        h.ledger.server = SimpleNamespace(local_host="fixture-root")
        assert await put(h, FOUR) == FOUR
        assert "fixture-root" in seen_hosts
        catalog["models"]["codex"]["gpt-6.3-astra"]["spawnable"] = False
        loads.clear()
        assert await get(h) == FOUR
        assert not loads, "setting.get consulted the spawn catalog"
        with pytest.raises(profiles.SpawnProfileError) as exc:
            profiles.resolve_fresh_spawn(provider="codex", model="gpt-6.3-astra", effort="high", host="fixture-root")
        assert exc.value.code == "spawn_model_retired"
        with pytest.raises(ValueError, match="^thread_setting_invalid$"):
            await put(h, FOUR)
        assert await get(h) == FOUR
    run(tmp_path, body)


def test_access(tmp_path, local_launchers):
    async def body(h):
        desk = auth(h)
        ordinary, advisor = await seat(h, OTHER), await seat(h, ADVISOR)
        h.ledger.server = SimpleNamespace(local_host="fixture-root", lane_rulings=SimpleNamespace(
            binding_conn=lambda _: {"state": "ready", **binding(advisor)}))
        for caller in [ordinary, desk | {"session_generation": "stale"},
                       advisor | {"session_generation": "stale"}]:
            with pytest.raises(ValueError, match="^thread_ledger_unauthorized$"):
                await get(h, caller)
            with pytest.raises(ValueError, match="^thread_ledger_unauthorized$"):
                await put(h, THREE, caller)
        with pytest.raises(ValueError, match="^thread_ledger_unauthorized$"):
            await put(h, THREE, advisor)
        assert await get(h, advisor) == DEFAULT
        for caller, value in [(desk, THREE), (OPERATOR, FOUR)]:
            assert await put(h, value, caller) == value
            assert await get(h, caller) == await get(h, advisor) == value
    run(tmp_path, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_explicit_planner_spawn_ignores_setting(ruling_spec_root, held):
    host = "fixture-chat"
    store = Store(":memory:")
    store.start()
    tmux = PaneTmux()
    sessions = assemble_sessions(store, tmux=tmux, local_host=host)
    server = assemble_server(store=store, sessions=sessions, local_host=host,
                             spawnctl=SpawnCtl(store, sessions, tmux=tmux))

    async def actor(name):
        row = await store.open_session(host, name, provider="codex", pane_status="pane_alive")
        return dict(token_verified=True, stream_id=host + ":" + name, session_generation=row["session_generation"])

    desk, advisor = await actor("desk"), await actor("advisor")
    env = {"PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
           "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": host + ":assistant",
           "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": desk["stream_id"],
           "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": desk["session_generation"]}
    if held:
        env["PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID"] = advisor["stream_id"]
    else:
        await store.put("assistant.authority.stream_id", "disabled")
    composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env(env))
    server.assistant_composite = sessions.assistant.front_desk = composite
    try:
        await composite.ensure_projection()
        await server.thread_ledger.initialize()
        await server.thread_ledger.request("setting.set", dict(name=KEY, value=FOUR), desk)
        # This legacy explicit planner has neither a named work item nor a Home source.
        await store.put("thread.home.route.mode", "off")
        msg = dict(type="spawn", role="planner", host=host, session_name="planner",
                   objective="Plan a garden", request_id="plan", idempotency_key="plan",
                   no_thread_reason="Check an explicit planner launch",
                   visibility="hidden", self_close_on_completion=False, parent_stream_id=desk["stream_id"],
                   command="stub", ready_marker="READY", provider="claude", model="claude-fable-5-2",
                   effort="high", _auth_context=desk)
        result = await server._on_spawn(msg)
        if held:
            assert result["type"] == "spawn.pending_ruling" and tmux.created == 0
            await server._on_assistant_ruling(dict(request_id="approve", ruling_request_id=result["ruling_request_id"],
                                                  ruling="approve", _auth_context=advisor))
            await server.lane_rulings.tick()
        else:
            assert result["type"] == "spawn.ok"
        row = await store.fetch_session(host, "planner")
        assert tmux.created == 1 and row["bootstrap_state"] == "ready"
        assert row["effective_model"] == "claude-fable-5-2" and row["effective_effort"] == "high"
        assert row["parent_stream_id"] == desk["stream_id"] and row["self_close_on_completion"] is False
    finally:
        await server.lane_rulings.stop()
        await composite.stop()
        store.stop()
