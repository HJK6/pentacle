"""Strict prepared inputs and checked Store commits across resolver awaits."""
import asyncio
import json
import shutil
import threading

import pytest
from store import Store, SpecInputsUnavailable, spec_binding_source
from store_qa import QaError
from sessions import Sessions, VerbError
from main import assemble_sessions
from uiverbs import UIVerbs
from spawnctl import SpawnCtl
from _shared.specs_service import SpecsSubsystem, spec_resolution_view
from test_qa_attestation_validation import _state, _report, QA, READY, SPEC_ID


SPEC = 'spec_fixture__work'


async def owner(store):
    return await store.open_session('fixture', 'lead', role='lead', spec_id=SPEC)


def admission(row, **overrides):
    return dict(scope={'spec_id': SPEC, 'surface': 'implementation', 'cycle': 1},
                actor='fixture:lead', actor_generation=row['session_generation'],
                reviewer='fixture:qa', generation='review-generation', msg_id=0,
                payload_hash='a' * 64, target_specs=[SPEC], **overrides)


async def count(store, table):
    return await store.submit(lambda conn: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0])


@pytest.mark.parametrize('mode', ['missing', 'exception'])
@pytest.mark.asyncio
async def test_failed_batch_admits_unknown_spec_without_single_fallback(mode):
    store = Store(':memory:'); store.start()
    seen, singles = [], []
    def single(value):
        singles.append(threading.current_thread().name); return value
    def batch(ids):
        seen.append(threading.current_thread())
        if mode == 'exception':
            raise TypeError('fixture unavailable')
        return {}
    store.set_spec_identity_resolver(single, batch)
    try:
        row = await owner(store)
        result = await store.qa_admit(**admission(row))
        assert result['spec_id'] == '' and result['surface'] == 'implementation'
        assert len(seen) == 1 and all(thread is not store._thread and thread is not threading.main_thread() for thread in seen)
        assert singles == []
        assert await count(store, 'v2_qa_commissions') == 1
    finally:
        store.stop()


@pytest.mark.parametrize('field,value', [('role', 'worker'), ('status', 'closed'), ('spec_id', 'spec_fixture__other'), ('generation', 'replacement')])
@pytest.mark.asyncio
async def test_actor_lifecycle_is_rechecked_without_role_or_spec_matching(field, value):
    store = Store(':memory:'); store.start()
    entered, release = threading.Event(), threading.Event()
    calls = []
    def batch(ids):
        calls.append(1)
        if len(calls) == 1:
            entered.set(); assert release.wait(5)
        return {value: value for value in ids}
    store.set_spec_identity_resolver(lambda value: value, batch)
    try:
        row = await owner(store)
        task = asyncio.create_task(store.qa_admit(**admission(row)))
        await asyncio.to_thread(entered.wait, 2)
        if field == 'generation':
            await store.submit(lambda conn: (conn.execute("UPDATE v2_session_generations SET generation=? WHERE host='fixture' AND session_name='lead'", (value,)), conn.commit()))
        elif field == 'spec_id':
            await store.update_session('fixture', 'lead', spec_id=value, spec_ids=[value], qualified_spec_ids=[], spec_binding_provenance=[])
        else:
            await store.update_session('fixture', 'lead', **{field: value})
        release.set()
        if field in ('status', 'generation'):
            with pytest.raises(QaError):
                await task
            assert await count(store, 'v2_qa_commissions') == 0
        else:
            assert (await task)['spec_id'] == SPEC
            assert await count(store, 'v2_qa_commissions') == 1
        assert len(calls) == 1
    finally:
        release.set(); store.stop()


@pytest.mark.asyncio
async def test_existing_reviewer_binds_generation_current_before_admission():
    store = Store(':memory:'); store.start()
    store.set_spec_identity_resolver(lambda value: value, lambda ids: {value: value for value in ids})
    try:
        row = await owner(store)
        reviewer = await store.open_session('fixture', 'qa', spec_id=SPEC)
        args = admission(row, existing_reviewer=True)
        args['generation'] = 'stale-caller-read'
        result = await store.qa_admit(**args)
        assert result['generation'] == reviewer['session_generation']
        assert await count(store, 'v2_qa_commissions') == 1
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_existing_reviewer_generation_is_pinned_across_retry():
    store = Store(':memory:'); store.start()
    entered, release = threading.Event(), threading.Event()
    calls = []
    def batch(ids):
        calls.append(1)
        if len(calls) == 1:
            entered.set(); assert release.wait(5)
        return {value: value for value in ids}
    store.set_spec_identity_resolver(lambda value: value, batch)
    try:
        row = await owner(store)
        reviewer = await store.open_session('fixture', 'qa', spec_id=SPEC)
        args = admission(row, existing_reviewer=True); args['generation'] = reviewer['session_generation']
        task = asyncio.create_task(store.qa_admit(**args))
        await asyncio.to_thread(entered.wait, 2)
        await store.submit(lambda conn: (conn.execute("UPDATE v2_session_generations SET generation='replacement' WHERE session_name='qa'"), conn.commit()))
        release.set()
        with pytest.raises(QaError) as error:
            await task
        assert error.value.code == 'qa_reviewer_unavailable'
        assert await count(store, 'v2_qa_commissions') == 0
    finally:
        release.set(); store.stop()


@pytest.mark.asyncio
async def test_one_second_offthread_wait_preserves_loop_and_store_responsiveness():
    store = Store(':memory:'); store.start()
    entered, release = threading.Event(), threading.Event()
    def batch(ids):
        assert threading.current_thread() not in (store._thread, threading.main_thread())
        entered.set(); assert release.wait(30); return {value: value for value in ids}
    store.set_spec_identity_resolver(lambda value: value, batch)
    try:
        row = await owner(store)
        task = asyncio.create_task(store.qa_admit(**admission(row)))
        assert await asyncio.to_thread(entered.wait, 30)
        # Store callbacks and loop heartbeats complete while the off-thread
        # resolution is provably still held.
        for _ in range(10):
            assert await asyncio.wait_for(store.submit(lambda conn: conn.execute('SELECT 1').fetchone()[0]), 30) == 1
            await asyncio.sleep(.01)
        assert not task.done()
        release.set()
        await task
    finally:
        release.set(); store.stop()


@pytest.mark.asyncio
async def test_cancelled_resolution_and_queued_commit_have_no_effects():
    store = Store(':memory:'); store.start()
    entered, release = threading.Event(), threading.Event()
    def batch(ids):
        entered.set(); assert release.wait(5); return {value: value for value in ids}
    store.set_spec_identity_resolver(lambda value: value, batch)
    try:
        row = await owner(store)
        task = asyncio.create_task(store.qa_admit(**admission(row)))
        await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert store._spec_workers == 1  # abandon does not free a running worker slot
        release.set()
        while store._spec_workers: await asyncio.sleep(.001)
        assert await count(store, 'v2_qa_commissions') == 0
        # Exercise cancellation after submission but before Store starts it.
        worker_entered, worker_release = threading.Event(), threading.Event()
        blocker = asyncio.create_task(store.submit(lambda conn: (worker_entered.set(), worker_release.wait(5))))
        await asyncio.to_thread(worker_entered.wait, 2)
        queued = asyncio.create_task(store._submit_spec_commit(lambda conn: conn.execute("INSERT INTO kv VALUES ('abandoned','yes')")))
        await asyncio.sleep(.01); queued.cancel()
        with pytest.raises(asyncio.CancelledError): await queued
        worker_release.set(); await blocker
        assert await store.get('abandoned') is None
    finally:
        release.set(); store.stop()


@pytest.mark.asyncio
async def test_report_batch_error_has_no_partial_report_or_awaiter_effect():
    store, sessions, server, ledger, frames = await _state()
    try:
        await ledger.ingest(_report('accept', QA, qa_verdict='accept'))
        calls = []
        def batch(ids): calls.append(1); return {}
        store.set_spec_identity_resolver(lambda value: pytest.fail('fallback'), batch)
        with pytest.raises(VerbError) as error:
            await ledger.report(_report('ready-failed', READY, completion_kind='implementation_ready', attestation={'stream_id': QA, 'report_id': 'accept'}))
        assert error.value.code == 'report_provenance_unavailable'
        assert len(calls) == 2
        assert await store.submit(lambda conn: conn.execute("SELECT count(*) FROM v2_reports WHERE report_id='ready-failed'").fetchone()[0]) == 0
        assert not any(frame.get('report_id') == 'ready-failed' for frame in frames)
    finally: store.stop()


@pytest.mark.asyncio
async def test_report_replay_skips_resolver_and_changed_payload_conflicts():
    store, sessions, server, ledger, frames = await _state()
    try:
        await ledger.ingest(_report('accept', QA, qa_verdict='accept'))
        message = _report('ready', READY, completion_kind='implementation_ready', attestation={'stream_id': QA, 'report_id': 'accept'})
        await ledger.report(message)
        store.set_spec_identity_resolver(lambda value: pytest.fail('replay resolution'), lambda ids: pytest.fail('replay batch'))
        assert (await ledger.report(message))['qa_attestation_validation']['state'] == 'verified'
        with pytest.raises(VerbError) as error:
            await ledger.report({**message, 'summary': 'changed'})
        assert error.value.code == 'report_id_replay_conflict'
    finally: store.stop()


@pytest.mark.asyncio
async def test_prepared_qa_and_intent_commit_or_refuse_together():
    store = Store(':memory:'); store.start()
    store.set_spec_identity_resolver(lambda value: value)
    try:
        row = await owner(store)
        args = admission(row)
        prepared = await store.qa_admit(**args, prepare_only=True)
        assert await count(store, 'v2_qa_commissions') == 0
        assert await store.reserve_stream_id('fixture', 'qa', ttl_s=30, request_id='request', nonce='owned')
        expected = spec_binding_source(row)
        await store.update_session('fixture', 'lead', role='worker')
        with pytest.raises(SpecInputsUnavailable):
            await store.record_spawn_intent('fixture', 'qa', {'open_fields': {}}, request_id='request', nonce='owned', expected_spec_sources=(('fixture:lead', expected),), prepared_qa=prepared)
        assert await count(store, 'v2_qa_commissions') == await count(store, 'v2_qa_surfaces') == 0
        assert (await store.reservations())[0]['payload'] is None
    finally: store.stop()


@pytest.mark.asyncio
async def test_report_retries_changed_referenced_verdict_without_stale_success():
    store, sessions, server, ledger, frames = await _state()
    entered, release = threading.Event(), threading.Event()
    calls = []
    try:
        await ledger.ingest(_report('accept', QA, qa_verdict='accept'))
        original = store._spec_identity_resolver
        def batch(ids):
            calls.append(1)
            if len(calls) == 1:
                entered.set(); assert release.wait(5)
            return {value: original(value) for value in ids}
        store.set_spec_identity_resolver(original, batch)
        task = asyncio.create_task(ledger.report(_report('ready-race', READY, completion_kind='implementation_ready', attestation={'stream_id': QA, 'report_id': 'accept'})))
        await asyncio.to_thread(entered.wait, 2)
        await store.submit(lambda conn: (conn.execute("UPDATE v2_reports SET qa_verdict='reject' WHERE report_id='accept'"), conn.commit()))
        release.set()
        reply = await task
        assert len(calls) == 2
        assert reply['qa_attestation_validation']['state'] == 'unverified'
        assert 'qa_verdict_not_accept' in reply['qa_attestation_validation']['reasons']
    finally:
        release.set(); store.stop()


@pytest.mark.asyncio
async def test_attach_retries_provenance_mutation_and_keeps_concurrent_binding(tmp_path, monkeypatch):
    for name in ['one', 'two', 'three']:
        path = tmp_path / f'work/in_progress/fixture__{name}/spec.md'; path.parent.mkdir(parents=True)
        path.write_text(f'---\nid: spec_fixture__{name}\n---\n')
    subject = SpecsSubsystem(memory_root=tmp_path.resolve(), session_summaries=lambda: [], changed_callback=lambda ids: None)
    store = Store(':memory:'); store.start()
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = subject._strict_capture
    def capture(*, admission):
        calls.append(1)
        if len(calls) == 1:
            entered.set(); assert release.wait(5)
        return original(admission=admission)
    monkeypatch.setattr(subject, '_strict_capture', capture)
    try:
        sessions = assemble_sessions(store, local_host='fixture')
        await sessions.open('fixture', 'lead', spec_id='spec_fixture__one')
        verbs = UIVerbs(store, sessions, SpawnCtl(store, sessions, tmux=object(), specs=subject), specs=subject)
        task = asyncio.create_task(verbs.session_spec_update({'action':'attach', 'host':'fixture', 'session_name':'lead', 'spec_id':'fixture__two'}))
        assert await asyncio.to_thread(entered.wait, 2)
        await store.update_session('fixture', 'lead', spec_ids=['spec_fixture__one', 'spec_fixture__three'])
        release.set(); result = await task
        assert len(calls) == 1  # the retry checks the unchanged tree without reading it all again
        assert result['session']['spec_ids'] == ['spec_fixture__one', 'spec_fixture__three', 'spec_fixture__two']
    finally:
        release.set(); store.stop()


@pytest.mark.asyncio
async def test_repeated_spec_updates_reread_an_unchanged_tree_once(tmp_path, monkeypatch):
    for name in ['one', 'two', 'three']:
        path = tmp_path / f'work/in_progress/fixture__{name}/spec.md'; path.parent.mkdir(parents=True)
        path.write_text(f'---\nid: spec_fixture__{name}\n---\n')
    subject = SpecsSubsystem(memory_root=tmp_path.resolve(), session_summaries=lambda: [], changed_callback=lambda ids: None)
    store = Store(':memory:'); store.start()
    calls = []
    original = subject._strict_capture
    def capture(*, admission):
        calls.append(1)
        return original(admission=admission)
    monkeypatch.setattr(subject, '_strict_capture', capture)
    try:
        sessions = assemble_sessions(store, local_host='fixture')
        await sessions.open('fixture', 'lead', spec_id='spec_fixture__one')
        verbs = UIVerbs(store, sessions, SpawnCtl(store, sessions, tmux=object(), specs=subject), specs=subject)
        async def update(action, name):
            result = await verbs.session_spec_update({'action': action, 'host': 'fixture', 'session_name': 'lead',
                                                      'spec_id': f'fixture__{name}'})
            return result['session']['spec_ids']
        await update('attach', 'two')
        await update('detach', 'two')
        assert await update('attach', 'three') == ['spec_fixture__one', 'spec_fixture__three']
        assert len(calls) == 1
        # A changed tree is read again before the next answer.
        shutil.rmtree(tmp_path / 'work/in_progress/fixture__two')
        with pytest.raises(VerbError) as refused:
            await update('attach', 'two')
        assert refused.value.code == 'spec_unresolved' and len(calls) == 2
    finally:
        store.stop()


@pytest.mark.asyncio
async def test_attach_never_joins_a_check_that_began_before_it(tmp_path, monkeypatch):
    for name in ['one', 'two', 'other']:
        path = tmp_path / f'work/in_progress/fixture__{name}/spec.md'; path.parent.mkdir(parents=True)
        path.write_text(f'---\nid: spec_fixture__{name}\n---\n')
    subject = SpecsSubsystem(memory_root=tmp_path.resolve(), session_summaries=lambda: [], changed_callback=lambda ids: None)
    store = Store(':memory:'); store.start()
    checked, release, asked = threading.Event(), threading.Event(), asyncio.Event()
    check, request = subject._probe_folders, subject._request_capture
    def hold(*args):
        check(*args)
        if not checked.is_set():
            checked.set(); assert release.wait(5)
    try:
        sessions = assemble_sessions(store, local_host='fixture')
        await sessions.open('fixture', 'lead', spec_id='spec_fixture__one')
        verbs = UIVerbs(store, sessions, SpawnCtl(store, sessions, tmux=object(), specs=subject), specs=subject)
        await spec_resolution_view(subject, ids=('fixture__one',), admission=True)
        monkeypatch.setattr(subject, '_probe_folders', hold)
        earlier = asyncio.create_task(spec_resolution_view(subject, ids=('fixture__one',), admission=True))
        assert await asyncio.to_thread(checked.wait, 5)
        # The earlier check has passed every folder. Now the wanted id becomes ambiguous.
        path.write_text('---\nid: spec_fixture__two\n---\n\nRenamed.\n')
        def note(**kwargs):
            asked.set()
            return request(**kwargs)
        monkeypatch.setattr(subject, '_request_capture', note)
        attach = asyncio.create_task(verbs.session_spec_update(
            {'action': 'attach', 'host': 'fixture', 'session_name': 'lead', 'spec_id': 'fixture__two'}))
        await asyncio.wait_for(asked.wait(), 5)
        release.set(); await earlier
        with pytest.raises(VerbError) as refused:
            await attach
        assert refused.value.code == 'spec_unresolved'
        assert (await store.fetch_session('fixture', 'lead'))['spec_ids'] == ['spec_fixture__one']
    finally:
        release.set(); store.stop()


@pytest.mark.parametrize('boundary', ['begin', 'insert'])
@pytest.mark.asyncio
async def test_cancel_after_callback_entry_before_sql_begin_rolls_back_report(boundary):
    store,sessions,server,ledger,frames=await _state()
    entered,release=threading.Event(),threading.Event()
    blocked=[]
    def trace(sql):
        at_boundary = sql == 'BEGIN IMMEDIATE' if boundary == 'begin' else sql.startswith('INSERT INTO v2_reports ')
        if at_boundary and not blocked:
            blocked.append(True); entered.set(); assert release.wait(5)
    try:
        await store.submit(lambda conn:conn.set_trace_callback(trace))
        task=asyncio.create_task(ledger.report(_report('cancelled-inside-callback',READY)))
        assert await asyncio.to_thread(entered.wait,3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError): await task
        assert await store.submit(lambda conn:conn.execute("SELECT count(*) FROM v2_reports WHERE report_id='cancelled-inside-callback'").fetchone()[0])==0
        assert not any(frame.get('report_id')=='cancelled-inside-callback' for frame in frames)
    finally:
        release.set(); await store.submit(lambda conn:conn.set_trace_callback(None));store.stop()


@pytest.mark.asyncio
async def test_cancelled_report_queued_before_commit_has_no_effects(monkeypatch):
    store,sessions,server,ledger,frames=await _state()
    worker_entered,worker_release=threading.Event(),threading.Event()
    queued=asyncio.Event()
    original=store._submit_spec_commit

    async def queue_behind_blocker(callback, **kwargs):
        blocker=asyncio.create_task(store.submit(lambda conn:(worker_entered.set(),worker_release.wait(5))))
        assert await asyncio.to_thread(worker_entered.wait,3)
        pending=asyncio.create_task(original(callback, **kwargs))
        # The new task runs to its first await: its checked Store callback is
        # queued behind the still-blocked real worker, before cancellation.
        await asyncio.sleep(0)
        assert store._queue.qsize() >= 1
        queued.set()
        try:
            return await pending
        finally:
            worker_release.set()
            await blocker

    monkeypatch.setattr(store, '_submit_spec_commit', queue_behind_blocker)
    try:
        task=asyncio.create_task(ledger.report(_report('cancelled-queued-report',READY)))
        await asyncio.wait_for(queued.wait(),3)
        task.cancel()
        worker_release.set()
        with pytest.raises(asyncio.CancelledError): await task
        assert await store.submit(lambda conn:conn.execute("SELECT count(*) FROM v2_reports WHERE report_id='cancelled-queued-report'").fetchone()[0])==0
        assert not any(frame.get('report_id')=='cancelled-queued-report' for frame in frames)
    finally:
        worker_release.set();store.stop()
