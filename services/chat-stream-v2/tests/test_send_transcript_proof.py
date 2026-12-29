"""S2 PR 2: Claude and Codex sends prove from the transcript, not the pane.

Queue map (a), the 0.8 s bound (b), late-enqueue promotion, the PR 1 probe
cases, and amendment 2's ingest-hint and proof-signal conditions.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

import comms as comms_module
from commit_wake import ProofWake
from comms import Comms
import ingest as ingest_module
from ingest import Ingest, IngestConfig, _StreamIngest, append_ingested_event
from queue_map import QueueMap
from test_send_idempotency_dedupe import _append_legacy_mirror
from test_send_semantics import HOST, NAME, FakeTmux, _new_comms
import tmux_transport

STREAM = f"{HOST}:{NAME}"
SENDER = "fixture:sender"


def wire(request_id: str, body: str, sender: str = SENDER) -> str:
    return f"[from {sender}] [send:{request_id}]\n{body}"


def enqueue(content: str) -> dict:
    return {"type": "queue-operation", "operation": "enqueue",
            "timestamp": "2026-11-29T08:00:00Z", "content": content}


def bare_ingest(sessions=None, host: str = HOST) -> Ingest:
    return Ingest(None, sessions, None, None, local_host=host, recent_limit=1,
                  config=IngestConfig(first_delay_s=0, interval_s=0.05))


class SilentTmux(FakeTmux):
    """Claude mid-turn: the paste leaves no pane evidence at all."""

    def __init__(self) -> None:
        super().__init__(submit_on_paste=False)
        self.captures = 0
        self.on_paste = None
        self.cleanup = None

    async def capture(self, name: str) -> str:
        self.captures += 1
        return await super().capture(name)

    async def paste(self, name: str, text: str, *, on_enter=None) -> None:
        await super().paste(name, text)
        if self.on_paste is not None:
            self.on_paste(text)
        if on_enter is not None:
            on_enter(comms_module.time.monotonic())
        if self.cleanup is not None:
            self.cleanup()


def _send(comms: Comms, request_id: str, body: str, **extra) -> dict:
    return {"stream_id": STREAM, "message": body, "request_id": request_id, **extra}


# -- (a) queue map ---------------------------------------------------------

def test_enqueue_through_ingest_proves_the_send_queued_and_stores_nothing(tmp_path):
    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        ingest = bare_ingest(sessions)
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        st = _StreamIngest(replay_complete=True)
        tmux.on_paste = lambda text: ingest._take_queue_records(STREAM, st, [enqueue(text)], [len(text)])
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            started = time.monotonic()
            result = await comms.send(_send(comms, "send-queued-one", "mid-turn work"))
            assert time.monotonic() - started < comms_module.TRANSCRIPT_PROOF_BOUND_S
            assert result["delivery"] == "landed" and result["provider_queued"] is True
            receipt = await store.get_send_receipt(STREAM, "send-queued-one")
            assert receipt["state"] == "landed" and receipt["reason"] == "provider_queued"
            assert await store.fetch_session_event_watermark(STREAM) == 0  # nothing stored
            assert tmux.captures == 0 and len(tmux.pastes) == 1 and tmux.enters == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_same_text_twice_needs_two_entries():
    queue = QueueMap()
    snapshot = queue.snapshot(STREAM)
    queue.add(STREAM, "same words")
    assert queue.claim(STREAM, "same words", snapshot) is True
    assert queue.claim(STREAM, "same words", snapshot) is False
    queue.add(STREAM, "same words")
    assert queue.claim(STREAM, "same words", snapshot) is True


def test_an_entry_from_before_the_paste_proves_nothing():
    queue = QueueMap()
    queue.add(STREAM, wire("send-a", "body"))
    snapshot = queue.snapshot(STREAM)  # taken just before this send's paste
    assert queue.claim(STREAM, wire("send-a", "body"), snapshot) is False
    queue.add(STREAM, wire("send-a", "body"))
    assert queue.claim(STREAM, wire("send-a", "body"), snapshot) is True


def test_one_merged_enqueue_with_two_markers_proves_both():
    queue = QueueMap()
    snapshot = queue.snapshot(STREAM)
    queue.add(STREAM, wire("send-a", "first") + "\n" + wire("send-b", "second"))
    assert queue.claim(STREAM, wire("send-a", "first"), snapshot) is True
    assert queue.claim(STREAM, wire("send-b", "second"), snapshot) is True
    assert queue.claim(STREAM, wire("send-a", "first"), snapshot) is False


def test_queue_map_order_is_the_ingest_counter_then_fifo():
    queue = QueueMap()
    first = queue.snapshot(STREAM)
    queue.add(STREAM, "repeat")
    second = queue.snapshot(STREAM)
    queue.add(STREAM, "repeat")
    # The later send may use only the entry ingested after its own snapshot.
    assert queue.claim(STREAM, "repeat", second) is True
    assert queue.claim(STREAM, "repeat", second) is False
    assert queue.claim(STREAM, "repeat", first) is True
    # A quoted marker inside a body is not a delivery header.
    queue.add(STREAM, "see [from x] [send:send-q] in prose")
    assert queue.claim(STREAM, wire("send-q", "anything"), first) is False


def test_a_capped_reread_hands_each_enqueue_over_once():
    ingest = bare_ingest()
    st = _StreamIngest(replay_complete=True)
    records = [enqueue("first"), {"type": "user"}, enqueue("second")]
    ingest._take_queue_records(STREAM, st, records[:2], [10, 20])  # a capped read
    ingest._take_queue_records(STREAM, st, records, [10, 20, 30])  # the re-read
    queue = ingest.queue_map
    assert [queue.claim(STREAM, text, 0) for text in ("first", "first", "second")] == [True, False, True]


def test_rotation_forgets_entries():
    queue = QueueMap()
    snapshot = queue.snapshot(STREAM)
    queue.add(STREAM, "old generation")
    queue.forget(STREAM)
    assert queue.claim(STREAM, "old generation", snapshot) is False


# -- (b) bound and late promotion -------------------------------------------

def record_hint_deadlines(ingest, monkeypatch):
    deadlines = []
    hint = ingest.hint

    def record_hint(stream_id, generation, deadline):
        deadlines.append(deadline)
        return hint(stream_id, generation, deadline)

    monkeypatch.setattr(ingest, "hint", record_hint)
    return deadlines


@pytest.mark.parametrize("claim_delay", [0.688, 1.0], ids=["688ms-claim", "over-bound-claim"])
def test_slow_claim_leaves_time_for_queue_proof_after_enter(tmp_path, monkeypatch, claim_delay):
    async def go():
        now = 10.0
        enter_at = record_at = None
        monkeypatch.setattr(comms_module, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        ingest = bare_ingest(sessions)
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        deadlines = record_hint_deadlines(ingest, monkeypatch)
        claim = store.claim_or_coalesce_send

        async def delayed_claim(**kwargs):
            nonlocal now
            result = await claim(**kwargs)
            now += claim_delay
            return result

        def after_enter(_text):
            nonlocal now, enter_at, record_at
            now += 0.125  # Paste and Enter also take time after the claim.
            enter_at = now
            record_at = now + 0.4375

        def delayed_cleanup():
            nonlocal now
            now += 0.125

        async def wait_for_record(stream_id, seen, timeout):
            nonlocal now
            # Advance only as far as the current proof wait allows.
            now = min(now + timeout, record_at)
            if now == record_at:
                ingest.queue_map.add(stream_id, tmux.pastes[0])
                return seen + 1
            return seen

        monkeypatch.setattr(store, "claim_or_coalesce_send", delayed_claim)
        monkeypatch.setattr(ingest.proof_wake, "wait", wait_for_record)
        tmux.on_paste = after_enter
        tmux.cleanup = delayed_cleanup
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, "send-slow-claim", "queued work"))
            assert result["delivery"] == "landed"
            assert result["submission_confirmed"] is True
            assert len(tmux.pastes) == 1 and tmux.enters == 0
            assert deadlines == [enter_at + 0.5]
        finally:
            store.stop()
    asyncio.run(go())


def test_fast_claim_keeps_the_send_start_proof_deadline(tmp_path, monkeypatch):
    async def go():
        now = 10.0
        monkeypatch.setattr(comms_module, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        ingest = bare_ingest(sessions)
        comms.ingest, comms.queue_map = ingest, ingest.queue_map
        deadlines = record_hint_deadlines(ingest, monkeypatch)

        def after_enter(text):
            nonlocal now
            now = 10.125
            ingest.queue_map.add(STREAM, text)

        tmux.on_paste = after_enter
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, "send-fast-claim", "queued work"))
            assert result["delivery"] == "landed"
            assert deadlines == [10.8]
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("case", ["send-cleanup-error", "tell-cleanup-error", "enter-error"])
def test_paste_error_releases_watch_without_a_second_paste(tmp_path, monkeypatch, case):
    async def go():
        now = 10.0
        clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
        monkeypatch.setattr(comms_module, "time", clock)
        monkeypatch.setattr(tmux_transport, "time", clock, raising=False)
        monkeypatch.setattr(tmux_transport, "POLL_INTERVAL_S", 0)
        tmux = tmux_transport.Tmux()
        commands, proofs = [], []
        build_proof = comms_module._TranscriptProof
        enter_failed = case == "enter-error"

        async def run(command, *args):
            nonlocal now
            commands.append(command)
            if command == "send-keys":
                assert args[-1] == "Enter"
                now = 11.0
                return int(enter_failed), ""
            return 0, "0 %1"

        def unlink(*, missing_ok):
            nonlocal now
            now = 11.125
            if not enter_failed:
                raise OSError("paste file cleanup failed")

        def record_proof(**kwargs):
            proof = build_proof(**kwargs)
            proofs.append(proof)
            return proof

        monkeypatch.setattr(tmux, "run", run)
        monkeypatch.setattr(tmux_transport, "_write_local_paste_file", lambda _data: "paste-fixture")
        monkeypatch.setattr(tmux_transport, "Path", lambda _path: SimpleNamespace(unlink=unlink))
        monkeypatch.setattr(comms_module, "_TranscriptProof", record_proof)
        comms, store, sessions = _new_comms(tmux, tmp_path)
        ingest = bare_ingest(sessions)
        comms.ingest, comms.queue_map = ingest, ingest.queue_map
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            if case == "tell-cleanup-error":
                with pytest.raises(OSError, match="paste file cleanup failed"):
                    await comms.tell({"stream_id": STREAM, "message": "tell work"})
            else:
                result = await comms.send(_send(comms, "send-paste-error", "queued work"))
                assert result["delivery"] == "committed_pending_proof"
                assert result["submission_confirmed"] is False
                assert result["reason"] == ("enter_failed" if enter_failed else "body_maybe_pasted")
            assert commands.count("paste-buffer") == commands.count("send-keys") == 1
            assert not ingest.queue_map._watched
            [proof] = proofs
            assert proof.deadline == (10.8 if enter_failed else 11.5)
        finally:
            store.stop()
    asyncio.run(go())


def test_no_proof_answers_committed_pending_proof_at_the_bound(tmp_path):
    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.ingest, comms.queue_map, comms.proof_wake = bare_ingest(sessions), QueueMap(), ProofWake()
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            started = time.monotonic()
            result = await comms.send(_send(comms, "send-unproven", "no echo"))
            elapsed = time.monotonic() - started
            assert result["delivery"] == "committed_pending_proof"
            assert result["do_not_resubmit"] is True
            assert comms_module.TRANSCRIPT_PROOF_BOUND_S <= elapsed < comms_module.TRANSCRIPT_PROOF_BOUND_S + 0.5
            assert tmux.captures == 0 and tmux.enters == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_a_late_enqueue_promotes_the_pending_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(comms_module, "TRANSCRIPT_PROOF_BOUND_S", 0.05)

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.queue_map = QueueMap(on_unclaimed=comms.promote_queued_send)
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, "send-late", "late work"))
            assert result["delivery"] == "committed_pending_proof"
            # The enqueue lands after the bound; its header names the request.
            comms.queue_map.add(STREAM, wire("send-late", "late work"))
            await asyncio.gather(*comms._background_promotions)
            receipt = await store.get_send_receipt(STREAM, "send-late")
            assert receipt["state"] == "landed" and receipt["reason"] == "provider_queued"
            assert receipt["submission_confirmed"] is True
            assert len(tmux.pastes) == 1  # evidence only, nothing pasted again
            # A second sighting of the same enqueue appends nothing more.
            comms.queue_map.add(STREAM, wire("send-late", "late work"))
            await asyncio.gather(*comms._background_promotions)
            assert (await store.get_send_receipt(STREAM, "send-late"))["receipt_id"] == receipt["receipt_id"]
        finally:
            store.stop()
    asyncio.run(go())


def test_a_watched_send_is_not_promoted_behind_its_waiter():
    promoted = []
    queue = QueueMap(on_unclaimed=lambda sid, rid: promoted.append(rid))
    queue.watch(STREAM, wire("send-w", "x"))
    queue.add(STREAM, wire("send-w", "x"))
    assert promoted == []
    queue.unwatch(STREAM, wire("send-w", "x"))
    queue.add(STREAM, wire("send-w", "x"))
    assert promoted == ["send-w"]
    queue.add(STREAM, wire("send-r", "replayed"), live=False)  # replay never promotes
    queue.add(STREAM, "operator words")  # no header: promotes nothing (F2)
    queue.add(STREAM, wire("tell-1", "x").replace("[send:", "[tell:"))  # tells have their own path
    assert promoted == ["send-w"]


def test_a_late_no_header_enqueue_promotes_nothing(tmp_path, monkeypatch):
    """Operator and desktop wires carry no header: their receipt waits for its echo."""
    monkeypatch.setattr(comms_module, "TRANSCRIPT_PROOF_BOUND_S", 0.05)

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.queue_map = QueueMap(on_unclaimed=comms.promote_queued_send)
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, "send-bare", "late work"))
            assert result["delivery"] == "committed_pending_proof"
            comms.queue_map.add(STREAM, tmux.pastes[0])
            assert not comms._background_promotions
            receipt = await store.get_send_receipt(STREAM, "send-bare")
            assert receipt["state"] == "accepted" and receipt["delivery"] == "committed_pending_proof"
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.asyncio
async def test_late_no_header_queued_command_settles_receipt(tmp_path):
    await _check_late_queued_command(tmp_path, peer=False)


@pytest.mark.asyncio
async def test_replayed_peer_enqueue_waits_for_a_new_structured_echo(tmp_path):
    await _check_late_queued_command(tmp_path, peer=True)


async def _check_late_queued_command(tmp_path, *, peer):
    import json
    from datetime import datetime, timezone

    from test_account_pool_control import OPERATOR

    tmux = SilentTmux()
    comms, store, sessions = _new_comms(tmux, tmp_path)
    path = tmp_path / "queued.jsonl"
    request = "send-late-queue"
    body = "Follow up when the current turn ends."
    auth = {"stream_id": SENDER, "token_verified": True} if peer else OPERATOR
    fields = {"from_stream_id": SENDER} if peer else {}
    expected = wire(request, body) if peer else body
    published = []

    async def broadcast(frame):
        if frame.get("type") == "chat.event":
            published.append(frame["event"])

    ingest = Ingest(store, sessions, tmux, broadcast, local_host=HOST, recent_limit=64)
    ingest.queue_map.on_unclaimed = comms.promote_queued_send
    comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake

    def append_record(record):
        with path.open("a") as transcript:
            print(json.dumps({"sessionId": "native-queue", **record}), file=transcript)

    def now():
        return datetime.now(timezone.utc).isoformat()

    try:
        await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready", pane_pid="123",
                            claude_session_id="native-queue", jsonl_path=str(path))
        append_record({"type": "assistant", "uuid": "busy-turn", "timestamp": now(),
                       "message": {"content": [{"type": "text", "text": "Working"}], "stop_reason": None}})
        await ingest.run_pass()
        assert any(event["kind"] == "ASSIST_TEXT" for event in published)

        if peer:
            # Preserve an actual historical enqueue in the unread transcript suffix
            # before admission. A resumed reader must not promote this request.
            for state in ingest._streams.values():
                ingest_module._close_stream(state)
            append_record({**enqueue(expected), "timestamp": now()})
            ingest = Ingest(store, sessions, tmux, broadcast, local_host=HOST, recent_limit=64)
            ingest.queue_map.on_unclaimed = comms.promote_queued_send
            comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake

        started = time.monotonic()
        result = await comms.send(_send(comms, request, body, _auth_context=auth, **fields))
        assert time.monotonic() - started >= comms_module.TRANSCRIPT_PROOF_BOUND_S
        assert result["delivery"] == "committed_pending_proof"
        pending = await store.get_send_receipt(STREAM, request)
        assert (pending["delivery"], pending["reason"], pending["attempts"]) == (
            "committed_pending_proof", "submit_unconfirmed", 1,
        )
        assert tmux.pastes == [expected]

        if not peer:
            append_record({**enqueue(body), "timestamp": now()})
        await ingest.run_pass()
        if peer:
            assert ingest._streams[STREAM].resume_reason == "resumed"
            assert ingest.queue_map.snapshot(STREAM) == 1
            assert not comms._background_promotions
        assert await store.get_send_receipt(STREAM, request) == pending

        attachment = {"type": "attachment", "uuid": "queued-echo", "timestamp": now(),
                      "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": expected}}
        append_record(attachment)
        await ingest.run_pass()
        [echo] = [event for event in published if event["kind"] == "USER"]
        assert echo["raw"]["subtype"] == "queued-command"
        owner = echo.get("request_id"), echo.get("receipt_id")
        assert owner == ((None, None) if peer else (request, pending["receipt_id"]))
        receipt = await store.get_send_receipt(STREAM, request)
        assert (receipt["state"], receipt["delivery"], receipt["reason"], receipt["attempts"],
                receipt["submission_confirmed"]) == ("landed", "landed", "provider_queued", 1, True)

        append_record(attachment)
        await ingest.run_pass()
        rows = await store.submit(lambda conn: [tuple(row) for row in conn.execute(
            "SELECT reason, json_extract(meta_json, '$._input_proof.proof_event_id') "
            "FROM v2_send_receipts WHERE request_id=? AND state='landed'", (request,))])
        assert rows == [("provider_queued", None if peer else echo["daemon_seq"])]
        assert tmux.pastes == [expected]
    finally:
        for state in ingest._streams.values():
            ingest_module._close_stream(state)
        store.stop()


def test_a_no_header_entry_from_before_the_paste_proves_and_promotes_nothing(tmp_path, monkeypatch):
    """Review F2 probe: someone else's "yes" ingested after this send's claim
    and before its watch and paste; the paste itself is swallowed."""
    monkeypatch.setattr(comms_module, "TRANSCRIPT_PROOF_BOUND_S", 0.05)

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.queue_map = queue = QueueMap(on_unclaimed=comms.promote_queued_send)
        watch = queue.watch

        def other_yes_then_watch(stream_id, body):
            queue.add(stream_id, "yes")  # after this send's claim row, before its watch
            watch(stream_id, body)

        queue.watch = other_yes_then_watch
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, "send-pre", "yes"))
            await asyncio.gather(*comms._background_promotions)
            assert result["delivery"] == "committed_pending_proof"
            states = await store.submit(lambda c: [r[0] for r in c.execute(
                "SELECT state FROM v2_send_receipts WHERE request_id='send-pre' ORDER BY rowid")])
            assert "landed" not in states
        finally:
            store.stop()
    asyncio.run(go())


def test_a_replayed_entry_proves_no_send():
    queue = QueueMap()
    queue.add(STREAM, wire("send-old", "x"), live=False)
    queue.add(STREAM, "historical words", live=False)
    assert queue.claim(STREAM, wire("send-old", "x"), 0) is False
    assert queue.claim(STREAM, "historical words", 0) is False


def test_a_first_bind_counts_only_records_stamped_in_this_lifecycle(tmp_path):
    """N2 and review R1: a first bind (no checkpoint, no events for the
    lifecycle) can open an existing transcript, as a Claude resume does; only
    an enqueue stamped at or after the lifecycle's birth is live, and one with
    no timestamp is not."""
    from store import Store

    async def go():
        store = Store(":memory:")
        store.start()
        try:
            ingest = Ingest(store, None, None, None, local_host=HOST, recent_limit=1,
                            config=IngestConfig(first_delay_s=0, interval_s=0.05))
            row = {"stream_id": STREAM, "created_at": "2026-11-29T08:00:00Z", "provider": "claude"}
            st = _StreamIngest(path=str(tmp_path / "resumed.jsonl"), file_id=(1, 2),
                               session_id="resumed-session", generation="g1")
            await ingest._prepare_position(row, st, "claude", 400)
            assert st.resume_reason == "missing" and not st.replay_complete
            old = {**enqueue("yes"), "timestamp": "2026-11-28T23:59:59.500Z"}
            unstamped = {k: v for k, v in enqueue("go on").items() if k != "timestamp"}
            new = {**enqueue("continue"), "timestamp": "2026-11-29T08:00:00.250Z"}
            ingest._take_queue_records(STREAM, st, [old, unstamped, new], [100, 200, 300])
            assert ingest.queue_map.claim(STREAM, "yes", 0) is False  # the resume's history
            assert ingest.queue_map.claim(STREAM, "go on", 0) is False  # fail closed
            assert ingest.queue_map.claim(STREAM, "continue", 0) is True
        finally:
            store.stop()
    asyncio.run(go())


def test_a_restarts_catch_up_proves_no_send(tmp_path):
    """N2: with events already durable for the lifecycle (a lost checkpoint),
    the intake is a catch-up, whatever the record times."""
    from store import Store

    async def go():
        store = Store(":memory:")
        store.start()
        try:
            await store.append_session_event(
                STREAM, {"kind": "USER", "stream_id": STREAM, "text": "earlier"}, identity="prior-1", limit=50)
            ingest = Ingest(store, None, None, None, local_host=HOST, recent_limit=1,
                            config=IngestConfig(first_delay_s=0, interval_s=0.05))
            lifecycle = await store.submit(lambda c: c.execute(
                "SELECT session_created_at FROM session_event_tail WHERE stream_id=?", (STREAM,)).fetchone()[0])
            row = {"stream_id": STREAM, "created_at": lifecycle, "provider": "claude"}
            st = _StreamIngest(path=str(tmp_path / "lost.jsonl"), file_id=(1, 2),
                               session_id="lost-session", generation="g1")
            await ingest._prepare_position(row, st, "claude", 400)
            ingest._take_queue_records(STREAM, st, [{**enqueue("yes"), "timestamp": "2099-01-01T00:00:00Z"}], [100])
            assert ingest.queue_map.claim(STREAM, "yes", 0) is False
        finally:
            store.stop()
    asyncio.run(go())


def test_forget_prunes_the_stream_counter_unless_a_waiter_holds_it():
    queue = QueueMap()
    queue.add(STREAM, "a")
    queue.forget(STREAM)
    assert queue.snapshot(STREAM) == 0 and STREAM not in queue._seq
    queue.add(STREAM, "b")
    queue.watch(STREAM, "c")
    queue.forget(STREAM)
    assert queue.snapshot(STREAM) == 1  # a held snapshot stays comparable


# -- PR 1 reviewer probes (planner note 2) -----------------------------------

def test_probe_other_sender_and_other_request_do_not_prove():
    body = wire("send-p", "same body")
    for text in (wire("send-p", "same body", sender="other:sender"), wire("send-other", "same body")):
        event = {"kind": "USER", "stream_id": STREAM, "text": text, "raw": {"subtype": "queued-command"}}
        assert Comms._tail_event_matches_submission(event, STREAM, body) is False
    queue = QueueMap()
    queue.add(STREAM, wire("send-other", "same body"))
    assert queue.claim(STREAM, body, 0) is False


def test_probe_watermark_excludes_an_earlier_matching_event(tmp_path):
    async def go():
        comms, store, sessions = _new_comms(FakeTmux(), tmp_path)
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            body = wire("send-m", "watermarked")
            event = {"kind": "USER", "stream_id": STREAM, "text": body,
                     "raw": {"subtype": "queued-command"}, "timestamp": "2026-11-29T08:00:00Z"}
            seq = await store.append_session_event(STREAM, event, identity="probe-1", limit=50)
            assert seq
            assert await comms._submission_event_proven(STREAM, body, seq) is False
            assert await comms._submission_event_proven(STREAM, body, seq - 1) is True
        finally:
            store.stop()
    asyncio.run(go())


# -- remote seats keep the base pane proof (repair 3, planner diff read) --------

def _remote_fixture(tmp_path, remote_tmux):
    from test_send_semantics import FakeHosts
    comms, store, sessions = _new_comms(FakeTmux(), tmp_path, hosts=FakeHosts(FakeTmux(), remote_tmux=remote_tmux))
    ingest = bare_ingest(sessions)
    comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
    taken = []
    for owner, method in ((ingest, "hint"), (ingest.queue_map, "watch"), (ingest.queue_map, "snapshot")):
        original = getattr(owner, method)
        setattr(owner, method, lambda *a, _m=method, _o=original, **k: (taken.append(_m), _o(*a, **k))[1])
    return comms, store, sessions, taken


@pytest.mark.parametrize("mid_turn", [False, True])
def test_a_remote_claude_send_keeps_the_pane_proof(tmp_path, mid_turn):
    from test_send_semantics import REMOTE, ClaudeQueueTmux

    async def go():
        tmux = ClaudeQueueTmux() if mid_turn else FakeTmux()
        comms, store, sessions, taken = _remote_fixture(tmp_path, tmux)
        try:
            await sessions.open(REMOTE, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send({"stream_id": f"{REMOTE}:{NAME}", "message": "remote work",
                                       "request_id": f"send-remote-{mid_turn}"})
            assert result["delivery"] == "landed" and result["submission_confirmed"] is True
            assert result.get("provider_queued", False) is mid_turn
            assert taken == []  # no queue-map watch or snapshot, no ingest hint
        finally:
            store.stop()
    asyncio.run(go())


def test_a_remote_claude_tell_keeps_the_pane_proof(tmp_path):
    from test_send_semantics import REMOTE

    async def go():
        comms, store, sessions, taken = _remote_fixture(tmp_path, FakeTmux())
        try:
            await sessions.open(REMOTE, NAME, provider="claude", bootstrap_state="ready")
            reply = await comms.tell({"stream_id": f"{REMOTE}:{NAME}", "message": "remote tell"})
            assert reply["submission_confirmed"] is True, reply
            assert taken == []
        finally:
            store.stop()
    asyncio.run(go())


def test_a_remote_codex_send_keeps_the_pane_proof(tmp_path):
    from test_send_semantics import REMOTE, CodexQueueTmux

    async def go():
        comms, store, sessions, taken = _remote_fixture(tmp_path, CodexQueueTmux())
        try:
            await sessions.open(REMOTE, NAME, provider="codex", bootstrap_state="ready")
            result = await comms.send({"stream_id": f"{REMOTE}:{NAME}", "message": "remote codex work",
                                       "request_id": "send-remote-codex"})
            assert result["delivery"] == "landed" and result["submission_confirmed"] is True, result
            assert result["provider_queued"] is True
            assert taken == []
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("queue, queued", [("joins", True), ("older entry only", False), ("empty", False)])
def test_a_long_local_codex_send_says_queued_before_its_proof(tmp_path, queue, queued):
    """Codex cuts the waiting message, and its transcript has no enqueue record."""
    from test_submission_predicates import CODEX_CUT, CODEX_HEADERS, CODEX_LONG, _codex_pane

    class CutQueueTmux(FakeTmux):
        screen = _codex_pane(CODEX_HEADERS[2] + CODEX_CUT if queue == "older entry only" else "")

        async def paste(self, _name, text, *, on_enter=None):
            self.pastes.append(text)
            if queue == "joins":
                self.screen = _codex_pane(CODEX_HEADERS[2] + CODEX_CUT)
            on_enter(time.monotonic())

        async def capture(self, _name):
            return self.screen

    async def go():
        tmux = CutQueueTmux()
        tmux.screen = CutQueueTmux.screen
        comms, store, sessions = _new_comms(tmux, tmp_path)
        ingest = bare_ingest(sessions)
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        try:
            await sessions.open(HOST, NAME, provider="codex", bootstrap_state="ready")
            text = CODEX_LONG if queue == "joins" else CODEX_LONG[:-12] + " another end"
            result = await comms.send(_send(comms, "send-cut", text))
            assert tmux.pastes == [text]
            assert (result["delivery"], result["submission_confirmed"]) == ("committed_pending_proof", False), result
            assert result.get("provider_queued", False) is queued
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("mid_turn", [False, True])
def test_with_no_ingest_a_local_claude_send_keeps_the_pane_proof(tmp_path, mid_turn):
    """Review A1: under --disable-ingest no transcript is read, so the base path runs."""
    from test_send_semantics import ClaudeQueueTmux

    async def go():
        tmux = ClaudeQueueTmux() if mid_turn else FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        assert comms.ingest is None
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, f"send-no-ingest-{mid_turn}", "local work"))
            assert result["delivery"] == "landed" and result["submission_confirmed"] is True, result
            assert result.get("provider_queued", False) is mid_turn
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.asyncio
@pytest.mark.parametrize(("ingest_ready", "busy"), [
    pytest.param(False, True, id="busy-during-startup"),
    pytest.param(True, True, id="busy-after-startup"),
    pytest.param(False, False, id="direct-during-startup"),
])
async def test_send_queue_classification_across_ingest_startup(tmp_path, monkeypatch, ingest_ready, busy):
    from test_send_semantics import ClaudeQueueTmux

    tmux = ClaudeQueueTmux() if busy else FakeTmux()
    comms, store, sessions = _new_comms(tmux, tmp_path)
    ingest = bare_ingest(sessions)

    def attach_ingest():
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake

    paste = tmux.paste

    async def paste_with_ingest(name, text, *, on_enter=None):
        await paste(name, text)
        if on_enter is not None:
            on_enter(time.monotonic())
        if not ingest_ready:
            attach_ingest()
        if busy:
            ingest._take_queue_records(STREAM, _StreamIngest(replay_complete=True), [enqueue(text)], [100])

    monkeypatch.setattr(tmux, "paste", paste_with_ingest)
    try:
        await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
        if ingest_ready:
            attach_ingest()
        request_id, body = "send-ingest-startup", "work during startup"
        result = await comms.send(_send(comms, request_id, body))
        receipt = await store.get_send_receipt(STREAM, request_id)
        assert tmux.pastes == [body]
        assert (result["delivery"], result["submission_confirmed"]) == ("landed", True)
        assert (receipt["state"], receipt["attempts"]) == ("landed", 1)
        assert result.get("provider_queued", False) is busy
        landed_reasons = await store.submit(lambda db: [row[0] for row in db.execute(
            "SELECT reason FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? AND state='landed'",
            (STREAM, request_id),
        )])
        assert landed_reasons == ["provider_queued" if busy else None]
    finally:
        store.stop()


# -- the transcript path's counts, under a real ingest (repair 5) ---------------

def _counted_world(tmp_path, *, file_backed=False):
    """The round-trip journey (`test_send_round_trips`) on a local Claude seat
    read by an ingest. The seat's user record lands from another task during
    the paste, as ingest appends it, so only the send's own submits count."""
    from claude_jsonl_norm import normalize_claude_jsonl_record
    from test_send_round_trips import world

    async def build():
        from v2_runtime import iso_now

        tmux = SilentTmux()
        store, server, worker = await world(tmp_path, tmux, file_backed=file_backed)
        comms = server.comms
        ingest = bare_ingest(comms.sessions, host="host-a")
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        paste = tmux.paste

        async def paste_and_record(name, text, *, on_enter=None):
            await paste(name, text, on_enter=on_enter)
            stream_id = worker["stream_id"]
            host, session_name = stream_id.split(":", 1)
            (event,) = normalize_claude_jsonl_record(
                {"type": "user", "uuid": "echo-" + name, "timestamp": iso_now(), "message": {"content": text}},
                host=host, session_name=session_name,
            )

            async def record():
                corrected = await store.stamp_event_with_send_receipt(event)
                await store.append_session_event(stream_id, corrected, identity="echo-" + name, limit=500)

            await asyncio.ensure_future(record())
        tmux.paste = paste_and_record
        return tmux, store, server, worker
    return build


def test_a_plain_transcript_send_makes_the_counted_round_trips_and_no_capture(tmp_path, caplog):
    import json
    import logging
    from test_send_round_trips import PLAIN, counted_send

    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")

    async def go():
        tmux, store, server, worker = await _counted_world(tmp_path)()
        try:
            reply, names = await counted_send(store, server, worker)
            assert reply["type"] == "send.result" and reply["submission_confirmed"] is True, reply
            # The base path's count plus the one event-tail read that is the proof.
            assert len(names) == PLAIN + 1, "\n".join(names)
            assert names.count("Store.fetch_session_event_tail_for_proof.locals.snapshot") == 1
            # Load, paste and Enter in one paste call: no pane capture at all.
            assert tmux.captures == 0 and len(tmux.pastes) == 1
        finally:
            store.stop()
    asyncio.run(go())
    (finish,) = [json.loads(r.message.split(" ", 1)[1]) for r in caplog.records
                 if r.name == "chat_streamd_v2.store" and r.message.startswith("send_attempt ")]
    assert finish["outcome"] == "landed" and finish["proof_polls"] == 1


def test_an_operator_transcript_send_adds_the_one_tail_read(tmp_path):
    import store_call_diag
    from test_account_pool_control import OPERATOR
    from test_send_round_trips import OPERATOR_COMMS

    async def go():
        tmux, store, server, worker = await _counted_world(tmp_path, file_backed=True)()
        try:
            names: list[str] = []
            original, owner = store.submit, []

            async def submit(fn, **options):
                if owner and asyncio.current_task() is owner[0]:
                    names.append(store_call_diag.call_name(fn))
                return await original(fn, **options)
            store.submit = submit

            async def send():
                owner.append(asyncio.current_task())
                return await server.comms.send({"stream_id": worker["stream_id"], "message": "operator work",
                                                "request_id": "operator-one", "_auth_context": OPERATOR})
            reply = await asyncio.ensure_future(send())
            store.submit = original
            assert reply["submission_confirmed"] is True, reply
            assert len(names) == OPERATOR_COMMS + 1, "\n".join(names)
            assert names.count("Store.fetch_session_event_tail_for_proof.locals.snapshot") == 1
            assert tmux.captures == 0
        finally:
            store.stop()
    asyncio.run(go())


# -- Codex unchanged, other providers unchanged --------------------------------

class StaleCursorTmux(FakeTmux):
    """Review F1 probe: the pane already shows this prompt's receipt from an
    earlier turn, and this paste is swallowed."""

    def __init__(self) -> None:
        super().__init__(submit_on_paste=False)
        self.screen = "» #3 repeat me\nok\n›\n"


def test_cursor_keeps_its_baseline_so_a_stale_receipt_is_not_proof(tmp_path):
    async def go():
        tmux = StaleCursorTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await sessions.open(HOST, NAME, provider="cursor", bootstrap_state="ready")
            result = await comms.send(_send(comms, "probe-cursor", "repeat me"))
            assert result["delivery"] != "landed", result
        finally:
            store.stop()
    asyncio.run(go())


def test_codex_send_keeps_its_reset_capture_and_one_capture_after_enter(tmp_path):
    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.ingest, comms.queue_map, comms.proof_wake = bare_ingest(sessions), QueueMap(), ProofWake()
        calls = []
        native = comms._prompt_in_native_queue

        async def counted(*args, **kwargs):
            calls.append(args[1])
            return await native(*args, **kwargs)
        comms._prompt_in_native_queue = counted
        try:
            await sessions.open(HOST, NAME, provider="codex", bootstrap_state="ready")
            result = await comms.send(_send(comms, "send-codex", "codex work"))
            assert result["delivery"] == "committed_pending_proof"
            assert calls == ["codex"]
            assert tmux.captures == 2  # the reset guard before, the native queue after
        finally:
            store.stop()
    asyncio.run(go())


# -- amendment 2: hint and proof signal ----------------------------------------

class Rows:
    def __init__(self, **rows):
        self.rows = rows

    def get(self, sid):
        return self.rows.get(sid)

    def list_open(self):
        return [row for row in self.rows.values() if row.get("status") == "open"]


def row(status="open", generation="g1"):
    return {"stream_id": STREAM, "host": HOST, "provider": "claude",
            "status": status, "session_generation": generation}


def visits_of(ingest):
    seen = []

    async def visit(row, budget, now, owner):
        seen.append((row["stream_id"], budget))
        return "ingested", 0, 0.0, None
    ingest._visit_stream = visit
    return seen


@pytest.mark.parametrize("current", [row(status="closed"), row(generation="g2"), None])
def test_a_hint_for_a_closed_or_rotated_stream_is_dropped(current):
    async def go():
        ingest = bare_ingest(Rows(**({STREAM: current} if current else {})))
        seen = visits_of(ingest)
        ingest.hint(STREAM, "g1", time.monotonic() + 1)
        await ingest._serve_hints()
        assert seen == [] and ingest._hints == {}
    asyncio.run(go())


def test_two_hints_for_one_stream_make_one_visit_per_step():
    async def go():
        ingest = bare_ingest(Rows(**{STREAM: row()}))
        seen = visits_of(ingest)
        ingest.hint(STREAM, "g1", time.monotonic() + 1)
        ingest.hint(STREAM, "g1", time.monotonic() + 1)
        await ingest._serve_hints()
        await ingest._serve_hints()
        assert len(seen) == 1
        await asyncio.sleep(ingest_module.HINT_STEP_S)
        await ingest._serve_hints()
        assert len(seen) == 2
        ingest.unhint(STREAM, "g1")  # the first waiter returned; the second still holds it
        await asyncio.sleep(ingest_module.HINT_STEP_S)
        await ingest._serve_hints()
        assert len(seen) == 3
        ingest.unhint(STREAM, "g1")  # the second waiter returned
        await asyncio.sleep(ingest_module.HINT_STEP_S)
        await ingest._serve_hints()
        assert len(seen) == 3
    asyncio.run(go())


def test_a_hint_during_a_full_pass_is_served_after_it_by_the_same_task():
    async def go():
        ingest = bare_ingest(Rows(**{STREAM: row()}))
        order, owners, active = [], set(), [0]

        async def visit(row, budget, now, owner):
            assert active[0] == 0, "a second reader ran inside the pass"
            owners.add(asyncio.current_task())
            order.append("visit")
            return "ingested", 0, 0.0, None
        ingest._visit_stream = visit

        async def run_pass():
            active[0] += 1
            owners.add(asyncio.current_task())
            if not order:
                ingest.hint(STREAM, "g1", time.monotonic() + 1)
            await asyncio.sleep(0.01)
            order.append("pass")
            active[0] -= 1
            if order.count("visit") >= 1 and order.count("pass") >= 2:
                raise asyncio.CancelledError
            return 0
        ingest.run_pass = run_pass
        with pytest.raises(asyncio.CancelledError):
            await ingest.run_forever()
        assert order[:2] == ["pass", "visit"] and len(owners) == 1
    asyncio.run(go())


def test_a_cancelled_ingest_wait_leaves_no_pending_task():
    """Repair 6: cancelling `run_forever` mid-wait and awaiting it leaves no
    task ingest created still pending (the harness awaits only the ingest task)."""
    async def go():
        ingest = Ingest(None, Rows(), None, None, local_host=HOST, recent_limit=1,
                        config=IngestConfig(first_delay_s=30, interval_s=30))
        before = asyncio.all_tasks()
        task = asyncio.ensure_future(ingest.run_forever())
        await asyncio.sleep(0.01)  # parked in _wait_turn
        # The wait is one bounded await, not tasks a cancel must clean up.
        assert [t for t in asyncio.all_tasks() - before if t is not task] == []
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        left = [t for t in asyncio.all_tasks() - before if t is not task and not t.done()]
        assert left == [], left

    asyncio.run(go())


def test_no_hint_keeps_the_normal_cadence(monkeypatch):
    async def go():
        ingest = Ingest(None, Rows(), None, None, local_host=HOST, recent_limit=1,
                        config=IngestConfig(first_delay_s=0, interval_s=7))
        delays, passes = [], [0]
        real_sleep, real_timeout = asyncio.sleep, asyncio.timeout

        def record(delay):
            # The turn's one bounded wait (repair 6): note its delay, expire now.
            delays.append(delay)
            return real_timeout(0)

        async def run_pass():
            passes[0] += 1
            if passes[0] == 3:
                raise asyncio.CancelledError
            return 0
        ingest.run_pass = run_pass
        ingest.store = SimpleNamespace(reconcile_prior_boot_tells=lambda: real_sleep(0))
        monkeypatch.setattr(asyncio, "timeout", record)
        with pytest.raises(asyncio.CancelledError):
            await ingest.run_forever()
        assert delays == [0, 7, 7]
    asyncio.run(go())


def test_a_commit_whose_projection_fails_still_wakes_the_waiter():
    class Store:
        async def stamp_event_with_send_receipt(self, payload):
            return payload

        async def append_session_event(self, *args, **kwargs):
            return 7

        async def project_session_events(self, events):
            raise RuntimeError("projection failed")

        async def report(self, *args, **kwargs):
            return None

    async def go():
        wake = ProofWake()
        seen = wake.subscribe(STREAM)
        with pytest.raises(RuntimeError):
            await append_ingested_event(
                Store(), lambda _m: asyncio.sleep(0), {"stream_id": STREAM, "kind": "USER", "text": "x"},
                recent_limit=1, proof_wake=wake)
        assert await wake.wait(STREAM, seen, 0) != seen
        wake.unsubscribe(STREAM)
    asyncio.run(go())


def test_the_signal_wakes_the_waiter_before_the_poll(tmp_path):
    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.ingest, comms.queue_map, comms.proof_wake = bare_ingest(sessions), QueueMap(), ProofWake()

        def ingest_later(text):
            async def later():
                await asyncio.sleep(0.02)
                comms.queue_map.add(STREAM, text)
                comms.proof_wake.signal(STREAM)
            asyncio.get_running_loop().create_task(later())
        tmux.on_paste = ingest_later
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            proven_at = []
            original = comms._transcript_evidence

            async def timed(*args, **kwargs):
                started = time.monotonic()
                try:
                    return await original(*args, **kwargs)
                finally:
                    proven_at.append(time.monotonic() - started)
            comms._transcript_evidence = timed
            result = await comms.send(_send(comms, "send-woken", "woken"))
            assert result["delivery"] == "landed" and result["provider_queued"] is True
            assert proven_at[0] < comms_module.SUBMISSION_EVIDENCE_POLL_S
        finally:
            store.stop()
    asyncio.run(go())


def test_a_queued_echo_after_landed_keeps_the_receipt_landed(tmp_path):
    from claude_jsonl_norm import normalize_claude_jsonl_records

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        comms.ingest, comms.queue_map = bare_ingest(sessions), QueueMap()
        tmux.on_paste = lambda text: comms.queue_map.add(STREAM, text)
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send(_send(comms, "send-echo", "queued then absorbed"))
            assert result["delivery"] == "landed" and result["provider_queued"] is True
            # The turn absorbs the queued prompt later: its echo arrives after landed.
            [event] = normalize_claude_jsonl_records(
                [{"type": "attachment", "timestamp": "2026-11-29T08:00:01Z", "uuid": "echo-1",
                  "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                                 "prompt": tmux.pastes[0]}}], host=HOST, session_name=NAME)
            event = await store.stamp_event_with_send_receipt({**event, "stream_id": STREAM})
            assert await store.append_session_event(STREAM, event, identity="echo-1", limit=50)
            rows = await store.submit(lambda conn: [tuple(r) for r in conn.execute(
                "SELECT state, submission_confirmed FROM v2_send_receipts WHERE request_id=? ORDER BY rowid",
                ("send-echo",))])
            assert rows[-1] == ("landed", 1), rows
            receipt = await store.get_send_receipt(STREAM, "send-echo")
            assert (receipt["state"], receipt["attempts"]) == ("landed", 1)
        finally:
            store.stop()
    asyncio.run(go())


@pytest.fixture
def claude_turn(tmp_path, monkeypatch):
    """Send into a temporary native transcript and sample the real presence owner."""
    import json
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from itertools import count

    from main import attach_ingest_reactions
    from presence import RemotePresence
    from test_account_pool_control import OPERATOR
    from test_remote_presence import _FakeHosts

    @asynccontextmanager
    async def turn(body="Check this", *, delay_projection=False, before_publish=None):
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        path = tmp_path / "native.jsonl"
        ids = count()
        now_ms = int(time.time() * 1000)
        published = []
        release = asyncio.Event()

        async def broadcast(frame):
            if frame.get("type") == "chat.event":
                if before_publish is not None:
                    await before_publish(frame["event"])
                published.append(frame["event"])

        presence = RemotePresence(sessions, _FakeHosts(HOST, {HOST: tmux}, {HOST: True}), broadcast=broadcast)
        monkeypatch.setattr(presence, "_now_ms", lambda: now_ms)
        ingest = Ingest(store, sessions, tmux, broadcast, local_host=HOST, recent_limit=64)
        attach_ingest_reactions(ingest, presence)
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        project = store.project_session_events

        async def project_after_release(events, *args, **kwargs):
            if delay_projection and any(e["kind"] == "USER" for e in events):
                await release.wait()
            return await project(events, *args, **kwargs)

        monkeypatch.setattr(store, "project_session_events", project_after_release)

        async def record(kind, content, *, stop=None, **fields):
            message = {"content": content, "stop_reason": stop}
            with path.open("a") as f:
                print(json.dumps({"type": kind, "uuid": str(next(ids)), "sessionId": "native",
                                  "timestamp": datetime.now(timezone.utc).isoformat(),
                                  "message": message, **fields}), file=f)
            return await ingest.run_pass()

        async def capture(offset_ms, pane):
            nonlocal now_ms
            now_ms = start_ms + offset_ms
            tmux.screen = pane
            await presence.refresh_active_working()
            timer = presence.tracker.get(STREAM, now_ms)
            assert sessions.get(STREAM)["working"] == (timer["tokens_phase"] != "idle")
            return timer["elapsed_ms"] if timer["tokens_phase"] != "idle" else None

        input_tasks = []
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready",
                                pane_pid="123", claude_session_id="native", jsonl_path=str(path))
            start_ms = int(time.time() * 1000)
            assert await capture(0, "❯ ") is None
            tmux.on_paste = lambda text: input_tasks.append(asyncio.create_task(record("user", text)))
            result = await comms.send(_send(comms, "timer-test", body, _auth_context=OPERATOR))
            assert result["delivery"] == "landed" and not result.get("provider_queued")
            if not delay_projection:
                await asyncio.gather(*input_tasks)
            yield SimpleNamespace(capture=capture, record=record, published=published, sessions=sessions)
        finally:
            release.set()
            try:
                await asyncio.gather(*input_tasks)
            finally:
                for state in ingest._streams.values():
                    ingest_module._close_stream(state)
                store.stop()

    return turn


@pytest.mark.asyncio
async def test_working_starts_before_user_projection(claude_turn):
    async with claude_turn(delay_projection=True) as turn:
        assert not turn.published
        assert await turn.capture(1000, "✻ Reading… (1s · thinking)") == 1000


@pytest.mark.asyncio
async def test_working_bridges_nine_seconds_to_published_reply(claude_turn):
    async def before_publish(event):
        if event["text"] == "Done":
            assert await turn.capture(13_000, "❯ ") == 13_000

    async with claude_turn(before_publish=before_publish) as turn:
        assert await turn.capture(1000, "✻ Reading… (1s · thinking)") == 1000
        assert await turn.capture(4000, "✻ Reading… (4s · thinking)") == 4000
        assert await turn.capture(12_999, "❯ ") == 12_999
        blocks = [{"type": "text", "text": text} for text in ("First block", "Done")]
        await turn.record("assistant", blocks, stop="end_turn")
        assert turn.published[-1]["text"] == "Done"
        assert await turn.capture(13_000, "❯ ") is None


@pytest.mark.asyncio
async def test_working_self_compact_uses_normal_clear_grace(claude_turn):
    from ledger import CONTEXT_COMPACT_COMMAND

    async with claude_turn(CONTEXT_COMPACT_COMMAND) as turn:
        assert await turn.capture(3000, "✻ Compacting conversation… (3s · esc to interrupt)") == 3000
        await turn.record("system", "", subtype="compact_boundary")
        await turn.record("user", "<local-command-stdout>Compacted</local-command-stdout>")
        assert await turn.capture(5000, "❯ ") is None


@pytest.mark.asyncio
async def test_working_interrupt_releases_held_timer(claude_turn):
    async with claude_turn() as turn:
        assert await turn.capture(1000, "✻ Reading… (1s · thinking)") == 1000
        assert await turn.capture(3000, "❯ ") == 3000
        await turn.record("user", "[Request interrupted by user]", interruptedMessageId="message-1")
        assert await turn.capture(4000, "❯ ") is None


@pytest.mark.parametrize("pane", ["lost-reply", "parked-permission"])
@pytest.mark.asyncio
async def test_working_expires_at_fixed_cap(claude_turn, pane):
    if pane == "parked-permission":
        from pathlib import Path
        pane = (Path(__file__).parent / "fixtures/approval_claude_bash.txt").read_text()
    else:
        pane = "❯ "
    async with claude_turn() as turn:
        assert await turn.capture(1000, "✻ Reading… (1s · thinking)") == 1000
        assert await turn.capture(11_000, pane) == 11_000
        assert await turn.capture(16_000, pane) is None
        assert await turn.capture(600_000, pane) is None


@pytest.mark.asyncio
async def test_working_new_short_spinner_during_hold(claude_turn):
    async with claude_turn() as turn:
        assert await turn.capture(6000, "✻ Reading… (6s · thinking)") == 6000
        assert await turn.capture(9000, "❯ ") == 9000
        assert await turn.capture(12_000, "✻ Testing… (2s · thinking)") == 2000
        assert await turn.capture(14_000, "❯ ") is None


@pytest.mark.parametrize("final", [[], [{"type": "text", "text": "Done"}]], ids=["empty", "text"])
@pytest.mark.asyncio
async def test_working_ends_on_main_turn_after_tools(claude_turn, final):
    async with claude_turn() as turn:
        assert await turn.capture(1000, "✻ Reading… (1s · thinking)") == 1000
        for i in range(2):
            await turn.record("assistant", [{"type": "tool_use", "name": "Read", "id": str(i)}], stop="tool_use")
            await turn.record("user", [{"type": "tool_result", "tool_use_id": str(i), "content": "file"}])
        await turn.record("assistant", [{"type": "text", "text": "Side reply"}], stop="end_turn", isSidechain=True)
        assert await turn.capture(10_000, "❯ ") == 10_000
        await turn.record("assistant", final, stop="end_turn", parentUuid="unseen")
        assert await turn.capture(11_000, "❯ ") is None


@pytest.mark.asyncio
async def test_working_hold_cannot_cross_a_new_generation(claude_turn):
    async with claude_turn() as turn:
        assert await turn.capture(1000, "✻ Reading… (1s · thinking)") == 1000
        assert await turn.capture(4000, "❯ ") == 4000
        old = turn.sessions.get(STREAM)["session_generation"]
        new = await turn.sessions.open(HOST, NAME, provider="claude", pane_pid="456")
        assert old != new["session_generation"]
        assert await turn.capture(5000, "❯ ") is None


@pytest.mark.asyncio
async def test_working_hold_clears_on_uncertain_capture(claude_turn):
    async with claude_turn() as turn:
        assert await turn.capture(1000, "✻ Reading… (1s · thinking)") == 1000
        assert await turn.capture(5000, "   ") is None
        assert turn.sessions.get(STREAM)["capture_liveness"] == "wedged_unknown"
        assert await turn.capture(6000, "✻ Testing… (1s · thinking)") == 1000
        assert await turn.capture(8000, "❯ ") is None


@pytest.mark.parametrize("busy_pass", [False, True], ids=["idle", "after-target-visit"])
def test_codex_send_with_readable_input_and_a_residual_pass(tmp_path, busy_pass):
    """A real local send, one JSONL USER, one reader and one unrelated seat."""
    import json
    from datetime import datetime, timezone

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        pump = Ingest(store, sessions, tmux, lambda frame: asyncio.sleep(0),
                      local_host=HOST, recent_limit=500,
                      config=IngestConfig(first_delay_s=0 if busy_pass else 10))
        comms.ingest, comms.queue_map, comms.proof_wake = pump, pump.queue_map, pump.proof_wake
        path = tmp_path / "rollout.jsonl"
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "native"}}) + "\n")
        written_at = None

        def provider_write(text):
            nonlocal written_at
            record = {"type": "response_item", "timestamp": datetime.now(timezone.utc).isoformat(),
                      "payload": {"type": "message", "id": "one", "role": "user",
                                  "content": [{"type": "input_text", "text": text}]}}
            with path.open("a") as out:
                out.write(json.dumps(record) + "\n")
            written_at = time.monotonic()

        tmux.on_paste = provider_write
        target_visited, release, consumed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        visit = pump._visit_stream

        async def ordered_visit(row, *args):
            if row["stream_id"] != STREAM:
                await release.wait()  # unrelated visit outlasts this waiter's deadline
                return "idle", 0, 0.0, None
            result = await visit(row, *args)
            if busy_pass and not target_visited.is_set():
                target_visited.set()
                await pump._hinted.wait()  # the send posts a genuine hint before the next seat
            if result[1]:
                consumed.set()
            return result

        pump._visit_stream = ordered_visit
        await sessions.open(HOST, NAME, provider="codex", jsonl_path=str(path),
                            session_generation="g1", pane_pid="4321", claude_session_id="native")
        if busy_pass:
            await sessions.open(HOST, "unrelated", provider="codex")
        task = asyncio.create_task(pump.run_forever())
        try:
            async with asyncio.timeout(5):
                if busy_pass:
                    await target_visited.wait()
                message = _send(comms, "send-readable", "one input", optimistic_id="one-logical-send",
                                _auth_context={"operator_authenticated": True})
                original = await comms.send(message)
                replied_at = time.monotonic()
                mirror_claimed, finish_mirror = asyncio.Event(), asyncio.Event()
                reply = comms._coalesced_send_result

                async def delayed_mirror(plan, **kw):
                    if kw["request_id"] == "send-early-replay":
                        mirror_claimed.set()
                        await finish_mirror.wait()
                        await _append_legacy_mirror(comms, plan, **kw)
                    return await reply(plan, **kw)

                if busy_pass:
                    first_mirror = await comms.send({**message, "request_id": "send-first-mirror"})
                    assert first_mirror["coalesced"] and not first_mirror["submission_confirmed"]
                    comms._coalesced_send_result = delayed_mirror
                    early = asyncio.create_task(comms.send({**message, "request_id": "send-early-replay"}))
                    await mirror_claimed.wait()
                release.set()
                await consumed.wait()
                if busy_pass:
                    finish_mirror.set()
                    assert not (await early)["submission_confirmed"]
                consumed_at = time.monotonic()
                rows = await store.submit(lambda conn: [json.loads(r[0]) for r in conn.execute(
                    "SELECT meta_json FROM v2_send_receipts WHERE request_id=?", ("send-readable",))])
                assert any(row.get("_input_proof", {}).get("proof_event_id") for row in rows)
                replay = await comms.send(message)
                rotated = await comms.send({**message, "request_id": "send-rotated"})
                assert replay["coalesced"] and rotated["coalesced"] and len(tmux.pastes) == 1
                print(f"busy_pass={busy_pass} visible_to_reply_ms={(replied_at-written_at)*1000:.1f} "
                      f"visible_to_completed_visit_observed_ms={(consumed_at-written_at)*1000:.1f}")
                confirmed = [reply["submission_confirmed"] for reply in (original, replay, rotated)]
                assert confirmed == [not busy_pass, True, True]
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for state in pump._streams.values():
                ingest_module._close_stream(state)
            store.stop()
    asyncio.run(go())


@pytest.mark.asyncio
async def test_cancelled_body_cannot_borrow_replacement_proof(tmp_path):
    """A late mirror carries its claim-time source through request-ID reuse."""
    from datetime import datetime, timezone
    import json

    tmux = SilentTmux()
    comms, store, sessions = _new_comms(tmux, tmp_path)
    pump = bare_ingest(sessions)
    comms.ingest, comms.proof_wake, comms.queue_map = pump, pump.proof_wake, pump.queue_map
    materializing, mirroring, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = _send(comms, "send-reused", "cancelled first body", optimistic_id="first",
                     _auth_context={"operator_authenticated": True})
    mirror = {**original, "request_id": "send-old-mirror"}
    materialize, reply = comms._materialize_send_plan, comms._coalesced_send_result

    async def park_original(plan):
        if plan.message["message"] == original["message"]:
            materializing.set()
            await release.wait()
        return await materialize(plan)

    async def park_mirror(plan, **kwargs):
        if kwargs["request_id"] == mirror["request_id"]:
            mirroring.set()
            await release.wait()
            await _append_legacy_mirror(comms, plan, **kwargs)
        return await reply(plan, **kwargs)

    comms._materialize_send_plan = park_original
    comms._coalesced_send_result = park_mirror
    tasks = []
    try:
        async with asyncio.timeout(5):
            await sessions.open(HOST, NAME, provider="codex", session_generation="g1", pane_pid="4321")
            tasks.append(asyncio.create_task(comms.send(original)))
            await materializing.wait()
            tasks.append(asyncio.create_task(comms.send(mirror)))
            await mirroring.wait()
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            replacement = {**original, "message": "replacement only", "optimistic_id": "second"}
            result = await comms.send(replacement)
            assert not result["submission_confirmed"] and tmux.pastes == ["replacement only"]
            event = await store.stamp_event_with_send_receipt({
                "kind": "USER", "stream_id": STREAM, "text": tmux.pastes[0], "provider": "codex",
                "timestamp": datetime.now(timezone.utc).isoformat(), "raw": {"record_id": "new-body"}})
            seq = await store.append_session_event(STREAM, event, identity="new-body", limit=50)
            rows = await store.submit(lambda conn: [json.loads(row[0]) for row in conn.execute(
                "SELECT meta_json FROM v2_send_receipts WHERE receipt_id=?", (result["receipt_id"],))])
            assert any(row.get("_input_proof", {}).get("proof_event_id") == seq for row in rows)
            release.set()
            assert not (await tasks[1])["submission_confirmed"]
            retry = await comms.send(mirror)
            assert retry["coalesced"] and len(tmux.pastes) == 1
            assert retry["submission_confirmed"] is False
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        store.stop()


@pytest.mark.parametrize(("busy_pass", "slow"), [(False, False), (False, True), (True, True)])
def test_late_binding_line(tmp_path, busy_pass, slow, monkeypatch, caplog):
    """A real local send, one JSONL USER, one reader and one unrelated seat."""
    import json
    from datetime import datetime, timezone

    import hashlib
    import logging
    import test_send_semantics
    from store import Store

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(tmp_path / "test.db"))
    caplog.set_level(logging.INFO)
    async def go():
        tmux = SilentTmux()
        capture = tmux.capture
        async def delay_first_capture(name):
            if slow and not tmux.captures:
                await asyncio.sleep(1.02)
            return await capture(name)
        tmux.capture = delay_first_capture
        comms, store, sessions = _new_comms(tmux, tmp_path)
        pump = Ingest(store, sessions, tmux, lambda frame: asyncio.sleep(0),
                      local_host=HOST, recent_limit=500,
                      config=IngestConfig(first_delay_s=0 if busy_pass else 10))
        comms.ingest, comms.queue_map, comms.proof_wake = pump, pump.queue_map, pump.proof_wake
        path = tmp_path / "rollout.jsonl"
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "native"}}) + "\n")

        def provider_write(text):
            record = {"type": "response_item", "timestamp": datetime.now(timezone.utc).isoformat(),
                      "payload": {"type": "message", "id": "one", "role": "user",
                                  "content": [{"type": "input_text", "text": text}]}}
            with path.open("a") as out:
                out.write(json.dumps(record) + "\n")

        tmux.on_paste = provider_write
        target_visited, release, consumed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        visit = pump._visit_stream

        async def ordered_visit(row, *args):
            if row["stream_id"] != STREAM:
                await release.wait()  # unrelated visit outlasts this waiter's deadline
                return "idle", 0, 0.0, None
            result = await visit(row, *args)
            if busy_pass and not target_visited.is_set():
                target_visited.set()
                await pump._hinted.wait()  # the send posts a genuine hint before the next seat
            if result[1]:
                consumed.set()
            return result

        pump._visit_stream = ordered_visit
        await sessions.open(HOST, NAME, provider="codex", jsonl_path=str(path),
                            session_generation="g1", pane_pid="4321", claude_session_id="native")
        if busy_pass:
            await sessions.open(HOST, "unrelated", provider="codex")
        task = asyncio.create_task(pump.run_forever())
        try:
            async with asyncio.timeout(5):
                if busy_pass:
                    await target_visited.wait()
                message = _send(comms, "send-readable", "one input", optimistic_id="one-logical-send",
                                _auth_context={"operator_authenticated": True})
                original = await comms.send(message)
                release.set()
                await consumed.wait()
                rows = await store.submit(lambda conn: [json.loads(r[0]) for r in conn.execute(
                    "SELECT meta_json FROM v2_send_receipts WHERE request_id=?", ("send-readable",))])
                assert any(row.get("_input_proof", {}).get("proof_event_id") for row in rows)
                assert original["submission_confirmed"] is (not busy_pass)
                def lines():
                    return [json.loads(r.message.split(" ", 1)[1]) for r in caplog.records
                            if r.message.startswith("send_late_binding ")]
                if slow:
                    for _ in range(100):
                        if lines():
                            break
                        await asyncio.sleep(0.01)
                    assert len(lines()) == 1
                    line, = lines()
                    assert line["request_hash"] == hashlib.sha256(b"send-readable").hexdigest()[:16]
                    assert line["hint_admitted"] and line["elapsed_ms"] >= 1000
                    assert line["size_sample_at"] >= line["hint_post"]
                    if busy_pass:
                        assert line["sample_bytes"] == path.stat().st_size
                        assert line["first_read"] is None and line["commit"] is None
                        return
                    assert line["hint_post"] <= line["size_sample_at"] and line["sample_bytes"] >= line["line_end"]
                    assert line["visit"] <= line["first_read"] <= line["writer_enqueue"] <= line["writer_start"]
                    assert line["prepare"] <= line["insert"] <= line["commit"]
                    assert line["event_id"] == next(row["_input_proof"]["proof_event_id"] for row in rows
                                                    if row.get("_input_proof", {}).get("proof_event_id"))
                else:
                    assert not lines()
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for state in pump._streams.values():
                ingest_module._close_stream(state)
            store.stop()
    asyncio.run(go())


def test_hinted_attempt_without_physical_receipt_does_not_fail_batch_preparation(tmp_path, caplog):
    """A send-owned hint posted before its receipt is known leaves Codex ingest unharmed."""
    import json
    import logging
    from datetime import datetime, timezone

    from loop_watchdog import request_timing
    from send_timing import SendAttempt

    async def go():
        tmux = SilentTmux()
        _comms, store, sessions = _new_comms(tmux, tmp_path)
        pump = Ingest(store, sessions, tmux, lambda frame: asyncio.sleep(0),
                      local_host=HOST, recent_limit=500, config=IngestConfig(first_delay_s=0))
        path = tmp_path / "rollout.jsonl"
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "native"}}) + "\n")
        await sessions.open(HOST, NAME, provider="codex", jsonl_path=str(path),
                            session_generation="g1", pane_pid="4321", claude_session_id="native")
        attempt = SendAttempt()
        attempt.phases = dict.fromkeys(("hint_post", "hint_admitted", "visit", "first_read"))
        token = request_timing.set(attempt)
        try:
            assert pump.hint(STREAM, "g1", time.monotonic() + 5)
        finally:
            request_timing.reset(token)
        record = {"type": "response_item", "timestamp": datetime.now(timezone.utc).isoformat(),
                  "payload": {"type": "message", "id": "one", "role": "user",
                              "content": [{"type": "input_text", "text": "one input"}]}}
        with path.open("a") as out:
            out.write(json.dumps(record) + "\n")
        visit = pump._visit_stream
        visited = asyncio.Event()

        async def observed_visit(row, *args):
            result = await visit(row, *args)
            visited.set()
            return result

        pump._visit_stream = observed_visit
        caplog.set_level(logging.WARNING, logger="chat_streamd_v2.ingest")
        task = asyncio.create_task(pump.run_forever())
        try:
            async with asyncio.timeout(5):
                await visited.wait()
            assert [r.message for r in caplog.records if "ingest stream failed" in r.message] == []
            assert attempt.phases["first_read"] is None
            kinds = await store.submit(lambda conn: [json.loads(r[0])["kind"] for r in conn.execute(
                "SELECT event_json FROM session_event_tail WHERE stream_id=?", (STREAM,))])
            assert kinds.count("USER") == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for state in pump._streams.values():
                ingest_module._close_stream(state)
            store.stop()
    asyncio.run(go())
