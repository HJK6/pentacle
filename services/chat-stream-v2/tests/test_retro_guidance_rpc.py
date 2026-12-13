"""The desk verbs for guidance batches and retro proposals, under the assistant.owed authorization."""
import asyncio
import inspect
import subprocess
from dataclasses import replace

import pytest

import guidance_cursor as gc
import guidance_selector as sel
import retro_guidance_rpc as rpc
import retro_proposals as rp
from assistant_composite import AssistantComposite
from store import Store
from test_assistant_dispatch_turn_final import Harness
from test_assistant_owed import note
from test_assistant_prose_mirror import ASSISTANT, ROOT, _config

OTHER = 'fixture-root:other'
NOW = 1_796_600_000


def run(tmp_path, body):
    async def go():
        store = Store(str(tmp_path / 'store.db'))
        store.start()
        composite = None
        try:
            seat = await store.open_session(*ROOT.split(':', 1), provider='claude', pane_pid='4242')
            await store.open_session(*OTHER.split(':', 1), provider='claude', pane_pid='4343')
            async def dispatch(route):
                return {'delivery': 'landed'}
            composite = AssistantComposite(store, config=replace(_config(seat['session_generation']), strict_publication_default=True), dispatch=dispatch)
            await composite.ensure_projection()
            await body(store, Harness(store, composite, seat['session_generation']))
        finally:
            if composite:
                await composite.stop()
            store.stop()
    asyncio.run(go())


def auth(h, stream=ROOT, generation=None):
    return {'token_verified': True, 'stream_id': stream, 'session_generation': generation or h.generation}


def item(n):
    return dict(problem=f'problem {n}', change=f'exact change {n}', benefit='b', downside='d', test='t', evidence=[f'ev-{n}'])


async def call(h, verb, args=None, who=None):
    _, family, action = verb.split('.', 2)
    return await rpc.request(h.composite, family, action, dict(args or {}, type=verb), who or auth(h))


def test_the_retro_journey_runs_through_the_desk_verbs(tmp_path):
    from test_retro_proposals import v
    async def body(store, h):
        await h.route('request-a')
        await h.composite.publish(note(h, 'retro-report-1', ref='message:request-a'), actor_stream_id=ROOT)
        report_message = 'publication:retro-report-1'
        opened = await call(h, 'assistant.retro.open', {'report_message_id': report_message, 'proposals': [item(1), item(2)]})
        report_id = opened['report']['report_id']
        await h.composite.accept_input({'message': 'approve 1', 'msg_id': 'reply-1', 'request_id': 'reply-1',
                                        'reply_to_message_id': report_message}, operator_principal='operator:fixture')
        decided = await call(h, 'assistant.retro.decide', {'input_identity': 'reply-1', 'decisions': [v(1, 'approve')]})
        assert decided['results'][0]['result'] == 'approved'
        assert [p['ordinal'] for p in (await call(h, 'assistant.retro.show', {'report_id': report_id}))['report']['approved']] == [1]
        revised = await call(h, 'assistant.retro.revise', {'report_id': report_id, 'ordinal': 2, 'proposal': dict(item(2), change='second try')})
        assert revised['version'] == 2
        claimed = await call(h, 'assistant.retro.dispatch', {'report_id': report_id})
        assert [c['ordinal'] for c in claimed['claimed']] == [1] and claimed['claimed'][0]['change'] == 'exact change 1'
        again = await call(h, 'assistant.retro.dispatch', {'report_id': report_id})
        assert again['claimed'] == [] and again['uncertain'] == [1]
        pid = claimed['claimed'][0]['proposal_id']
        await call(h, 'assistant.retro.settle', {'proposal_id': pid, 'version': 1, 'outcome': 'done', 'ref': 'spec-a'})
        assert (await call(h, 'assistant.retro.dispatch', {'report_id': report_id}))['uncertain'] == []
        gone = await call(h, 'assistant.retro.withdraw', {'report_id': report_id})
        assert gone['report']['state'] == 'withdrawn'
    run(tmp_path, body)


def test_only_the_desk_binding_or_an_operator_may_use_the_verbs_and_unknown_fields_are_refused(tmp_path):
    async def body(store, h):
        other = (await store.fetch_session(*OTHER.split(':', 1)))['session_generation']
        for verb, args in (('assistant.retro.open', {'report_message_id': 'publication:x', 'proposals': [item(1)]}),
                           ('assistant.retro.show', {'report_id': 'retro-none'}),
                           ('assistant.guidance.read', {'batch_id': 'none'})):
            with pytest.raises(ValueError, match='assistant_owed_unauthorized'):
                await call(h, verb, args, who=auth(h, stream=OTHER, generation=other))
            with pytest.raises(ValueError, match='assistant_owed_unauthorized'):
                await call(h, verb, args, who={'token_verified': False, 'stream_id': ROOT, 'session_generation': h.generation})
            with pytest.raises(ValueError, match='assistant_owed_unauthorized'):
                await call(h, verb, args, who=dict(auth(h), scoped_principal='scoped'))
        assert await store.submit(lambda c: c.execute('SELECT count(*) FROM v2_retro_report').fetchone()[0]) == 0
        with pytest.raises(ValueError, match='assistant_retro_argument_unknown:surprise'):
            await call(h, 'assistant.retro.show', {'report_id': 'r', 'surprise': 1})
        with pytest.raises(ValueError, match='assistant_retro_verb_invalid'):
            await rpc.request(h.composite, 'retro', 'delete', {}, auth(h))
        operator = {'operator_authenticated': True, 'operator_principal': 'operator:fixture'}
        assert (await call(h, 'assistant.retro.open', {'report_message_id': 'publication:y', 'proposals': []}, who=operator)) == {'report': None}
    run(tmp_path, body)


def test_the_guidance_verbs_read_the_stored_packet_and_record_the_review(tmp_path):
    repo = tmp_path / 'memory'
    repo.mkdir()
    env = {'GIT_AUTHOR_NAME': 'f', 'GIT_AUTHOR_EMAIL': 'f@example.invalid', 'GIT_COMMITTER_NAME': 'f', 'GIT_COMMITTER_EMAIL': 'f@example.invalid'}
    def git(*a):
        import os
        return subprocess.run(['git', '-C', str(repo), *a], check=True, capture_output=True, text=True, env={**os.environ, **env}).stdout.strip()
    git('init', '-q', '-b', 'main')
    (repo / 'AGENTS.md').write_text('# T\n\n## Rule A\n\none\n')
    git('add', '-A'); git('commit', '-q', '-m', 'base')
    base = git('rev-parse', 'HEAD')
    (repo / 'AGENTS.md').write_text('# T\n\n## Rule A\n\ntwo\n')
    git('add', '-A'); git('commit', '-q', '-m', 'Fix\n\nOperator instruction 5')
    cfg = sel.Config(repo=str(repo), initial_from=base)

    async def body(store, h):
        out = await store.submit(lambda c: gc.run_check(c, NOW, 'on', cfg=cfg, desk={'stream_id': ROOT, 'generation': h.generation}))
        read = await call(h, 'assistant.guidance.read', {'batch_id': out['batch_id'], 'packet': True})
        assert read['parts'] == 1 and 'Rule A' in read['commission'] and read['packet']['batch_id'] == out['batch_id']
        assert 'part 1/1' in (await call(h, 'assistant.guidance.read', {'batch_id': out['batch_id'], 'part': 1}))['commission']
        with pytest.raises(ValueError, match='assistant_guidance_part_invalid'):
            await call(h, 'assistant.guidance.read', {'batch_id': out['batch_id'], 'part': 9})
        with pytest.raises(ValueError, match='guidance_batch_not_found'):
            await call(h, 'assistant.guidance.read', {'batch_id': 'missing'})
        done = await call(h, 'assistant.guidance.review', {'batch_id': out['batch_id'], 'status': 'reviewed', 'covered_parts': [1], 'findings': 2})
        assert done == {'status': 'reviewed', 'batch_id': out['batch_id'], 'covered_parts': [1]}
        snap = await store.submit(lambda c: gc.snapshot(c))
        assert snap['cursor']['reviewed_sha'] == snap['cursor']['read_sha'] and snap['batches'][0]['state'] == 'reviewed'
    run(tmp_path, body)


def test_the_daemon_registers_exactly_the_desk_verbs():
    import server
    source = inspect.getsource(server)
    assert 'retro_guidance_rpc.VERBS' in source and '_on_assistant_retro_guidance' in source
    assert sorted(rpc.VERBS) == sorted([
        'assistant.guidance.read', 'assistant.guidance.review', 'assistant.retro.open', 'assistant.retro.show', 'assistant.retro.decide',
        'assistant.retro.revise', 'assistant.retro.withdraw', 'assistant.retro.dispatch', 'assistant.retro.settle'])
