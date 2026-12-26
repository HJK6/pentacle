"""A closed seat is sent again from the place the daemon has proven, and an unchanged file is not hashed again."""
import asyncio
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3

import pytest

import satellite
import store as store_module
from store import Store
from test_satellite_recovery import HOST, NATIVE, _Wire, _append, _record, _sink
from test_satellite_send_size import Wire
from test_satellite_source_ack import producer
from test_satellite_unproven_entry import _Rig

FIXTURES = Path(__file__).parent / 'fixtures'


def old_service():
    """The daemon's side before it kept a proven place."""
    spec = importlib.util.spec_from_file_location('chat_recovery_5bc27a19', FIXTURES / 'chat_recovery_5bc27a19.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def old_satellite():
    """The satellite with the resend of the version before."""
    names = dict(vars(satellite))
    exec((FIXTURES / 'satellite_resend_5bc27a19.py').read_text(), names)
    return type('OldSatellite', (satellite.Satellite,), {
        name: names[name] for name in ('_capture_chat_source', '_collect_chat_recovery', '_apply_ack')})


class _Seats(_Rig):
    """Seats whose last completed range ended right after their first line, as after a satellite restart long ago."""

    def __init__(self, root, limit=500):
        super().__init__(root)
        self.limit, self.lines = limit, {}

    async def start(self, *args):
        sat = await super().start(*args)
        sat.config.max_events_per_pass = self.limit
        return sat

    def write(self, name, label=None, pad=0):
        label = label or f'{name}-{len(self.lines.setdefault(name, []))}'
        self.lines.setdefault(name, []).append(label)
        record = _record(label, 'claude')
        record['message']['content'] = f'{label} {"x" * pad}'.strip()
        _append(self.root / f'{name}.jsonl', record)
        return label

    async def open(self, *names):
        for index, name in enumerate(names):
            self.write(name)
            await self.seat(name, pid=7001 + index)
        await self.start()
        await self.turn()
        await self.start()
        for _ in range(2):  # an empty range, then live again
            await self.turn()
        assert sorted(self.sat._tails) == sorted(names) and not self.sat._recovering

    async def more(self, name, count):
        for _ in range(count):
            self.write(name)
            await self.turn()

    def sending(self):
        return [tail for tail in self.sat._recovering.values() if tail.recovery_range is not None]

    async def drain(self, most=30):
        """Passes until nothing is being sent again."""
        for number in range(1, most + 1):
            await self.turn()
            if not self.sending():
                return number
        raise AssertionError('the resend never ends')

    def sent_again(self):
        return [event['text'].split()[0] for frame in self.wire.frames for event in frame['events'] if 'recovery_id' in event]

    async def labels(self, name):
        return [text.split()[0] for text in await self.texts(name)]

    async def assert_complete(self, *names):
        for name in names:
            assert sorted(await self.labels(name)) == sorted(self.lines[name])

    async def assert_clean(self):
        await self.turn()  # a push counts what was pending before its own answer
        await super().assert_clean()

    async def sql(self, statement, *args):
        def run(conn):
            with conn:
                return [tuple(row) for row in conn.execute(statement, args)]
        return await self.store.submit(run)

    async def columns(self):
        return [row[1] for row in await self.sql('PRAGMA table_info(v2_chat_checkpoints)')]

    async def proof(self, name='seat'):
        [(proven, acknowledged)] = await self.sql(
            'SELECT proven_offset, ack_offset FROM v2_chat_checkpoints WHERE session_name=?', name)
        return proven, acknowledged

    async def forget_proof(self):
        """A row as the version before left it."""
        if 'proven_offset' in await self.columns():
            await self.sql('UPDATE v2_chat_checkpoints SET proven_offset=NULL')

    def restart_service(self):
        self.store.stop()
        self.store = Store(str(self.root / 'sessions.db'))
        self.store.start()
        self.sink = _sink(self.store, self.casts)
        self.wire.sink = self.sink


class _Losing(_Wire):
    """Loses the events of a push and claims that the source begins where they end."""

    async def send(self, raw):
        frame = json.loads(raw)
        frame['events'] = []
        for source in frame['chat_sources']:
            source['start_offset'] = source['next_offset']
        await super().send(json.dumps(frame))


async def _lose_a_line(rig):
    label, wire = rig.write('seat'), rig.wire
    rig.wire = _Losing(rig.sink)
    await rig.turn()
    assert rig.wire.reply['chat_bindings'][0]['status'] == 'bound'
    rig.wire = wire
    assert label not in await rig.labels('seat')
    return label


def _size(rig, name='seat'):
    return (rig.root / f'{name}.jsonl').stat().st_size


# -- the proven place -----------------------------------------------------------


def test_a_closed_seat_ends_its_resend_in_one_pass(tmp_path):
    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            await rig.open('seat')
            await rig.more('seat', 9)
            await rig.close('seat')
            assert await rig.drain() == 1
            assert len(rig.sent_again()) == 2 and rig.wire.reply['inserted'] == 0
            [tail] = rig.sat._recovering.values()
            assert tail.offset == tail.recovery_parent['end'] == _size(rig)
            await rig.assert_complete('seat')
            await rig.turn()
            assert not rig.wire.frames[-1]['chat_recovery']  # nothing left to say
            await rig.assert_clean()
    asyncio.run(run())


def test_the_first_batch_is_stored_before_the_place_is_taken_over(tmp_path):
    """Whatever the proof says: records that came along are stored, once."""
    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            await rig.open('seat')
            for _ in range(3):
                rig.write('seat')
            await rig.close('seat')
            await rig.sql('UPDATE v2_chat_checkpoints SET proven_offset=?', _size(rig))
            assert await rig.drain() == 1
            assert await rig.labels('seat') == ['seat-0', 'seat-1', 'seat-2']
            again = await rig.sink.handle_push(rig.wire.frames[-1])
            assert again['inserted'] == 0 and again['chat_recovery'][0]['status'] == 'drained'
            assert await rig.labels('seat') == ['seat-0', 'seat-1', 'seat-2']
    asyncio.run(run())


@pytest.mark.parametrize('through_old_service', [False, True])
def test_a_gap_before_the_live_place_does_not_move_the_proof(tmp_path, monkeypatch, through_old_service):
    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            await rig.open('seat')
            await rig.more('seat', 2)
            place = _size(rig)
            assert await rig.proof() == (place, place)
            if through_old_service:  # back to the version before, and forward again
                with monkeypatch.context() as patch:
                    patch.setattr(store_module, 'chat_recovery', old_service())
                    rig.restart_service()
                    await rig.more('seat', 1)
                    await _lose_a_line(rig)
                    await rig.more('seat', 1)
                rig.restart_service()
            else:
                await _lose_a_line(rig)
            await rig.more('seat', 3)
            assert await rig.proof() == (place, _size(rig))
            await rig.close('seat')
            assert await rig.drain() > 1
            await rig.assert_complete('seat')
            assert await rig.proof() == (_size(rig), _size(rig))
    asyncio.run(run())


OTHER = '33333333-3333-4333-8333-333333333333'


async def _use(rig, native, *labels):
    """The seat's process works in this session's own file, and writes there."""
    name = {NATIVE: 'seat', OTHER: 'other'}[native]
    for label in labels:
        rig.lines['seat'].append(label)
        _append(rig.root / f'{name}.jsonl', {**_record(label, 'claude'), 'sessionId': native})
    rig.panes['seat'] = satellite._DiscoveredPane('seat', 'claude', str(rig.root / f'{name}.jsonl'), pane_pid=7001)
    await rig.turn()


async def _open_with_recorded_session(rig):
    """A seat whose row names its first session, as its first usage report leaves it."""
    await rig.open('seat')
    await rig.store.update_session(HOST, 'seat', observer_binding={'transcript': {'native_session_id': NATIVE}})


def test_text_of_a_session_the_seat_had_left_is_not_proven(tmp_path):
    """The daemon does not store such a record from a live push. The report is bound, but only the resend brings the text."""
    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            await _open_with_recorded_session(rig)
            await rig.more('seat', 2)
            await _use(rig, OTHER, 'b-1')
            for _ in range(3):  # the first session's file is sent to its end
                await rig.turn()
            await _use(rig, NATIVE)
            back = [f'back-{number}' for number in range(5)]
            for label in back:
                await _use(rig, NATIVE, label)
                assert rig.wire.reply['chat_bindings'][0]['status'] == 'bound'
            assert not set(back) & set(await rig.labels('seat'))
            await rig.close('seat')
            await rig.drain()
            await rig.assert_complete('seat')
            await rig.turn()
            await rig.assert_complete('seat')
    asyncio.run(run())


def test_a_change_of_the_session_sends_the_last_text_and_little_else(tmp_path):
    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            await _open_with_recorded_session(rig)
            await rig.more('seat', 6)
            rig.write('seat', 'a-last')  # not read before the process went on in the other file
            await _use(rig, OTHER, 'b-1')
            for number in range(2, 6):
                await _use(rig, OTHER, f'b-{number}')
            await rig.assert_complete('seat')
            await rig.close('seat')
            for _ in range(3):
                await rig.turn()
            assert not rig.sending()
            await rig.assert_complete('seat')
            assert len(rig.sent_again()) == 3 and rig.sent_again()[-1] == 'a-last'
    asyncio.run(run())


def test_an_old_row_is_sent_in_full_once_and_then_has_a_proof(tmp_path, monkeypatch):
    before = old_service()
    with closing(sqlite3.connect(tmp_path / 'sessions.db')) as conn:
        conn.execute(before.DDL)  # the table as the version before made it

    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            with monkeypatch.context() as patch:
                patch.setattr(store_module, 'chat_recovery', before)
                await rig.open('seat')
                await rig.more('seat', 4)
            rig.restart_service()
            await rig.more('seat', 3)
            assert await rig.proof() == (None, _size(rig))
            await rig.close('seat')
            assert await rig.drain() > 1
            assert rig.sent_again() == rig.lines['seat'][1:]
            await rig.assert_complete('seat')
            assert await rig.proof() == (_size(rig), _size(rig))
            rig.write('seat')  # written by the seat before it closed, seen late
            await rig.drain()
            await rig.assert_complete('seat')
            assert rig.sent_again() == rig.lines['seat'][1:]
    asyncio.run(run())


@pytest.mark.parametrize('old_row', [False, True])
@pytest.mark.parametrize('restart', ['satellite', 'service', 'lost_answer'])
def test_a_restart_in_the_middle_of_a_resend(tmp_path, restart, old_row):
    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            await rig.open('seat')
            await rig.more('seat', 7)
            if old_row:
                await rig.forget_proof()
            await rig.close('seat')
            if restart == 'lost_answer':
                events, high_water, _ = rig.sat._collect(rig.panes)
                assert len(events) == 2
                assert (await rig.sat._push(rig.wire, events, high_water))['type'] == 'event.push.ok'
            else:
                await rig.turn()
            if restart == 'service':
                rig.restart_service()
            else:
                await rig.start()
            await rig.drain()
            await rig.assert_complete('seat')
            await rig.assert_clean()
    asyncio.run(run())


@pytest.mark.parametrize('old_side', ['satellite', 'service'])
def test_either_side_works_with_the_version_before_on_the_other(tmp_path, monkeypatch, old_side):
    if old_side == 'satellite':
        monkeypatch.setattr(satellite, 'Satellite', old_satellite())
    else:
        monkeypatch.setattr(store_module, 'chat_recovery', old_service())

    async def run():
        async with _Seats(tmp_path, limit=2) as rig:
            await rig.open('seat')
            await rig.more('seat', 7)
            await rig.close('seat')
            passes = await rig.drain()
            assert passes == 1 if old_side == 'satellite' else passes > 1
            await rig.assert_complete('seat')
            await rig.assert_clean()
    asyncio.run(run())


def test_a_chat_moves_only_to_the_place_it_read_itself(tmp_path):
    """Two chats on one file: what one has read must not count as sent for the other."""
    async def run():
        sat = producer(tmp_path)
        sat.config.max_events_per_pass, sat.config.history_bytes = 2, -1
        path = tmp_path / 'shared.jsonl'
        labels = [f'line-{number}' for number in range(5)]
        for label in labels:
            _append(path, _record(label, 'claude'))
        panes = {name: satellite._DiscoveredPane(name, 'claude', str(path), pane_pid=7001 + index)
                 for index, name in enumerate('ab')}
        wire, sent = Wire(), {f'{HOST}:a': [], f'{HOST}:b': []}
        for _ in range(8):
            events, high_water, _ = sat._collect(panes)
            sat._apply_ack(await sat._push(wire, events, high_water), high_water)
            for event in events:
                sent[event['stream_id']].append(event['text'])
        assert sent == {f'{HOST}:a': labels, f'{HOST}:b': labels}
    asyncio.run(run())


# -- the hash of an unchanged file ------------------------------------------------


def _count_hashes(rig):
    """The lengths that are hashed from now on."""
    lengths, real = [], satellite.Satellite._prefix_digest

    def counting(path, length):
        lengths.append(length)
        return real(path, length)
    rig.sat._prefix_digest = counting
    return lengths


@pytest.mark.parametrize('just_written', [False, True])
def test_an_unchanged_file_is_not_hashed_again(tmp_path, monkeypatch, just_written):
    monkeypatch.setattr(satellite, 'FILE_SETTLED_NS', 10 ** 15 if just_written else 0, raising=False)

    async def run():
        async with _Seats(tmp_path) as rig:
            await rig.open('seat', 'closed')
            await rig.more('closed', 2)
            await rig.close('closed')
            await rig.drain()
            await rig.turn()
            lengths = _count_hashes(rig)
            await rig.turn()
            # A second change may still fall into the same timestamp of a file that was just written.
            assert bool(lengths) == just_written
            rig.write('seat')
            await rig.turn()
            assert _size(rig) in lengths
            await rig.assert_complete('seat', 'closed')
    asyncio.run(run())


def test_a_new_range_is_hashed_in_full_although_the_file_looks_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(satellite, 'FILE_SETTLED_NS', 0, raising=False)

    async def run():
        async with _Seats(tmp_path) as rig:
            await rig.open('seat', 'other')
            for name in ('seat', 'other'):
                await rig.more(name, 3)
            await rig.turn()
            parent, size = rig.sat._tails['seat'].recovery_parent['end'], _size(rig)
            lengths = _count_hashes(rig)
            await rig.close('seat')
            await rig.drain()
            assert lengths.count(size) >= 2 and parent in lengths  # what was read, the new range, the last one
            # Other text, and none of the five values tells it: only the full hash finds out.
            rig.sat._prefix_digest = lambda path, length: '0' * 64
            await rig.close('other')
            await rig.turn()
            assert rig.wire.frames[-1]['chat_recovery_gaps'] == [
                {'stream_id': f'{HOST}:other', 'reason': 'source_truncated_or_changed'}]
            assert not rig.wire.frames[-1]['chat_recovery']
    asyncio.run(run())


@pytest.mark.parametrize('closes', [False, True])
@pytest.mark.parametrize('settled', [False, True])
def test_a_file_rewritten_in_place_after_the_answer_is_never_skipped(tmp_path, monkeypatch, settled, closes):
    """The same inode, size and modification time: only the time of the change tells it."""
    if settled:
        monkeypatch.setattr(satellite, 'FILE_SETTLED_NS', 0, raising=False)

    async def run():
        async with _Seats(tmp_path) as rig:
            await rig.open('seat')
            await rig.more('seat', 3)
            for _ in range(2):
                await rig.turn()
            path = rig.root / 'seat.jsonl'
            before = path.stat()
            await asyncio.sleep(.05)  # later than the resolution of the file's times
            with path.open('r+b') as f:
                data = f.read().replace(b'seat-2', b'SEAT-2')
                f.seek(0)
                f.write(data)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = path.stat()
            assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
            if closes:
                await rig.close('seat')
            for _ in range(2):
                await rig.turn()
                assert rig.wire.frames[-1]['chat_recovery_gaps'] == [
                    {'stream_id': f'{HOST}:seat', 'reason': 'source_truncated_or_changed'}]
                assert not rig.wire.frames[-1]['chat_recovery'] and not rig.wire.frames[-1]['events']
    asyncio.run(run())


def test_text_that_comes_after_the_hash_waits_for_the_next_pass(tmp_path):
    """Otherwise it would be acknowledged, and a later change of it would not be seen."""
    async def run():
        async with _Seats(tmp_path) as rig:
            await rig.open('seat')
            real = rig.sat._capture_chat_source

            def capture(tail):
                real(tail)
                rig.write('seat', 'late')
            rig.write('seat', 'early')
            rig.sat._capture_chat_source = capture
            await rig.turn()
            rig.sat._capture_chat_source = real
            assert [event['text'] for event in rig.wire.frames[-1]['events']] == ['early']
            tail = rig.sat._tails['seat']
            assert tail.offset == tail.observed_size < _size(rig)
            await rig.turn()
            assert await rig.labels('seat') == ['seat-0', 'early', 'late']
    asyncio.run(run())


# -- other chats meanwhile ----------------------------------------------------------


@pytest.mark.parametrize('service', ['today', 'before'])
def test_three_closing_seats_hold_up_no_chat(tmp_path, monkeypatch, service):
    """Each live chat and a new one write 10 KB, more than the rest of a push that a resend has filled.
    With the service of the version before, the hash alone does not help them."""
    monkeypatch.setattr(satellite, 'PUSH_EVENT_BYTES', 200_000)
    if service == 'before':
        monkeypatch.setattr(store_module, 'chat_recovery', old_service())

    async def run():
        async with _Seats(tmp_path) as rig:
            long, live = ['long-a', 'long-b', 'long-c'], ['live-a', 'live-b', 'live-c']
            await rig.open(*long, *live)
            for name in long:
                for _ in range(60):
                    rig.write(name, pad=2_600)
            while any(rig.sat._tails[name].offset < _size(rig, name) for name in long):
                await rig.turn()
            for name in long:
                await rig.close(name)
            for name in [*live, 'new']:
                rig.write(name, pad=10_000)
            await rig.seat('new', pid=7100)
            await rig.fences()
            arrived = {}
            for number in range(1, 31):
                await rig.turn()
                for name in [*live, 'new']:
                    if name not in arrived and await rig.labels(name) == rig.lines[name]:
                        arrived[name] = number
                if len(arrived) == 4 and not rig.sending():
                    break
            assert len(arrived) == 4
            assert (max(arrived.values()) <= 4) == (service == 'today'), arrived
            await rig.assert_complete(*long, *live, 'new')
            await rig.assert_clean()
    asyncio.run(run())


# -- where the time of a pass goes ----------------------------------------------------


@pytest.mark.parametrize('slow', [True, False])
def test_a_slow_pass_logs_the_time_of_its_parts(tmp_path, monkeypatch, caplog, slow):
    monkeypatch.setenv('HOME', str(tmp_path))
    if slow:
        monkeypatch.setattr(satellite, 'SLOW_PASS_S', 0, raising=False)

    class OnePass(_Wire):
        async def recv(self):
            if len(self.frames) > 1:
                raise ConnectionError('the test is over')
            return await super().recv()

    async def run():
        async with _Seats(tmp_path) as rig:
            rig.write('secret-name', 'secret-text')
            await rig.seat('secret-name')
            sat = await rig.start()
            sat.config.interval_s = 0

            async def no_stats(ws):
                return None
            monkeypatch.setattr(sat, '_send_host_stats', no_stats)
            monkeypatch.setattr(sat, '_discover', lambda: rig.panes)
            with caplog.at_level('INFO'), pytest.raises(ConnectionError):
                await sat._session(OnePass(rig.sink))
            assert await rig.labels('secret-name') == ['secret-text']
        lines = [record.getMessage() for record in caplog.records if 'slow pass' in record.getMessage()]
        assert len(lines) == (1 if slow else 0)
        for line in lines:
            for part in ('stats=', 'find=', 'hash=', 'read=', 'save=', 'send=', 'answer=', 'rest=',
                         'seats=1', 'hashed_files=', 'hashed_bytes=', 'events=1', 'sent_bytes='):
                assert part in line
            assert 'secret' not in line and str(tmp_path) not in line
    asyncio.run(run())
