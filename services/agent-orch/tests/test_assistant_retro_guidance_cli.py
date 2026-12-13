"""Desk verbs for guidance batches and retro proposals map to fixed daemon RPCs."""
import asyncio
import json

import pytest

import agent_orch.cli as cli
from agent_orch import wsclient
from agent_orch.config import Config

BATCH = 'abc123abc123abc123ab'
CASES = [
    (['guidance', 'read', BATCH, '--part', '2', '--packet'], 'assistant.guidance.read', {'batch_id': BATCH, 'part': 2, 'packet': True}),
    (['guidance', 'review', BATCH, '--status', 'reviewed', '--covered-parts', '1,2', '--cost', '1200', '--findings', '3', '--context-gaps', '1'],
     'assistant.guidance.review', {'batch_id': BATCH, 'status': 'reviewed', 'covered_parts': [1, 2], 'cost': 1200, 'findings': 3, 'context_gaps': 1}),
    (['retro', 'open', '--report-message-id', 'publication:note-a', '--proposals', '[{"problem":"p"}]'],
     'assistant.retro.open', {'report_message_id': 'publication:note-a', 'proposals': [{'problem': 'p'}]}),
    (['retro', 'show', 'retro-0123456789ab'], 'assistant.retro.show', {'report_id': 'retro-0123456789ab'}),
    (['retro', 'decide', '--input-identity', 'input-a', '--decisions', '[{"ordinal":1,"version":1,"verb":"approve"}]'],
     'assistant.retro.decide', {'input_identity': 'input-a', 'decisions': [{'ordinal': 1, 'version': 1, 'verb': 'approve'}]}),
    (['retro', 'revise', 'retro-0123456789ab', '4', '--shown-message-id', 'publication:revise-4', '--proposal', '{"change":"c"}'],
     'assistant.retro.revise', {'report_id': 'retro-0123456789ab', 'ordinal': 4, 'shown_message_id': 'publication:revise-4', 'proposal': {'change': 'c'}}),
    (['retro', 'withdraw', 'retro-0123456789ab', '--ordinal', '3'], 'assistant.retro.withdraw', {'report_id': 'retro-0123456789ab', 'ordinal': 3}),
    (['retro', 'withdraw', 'retro-0123456789ab'], 'assistant.retro.withdraw', {'report_id': 'retro-0123456789ab'}),
    (['retro', 'dispatch', 'retro-0123456789ab'], 'assistant.retro.dispatch', {'report_id': 'retro-0123456789ab'}),
    (['retro', 'note', 'retro-0123456789ab', '--message-id', 'publication:discuss-4', '--ordinal', '4'],
     'assistant.retro.note', {'report_id': 'retro-0123456789ab', 'message_id': 'publication:discuss-4', 'ordinal': 4}),
    (['retro', 'feedback', 'retro-0123456789ab', '2', '--kind', 'useless', '--note', 'repeats a rule', '--input-identity', 'input-b'],
     'assistant.retro.feedback', {'report_id': 'retro-0123456789ab', 'ordinal': 2, 'kind': 'useless', 'note': 'repeats a rule', 'input_identity': 'input-b'}),
    (['retro', 'context', 'retro-0123456789ab', '--input-identity', 'input-c', '--desk-note', 'narrower?', '--ordinals', '4,2'],
     'assistant.retro.context', {'report_id': 'retro-0123456789ab', 'input_identity': 'input-c', 'desk_note': 'narrower?', 'ordinals': [4, 2]}),
    (['retro', 'context', 'retro-0123456789ab', '--input-identity', 'input-c'],
     'assistant.retro.context', {'report_id': 'retro-0123456789ab', 'input_identity': 'input-c'}),
    (['retro', 'note', 'retro-0123456789ab', '--message-id', 'publication:shows-2', '--ordinal', '2', '--version', '2'],
     'assistant.retro.note', {'report_id': 'retro-0123456789ab', 'message_id': 'publication:shows-2', 'ordinal': 2, 'version': 2}),
    (['retro', 'settle', 'retro-0123456789ab.1', '1', '--outcome', 'done', '--ref', 'spec-a', '--attempt', '2'],
     'assistant.retro.settle', {'proposal_id': 'retro-0123456789ab.1', 'version': 1, 'outcome': 'done', 'ref': 'spec-a', 'attempt': 2}),
]


@pytest.mark.parametrize('argv,verb,fields', CASES, ids=[c[1] + str(i) for i, c in enumerate(CASES)])
def test_each_desk_command_sends_one_fixed_verb(monkeypatch, argv, verb, fields):
    seen = []
    monkeypatch.setattr(cli, '_assistant_call', lambda a, p: seen.append(p) or 0)
    args = cli.build_parser().parse_args(['assistant', *argv, '--composite-stream-id', 'fixture:assistant'])
    assert args.func(args) == 0
    assert seen == [{'type': verb, 'composite_stream_id': 'fixture:assistant', **fields}]


def test_json_arguments_may_come_from_a_file(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cli, '_assistant_call', lambda a, p: seen.append(p) or 0)
    path = tmp_path / 'proposals.json'
    path.write_text('[{"problem":"from file"}]')
    args = cli.build_parser().parse_args(['assistant', 'retro', 'open', '--report-message-id', 'publication:n', '--proposals-file', str(path)])
    assert args.func(args) == 0 and seen[0]['proposals'] == [{'problem': 'from file'}]


@pytest.mark.parametrize('argv', [
    ['retro', 'open', '--report-message-id', 'publication:n', '--proposals', '{"not":"a list"}'],
    ['retro', 'decide', '--input-identity', 'i', '--decisions', 'not json'],
    ['retro', 'revise', 'r', '1', '--shown-message-id', 'publication:m', '--proposal', '[1]'],
])
def test_malformed_json_is_refused_before_any_call(monkeypatch, capsys, argv):
    seen = []
    monkeypatch.setattr(cli, '_assistant_call', lambda a, p: seen.append(p) or 0)
    args = cli.build_parser().parse_args(['assistant', *argv])
    assert args.func(args) == 2 and seen == [] and 'must be' in capsys.readouterr().err


def test_non_integer_ordinals_are_refused_before_any_call(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(cli, '_assistant_call', lambda a, p: seen.append(p) or 0)
    args = cli.build_parser().parse_args(['assistant', 'retro', 'context', 'r', '--input-identity', 'i', '--ordinals', '1,x'])
    assert args.func(args) == 2 and seen == [] and 'comma-separated integers' in capsys.readouterr().err


def test_bad_enums_are_refused_by_the_parser():
    for argv in (['retro', 'feedback', 'r', '1', '--kind', 'meh', '--note', 'n', '--input-identity', 'i'], ['guidance', 'review', BATCH, '--status', 'maybe'], ['retro', 'settle', 'p', '1', '--outcome', 'sent', '--attempt', '1'], ['retro', 'settle', 'p', '1', '--outcome', 'done']):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(['assistant', *argv])


@pytest.mark.parametrize('verb', sorted({c[1] for c in CASES}))
def test_the_assistant_client_admits_the_new_verbs_and_still_refuses_others(monkeypatch, tmp_path, verb):
    sent = []

    async def one_shot(config, payload, **kw):
        sent.append(payload['type'])
        return {'type': payload['type'] + '.ok'}
    monkeypatch.setattr(wsclient, '_one_shot_rpc', one_shot)
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'fixture:desk')
    monkeypatch.setenv('AGENT_ORCH_STREAM_TOKEN', 'seat-test-secret')
    config = Config('ws://127.0.0.1:1', 'operator-test-token', 'fixture', tmp_path)
    assert asyncio.run(wsclient.assistant_once(config, {'type': verb, 'request_id': 'r'}, timeout=1))['type'] == verb + '.ok'
    assert sent == [verb]
    with pytest.raises(ValueError, match='assistant_verb_invalid'):
        asyncio.run(wsclient.assistant_once(config, {'type': 'assistant.retro.delete', 'request_id': 'r'}, timeout=1))
