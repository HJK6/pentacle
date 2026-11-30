"""The runnable scan runs on the feature reader; the locked writer step keeps authority."""
import ast
import asyncio
import json
from pathlib import Path

import pytest

from queued_send_now import PREFIX
from store import FeatureReadTimeout
from test_queued_send_now import GEN, SID, finish, intake, message, setup, signal

HELD = {}


class RecordingLock(asyncio.Lock):
    """An asyncio lock that records the task holding it."""

    async def acquire(self):
        await super().acquire()
        self.owner = asyncio.current_task()
        HELD.setdefault(self.owner, set()).add(self)
        return True

    def release(self):
        HELD.get(self.owner, set()).discard(self)
        super().release()


def record_store(h, *, answer=None, in_flight=None, fail=None):
    """Record writer submits and feature reads; optionally replace or interrupt the scan."""
    log = {'writer': [], 'reads': [], 'results': [], 'tick_lock': []}
    if not hasattr(h, 'untracked'):
        h.untracked = h.store.submit, h.store.read_feature
    submit, read_feature = h.untracked

    async def tracked_submit(fn, **kwargs):
        log['writer'].append(fn.__name__)
        return await submit(fn, **kwargs)

    async def tracked_read(fn, **kwargs):
        held = HELD.get(asyncio.current_task(), set())
        assert held <= {h.controller.tick_lock}, 'a feature read is awaited under a chat lock'
        log['reads'].append(fn.__name__)
        log['tick_lock'].append(h.controller.tick_lock in held)
        if fail:
            raise fail
        result = answer(fn) if answer else await read_feature(fn, **kwargs)
        if in_flight and len(log['reads']) == 1:
            await in_flight()
        log['results'].append(result)
        return result

    h.store.submit, h.store.read_feature = tracked_submit, tracked_read
    h.controller.clock = lambda: h.now
    return log


async def rows(h):
    return await h.store.submit(lambda c: sorted(c.execute("SELECT k,v FROM kv WHERE k GLOB 'queued-send-now.operation.*'")))


async def armed(h):
    """A codex Send now waiting on its interrupt, with the abort and the intake ingested."""
    await h.controller.send(message())
    await signal(h, 'turn_aborted')
    await intake(h)
    h.tmux.screen = 'OpenAI Codex\n› \n  gpt-6-test high'
    return h.controller.operation_key(SID, GEN, 'selected')


def test_wakes_with_nothing_runnable_make_no_writer_submit(tmp_path):
    async def run():
        h = await setup(str(tmp_path / 'sessions.db'))
        log = record_store(h)
        h.controller.start()
        try:
            for n in range(1, 6):
                h.controller.commit_wake.wake()
                for _ in range(200):
                    if len(log['reads']) + log['writer'].count('pending') == n:
                        break
                    await asyncio.sleep(0.01)
            assert log['writer'] == []
            assert log['reads'] == ['pending'] * 5
        finally:
            await finish(h)

    asyncio.run(run())


@pytest.mark.parametrize('path', ['reconciler', 'commit_wake'])
def test_a_send_committed_while_the_scan_is_in_flight_is_seen_by_the_next_tick(tmp_path, path):
    async def run():
        h = await setup(str(tmp_path / 'sessions.db'))
        if path == 'commit_wake':
            del h.controller.request_tick  # send() wakes the observer as in production
        sent = asyncio.Event()

        async def send_now():
            # The chat path runs in its own task and takes the seat fences, never tick_lock.
            await asyncio.create_task(h.controller.send(message()))
            sent.set()

        log = record_store(h, in_flight=send_now)
        key = h.controller.operation_key(SID, GEN, 'selected')
        try:
            if path == 'reconciler':
                await h.controller.tick()
                assert sent.is_set() and log['results'] == [[]]
                await h.controller.tick()  # same clock: inside the idle interval
            else:
                h.controller.start()
                h.controller.commit_wake.wake()
                for _ in range(200):
                    if len(log['results']) >= 2:
                        break
                    await asyncio.sleep(0.01)
            assert log['reads'][:2] == ['pending', 'pending']
            assert [(op['key'], op['state']) for op in log['results'][1]] == [(key, 'wait_interrupt')]
            assert 'pending' not in log['writer']
        finally:
            await finish(h)

    asyncio.run(run())


@pytest.mark.parametrize('stale', ['completed', 'claim_in_flight', 'generation_moved'])
def test_a_stale_candidate_is_refused_by_the_locked_writer_reread(tmp_path, stale):
    async def run():
        h = await setup(str(tmp_path / 'sessions.db'))
        try:
            key = await armed(h)
            current, _ = await h.controller._record(key)
            candidate = {**current, 'state': 'continue_claimed', 'continue_request_id': 'send-now-continue-stale'}
            if stale == 'completed':
                await h.controller._record(key, update={'state': 'completed'})
            elif stale == 'claim_in_flight':
                await h.controller._record(key, update={'state': 'dispatch_claimed', 'owner': h.controller.owner})
            else:
                await h.controller._record(key, update={'state': 'continue_claimed', 'continue_request_id': 'send-now-continue-stale'})
                old = await h.store.fetch_session('fixture', 'v2-capacity')
                await h.store.open_session('fixture', 'v2-capacity', provider='codex', pane_pid='8123',
                    pane_status='pane_alive', bootstrap_state='ready', session_generation='replacement',
                    created_at=old['created_at'], account_binding=old['account_binding'])
                await h.sessions.refresh()
            keys = list(h.tmux.keys)
            log = record_store(h, answer=lambda fn: [candidate])
            await h.controller.tick()
            if h.controller.jobs:
                await asyncio.gather(*list(h.controller.jobs.values()))
            assert log['reads'] == ['pending']
            assert h.tmux.pastes == [] and h.tmux.keys == keys and h.controller.jobs == {}
            saved, _ = await h.controller._record(key)
            assert saved['state'] == {'completed': 'completed', 'claim_in_flight': 'dispatch_claimed',
                                      'generation_moved': 'cancelled'}[stale]
            if stale == 'generation_moved':
                assert saved['reason'] == 'generation_closed_or_replaced'
        finally:
            await finish(h)

    asyncio.run(run())


# The locked writer step of a runnable job, as it ran before the scan moved, less the scan.
RUNNABLE_WRITER_STEP = ['operation', '_op', 'operation', 'operation']


def test_a_runnable_job_makes_the_same_writer_transaction_and_rows(tmp_path):
    async def run():
        (tmp_path / 'reader').mkdir()
        (tmp_path / 'writer').mkdir()
        outcomes = []
        for mode in ('reader', 'writer'):
            h = await setup(str(tmp_path / mode / 'sessions.db'))
            try:
                key = await armed(h)
                log = record_store(h)
                if mode == 'writer':
                    # The scan as it ran before the move, on the writer.
                    h.store.read_feature = h.store.submit
                # The job task first runs after tick returns, so this is the tick's own step.
                await h.controller.tick()
                step = list(log['writer'])
                await asyncio.gather(*list(h.controller.jobs.values()))
                outcomes.append((step, h.tmux.pastes, [(k, {f: v for f, v in json.loads(v).items() if f != 'created_at'})
                                                       for k, v in await rows(h)]))
            finally:
                await finish(h)
        (step, pastes, saved), (base_step, base_pastes, base_saved) = outcomes
        assert step == RUNNABLE_WRITER_STEP
        assert base_step == ['pending', *RUNNABLE_WRITER_STEP]
        assert pastes == base_pastes == ['continue']
        assert saved == base_saved and saved[0][1]['state'] == 'continue_pending_proof'

    asyncio.run(run())


@pytest.mark.parametrize('error', [RuntimeError('feature reader failed'), FeatureReadTimeout()])
def test_a_reader_failure_fails_the_tick_moves_no_job_and_retries(tmp_path, error):
    async def run():
        h = await setup(str(tmp_path / 'sessions.db'))
        try:
            key = await armed(h)
            before = await rows(h)
            log = record_store(h, fail=error)
            h.controller.may_have_work, h.controller.next_scan_at = False, h.now  # the idle deadline is due
            with pytest.raises(type(error)):
                await h.controller.tick()
            assert log['reads'] == ['pending'] and log['writer'] == []
            assert h.controller.may_have_work and h.controller.next_scan_at == h.now
            assert await rows(h) == before and h.tmux.pastes == [] and h.controller.jobs == {}
            log = record_store(h)
            await h.controller.tick()  # the retry, at the same clock
            await asyncio.gather(*list(h.controller.jobs.values()))
            assert log['reads'] == ['pending']
            saved, _ = await h.controller._record(key)
            assert saved['state'] == 'continue_pending_proof' and h.tmux.pastes == ['continue']
        finally:
            await finish(h)

    asyncio.run(run())


def test_no_chat_lock_is_held_when_the_scan_is_awaited(tmp_path, monkeypatch):
    async def run():
        HELD.clear()
        monkeypatch.setattr(asyncio, 'Lock', RecordingLock)
        h = await setup(str(tmp_path / 'sessions.db'))
        assert isinstance(h.controller.tick_lock, RecordingLock)
        log = record_store(h)
        try:
            key = await armed(h)
            await h.controller.tick()
            await asyncio.gather(*list(h.controller.jobs.values()))
            await intake(h, (await h.controller._record(key))[0]['continue_request_id'])
            del h.controller.request_tick
            h.controller.start()
            h.controller.commit_wake.wake()
            for _ in range(200):
                if (await h.controller._record(key))[0]['state'] == 'completed':
                    break
                await asyncio.sleep(0.01)
            assert (await h.controller._record(key))[0]['state'] == 'completed'
            assert len(log['reads']) >= 2 and all(log['tick_lock']) and 'pending' not in log['writer']
            # The recorder sees a chat lock: the same scan under the seat lifecycle lock is refused.
            h.controller.may_have_work = True
            async with h.sessions._lifecycle_lock('fixture', 'v2-capacity'):
                with pytest.raises(AssertionError, match='chat lock'):
                    await h.controller._tick()
        finally:
            await finish(h)

    asyncio.run(run())


def test_only_the_queued_send_now_tick_takes_its_tick_lock():
    root = Path(__file__).resolve().parents[1]
    uses = []
    for path in sorted(root.rglob('*.py')):
        if 'tests' in path.relative_to(root).parts:
            continue
        tree = ast.parse(path.read_text(), str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Attribute) and inner.attr == 'tick_lock':
                        uses.append((path.name, node.name))
    assert sorted(set(uses)) == [('queued_send_now.py', '__init__'), ('queued_send_now.py', 'tick')]
