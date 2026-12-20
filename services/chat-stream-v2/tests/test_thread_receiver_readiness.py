"""Receiver admission through the real pane lock and cold-close hooks."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock

import pytest

import thread_public_append as public
import thread_tags
from main import assemble_sessions
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_B, SENDER, _run
from test_thread_direct import prepare
from thread_ledger import ThreadLedger

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.fixture(autouse=True)
def isolate_locks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


async def assert_no_input(h):
    try:
        with pytest.raises(VerbError) as err:
            await h.comms.tell({"to_stream_id": SEAT_B, "from_stream_id": SENDER,
                                "tell_id": "readiness", "text": "ordinary input", "_auth_context": h.peer()})
        assert err.value.code == "thread_receiver_pending"
    finally:
        assert h.inputs_at(SEAT_B) == 0
        assert not h.comms._pane_input_lock(SEAT_B).locked()


@pytest.mark.parametrize("invalid", ["both", "appends", "fences", "weak", "extension"])
def test_incomplete_pair_cannot_admit_input_after_filing_outage(tmp_path, monkeypatch, invalid):
    def install(conn):
        with conn:
            if invalid in ("both", "appends"):
                conn.execute("CREATE TABLE v2_thread_public_appends(request_id TEXT, lead_stream_id TEXT)")
            if invalid in ("both", "fences"):
                conn.execute("CREATE TABLE v2_thread_public_send_fences(request_id TEXT)")
            if invalid == "weak":
                conn.execute("""CREATE TABLE v2_thread_public_send_fences(
                    request_id TEXT, thread_id TEXT, lock_device INTEGER, lock_inode INTEGER)""")
            public._create_receiver_tables(conn)
            if invalid == "extension":
                conn.execute("ALTER TABLE v2_thread_public_send_fences ADD COLUMN directory_device INTEGER")

    def unavailable(conn):
        raise RuntimeError("filing unavailable")

    async def journey(h):
        await h.store.submit(install)
        monkeypatch.setattr(thread_tags, "initialize", unavailable)
        ledger = h.server.thread_ledger
        await ledger.initialize()
        assert not ledger.available
        await assert_no_input(h)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("remnant", [
    "CREATE VIEW v2_thread_public_send_fences AS SELECT 1 AS request_id",
    "CREATE TRIGGER v2_public_send_fence_leftover BEFORE UPDATE ON sessions BEGIN SELECT 1; END",
])
def test_cold_close_with_remnant_never_terminates(tmp_path, monkeypatch, remnant):
    async def journey(h):
        def install(conn):
            with conn:
                conn.execute(remnant)
        await h.store.submit(install)
        host, name = SEAT_B.split(":", 1)
        cold = assemble_sessions(h.store, tmux=h.tmux, local_host=host)
        killed = AsyncMock(return_value=("ok", None, {"reap_status": "reaped", "survivors": []}))
        monkeypatch.setattr(h.tmux, "has_session", AsyncMock(return_value=True), raising=False)
        monkeypatch.setattr(cold, "_terminate_pane", killed)
        try:
            with pytest.raises(VerbError) as err:
                await cold.close(host, name, expected_generation=h.gen[SEAT_B])
            assert err.value.code == "thread_receiver_pending"
        finally:
            killed.assert_not_awaited()

    _run(tmp_path, journey, front_desk=True)


def test_clear_result_cannot_cross_hook_replacement(tmp_path, monkeypatch):
    async def journey(h):
        ledger, _ = await prepare(h)
        hooks = h.comms.hooks
        write = ledger.write
        cleared, resume = asyncio.Event(), asyncio.Event()

        async def hold_result(fn, **kwargs):
            result = await write(fn, **kwargs)
            assert result is False
            cleared.set()
            await resume.wait()
            return result

        monkeypatch.setattr(ledger, "write", hold_result)
        task = asyncio.create_task(assert_no_input(h))
        await asyncio.wait_for(cleared.wait(), 5)
        hooks.public_delivery = public.ThreadLedgerPublicDelivery(ledger)
        resume.set()
        await task

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("outcome", ["cancel", "replace"])
def test_commit_must_return_to_current_attachment(tmp_path, monkeypatch, outcome):
    async def journey(h):
        ledger, _ = await prepare(h)
        write = ledger.write
        committed, resume = asyncio.Event(), asyncio.Event()

        async def hold_first_result(fn, **kwargs):
            result = await write(fn, **kwargs)
            if not committed.is_set():
                committed.set()
                await resume.wait()
            return result

        monkeypatch.setattr(ledger, "write", hold_first_result)
        task = asyncio.create_task(ledger.initialize())
        await asyncio.wait_for(committed.wait(), 5)
        hooks = h.comms.hooks
        initial = hooks.public_delivery
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            hooks.public_delivery = public.ThreadLedgerPublicDelivery(ledger)
            resume.set()
            await task
        await assert_no_input(h)
        assert not initial.ready and not hooks.public_delivery.ready

    _run(tmp_path, journey, front_desk=True)


def test_ready_hook_requires_current_readable_receiver_pair(tmp_path):
    async def journey(h):
        ledger, _ = await prepare(h)

        def deny_read(conn):
            def deny(action, table, *unused):
                if action == sqlite3.SQLITE_READ and table == "v2_thread_public_send_fences":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            conn.set_authorizer(deny)

        await h.store.submit(deny_read)
        try:
            with pytest.raises(sqlite3.DatabaseError, match="prohibited|authorized"):
                async with h.comms._pane_input_lock(SEAT_B):
                    pytest.fail("unreadable fence admitted input")
        finally:
            await h.store.submit(lambda c: c.set_authorizer(None))
        assert not h.comms._pane_input_lock(SEAT_B).locked()
        await ledger.write(lambda c: c.execute("CREATE TEMP VIEW v2_thread_public_appends AS SELECT 1"))
        await assert_no_input(h)

    _run(tmp_path, journey, front_desk=True)
