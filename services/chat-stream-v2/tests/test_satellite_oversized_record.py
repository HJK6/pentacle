"""A record longer than max_read_bytes is skipped once complete; the next record drains."""
import json
import logging

import satellite
from test_satellite_recovery import _record
from test_satellite_source_ack import producer

CAP = 512


def _line(text, pad=0):
    record = _record(text, 'claude')
    record['message']['content'] = text + 'x' * pad
    return (json.dumps(record) + '\n').encode()


def _sat(root):
    sat = producer(root)
    sat.config.max_read_bytes = CAP
    sat.config.history_bytes = -1
    sat._load_chat_checkpoint()
    return sat


def _pane(path):
    return {'seat': satellite._DiscoveredPane(session_name='seat', provider='claude',
                                              transcript_path=str(path), pane_pid=7001)}


def _uuids(events):
    return [e['raw']['uuid'] for e in events]


def _pass(sat, path):
    events, high_water, _ = sat._collect(discovered=_pane(path))
    if str(path) in high_water:
        sat._tails['seat'].offset = high_water[str(path)]  # the daemon's ACK
    return _uuids(events)


def test_complete_oversized_record_is_skipped_and_the_next_drains(tmp_path, caplog):
    path = tmp_path / 't.jsonl'
    r0, big, r2 = _line('r0'), _line('big', pad=4 * CAP), _line('r2')
    path.write_bytes(r0 + big + r2)
    sat = _sat(tmp_path)
    caplog.set_level(logging.ERROR, logger=satellite.log.name)

    assert _pass(sat, path) == ['r0']
    assert _pass(sat, path) == []  # the oversized record is skipped without events
    assert sat._tails['seat'].offset == len(r0 + big)
    assert _pass(sat, path) == ['r2']
    assert _pass(sat, path) == []  # nothing is delivered twice
    assert sat._tails['seat'].offset == len(r0 + big + r2)
    assert path.read_bytes() == r0 + big + r2  # the source is only read

    [dropped] = [r.getMessage() for r in caplog.records if 'satellite_line_dropped' in r.getMessage()]
    assert f'offset={len(r0)} end={len(r0 + big)} bytes={len(big)}' in dropped
    assert 'xxxx' not in dropped and 'big' not in dropped  # the range, never the content


def test_partial_oversized_record_waits_for_its_newline(tmp_path):
    path = tmp_path / 't.jsonl'
    r0, big, r2 = _line('r0'), _line('big', pad=4 * CAP), _line('r2')
    path.write_bytes(r0 + big[:-1])  # still being written: no newline yet
    sat = _sat(tmp_path)

    assert _pass(sat, path) == ['r0']
    for _ in range(3):
        assert _pass(sat, path) == []
        assert sat._tails['seat'].offset == len(r0)  # never skips an unproven record
    with path.open('ab') as f:
        f.write(big[-1:] + r2)
    assert _pass(sat, path) == []
    assert _pass(sat, path) == ['r2']


def test_short_partial_line_is_never_skipped(tmp_path):
    path = tmp_path / 't.jsonl'
    path.write_bytes(_line('r0') + _line('r1')[:-1])
    sat = _sat(tmp_path)
    assert _pass(sat, path) == ['r0']
    assert _pass(sat, path) == []
    assert sat._tails['seat'].offset == len(_line('r0'))


def test_restart_resumes_from_the_checkpointed_offset(tmp_path):
    path = tmp_path / 't.jsonl'
    r0, big, r2 = _line('r0'), _line('big', pad=4 * CAP), _line('r2')
    path.write_bytes(r0 + big + r2)
    sat = _sat(tmp_path)
    assert _pass(sat, path) == ['r0']

    # Restart before the skip is acknowledged: the reload re-skips to the same end.
    sat._save_chat_checkpoint()
    tail = _sat(tmp_path)._recovering['seat']
    assert tail.offset == len(r0)
    assert _sat(tmp_path)._collect_stream(tail, 100, []) == (len(r0 + big), False)

    # Restart after it: the reload resumes at the next record, delivered once.
    assert _pass(sat, path) == []
    sat._save_chat_checkpoint()
    reloaded = _sat(tmp_path)
    tail = reloaded._recovering['seat']
    out = []
    assert reloaded._collect_stream(tail, 100, out) == (len(r0 + big + r2), False)
    assert _uuids(out) == ['r2']


def test_recovery_range_skips_the_record_and_drains_to_its_end(tmp_path):
    path = tmp_path / 't.jsonl'
    r0, big, r2, r3 = _line('r0'), _line('big', pad=4 * CAP), _line('r2'), _line('r3')
    path.write_bytes(r0 + big + r2 + r3)
    sat = _sat(tmp_path)
    tail = satellite._StreamTail(session_name='seat', path=str(path), offset=len(r0),
                                 provider='claude', primed=True, binding={'checkpoint_id': 'c' * 32})
    tail.recovery_range = {'start': len(r0), 'end': len(r0 + big + r2), 'digest': ''}
    delivered = []
    while True:
        out = []
        pending, _ = sat._collect_stream(tail, 100, out)
        if pending == tail.offset:
            break
        delivered += out
        tail.offset = pending
    assert tail.offset == len(r0 + big + r2)  # the range end, not past it
    assert _uuids(delivered) == ['r2']
    assert all(e['recovery_id'] == 'c' * 32 for e in delivered)
