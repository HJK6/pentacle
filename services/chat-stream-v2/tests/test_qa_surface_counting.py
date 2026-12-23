"""Unnamed and worker review counting on the real send and report journeys."""
from __future__ import annotations

import asyncio
import logging

import pytest

from sessions import VerbError
from store import Store
import qa_dispatch
from test_qa_dispatch_counter import LEAD, SPEC, SHA, issue, report_msg, send_msg, state

NAMED = 'admission'
UNNAMED = {'qa_surface': None}
DEFAULT = f'{SPEC}:unknown'


async def surfaces(store):
    return await store.submit(lambda conn: [tuple(r) for r in conn.execute(
        'SELECT reviewer,surface,cycle FROM v2_qa_commissions ORDER BY reviewer')])


async def reject_and_adjudicate(store, ledger, server, name):
    surface = dict((r, s) for r, s, _ in await surfaces(store))[f'localhost:{name}']
    await ledger.ingest(report_msg(name))
    response = await issue(server, 'adjudicate', report_id=f'reject-{name}', surface=surface,
                           adjudicated_valid=True, reason='AC admission is violated')
    assert response['type'] == 'coordination.spec_issue.adjudicate.ok', response


def test_unnamed_review_joins_the_single_named_surface():
    async def run():
        store, _, _, comms, ledger, server = await state()
        try:
            assert (await comms.send(send_msg('qa1')))['delivery'] == 'landed'
            assert (await comms.send(send_msg('qa2', **UNNAMED)))['delivery'] == 'landed'
            assert [s for _, s, _ in await surfaces(store)] == [NAMED, NAMED]
        finally:
            store.stop()

    asyncio.run(run())


def test_named_and_unnamed_rejects_reach_one_limit():
    async def run():
        store, _, tmux, comms, ledger, server = await state()
        try:
            await comms.send(send_msg('qa1'))
            await reject_and_adjudicate(store, ledger, server, 'qa1')
            await comms.send(send_msg('qa2', **UNNAMED))
            await reject_and_adjudicate(store, ledger, server, 'qa2')
            before = len(tmux.pastes)
            with pytest.raises(VerbError) as caught:
                await comms.send(send_msg('qa3'))
            assert caught.value.code == 'qa_dispatch_reject_limit'
            assert caught.value.extra['report_ids'] == ['reject-qa1', 'reject-qa2']
            assert len(tmux.pastes) == before
        finally:
            store.stop()

    asyncio.run(run())


def test_unnamed_review_without_a_named_surface_uses_the_canonical_default():
    async def run():
        store, _, _, comms, _, _ = await state()
        try:
            await comms.send(send_msg('qa1', **UNNAMED))
            await comms.send(send_msg('qa2', **UNNAMED))
            assert [s for _, s, _ in await surfaces(store)] == [DEFAULT, DEFAULT]
        finally:
            store.stop()

    asyncio.run(run())


def test_unnamed_review_with_several_named_surfaces_uses_the_canonical_default():
    async def run():
        store, _, _, comms, _, _ = await state()
        try:
            await comms.send(send_msg('qa1'))
            await comms.send(send_msg('qa2', qa_surface='other'))
            await comms.send(send_msg('qa3', **UNNAMED))
            assert dict((r, s) for r, s, _ in await surfaces(store))['localhost:qa3'] == DEFAULT
        finally:
            store.stop()

    asyncio.run(run())


def test_existing_default_rows_keep_their_surface_and_cycle():
    async def run():
        store, _, _, comms, _, _ = await state()
        try:
            legacy = f'{SPEC}:qa'
            await store.submit(lambda conn: (
                conn.execute('INSERT INTO v2_qa_surfaces VALUES (?,?,3)', (SPEC, legacy)),
                conn.execute(
                    'INSERT INTO v2_qa_commissions (reviewer,generation,msg_id,coordinator,coordinator_generation,'
                    'spec_id,surface,cycle,payload_hash,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                    ('localhost:old', 'g', 0, LEAD, 'g', SPEC, legacy, 3, 'h', 1.0)), conn.commit()))
            before = await store.submit(lambda conn: (
                [tuple(r) for r in conn.execute('SELECT * FROM v2_qa_surfaces ORDER BY surface')],
                [tuple(r) for r in conn.execute('SELECT * FROM v2_qa_commissions ORDER BY reviewer')]))
            await comms.send(send_msg('qa1'))
            await comms.send(send_msg('qa2', **UNNAMED))
            assert dict((r, s) for r, s, _ in await surfaces(store))['localhost:qa2'] == NAMED
            after = await store.submit(lambda conn: (
                [tuple(r) for r in conn.execute('SELECT * FROM v2_qa_surfaces ORDER BY surface')],
                [tuple(r) for r in conn.execute("SELECT * FROM v2_qa_commissions WHERE reviewer='localhost:old'")]))
            assert after[1] == [row for row in before[1]]
            assert (SPEC, legacy, 3) in after[0]
        finally:
            store.stop()

    asyncio.run(run())


def worker_verdict(**overrides):
    return report_msg('worker', **overrides)


def unclassified_warnings(caplog):
    return [r for r in caplog.records if r.name == 'chat_streamd_v2.qa_dispatch'
            and r.levelno == logging.WARNING and getattr(r, 'subsystem', None) == 'qa_dispatch'
            and getattr(r, 'event', None) == 'qa_verdict_unclassified_seat']


def test_worker_seat_verdict_warns_once_and_is_still_accepted(caplog):
    async def run():
        store, _, _, _, ledger, _ = await state()
        try:
            with caplog.at_level(logging.WARNING, logger='chat_streamd_v2.qa_dispatch'):
                first = await ledger.ingest(worker_verdict())
                again = await ledger.ingest(worker_verdict())
            assert first['report_id'] == again['report_id'] == 'reject-worker'
            warnings = unclassified_warnings(caplog)
            assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
            assert warnings[0].stream_id == 'localhost:worker'
            assert warnings[0].report_id == 'reject-worker'
        finally:
            store.stop()

    asyncio.run(run())


def test_classified_qa_seat_verdict_does_not_warn(caplog):
    async def run():
        store, _, _, _, ledger, _ = await state()
        try:
            with caplog.at_level(logging.WARNING, logger='chat_streamd_v2.qa_dispatch'):
                await ledger.ingest(report_msg('qa1'))
            assert unclassified_warnings(caplog) == []
        finally:
            store.stop()

    asyncio.run(run())


def test_worker_report_without_a_verdict_does_not_warn(caplog):
    async def run():
        store, _, _, _, ledger, _ = await state()
        try:
            with caplog.at_level(logging.WARNING, logger='chat_streamd_v2.qa_dispatch'):
                await ledger.ingest({'report_id': 'plain-worker', 'from_stream_id': 'localhost:worker',
                                     'msg_id': 0, 'status': 'done', 'summary': 'Implemented the change',
                                     'findings': [], 'no_findings': True, 'next_action': 'none'})
            assert unclassified_warnings(caplog) == []
        finally:
            store.stop()

    asyncio.run(run())


def test_worker_seat_commissioned_with_qa_fields_does_not_warn(caplog):
    async def run():
        store, _, _, comms, ledger, _ = await state()
        try:
            assert (await comms.send(send_msg('worker')))['delivery'] == 'landed'
            with caplog.at_level(logging.WARNING, logger='chat_streamd_v2.qa_dispatch'):
                await ledger.ingest(worker_verdict())
            assert unclassified_warnings(caplog) == []
        finally:
            store.stop()

    asyncio.run(run())


def test_unnamed_replay_keeps_its_surface_after_a_named_surface_appears():
    async def run():
        store, _, _, comms, _, _ = await state()
        try:
            msg = {'stream_token': 'qa-counter-test-token', 'from_stream_id': LEAD, 'qa_spec_id': SPEC,
                   'initial_prompt': 'Review the change'}
            row = {'role': 'qa', 'spec_ids': [SPEC]}
            target = await store.fetch_session('localhost', 'qa2')
            call = dict(row=row, reviewer='localhost:qa2', generation=target['session_generation'], msg_id=5)
            first = await qa_dispatch.admit(store, msg, **call)
            assert first['surface'] == DEFAULT
            await comms.send(send_msg('qa1'))
            replay = await qa_dispatch.admit(store, msg, **call)
            assert replay['surface'] == DEFAULT
            assert len([1 for r, s, _ in await surfaces(store) if r == 'localhost:qa2']) == 1
        finally:
            store.stop()

    asyncio.run(run())


# --- Named target on a review that carries several specs ------------------- #

from store_qa import QaError  # noqa: E402

MULTI = ['spec_fixture__alpha', 'spec_fixture__beta', 'spec_fixture__gamma']
ALIASES = {'spec_fixture__beta_renamed': 'spec_fixture__beta'}


async def multi_spec_store(assigned='spec_fixture__elsewhere'):
    known = {*MULTI, 'spec_fixture__elsewhere', 'spec_fixture__outside'}
    store = Store(':memory:')
    store.set_spec_identity_resolver(lambda value: ALIASES.get(value, value if value in known else None))
    store.start()
    owner = await store.open_session('fixture', 'coordinator', role='lead', spec_id=assigned,
                                     spec_ids=[assigned], assigned_spec_id=assigned)
    return store, owner


def multi_admission(owner, named, **overrides):
    return {'scope': {'spec_id': named, 'surface': 'implementation', 'cycle': 1},
            'actor': 'fixture:coordinator', 'actor_generation': owner['session_generation'],
            'reviewer': 'fixture:review', 'generation': 'review-generation', 'msg_id': 0,
            'payload_hash': 'a' * 64, 'target_specs': list(MULTI), **overrides}


@pytest.mark.parametrize('assigned', ['spec_fixture__elsewhere', 'spec_fixture__alpha'])
@pytest.mark.parametrize('named', ['spec_fixture__beta', 'spec_fixture__beta_renamed'])
def test_named_target_in_the_review_set_is_used_before_the_assignment(assigned, named):
    async def go():
        store, owner = await multi_spec_store(assigned)
        try:
            result = await store.qa_admit(**multi_admission(owner, named))
            assert result['spec_id'] == 'spec_fixture__beta' and result['surface'] == 'implementation'
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize('named', ['spec_fixture__outside', 'unresolved-alias'])
def test_named_target_outside_the_review_set_is_refused(named):
    async def go():
        store, owner = await multi_spec_store('spec_fixture__alpha')
        try:
            with pytest.raises(QaError) as refused:
                await store.qa_admit(**multi_admission(owner, named))
            assert refused.value.code == 'qa_spec_mismatch'
            assert await store.submit(lambda conn: conn.execute(
                'SELECT count(*) FROM v2_qa_commissions').fetchone()[0]) == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_exact_replay_keeps_its_spec_after_tags_and_assignment_change():
    async def go():
        store, owner = await multi_spec_store()
        try:
            first = await store.qa_admit(**multi_admission(owner, 'spec_fixture__beta'))
            assert first['spec_id'] == 'spec_fixture__beta'
            await store.update_session('fixture', 'coordinator', assigned_spec_id='spec_fixture__alpha')
            replay = await store.qa_admit(**multi_admission(
                owner, 'spec_fixture__beta', target_specs=['spec_fixture__alpha', 'spec_fixture__gamma']))
            assert (replay['spec_id'], replay['surface']) == (first['spec_id'], first['surface'])
            other = await store.open_session('fixture', 'other', role='lead', spec_id='spec_fixture__beta',
                                             spec_ids=['spec_fixture__beta'])
            for named, changed in (('spec_fixture__beta', {'payload_hash': 'b' * 64}),
                                   ('spec_fixture__beta', {'actor': 'fixture:other',
                                                           'actor_generation': other['session_generation']}),
                                   ('spec_fixture__alpha', {})):
                with pytest.raises(QaError) as conflict:
                    await store.qa_admit(**multi_admission(owner, named, **changed))
                assert conflict.value.code == 'qa_commission_conflict'
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize('targets', [MULTI, ['spec_fixture__beta']], ids=['several', 'single'])
def test_unknown_named_alias_is_refused_on_a_first_request(targets):
    async def go():
        store, owner = await multi_spec_store()
        try:
            with pytest.raises(QaError) as refused:
                await store.qa_admit(**multi_admission(owner, 'spec_fixture__unknown_alias', target_specs=targets))
            assert refused.value.code == 'qa_spec_mismatch'
        finally:
            store.stop()
    asyncio.run(go())


def test_replay_with_an_unknown_alias_is_refused_not_admitted_as_the_stored_item():
    """Same reviewer, message, body and actor, but the named target changed to
    a name that does not resolve: not an exact replay."""
    async def go():
        store, owner = await multi_spec_store()
        try:
            first = await store.qa_admit(**multi_admission(owner, 'spec_fixture__beta'))
            assert first['spec_id'] == 'spec_fixture__beta'
            with pytest.raises(QaError) as refused:
                await store.qa_admit(**multi_admission(owner, 'spec_fixture__unknown_alias'))
            assert refused.value.code == 'qa_spec_mismatch'
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize('named', [123, ['spec_fixture__beta'], '!!!'], ids=['number', 'list', 'junk'])
def test_malformed_named_target_on_several_specs_never_falls_back(named):
    async def go():
        store, owner = await multi_spec_store('spec_fixture__alpha')
        try:
            with pytest.raises(QaError) as refused:
                await store.qa_admit(**multi_admission(owner, named))
            assert refused.value.code == 'qa_spec_mismatch'
            assert await store.submit(lambda conn: conn.execute(
                'SELECT count(*) FROM v2_qa_commissions').fetchone()[0]) == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_named_target_on_a_single_spec_review_must_be_that_spec():
    async def go():
        store, owner = await multi_spec_store()
        try:
            with pytest.raises(QaError) as refused:
                await store.qa_admit(**multi_admission(owner, 'spec_fixture__outside',
                                                       target_specs=['spec_fixture__beta']))
            assert refused.value.code == 'qa_spec_mismatch'
            assert await store.submit(lambda conn: conn.execute(
                'SELECT count(*) FROM v2_qa_commissions').fetchone()[0]) == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_replay_naming_an_item_on_a_commission_stored_blank_is_a_conflict():
    async def go():
        store, owner = await multi_spec_store()
        try:
            first = await store.qa_admit(**multi_admission(owner, None))
            assert first['spec_id'] == ''
            with pytest.raises(QaError) as conflict:
                await store.qa_admit(**multi_admission(owner, 'spec_fixture__beta'))
            assert conflict.value.code == 'qa_commission_conflict'
        finally:
            store.stop()
    asyncio.run(go())
