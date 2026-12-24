"""A restart before a seat's first proof must not leave a gap that blocks every later release."""
import asyncio
import copy
import hashlib
import json
import os

import pytest

import satellite
from store import Store
from test_satellite_recovery import HOST, NATIVE, OLD, TARGET, _Wire, _append, _record, _sink
from test_satellite_source_ack import assert_7dd_load, producer

MARK = 'original_identity_unproven'
PROVIDERS = pytest.mark.parametrize('provider', ['codex', 'claude'])
SAVED_MARK = pytest.mark.parametrize('mark', ['', MARK])


class _Rig:
    """The real loader, the real daemon sink and one satellite incarnation at a time."""

    def __init__(self, root, provider='claude', pin=TARGET):
        self.root, self.provider, self.pin = root, provider, pin
        self.panes, self.casts = {}, []

    async def __aenter__(self):
        self.store = Store(str(self.root / 'sessions.db'))
        self.store.start()
        await self.store.put('event_push.target_sha', self.pin)
        self.sink = _sink(self.store, self.casts)
        self.wire = _Wire(self.sink)
        return self

    async def __aexit__(self, *exc):
        self.store.stop()

    async def seat(self, name, *texts, pid=7001, path=None):
        path = path or self.root / f'{name}.jsonl'
        if self.provider == 'codex':
            _append(path, {'type': 'session_meta', 'payload': {'id': NATIVE}})
        for text in texts:
            _append(path, _record(text, self.provider))
        self.panes[name] = satellite._DiscoveredPane(name, self.provider, str(path), pane_pid=pid)
        await self.store.open_session(HOST, name, provider=self.provider, pane_pid=str(pid))
        return path

    async def close(self, name):
        row = await self.store.fetch_session(HOST, name)
        await self.store.mark_closed(HOST, name, closed_at='2026-10-27T02:00:00Z', pane_status='pane_dead',
                                     expected_generation=row['session_generation'])
        self.panes.pop(name)

    async def start(self, sha=TARGET):
        self.sat = producer(self.root)
        self.sat.sha = sha
        await self.fences()
        return self.sat

    async def fences(self):
        self.sat._usage_fences = {row['stream_id']: row for row in await self.sink._usage_fences(HOST)}

    async def turn(self, panes=None):
        events, hw, _ = self.sat._collect(self.panes if panes is None else panes)
        ack = await self.sat._push(self.wire, events, hw)
        return self.sat._apply_ack(ack, hw)

    def saved(self):
        return json.loads((self.root / 'chat.json').read_text())['sources']

    def rewrite(self, sources):
        (self.root / 'chat.json').write_text(json.dumps({'version': 1, 'host': HOST, 'sources': sources}))

    def mark(self, mark):
        self.rewrite([{**item, 'recovery_gap': item['recovery_gap'] or ('' if item['binding'] else mark)}
                      for item in self.saved()])

    async def texts(self, name):
        rows = await self.store.fetch_session_event_tail(f'{HOST}:{name}', limit=500)
        return [row['text'] for row in rows]

    async def assert_clean(self):
        frame = self.wire.frames[-1]
        assert (frame['chat_recovery_gaps'], frame['chat_recovery_pending']) == ([], 0)
        runtime = json.loads(await self.store.get(f'event_push.runtime.{HOST}'))
        assert (runtime['recovery_gaps'], runtime['recovery_pending']) == ([], 0)
        assert all(item['binding'] and not item['recovery_gap'] for item in self.saved())


@SAVED_MARK
@PROVIDERS
def test_restart_before_the_first_proof_resumes_at_the_saved_position(tmp_path, provider, mark):
    async def run():
        async with _Rig(tmp_path, provider) as rig:
            path = await rig.seat('seat', 'initial')
            (await rig.start())._collect(rig.panes)  # saved; the process ends before its push
            assert [item['binding'] for item in rig.saved()] == [{}]
            assert_7dd_load(tmp_path / 'chat.json')
            rig.mark(mark)
            # More than the first-bind horizon arrives while no satellite runs.
            _append(path, _record('early', provider))
            _append(path, {'type': 'padding', 'padding': 'x' * (satellite.DEFAULT_HISTORY_BYTES + 200)})
            _append(path, _record('late', provider))
            await rig.start()
            await rig.turn()
            await rig.assert_clean()
            assert await rig.texts('seat') == ['initial', 'early', 'late']
            _append(path, _record('after', provider))
            await rig.turn()
            await rig.start()  # the entry now carries the daemon's proof
            for _ in range(2):
                await rig.turn()
                await rig.assert_clean()
            assert await rig.texts('seat') == ['initial', 'early', 'late', 'after']
            assert [cast['event']['text'] for cast in rig.casts] == ['initial', 'early', 'late', 'after']
            assert len(rig.saved()) == 1
    asyncio.run(run())


@PROVIDERS
def test_self_update_in_the_pass_that_found_the_seat(tmp_path, monkeypatch, provider):
    async def run():
        async with _Rig(tmp_path, provider, pin=OLD) as rig:
            old_path = await rig.seat('older', 'older-one')
            await rig.start(OLD)
            await rig.turn()
            await rig.store.put('event_push.target_sha', TARGET)
            await rig.seat('seat', 'initial', pid=7002)
            await rig.fences()
            _append(old_path, _record('older-two', provider))
            target = await rig.turn()
            assert target == TARGET and rig.wire.reply['error'] == 'satellite_version_mismatch'
            sat, restarts = rig.sat, []
            sat.config.no_autoupdate = False
            sat._last_update_attempt = float('-inf')
            monkeypatch.setattr(sat, '_update_environment', lambda: tmp_path)
            monkeypatch.setattr(sat, '_read_sha', lambda: TARGET)
            monkeypatch.setattr(sat, '_preflight_candidate', lambda root: None)
            monkeypatch.setattr(sat, '_exec_restart', lambda: restarts.append(True))
            monkeypatch.setattr(satellite, '_git', lambda *a, **k: satellite.subprocess.CompletedProcess(a, 0, '', ''))
            sat._maybe_update(target)
            assert restarts == [True]
            assert sorted(bool(item['binding']) for item in rig.saved()) == [False, True]
            await rig.start(TARGET)
            for _ in range(2):  # the older seat drains its range, then returns to live
                await rig.turn()
            await rig.assert_clean()
            assert await rig.texts('seat') == ['initial']
            assert await rig.texts('older') == ['older-one', 'older-two']
    asyncio.run(run())


async def _with_leftovers(rig, names, copies=1):
    """The file the previous version leaves: marked first entries beside their bound successors."""
    for index, name in enumerate(names):
        await rig.seat(name, f'{name}-one', pid=7001 + index)
    (await rig.start())._collect(rig.panes)
    leftovers = [{**item, 'recovery_gap': MARK} for item in rig.saved() for _ in range(copies)]
    (rig.root / 'chat.json').unlink()
    await rig.start()
    await rig.turn()
    for name in names:
        _append(rig.root / f'{name}.jsonl', _record(f'{name}-two', rig.provider))
    await rig.turn()
    rig.rewrite([*leftovers, *rig.saved()])
    assert_7dd_load(rig.root / 'chat.json')


@pytest.mark.parametrize('copies', [1, 2])
@PROVIDERS
def test_leftovers_beside_bound_entries_are_dropped(tmp_path, caplog, provider, copies):
    async def run():
        async with _Rig(tmp_path, provider) as rig:
            await _with_leftovers(rig, ['first', 'second'], copies)
            # An entry saved before its first identified record names no native session yet.
            rig.rewrite([{**item, 'provider_session_id': ''} if item['session_name'] == 'first' and not item['binding']
                         else item for item in rig.saved()])
            await rig.start()
            loaded = len(rig.sat._recovering)
            with caplog.at_level('INFO'):
                await rig.turn()
            await rig.assert_clean()
            assert sum('says no more than its bound entry' in r.message for r in caplog.records) == 2 * copies
            assert loaded == 2 * copies + 2  # equal names never hide an entry
            assert sorted(item['session_name'] for item in rig.saved()) == ['first', 'second']
            await rig.turn()
            await rig.assert_clean()
            for name in ('first', 'second'):
                assert await rig.texts(name) == [f'{name}-one', f'{name}-two']
    asyncio.run(run())


def test_leftover_of_a_closed_seat_stays_a_gap_beside_its_bound_entry(tmp_path):
    async def run():
        async with _Rig(tmp_path) as rig:
            await _with_leftovers(rig, ['first', 'second'])
            await rig.close('second')
            await rig.start()
            for _ in range(2):
                await rig.turn()
            assert rig.wire.frames[-1]['chat_recovery_gaps'] == [{'stream_id': f'{HOST}:second', 'reason': MARK}]
            assert await rig.texts('second') == ['second-one', 'second-two']
    asyncio.run(run())


@pytest.mark.parametrize('entry,field,value', [
    ('leftover', 'path', 'other.jsonl'), ('leftover', 'source_pane_pid', '7999'),
    ('leftover', 'observed_digest', 'f' * 64), ('leftover', 'provider', 'codex'),
    ('leftover', 'provider_session_id', '33333333-3333-4333-8333-333333333333'),
    ('bound', 'path', 'other.jsonl'), ('bound', 'source_pane_pid', '7999'), ('bound', 'session_name', 'other'),
    ('bound', 'recovery_gap', 'source_unavailable')])
def test_leftover_is_not_dropped_for_an_entry_that_does_not_cover_it(tmp_path, entry, field, value):
    async def run():
        async with _Rig(tmp_path) as rig:
            await _with_leftovers(rig, ['seat'])
            (tmp_path / 'other.jsonl').write_bytes((tmp_path / 'seat.jsonl').read_bytes())
            rig.rewrite([{**item, field: str(tmp_path / value) if field == 'path' else value}
                         if bool(item['binding']) == (entry == 'bound') else item for item in rig.saved()])
            await rig.start()
            rig.sat._settle_unproven(rig.panes)
            kept = [t for t in [*rig.sat._recovering.values(), *rig.sat._tails.values()] if not t.binding]
            assert [t.offset for t in kept] == [0]
    asyncio.run(run())


def test_leftover_waits_for_a_bound_entry_that_is_still_behind(tmp_path):
    async def run():
        async with _Rig(tmp_path) as rig:
            await _with_leftovers(rig, ['seat'])
            leftover, bound = rig.saved()
            body = (tmp_path / 'seat.jsonl').read_bytes()
            first = body.index(b'\n') + 1
            rig.rewrite([{**leftover, 'observed_size': len(body), 'observed_digest': hashlib.sha256(body).hexdigest()},
                         {**bound, 'offset': first}])
            await rig.start()
            await rig.turn()
            assert [gap['reason'] for gap in rig.wire.frames[-1]['chat_recovery_gaps']] == [MARK]
            await rig.turn()  # the bound entry has drained past it
            await rig.assert_clean()
            assert await rig.texts('seat') == ['seat-one', 'seat-two']
    asyncio.run(run())


@pytest.mark.parametrize('gone', ['closed', 'other_process', 'name_reused', 'process_number_reused'])
@SAVED_MARK
def test_entry_without_its_seat_stays_a_gap_and_blocks_nothing_live(tmp_path, gone, mark):
    async def run():
        async with _Rig(tmp_path) as rig:
            await rig.seat('seat', 'initial')
            (await rig.start())._collect(rig.panes)
            rig.mark(mark)
            await rig.close('seat')
            if gone == 'other_process':
                await rig.store.open_session(HOST, 'seat', provider='claude', pane_pid='7002')
                rig.panes['seat'] = satellite._DiscoveredPane('seat', 'claude', str(tmp_path / 'seat.jsonl'), pane_pid=7002)
            if gone in ('name_reused', 'process_number_reused'):
                name = 'seat' if gone == 'name_reused' else 'later'
                path = tmp_path / 'later.jsonl'
                _append(path, _record('later', 'claude'))
                await rig.store.open_session(HOST, name, provider='claude', pane_pid='7001')
                rig.panes[name] = satellite._DiscoveredPane(name, 'claude', str(path), pane_pid=7001)
            await rig.start()
            for _ in range(2):
                await rig.turn()
            assert {'stream_id': f'{HOST}:seat', 'reason': MARK} in rig.wire.frames[-1]['chat_recovery_gaps']
            [entry] = [item for item in rig.saved() if not item['binding']]
            assert entry['recovery_gap'] == MARK and entry['offset'] == 0
            if gone != 'closed':
                [name] = rig.panes
                assert await rig.texts(name) == (['initial'] if gone == 'other_process' else ['later'])
    asyncio.run(run())


def test_failed_first_discovery_only_delays_the_resumption(tmp_path):
    async def run():
        async with _Rig(tmp_path) as rig:
            await rig.seat('seat', 'initial')
            (await rig.start())._collect(rig.panes)
            await rig.start()
            await rig.turn({})
            assert [gap['reason'] for gap in rig.wire.frames[-1]['chat_recovery_gaps']] == [MARK]
            await rig.turn()
            await rig.assert_clean()
            assert await rig.texts('seat') == ['initial']
    asyncio.run(run())


@SAVED_MARK
def test_changed_file_stays_a_gap_while_its_live_chat_goes_on(tmp_path, mark):
    async def run():
        async with _Rig(tmp_path) as rig:
            path = await rig.seat('seat', 'initial')
            (await rig.start())._collect(rig.panes)
            rig.mark(mark)
            path.write_bytes(path.read_bytes().replace(b'initial', b'changed'))
            _append(path, _record('next', 'claude'))
            await rig.start()
            for _ in range(2):
                await rig.turn()
            assert rig.wire.frames[-1]['chat_recovery_gaps'] == [{'stream_id': f'{HOST}:seat', 'reason': MARK}]
            assert await rig.texts('seat') == ['changed', 'next']
    asyncio.run(run())


@pytest.mark.parametrize('order', [1, -1])
def test_two_entries_of_one_live_seat_resume_from_the_lower_position(tmp_path, order):
    async def run():
        async with _Rig(tmp_path) as rig:
            path = await rig.seat('seat', 'one', 'two')
            (await rig.start())._collect(rig.panes)
            [entry] = rig.saved()
            later = {**entry, 'offset': path.read_bytes().index(b'\n') + 1}
            rig.rewrite([{**entry, 'recovery_gap': MARK}, later][::order])
            await rig.start()
            await rig.turn()
            await rig.assert_clean()
            assert await rig.texts('seat') == ['one', 'two'] and len(rig.saved()) == 1
    asyncio.run(run())


def test_entry_of_a_new_generation_is_not_dropped_for_the_earlier_one(tmp_path):
    async def run():
        async with _Rig(tmp_path) as rig:
            path = await rig.seat('seat', 'one')
            await rig.start()
            await rig.turn()
            await rig.close('seat')
            await rig.seat('seat')  # same pane and transcript, new lifecycle
            await rig.fences()
            rig.sat._collect(rig.panes)
            assert sorted(bool(item['binding']) for item in rig.saved()) == [False, True]
            _append(path, {'type': 'padding', 'padding': 'x' * (satellite.DEFAULT_HISTORY_BYTES + 200)})
            await rig.start()
            rig.sat._collect(rig.panes)
            tail = rig.sat._tails['seat']
            assert not tail.binding and not tail.recovery_gap and tail.offset == len(path.read_bytes().split(b'\n')[0]) + 1
    asyncio.run(run())


def test_frozen_entry_asks_again_after_the_restart(tmp_path):
    async def run():
        async with _Rig(tmp_path, 'codex') as rig:
            await rig.seat('seat', 'initial')
            row = await rig.store.fetch_session(HOST, 'seat')
            await rig.start()
            await rig.store.mark_closed(HOST, 'seat', closed_at='2026-10-27T02:00:00Z', pane_status='pane_dead',
                                        expected_generation=row['session_generation'])
            await rig.turn()
            assert [item['source_pane_pid'] for item in rig.saved()] == ['!7001']
            await rig.store.open_session(HOST, 'seat', provider='codex', pane_pid='7001')
            await rig.start()
            await rig.turn()
            await rig.assert_clean()
            assert await rig.texts('seat') == ['initial']
    asyncio.run(run())


def test_any_other_gap_is_untouched(tmp_path):
    async def run():
        async with _Rig(tmp_path) as rig:
            await rig.seat('seat', 'initial')
            (await rig.start())._collect(rig.panes)
            rig.mark('source_truncated_or_changed')
            await rig.start()
            for _ in range(2):
                await rig.turn()
            assert [gap['reason'] for gap in rig.wire.frames[-1]['chat_recovery_gaps']] == ['source_truncated_or_changed']
    asyncio.run(run())


def test_full_file_of_unproven_entries_settles_within_the_cap(tmp_path):
    async def run():
        async with _Rig(tmp_path) as rig:
            await _with_leftovers(rig, ['seat'])
            leftover, bound = rig.saved()
            rig.rewrite([*[copy.deepcopy(leftover) for _ in range(499)], bound])
            await rig.start()
            assert rig.sat._chat_gap == '' and len(rig.sat._recovering) == 500
            await rig.turn()
            await rig.assert_clean()
            assert len(rig.saved()) == 1 and os.path.getsize(tmp_path / 'chat.json') < 4096
    asyncio.run(run())


@pytest.mark.parametrize('first_pass', ['no_fences', 'listing_failed'])
def test_first_pass_without_lifecycle_or_panes_never_drops_the_new_entry(tmp_path, monkeypatch, first_pass):
    async def run():
        async with _Rig(tmp_path) as rig:
            path = await rig.seat('seat', 'one')
            await rig.start()
            await rig.turn()
            await rig.close('seat')
            await rig.seat('seat')  # same pane and transcript, new lifecycle
            await rig.fences()
            rig.sat._collect(rig.panes)
            _append(path, _record('mid', 'claude'))
            _append(path, {'type': 'padding', 'padding': 'x' * (satellite.DEFAULT_HISTORY_BYTES + 200)})
            _append(path, _record('two', 'claude'))
            await rig.start()
            if first_pass == 'no_fences':
                rig.sat._usage_fences = {}
                rig.sat._collect(rig.panes)
            else:
                def fail(*args, **kwargs):
                    raise OSError('tmux cannot be run')
                with monkeypatch.context() as patch:
                    patch.setattr(satellite.subprocess, 'run', fail)
                    rig.sat._collect()
                assert rig.sat._last_discovery_inventory is None
            assert sorted(bool(item['binding']) for item in rig.saved()) == [False, True]
            await rig.fences()
            for _ in range(3):
                await rig.turn()
            assert await rig.texts('seat') == ['mid', 'two']
            await rig.assert_clean()
    asyncio.run(run())


@pytest.mark.parametrize('value', [None, 7001])
@pytest.mark.parametrize('entry', ['unproven', 'bound'])
def test_process_number_that_is_not_text_never_stops_the_pass(tmp_path, entry, value):
    async def run():
        async with _Rig(tmp_path) as rig:
            await _with_leftovers(rig, ['seat'])
            rig.rewrite([{**item, 'source_pane_pid': value} if bool(item['binding']) == (entry == 'bound') else item
                         for item in rig.saved()])
            await rig.start()
            for _ in range(3):
                await rig.turn()
            assert rig.sat._chat_gap == '' and await rig.texts('seat') == ['seat-one', 'seat-two']
            if value == 7001:
                assert all(item['binding'] for item in rig.saved())  # the same process: dropped as usual
    asyncio.run(run())


@pytest.mark.parametrize('live', ['bound', 'other_file'])
def test_leftover_is_not_merged_into_a_live_tail_of_another_source(tmp_path, live):
    async def run():
        async with _Rig(tmp_path) as rig:
            await rig.seat('seat', 'initial')
            (await rig.start())._collect(rig.panes)
            [leftover] = rig.saved()
            await rig.turn()
            tail = rig.sat._tails['seat']
            if live == 'bound':  # the pane has a newer lifecycle than the live tail
                rig.sat._usage_fences[f'{HOST}:seat']['session_generation'] = 'newer'
            else:
                tail.path, tail.binding = str(tmp_path / 'other.jsonl'), {}
            place = tail.offset
            rig.sat._recovering['seat'] = satellite._StreamTail(**leftover)
            rig.sat._settle_unproven(rig.panes)
            assert place > 0 and tail.offset == place and rig.sat._tails['seat'] is tail
            assert 'seat' in rig.sat._recovering
    asyncio.run(run())


SEAT, MISSING, OTHER = 'v2-seat', '44444444-4444-4444-8444-444444444444', '55555555-5555-4555-8555-555555555555'


def _host(monkeypatch, panes, commands=None, screen=''):
    """The machine below the real _discover: only the answers of tmux and ps are stand-ins."""
    def run(cmd, **kwargs):
        out = ''
        if cmd[:2] == ['tmux', 'list-panes']:
            if panes is None:
                raise OSError('tmux cannot be run')
            out = ''.join(f'{name}\t{pid}\n' for name, pid in panes.items())
        elif cmd[:2] == ['tmux', 'capture-pane']:
            out = screen
        elif cmd[:2] == ['ps', '-ww']:
            if commands is None:
                raise satellite.subprocess.TimeoutExpired(cmd, 10)
            out = ''.join(f'{pid} {commands[int(pid)]}\n' for pid in cmd[-1].split(',') if int(pid) in commands)
        return satellite.subprocess.CompletedProcess(cmd, 0, out, '')
    monkeypatch.setattr(satellite.subprocess, 'run', run)


def _claude(uuid):
    return f'claude --session-id {uuid}'


#: What one pass can learn about the entry's pane (process 7001, transcript NATIVE).
PASSES = {
    'A   the pane list failed': dict(panes=None),
    'B   listed, not returned': dict(panes={SEAT: 7001}),
    'C1  same process, ps gave nothing': dict(panes={SEAT: 7001}, screen='Claude Code'),
    'C1  same process, no transcript': dict(panes={SEAT: 7001}, commands={7001: _claude(MISSING)}),
    'C2D same process, same transcript': dict(panes={SEAT: 7001}, commands={7001: _claude(NATIVE)}),
    'E   same process, other transcript': dict(panes={SEAT: 7001}, commands={7001: _claude(OTHER)}),
    'F   no pane at all': dict(panes={}),
    'F   name not listed': dict(panes={'v2-else': 7001}, commands={7001: _claude(NATIVE)}),
    'F   other process, same transcript': dict(panes={SEAT: 7002}, commands={7002: _claude(NATIVE)}),
    'F   other process, no transcript': dict(panes={SEAT: 7002}, commands={7002: _claude(MISSING)}),
    'F   other process, other transcript': dict(panes={SEAT: 7002}, commands={7002: _claude(OTHER)}),
}
#: The bound entry beside it: none, or of lifecycle L2 / the earlier L1, behind or past the entry's size.
BOUND = [None, ('L2', False), ('L2', True), ('L1', False), ('L1', True)]
#: k: kept as a gap. t: taken up as the live tail at its saved place. d: dropped.
#: One letter per BOUND; the fence is missing, or names L2, the newer L3, or L2 for another process.
FENCES = [None, ('L2', '7001'), ('L3', '7001'), ('L2', '7009')]
TABLE = {
    #                                      missing  L2       L3       other process
    'A   the pane list failed':            ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'B   listed, not returned':            ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'C1  same process, ps gave nothing':   ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'C1  same process, no transcript':     ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'C2D same process, same transcript':   ('ttttt', 'tkdtt', 'ttttt', 'ttttt'),
    'E   same process, other transcript':  ('kkkkk', 'kkdkk', 'kkkkk', 'kkkkk'),
    'F   no pane at all':                  ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'F   name not listed':                 ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'F   other process, same transcript':  ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'F   other process, no transcript':    ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
    'F   other process, other transcript': ('kkkkk', 'kkkkk', 'kkkkk', 'kkkkk'),
}


@SAVED_MARK
@pytest.mark.parametrize('column', range(len(FENCES)))
@pytest.mark.parametrize('row', PASSES)
def test_table_of_what_a_pass_may_do_with_an_entry(tmp_path, monkeypatch, row, column, mark):
    project = tmp_path / 'projects/p'
    project.mkdir(parents=True)
    path = project / f'{NATIVE}.jsonl'
    for text in ('one', 'two'):
        _append(path, _record(text, 'claude'))
    _append(project / f'{OTHER}.jsonl', {**_record('other', 'claude'), 'sessionId': OTHER})
    body = path.read_bytes()
    entry = {'session_name': SEAT, 'path': str(path), 'provider': 'claude', 'provider_session_id': NATIVE,
             'source_pane_pid': '7001', 'primed': True, 'observed_size': len(body),
             'observed_digest': hashlib.sha256(body).hexdigest()}
    outcome = ''
    for bound in BOUND:
        sources = [{**entry, 'recovery_gap': mark}]
        if bound:
            sources.append({**entry, 'offset': len(body) if bound[1] else body.index(b'\n') + 1, 'binding': {
                'stream_id': f'{HOST}:{SEAT}', 'provider': 'claude', 'generation': bound[0], 'pane_pid': '7001',
                'session_created_at': '2026-10-27T00:00:00Z', 'native_session_id': NATIVE, 'checkpoint_id': 'c' * 32,
                'file_digest': satellite.Satellite._source_file_identity_digest(str(path))}})
        (tmp_path / 'chat.json').write_text(json.dumps({'version': 1, 'host': HOST, 'sources': sources}))
        sat = producer(tmp_path)
        assert sat._chat_gap == '' and len(sat._recovering) == len(sources)
        sat.config.claude_projects_root = str(tmp_path / 'projects')
        sat.config.history_bytes = 10  # a fresh tail starts behind place 0, so it is never taken for the entry
        if FENCES[column]:
            sat._usage_fences = {f'{HOST}:{SEAT}': dict(zip(('session_generation', 'source_pane_pid'), FENCES[column]))}
        with monkeypatch.context() as patch:
            _host(patch, **PASSES[row])
            sat._collect()
        saved = [item for item in json.loads((tmp_path / 'chat.json').read_text())['sources'] if not item['binding']]
        kept = [item for item in saved if item['recovery_gap'] == MARK and item['offset'] == 0]
        taken = [item for item in saved if not item['recovery_gap'] and item['offset'] == 0 and item['path'] == str(path)]
        assert len(kept) + len(taken) <= 1
        outcome += 'k' if kept else 't' if taken else 'd'
    assert outcome == TABLE[row][column]


@pytest.mark.parametrize('blind', ['account_folder_without_fence', 'ps_gave_nothing', 'pane_not_returned'])
def test_blind_first_pass_of_the_real_discovery_loses_no_row(tmp_path, monkeypatch, blind):
    async def run():
        async with _Rig(tmp_path) as rig:
            root = tmp_path / 'account'
            (root / 'p').mkdir(parents=True)
            path = root / 'p' / f'{NATIVE}.jsonl'
            account = {'host': HOST, 'provider': 'claude', 'transcript_root': str(root)}

            async def start():
                await rig.start()
                by_account = blind == 'account_folder_without_fence'
                rig.sat.config.claude_projects_root = str(tmp_path / 'default' if by_account else root)
                if by_account:
                    rig.sat._usage_fences[f'{HOST}:{SEAT}']['account_binding'] = account
                rig.sat._collect_real = rig.sat._collect
                rig.sat._collect = lambda panes: rig.sat._collect_real()  # the rig's panes are never handed over

            seen = dict(panes={SEAT: 7001}, commands={7001: _claude(NATIVE)})
            await rig.seat(SEAT, 'one', path=path)
            await start()
            _host(monkeypatch, **seen)
            await rig.turn()
            assert [bool(item['binding']) for item in rig.saved()] == [True]
            await rig.close(SEAT)
            await rig.seat(SEAT, path=path)  # same pane and transcript, new lifecycle
            fences = {row['stream_id']: row for row in await rig.sink._usage_fences(HOST)}
            rig.sat._usage_fences[f'{HOST}:{SEAT}'].update(fences[f'{HOST}:{SEAT}'])
            rig.sat._collect(None)
            assert sorted(bool(item['binding']) for item in rig.saved()) == [False, True]
            _append(path, _record('mid', 'claude'))
            _append(path, {'type': 'padding', 'padding': 'x' * (satellite.DEFAULT_HISTORY_BYTES + 200)})
            _append(path, _record('two', 'claude'))
            await start()
            fences, rig.sat._usage_fences = rig.sat._usage_fences, {}
            _host(monkeypatch, **{'account_folder_without_fence': seen,
                                  'ps_gave_nothing': dict(panes={SEAT: 7001}, screen='Claude Code'),
                                  'pane_not_returned': dict(panes={SEAT: 7001})}[blind])
            discovered = rig.sat._discover()
            assert rig.sat._last_discovery_inventory == [SEAT]
            assert [pane.transcript_path for pane in discovered.values()] == ([] if blind == 'pane_not_returned' else [''])
            rig.sat._collect(None)
            assert [item['recovery_gap'] for item in rig.saved() if not item['binding']] == [MARK]
            _host(monkeypatch, **seen)
            rig.sat._usage_fences = fences
            for _ in range(4):
                await rig.turn()
            await rig.assert_clean()
            assert await rig.texts(SEAT) == ['mid', 'two']
    asyncio.run(run())
