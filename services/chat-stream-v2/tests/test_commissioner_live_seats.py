"""Live-seat admission through the real spawn path and central writer."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from _shared import spawn_profiles
from main import assemble_server, assemble_sessions
from spawnctl import SpawnCtl, VerbError
from store import Store
from tests.soak import restart_matrix as rm
from tests.test_spawn_idempotency_key_honoring import PerNameTmux


LIMIT_CODE = "commissioner_live_seat_limit"
LIMIT_KEY = "max_live_seats_per_commissioner"


def _defaults(tmp_path, monkeypatch, limit):
    defaults = tmp_path / "spawn_defaults.json"
    policy = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text())
    defaults.write_text(json.dumps({**policy, LIMIT_KEY: limit}))
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", defaults)
    return defaults


def _daemon_entry(tmp_path, defaults):
    entry = tmp_path / "spawn_ceiling_daemon.py"
    entry.write_text(
        "import runpy, sys\nfrom pathlib import Path\n"
        "sys.path[:0] = [str(Path.cwd()), str(Path.cwd().parent)]\n"
        "from module_paths import install\ninstall()\n"
        "from _shared import spawn_profiles\n"
        f"spawn_profiles.SPAWN_DEFAULTS_PATH = Path({str(defaults)!r})\n"
        "runpy.run_path('main.py', run_name='__main__')\n"
    )
    return entry


def test_done_child_still_counts_and_refused_key_retries_after_close(tmp_path, monkeypatch):
    defaults = _defaults(tmp_path, monkeypatch, 2)
    evidence = Path(os.environ.get("PENTACLE_GATE_EVIDENCE_DIR", str(tmp_path / "evidence")))
    entry = _daemon_entry(tmp_path, defaults)
    with rm.cell_env(tmp_path / "ceiling", evidence / "commissioner-ceiling") as cell:
        cell.daemon.entrypoint = str(entry)
        cell.daemon.start()
        rm.seed_seats(cell, "commissioner")
        commissioner = f"{rm.LOCAL_HOST}:commissioner"

        def submit(name):
            return rm.rpc(cell.daemon.url, {
                **rm.spawn_payload(name, "", f"key-{name}", f"request-{name}"),
                "from_stream_id": commissioner,
                "stream_token": rm.token_file(cell, "commissioner").read_text().strip(),
                "parent_stream_id": commissioner,
                "self_close_on_completion": False,
            }, timeout=20)

        first, second = submit("first"), submit("second")
        assert first["type"] == second["type"] == "spawn.ok", (first, second)
        report = rm.finish(rm.cli(cell, "first", "report", "--status", "done",
                                  "--msg-id", "0", "--report-id", "done-first",
                                  "--result", rm.REPORT_RESULT), 20)
        assert report["rc"] == 0, report
        assert cell.sql("SELECT status FROM v2_reports WHERE report_id='done-first'") == [{"status": "done"}]
        assert cell.session_rows("first")[0]["status"] == "open"

        third = submit("third")
        snapshot = cell.snapshot("third-submission", "third")
        cell.note("admission-replies", first=first, second=second, third=third,
                  panes=cell.namespace.session_names())
        assert third.get("error_code") == LIMIT_CODE, (third, snapshot)
        assert third["retryable"] is True
        assert (third["commissioner_stream_id"], third["live_count"], third["limit"]) == (commissioner, 2, 2)
        assert all(not snapshot[key] for key in ("reservations", "sessions", "outcomes", "panes"))
        status = rm.rpc(cell.daemon.url, {"type": "spawn_status", "idempotency_key": "key-third"})
        assert not status["found"]
        capacity = rm.finish(rm.cli(cell, "commissioner", "spawn", "capacity"), 20)
        assert capacity["rc"] == 0, capacity
        readback = json.loads(capacity["stdout"])
        for field in ("commissioner_stream_id", "live_count", "limit"):
            assert readback[field] == third[field]
        denied = rm.finish(rm.cli(cell, "commissioner", "spawn", "capacity", "--commissioner", commissioner), 20)
        assert denied["rc"] != 0 and json.loads(denied["stdout"])["error_code"] == "operator_required"

        closed = rm.finish(rm.cli(cell, "first", "close", f"{rm.LOCAL_HOST}:first"), 20)
        assert closed["rc"] == 0, closed
        assert cell.session_rows("first")[0]["status"] == "closed"
        retry = submit("third")
        assert retry["type"] == "spawn.ok", retry
        assert cell.panes("third") == ["third"]
        log_records = [line for line in cell.daemon.logpath.read_text().splitlines() if LIMIT_CODE in line]
        assert len(log_records) == 1, log_records


class _FixtureTmux(PerNameTmux):
    def __init__(self):
        super().__init__()
        self.environment = {}

    async def new_session(self, name, command, cwd=None, env=None, depends_on=()):
        await super().new_session(name, command, cwd, env)
        self.environment[name] = env

    async def run(self, command, option, target, variable, **kwargs):
        assert command == "show-environment" and option == "-t"
        name = target.removeprefix("=").removesuffix(":")
        return 0, f"{variable}={self.environment[name][variable]}"


class _Hosts:
    def __init__(self, local, remote):
        self.transports = {"local": local, "remote": remote}

    def known(self, host):
        return host in self.transports

    async def ensure_reachable(self, host, operation):
        assert (host, operation) == ("remote", "spawn")

    def tmux_for(self, host):
        return self.transports[host]


@pytest.mark.asyncio
async def test_keyed_and_keyless_claims_race_across_hosts(tmp_path, monkeypatch):
    _defaults(tmp_path, monkeypatch, 1)
    store = Store(":memory:")
    store.start()
    here, there = _FixtureTmux(), _FixtureTmux()
    sessions = assemble_sessions(store, tmux=here, local_host="local")
    ctl = SpawnCtl(store, sessions, tmux=here, hosts=_Hosts(here, there))
    assemble_server(store=store, sessions=sessions, spawnctl=ctl, local_host="local")
    await sessions.open("local", "commissioner", session_generation="current")
    await sessions.open("local", "other", session_generation="current")

    barrier = asyncio.Barrier(2)

    reached = []

    def at_claim(method):
        async def claim(*args, **kwargs):
            reached.append(method.__name__)
            await barrier.wait()
            return await method(*args, **kwargs)
        return claim

    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic_claim_or_replay", at_claim(store.atomic_claim_or_replay))
        patch.setattr(store, "reserve_stream_id", at_claim(store.reserve_stream_id))

        async def launch(host, provider, *, commissioner="commissioner", **fields):
            # The explicit command is an isolated provider fixture. Both native
            # launch paths still use these same writer entry points.
            return await ctl.spawn({
                "host": host, "provider": provider, "command": "fixture", "ready_marker": "READY",
                "objective": "Isolated race fixture",
                "parent_stream_id": f"local:{commissioner}", **fields,
            }, "local")

        try:
            racers = [
                asyncio.create_task(launch("local", "claude", idempotency_key="race")),
                asyncio.create_task(launch("remote", "codex")),
            ]
            _, pending = await asyncio.wait(racers, timeout=10)
            for task in pending:
                task.cancel()
            replies = await asyncio.gather(*racers, return_exceptions=True)
            assert not pending, (reached, replies)
            rows = await store.read(lambda c: c.execute(
                "SELECT host, session_name FROM sessions WHERE status='open' "
                "AND parent_stream_id='local:commissioner' ORDER BY host"
            ).fetchall())
            assert len(rows) == here.created + there.created == 1, (replies, [tuple(r) for r in rows])
            refusals = [reply for reply in replies if isinstance(reply, VerbError)]
            assert len(refusals) == 1 and refusals[0].code == LIMIT_CODE, replies
            patch.undo()
            assert (await launch("local", "claude", commissioner="other"))["type"] == "spawn.ok"
        finally:
            for task in tuple(ctl._background_spawns):
                task.cancel()
            await asyncio.gather(*ctl._background_spawns, return_exceptions=True)
            store.stop()


def test_configuration_default_valid_reloads_and_last_good(tmp_path, monkeypatch):
    defaults = _defaults(tmp_path, monkeypatch, 99)
    shipped = json.loads(defaults.read_text())
    del shipped[LIMIT_KEY]
    defaults.write_text(json.dumps(shipped))
    local = defaults.with_name("spawn_defaults.local.json")

    def replace_local(settings):
        # Rapid in-place writes can keep the same mtime, size and inode.
        staged = local.with_suffix(".json.next")
        staged.write_text(json.dumps({"schema_version": 1, **settings}))
        staged.replace(local)

    assert spawn_profiles.max_live_seats_per_commissioner() == 16
    for limit in (2, 0, 1):
        replace_local({LIMIT_KEY: limit})
        assert spawn_profiles.max_live_seats_per_commissioner() == limit
    for value in (True, -1, 2.5, "3", None):
        replace_local({LIMIT_KEY: value})
        assert spawn_profiles.max_live_seats_per_commissioner() == 1
    replace_local({"host_overrides": {"peer": {LIMIT_KEY: 15}}})
    assert spawn_profiles.max_live_seats_per_commissioner() == 1
    local.unlink()
    assert spawn_profiles.max_live_seats_per_commissioner() == 16


def _operator():
    return {"operator_authenticated": True, "credential_id": "fixture", "operator_principal": "operator:fixture"}


def _actor(stream, generation="current", **extra):
    return {"token_verified": True, "stream_id": stream, "session_generation": generation, **extra}


@pytest.fixture
def admission():
    def setup(store):
        pane = _FixtureTmux()
        sessions = assemble_sessions(store, tmux=pane, local_host="local")
        ctl = SpawnCtl(store, sessions, tmux=pane)
        server = assemble_server(store=store, sessions=sessions, spawnctl=ctl, local_host="local")
        return ctl, server, pane
    return setup


async def _read_capacity(server, commissioner):
    return await server.handlers["spawn.capacity"]({
        "_auth_context": _operator(), "commissioner_stream_id": commissioner,
    })


def _fixture_spawn(name, **extra):
    return {"session_name": name, "command": "fixture", "objective": "Fixture commission", **extra}


def _active_item(ctl, tmp_path):
    from _shared.specs_service import SpecsSubsystem

    spec_id = "spec_fixture__ceiling"
    spec_file = tmp_path / "work/in_progress/fixture__ceiling/spec.md"
    spec_file.parent.mkdir(parents=True)
    spec_file.write_text(f"---\nid: {spec_id}\ntitle: Fixture\nstatus: in_progress\n---\n")
    ctl.specs = SpecsSubsystem(memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda _: None)
    return spec_id


@pytest.mark.asyncio
async def test_default_charges_verified_caller_not_supplied_parent_and_honors_replay(
    tmp_path, monkeypatch, admission,
):
    defaults = _defaults(tmp_path, monkeypatch, 99)
    policy = json.loads(defaults.read_text())
    del policy[LIMIT_KEY]
    defaults.write_text(json.dumps(policy))
    store = Store(":memory:")
    store.start()
    try:
        ctl, server, _ = admission(store)
        spec_id = _active_item(ctl, tmp_path)
        await store.open_session("local", "caller", session_generation="current")
        await store.open_session("local", "different")
        actor = _actor("local:caller")
        for index in range(16):
            result = await ctl.spawn(_fixture_spawn(
                f"worker-{index}", _auth_context=actor, spec_id=spec_id,
                **({"parent_stream_id": "local:different"} if index % 2 else {}),
            ), "local")
            assert result["type"] == "spawn.ok"
        assert (await _read_capacity(server, "local:different"))["live_count"] == 0
        capacity = await _read_capacity(server, "local:caller")
        assert (capacity["live_count"], capacity["limit"]) == (16, 16)

        blocked = _fixture_spawn("blocked", _auth_context=actor, idempotency_key="reuse-at-cap", spec_id=spec_id)
        with pytest.raises(VerbError) as refusal:
            await ctl.spawn(blocked, "local")
        assert refusal.value.code == LIMIT_CODE
        with pytest.raises(VerbError) as collision:
            await ctl.spawn({**blocked, "session_name": "worker-0"}, "local")
        assert collision.value.code == "stream_id_unavailable"
        assert await store.spawn_record_for_key("local", "reuse-at-cap") is None

        local = defaults.with_name("spawn_defaults.local.json")
        local.write_text(json.dumps({"schema_version": 1, LIMIT_KEY: 0}))
        first = await ctl.spawn(blocked, "local")
        assert (await _read_capacity(server, "local:caller"))["live_count"] == 17
        local.write_text(json.dumps({"schema_version": 1, LIMIT_KEY: 1}))
        replay = await ctl.spawn(blocked, "local")
        assert replay["replayed"] and replay["stream_id"] == first["stream_id"]
        with pytest.raises(VerbError) as conflict:
            await ctl.spawn({**blocked, "objective": "Changed material"}, "local")
        assert conflict.value.code == "idempotency_key_conflict"
        assert (await _read_capacity(server, "local:caller"))["live_count"] == 17
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_ruling_and_schedule_keep_recorded_commissioner(tmp_path, monkeypatch, admission):
    _defaults(tmp_path, monkeypatch, 1)
    store = Store(":memory:")
    store.start()
    try:
        ctl, server, _ = admission(store)
        spec_id = _active_item(ctl, tmp_path)
        for name in ("requester", "schedule-owner", "parent"):
            await store.open_session("local", name, session_generation="current")
        ruled = _actor("local:requester", ruled_release=True)
        scheduled = _actor("local:schedule-owner", generation=None, service_authenticated=True,
                           service_actor="daemon:scheduler")
        for identity, name, commissioner in (
            (ruled, "ruled", "local:requester"), (scheduled, "scheduled", "local:schedule-owner"),
        ):
            result = await ctl.spawn(_fixture_spawn(
                name, _auth_context=identity, parent_stream_id="local:parent", spec_id=spec_id,
            ), "local")
            assert result["type"] == "spawn.ok"
            assert (await _read_capacity(server, commissioner))["live_count"] == 1
            with pytest.raises(VerbError) as refusal:
                await ctl.spawn(_fixture_spawn(f"second-{name}", _auth_context=identity, spec_id=spec_id), "local")
            assert refusal.value.code == LIMIT_CODE
        assert (await _read_capacity(server, "local:parent"))["live_count"] == 0
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_reservations_opening_legacy_restart_and_cancel_settlement(tmp_path, monkeypatch, admission):
    _defaults(tmp_path, monkeypatch, 8)
    db = str(tmp_path / "store.db")
    store = Store(db)
    store.start()
    commissioner = "local:caller"
    try:
        ctl, server, _ = admission(store)
        check = ctl.commissioner_claim(
            {"parent_stream_id": commissioner}, target_role=None, restore_generation="",
        )
        assert await store.reserve_stream_id("local", "retained", request_id="retained", nonce="n",
                                             ttl_s=60, commissioner_check=check)
        assert (await _read_capacity(server, commissioner))["live_count"] == 1
        assert await store.record_spawn_intent(
            "local", "retained", {"open_fields": {"parent_stream_id": "local:wrong", "session_generation": "g"}},
            request_id="retained", nonce="n",
        )
        assert await store.reserve_stream_id("local", "legacy", request_id="legacy", ttl_s=60)
        assert await store.record_spawn_intent(
            "local", "legacy", {"open_fields": {"parent_stream_id": commissioner, "session_generation": "legacy-g"}},
            request_id="legacy",
        )
        await store.open_session("local", "old", parent_stream_id=commissioner, session_generation="old-g")
        def legacy_database(conn):
            with conn:
                conn.execute("UPDATE sessions SET commissioner_stream_id=NULL, commissioner_generation=NULL "
                             "WHERE session_name='old'")
                conn.execute("UPDATE v2_stream_reservations SET expires_at=0 WHERE payload IS NOT NULL")
        await store.submit(legacy_database)
    finally:
        store.stop()

    store = Store(db)
    store.start()
    try:
        _, server, _ = admission(store)
        assert (await _read_capacity(server, commissioner))["live_count"] == 3
        opened = await store.open_session("local", "retained", spawn_request_id="retained",
                                          parent_stream_id="local:wrong", session_generation="g")
        assert opened["commissioner_stream_id"] == commissioner
        assert (await _read_capacity(server, commissioner))["live_count"] == 3
        await store.update_session("local", "retained", parent_stream_id="local:reparented")
        assert (await _read_capacity(server, "local:reparented"))["live_count"] == 0
        await store.mark_closed("local", "retained", closed_at="2026-01-01T00:00:00Z", pane_status="pane_dead")
        assert (await _read_capacity(server, commissioner))["live_count"] == 3
        assert await store.release_stream_id_fenced("local", "retained", "retained", cleanup_confirmed=True)
        reopened = await store.open_session("local", "retained", parent_stream_id="local:reparented")
        assert reopened["commissioner_stream_id"] == "local:reparented"
        assert (await _read_capacity(server, commissioner))["live_count"] == 2

        cancelled = await store.cancel_reservation_fenced("local", "legacy", "legacy")
        assert cancelled["status"] == "cancelled"
        assert (await _read_capacity(server, commissioner))["live_count"] == 2
        assert not await store.release_stream_id_fenced("local", "legacy", "legacy")
        assert await store.release_stream_id_fenced("local", "legacy", "legacy", cleanup_confirmed=True)
        assert (await _read_capacity(server, commissioner))["live_count"] == 1
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_exemptions_use_current_binding_and_private_restore_identity(tmp_path, monkeypatch, admission):
    from account_runtime import AccountRuntime
    from assistant_composite import AssistantComposite, AssistantCompositeConfig

    _defaults(tmp_path, monkeypatch, 1)
    store = Store(":memory:")
    store.start()
    try:
        ctl, server, _ = admission(store)
        spec_id = _active_item(ctl, tmp_path)
        primary = "local:primary"
        await store.open_session("local", "primary", session_generation="current")
        await store.open_session("local", "existing", parent_stream_id=primary)
        config = AssistantCompositeConfig.from_env({
            "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
            "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "local:assistant",
            "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": primary,
            "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": "current",
        })
        server.assistant_composite = AssistantComposite(store, config=config)
        runtime = AccountRuntime(store, ctl.sessions)
        runtime.server = server
        server.account_runtime = runtime
        with pytest.raises(VerbError) as spoofed:
            await ctl.spawn(_fixture_spawn(
                "spoofed", role="assistant", _session_generation="c" * 32,
                _auth_context={**_operator(), "operator_authority_source": "stream_token"},
                parent_stream_id=primary,
            ), "local")
        assert spoofed.value.code == LIMIT_CODE
        assert (await ctl.spawn(_fixture_spawn(
            "primary-child", _auth_context=_actor(primary), parent_stream_id=primary, spec_id=spec_id,
        ), "local"))["type"] == "spawn.ok"
        assert (await ctl.spawn(_fixture_spawn(
            "operator-child", _auth_context=_operator(), parent_stream_id=primary,
        ), "local"))["type"] == "spawn.ok"
        assert (await ctl.spawn(_fixture_spawn(
            "restore", _auth_context={"service_authenticated": True, "service_actor": "daemon:scheduler",
                                       "stream_id": primary}, _session_generation="c" * 32,
        ), "local"))["type"] == "spawn.ok"
        assert (await store.fetch_session("local", "restore"))["commissioner_stream_id"] == ""
        assert (await _read_capacity(server, primary))["live_count"] == 3
        # The old generation's binding must not exempt a valid new token for
        # a fresh generation reusing the same stream name.
        await store.open_session("local", "primary", session_generation="replacement")
        with pytest.raises(VerbError) as stale:
            await ctl.spawn(_fixture_spawn(
                "replacement-child", _auth_context=_actor(primary, "replacement"), parent_stream_id=primary,
            ), "local")
        assert stale.value.code == LIMIT_CODE
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_confirmed_failed_launch_gives_back_its_slot(tmp_path, monkeypatch, admission):
    _defaults(tmp_path, monkeypatch, 1)
    store = Store(":memory:")
    store.start()
    try:
        ctl, server, pane = admission(store)
        parent = "local:caller"
        await ctl.sessions.open("local", "caller")

        async def fail(*args, **kwargs):
            raise VerbError("fixture_create_failed", "The test transport did not create a pane.")

        with monkeypatch.context() as patch:
            patch.setattr(pane, "new_session", fail)
            with pytest.raises(VerbError) as failed:
                await ctl.spawn(_fixture_spawn("failed", parent_stream_id=parent, idempotency_key="failed"), "local")
            assert failed.value.code == "fixture_create_failed"
        assert (await _read_capacity(server, parent))["live_count"] == 0
        assert (await ctl.spawn(_fixture_spawn("replacement", parent_stream_id=parent), "local"))["type"] == "spawn.ok"
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_protected_handoff_reservation_does_not_use_an_ordinary_slot(
    tmp_path, monkeypatch, admission,
):
    from assistant_policy import AssistantPolicy

    _defaults(tmp_path, monkeypatch, 1)
    store = Store(":memory:")
    store.start()
    try:
        ctl, server, _ = admission(store)
        monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")
        ctl.sessions.assistant = AssistantPolicy(store, local_host="local")
        await store.open_session("local", "protected", session_generation="current", role="assistant")
        await store.open_session("local", "ordinary", session_generation="current", role="worker")
        for name in ("ordinary", "protected"):
            await store.open_session("local", f"{name}-child", parent_stream_id=f"local:{name}")

        def check(name, target_role):
            source = f"local:{name}"
            return ctl.commissioner_claim(
                {"_auth_context": _actor(source), "handoff": True, "handoff_from_stream_id": source},
                target_role=target_role, restore_generation="",
            )

        with pytest.raises(VerbError) as denied:
            await store.reserve_stream_id("local", "ordinary-next", request_id="replace-ordinary",
                                          ttl_s=60, commissioner_check=check("ordinary", "assistant"))
        assert denied.value.code == LIMIT_CODE
        assert await store.reserve_stream_id("local", "protected-next", request_id="replace-protected",
                                             ttl_s=60, commissioner_check=check("protected", "assistant"))
        assert (await _read_capacity(server, "local:protected"))["live_count"] == 1
        [reservation] = await store.reservations()
        assert reservation["commissioner_stream_id"] == ""
    finally:
        store.stop()


def test_parentless_cli_spawn_charges_its_authenticated_seat(tmp_path, monkeypatch):
    defaults = _defaults(tmp_path, monkeypatch, 2)
    entry = _daemon_entry(tmp_path, defaults)
    evidence = Path(os.environ.get("PENTACLE_GATE_EVIDENCE_DIR", str(tmp_path / "evidence")))
    with rm.cell_env(tmp_path / "parentless", evidence / "commissioner-parentless") as cell:
        cell.daemon.entrypoint = str(entry)
        rm.commission_work(cell)
        cell.daemon.start()
        rm.link_commission_lane(cell)
        rm.seed_seats(cell, "commissioner", spec_id=rm.COMMISSION_SPEC)
        caller = f"{rm.LOCAL_HOST}:commissioner"
        arguments = (
            "spawn", "--provider", "claude", "--model", "claude-opus-5-5", "--effort", "high",
            "--top-level", "--role", "worker", "--spec-id", rm.COMMISSION_SPEC,
            "--objective", "Spawn a parentless child as the authenticated test seat",
            "--request-id", "parentless-fixture", "--idempotency-key", "parentless-fixture",
        )

        result = rm.finish(rm.cli(cell, "commissioner", *arguments), 30)
        assert result["rc"] == 0, result
        reply = json.loads(result["stdout"])
        _, name = reply["stream_id"].split(":", 1)
        rows = cell.sql(
            "SELECT parent_stream_id, commissioner_stream_id FROM sessions WHERE session_name=?",
            (name,),
        )
        capacity = rm.finish(rm.cli(cell, "commissioner", "spawn", "capacity"), 20)
        assert capacity["rc"] == 0, capacity
        readback = json.loads(capacity["stdout"])
        cell.note("parentless-commission", rows=rows, capacity=readback)
        assert rows == [{"parent_stream_id": None, "commissioner_stream_id": caller}]
        assert (readback["commissioner_stream_id"], readback["live_count"], readback["limit"]) == (caller, 1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", [{}, {"idempotency_key": "pane-collision"}], ids=["keyless", "keyed"])
async def test_existing_pane_name_takes_precedence_over_full_commissioner(
    tmp_path, monkeypatch, caplog, admission, claim,
):
    from commissioner_capacity import log

    _defaults(tmp_path, monkeypatch, 1)
    caplog.set_level("INFO", logger=log.name)
    store = Store(":memory:")
    store.start()
    try:
        ctl, server, pane = admission(store)
        caller = "local:commissioner"
        await ctl.sessions.open("local", "commissioner")
        await ctl.sessions.open("local", "existing", parent_stream_id=caller)
        pane.live.add("pane-only")
        assert (await _read_capacity(server, caller))["live_count"] == 1
        assert await store.fetch_session("local", "pane-only") is None

        with pytest.raises(VerbError) as collision:
            await ctl.spawn(_fixture_spawn("pane-only", parent_stream_id=caller, **claim), "local")
        assert collision.value.code == "stream_id_unavailable"
        assert pane.live == {"pane-only"} and pane.created == 0
        assert await store.reservations() == []
        assert not any(record.message.startswith(LIMIT_CODE) for record in caplog.records)
    finally:
        store.stop()
