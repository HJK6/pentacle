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
