"""A thread lead follows exact-generation custody through both daemon paths."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import store_host_transfer as transfer
from spawnctl import SpawnCtl
from test_assistant_recovery_command import ADVISOR, OLD, fixture
from test_host_transfer_authority import checkpoint_pointers, claim_bundle, prepare_bundle
from test_thread_publish_tags import prepare_ledger
from test_thread_registry import BASE, command, configure, opened
from thread_ledger import UNAUTHORIZED
from work_lane_link import FIXTURE_LANE_ID, link_specs

SOURCE = "node-a:source"
SUCCESSOR = "node-a:successor"


async def seat(h, name, **fields):
    h.server.sessions.tmux.live.add(name)
    row = await h.server.sessions.open(
        "node-a", name, role="lead", provider="codex", effective_model="gpt-6.1-sol",
        effective_effort="medium", pane_status="pane_alive", bootstrap_state="ready",
        parent_stream_id=fields.pop("parent_stream_id", OLD), **fields)
    return "node-a:" + name, row["session_generation"]


@asynccontextmanager
async def journey(tmp_path):
    # Move an ordinary seat alongside the desk and advisor. Their own read
    # privileges would mask a missing grant on the new lead.
    async with fixture(tmp_path, authority=True) as (store, server, composite, gateway, *_):
        h = SimpleNamespace(store=store, server=server, composite=composite, gateway=gateway,
                            ctl=SpawnCtl(store, server.sessions, tmux=server.sessions.tmux))
        await prepare_ledger(h)
        await configure(h)
        h.thread = await opened(h, "A")
        h.source = await seat(h, "source")
        yield h


async def reopen_source(h):
    old = h.source
    await h.server.sessions.close("node-a", "source", operator_confirm=True)
    h.source = await seat(h, "source")
    assert h.source != old


async def bind_lane(h):
    await link_specs(h.store)

    def bind(conn):
        with conn:
            conn.execute("UPDATE v2_assistant_composite_lanes SET bound_stream_id=?, bound_generation=? "
                         "WHERE lane_id=?", (*h.source, FIXTURE_LANE_ID))

    await h.store.submit(bind)
    assert await h.store.submit(lane_owner) == h.source


def lane_owner(conn):
    return tuple(conn.execute("SELECT bound_stream_id, bound_generation FROM v2_assistant_composite_lanes "
                              "WHERE lane_id=?", (FIXTURE_LANE_ID,)).fetchone())


async def handoff(h):
    return await h.ctl._finish_handoff({"handoff_from_stream_id": SOURCE}, SUCCESSOR)


async def prepare_transfer(h):
    members = [OLD, ADVISOR, SOURCE]
    row, *_ = await claim_bundle(h.store, h.server, h.gateway, h.composite, members=members,
                                 pointers=checkpoint_pointers(h.store, members))
    parts = await prepare_bundle(h.store, h.server, row)
    part, = [p for p in parts if p["source"] == SOURCE]
    assert part["source_generation"] == h.source[1]
    target = part["target"], part["target_generation"]
    assert await h.store.transfer_authority_state(*target) == "prepared"
    return row, target


async def move(h, path, *, with_lane=True):
    if with_lane:
        await bind_lane(h)
    if path == "handoff":
        target = await seat(h, "successor", handoff_from_stream_id=SOURCE)
        result = await handoff(h)
        assert result["state"] == "complete", result
        assert result["work_lanes_moved"] == int(with_lane)
        assert (await h.store.fetch_session("node-a", "source"))["status"] == "closed"
    else:
        row, target = await prepare_transfer(h)
        result = await h.server.host_transfer.commit(row)
        assert result["state"] == "committed"
        assert (await h.store.fetch_session("node-a", "source"))["status"] == "open"
        assert await h.store.transfer_authority_state(*h.source) == "retired"
        assert await h.store.transfer_authority_state(*target) is None
    if with_lane:
        assert await h.store.submit(lane_owner) == target
    return target


def lead_events(conn):
    return [tuple(r) for r in conn.execute("""
        SELECT thread_id, operation, lead_stream_id, lead_generation, previous_stream_id, previous_generation
        FROM v2_thread_events LEFT JOIN v2_thread_lead_events USING(sequence) ORDER BY sequence
    """)]


def auth(seat):
    return {"token_verified": True, "stream_id": seat[0], "session_generation": seat[1]}


async def set_lead(h):
    await command(h, "lead.set", h.thread, stream=SOURCE)


async def assert_recorded(h, seat, qualifies, *, thread=None):
    shown = await command(h, "show", thread or h.thread)
    assert shown["lead"] == {"stream_id": seat[0], "generation": seat[1]}
    assert shown["lead_qualifies"] is qualifies


async def assert_refused(h, seat):
    with pytest.raises(ValueError, match=f"^{UNAUTHORIZED}$"):
        await h.ledger.request("timeline", {"thread": h.thread}, auth(seat))


async def assert_followed(h, target, before):
    assert await h.store.submit(lead_events) == before + [(h.thread, "lead_set", *target, *h.source)]
    await assert_recorded(h, target, True)
    page = await h.ledger.request("timeline", {"thread": h.thread}, auth(target))
    assert len(page["entries"]) == len(before) + 1
    follow, = [r for r in page["entries"] if r["detail"] == "lead_set" and r["author"] == "daemon"]
    for value in (*h.source, *target):
        assert value in follow["opening_words"]
    await assert_refused(h, h.source)


@pytest.mark.parametrize("path", ["handoff", "transfer"])
def test_no_lead_writes_no_event(tmp_path, path):
    async def run():
        async with journey(tmp_path) as h:
            before = await h.store.submit(lead_events)
            await move(h, path)
            assert await h.store.submit(lead_events) == before
    asyncio.run(run())


@pytest.mark.parametrize("with_lane", [True, False])
def test_handoff_follows_once(tmp_path, with_lane):
    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            before = await h.store.submit(lead_events)
            target = await move(h, "handoff", with_lane=with_lane)
            await assert_followed(h, target, before)
    asyncio.run(run())


def test_transfer_follows_before_cleanup(tmp_path):
    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            before = await h.store.submit(lead_events)
            target = await move(h, "transfer")
            await assert_followed(h, target, before)
            with pytest.raises(ValueError, match="^thread_lead_seat_ineligible$"):
                await set_lead(h)
            assert await h.store.submit(lead_events) == before + [(h.thread, "lead_set", *target, *h.source)]
    asyncio.run(run())


@pytest.mark.parametrize("path", ["handoff", "transfer"])
@pytest.mark.parametrize("reset", [False, True])
def test_reopened_source_follows_only_after_new_set(tmp_path, path, reset):
    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            old = h.source
            await reopen_source(h)
            if reset:
                await set_lead(h)
            before = await h.store.submit(lead_events)
            target = await move(h, path)
            if reset:
                await assert_followed(h, target, before)
            else:
                assert await h.store.submit(lead_events) == before
                await assert_recorded(h, old, False)
                await assert_refused(h, target)
    asyncio.run(run())


@pytest.mark.parametrize("path", ["handoff", "transfer"])
def test_kind_off_skips_following(tmp_path, path):
    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            before = await h.store.submit(lead_events)
            await configure(h, BASE)
            target = await move(h, path)
            assert await h.store.submit(lead_events) == before
            await configure(h)
            await assert_recorded(h, h.source, False)
            await assert_refused(h, target)
    asyncio.run(run())


def test_lane_and_lead_roll_back_at_commit(tmp_path, monkeypatch):
    from retention import HistoryConnection

    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            await bind_lane(h)
            target = await seat(h, "successor", handoff_from_stream_id=SOURCE)
            before = await h.store.submit(lead_events)
            commit = HistoryConnection.commit

            def fail_at_commit(conn):
                if conn.in_transaction and lane_owner(conn) == target:
                    assert lead_events(conn) == before + [(h.thread, "lead_set", *target, *h.source)]
                    raise RuntimeError("fail lane commit")
                return commit(conn)

            with monkeypatch.context() as patch:
                patch.setattr(HistoryConnection, "commit", fail_at_commit)
                result = await handoff(h)
            assert result["stage"] == "work_lanes" and result["error"] == "fail lane commit", result
            assert not await h.store.submit(lambda conn: conn.in_transaction)
            assert await h.store.submit(lane_owner) == h.source
            assert await h.store.submit(lead_events) == before
            await assert_recorded(h, h.source, True)
    asyncio.run(run())


def test_watch_failure_keeps_committed_lane_and_lead(tmp_path, monkeypatch):
    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            await bind_lane(h)
            target = await seat(h, "successor", handoff_from_stream_id=SOURCE)
            before = await h.store.submit(lead_events)

            async def fail_at_watch(*args, **kwargs):
                assert await h.store.submit(lane_owner) == target
                await assert_followed(h, target, before)
                raise RuntimeError("fail watch transfer")

            monkeypatch.setattr(h.store, "transfer_watch_custody", fail_at_watch)
            result = await handoff(h)
            assert result["stage"] == "watch_custody" and result["error"] == "fail watch transfer", result
            assert (await h.store.fetch_session("node-a", "source"))["status"] == "open"
            assert await h.store.submit(lane_owner) == target
            await assert_followed(h, target, before)
    asyncio.run(run())


async def assert_transfer_rolled_back(h, row, target):
    assert (await h.server.host_transfer.read(row["command_id"]))["state"] == "preparing"
    assert await h.store.transfer_authority_state(*h.source) is None
    assert await h.store.transfer_authority_state(*target) == "prepared"
    assert (await h.composite.binding())["stream_id"] == OLD


def test_transfer_rolls_back_custody_and_lead(tmp_path, monkeypatch):
    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            await bind_lane(h)
            row, target = await prepare_transfer(h)
            before = await h.store.submit(lead_events)

            def fail_before_save(conn, record):
                assert record["state"] == "committed" and conn.in_transaction
                assert transfer.authority_state(conn, *target) == "prepared"
                assert lane_owner(conn) == target
                assert lead_events(conn) == before + [(h.thread, "lead_set", *target, *h.source)]
                raise RuntimeError("fail transfer save")

            monkeypatch.setattr(transfer, "save", fail_before_save)
            with pytest.raises(RuntimeError, match="fail transfer save"):
                await h.server.host_transfer.commit(row)
            await assert_transfer_rolled_back(h, row, target)
            assert not await h.store.submit(lambda conn: conn.in_transaction)
            assert await h.store.submit(lane_owner) == h.source
            assert await h.store.submit(lead_events) == before
            await assert_recorded(h, h.source, True)
    asyncio.run(run())


async def write_conflict(h, other, binding):
    # Bypass the command's in-flight guard to reproduce a competing binding.
    from thread_leads import write_lead_set

    def conflict(conn):
        with conn:
            write_lead_set(conn, other, *binding, None, "operator:fixture", None)

    await h.store.submit(conflict)


@pytest.mark.parametrize("late", [False, True], ids=["preflight", "lane-write"])
@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_successor_conflict_stops_handoff(tmp_path, monkeypatch, late, stale):
    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            await bind_lane(h)
            other = await opened(h, "B")
            target = await seat(h, "successor", handoff_from_stream_id=SOURCE)
            binding = (SUCCESSOR, "old-generation") if stale else target
            child = await seat(h, "child", parent_stream_id=SOURCE)
            idle = {child[0]: {"session_generation": child[1], "working": False}}
            await h.store.evaluate_watch_wake(idle, now=100)
            await h.store.evaluate_watch_wake(idle, now=1001)
            watch, = await h.store.list_watch_wake("watch", *h.source)
            assert watch["default"] and watch["child_stream_id"] == child[0]
            notice_id = watch["notice_id"]

            def recipient(conn):
                return conn.execute("SELECT recipient_stream_id FROM v2_outbound_notices WHERE notice_id=?",
                                    (notice_id,)).fetchone()[0]

            assert await h.store.submit(recipient) == SOURCE
            before = await h.store.submit(lead_events)

            async def questions(*args):
                if late:
                    await write_conflict(h, other, binding)
                return 0

            if not late:
                await write_conflict(h, other, binding)
            prompts = AsyncMock(side_effect=questions)
            h.ctl.consent_notify = SimpleNamespace(
                transfer_questions_for_handoff=prompts, questions_owned_by=AsyncMock(return_value=frozenset()))
            lanes = AsyncMock(wraps=h.store.work_lane_handoff)
            watches = AsyncMock(wraps=h.store.transfer_watch_custody)
            monkeypatch.setattr(h.store, "work_lane_handoff", lanes)
            monkeypatch.setattr(h.store, "transfer_watch_custody", watches)
            result = await handoff(h)
            assert result["state"] == "incomplete", result
            assert result["error_code"] == "thread_lead_successor_conflict", result
            if late:
                assert result["stage"] == "work_lanes"
                prompts.assert_awaited_once()
                assert lanes.await_count == 2
            else:
                prompts.assert_not_awaited()
                lanes.assert_awaited_once_with(SOURCE, SUCCESSOR, check_only=True)
            watches.assert_not_awaited()
            assert (await h.store.fetch_session("node-a", "child"))["parent_stream_id"] == SUCCESSOR
            moved, = await h.store.list_watch_wake("watch", *target)
            assert moved["id"] == watch["id"] and moved["state"] == "active"
            assert await h.store.submit(recipient) == SOURCE
            assert (await h.store.fetch_session("node-a", "source"))["status"] == "open"
            assert not await h.store.submit(lambda conn: conn.in_transaction)
            assert await h.store.submit(lane_owner) == h.source
            assert await h.store.submit(lead_events) == before + [(other, "lead_set", *binding, None, None)]
            await assert_recorded(h, binding, not stale, thread=other)
            await assert_recorded(h, h.source, True)
            await assert_refused(h, target)
    asyncio.run(run())


@pytest.mark.parametrize("reason", ["unbound", "stale", "disabled"])
def test_other_lead_only_blocks_an_actual_follow(tmp_path, reason):
    async def run():
        async with journey(tmp_path) as h:
            if reason != "unbound":
                await set_lead(h)
            if reason == "stale":
                await reopen_source(h)
            other = await opened(h, "B")
            target = await seat(h, "successor", handoff_from_stream_id=SOURCE)
            await write_conflict(h, other, target)
            before = await h.store.submit(lead_events)
            if reason == "disabled":
                await configure(h, BASE)
            result = await handoff(h)
            assert result["state"] == "complete", result
            assert await h.store.submit(lead_events) == before
            await configure(h)
            await assert_recorded(h, target, True, thread=other)
    asyncio.run(run())


@pytest.mark.parametrize("path", ["handoff", "transfer"])
def test_incomplete_lead_blocks_custody_move(tmp_path, path):
    from thread_leads import ThreadLeadError

    async def run():
        async with journey(tmp_path) as h:
            await set_lead(h)
            await bind_lane(h)

            def lose_detail(conn):
                with conn:
                    missing = conn.execute("DELETE FROM v2_thread_lead_events WHERE sequence=("
                                           "SELECT MAX(sequence) FROM v2_thread_events WHERE thread_id=? "
                                           "AND operation='lead_set')", (h.thread,))
                    assert missing.rowcount == 1

            await h.store.submit(lose_detail)
            before = await h.store.submit(lead_events)
            if path == "handoff":
                await seat(h, "successor", handoff_from_stream_id=SOURCE)
                result = await handoff(h)
                assert result["state"] == "incomplete" and result["error_code"] == "thread_lead_record_incomplete"
            else:
                row, target = await prepare_transfer(h)
                with pytest.raises(ThreadLeadError) as refused:
                    await h.server.host_transfer.commit(row)
                assert refused.value.code == "thread_lead_record_incomplete"
                await assert_transfer_rolled_back(h, row, target)
            assert (await h.store.fetch_session("node-a", "source"))["status"] == "open"
            assert not await h.store.submit(lambda conn: conn.in_transaction)
            assert await h.store.submit(lane_owner) == h.source
            assert await h.store.submit(lead_events) == before
    asyncio.run(run())
