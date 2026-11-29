"""Preview source identity and history lifecycle generation on the public socket."""

from tests.contract.harness import event_stamp, unique


def _wait_record(client, seat, start, record):
    return client.event(seat.stream_id, start=start,
                        match=lambda event: event_stamp(event) == (record["uuid"], 0),
                        description=f"provider record {record['uuid']}")


def _summary_snapshot(chat):
    client = chat.client()
    assert client.receive().body["type"] == "welcome"
    reply = client.call("hello", subscribe={"include_subagents": True, "events_mode": "summary"})
    assert reply["type"] == "hello", reply
    snapshot = client.receive().body
    assert snapshot["type"] == "snapshot", snapshot
    return client, snapshot


def _row(sessions, stream_id):
    return next(row for row in sessions if row["stream_id"] == stream_id)


def _inventory_source(client, stream_id, start, expected):
    frame = client.until(
        lambda body: body.get("type") == "session.inventory"
        and any(row["stream_id"] == stream_id and row.get("summary_source_event") == expected
                for row in body["sessions"]),
        start=start, description=f"session.inventory source {expected}",
    )
    return _row(frame.body["sessions"], stream_id)


def test_inventory_and_snapshot_report_same_summary_source_identity(chat):
    chat.start()
    client = chat.client()
    snapshot = client.subscribe()
    assert snapshot["capabilities"]["summary_source_event"] is True
    seat = chat.spawn(client, unique("preview"))
    text = unique("same words")
    first = seat.record("user", text)
    start = len(client.frames)
    seat.append(first)
    first_event = _wait_record(client, seat, start, first)
    expected = {"daemon_seq": first_event["daemon_seq"]}
    # The preview advances before its chat.event is broadcast.
    listed = client.call("list_sessions")
    assert listed["type"] == "list_sessions.ok", listed
    assert _row(listed["active"], seat.stream_id).get("summary_source_event") == expected, (
        "C13 list_sessions summary source differs from its durable event")
    summary_client, summary = _summary_snapshot(chat)
    assert _row(summary["sessions"], seat.stream_id).get("summary_source_event") == expected, (
        "C13 summary-mode snapshot source differs from its durable event")
    _inventory_source(client, seat.stream_id, start, expected)

    # Same words from a new durable event: only the identity changes.
    repeat = seat.record("user", text)
    start = len(client.frames)
    seat.append(repeat)
    repeat_event = _wait_record(client, seat, start, repeat)
    assert repeat_event["daemon_seq"] > first_event["daemon_seq"]
    updated = {"daemon_seq": repeat_event["daemon_seq"]}
    row = _inventory_source(client, seat.stream_id, start, updated)
    assert row["last_text"] == text
    summary_row = _inventory_source(summary_client, seat.stream_id, 0, updated)
    assert "_last_message_seq" not in summary_row and summary_row["last_text"] == text


def test_history_reply_carries_selected_generation_after_same_stream_reopens(chat):
    chat.start()
    client = chat.client()
    snapshot = client.subscribe()
    assert snapshot["capabilities"]["history_session_generation"] is True
    name = unique("generation")
    seat = chat.spawn(client, name)
    records = [seat.record("user", unique("row")) for _ in range(3)]
    start = len(client.frames)
    seat.append(*records)
    _wait_record(client, seat, start, records[-1])

    cases = {"chunked": {"limit": 3, "chunk_limit": 1}, "direct": {"limit": 3, "chunk_limit": 0},
             "zero": {"limit": 0, "chunk_limit": 0}, "zero_chunked": {"limit": 0, "chunk_limit": 1}}
    replies = {label: client.history(seat.stream_id, **fields) for label, fields in cases.items()}
    assert [frame.body["type"] for frame in replies["chunked"]] == [
        *["request_stream_events.chunk"] * 3, "request_stream_events.ok"]
    for label, frames in replies.items():
        assert {frame.body.get("session_generation") for frame in frames} == {seat.generation}, (
            "C14 history frame lost its lifecycle generation", label)
        assert len({frame.body["request_id"] for frame in frames}) == 1

    assert chat.close_seat(client, seat)["type"] == "close.ok"
    reopened = chat.spawn(client, name)
    assert reopened.generation != seat.generation
    fresh = client.history(reopened.stream_id, limit=3, chunk_limit=1)
    assert {frame.body.get("session_generation") for frame in fresh} == {reopened.generation}, (
        "C14 history after reopen carried the earlier generation")
    earlier = {event["daemon_seq"] for frame in replies["chunked"] for event in frame.body["events"]}
    assert len(earlier) == 3
    assert earlier.isdisjoint(event["daemon_seq"] for frame in fresh for event in frame.body["events"])
