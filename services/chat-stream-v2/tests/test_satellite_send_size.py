"""One push never grows past the socket's limit, no chat waits forever, and nothing that fits is dropped."""
import asyncio
import json
import logging
import os
import pathlib
import tempfile

import pytest

import satellite
from test_satellite_oversized_record import _line, _uuids
from test_satellite_recovery import NATIVE
from test_satellite_source_ack import producer

LIMIT, EVENTS = 120_000, 20_000


@pytest.fixture
def sat(tmp_path, monkeypatch):
    monkeypatch.setattr(satellite, 'WS_MAX_SIZE', LIMIT)
    monkeypatch.setattr(satellite, 'PUSH_EVENT_BYTES', EVENTS, raising=False)
    sat = producer(tmp_path)
    sat.config.history_bytes = -1
    sat._load_chat_checkpoint()
    return sat


def _seat(root, name, *lines, age=0):
    path = root / f'{name}.jsonl'
    path.write_bytes(b''.join(lines))
    os.utime(path, (2_000_000_000 - age,) * 2)
    return name, path


def _many(name, count, pad=1500):
    return [_line(f'{name}{index:03d}', pad=pad) for index in range(count)]


class Wire:
    """The daemon's side of the socket: it closes on a frame over the limit, and answers every other one."""

    def __init__(self):
        self.sizes = []

    async def send(self, raw):
        self.sizes.append(len(raw))
        assert len(raw) <= LIMIT, 'the daemon closes the connection'
        self.answer = json.dumps({'type': 'event.push.ok', 'usage_recorded': 0, 'request_id': json.loads(raw)['request_id']})

    async def recv(self):
        return self.answer


def _drive(sat, seats, passes=80):
    """Collect, push and acknowledge as a session does, until nothing is left. Returns the ids of each push."""
    panes = {name: satellite._DiscoveredPane(session_name=name, provider='claude', transcript_path=str(path), pane_pid=7001)
             for name, path in seats}
    wire, sent = Wire(), []

    async def run():
        for _ in range(passes):
            events, high_water, _ = sat._collect(discovered=panes)
            if not events and not high_water:
                return
            ack = await sat._push(wire, events, high_water)
            if ack is not None:
                sat._apply_ack(ack, high_water)
                sent.append(_uuids(events))
        raise AssertionError('the pushes never end')
    asyncio.run(run())
    return sent, wire.sizes


def _event_size(root, line):
    """The encoded size of the one event of a line."""
    root = pathlib.Path(tempfile.mkdtemp(dir=root))
    sat = producer(root)
    sat.config.history_bytes = -1
    sat._load_chat_checkpoint()
    name, path = _seat(root, 'measured', line)
    events, _, _ = sat._collect(discovered={name: satellite._DiscoveredPane(name, 'claude', str(path), pane_pid=7001)})
    return len(json.dumps(events[0])) + 2


def _flat(sent):
    return [uuid for push in sent for uuid in push]


def test_a_long_backlog_goes_in_bounded_pushes_in_order_and_once(tmp_path, sat):
    sent, sizes = _drive(sat, [_seat(tmp_path, 'seat', *_many('r', 60))])
    assert _flat(sent) == [f'r{index:03d}' for index in range(60)]
    assert len(sent) > 5 and max(sizes) <= EVENTS + 2_000


def test_a_push_over_the_limit_is_not_sent_and_the_next_ones_are_smaller(tmp_path, sat, monkeypatch, caplog):
    """The rest of the frame leaves less room than expected: the pushes shrink until they fit."""
    monkeypatch.setattr(satellite, 'PUSH_EVENT_BYTES', 4 * LIMIT)
    sat._push_bytes = 4 * LIMIT
    sent, sizes = _drive(sat, [_seat(tmp_path, 'a', *_many('a', 60)), _seat(tmp_path, 'b', *_many('b', 60), age=9)])
    assert sorted(_flat(sent)) == sorted(f'{name}{index:03d}' for name in 'ab' for index in range(60))
    assert max(sizes) <= LIMIT
    messages = [r.getMessage() for r in caplog.records if 'push not sent' in r.getMessage()]
    assert messages and all("'events'" in text and 'xxxx' not in text for text in messages)


def test_a_record_that_fits_only_alone_is_sent_alone(tmp_path, sat):
    large = _line('large', pad=LIMIT // 3 - 1_000)
    sent, sizes = _drive(sat, [_seat(tmp_path, 'busy', *_many('b', 12)), _seat(tmp_path, 'seat', _line('r0'), large, _line('r2'), age=9)])
    assert ['large'] in sent and max(sizes) > LIMIT - 10_000
    assert [uuid for uuid in _flat(sent) if uuid[0] != 'b'] == ['r0', 'large', 'r2']


def test_usage_of_a_push_that_was_not_sent_does_not_cost_a_large_record(tmp_path, sat):
    """Many records without an event still add usage to the frame: both together are too much, each alone fits."""
    sat._push_bytes = 4 * LIMIT
    usage = [(json.dumps({'type': 'assistant', 'uuid': f'u{index}', 'sessionId': NATIVE, 'timestamp': '2026-10-27T01:00:00Z',
                          'requestId': f'q{index}', 'message': {'id': f'm{index}', 'role': 'assistant', 'model': 'fixture', 'content': [],
                                                               'usage': dict.fromkeys(('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens'), 1)}}) + '\n').encode()
             for index in range(400)]
    sat._usage_fences = {f'{sat.config.host}:{name}': {
        'stream_id': f'{sat.config.host}:{name}', 'provider': 'claude', 'session_generation': name * 8, 'source_pane_pid': '7001'}
        for name in ('usage', 'seat')}
    large = _line('large', pad=LIMIT // 3 - 1_000)
    sent, _ = _drive(sat, [_seat(tmp_path, 'usage', *usage, age=9), _seat(tmp_path, 'seat', large)])
    assert _flat(sent) == ['large']


def _edge(root, name):
    """A line whose event fits the limit by itself, but not with the frame around it."""
    around = _event_size(root, _line(name, pad=300)) - 900
    line = _line(name, pad=(LIMIT - around - 100) // 3)
    assert LIMIT - 200 < _event_size(root, line) <= LIMIT
    return line


def _bind(sat, name, path):
    """A chat whose source is saved already."""
    tail = sat._tails[name] = satellite._StreamTail(session_name=name, path=str(path), provider='claude', provider_session_id=NATIVE,
                                                    primed=True, source_pane_pid='7001')
    sat._capture_chat_source(tail)
    tail.binding = {'checkpoint_id': 'c' * 32, 'generation': 'g', 'file_digest': sat._source_file_identity_digest(str(path))}


def test_a_record_no_push_can_carry_is_skipped_with_its_own_range(tmp_path, sat, caplog):
    r0, noise, r2 = _line('r0'), b'not json\n\n', _line('r2')
    edge = _edge(tmp_path, 'big')
    for name, big in (('huge', _line('big', pad=LIMIT)), ('edge', edge)):
        caplog.clear()
        seat = _seat(tmp_path, name, r0, noise, big, r2)
        sent, _ = _drive(sat, [seat, _seat(tmp_path, f'{name}-other', _line(f'{name}-o'), age=9)])
        assert sorted(_flat(sent)) == [f'{name}-o', 'r0', 'r2']
        [dropped] = [r.getMessage() for r in caplog.records if 'satellite_line_dropped' in r.getMessage()]
        begin = len(r0 + noise)
        assert f'offset={begin} end={begin + len(big)}' in dropped and 'reason=over_send_cap' in dropped
        assert 'xxxx' not in dropped


@pytest.mark.parametrize('saved', [False, True])
def test_several_such_records_in_a_row_are_all_skipped(tmp_path, sat, caplog, saved):
    """Also in a new chat, which goes before a chat whose source is saved."""
    edges = [_edge(tmp_path, f'edge{index}') for index in range(3)]
    other = _seat(tmp_path, 'other', *_many('o', 5))
    if saved:
        _bind(sat, *other)
    sent, _ = _drive(sat, [_seat(tmp_path, 'seat', _line('r0'), *edges, _line('r4'), age=9), other])
    assert sorted(_flat(sent)) == ['o000', 'o001', 'o002', 'o003', 'o004', 'r0', 'r4']
    assert sum('satellite_line_dropped' in r.getMessage() for r in caplog.records) >= 3


@pytest.mark.parametrize('count', [500, 8])
def test_every_waiting_chat_gets_its_turn(tmp_path, sat, count):
    """Three chats that each fill a push, and a quiet one behind them, whether bytes or the count run out."""
    sat.config.max_events_per_pass = count
    seats = [_seat(tmp_path, name, *_many(name, 40, pad=1500 if count == 500 else 0), age=index)
             for index, name in enumerate('abc')]
    sent, _ = _drive(sat, [*seats, _seat(tmp_path, 'quiet', _line('q'), age=9)])
    first = {name: next(index for index, push in enumerate(sent) if any(uuid.startswith(name) for uuid in push)) for name in 'abcq'}
    assert max(first.values()) <= 4
    for name in 'abc':
        assert [uuid for uuid in _flat(sent) if uuid[0] == name] == [f'{name}{index:03d}' for index in range(40)]


def test_a_new_chat_goes_before_the_busy_ones(tmp_path, sat):
    """Until its first push is answered nothing remembers where it is, so it must not close unread."""
    busy = _seat(tmp_path, 'busy', *_many('b', 60))
    _bind(sat, *busy)
    panes = {name: satellite._DiscoveredPane(session_name=name, provider='claude', transcript_path=str(path), pane_pid=7001)
             for name, path in (busy, _seat(tmp_path, 'new', _line('n'), age=9))}
    events, _, _ = sat._collect(discovered=panes)
    assert _uuids(events)[0] == 'n'


def test_a_record_with_more_events_than_the_count_allows_is_not_stuck(tmp_path, sat):
    sat.config.max_events_per_pass = 1
    two = (json.dumps({'type': 'assistant', 'uuid': 'two', 'sessionId': NATIVE, 'timestamp': '2026-10-27T01:00:00Z', 'message': {
        'id': 'm', 'role': 'assistant', 'content': [{'type': 'text', 'text': 'one'}, {'type': 'text', 'text': 'two'}]}}) + '\n').encode()
    sent, _ = _drive(sat, [_seat(tmp_path, 'seat', _line('r0'), two, _line('r2'))])
    assert sent == [['r0'], ['two', 'two'], ['r2']]


def test_the_real_limit_leaves_room_in_the_frame():
    assert satellite.PUSH_EVENT_BYTES <= satellite.WS_MAX_SIZE // 2
