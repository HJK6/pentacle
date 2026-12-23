"""Guarded home-lane-only filing without enabling general evolution."""

import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from sessions import VerbError
from test_assistant_owed import auth
from test_thread_brief import LANE, OPERATOR
from test_thread_leads import seat
from test_thread_organization import SECOND, lanes
from test_thread_publish_tags import run
from test_thread_record import rpc
from test_thread_registry import command, configure


async def home_only_setup(h):
    await configure(h)
    await h.store.submit(lanes)
    desk = auth(h)
    identity = (await command(h, "open", caller=desk, title="Synthetic thread"))["thread_id"]
    lead = await seat(h)
    await command(h, "lead.set", identity, caller=desk, stream=lead["stream_id"])
    await rpc(h, "setting.set", name="thread.append.v2.enabled", value="on")
    await rpc(h, "setting.set", name="thread.legacy.cutoff", value="on")
    return desk, identity, lead


def request(identity, lane, sequence):
    return dict(thread_id=identity, filing_mode="home_lane_v1", home_lane=lane,
                expected_filing=sequence)


def test_exact_lead_and_desk_file_move_clear_with_evolution_off(tmp_path):
    from test_thread_registry import BASE, ENABLED

    async def body(h):
        desk, identity, lead = await home_only_setup(h)
        initial = await rpc(h, "thread.show", lead, thread_id=identity, include_context=True)
        assert initial["filing"]["sequence"] == 0
        await rpc(h, "setting.set", name="thread.tags.kinds", value=BASE)
        with pytest.raises(VerbError, match="thread_disabled"):
            await rpc(h, "thread.file", lead, **request(identity, None, 0))
        await rpc(h, "setting.set", name="thread.tags.kinds", value=ENABLED)
        with pytest.raises(VerbError, match="thread_filing_stale"):
            await rpc(h, "thread.file", lead, **request(identity, None, False))
        await rpc(h, "setting.set", name="thread.append.v2.enabled", value="off")
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await rpc(h, "thread.file", lead, **request(identity, None, 0))
        await rpc(h, "setting.set", name="thread.append.v2.enabled", value="on")
        first = await rpc(h, "thread.file", lead, **request(identity, LANE, 0))
        assert first["home_lane"] == LANE and first["sequence"] > 0
        assert not first["operator_override"]
        moved = await rpc(h, "thread.file", desk, **request(identity, SECOND, first["sequence"]))
        assert moved["home_lane"] == SECOND and not moved["operator_override"]
        cleared = await rpc(h, "thread.file", lead, **request(identity, None, moved["sequence"]))
        assert cleared["home_lane"] is None and cleared["sequence"] > moved["sequence"]
        assert cleared["color_key"] == "gray"
        before = await h.store.submit(lambda c: snapshot(c, identity))
        assert await rpc(h, "thread.file", lead, **request(identity, None, cleared["sequence"])) == cleared
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
        with pytest.raises(VerbError, match="thread_filing_stale"):
            await rpc(h, "thread.file", lead, **request(identity, None, moved["sequence"]))
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", OPERATOR, **request(identity, LANE, cleared["sequence"]))
        shown = await rpc(h, "thread.show", lead, thread_id=identity, include_context=True)
        assert shown["filing"] == {key: cleared[key] for key in shown["filing"]}
        assert shown["lead"] == initial["lead"]
        assert (await rpc(h, "setting.get", name="thread.evolution.writes"))["value"] == "off"
    run(tmp_path, body)


def snapshot(conn, identity):
    events = [tuple(row) for row in conn.execute("""SELECT sequence,operation,actor,actor_generation
        FROM v2_thread_events WHERE thread_id=? ORDER BY sequence""", (identity,))]
    tags = [tuple(row) for row in conn.execute("""SELECT subject_id,target_kind,target_id,retired_at,set_by,set_generation
        FROM v2_thread_tags WHERE subject_kind='thread_event' AND subject_id IN (
            SELECT CAST(sequence AS TEXT) FROM v2_thread_events WHERE thread_id=?) ORDER BY id""", (identity,))]
    entries = [tuple(row) for row in conn.execute("""SELECT subject_id,detail,pointer_json
        FROM v2_thread_entries WHERE subject_kind='thread_event' AND subject_id IN (
            SELECT CAST(sequence AS TEXT) FROM v2_thread_events WHERE thread_id=?) ORDER BY subject_id""", (identity,))]
    return events, (tags, entries)


def test_conflicts_and_marked_payload_are_strict(tmp_path):
    async def body(h):
        desk, identity, lead = await home_only_setup(h)
        first = await rpc(h, "thread.file", desk, **request(identity, LANE, 0))
        current = request(identity, LANE, first["sequence"])
        def foreign_lane(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES ('wl-foreign','foreign:assistant','execution','Foreign','active','2026-01-01','2026-01-01')""")
        await h.store.submit(foreign_lane)
        before = await h.store.submit(lambda c: snapshot(c, identity))
        for args in (current | {"filing_mode": None}, current | {"filing_mode": "legacy"},
                     current | {"register_chat": {}}, current | {"linked_lanes": []}, current | {"goal": None},
                     current | {"actor": lead["stream_id"]}, current | {"home_lane": "wl-missing"},
                     current | {"home_lane": "wl-foreign"},
                     {key: value for key, value in current.items() if key not in {"home_lane"}},
                     {key: value for key, value in current.items() if key not in {"expected_filing"}}):
            with pytest.raises(VerbError, match="thread_filing_invalid"):
                await rpc(h, "thread.file", desk, **args)
        for invalid in (True, False, None, -1, str(first["sequence"]), float(first["sequence"]), 0):
            with pytest.raises(VerbError, match="thread_filing_stale"):
                await rpc(h, "thread.file", desk, **(current | {"expected_filing": invalid}))
        await rpc(h, "setting.set", name="thread.evolution.writes", value="on")
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await rpc(h, "thread.file", desk, **current)
        with pytest.raises(VerbError, match="thread_filing_invalid"):
            await rpc(h, "thread.file", desk, **(current | {"filing_mode": None}))
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", lead, thread_id=identity, home_lane=LANE, expected_filing=0)
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", lead | {"scoped_principal": "fixture-scope"}, **current)
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
        second, third = await asyncio.gather(
            rpc(h, "thread.file", lead, **request(identity, SECOND, first["sequence"])),
            rpc(h, "thread.file", desk, **request(identity, None, first["sequence"])),
            return_exceptions=True)
        winner, = [item for item in (second, third) if isinstance(item, dict)]
        loser, = [item for item in (second, third) if isinstance(item, VerbError)]
        assert loser.code == "thread_filing_stale"
        back = await rpc(h, "thread.file", desk, **request(identity, LANE, winner["sequence"]))
        with pytest.raises(VerbError, match="thread_filing_stale"):
            await rpc(h, "thread.file", desk, **current)
        assert back["sequence"] > first["sequence"]
        after = await h.store.submit(lambda c: snapshot(c, identity))
        assert len(after[0]) == len(before[0]) + 2
        assert after[0][:len(before[0])] == before[0]
        assert after[0][-1][2:] == (desk["stream_id"], desk["session_generation"])
    run(tmp_path, body)


def test_former_and_wrong_lead_refused_and_locked_clear_preserved(tmp_path, monkeypatch):
    import thread_leads
    from test_thread_leads import NEXT

    async def body(h):
        desk, identity, lead = await home_only_setup(h)
        other = await seat(h, NEXT)
        before = await h.store.submit(lambda c: snapshot(c, identity))
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", other, **request(identity, LANE, 0))
        # A separate read grant, including a lane executor projection, is
        # insufficient for this write without an exact current lead binding.
        with monkeypatch.context() as patch:
            patch.setattr(thread_leads, "lead_may_read", lambda *_: True)
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await rpc(h, "thread.file", other, **request(identity, LANE, 0))
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", lead | {"session_generation": "stale"}, **request(identity, LANE, 0))
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
        await command(h, "lead.set", identity, caller=desk, stream=other["stream_id"])
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", lead, **request(identity, LANE, 0))
        first = await rpc(h, "thread.file", other, **request(identity, LANE, 0))
        await rpc(h, "setting.set", name="thread.evolution.writes", value="on")
        locked = await rpc(h, "thread.file", OPERATOR, thread_id=identity, home_lane=None,
                           expected_filing=first["sequence"])
        assert locked["operator_override"] and locked["home_lane"] is None
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        before = await h.store.submit(lambda c: snapshot(c, identity))
        for caller in (desk, other):
            for sequence in (0, locked["sequence"]):
                with pytest.raises(VerbError, match="thread_filing_locked"):
                    await rpc(h, "thread.file", caller, **request(identity, None, sequence))
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
    run(tmp_path, body)


def test_queued_lead_change_and_failed_tag_write_are_atomic(tmp_path, monkeypatch):
    import thread_tags
    from test_thread_leads import NEXT

    async def body(h):
        desk, identity, lead = await home_only_setup(h)
        other = await seat(h, NEXT)
        queued, release = asyncio.Event(), asyncio.Event()
        writer = h.ledger.write

        async def pause(fn, **options):
            queued.set()
            await asyncio.wait_for(release.wait(), 5)
            return await writer(fn, **options)

        with monkeypatch.context() as patch:
            patch.setattr(h.ledger, "write", pause)
            pending = asyncio.create_task(rpc(h, "thread.file", lead, **request(identity, LANE, 0)))
            await asyncio.wait_for(queued.wait(), 5)
            patch.setattr(h.ledger, "write", writer)
            await command(h, "lead.set", identity, caller=desk, stream=other["stream_id"])
            before = await h.store.submit(lambda c: snapshot(c, identity))
            release.set()
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await pending
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before

        add = thread_tags.add_tags

        def fail_after_tags(*args, **kwargs):
            add(*args, **kwargs)
            raise ValueError("synthetic_commit_failure")

        with monkeypatch.context() as patch:
            patch.setattr(thread_tags, "add_tags", fail_after_tags)
            with pytest.raises(VerbError, match="synthetic_commit_failure"):
                await rpc(h, "thread.file", other, **request(identity, LANE, 0))
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
        original = h.ledger.request

        async def lose_reply(action, args, caller):
            await original(action, args, caller)
            raise ConnectionError("synthetic reply lost after commit")

        with monkeypatch.context() as patch:
            patch.setattr(h.ledger, "request", lose_reply)
            with pytest.raises(ConnectionError, match="synthetic reply lost"):
                await rpc(h, "thread.file", other, **request(identity, LANE, 0))
        committed = await h.store.submit(lambda c: snapshot(c, identity))
        # Read back after ambiguous delivery. Repeating the stale sequence always conflicts.
        assert len(committed[0]) == len(before[0]) + 1
        with pytest.raises(VerbError, match="thread_filing_stale"):
            await rpc(h, "thread.file", other, **request(identity, LANE, 0))
        shown = await rpc(h, "thread.show", other, thread_id=identity, include_context=True)
        assert shown["filing"]["sequence"] == committed[0][-1][0]
        assert await h.store.submit(lambda c: snapshot(c, identity)) == committed
    run(tmp_path, body)


def test_prior_linked_goal_and_closed_thread_refused(tmp_path):
    from test_thread_brief import GOAL

    async def body(h):
        desk, identity, lead = await home_only_setup(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="on")
        filed = await rpc(h, "thread.file", desk, thread_id=identity, home_lane=LANE,
                          linked_lanes=[SECOND], goal=GOAL, expected_filing=0)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        before = await h.store.submit(lambda c: snapshot(c, identity))
        for caller in (desk, lead):
            with pytest.raises(VerbError, match="thread_filing_invalid"):
                await rpc(h, "thread.file", caller, **request(identity, SECOND, filed["sequence"]))
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
        await rpc(h, "setting.set", name="thread.evolution.writes", value="on")
        show = await command(h, "show", identity)
        await command(h, "finish", identity, request_id="fixture-finish", expected_revision=show["revision"],
                      reason="Fixture closed to filing", evidence="Synthetic completed work")
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        before = await h.store.submit(lambda c: snapshot(c, identity))
        with pytest.raises(VerbError, match="thread_not_open"):
            await rpc(h, "thread.file", desk, **request(identity, None, filed["sequence"]))
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
    run(tmp_path, body)


async def isolated_cli(h, root, stream, *args, token, json_output=True, expected=0):
    """Use the actual CLI parser and a disposable seat credential on the fixture socket."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PENTACLE_", "AGENT_ORCH_")) and key not in {"TMUX", "TMUX_PANE"}}
    service = Path(__file__).resolve().parents[1]
    env.update(PYTHONPATH=os.pathsep.join(map(str, (service.parent, service.parent / "agent-orch"))),
               XDG_CONFIG_HOME=str(root / "config"), XDG_STATE_HOME=str(root / "state"),
               XDG_DATA_HOME=str(root / "data"), AGENT_ORCH_RUNTIME_DIR=str(root / "cli-runtime"),
               AGENT_ORCH_WS_URL=f"ws://127.0.0.1:{h.server.port}", AGENT_ORCH_STREAM_ID=stream,
               AGENT_ORCH_STREAM_TOKEN=token, AGENT_ORCH_TOKEN="", PYTHONDONTWRITEBYTECODE="1")
    tail = ["--json"] if json_output else []
    process = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", "thread-ledger",
                                                   *args, *tail, env=env, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await asyncio.wait_for(process.communicate(), 20)
    assert process.returncode == expected, (stdout.decode(), stderr.decode())
    return json.loads(stdout) if json_output else stdout.decode()


def test_renamed_operator_plus_uses_guarded_filing_on_real_socket(tmp_path, monkeypatch):
    import launch
    from smoke.test_connection_logging_socket import _connection
    from test_advisor_rule_forward import seat as socket_seat
    from test_assistant_composite_addressing import SEAT_A, _run
    from test_thread_plus_manual import Pane
    from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare

    first_lane, second_lane = "wl-plus-first", "wl-plus-second"

    async def journey(h):
        ledger, _ = await prepare(h)
        pane = Pane()
        machine = _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane,
                                                         machine=machine))

        def seed(conn):
            with conn:
                for lane in (first_lane, second_lane):
                    conn.execute("""INSERT INTO v2_assistant_composite_lanes
                        (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                        VALUES (?,?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""",
                        (lane, ledger.composite_stream))

        await h.store.submit(seed)
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            spawned = await client.rpc(SPAWN, request_id="lane-filing-plus", **choice())
            identity, binding = spawned["thread_id"], spawned["chat"]
            async with socket_seat(h, SEAT_A) as desk:
                renamed = await desk("thread_ledger.thread.rename", thread_id=identity, title="Renamed Plus fixture")
                assert renamed["type"] == "thread_ledger.thread.rename.ok"
                before = await client.rpc("thread_ledger.thread.show", thread_id=identity, include_context=True,
                                          append_protocol="composite_v2")
                assert before["chat"] == binding and before["filing"]["sequence"] == 0
                legacy = await desk("thread_ledger.thread.file", thread_id=identity, home_lane=first_lane,
                                    expected_filing=0)
                assert legacy["error_code"] == "thread_public_append_unauthorized"
                first = await desk("thread_ledger.thread.file", **request(identity, first_lane, 0))
                assert first["type"] == "thread_ledger.thread.file.ok", first
                assert first["home_lane"] == first_lane and not first["operator_override"]
            initial_events = await h.store.submit(lambda c: snapshot(c, identity))

            def unavailable(conn, source):
                raise RuntimeError("synthetic standing check unavailable")

            token = Path(launch.stream_token_file_for(machine, binding["stream_id"].split(":", 1)[1])).read_text()
            lead_auth = {"from_stream_id": binding["stream_id"], "stream_token": token}
            async with _connection(h.server) as lead:
                assert (await lead.hello(client="agent-orch", subscribe={"snapshot": False, "mode": "rpc"},
                                         **lead_auth))[0]["type"] == "ready"
                for checker, error in ((lambda c, s: True, "thread_public_append_unauthorized"),
                                       (lambda c, s: None, "thread_public_append_audience_unavailable"),
                                       (unavailable, "thread_public_append_audience_unavailable")):
                    ledger.public_append_standing_checker = checker
                    denied = await lead.rpc("thread_ledger.thread.file", **lead_auth,
                                            **request(identity, second_lane, first["sequence"]))
                    assert denied["error_code"] == error
                    assert await h.store.submit(lambda c: snapshot(c, identity)) == initial_events
            ledger.public_append_standing_checker = lambda c, s: False
            cli = await isolated_cli(h, tmp_path, binding["stream_id"], "thread", "show", identity, "--include-context", token=token)
            assert cli["filing"]["sequence"] == first["sequence"]
            moved = await isolated_cli(h, tmp_path, binding["stream_id"], "thread", "file", identity,
                                       "--expected-filing", str(first["sequence"]), "--home-lane", second_lane, token=token)
            assert moved["home_lane"] == second_lane
            plain = await isolated_cli(h, tmp_path, SEAT_A, "thread", "file", identity,
                                       "--expected-filing", str(moved["sequence"]), "--clear",
                                       token="synthetic-seat-token-" + SEAT_A.split(":", 1)[1], json_output=False)
            assert "unassigned" in plain and "sequence" in plain
            after = await client.rpc("thread_ledger.thread.show", thread_id=identity, include_context=True,
                                         append_protocol="composite_v2")
            assert after["filing"]["home_lane"] is None and after["filing"]["sequence"] > moved["sequence"]
            assert after["chat"] == before["chat"] and after["lead"] == before["lead"]
            assert after.get("append_target") == before.get("append_target")
            assert not h.tmux.inputs
            events, (tags, entries) = await h.store.submit(lambda c: snapshot(c, identity))
            assert [e[2:] for e in events if e[1] == "filed"] == [
                (SEAT_A, h.gen[SEAT_A]), (binding["stream_id"], binding["generation"]), (SEAT_A, h.gen[SEAT_A])]
            filed_ids = {str(e[0]) for e in events if e[1] == "filed"}
            assert [tag[1:3] for tag in tags if tag[0] in filed_ids] == [("lane", first_lane), ("lane", second_lane)]
            assert sum(row[0] in filed_ids for row in entries) == 3

            # An ordinary registration whose Chat is also a private source
            # must not be rescued by the historical Plus tuple.
            async with socket_seat(h, SEAT_A) as desk:
                private = await desk("thread_ledger.thread.open", title="Inconsistent fixture source")
                private_id = private["thread_id"]

                def private_member(conn):
                    with conn:
                        conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,'digest','{}')",
                                     (private_id, "fixture-private", "operator:fixture"))
                        turn = conn.execute("""INSERT INTO v2_thread_direct_turns(thread_id,request_id,input_digest)
                            VALUES (?,'fixture-private-turn','digest')""", (private_id,)).lastrowid
                        conn.execute("""INSERT INTO v2_thread_direct_attempts(turn_id,stream_id,generation,send_key)
                            VALUES (?,?,?,'fixture-private-send')""", (turn, binding["stream_id"], binding["generation"]))
                    return turn

                turn = await h.store.submit(private_member)
                before = await h.store.submit(lambda c: snapshot(c, identity))
                denied = await desk("thread_ledger.thread.file", **request(identity, first_lane, after["filing"]["sequence"]))
                assert denied["error_code"] == "thread_public_append_unauthorized"
                assert await h.store.submit(lambda c: snapshot(c, identity)) == before

                def restore(conn):
                    with conn:
                        conn.execute("DELETE FROM v2_thread_direct_attempts WHERE turn_id=?", (turn,))
                        conn.execute("DELETE FROM v2_thread_direct_turns WHERE turn_id=?", (turn,))
                        conn.execute("DELETE FROM v2_thread_direct_starts WHERE thread_id=?", (private_id,))
                await h.store.submit(restore)

            def contradictory_origin(conn):
                opening = conn.execute("SELECT sequence FROM v2_thread_events WHERE thread_id=? AND operation='opened'",
                                       (identity,)).fetchone()[0]
                with conn:
                    conn.execute("INSERT INTO v2_thread_public_origins VALUES (?,?,?,?,?)",
                                 (identity, ledger.composite_stream, SEAT_A, h.gen[SEAT_A], opening))

            await h.store.submit(contradictory_origin)
            before = await h.store.submit(lambda c: snapshot(c, identity))
            async with socket_seat(h, SEAT_A) as desk:
                denied = await desk("thread_ledger.thread.file", **request(identity, first_lane, after["filing"]["sequence"]))
                assert denied["error_code"] == "thread_public_append_unauthorized"
            assert await h.store.submit(lambda c: snapshot(c, identity)) == before

    _run(tmp_path, journey, front_desk=True)


def test_queued_desk_change_refuses_prior_binding(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_direct import prepare
    from test_thread_record import enable

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        successor = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
        identity = (await rpc(h, "thread.open", desk, title="Queued filing"))["thread_id"]
        def lane(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES ('wl-queue',?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""",
                    (ledger.composite_stream,))
        await h.store.submit(lane)
        writer = ledger.write
        queued, release = asyncio.Event(), asyncio.Event()

        async def pause(fn, **kwargs):
            queued.set()
            await asyncio.wait_for(release.wait(), 5)
            return await writer(fn, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(ledger, "write", pause)
            pending = asyncio.create_task(rpc(h, "thread.file", desk, **request(identity, "wl-queue", 0)))
            await asyncio.wait_for(queued.wait(), 5)
            patch.setattr(ledger, "write", writer)
            await h.move_to_b()
            before = await h.store.submit(lambda c: snapshot(c, identity))
            release.set()
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await pending
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
        result = await rpc(h, "thread.file", successor, **request(identity, "wl-queue", 0))
        assert result["home_lane"] == "wl-queue"
        events, _ = await h.store.submit(lambda c: snapshot(c, identity))
        assert events[-1][2:] == (SEAT_B, h.gen[SEAT_B])
    _run(tmp_path, journey, front_desk=True)


def test_manual_plus_replacement_filing_survives_ledger_restart(tmp_path, monkeypatch):
    import test_send_semantics
    from store import Store
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_overlap import restart
    from test_thread_plus_manual import Pane, die, seat as bound_seat
    from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "filing-restart.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        pane = Pane()
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane,
                                                         machine=_native_machine(tmp_path)))
        def lane(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES ('wl-manual',?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""",
                    (ledger.composite_stream,))
        await h.store.submit(lane)
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            spawned = await client.rpc(SPAWN, request_id="lane-filing-manual", **choice())
            identity, old = spawned["thread_id"], spawned["chat"]
            await die(h, pane, old)
            desk, lead = bound_seat(h, SEAT_A), bound_seat(h, SEAT_B)
            await command(h, "lead.set", identity, caller=desk, stream=SEAT_B)
            before = await rpc(h, "thread.show", desk, thread_id=identity, include_context=True)
            filed = await rpc(h, "thread.file", lead, **request(identity, "wl-manual", 0))
            assert filed["home_lane"] == "wl-manual"
            ledger, _ = await restart(h, ledger)
            h.composite.thread_ledger = ledger
            h.server.handlers.update(ledger.wire_handlers())
            after = await client.rpc("thread_ledger.thread.show", thread_id=identity, include_context=True)
            assert after["filing"]["sequence"] == filed["sequence"] and after["lead"] == before["lead"]
            overview = await client.rpc("thread_ledger.thread.list", include_context=True, overview=True)
            item, = [item for item in overview["threads"] if item["thread_id"] == identity]
            assert item["filing"] == after["filing"]
            history = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
            assert sum(row["detail"] == "filed" for row in history["entries"]) == 1
            assert not h.tmux.inputs
    _run(tmp_path, journey, front_desk=True)


def test_genuine_direct_start_cannot_be_filed_by_desk_or_lead(tmp_path, monkeypatch):
    from spawnctl import SpawnCtl
    from test_assistant_composite_addressing import SEAT_A, _run
    from test_thread_direct import direct, prepare, start_args
    from test_thread_plus_manual import Pane
    from test_thread_spawn import _native_machine
    from test_thread_record import enable

    async def journey(h):
        ledger, _ = await prepare(h)
        pane = Pane()
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane,
                                                         machine=_native_machine(tmp_path)))
        started = await direct(h, "start", start_args())
        identity = started["thread_id"]
        assert started["lead"]
        await enable(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        lead = {"token_verified": True, "stream_id": started["lead"]["stream_id"],
                "session_generation": started["lead"]["generation"]}

        def source(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES ('wl-direct',?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""",
                    (ledger.composite_stream,))
            assert conn.execute("SELECT 1 FROM v2_thread_direct_starts WHERE thread_id=?", (identity,)).fetchone()
            return snapshot(conn, identity)

        before = await h.store.submit(source)
        for caller in (desk, lead):
            with pytest.raises(VerbError, match="thread_public_append_unauthorized|thread_ledger_unauthorized"):
                await rpc(h, "thread.file", caller, **request(identity, "wl-direct", 0))
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
    _run(tmp_path, journey, front_desk=True)


def test_protected_home_remains_unavailable_for_marked_filing(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SEAT_A, _run
    from test_thread_assets import protected_home
    from test_thread_direct import prepare

    async def journey(h):
        ledger, _ = await prepare(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        identity = await protected_home(h, tmp_path, monkeypatch)
        desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        def source(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES ('wl-home',?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""",
                    (ledger.composite_stream,))
            return snapshot(conn, identity)
        before = await h.store.submit(source)
        with pytest.raises(VerbError, match="thread_not_found"):
            await rpc(h, "thread.file", desk, **request(identity, "wl-home", 0))
        assert await h.store.submit(lambda c: snapshot(c, identity)) == before
    _run(tmp_path, journey, front_desk=True)


def test_cli_filing_and_clear_survive_real_daemon_restart(tmp_path):
    import sqlite3
    from smoke.test_assistant_brief_socket import operator_rpc
    from test_assistant_batched_replies import COMPOSITE, daemon
    from test_thread_registry import ENABLED

    with daemon(tmp_path) as (state, cli):
        cli("thread-ledger", "setting", "set", "thread.tags.kinds", ENABLED, "--json")
        result = asyncio.run(operator_rpc(state, {"type": "thread_ledger.setting.set",
                                                  "name": "thread.append.v2.enabled", "value": "on"}))
        assert result["type"] == "thread_ledger.setting.set.ok"
        identity = cli("thread-ledger", "thread", "open", "--title", "Persistent filing", "--json")["thread_id"]
    # Seed the disposable lane inventory while its fixture daemon is stopped.
    with sqlite3.connect(tmp_path / "sessions.db") as conn:
        conn.execute("""INSERT INTO v2_assistant_composite_lanes
            (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
            VALUES ('wl-restart',?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""", (COMPOSITE,))
    with daemon(tmp_path) as (_, cli):
        prior = cli("thread-ledger", "thread", "show", identity, "--include-context", "--json")["filing"]
        assert prior["sequence"] == 0 and prior["home_lane"] is None
        filed = cli("thread-ledger", "thread", "file", identity, "--expected-filing", "0",
                    "--home-lane", "wl-restart", "--json")
        cleared = cli("thread-ledger", "thread", "file", identity, "--expected-filing", str(filed["sequence"]),
                      "--clear", "--json")
        assert cleared["home_lane"] is None and cleared["sequence"] > filed["sequence"]
    with daemon(tmp_path) as (state, cli):
        shown = cli("thread-ledger", "thread", "show", identity, "--include-context", "--json")
        assert shown["filing"]["sequence"] == cleared["sequence"]
        assert shown["filing"]["home_lane"] is None
        overview = asyncio.run(operator_rpc(state, {"type": "thread_ledger.thread.list", "overview": True,
                                                    "include_context": True}))
        item, = [item for item in overview["threads"] if item["thread_id"] == identity]
        assert item["filing"] == shown["filing"]
        timeline = cli("thread-ledger", "timeline", "--thread", identity, "--json")
        assert sum(row["detail"] == "filed" for row in timeline["entries"]) == 2
        rejected = cli("thread-ledger", "thread", "file", identity, "--expected-filing", str(filed["sequence"]),
                       "--clear", "--json", expected=1)
        assert rejected["error_code"] == "thread_filing_stale"
