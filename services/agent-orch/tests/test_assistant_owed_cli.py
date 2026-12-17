"""The two publication commands share owed fields, but not batch support."""
import pytest
import agent_orch.cli as cli
from test_send_file_cli import wire

@pytest.mark.parametrize('action,tail',[('open',['--label','result','--message-id','input-a','--due','+2h']),('close',['owed-012345abcdef','--void','--reason','This was opened in error']),('list',['--closed','--since','2026-01-01T00:00:00Z']),('show',['owed-012345abcdef'])])
def test_owed_verbs(monkeypatch,action,tail):
    seen=[];monkeypatch.setattr(cli,'_assistant_call',lambda a,p:seen.append(p) or 0)
    args=cli.build_parser().parse_args(['assistant','owed',action,'--composite-stream-id','local:assistant',*tail])
    assert args.func(args)==0 and seen[0]['type']=='assistant.owed.'+action


def test_publish_fields(monkeypatch):
    seen=[];monkeypatch.setattr(cli,'_assistant_call',lambda a,p:seen.append(p) or 0)
    a=cli.build_parser().parse_args(['assistant','publish','--request-id','note-a','--composite-stream-id','local:assistant','--proactive','--publish-kind','prose','--message','Result','--note-type','result','--ref','owed:owed-012345abcdef','--owes','next','--owes-due','+1h','--owes-lane','lane-a','--closes','owed-012345abcdef'])
    a.func(a);assert seen[0]['owes']=='next' and seen[0]['closes']==['owed-012345abcdef']


def test_send_file_fields(wire):
    a=cli.build_parser().parse_args(['send-file','--upload-id','synthetic-upload','--to','local:assistant','--dispatch-id','dispatch-a','--reply-to-message-id','input-a','--publish-kind','prose','--owes','next','--owes-due','+1h','--owes-spec','spec-a','--closes','owed-012345abcdef'])
    assert cli.send_file(a)==0
    assert wire[0][1]['owes']=='next' and wire[0][1]['owes_spec']=='spec-a'
    with pytest.raises(SystemExit):cli.build_parser().parse_args(['send-file','--upload-id','synthetic-upload','--reply-to-message-ids','a','b'])

@pytest.mark.parametrize('valid',[True,False])
def test_send_file_returns_only_validated_owed_receipts(wire,monkeypatch,capsys,valid):
    import json
    async def publish(*a,**k):
        return {'type':'assistant.publish.ok','owed_id':'owed-012345abcdef' if valid else 'arbitrary text','closed_owed_ids':['owed-fedcba543210'] if valid else ['arbitrary text']}
    monkeypatch.setattr(cli,'assistant_once',publish)
    a=cli.build_parser().parse_args(['send-file','--upload-id','synthetic-upload','--to','local:assistant','--dispatch-id','dispatch-a','--reply-to-message-id','input-a','--publish-kind','prose','--owes','next'])
    assert cli.send_file(a)==0
    result=json.loads(capsys.readouterr().out)
    if valid:assert result['owed_id']=='owed-012345abcdef' and result['closed_owed_ids']==['owed-fedcba543210']
    else:assert 'owed_id' not in result and 'closed_owed_ids' not in result


def call(monkeypatch, *argv):
    seen = []; monkeypatch.setattr(cli, '_assistant_call', lambda a, p: seen.append(p) or 0)
    args = cli.build_parser().parse_args(['assistant', 'owed', *argv, '--composite-stream-id', 'local:assistant'])
    assert args.func(args) == 0
    return seen[0]


def test_remind_carries_the_whole_setting(monkeypatch):
    p = call(monkeypatch, 'remind', '--message-id', 'input-a', '--text', 'Replace the filter', '--local-time', '09:00',
             '--tz', 'America/Chicago', '--extra', 'unlimited')
    assert p == {'type': 'assistant.owed.remind', 'composite_stream_id': 'local:assistant', 'message_id': 'input-a',
                 'text': 'Replace the filter', 'local_time': '09:00', 'tz': 'America/Chicago', 'extra': 'unlimited'}
    p = call(monkeypatch, 'remind', '--message-id', 'input-a', '--text', 'Call', '--at', '+2h', '--every', '1d', '--extra', '2')
    assert (p['at'], p['interval'], p['extra']) == ('+2h', '1d', '2')


@pytest.mark.parametrize('verb,tail,key', [('done', [], None), ('cancel', [], None), ('pause', [], None), ('resume', [], None),
                                             ('snooze', ['--until', '2027-01-08T15:00:00Z'], 'until')])
def test_reminder_verbs_name_the_users_message(monkeypatch, verb, tail, key):
    p = call(monkeypatch, verb, '--by-message', 'input-b', *tail)
    assert p['type'] == 'assistant.owed.' + verb and p['by_message'] == 'input-b' and 'owed_id' not in p
    if key: assert p[key] == '2027-01-08T15:00:00Z'
    named = call(monkeypatch, verb, 'owed-012345abcdef', '--by-message', 'input-b', *tail)
    assert named['owed_id'] == 'owed-012345abcdef'


@pytest.mark.parametrize('verb', ['done', 'cancel', 'snooze', 'pause', 'resume', 'edit'])
def test_reminder_verbs_require_the_users_message(verb):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(['assistant', 'owed', verb])


def test_remind_requires_text_and_source():
    for argv in (['--message-id', 'a'], ['--text', 'x']):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(['assistant', 'owed', 'remind', *argv])


def test_edit_and_open_followup_flags(monkeypatch):
    p = call(monkeypatch, 'edit', 'owed-012345abcdef', '--by-message', 'input-c', '--followup-interval', '1h', '--followup-extra', '2')
    assert (p['followup_interval'], p['followup_extra']) == ('1h', '2')
    p = call(monkeypatch, 'open', '--label', 'result', '--message-id', 'input-a', '--followup-interval', '30m')
    assert p['followup_interval'] == '30m' and 'followup_extra' not in p
    p = call(monkeypatch, 'edit', '--by-message', 'input-c', '--text', 'New text', '--local-time', '10:30', '--tz', 'America/Chicago')
    assert (p['text'], p['local_time']) == ('New text', '10:30')


def test_legacy_verbs_are_unchanged(monkeypatch):
    p = call(monkeypatch, 'open', '--label', 'result', '--message-id', 'input-a', '--due', '+2h')
    assert p == {'type': 'assistant.owed.open', 'composite_stream_id': 'local:assistant', 'label': 'result', 'message_id': 'input-a', 'due': '+2h'}


def test_work_link_flags_keep_one_spec_a_string(monkeypatch):
    seen=[];monkeypatch.setattr(cli,'_assistant_call',lambda a,p:seen.append(p) or 0)
    base=['assistant','publish','--request-id','publish:d','--composite-stream-id','local:assistant','--dispatch-id','d',
          '--reply-to-message-id','input-a','--publish-kind','prose','--response-state','final','--message','Result','--owes','result']
    for tail in (['--owes-spec','spec_a__one'],['--owes-spec','spec_a__one','--owes-spec','spec_a__two','--owes-shipped','spec_a__three'],
                 ['--owes-message-only']):
        a=cli.build_parser().parse_args(base+tail);a.func(a)
    assert seen[0]['owes_spec']=='spec_a__one' and 'owes_shipped' not in seen[0] and 'owes_kind' not in seen[0]
    assert seen[1]['owes_spec']==['spec_a__one','spec_a__two'] and seen[1]['owes_shipped']==['spec_a__three']
    assert seen[2]['owes_kind']=='message' and 'owes_spec' not in seen[2]


def test_send_file_work_links(wire):
    a=cli.build_parser().parse_args(['send-file','--upload-id','synthetic-upload','--to','local:assistant','--dispatch-id','dispatch-a',
        '--reply-to-message-id','input-a','--publish-kind','prose','--owes','next','--owes-spec','spec_a__one','--owes-shipped','spec_a__two'])
    assert cli.send_file(a)==0
    assert wire[0][1]['owes_spec']=='spec_a__one' and wire[0][1]['owes_shipped']==['spec_a__two']


def test_open_relink_and_queue(monkeypatch):
    p=call(monkeypatch,'open','--label','result','--message-id','input-a','--spec-id','spec_a__one','--spec-id','spec_a__two',
           '--shipped-spec-id','spec_a__three')
    assert p['spec_id']==['spec_a__one','spec_a__two'] and p['shipped_spec_id']==['spec_a__three'] and 'commitment' not in p
    p=call(monkeypatch,'open','--label','note','--message-id','input-a','--message-only')
    assert p['commitment']=='message' and 'spec_id' not in p
    p=call(monkeypatch,'open','--label','result','--message-id','input-a','--spec-id','spec_a__one')
    assert p['spec_id']=='spec_a__one'
    p=call(monkeypatch,'relink','owed-012345abcdef','--add-spec-id','spec_a__four','--drop-spec-id','spec_a__one',
           '--reason','The automatic proposals spec was replaced by its successor')
    assert (p['type'],p['owed_id'],p['add_spec_id'],p['drop_spec_id'])==('assistant.owed.relink','owed-012345abcdef',['spec_a__four'],['spec_a__one'])
    p=call(monkeypatch,'relink','owed-012345abcdef','--work','--add-spec-id','spec_a__one','--reason','Reconciled from the source receipt message')
    assert p['commitment']=='work'
    with pytest.raises(SystemExit):cli.build_parser().parse_args(['assistant','owed','relink','owed-012345abcdef','--work','--message-only','--reason','x'*20])
    p=call(monkeypatch,'queue','--group','attention')
    assert p=={'type':'assistant.owed.queue','composite_stream_id':'local:assistant','group':'attention'}
