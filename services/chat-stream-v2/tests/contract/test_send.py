"""Delivery and receipt contracts through ordinary client send requests."""

import json
import os
import signal
import shutil
import sys

import pytest
from websockets.exceptions import ConnectionClosed

from tests.contract.harness import (
    event_stamp, expect_landed, observed, read_records, unique,
)
from tests.soak.restart_matrix import LOCAL_HOST, SERVICE_DIR


def test_c3_send_lands_once(chat):
    """C3: docs/chat_protocol.md independent client walkthrough; comms.py:2017-2068."""
    chat.start()
    client = chat.client()
    client.subscribe()
    seat = chat.spawn(client, unique("delivery"))
    request_id, optimistic_id, text = unique("send"), unique("optimistic"), unique("message")
    before = chat.inputs(seat)
    start = len(client.frames)
    reply = client.call("send", request_id=request_id, optimistic_id=optimistic_id,
                        to_stream_id=seat.stream_id, text=text)

    assert reply.get("submission_confirmed") is True, ("C3 send reply lost confirmation", reply)
    expect_landed(reply, seat.stream_id, request_id)
    assert [item["text"] for item in chat.inputs(seat)[len(before):]] == [text], (
        "C3 send produced a different number of provider inputs"
    )
    records = read_records(seat.transcript)
    assert [record["message"]["content"] for record in records] == [text], records
    event = client.event(seat.stream_id, start=start, match=lambda event: event["kind"] == "USER",
                         description="C3 durable USER event")
    assert (event["text"], event_stamp(event)) == (text, (records[0]["uuid"], 0)), event
    assert (event["request_id"], event["optimistic_id"], event["receipt_id"]) == (
        request_id, optimistic_id, reply["receipt_id"],
    ), "C3 durable USER was not attributed to this send"


def test_send_records_reply_in_daemon_latency_window(chat):
    # Close the diagnostic window on the first send in this disposable process.
    # There is no public knob for the reporting interval.
    (chat.daemon.root / "sitecustomize.py").write_text(
        "from importlib.util import find_spec\n"
        "if find_spec('send_timing') is not None:\n"
        "    import send_timing\n"
        "    send_timing.SUMMARY_INTERVAL_S = 0\n",
        encoding="utf-8",
    )
    chat.daemon.extra_env["PYTHONPATH"] = os.pathsep.join(map(str, (chat.daemon.root, SERVICE_DIR)))
    chat.start()
    client = chat.client()
    client.subscribe()
    seat = chat.spawn(client, unique("timed"))
    request_id = unique("send")
    reply = client.call("send", request_id=request_id, to_stream_id=seat.stream_id,
                        text=unique("message"))
    expect_landed(reply, seat.stream_id, request_id)

    windows = [json.loads(line.split("send_latency ", 1)[1])
               for line in chat.daemon.logpath.read_text().splitlines()
               if " send_latency " in line]
    assert len(windows) == 1, windows
    assert windows[0]["attempts"] == 1
    assert windows[0]["reply_p95_ms"] is not None


def _receipt(client, seat, request_id):
    reply = client.call("send.receipt.get", request_id=request_id, to_stream_id=seat.stream_id)
    assert reply["type"] == "send.receipt.get.ok", reply
    return reply["receipts"][0] if reply["found"] else None


def _wait_user(client, seat, start, text):
    return client.event(seat.stream_id, start=start,
                        match=lambda event: (event["kind"], event["text"]) == ("USER", text),
                        description=f"durable USER on {seat.stream_id}")


def _input_texts(chat, seat):
    return [record["text"] for record in chat.inputs(seat)]


def test_busy_lane_send_lands_once(chat):
    (chat.control / "mode").write_text("busy_user", encoding="utf-8")
    chat.start()
    client = chat.client()
    client.subscribe()
    seat = chat.spawn(client, unique("busy"))
    token = chat.token(seat)
    request_id, optimistic_id, text = unique("send"), unique("optimistic"), unique("message")
    start = len(client.frames)
    client.send({"type": "send", "request_id": request_id, "optimistic_id": optimistic_id,
                 "to_stream_id": seat.stream_id, "text": text})
    lane_read = client.call("work_lanes.list", from_stream_id=seat.stream_id, stream_token=token)
    assert lane_read["type"] == "work_lanes.list.ok", lane_read
    reply = client.wait_reply(request_id, start=start)
    expect_landed(reply, seat.stream_id, request_id)
    assert reply.get("provider_queued") is True, reply

    event = _wait_user(client, seat, start, text)
    assert (event["request_id"], event["optimistic_id"], event["receipt_id"]) == (
        request_id, optimistic_id, reply["receipt_id"],
    )

    def user_history():
        return [item["daemon_seq"] for frame in client.history(seat.stream_id, limit=20, chunk_limit=20)
                for item in frame.body["events"]
                if item["kind"] == "USER" and item["text"] == text]

    assert user_history() == [event["daemon_seq"]]
    receipt = _receipt(client, seat, request_id)
    assert receipt is not None
    assert (receipt["to_stream_id"], receipt["request_id"], receipt["receipt_id"]) == (
        seat.stream_id, request_id, reply["receipt_id"],
    )
    assert (receipt["state"], receipt["submission_confirmed"], receipt["attempts"]) == ("landed", True, 1)

    chat.release_user()
    client.event(seat.stream_id, start=start,
                 match=lambda item: (item["kind"], item["text"]) == ("ASSIST_TEXT", "Held turn finished"),
                 description="the busy turn finished")
    assert user_history() == [event["daemon_seq"]]
    assert [item["daemon_seq"] for item in client.events_since(seat.stream_id, start)
            if (item["kind"], item["text"]) == ("USER", text)] == [event["daemon_seq"]]
    assert _receipt(client, seat, request_id) == receipt
    assert _input_texts(chat, seat) == [text]
    assert [frame.body for frame in client.frames[start:] if frame.body["type"] == "send.result"
            and frame.body.get("request_id") == request_id] == [reply]


def test_c4_overlapping_send_and_disconnected_initiator(chat):
    """C4: server.py:1851-1856,5609-5643; comms.py:2281-2347; store.py:6468-6541."""
    _c4_disconnected_send(chat, late_user=False)


def test_c4_user_arrives_after_pending_receipt(chat):
    """A real disposable daemon must settle a detached send after late transcript proof."""
    _c4_disconnected_send(chat, late_user=True)


def test_c4_exact_then_rotated_replay_before_user(chat):
    """The exact replay must preserve the original attempt for a later rotated replay."""
    _c4_disconnected_send(chat, late_user=True, exact_first=True)


def _c4_disconnected_send(chat, *, late_user, exact_first=False):
    chat.start()
    initiating, retrying, observer = (chat.client() for _ in range(3))
    for client in (initiating, retrying, observer):
        client.subscribe()
    chat.hold_user()
    seat = chat.spawn(initiating, unique("overlap"))
    first_id, second_id, text = unique("send"), unique("send"), unique("same-body")
    payload = {"type": "send", "to_stream_id": seat.stream_id,
               "optimistic_id": unique("optimistic"), "text": text}
    fields = {key: value for key, value in payload.items() if key != "type"}
    initiating.send({**payload, "request_id": first_id})
    chat.wait_for_input(seat, text)
    claimed = _receipt(observer, seat, first_id)
    assert claimed["state"] == "accepted" and claimed["attempts"] == 0, claimed

    def replay_pending():
        # The provider holds the transcript until this durable receipt is visible.
        pending = observed(lambda: _receipt(observer, seat, first_id),
                           lambda receipt: receipt["delivery"] == "committed_pending_proof",
                           description="detached send committed its pending receipt", timeout=5)
        assert (pending["state"], pending["submission_confirmed"]) == ("accepted", False), pending
        assert not read_records(seat.transcript)
        same_request = observer.call("send", request_id=first_id, **fields)
        assert same_request["coalesced"] is True and same_request["receipt_id"] == claimed["receipt_id"]
        assert same_request["delivery"] == "committed_pending_proof" and _input_texts(chat, seat) == [text]
        return pending

    if exact_first:
        pending = replay_pending()
    retry_start = len(retrying.frames)
    retrying.send({**payload, "request_id": second_id})
    rotated = observed(lambda: _receipt(observer, seat, second_id), bool,
                       description="overlapping request receipt", timeout=2)
    assert rotated["request_id"] == second_id
    assert rotated.get("reason") == f"coalesced_replay:{first_id}", (
        "C4 overlapping physical request did not coalesce", rotated,
    )
    duplicate = retrying.wait_reply(second_id, start=retry_start)
    assert duplicate["type"] == "send.result" and duplicate["coalesced"] is True, duplicate
    assert duplicate["to_stream_id"] == seat.stream_id
    assert duplicate["receipt_id"] == claimed["receipt_id"]
    assert _input_texts(chat, seat) == [text]
    initiating.close()

    start = len(observer.frames)
    if late_user and not exact_first:
        pending = replay_pending()
    chat.release_user()
    first = _wait_user(observer, seat, start, text)
    landed = observed(lambda: _receipt(observer, seat, first_id),
                      lambda receipt: receipt is not None and receipt["state"] == "landed",
                      description="landed receipt after initiating client disconnected", timeout=5)
    assert landed["request_id"] == first_id and landed["submission_confirmed"] is True, landed
    assert landed["receipt_id"] == claimed["receipt_id"], landed
    if late_user:
        assert landed["attempts"] == pending["attempts"] > 0, landed
    reconnected = chat.client()
    reconnected.subscribe()
    replay = reconnected.call("send", request_id=first_id, **fields)
    expect_landed(replay, seat.stream_id, first_id)
    assert replay["coalesced"] is True and replay["receipt_id"] == landed["receipt_id"], replay
    assert _receipt(observer, seat, first_id)["receipt_id"] == landed["receipt_id"]
    assert _input_texts(chat, seat) == [text]

    independent_id = unique("send")
    start = len(observer.frames)
    independent = reconnected.call("send", request_id=independent_id,
                                   **{**fields, "optimistic_id": unique("optimistic")})
    expect_landed(independent, seat.stream_id, independent_id)
    assert independent["receipt_id"] != landed["receipt_id"]
    second = _wait_user(observer, seat, start, text)
    assert second["daemon_seq"] > first["daemon_seq"] and event_stamp(second) != event_stamp(first)
    assert _input_texts(chat, seat) == [text, text]
    assert retrying.call("ping")["type"] == "pong"
    assert sum(frame.body.get("request_id") == second_id for frame in retrying.frames[retry_start:]) == 1


def _shift_linux_ps(chat):
    if not sys.platform.startswith("linux"):
        return
    root = chat.daemon.root
    shim = root / "ps"
    real_ps = shutil.which("ps", path=chat.daemon.env()["PATH"])
    assert real_ps, "ps shift: real ps unavailable"
    shim.write_text(f"""#!{sys.executable}
import datetime, fcntl, json, os, pathlib, subprocess, sys
args = sys.argv[1:]
real = {real_ps!r}
if len(args) != 5 or args[:2] != ['-ww', '-p'] or args[3:] != ['-o', 'pid=,uid=,lstart=,command=']:
    os.execv(real, [real, *args])
p = subprocess.run([real, *args], capture_output=True)
if p.returncode:
    sys.stdout.buffer.write(p.stdout); sys.stderr.buffer.write(p.stderr); sys.exit(p.returncode)
fields = p.stdout.decode().strip().split(None, 7)
if len(fields) != 8:
    sys.stdout.buffer.write(p.stdout); sys.exit(0)
pid = args[2]
path = pathlib.Path({str(root)!r}) / ('ps-shift-' + pid)
birth = [pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
         int(pathlib.Path('/proc/' + pid + '/stat').read_text().rsplit(')', 1)[1].split()[19])]
with path.open('a+') as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    log.seek(0); lines = log.read().splitlines()
    if not lines:
        start = ' '.join(fields[2:7]); phase = 'capture'
    else:
        first = json.loads(lines[0]); start = first['start']; phase = 'shift'
        if birth != first['birth']:
            sys.stderr.write('ps shift: birth changed'); sys.exit(1)
        shifted = datetime.datetime.strptime(start, '%a %b %d %H:%M:%S %Y') + datetime.timedelta(seconds=60)
        fields[2:7] = shifted.strftime('%a %b %d %H:%M:%S %Y').split()
    log.seek(0, 2); log.write(json.dumps(dict(phase=phase, start=start, rendered=' '.join(fields[2:7]), birth=birth)) + '\\n'); log.flush()
sys.stdout.write(' '.join(fields) + '\\n')
""", encoding="utf-8")
    shim.chmod(0o755)
    chat.daemon.extra_env["PATH"] = os.pathsep.join((str(root), chat.daemon.env()["PATH"]))


def _prove_ps_shift(chat, client, seat, record_property):
    if not sys.platform.startswith("linux"):
        return
    binding = chat.inspect(client, seat.stream_id, event_tail=0)["session"]["observer_binding"]
    path = chat.daemon.root / ("ps-shift-" + str(binding["pane_pid"]))
    records = observed(lambda: [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else [],
                       lambda rows: len(rows) >= 2, description="shifted ps before send", timeout=5)
    assert records[0]["phase"] == "capture" and records[0]["start"] == " ".join(binding["pane_started_at"].split()), (
        "ps shift: spawn capture was not first exact-form observation", records, binding)
    assert (records[1]["phase"] == "shift" and records[1]["birth"] == records[0]["birth"]
            and records[1]["rendered"] != records[0]["rendered"]), (
        "ps shift: no stable-birth shifted observation before first ingest", records)
    record_property("ps_shift_" + seat.name, json.dumps(records[:2]))


def test_c5_honest_send_failure(chat, record_property):
    """C5: comms.py:1118-1161,2017-2077,2216-2253; docs/chat_protocol.md send receipt guidance."""
    _shift_linux_ps(chat)
    chat.start()
    client = chat.client()
    client.subscribe()
    closed = chat.spawn(client, unique("closed"))
    _prove_ps_shift(chat, client, closed, record_property)
    assert chat.close_seat(client, closed)["type"] == "close.ok"
    chat.hold_user()
    held = chat.spawn(client, unique("withheld"))
    _prove_ps_shift(chat, client, held, record_property)
    before = [chat.inputs(seat) for seat in (closed, held)]

    for target in (closed.stream_id, f"{LOCAL_HOST}:{unique('unknown')}"):
        error = client.call("send", to_stream_id=target, text=unique("refused"))
        assert (error["type"], error.get("error_code")) == ("send.error", "unknown_session"), (
            "C5 inactive destination did not report unknown_session", error,
        )
        assert [chat.inputs(seat) for seat in (closed, held)] == before

    request_id, text = unique("send"), unique("no-proof")
    start = len(client.frames)
    result = client.call("send", request_id=request_id, to_stream_id=held.stream_id, text=text, timeout=6)
    assert (result["type"], result["request_id"], result.get("to_stream_id")) == (
        "send.result", request_id, held.stream_id,
    ), result
    assert (result.get("delivery"), result.get("submission_confirmed"),
            result.get("do_not_resubmit")) == ("committed_pending_proof", False, True), (
        "C5 send was not honestly marked unconfirmed", result,
    )
    assert _input_texts(chat, held) == [text]
    pane = chat.namespace.run("capture-pane", "-p", "-t", f"={held.name}:")
    assert pane.returncode == 0 and "❯" in pane.stdout and text not in pane.stdout
    assert not any(event["text"] == text for event in client.events_since(held.stream_id, start))
    chat.release_user()
    _wait_user(client, held, start, text)
    assert _input_texts(chat, held) == [text]


def test_c9_send_receipts_across_restart(chat, record_property):
    """C9: docs/restart-continuity.md send cancellation; comms.py:2179-2181,2324-2347."""
    _shift_linux_ps(chat)
    chat.start()
    client = chat.client()
    client.subscribe()
    landed = chat.spawn(client, unique("acknowledged"))
    _prove_ps_shift(chat, client, landed, record_property)
    old_id, text = unique("send"), unique("landed")
    payload = {"to_stream_id": landed.stream_id, "text": text, "optimistic_id": unique("optimistic")}
    acknowledged = client.call("send", request_id=old_id, **payload)
    expect_landed(acknowledged, landed.stream_id, old_id)
    assert _input_texts(chat, landed) == [text]
    client.close()
    assert chat.daemon.stop(signal.SIGTERM)["rc"] == 0
    chat.start()
    client = chat.client()
    client.subscribe()
    replay = client.call("send", request_id=old_id, **payload)
    assert replay.get("delivery") == "landed", ("C9 acknowledged replay lost its landed state", replay)
    expect_landed(replay, landed.stream_id, old_id)
    assert replay["coalesced"] is True and replay["receipt_id"] == acknowledged["receipt_id"], (
        "C9 acknowledged receipt was not preserved", replay,
    )
    assert _input_texts(chat, landed) == [text]

    chat.hold_user()
    held = chat.spawn(client, unique("interrupted"))
    _prove_ps_shift(chat, client, held, record_property)
    held_id, text = unique("send"), unique("interrupted")
    payload = {"to_stream_id": held.stream_id, "text": text, "optimistic_id": unique("optimistic")}
    start = len(client.frames)
    client.send({"type": "send", "request_id": held_id, **payload})
    assert [record["text"] for record in chat.wait_for_input(held, text)] == [text]
    assert chat.daemon.stop(signal.SIGKILL)["rc"] == -signal.SIGKILL
    with pytest.raises(ConnectionClosed):
        client.wait_reply(held_id, start=start, timeout=2)
    chat.start()
    client = chat.client()
    client.subscribe()

    start = len(client.frames)
    replay = client.call("send", request_id=held_id, **payload)
    assert replay["type"] == "send.result" and replay["to_stream_id"] == held.stream_id, replay
    assert replay["delivery"] in {"accepted", "committed_pending_proof"}, replay
    assert replay["submission_confirmed"] is False and replay["do_not_resubmit"] is True, replay
    assert _input_texts(chat, held) == [text]
    chat.release_user()
    _wait_user(client, held, start, text)
    assert _input_texts(chat, held) == [text]
