"""An automatic close leaves leads, and seats with an open or starting child, alone.

Two closes are automatic: the reconciler's self-close sweep and the self-close at
report time. A close that somebody asks for keeps its own rules.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace

import pytest

import sessions as sessions_module
from ledger import Ledger
from main import assemble_sessions
from reconciler import SessionReconciler
from store import Store
from test_close_defer_and_attribution import HOST, IdleTmux, _PeerHosts, _StateTmux
from test_self_close_backlog_sweep import _NoHosts
from test_work_owed import observe
from test_work_unattended import cached

SEAT, BOSS, SPEC = f"{HOST}:seat", f"{HOST}:boss", "spec_demo__item_00"
PEER = _PeerHosts.peer_host
LEADING = ["lead", "nexus", "planner"]


@contextlib.asynccontextmanager
async def rig(*, flagged=True, tmux=None, hosts=None):
    """One idle hidden seat below an open parent. A bound front desk takes over the
    children of a closed seat, so an open child alone does not refuse a close."""
    store = Store(":memory:")
    store.start()
    try:
        tmux = tmux or IdleTmux()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST, hosts=hosts)
        desk = await store.open_session(HOST, "desk", pane_status="pane_alive")
        store.lifecycle_front_desk = {"name": "assistant", "env_binding": {
            "stream_id": f"{HOST}:desk", "generation": desk["session_generation"]}}
        await store.open_session(HOST, "boss")
        await store.open_session(HOST, "seat", role="worker", parent_stream_id=BOSS, visibility="hidden",
                                 self_close_on_completion=flagged, pane_status="pane_alive")
        await sessions.refresh()
        yield SimpleNamespace(store=store, sessions=sessions, tmux=tmux, ledger=Ledger(store, sessions=sessions),
                              reconciler=SessionReconciler(sessions, _NoHosts()))
    finally:
        store.stop()


def done(**fields):
    return {"report_id": "finished", "from_stream_id": SEAT, "status": "done", "summary": "finished (test report body)",
            "findings": [], "no_findings": True, "next_action": "done", **fields}


async def lead_item(env, role="lead", host=HOST):
    """The seat leads an item in progress, and reading the items fails."""
    await cached(env.store)
    await env.store.update_session(host, "seat", role=role, assigned_spec_id=SPEC)
    await env.sessions.refresh()
    items_unread(env)


def items_unread(env):
    async def fails():
        raise TimeoutError("work index read ran over its limit")
    env.sessions.refresh_work_for_close = fails


def attendance_alone(env):
    """Without the check for leads and children, which would hide a broken attendance guard."""
    async def allows(_row, **_kwargs):
        return None
    env.sessions.guard_automatic_close = allows


async def attendance_causes(env):
    return await env.store.submit(lambda conn: [tuple(r) for r in conn.execute(
        "SELECT gate,cause FROM v2_work_attendance_causes")])


async def start_child(env, state):
    if state == "open":
        await env.store.open_session(HOST, "child", parent_stream_id=SEAT, visibility="hidden")
    else:
        assert await env.store.reserve_stream_id(HOST, "child", ttl_s=60, request_id="start")
        assert await env.store.record_spawn_intent(HOST, "child", {"open_fields": {"parent_stream_id": SEAT}},
                                                   request_id="start")


async def settle_start(env):
    def delete(conn):
        with conn:
            conn.execute("DELETE FROM v2_stream_reservations WHERE session_name='child'")
    await env.store.submit(delete)


async def sweep(env, caplog):
    """One pass. Returns the number of closes and the one record the pass logged for the seat."""
    caplog.clear()
    counters = {"self_close_swept": 0, "closed": 0}
    with caplog.at_level(logging.INFO, logger="chat_streamd_v2.reconciler"):
        await env.reconciler._sweep_self_close_backlog(await env.store.list_sessions("open"), counters)
    line, = [r for r in caplog.records if r.name == "chat_streamd_v2.reconciler"]
    assert line.exc_info is None, line.getMessage()
    return counters["self_close_swept"], line


async def is_open(env, name="seat"):
    return (await env.store.fetch_session(HOST, name))["status"] == "open"


async def assert_skipped(env, caplog, reason):
    swept, line = await sweep(env, caplog)
    assert await is_open(env) and (swept, env.tmux.kills) == (0, 0)
    assert "skipped" in line.getMessage() and f"reason={reason}" in line.getMessage()
    assert line.levelname == ("WARNING" if reason.startswith("children_unread") else "INFO")


@pytest.mark.parametrize("way", ["flag", "parent_closed"])
@pytest.mark.parametrize("role", LEADING)
def test_the_sweep_leaves_a_leading_seat_open_when_the_items_are_unread(caplog, role, way):
    async def go():
        async with rig(flagged=way == "flag") as env:
            await env.ledger.ingest(done())
            await lead_item(env, role)
            if way == "parent_closed":
                await env.sessions.mark_closed(HOST, "boss", "fixture process death")
            await assert_skipped(env, caplog, "leads_work")
    asyncio.run(go())


@pytest.mark.parametrize("state,reason", [("open", "open_children"), ("pending", "pending_child_start")])
def test_the_sweep_leaves_a_worker_with_a_child_open_until_the_child_is_gone(caplog, state, reason):
    async def go():
        async with rig() as env:
            await env.ledger.ingest(done())
            await start_child(env, state)
            await assert_skipped(env, caplog, reason)
            if state == "open":
                child = await env.store.fetch_session(HOST, "child")
                assert (child["status"], child["parent_stream_id"]) == ("open", SEAT)
                await env.sessions.mark_closed(HOST, "child", "fixture process death")
            else:
                await settle_start(env)
            assert (await sweep(env, caplog))[0] == 1 and not await is_open(env)
    asyncio.run(go())


@pytest.mark.parametrize("state,reason", [
    ("open", "open_children"), ("pending", "pending_child_start"), ("becomes_open", "pending_child_start")])
def test_a_child_started_after_the_first_look_keeps_the_seat_open(caplog, state, reason):
    async def go():
        async with rig() as env:
            await env.ledger.ingest(done())
            close, children_of = env.sessions.close, env.store.children_of

            async def child_first(*args, **kwargs):
                await start_child(env, "open" if state == "open" else "pending")
                return await close(*args, **kwargs)

            async def opens_after_the_read(*args, **kwargs):
                # The pending start becomes an open child between the two reads under the lock.
                found = await children_of(*args, **kwargs)
                if env.sessions._graph_lock.locked() and not found:
                    await start_child(env, "open")
                    await settle_start(env)
                return found
            env.sessions.close = child_first
            if state == "becomes_open":
                env.store.children_of = opens_after_the_read
            await assert_skipped(env, caplog, reason)
    asyncio.run(go())


@pytest.mark.parametrize("read", ["children_of", "reservations"])
def test_the_sweep_waits_while_the_children_are_unread(caplog, read):
    async def go():
        async with rig() as env:
            await env.ledger.ingest(done())
            original = getattr(env.store, read)

            async def fails(*_args, **_kwargs):
                raise RuntimeError("store overloaded")
            setattr(env.store, read, fails)
            await assert_skipped(env, caplog, "children_unread:RuntimeError")
            setattr(env.store, read, original)
            assert (await sweep(env, caplog))[0] == 1 and not await is_open(env)
    asyncio.run(go())


@pytest.mark.parametrize("unread,cause", [("refresh_times_out", "source_unverified"),
    ("index_pending", "source_unverified"), ("store_times_out", "store_timeout")])
@pytest.mark.parametrize("way", ["sweep", "report"])
def test_the_attendance_guard_alone_puts_off_an_automatic_close_on_unread_items(
        caplog, monkeypatch, way, unread, cause):
    timeout = sessions_module.LEAD_CLOSE_REFRESH_TIMEOUT_S

    async def go():
        async with rig() as env:
            async def no_checkpoint(*_args, **_kwargs):
                return None

            async def read_then_no_time_left():
                monkeypatch.setattr(sessions_module, "LEAD_CLOSE_REFRESH_TIMEOUT_S", 0)
            attendance_alone(env)
            env.ledger._owner_checkpoint = no_checkpoint
            if way == "sweep":
                await env.ledger.ingest(done())
            await lead_item(env)
            if unread == "index_pending":
                del env.sessions.refresh_work_for_close
                await env.store.mark_work_index_pending()
            elif unread == "store_times_out":
                env.sessions.refresh_work_for_close = read_then_no_time_left
            if way == "sweep":
                await assert_skipped(env, caplog, cause)
            else:
                reply = await env.ledger.report(done())
                assert (reply["type"], reply["closed"]) == ("report.ok", False)
                assert (reply["close_error_code"], reply["cause"]) == ("work_state_unverified", cause)
                assert await env.store.get_report("finished") and await is_open(env) and env.tmux.kills == 0
            assert await attendance_causes(env) == [("automatic_close", cause)]

            # The next pass reads the items: this one left progress, so nothing is lost.
            if unread != "index_pending":
                del env.sessions.refresh_work_for_close
            monkeypatch.setattr(sessions_module, "LEAD_CLOSE_REFRESH_TIMEOUT_S", timeout)
            await observe(env.store, "backlog", "moved", 101, identity=SPEC)
            assert (await sweep(env, caplog))[0] == 1 and not await is_open(env)
    asyncio.run(go())


@pytest.mark.parametrize("item_read", [False, True])
def test_a_missing_pane_does_not_hide_an_unread_item(caplog, item_read):
    async def go():
        async with rig() as env:
            attendance_alone(env)
            await env.ledger.ingest(done())
            await lead_item(env)
            env.tmux.alive = False
            if not item_read:
                await assert_skipped(env, caplog, "source_unverified")
                assert await attendance_causes(env) == [("automatic_close", "source_unverified")]
                return
            del env.sessions.refresh_work_for_close
            assert (await sweep(env, caplog))[0] == 1 and not await is_open(env)
            assert await attendance_causes(env) == [("session_close", "pane_unverified")]
    asyncio.run(go())


@pytest.mark.parametrize("alone,reason", [(False, "leads_work"), (True, "source_unverified")])
def test_a_seat_on_another_host_is_spared_the_same_way(caplog, alone, reason):
    async def go():
        tmux = _StateTmux("ready\n")
        tmux.pid = "peer-pane"
        async with rig(flagged=False, tmux=tmux, hosts=_PeerHosts(tmux)) as env:
            await env.store.open_session(PEER, "seat", role="worker", parent_stream_id=BOSS, visibility="hidden",
                                         self_close_on_completion=True, pane_status="pane_alive")
            await env.sessions.refresh()
            await env.ledger.ingest(done(from_stream_id=f"{PEER}:seat"))
            await lead_item(env, host=PEER)
            if alone:
                attendance_alone(env)
            swept, line = await sweep(env, caplog)
            assert (swept, tmux.kills) == (0, 0) and f"stream={PEER}:seat" in line.getMessage()
            assert f"reason={reason}" in line.getMessage()
            assert (await env.store.fetch_session(PEER, "seat"))["status"] == "open"

            await env.store.update_session(PEER, "seat", role="worker")
            assert (await sweep(env, caplog))[0] == 1 and tmux.kills == 1
    asyncio.run(go())


@pytest.mark.parametrize("case", [*LEADING, "open_child", "children_unread"])
def test_a_final_report_is_stored_and_answered_while_the_seat_stays_open(caplog, case):
    async def go():
        async with rig() as env:
            if case == "open_child":
                await start_child(env, "open")
            elif case == "children_unread":
                async def fails(*_args, **_kwargs):
                    raise RuntimeError("store overloaded")
                env.store.reservations = fails
            else:
                await env.store.update_session(HOST, "seat", role=case)
                await env.sessions.refresh()
            with caplog.at_level(logging.INFO, logger="chat_streamd_v2.ledger"):
                reply = await env.ledger.report(done())
            assert (reply["type"], reply["durability_ack"], reply["closed"]) == ("report.ok", True, False)
            assert reply["close_error_code"] == "automatic_close_skipped"
            assert reply["cause"] == {"open_child": "open_children",
                                      "children_unread": "children_unread:RuntimeError"}.get(case, "leads_work")
            assert f"report-time self-close skipped stream={SEAT} reason={reply['cause']}" in caplog.messages
            assert (await env.store.get_report("finished"))["status"] == "done"
            assert await is_open(env) and env.tmux.kills == 0
            if case == "open_child":
                assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == SEAT
    asyncio.run(go())


@pytest.mark.parametrize("way", ["sweep", "report"])
def test_a_finished_worker_without_children_is_still_closed(caplog, way):
    async def go():
        async with rig() as env:
            items_unread(env)
            if way == "sweep":
                await env.ledger.ingest(done())
                assert (await sweep(env, caplog))[0] == 1
            else:
                assert (await env.ledger.report(done()))["closed"] is True
            assert not await is_open(env) and env.tmux.kills == 1
    asyncio.run(go())


@pytest.mark.parametrize("asked", ["terminate", "close_on_ingest"])
@pytest.mark.parametrize("flagged", [False, True])
def test_a_close_asked_for_with_the_report_still_closes_a_lead(asked, flagged):
    async def go():
        async with rig(flagged=flagged) as env:
            async def no_checkpoint(*_args, **_kwargs):
                return None
            env.ledger._owner_checkpoint = no_checkpoint
            await lead_item(env)
            await start_child(env, "open")
            assert (await env.ledger.report(done(**{asked: True})))["closed"] is True
            assert not await is_open(env) and env.tmux.kills == 1
            assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == f"{HOST}:desk"
            assert await attendance_causes(env) == [("session_close", "source_unverified")]
    asyncio.run(go())


@pytest.mark.parametrize("before_the_lock", ["closed", "reopened"])
@pytest.mark.parametrize("way", ["sweep", "report"])
def test_a_lead_closed_or_reopened_before_the_lock_keeps_the_plain_answer(way, before_the_lock):
    async def go():
        async with rig() as env:
            close, results = env.sessions.close, []

            async def raced(*args, **kwargs):
                await env.store.update_session(HOST, "seat", role="lead")
                await env.sessions.mark_closed(HOST, "seat", "fixture race")
                if before_the_lock == "reopened":
                    await env.store.open_session(HOST, "seat", role="lead", visibility="hidden",
                                                 self_close_on_completion=True, pane_status="pane_alive")
                results.append(await close(*args, **kwargs))
                return results[-1]
            env.sessions.close = raced
            if way == "sweep":
                await env.ledger.ingest(done())
                counters = {"self_close_swept": 0, "closed": 0}
                await env.reconciler._sweep_self_close_backlog(await env.store.list_sessions("open"), counters)
                assert counters["self_close_swept"] == 0
            else:
                await env.ledger.report(done())
            result, = results
            assert result["already_closed"] is True and env.tmux.kills == 0
            assert result.get("stale_generation", False) is (before_the_lock == "reopened")
            assert await is_open(env) is (before_the_lock == "reopened")
    asyncio.run(go())
