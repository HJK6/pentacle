"""A transcript line longer than the read window must not wedge a seat's ingest."""
import asyncio
import hashlib
import json
import logging

import ingest as ingest_module
import ingest_checkpoint as checkpoint
from ingest import Ingest, IngestConfig, _close_stream
from test_restart_replay import STAMP, fixture

SID = "fixture:replay"
WINDOW = 64 * 1024


def line(uuid, text):
    return (json.dumps({"type": "assistant", "uuid": uuid, "sessionId": "native", "timestamp": STAMP,
                        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
            + "\n").encode()


def pad_to(uuid, length):
    """A record line of exactly `length` bytes, newline included."""
    return line(uuid, "x" * (length - len(line(uuid, ""))))


def pump_for(store, sessions):
    async def broadcast(_frame):
        pass
    return Ingest(store, sessions, None, broadcast, local_host="fixture", recent_limit=500,
                  config=IngestConfig(max_events_per_pass=4096, max_read_bytes=WINDOW))


def record_reads(monkeypatch):
    reads = []
    real = ingest_module._read_bound_span

    def read(path, fd, start, end):
        reads.append((start, end))
        return real(path, fd, start, end)
    monkeypatch.setattr(ingest_module, "_read_bound_span", read)
    return reads


async def passes(pump, count):
    appended = [await pump.run_pass() for _ in range(count)]
    return appended, pump._streams[SID].offset


async def texts(store):
    rows = await store.fetch_session_event_tail(SID, limit=500)
    return [row["text"] for row in rows]


async def saved_digest(store):
    position, _, _ = checkpoint.decode(await store.load_ingest_position(SID))
    return position["offset"], position["digest"]


def run(path, body):
    async def go():
        store, sessions = await fixture(path, "claude")
        pump = pump_for(store, sessions)
        try:
            return await body(store, sessions, pump)
        finally:
            for state in pump._streams.values():
                _close_stream(state)
            store.stop()
    return asyncio.run(go())


def test_line_longer_than_window_is_ingested_once_and_checkpointed(tmp_path):
    path = tmp_path / "transcript.jsonl"
    long_text = "y" * (200 * 1024)
    path.write_bytes(line("long", long_text) + line("after-1", "one") + line("after-2", "two"))

    async def body(store, sessions, pump):
        appended, offset = await passes(pump, 3)
        # Today: 0 on every pass and the offset never moves.
        assert offset == path.stat().st_size, (appended, offset)
        assert sum(appended) == 3
        assert await texts(store) == [long_text, "one", "two"]
        assert await saved_digest(store) == (offset, hashlib.sha256(path.read_bytes()).hexdigest())
        # A restart proves the saved prefix and replays nothing.
        restarted = pump_for(store, sessions)
        try:
            assert await passes(restarted, 2) == ([0, 0], offset)
            assert restarted._streams[SID].resume_reason == "resumed"
        finally:
            _close_stream(restarted._streams[SID])
        assert len(await texts(store)) == 3

    run(path, body)


def test_window_ending_on_a_newline_reads_exactly_as_before(tmp_path, monkeypatch):
    path = tmp_path / "transcript.jsonl"
    first, second = pad_to("edge", WINDOW), line("next", "next")
    path.write_bytes(first + second)
    reads = record_reads(monkeypatch)

    async def body(store, sessions, pump):
        assert await passes(pump, 1) == ([1], WINDOW)
        assert await passes(pump, 1) == ([1], WINDOW + len(second))

    run(path, body)
    assert reads == [(0, WINDOW), (WINDOW, WINDOW + len(second))]


def test_partial_last_line_waits_without_growing_past_eof(tmp_path, monkeypatch):
    path = tmp_path / "transcript.jsonl"
    head, tail = line("head", "head"), line("long", "z" * (200 * 1024))
    path.write_bytes(head + tail[:-1000])
    reads = record_reads(monkeypatch)

    async def body(store, sessions, pump):
        assert await passes(pump, 3) == ([1, 0, 0], len(head))
        size = path.stat().st_size
        assert reads and all(end <= size for _, end in reads)
        with path.open("ab") as target:
            target.write(tail[-1000:])
        assert await passes(pump, 2) == ([1, 0], path.stat().st_size)
        assert await texts(store) == ["head", "z" * (200 * 1024)]

    run(path, body)


def test_line_over_the_cap_is_dropped_like_an_unparseable_record(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(ingest_module, "MAX_LINE_READ_BYTES", 4 * WINDOW)
    caplog.set_level(logging.ERROR, logger="chat_streamd_v2.ingest")
    path = tmp_path / "transcript.jsonl"
    before, huge, after = line("before", "before"), line("huge", "h" * (600 * 1024)), line("after", "after")
    path.write_bytes(before + huge[:-1])
    reads = record_reads(monkeypatch)

    async def body(store, sessions, pump):
        # Over the cap with no newline yet: waits, and no read exceeds the cap.
        assert await passes(pump, 3) == ([1, 0, 0], len(before))
        assert max(end - start for start, end in reads) <= 4 * WINDOW
        with path.open("ab") as target:
            target.write(huge[-1:] + after)
        appended, offset = await passes(pump, 3)
        assert (sum(appended), offset) == (1, path.stat().st_size)
        assert await texts(store) == ["before", "after"]
        assert await saved_digest(store) == (offset, hashlib.sha256(path.read_bytes()).hexdigest())
        restarted = pump_for(store, sessions)
        try:
            assert await passes(restarted, 1) == ([0], offset)
            assert restarted._streams[SID].resume_reason == "resumed"
        finally:
            _close_stream(restarted._streams[SID])

    run(path, body)
    dropped = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ingest_line_dropped ")]
    assert dropped == [f"ingest_line_dropped sid={SID} offset={len(before)} bytes={len(huge)} reason=over_line_cap"]
