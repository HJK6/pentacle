"""The desk verbs for guidance batches and retro proposals, under the assistant.owed authorization."""
import asyncio
import subprocess
from dataclasses import replace
from types import SimpleNamespace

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
            h = Harness(store, composite, seat['session_generation'])
            h.retro = rpc.RetroGuidance(SimpleNamespace(store=store))
            await h.retro.initialize()
            await body(store, h)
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
    return await h.retro.request(h.composite, family, action, dict(args or {}, type=verb), who or auth(h))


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
        shown = note(h, 'retro-revise-2', ref='message:request-a')
        await h.composite.publish(shown, actor_stream_id=ROOT)
        revised = await call(h, 'assistant.retro.revise', {'report_id': report_id, 'ordinal': 2, 'proposal': dict(item(2), change='second try'),
                                                           'shown_message_id': 'publication:retro-revise-2'})
        assert revised['version'] == 2
        claimed = await call(h, 'assistant.retro.dispatch', {'report_id': report_id})
        assert [c['ordinal'] for c in claimed['claimed']] == [1] and claimed['claimed'][0]['change'] == 'exact change 1'
        again = await call(h, 'assistant.retro.dispatch', {'report_id': report_id})
        assert again['claimed'] == [] and again['uncertain'] == [1]
        pid = claimed['claimed'][0]['proposal_id']
        await call(h, 'assistant.retro.settle', {'proposal_id': pid, 'version': 1, 'outcome': 'done', 'ref': 'spec-a', 'attempt': claimed['claimed'][0]['attempt']})
        assert (await call(h, 'assistant.retro.dispatch', {'report_id': report_id}))['uncertain'] == []
        gone = await call(h, 'assistant.retro.withdraw', {'report_id': report_id})
        assert gone['report']['state'] == 'withdrawn'
    run(tmp_path, body)


def test_the_desk_records_a_discussion_message_and_an_operator_reply_to_it_resumes_that_proposal(tmp_path):
    from test_retro_proposals import v
    async def body(store, h):
        await h.route('request-a')
        await h.composite.publish(note(h, 'retro-report-1', ref='message:request-a'), actor_stream_id=ROOT)
        await h.composite.publish(note(h, 'retro-discuss-4', ref='message:request-a'), actor_stream_id=ROOT)
        opened = await call(h, 'assistant.retro.open', {'report_message_id': 'publication:retro-report-1', 'proposals': [item(i) for i in range(1, 5)]})
        report_id = opened['report']['report_id']

        async def reply(identity, reply_to):
            return await h.composite.accept_input({'message': 'what about 4?', 'msg_id': identity, 'request_id': identity,
                                                   'reply_to_message_id': reply_to}, operator_principal='operator:fixture')
        with pytest.raises(ValueError, match='assistant_explicit_reply_unresolved'):
            await reply('reply-before', 'publication:retro-discuss-4')
        noted = await call(h, 'assistant.retro.note', {'report_id': report_id, 'message_id': 'publication:retro-discuss-4', 'ordinal': 4, 'version': 1})
        assert noted['noted']['ordinal'] == 4
        await reply('reply-after', 'publication:retro-discuss-4')
        out = await call(h, 'assistant.retro.decide', {'input_identity': 'reply-after', 'decisions': [{'version': 1, 'verb': 'discuss'}]})
        assert out['results'] == [{'ordinal': 4, 'result': 'discussing', 'version': 1}]
        for bad in ({'report_id': 'retro-none', 'message_id': 'publication:m'}, {'report_id': report_id, 'message_id': 'publication:m', 'ordinal': 9},
                    {'report_id': report_id, 'message_id': ''}):
            with pytest.raises(ValueError, match='retro_report_not_found|retro_proposal_unavailable|assistant_retro_argument_missing'):
                await call(h, 'assistant.retro.note', bad)
    run(tmp_path, body)


def test_feedback_binds_to_a_real_operator_input_and_the_context_packet_carries_it(tmp_path):
    async def body(store, h):
        await h.route('request-a')
        await h.composite.publish(note(h, 'retro-report-1', ref='message:request-a'), actor_stream_id=ROOT)
        report_message = 'publication:retro-report-1'
        report_id = (await call(h, 'assistant.retro.open', {'report_message_id': report_message, 'proposals': [item(i) for i in range(1, 4)]}))['report']['report_id']
        await h.composite.accept_input({'message': 'number 2 was useless', 'msg_id': 'reply-fb', 'request_id': 'reply-fb',
                                        'reply_to_message_id': report_message}, operator_principal='operator:fixture')
        base = {'report_id': report_id, 'ordinal': 2, 'kind': 'useless', 'note': 'repeats an existing rule'}
        for bad in ({'input_identity': 'never-admitted'}, {'input_identity': 'reply-fb', 'kind': 'meh'}):
            with pytest.raises(ValueError, match='assistant_retro_feedback_unbound|assistant_retro_feedback_kind_invalid'):
                await call(h, 'assistant.retro.feedback', dict(base, **bad))
        assert await store.submit(lambda c: c.execute('SELECT count(*) FROM v2_retro_feedback').fetchone()[0]) == 0
        before = await call(h, 'assistant.retro.show', {'report_id': report_id})
        await call(h, 'assistant.retro.feedback', dict(base, input_identity='reply-fb'))
        assert await call(h, 'assistant.retro.show', {'report_id': report_id}) == before
        packet = (await call(h, 'assistant.retro.context', {'report_id': report_id, 'input_identity': 'reply-fb',
                                                            'desk_note': 'what would help instead?', 'ordinals': [2]}))['packet']
        assert [p['ordinal'] for p in packet['proposals']] == [2]
        assert packet['feedback'] == 'number 2 was useless' and packet['desk_note'] == 'what would help instead?'
        with pytest.raises(ValueError, match='assistant_retro_argument_unknown:feedback'):
            await call(h, 'assistant.retro.context', {'report_id': report_id, 'input_identity': 'reply-fb', 'feedback': 'a paraphrase'})
        assert [f['note'] for f in packet['selection_feedback']] == ['repeats an existing rule']
        assert 'exact change 1' not in str(packet) and 'exact change 3' not in str(packet)
        with pytest.raises(ValueError, match='assistant_owed_unauthorized'):
            await call(h, 'assistant.retro.context', {'report_id': report_id, 'input_identity': 'reply-fb'},
                       who=dict(auth(h), scoped_principal='scoped'))
    run(tmp_path, body)


def test_only_the_desk_binding_or_an_operator_may_use_the_verbs_and_unknown_fields_are_refused(tmp_path):
    async def body(store, h):
        other = (await store.fetch_session(*OTHER.split(':', 1)))['session_generation']
        for verb, args in (('assistant.retro.open', {'report_message_id': 'publication:x', 'proposals': [item(1)]}),
                           ('assistant.retro.show', {'report_id': 'retro-none'}),
                           ('assistant.guidance.read', {'batch_id': 'none'}),
                           ('assistant.retro.note', {'report_id': 'r', 'message_id': 'publication:m'}),
                           ('assistant.retro.feedback', {'report_id': 'r', 'ordinal': 1, 'kind': 'useless', 'note': 'n', 'input_identity': 'i'}),
                           ('assistant.retro.context', {'report_id': 'r', 'input_identity': 'i'})):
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
            await h.retro.request(h.composite, 'retro', 'delete', {}, auth(h))
        operator = {'operator_authenticated': True, 'operator_principal': 'operator:fixture'}
        assert (await call(h, 'assistant.retro.open', {'report_message_id': 'publication:y', 'proposals': []}, who=operator)) == {'report': None}
    run(tmp_path, body)


def pending_guidance(tmp_path):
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
    return sel.Config(repo=str(repo), initial_from=base)


def test_the_guidance_verbs_read_the_stored_packet_and_record_the_review(tmp_path):
    cfg = pending_guidance(tmp_path)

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


def test_guidance_review_accepts_and_ignores_an_epoch_from_an_older_caller(tmp_path):
    cfg = pending_guidance(tmp_path)

    async def body(store, h):
        out = await store.submit(lambda c: gc.run_check(c, NOW, 'on', cfg=cfg, desk={'stream_id': ROOT, 'generation': h.generation}))
        done = await call(h, 'assistant.guidance.review', {'batch_id': out['batch_id'], 'status': 'reviewed', 'covered_parts': [1], 'epoch': 'stale-ticket'})
        assert done == {'status': 'reviewed', 'batch_id': out['batch_id'], 'covered_parts': [1]}
    run(tmp_path, body)


def test_the_daemon_registers_exactly_the_desk_verbs():
    from pathlib import Path
    root = Path(rpc.__file__).parent
    assert 'retro_guidance' not in (root / 'server.py').read_text() and 'retro_guidance' not in (root / 'store.py').read_text()
    wiring = (root / 'main.py').read_text()
    assert 'RetroGuidance(server)' in wiring and 'retro_guidance.wire_handlers()' in wiring and 'retro_guidance.attach(outbound, fleet=' in wiring
    assert sorted(rpc.VERBS) == sorted([
        'assistant.guidance.read', 'assistant.guidance.review', 'assistant.retro.open', 'assistant.retro.show', 'assistant.retro.decide',
        'assistant.retro.revise', 'assistant.retro.withdraw', 'assistant.retro.dispatch', 'assistant.retro.settle',
        'assistant.retro.note', 'assistant.retro.feedback', 'assistant.retro.context'])


def test_an_unshown_replacement_cannot_be_approved_by_a_reply_to_the_report_that_never_showed_it(tmp_path):
    """The advisor's replay: v1 is published, v2 is stored but never shown, the operator says 'approve 1'."""
    async def body(store, h):
        await h.route('first')
        msg = note(h, 'retro-report-1', ref='message:first')
        msg['message'] = '1. exact change 1\n2. exact change 2'
        await h.composite.publish(msg, actor_stream_id=ROOT)
        pub = 'publication:retro-report-1'
        rid = (await call(h, 'assistant.retro.open', dict(report_message_id=pub, proposals=[item(1), item(2)])))['report']['report_id']
        # Revising without a published message that shows it is refused outright.
        with pytest.raises(ValueError, match='assistant_retro_argument_missing:shown_message_id'):
            await call(h, 'assistant.retro.revise', dict(report_id=rid, ordinal=1, proposal=dict(item(1), change='replacement NEVER SHOWN')))
        with pytest.raises(ValueError, match='assistant_retro_shown_unpublished'):
            await call(h, 'assistant.retro.revise', dict(report_id=rid, ordinal=1, proposal=dict(item(1), change='replacement NEVER SHOWN'),
                                                         shown_message_id='publication:never-published'))
        # Naming the report message itself as the showing of the replacement is not newer than version 1.
        with pytest.raises(ValueError, match='retro_version_show_not_newer'):
            await call(h, 'assistant.retro.revise', dict(report_id=rid, ordinal=1, proposal=dict(item(1), change='replacement NEVER SHOWN'),
                                                         shown_message_id=pub))
        await h.composite.accept_input(dict(message='approve 1', msg_id='reply-a', request_id='reply-a', reply_to_message_id=pub),
                                       operator_principal='operator:fixture')
        result = await call(h, 'assistant.retro.decide', dict(input_identity='reply-a', decisions=[dict(ordinal=1, version=2, verb='approve')]))
        assert result['results'] == [{'ordinal': 1, 'result': 'stale_version', 'current_version': 1}]
        claim = await call(h, 'assistant.retro.dispatch', dict(report_id=rid))
        assert claim['claimed'] == []
        assert (await call(h, 'assistant.retro.show', {'report_id': rid}))['report']['approved'] == []
    run(tmp_path, body)


def test_a_properly_shown_revision_is_decidable_only_by_a_reply_sent_after_it_was_shown(tmp_path):
    async def body(store, h):
        await h.route('first')
        await h.composite.publish(note(h, 'retro-report-1', ref='message:first'), actor_stream_id=ROOT)
        pub = 'publication:retro-report-1'
        rid = (await call(h, 'assistant.retro.open', dict(report_message_id=pub, proposals=[item(1)])))['report']['report_id']
        await h.composite.accept_input(dict(message='early', msg_id='reply-early', request_id='reply-early', reply_to_message_id=pub),
                                       operator_principal='operator:fixture')
        await h.composite.publish(note(h, 'retro-revision-1', ref='message:first'), actor_stream_id=ROOT)
        await call(h, 'assistant.retro.revise', dict(report_id=rid, ordinal=1, proposal=dict(item(1), change='narrower'),
                                                     shown_message_id='publication:retro-revision-1'))
        early = await call(h, 'assistant.retro.decide', dict(input_identity='reply-early', decisions=[dict(ordinal=1, version=2, verb='approve')]))
        assert early['results'][0]['result'] == 'not_shown_in_reply_target'
        await h.composite.accept_input(dict(message='approve', msg_id='reply-late', request_id='reply-late', reply_to_message_id='publication:retro-revision-1'),
                                       operator_principal='operator:fixture')
        late = await call(h, 'assistant.retro.decide', dict(input_identity='reply-late', decisions=[dict(version=2, verb='approve')]))
        assert late['results'] == [{'ordinal': 1, 'result': 'approved', 'version': 2}]
        assert [c['change'] for c in (await call(h, 'assistant.retro.dispatch', dict(report_id=rid)))['claimed']] == ['narrower']
    run(tmp_path, body)


def test_the_desk_verb_returns_the_reverted_intermediate_state_in_the_commission(tmp_path):
    repo = tmp_path / 'memory'
    repo.mkdir()
    env = {'GIT_AUTHOR_NAME': 'f', 'GIT_AUTHOR_EMAIL': 'f@example.invalid', 'GIT_COMMITTER_NAME': 'f', 'GIT_COMMITTER_EMAIL': 'f@example.invalid'}

    def git(*a):
        import os
        return subprocess.run(['git', '-C', str(repo), *a], check=True, capture_output=True, text=True, env={**os.environ, **env}).stdout.strip()
    git('init', '-q', '-b', 'main')
    for body_text, message in (('keep a', 'base'), ('INTERMEDIATE STATE B', 'try b'), ('keep a', 'revert to a')):
        (repo / 'AGENTS.md').write_text(f'# T\n\n## Rule A\n\n{body_text}\n')
        git('add', '-A'); git('commit', '-q', '-m', message)
        if message == 'base':
            base = git('rev-parse', 'HEAD')
    cfg = sel.Config(repo=str(repo), initial_from=base)

    async def body(store, h):
        out = await store.submit(lambda c: gc.run_check(c, NOW, 'on', cfg=cfg, desk={'stream_id': ROOT, 'generation': h.generation}))
        read = await call(h, 'assistant.guidance.read', {'batch_id': out['batch_id']})
        assert 'INTERMEDIATE STATE B' in read['commission'] and 'revision 1/2' in read['commission'] and 'revision 2/2' in read['commission']
    run(tmp_path, body)
