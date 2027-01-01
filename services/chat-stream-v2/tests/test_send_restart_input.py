"""Stop at a known input boundary. Only the disposable worker has a fake terminal."""

import asyncio
import multiprocessing
import signal
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from main import assemble_server
from test_send_restart_materialization import (
    FakeTmux, NAME, REMOTE, REQUEST, STREAM, _file_comms, _history, _settle,
)


MESSAGE = dict(stream_id=STREAM, text="Queued synthetic words", request_id=REQUEST,
               optimistic_id="stable-message", _auth_context={
                   "operator_authenticated": True, "operator_principal": "operator:synthetic"})


class BlockedPaste(FakeTmux):
    def __init__(self):
        super().__init__()
        self.typing = asyncio.Event()

    async def paste(self, name, text):
        self.pastes.append(text)
        self.typing.set()
        await asyncio.Event().wait()


async def _hold(tmp_path, cut, report=None):
    terminal = BlockedPaste()
    comms, store, sessions = _file_comms(tmp_path, terminal)
    first = task = None
    try:
        await sessions.open(REMOTE, NAME, provider="claude")
        if cut == "queued":
            first = asyncio.create_task(comms.send(dict(MESSAGE, text="Ahead", request_id="ahead", optimistic_id="earlier")))
            await asyncio.wait_for(terminal.typing.wait(), 3)
        entered = asyncio.Event()
        submit = comms._submit_send_plan

        async def observe(*args, **kwargs):
            entered.set()
            return await submit(*args, **kwargs)

        comms._submit_send_plan = observe
        lock = comms._pane_input_lock(STREAM)
        if cut in ("stop", "kill", "same_key", "lookup"):
            await lock.acquire()
        task = asyncio.create_task(comms.send(MESSAGE.copy()))
        await asyncio.wait_for((terminal.typing if cut == "typing" else entered).wait(), 3)
        assert not task.done()
        assert (await _history(store))[-1]["delivery"] == "accepted"
        if cut == "queued":
            # Copy two gets the pending answer while the original is still alive.
            copy = await comms.send(dict(MESSAGE, request_id="copy"))
            assert copy["coalesced"] and not copy["submission_confirmed"]
        if report:
            report.send(terminal.pastes)
            await asyncio.Event().wait()
        else:
            server = assemble_server(store=store, sessions=sessions, comms=comms)
            server._detached_send_tasks.add(task)
            task.add_done_callback(server._detached_send_tasks.discard)
            await server.close()
            assert task.cancelled() and not terminal.pastes
            assert (await store.get_send_receipt(STREAM, REQUEST))["delivery"] == "not_landed"
    finally:
        await _settle(task)
        await _settle(first)
        store.stop()


def _worker(tmp_path, cut, report):
    asyncio.run(_hold(tmp_path, cut, report))


def _kill_at(tmp_path, cut):
    context = multiprocessing.get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    child = context.Process(target=_worker, args=(tmp_path, cut, writer))
    child.start()
    writer.close()
    try:
        with reader:
            assert reader.poll(10)
            typed = reader.recv()
    finally:
        child.kill()
        child.join(5)
        assert child.exitcode == -signal.SIGKILL
        child.close()
    return typed


@pytest.mark.timeout(30)
@pytest.mark.parametrize("cut", ["stop", "kill", "queued", "typing", "same_key", "lookup"])
def test_restart_allows_retry_only_before_input(tmp_path, monkeypatch, cut):
    # Spawn imports the worker by package name. Both the service and _shared have a tests package.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    if cut == "stop":
        asyncio.run(_hold(tmp_path, cut))
        typed = []
    else:
        typed = _kill_at(tmp_path, cut)
    assert typed == {"typing": [MESSAGE["text"]], "queued": ["Ahead"]}.get(cut, [])

    async def restart():
        terminal = FakeTmux()
        comms, store, _ = _file_comms(tmp_path, terminal, daemon_start=True)
        try:
            tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
            comms._send_dedupe_window_floor = lambda: tomorrow.strftime("%Y-%m-%dT%H:%M:%SZ")
            # A restored client checks its receipt. Another tab can retry directly.
            if cut == "kill":
                assert (await store.get_send_receipt(STREAM, REQUEST))["delivery"] == "not_landed"
            if cut == "lookup":
                session = await store.fetch_session(REMOTE, NAME)
                receipt = await store.reconcile_send_receipt(
                    STREAM, REQUEST, original_generation=session["session_generation"])
                assert receipt["delivery"] == "not_landed"
            if cut == "same_key":
                await comms.send(MESSAGE.copy())
                assert terminal.pastes == [MESSAGE["text"]]
            if cut == "queued":
                assert (await store.get_send_receipt(STREAM, "ahead"))["delivery"] == "accepted"
            for number in (1, 2):
                await comms.send(dict(MESSAGE, request_id=f"retry-{number}"))
            assert terminal.pastes == ([] if cut == "typing" else [MESSAGE["text"]])
            expected = {"typing": "accepted", "same_key": "landed"}.get(cut, "not_landed")
            assert (await store.get_send_receipt(STREAM, REQUEST))["delivery"] == expected
        finally:
            store.stop()

    asyncio.run(restart())
