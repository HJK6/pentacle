"""send-file with an MP4 or MOV video: a made-up daemon behind the real client, no fleet connection."""
import base64
import hashlib
import json

import pytest

import agent_orch.cli as cli
import agent_orch.file_delivery as delivery
import agent_orch.wsclient as wsclient

VIDEO_ID = 'vid-' + 'a' * 32
THREAD = 'thr-' + 'b' * 32
FILM = bytes(range(256)) * 6000  # two pieces
FACTS = dict(upload_id=VIDEO_ID, filename='clip.mp4', mime='video/mp4', size=9, duration_ms=1500, width=320, height=180,
             uploader={'principal_id': 'not-printed'})


class Daemon:
    """Answers the upload verbs. `replies[verb]` holds answers that go out first."""

    def __init__(self):
        self.calls, self.replies, self.queue, self.body, self.closed = [], {}, [], b'', 0
        self.replies['get'] = [{'state': 'preparing'}]

    async def send(self, raw):
        message = json.loads(raw)
        verb = message['type'].removeprefix('chat_video.')
        self.calls.append((verb, message))
        if self.replies.get(verb):
            answer = self.replies[verb].pop(0)
        else:
            if verb == 'append':
                assert message['offset'] == len(self.body)
                self.body += base64.b64decode(message['data_b64'])
            answer = {'limits': {'upload': True, 'max_bytes': 200_000_000},
                      'begin': {'video_id': VIDEO_ID, 'state': 'receiving', 'next_offset': 0},
                      'append': {'next_offset': len(self.body)}, 'finish': {'state': 'preparing'},
                      'get': {'state': 'ready', 'video': FACTS}}[verb]
        kind = '.error' if 'error_code' in answer else '.ok'
        self.queue.append({'type': message['type'] + kind, 'request_id': message['request_id'], **answer})

    async def recv(self):
        return json.dumps(self.queue.pop(0))

    async def close(self):
        self.closed += 1

    def verbs(self):
        return [verb for verb, _ in self.calls]


@pytest.fixture
def daemon(monkeypatch):
    made, calls = Daemon(), []

    async def connect(_config):
        return made

    async def rpc(_config, payload, **_kw):
        calls.append(payload)
        return {'type': payload['type'] + '.ok', 'event_id': 7, 'duplicate': False, 'secret': 'not printed'}

    async def no_wait(_seconds):
        pass
    monkeypatch.setattr(cli, 'load_config', lambda: object())
    monkeypatch.setattr(wsclient, '_connect_rpc_ready', connect)
    monkeypatch.setattr(wsclient.asyncio, 'sleep', no_wait)
    monkeypatch.setattr(cli, 'assistant_once', rpc)
    made.sent = calls
    return made


@pytest.fixture
def film(tmp_path):
    path = tmp_path / 'clip.mov'
    path.write_bytes(FILM)
    return path


def send(capsys, *argv):
    rc = cli.send_file(cli.build_parser().parse_args(['send-file', *map(str, argv)]))
    return rc, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_a_film_goes_up_in_pieces_and_prints_its_receipt(daemon, film, capsys):
    rc, (receipt,) = send(capsys, film)
    assert rc == 0 and receipt == {name: value for name, value in FACTS.items() if name != 'uploader'}
    assert daemon.body == FILM and daemon.closed == 1 and not daemon.sent
    assert daemon.verbs() == ['limits', 'begin', 'append', 'append', 'finish', 'get', 'get']
    begin = daemon.calls[1][1]
    assert (begin['name'], begin['size_bytes']) == ('clip.mp4', len(FILM))
    assert begin['sha256'] == hashlib.sha256(FILM).hexdigest() and 'request_key' not in begin


def test_the_same_request_id_finds_the_same_film(daemon, film, capsys):
    daemon.replies['begin'] = [{'state': 'ready', 'video': FACTS}]
    rc, (_, posted) = send(capsys, film, '--own', '--request-id', 'again')
    assert rc == 0 and daemon.verbs() == ['limits', 'begin'] and daemon.calls[1][1]['request_key'] == 'again'
    assert posted == {'type': 'chat_video.post.ok', 'upload_id': VIDEO_ID, 'event_id': 7, 'duplicate': False}


def test_a_film_goes_to_the_own_chat_a_thread_and_the_desk(daemon, film, capsys):
    assert send(capsys, '--upload-id', VIDEO_ID, '--own', '--caption', ' Look ')[0] == 0
    assert send(capsys, '--upload-id', VIDEO_ID, '--thread', THREAD, '--request-id', 'once')[0] == 0
    assert send(capsys, '--from-receipt', json.dumps({'upload_id': VIDEO_ID}), '--to', 'home:assistant', '--proactive')[0] == 0
    own, thread, desk = daemon.sent
    assert own == {'type': 'chat_video.post', 'request_id': 'send-file:' + VIDEO_ID, 'video_id': VIDEO_ID, 'caption': 'Look'}
    assert thread == {'type': 'thread_ledger.thread.post', 'thread_id': THREAD, 'message': '',
                      'key': 'video:' + hashlib.sha256(b'once').hexdigest(), 'attachment_ids': [VIDEO_ID]}
    assert desk['type'] == 'assistant.publish' and desk['attachment_ids'] == [VIDEO_ID]
    assert not daemon.calls


@pytest.mark.parametrize('verb', ['limits', 'begin', 'append', 'finish', 'get'])
def test_the_words_of_the_service_are_shown_and_nothing_is_posted(daemon, film, capsys, verb):
    daemon.replies[verb] = [{'error_code': 'chat_video_no_room', 'error': 'There is no room for a video right now.'}]
    rc, lines = send(capsys, film, '--own')
    assert rc == 1 and lines == [{'type': 'send_file.error', 'error_code': 'chat_video_no_room',
                                  'error': 'There is no room for a video right now.'}]
    assert not daemon.sent and daemon.closed == 1


def test_a_film_over_the_limit_is_refused_before_it_is_read(daemon, film, capsys, monkeypatch):
    daemon.replies['limits'] = [{'upload': True, 'max_bytes': 1_000_000}]
    daemon.replies['begin'] = [{'error_code': 'chat_video_too_big', 'error': 'This video is 2 MB. A video can be up to 1 MB.'}]
    rc, (refusal,) = send(capsys, film)
    assert rc == 1 and refusal['error'].startswith('This video is 2 MB.')
    assert 'sha256' not in daemon.calls[1][1] and not daemon.body


def test_an_unknown_refusal_shows_its_code_only(daemon, film, capsys):
    daemon.replies['limits'] = [{'error_code': 'unsupported', 'error': 'a detail of the service'}]
    assert send(capsys, film) == (1, [{'type': 'send_file.error', 'error_code': 'unsupported'}])


def test_a_piece_the_busy_service_did_not_take_goes_again(daemon, film, capsys):
    daemon.replies['append'] = [{'error_code': 'server_overloaded', 'error': 'busy'}] * 2
    assert send(capsys, film)[0] == 0
    assert daemon.body == FILM and daemon.verbs().count('append') == 4


def test_a_refused_post_keeps_the_receipt(daemon, film, capsys, monkeypatch):
    async def refuse(_config, payload, **_kw):
        return {'type': payload['type'] + '.error', 'error_code': 'chat_video_other_chat',
                'error': 'A video cannot be sent to this chat.'}
    monkeypatch.setattr(cli, 'assistant_once', refuse)
    for place, kind in ((['--own'], 'chat_video.post'), (['--thread', THREAD], 'thread_ledger.thread.post'),
                        (['--to', 'home:assistant', '--proactive'], 'assistant.publish')):
        rc, lines = send(capsys, '--upload-id', VIDEO_ID, *place)
        assert rc == 1 and lines == [{'type': kind + '.error', 'error_code': 'chat_video_other_chat',
                                      'upload_id': VIDEO_ID, 'error': 'A video cannot be sent to this chat.'}]


def test_a_film_that_changes_while_it_is_sent_is_not_finished(daemon, film, capsys):
    append = daemon.send

    async def grow(raw):
        if json.loads(raw)['type'] == 'chat_video.append' and not daemon.body:
            with film.open('ab') as handle:
                handle.write(b'more')
        await append(raw)
    daemon.send = grow
    rc, (refusal,) = send(capsys, film)
    assert rc == 2 and refusal['error_code'] == 'file_changed'
    assert 'finish' not in daemon.verbs() and daemon.closed == 1


@pytest.mark.parametrize('place', [['--own'], ['--thread', THREAD]])
@pytest.mark.parametrize('source', ['paper', 'id', 'receipt'])
def test_only_a_film_goes_to_the_own_chat_or_a_thread(daemon, tmp_path, capsys, place, source):
    paper = tmp_path / 'sample.pdf'
    paper.write_bytes(b'%PDF synthetic')
    argv = {'paper': [paper], 'id': ['--upload-id', 'a-picture'], 'receipt': ['--from-receipt', '{"upload_id":"a-picture"}']}
    rc, lines = send(capsys, *argv[source], *place)
    assert rc == 2 and lines == [{'type': 'send_file.error', 'error_code': 'video_required',
                                  'error': 'Only an MP4 or MOV video goes to --own or --thread.'}]
    assert not daemon.calls and not daemon.sent


@pytest.mark.parametrize('extra,code', [
    (['--thread', 'thr-short'], 'thread_id_invalid'),
    (['--own', '--dispatch-id', 'd'], 'publish_options_invalid'),
    (['--own', '--tag', 'idea'], 'publish_options_invalid'),
    (['--thread', THREAD, '--response-state', 'final'], 'publish_options_invalid'),
    (['--own', '--proactive'], 'publish_target_required'),
    (['--own', '--request-id', ' '], 'publish_request_id_required'),
])
def test_options_of_another_place_are_refused_before_the_upload(daemon, film, capsys, extra, code):
    rc, (refusal,) = send(capsys, film, *extra)
    assert rc == 2 and refusal['error_code'] == code
    assert not daemon.calls and not daemon.sent


def test_a_film_goes_to_one_place(film):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(['send-file', str(film), '--own', '--thread', THREAD])


def test_a_film_in_a_secret_place_is_not_opened(daemon, tmp_path, monkeypatch, capsys):
    secret = tmp_path / '.ssh' / 'clip.mp4'
    secret.parent.mkdir()
    secret.write_bytes(FILM)
    monkeypatch.setattr(delivery.Path, 'home', classmethod(lambda _cls: tmp_path))
    rc, (refusal,) = send(capsys, secret)
    assert rc == 2 and refusal['error_code'] == 'secret_path_refused' and not daemon.calls


def test_an_empty_film_is_refused(daemon, tmp_path, capsys):
    path = tmp_path / 'clip.mp4'
    path.touch()
    assert send(capsys, path) == (2, [{'type': 'send_file.error', 'error_code': 'empty_file'}])
    assert not daemon.calls
