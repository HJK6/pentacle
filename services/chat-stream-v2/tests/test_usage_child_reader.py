"""Forward-only child source boundary, independent of live provider files."""
import json
from pathlib import Path

from usage_child_reader import ChildReader, ACTIVATION_UNCERTAINTY_S

NATIVE = '22222222-2222-4222-8222-222222222222'


def _record(mid, timestamp):
    return {'type': 'assistant', 'sessionId': NATIVE, 'isSidechain': True, 'agentId': 'abc',
            'timestamp': timestamp, 'message': {'id': mid, 'usage': {'input_tokens': 1}}}


def test_old_bytes_skipped_new_bytes_retry_until_ack_and_boundary(tmp_path):
    parent = tmp_path / f'{NATIVE}.jsonl'
    parent.touch()
    folder = tmp_path / NATIVE / 'subagents'
    folder.mkdir(parents=True)
    child = folder / 'agent-abc.jsonl'
    child.write_text(json.dumps(_record('old', '2026-01-01T00:00:00Z')) + '\n')
    activation = 1767225600.0
    reader = ChildReader(clock=lambda: activation)
    assert reader.poll(str(parent), NATIVE, 'g', not_before=activation)['spans'] == []
    with child.open('a') as f:
        f.write(json.dumps(_record('boundary', '2026-01-01T00:00:00.002Z')) + '\n')
        f.write(json.dumps(_record('new', '2026-01-01T00:00:00.010Z')) + '\n')
    assert ACTIVATION_UNCERTAINTY_S == .002
    result = reader.poll(str(parent), NATIVE, 'g', not_before=activation)
    assert result['gap'] is True
    assert [r['message']['id'] for r in result['spans'][0]['records']] == ['new']
    assert reader.poll(str(parent), NATIVE, 'g', not_before=activation)['spans'] == result['spans']
    reader.acknowledge(str(parent), 'g', result['spans'][0])
    assert reader.poll(str(parent), NATIVE, 'g', not_before=activation)['spans'] == []


def test_symlink_child_is_unknown_and_never_read(tmp_path):
    parent = tmp_path / f'{NATIVE}.jsonl'
    parent.touch()
    folder = tmp_path / NATIVE / 'subagents'
    folder.mkdir(parents=True)
    reader = ChildReader(clock=lambda: 1767225600.0)
    reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    target = tmp_path / 'elsewhere'
    target.write_text(json.dumps(_record('foreign', '2026-01-01T00:00:01Z')) + '\n')
    (folder / 'agent-abc.jsonl').symlink_to(target)
    result = reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    assert result['gap'] is True and result['spans'] == []


def test_restart_starts_forward_and_does_not_recover_old_child(tmp_path):
    parent = tmp_path / f'{NATIVE}.jsonl'; parent.touch()
    folder = tmp_path / NATIVE / 'subagents'; folder.mkdir(parents=True)
    child = folder / 'agent-abc.jsonl'
    child.write_text(json.dumps(_record('before-restart', '2026-01-01T00:00:01Z')) + '\n')
    reader = ChildReader(clock=lambda: 1767225602.0)
    assert reader.poll(str(parent), NATIVE, 'g', not_before=1767225602.0)['spans'] == []
    with child.open('a') as f:
        f.write(json.dumps(_record('after-restart', '2026-01-01T00:00:03Z')) + '\n')
    result = reader.poll(str(parent), NATIVE, 'g', not_before=1767225602.0)
    assert [r['message']['id'] for r in result['spans'][0]['records']] == ['after-restart']


def test_replaced_child_is_unknown_and_not_replayed(tmp_path):
    parent = tmp_path / f'{NATIVE}.jsonl'; parent.touch()
    folder = tmp_path / NATIVE / 'subagents'; folder.mkdir(parents=True)
    child = folder / 'agent-abc.jsonl'; child.write_text('old\n')
    reader = ChildReader(clock=lambda: 1767225600.0)
    reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    replacement = folder / 'replacement'
    replacement.write_text(json.dumps(_record('replacement', '2026-01-01T00:00:01Z')) + '\n')
    replacement.replace(child)
    result = reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    assert result['gap'] is True and result['spans'] == []


def test_foreign_agent_id_is_unknown_not_counted(tmp_path):
    parent = tmp_path / f'{NATIVE}.jsonl'; parent.touch()
    folder = tmp_path / NATIVE / 'subagents'; folder.mkdir(parents=True)
    reader = ChildReader(clock=lambda: 1767225600.0)
    reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    bad = {**_record('foreign', '2026-01-01T00:00:01Z'), 'agentId': 'different'}
    (folder / 'agent-abc.jsonl').write_text(json.dumps(bad) + '\n')
    result = reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    assert result['gap'] is True and result['spans'][0]['records'] == []


def test_coverage_marker_is_private_and_contains_no_records(tmp_path):
    from usage_child_reader import ChildCoverageFile
    path = tmp_path / 'state' / 'child_usage.json'
    marker = ChildCoverageFile(str(path))
    marker.write(activated_at='2026-01-01T00:00:00Z', status='active_unknown')
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text()) == {'version': 1, 'activated_at': '2026-01-01T00:00:00Z',
                                           'status': 'active_unknown'}
    marker.write(activated_at=None, status='unknown')
    assert json.loads(path.read_text())['status'] == 'unknown'
    assert list(path.parent.iterdir()) == [path]


def test_partial_line_waits_then_captures_without_historical_prefix(tmp_path):
    parent = tmp_path / f'{NATIVE}.jsonl'; parent.touch()
    folder = tmp_path / NATIVE / 'subagents'; folder.mkdir(parents=True)
    child = folder / 'agent-abc.jsonl'; child.write_text('{"partial":')
    reader = ChildReader(clock=lambda: 1767225600.0)
    reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    with child.open('a') as f: f.write('true}\n')
    result = reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    assert result['spans'][0]['records'] == []
    reader.acknowledge(str(parent), 'g', result['spans'][0])
    fresh = json.dumps(_record('fresh', '2026-01-01T00:00:01Z'))
    with child.open('a') as f: f.write(fresh[:10])
    assert reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)['spans'] == []
    with child.open('a') as f: f.write(fresh[10:] + '\n')
    result = reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    assert [r['message']['id'] for r in result['spans'][0]['records']] == ['fresh']


def test_one_poll_reads_at_most_64_kib(tmp_path):
    from usage_child_reader import MAX_BYTES
    parent = tmp_path / f'{NATIVE}.jsonl'; parent.touch()
    folder = tmp_path / NATIVE / 'subagents'; folder.mkdir(parents=True)
    reader = ChildReader(clock=lambda: 1767225600.0)
    reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    for agent in ('abc', 'def'):
        record = {**_record(agent, '2026-01-01T00:00:01Z'), 'agentId': agent, 'padding': 'x' * 40000}
        (folder / f'agent-{agent}.jsonl').write_text(json.dumps(record) + '\n')
    result = reader.poll(str(parent), NATIVE, 'g', not_before=1767225600.0)
    assert sum(span['end'] for span in result['spans']) <= MAX_BYTES


def test_parent_wire_sanitizer_does_not_relabel_sidechain():
    from satellite import Satellite
    record = _record('side', '2026-01-01T00:00:01Z')
    record['message']['usage'] = {'input_tokens': 1, 'cache_read_input_tokens': 0,
                                  'cache_creation_input_tokens': 0, 'output_tokens': 1}
    assert Satellite._sanitize_usage_records('claude', [record]) == []


def test_satellite_restart_marks_prior_capture_unknown(tmp_path, monkeypatch):
    import asyncio
    import threading
    from satellite import Satellite, SatelliteConfig
    from usage_child_reader import ChildCoverageFile
    monkeypatch.setenv('HOME', str(tmp_path))
    marker = ChildCoverageFile()
    marker.write(activated_at='2026-01-01T00:00:00Z', status='active_unknown')

    # The session writes coverage on a background thread. Signal only after the real write.
    written = threading.Event()
    write = ChildCoverageFile.write

    def record_write(self, **fields):
        write(self, **fields)
        written.set()

    monkeypatch.setattr(ChildCoverageFile, 'write', record_write)

    async def run():
        sat = Satellite(SatelliteConfig(host='lab', checkout=str(tmp_path), disabled=True, first_delay_s=30))
        task = asyncio.create_task(sat._session(None))
        try:
            assert await asyncio.to_thread(written.wait, 5), 'child coverage write did not finish'
            assert json.loads(Path(marker.path).read_text())['status'] == 'unknown'
        finally:
            task.cancel()
            try: await task
            except asyncio.CancelledError: pass
    asyncio.run(run())
