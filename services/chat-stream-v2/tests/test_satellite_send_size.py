"""One push never grows past the socket's limit, and nothing waits forever behind a large record."""
import asyncio
import json
import logging
import os

import pytest

import satellite
from test_satellite_oversized_record import _line, _sat as _short_reads, _uuids
from test_satellite_source_ack import producer

SOFT, HARD = 20_000, 30_000


@pytest.fixture
def sat(tmp_path, monkeypatch):
    monkeypatch.setattr(satellite, 'PUSH_EVENT_BYTES', SOFT, raising=False)
    monkeypatch.setattr(satellite, 'PUSH_EVENT_BYTES_MAX', HARD, raising=False)
    sat = _short_reads(tmp_path)
    sat.config.max_read_bytes = satellite.DEFAULT_MAX_READ_BYTES
    return sat


def _seat(root, name, *lines):
    path = root / f'{name}.jsonl'
    path.write_bytes(b''.join(lines))
    return name, path


def _passes(sat, seats, limit=40):
    """Collect and acknowledge until nothing is left. Each pass: its event ids and their encoded size."""
    panes = {name: satellite._DiscoveredPane(session_name=name, provider='claude', transcript_path=str(path), pane_pid=7001)
             for name, path in seats}
    done = []
    for _ in range(limit):
        before = {name: tail.offset for name, tail in sat._tails.items()}
        events, high_water, _ = sat._collect(discovered=panes)
        for tail in sat._tails.values():
            tail.offset = high_water.get(tail.path, tail.offset)
        if not events and before == {name: tail.offset for name, tail in sat._tails.items()}:
            return done
        done.append((_uuids(events), len(json.dumps(events))))
    raise AssertionError('the passes never end')


def test_a_long_backlog_goes_in_bounded_pushes_in_order_and_once(tmp_path, sat):
    seat = _seat(tmp_path, 'seat', *(_line(f'r{index:03d}', pad=1500) for index in range(60)))
    done = _passes(sat, [seat])
    assert max(size for _, size in done) <= HARD
    assert [uuid for uuids, _ in done for uuid in uuids] == [f'r{index:03d}' for index in range(60)]
    assert len(done) > 1


def test_the_bound_holds_over_all_chats_of_a_push(tmp_path, sat):
    seats = [_seat(tmp_path, f'seat{chat}', *(_line(f'{chat}-{index}', pad=1500) for index in range(8))) for chat in range(5)]
    done = _passes(sat, seats)
    assert max(size for _, size in done) <= HARD
    assert sorted(uuid for uuids, _ in done for uuid in uuids) == sorted(f'{chat}-{index}' for chat in range(5) for index in range(8))


@pytest.mark.parametrize('pad, arrives', [(3500, 0), (8000, 1)])
def test_a_large_record_gets_its_turn_behind_a_busy_chat(tmp_path, sat, pad, arrives):
    """The busy chat comes first in every pass and always has more than a push can take."""
    quiet = _seat(tmp_path, 'quiet', _line('large', pad=pad))
    busy = _seat(tmp_path, 'busy', *(_line(f'b{index:02d}', pad=1500) for index in range(40)))
    os.utime(quiet[1], (1, 1))
    if not arrives:
        busy[1].write_bytes(b''.join(busy[1].read_bytes().splitlines(keepends=True)[:3]))
    done = _passes(sat, [busy, quiet])
    assert done[0][0][0] == 'b00' and 'large' in done[arrives][0]
    assert max(size for _, size in done) <= HARD


def test_a_record_no_push_can_carry_is_skipped_with_its_range(tmp_path, sat, caplog):
    r0, big, r2 = _line('r0'), _line('big', pad=HARD), _line('r2')
    caplog.set_level(logging.ERROR, logger=satellite.log.name)
    seat, other = _seat(tmp_path, 'seat', r0, big, r2), _seat(tmp_path, 'other', _line('o0'))
    done = _passes(sat, [seat, other])
    assert sorted(uuid for uuids, _ in done for uuid in uuids) == ['o0', 'r0', 'r2']
    [dropped] = [r.getMessage() for r in caplog.records if 'satellite_line_dropped' in r.getMessage()]
    assert f'offset={len(r0)} end={len(r0 + big)}' in dropped and 'reason=over_send_cap' in dropped
    assert 'xxxx' not in dropped and seat[1].read_bytes() == r0 + big + r2


def test_a_frame_over_the_limit_names_its_parts_and_not_their_content(tmp_path, monkeypatch, caplog):
    sat, sent = producer(tmp_path), []
    monkeypatch.setattr(satellite, 'WS_MAX_SIZE', 100_000)

    class Wire:
        async def send(self, raw):
            sent.append(raw)
            raise ConnectionError('closed')

    with pytest.raises(ConnectionError):
        asyncio.run(sat._push(Wire(), [{'text': 'secret' * 20_000}], {}))
    [message] = [r.getMessage() for r in caplog.records if 'over the limit' in r.getMessage()]
    assert "'events'" in message and 'secret' not in message and len(sent) == 1


def test_the_real_bounds_leave_room_in_the_frame():
    assert satellite.PUSH_EVENT_BYTES < satellite.PUSH_EVENT_BYTES_MAX <= satellite.WS_MAX_SIZE - 512 * 1024
