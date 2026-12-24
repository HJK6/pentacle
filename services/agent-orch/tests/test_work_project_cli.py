"""Project CLI wire shapes and credential failure through the production transport.

Synthetic replies and loopback sockets cover command construction on Darwin and
Linux; mutation controls reverse lane order, omit paging or block verb admission.
These tests require the CLI test dependencies and do not address a live daemon.
"""
import pytest
from agent_orch import cli, work_project_cli

@pytest.fixture(autouse=True)
def configure(monkeypatch):
    monkeypatch.setattr(work_project_cli, 'DEFAULT_COMPOSITE', 'home:assistant')


def test_create_sends_title_icon_and_ordered_lanes(monkeypatch):
    sent = []
    async def call(config, payload, *, timeout):
        sent.append(payload)
        return {'type': 'assistant.operation.ok', 'project': {'project_id': 'wp-one'}}
    monkeypatch.setattr(cli, 'assistant_once', call)
    monkeypatch.setattr(cli, 'load_config', lambda: None)
    args = cli.build_parser().parse_args(['work-project', 'create', '--title', 'Product', '--icon', 'key', '--lane', 'one', '--lane', 'two', '--request-id', 'create'])
    assert args.func(args) == 0
    assert sent[0]['payload'] == {'title': 'Product', 'icon': 'key', 'lanes': ['one', 'two']}
    assert 'project_id' not in sent[0] and 'expected_project_version' not in sent[0]


@pytest.mark.parametrize('name,extra,payload', [('set-text', ['--title', 'New'], {'title': 'New'}), ('set-lanes', ['--lane', 'b', '--lane', 'a'], {'lanes': ['b', 'a']}), ('set-lanes', [], {'lanes': []}), ('remove', [], {})])
def test_existing_project_writers(monkeypatch, name, extra, payload):
    sent = []
    async def call(config, message, *, timeout):
        sent.append(message)
        return {'type': 'assistant.operation.ok'}
    monkeypatch.setattr(cli, 'assistant_once', call)
    monkeypatch.setattr(cli, 'load_config', lambda: None)
    args = cli.build_parser().parse_args(['work-project', name, 'wp-one', '--expected-version', '3', '--request-id', 'r'] + extra)
    assert args.func(args) == 0
    assert sent[0]['payload'] == payload and sent[0]['project_id'] == 'wp-one' and sent[0]['expected_project_version'] == 3


def test_project_verbs_pass_the_production_transport(monkeypatch, tmp_path):
    import asyncio
    import json
    from queue import Queue
    from agent_orch import wsclient
    from test_wsclient import StubServer, Config
    monkeypatch.setenv('AGENT_ORCH_STREAM_ID', 'fixture:planner')
    monkeypatch.setenv('AGENT_ORCH_STREAM_TOKEN', 'seat-test-secret')
    monkeypatch.delenv('AGENT_ORCH_STREAM_TOKEN_FILE', raising=False)
    for payload in ({'type': 'work_projects.list'}, {'type': 'work_projects.show', 'project_id': 'wp-1'},
                    {'type': 'assistant.operation', 'operation': 'work_project.create', 'payload': {'title': 'T', 'icon': 'key'}}):
        captured = Queue()
        async def handler(ws):
            await ws.recv()
            command = json.loads(await ws.recv())
            captured.put(command)
            await ws.send(json.dumps({'type': command['type'] + '.ok', 'request_id': command['request_id']}))
        with StubServer(handler) as server:
            reply = asyncio.run(wsclient.assistant_once(Config(server.url, 'operator-test-token', 'fixture', tmp_path), payload, timeout=2))
        assert reply['type'] == payload['type'] + '.ok'
        assert captured.get(timeout=2)['type'] == payload['type']
    with pytest.raises(ValueError, match='assistant_verb_invalid'):
        asyncio.run(wsclient.assistant_once(Config('ws://127.0.0.1:1', 'token', 'fixture', tmp_path), {'type': 'unrelated'}, timeout=1))


def test_list_follows_pages_and_show_prints_events(monkeypatch, capsys):
    calls = []
    def call(args, request):
        calls.append(dict(request))
        if request['type'] == 'work_projects.show':
            return {'type': 'work_projects.show.ok', 'project': {'project_id': 'wp-a'}, 'events': [{'event_id': 'event-a'}]}
        if 'after_project_id' not in request:
            return {'type': 'work_projects.list.ok', 'projects': [{'project_id': 'wp-a'}], 'next_after_created_at': 'a', 'next_after_project_id': 'wp-a'}
        return {'type': 'work_projects.list.ok', 'projects': [{'project_id': 'wp-b'}], 'next_after_created_at': None, 'next_after_project_id': None}
    monkeypatch.setattr(work_project_cli, '_call', call)
    args = cli.build_parser().parse_args(['work-project', 'list', '--json'])
    assert args.func(args) == 0
    import json
    assert [p['project_id'] for p in json.loads(capsys.readouterr().out)['projects']] == ['wp-a', 'wp-b']
    assert calls[1]['after_project_id'] == 'wp-a' and calls[1]['after_created_at'] == 'a'
    args = cli.build_parser().parse_args(['work-project', 'show', 'wp-a'])
    assert args.func(args) == 0 and 'event-a' in capsys.readouterr().out


def test_list_marks_a_project_that_is_not_shown(monkeypatch, capsys):
    rows = [{'project_id': 'wp-a', 'version': 1, 'title': 'Trips', 'icon': 'key', 'lanes': ['one', 'two'], 'open_lanes': 2},
            {'project_id': 'wp-b', 'version': 1, 'title': 'Budget', 'icon': 'key', 'lanes': ['three', 'four'], 'open_lanes': 1},
            {'project_id': 'wp-c', 'version': 2, 'title': 'Gone', 'icon': 'key', 'lanes': [], 'open_lanes': 0, 'removed_at': '2026-01-01'}]
    monkeypatch.setattr(work_project_cli, '_call', lambda args, request: {'type': 'work_projects.list.ok', 'projects': rows})
    args = cli.build_parser().parse_args(['work-project', 'list', '--include-removed'])
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.endswith('  (hidden: fewer than two unfinished lanes)') for line in lines] == [False, True, False]


def test_a_refusal_prints_its_sentence(monkeypatch, capsys):
    sentence = ('A project needs at least two lanes that are not finished. A parked lane counts. '
                'One lane stands alone, without a project.')
    monkeypatch.setattr(work_project_cli, '_call', lambda args, request: {
        'type': 'assistant.operation.error', 'error_code': 'work_project_needs_two_lanes', 'error': sentence})
    args = cli.build_parser().parse_args(['work-project', 'create', '--title', 'T', '--icon', 'key', '--lane', 'one', '--request-id', 'r'])
    assert args.func(args) == 1
    assert capsys.readouterr().err == sentence + '\n'


@pytest.mark.parametrize('name', ['set-text', 'set-lanes', 'remove'])
def test_existing_project_writers_require_version_and_request_id(name):
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(['work-project', name, 'wp-a', '--request-id', 'r'])
    with pytest.raises(SystemExit):
        parser.parse_args(['work-project', name, 'wp-a', '--expected-version', '1'])


def test_create_requires_request_id_without_expected_version():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(['work-project', 'create', '--title', 'Product', '--icon', 'key'])
    args = parser.parse_args(['work-project', 'create', '--title', 'Product', '--icon', 'key', '--request-id', 'r'])
    assert not hasattr(args, 'expected_version')


def test_credential_failure_propagates(monkeypatch):
    from agent_orch.send_boundary import OutboundIdentity, ServiceCredentialUnavailable
    def unavailable(args, request):
        raise ServiceCredentialUnavailable(OutboundIdentity('service', 'fixture:service'))
    monkeypatch.setattr(work_project_cli, '_call', unavailable)
    args = cli.build_parser().parse_args(['work-project', 'list'])
    with pytest.raises(ServiceCredentialUnavailable):
        args.func(args)
