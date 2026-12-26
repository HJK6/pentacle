"""Checkpoint stays loadable past MAX_SOURCES; a reboot's st_dev renumber is not a replacement."""
import asyncio
import hashlib
import json
import os
from dataclasses import asdict

import pytest

import chat_recovery
import satellite
from store import Store
from test_satellite_recovery import HOST, NATIVE, TARGET, _Wire, _append, _record, _sink
from test_satellite_source_ack import assert_7dd_load, producer


def _binding(name, digest):
    return {'stream_id': f'{HOST}:{name}', 'provider': 'claude', 'generation': 'g-' + name,
            'session_created_at': '2026-10-27T00:00:00Z', 'pane_pid': '7001',
            'native_session_id': NATIVE, 'file_digest': digest,
            'checkpoint_id': hashlib.md5(name.encode()).hexdigest()}


def _digest(path, dev, ino):
    return hashlib.sha256(f'{os.path.abspath(path)}\0{dev}\0{ino}'.encode()).hexdigest()


def _tail(root, name, kind):
    path = root / f'{name}.jsonl'
    body = b'{"x":1}\n' * 4
    tail = satellite._StreamTail(session_name=name, path=str(path), provider='claude',
                                 provider_session_id=NATIVE, source_pane_pid='7001')
    if kind == 'gone':
        tail.offset = tail.observed_size = len(body)
        tail.observed_digest = hashlib.sha256(body).hexdigest()
        tail.binding = _binding(name, '0' * 64)
        return tail
    path.write_bytes(body)
    stat = os.stat(path)
    tail.binding = _binding(name, _digest(path, stat.st_dev, stat.st_ino))
    tail.observed_size, tail.observed_digest = len(body), hashlib.sha256(body).hexdigest()
    if kind == 'drained':
        tail.offset = len(body)
        tail.recovery_parent = {'range_id': os.urandom(16).hex(), 'end': len(body),
                                'digest': hashlib.sha256(body).hexdigest()}
    elif kind == 'pending':
        tail.offset = 8
        tail.recovery_range_id = os.urandom(16).hex()
        tail.recovery_range = {'start': 8, 'end': len(body), 'digest': hashlib.sha256(body).hexdigest()}
    return tail


def _expected(sat):
    out = {}
    for tail, live in [*((t, False) for t in sat._recovering.values()),
                       *((t, True) for t in sat._tails.values())]:
        item = asdict(tail)
        if live:
            item['offset'] = sat._replay_offset(tail)
        item['provenance_state'] = {}
        out[tail.session_name] = json.dumps(item, sort_keys=True)
    return out


def test_save_over_cap_retires_only_finished_sources_and_reloads(tmp_path):
    sat = producer(tmp_path)
    kinds = {'drained': 300, 'gone': 100, 'pending': 110}
    for kind, count in kinds.items():
        for i in range(count):
            tail = _tail(tmp_path, f'{kind}-{i}', kind)
            sat._recovering[tail.binding['checkpoint_id']] = tail
    for i in range(20):
        live = _tail(tmp_path, f'live-{i}', 'drained')
        live.recovery_parent = {}
        sat._tails[live.session_name] = live  # drained, but live tails are never retired
    expected = _expected(sat)
    sat._save_chat_checkpoint()
    data = json.loads((tmp_path / 'chat.json').read_text())
    assert len(data['sources']) <= chat_recovery.MAX_SOURCES
    kept = {item['session_name']: json.dumps(item, sort_keys=True) for item in data['sources']}
    assert {n for n in kept if n.startswith(('pending-', 'live-'))} == {
        n for n in expected if n.startswith(('pending-', 'live-'))}
    assert all(kept[n] == expected[n] for n in kept)  # byte-identical survivors
    reloaded = producer(tmp_path)
    assert reloaded._chat_gap == ''
    assert len(reloaded._recovering) == len(data['sources'])
    assert_7dd_load(tmp_path / 'chat.json')  # the unchanged older satellite loads it too


def test_save_over_cap_without_retirable_sources_reports_gap_and_keeps_loadable_file(tmp_path):
    sat = producer(tmp_path)
    first = _tail(tmp_path, 'pending-first', 'pending')
    sat._recovering[first.binding['checkpoint_id']] = first
    sat._save_chat_checkpoint()
    preimage = (tmp_path / 'chat.json').read_bytes()
    for i in range(chat_recovery.MAX_SOURCES):
        tail = _tail(tmp_path, f'pending-{i}', 'pending')
        sat._recovering[tail.binding['checkpoint_id']] = tail
    sat._save_chat_checkpoint()
    assert (tmp_path / 'chat.json').read_bytes() == preimage
    assert sat._chat_gap
    assert producer(tmp_path)._chat_gap == ''



def test_collect_saving_over_cap_mid_pass_retires_without_breaking_the_pass(tmp_path):
    """A new fixed range is saved inside the _collect loop; that save may retire tails the loop has not reached."""
    sat = producer(tmp_path)
    needs = _tail(tmp_path, 'needs-range', 'drained')
    needs.offset, needs.recovery_parent = 8, {}
    sat._recovering[needs.binding['checkpoint_id']] = needs
    for i in range(chat_recovery.MAX_SOURCES):
        tail = _tail(tmp_path, f'drained-{i}', 'drained')
        sat._recovering[tail.binding['checkpoint_id']] = tail
    sat._collect({})
    assert list(sat._recovering.values()) == [needs] and needs.recovery_range is not None
    assert [frame['stream_id'] for frame in sat._pass_recovery] == [needs.binding['stream_id']]
    data = json.loads((tmp_path / 'chat.json').read_text())
    assert [item['session_name'] for item in data['sources']] == ['needs-range']
    assert producer(tmp_path)._chat_gap == ''


BIRTH = pytest.mark.skipif(not hasattr(os.stat('.'), 'st_birthtime'), reason='no st_birthtime here')


def _reboot(monkeypatch, path, *, dev=3, ino=0, birth=0.0, linux=False):
    """Patch os.stat for one file: st_dev renumbered, optionally ino/birth time changed."""
    real = os.stat

    def fake(target, *args, **kwargs):
        result = real(target, *args, **kwargs)
        if os.fspath(target) != path:
            return result
        fields = list(result)
        fields[1] += ino
        fields[2] += dev
        times = {'st_mtime_ns': result.st_mtime_ns, 'st_ctime_ns': result.st_ctime_ns}
        if linux:
            return os.stat_result(fields, times)  # Linux os.stat carries no birth time
        return os.stat_result(fields, {**times, 'st_birthtime': result.st_birthtime + birth})

    monkeypatch.setattr(os, 'stat', fake)


@BIRTH
@pytest.mark.parametrize('change', ['dev', 'dev+ino', 'dev+birth'])
def test_reboot_device_renumber_is_not_a_replacement(tmp_path, monkeypatch, change):
    sat = producer(tmp_path)
    tail = _tail(tmp_path, 'laptop', 'drained')
    issued = tail.binding['file_digest']  # issued before the reboot: (path, old st_dev, st_ino)
    sat._recovering[tail.binding['checkpoint_id']] = tail
    sat._capture_chat_source(tail)  # first pass after the fix records [st_ino, st_birthtime]
    assert tail.recovery_gap == '' and tail.binding['file_identity'][0] == os.stat(tail.path).st_ino
    sat._save_chat_checkpoint()

    rebooted = producer(tmp_path)  # restart after the boot reloads the checkpoint
    tail = rebooted._recovering[tail.binding['checkpoint_id']]
    _reboot(monkeypatch, tail.path, ino=int('ino' in change), birth=float('birth' in change))
    rebooted._capture_chat_source(tail)
    assert tail.recovery_gap == ('' if change == 'dev' else 'source_file_replaced')
    assert tail.binding['file_digest'] == issued  # the daemon still sees the issued digest


@BIRTH
def test_new_file_at_same_path_is_still_a_replacement(tmp_path):
    sat = producer(tmp_path)
    tail = _tail(tmp_path, 'laptop', 'drained')
    sat._capture_chat_source(tail)
    os.rename(tail.path, tail.path + '.old')
    with open(tail.path, 'wb') as f:
        f.write(b'{"x":1}\n' * 4)
    sat._capture_chat_source(tail)
    assert tail.recovery_gap == 'source_file_replaced'


def test_without_birth_time_the_strict_rule_is_unchanged(tmp_path, monkeypatch):
    sat = producer(tmp_path)
    tail = _tail(tmp_path, 'linux-peer', 'drained')
    _reboot(monkeypatch, tail.path, dev=0, linux=True)
    sat._capture_chat_source(tail)
    assert tail.recovery_gap == '' and 'file_identity' not in tail.binding
    monkeypatch.undo()
    _reboot(monkeypatch, tail.path, dev=3, linux=True)
    sat._capture_chat_source(tail)
    assert tail.recovery_gap == 'source_file_replaced'


class _Recorder(_Wire):
    def __init__(self, sink):
        super().__init__(sink)
        self.replies = []

    async def send(self, raw):
        await super().send(raw)
        self.replies.append(self.reply)


@BIRTH
def test_file_identity_never_reaches_the_wire_and_old_loader_accepts_it(tmp_path, monkeypatch):
    monkeypatch.setattr(satellite, 'DEFAULT_CHAT_CHECKPOINT_PATH', str(tmp_path / 'chat.json'))

    async def run():
        path = tmp_path / 'transcript.jsonl'
        _append(path, {'type': 'session_meta', 'payload': {'id': NATIVE}})
        _append(path, _record('initial', 'codex'))
        store = Store(str(tmp_path / 'sessions.db'))
        store.start()
        try:
            sink = _sink(store, [])
            wire = _Recorder(sink)
            await store.put('event_push.target_sha', TARGET)
            original = await store.open_session(HOST, 'seat', provider='codex', pane_pid='7001')
            sat = producer(tmp_path)
            sat._usage_fences = {f'{HOST}:seat': (await sink._usage_fences(HOST))[0]}
            panes = {'seat': satellite._DiscoveredPane('seat', 'codex', str(path), pane_pid=7001)}
            for _ in range(2):  # live push, ack bind, then a second live push with the record
                events, hw, _ = sat._collect(panes)
                sat._apply_ack(await sat._push(wire, events, hw), hw)
            assert 'file_identity' in sat._tails['seat'].binding
            _append(path, _record('buffered', 'codex'))
            sat._collect(panes)
            await store.mark_closed(HOST, 'seat', closed_at='2026-10-27T01:00:00Z',
                                    pane_status='pane_dead', expected_generation=original['session_generation'])
            sat = producer(tmp_path)
            while True:  # recovery ranges until drained
                events, hw, _ = sat._collect({})
                if not sat._pass_recovery:
                    break
                sat._apply_ack(await sat._push(wire, events, hw), hw)
            assert [e['text'] for e in await store.fetch_session_event_tail(f'{HOST}:seat', limit=50)] == [
                'initial', 'buffered']
            assert any(frame.get('chat_recovery') for frame in wire.frames)
            assert any(frame.get('chat_sources') for frame in wire.frames)
            for item in [*wire.frames, *wire.replies]:
                assert '"file_identity"' not in json.dumps(item)
            assert '"file_identity"' in (tmp_path / 'chat.json').read_text()
            assert_7dd_load(tmp_path / 'chat.json')  # fd6c13d8 loader semantics, byte-identical oracle
        finally:
            store.stop()
    asyncio.run(run())
