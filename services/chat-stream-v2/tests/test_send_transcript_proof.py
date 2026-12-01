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
            return 0, "0"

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


# -- the transcript path's counts, under a real ingest (repair 5) ---------------

def _counted_world(tmp_path):
    """The round-trip journey (`test_send_round_trips`) on a local Claude seat
    read by an ingest. The seat's user record lands from another task during
    the paste, as ingest appends it, so only the send's own submits count."""
    from claude_jsonl_norm import strip_peer_delivery_envelope
    from test_send_round_trips import world

    async def build():
        tmux = SilentTmux()
        store, server, worker = await world(tmp_path, tmux)
        comms = server.comms
        ingest = bare_ingest(comms.sessions, host="host-a")
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        paste = tmux.paste

        async def paste_and_record(name, text, *, on_enter=None):
            await paste(name, text, on_enter=on_enter)
            stream_id = worker["stream_id"]
            event = {"kind": "USER", "stream_id": stream_id, "provider": "claude", "uuid": "echo-" + name,
                     "text": strip_peer_delivery_envelope(text), "timestamp": "2026-11-30T02:00:00Z"}
            await asyncio.ensure_future(store.append_session_event(stream_id, event, identity="echo-" + name,
                                                                   limit=500))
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
        tmux, store, server, worker = await _counted_world(tmp_path)()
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


@pytest.mark.parametrize(("delay_user_projection", "outcome"), [
    (False, "reply"), (True, "reply"), (False, "replacement"), (False, "capture_failure"), (False, "lost_reply"),
])
def test_working_timer_through_delayed_claude_reply(tmp_path, monkeypatch, delay_user_projection, outcome):
    import json
    from datetime import datetime, timezone

    from _shared import operator_auth
    from main import assemble_server
    from test_loopback_privileged_rpc import rpc
    from presence import RemotePresence
    from test_remote_presence import _FakeHosts

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        ingest = bare_ingest(sessions)
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        frames = []
        timeline = []
        capture_ok = True

        async def checked(name, **kwargs):
            return capture_ok, await tmux.capture(name)

        tmux.capture_checked = checked

        async def broadcast(frame):
            frames.append(frame)
            timeline.append({"after_ms": now_ms - start_ms, "frame": frame})

        presence = RemotePresence(sessions, _FakeHosts(HOST, {HOST: tmux}, {HOST: True}), broadcast=broadcast)
        start_ms = now_ms = int(time.time() * 1000)
        monkeypatch.setattr(presence, "_now_ms", lambda: now_ms)
        release_projection = asyncio.Event()
        project = store.project_session_events

        async def controlled_projection(events, *args, **kwargs):
            if delay_user_projection and any(e.get("kind") == "USER" for e in events):
                await release_projection.wait()
            return await project(events, *args, **kwargs)

        monkeypatch.setattr(store, "project_session_events", controlled_projection)
        server = assemble_server(host="127.0.0.1", port=0, dot_tls_port=0, store=store,
                                 local_host=HOST, sessions=sessions, comms=comms)
        server.operator_credential_registry = operator_auth.OperatorCredentialRegistry(tmp_path / "operators.json")
        user_task = None
        try:
            _, envelope = server.operator_credential_registry.issue("pentacle")
            await server.bind()
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready", pane_pid="123")
            lifecycle = await store.fetch_open_session_lifecycle(STREAM, pane_pid="123")
            assert lifecycle is not None

            async def admit(kind, uuid, parent, message, **fields):
                record = {"type": kind, "uuid": uuid, "parentUuid": parent, "sessionId": "timer-native",
                          "timestamp": datetime.now(timezone.utc).isoformat(), "message": message, **fields}
                for event in ingest._claude_events([record], HOST, NAME, lifecycle["generation"]):
                    await append_ingested_event(store, broadcast, event, recent_limit=64,
                                                lifecycle=lifecycle, sessions=sessions, proof_wake=comms.proof_wake)

            def on_paste(text):
                nonlocal user_task
                user_task = asyncio.create_task(admit("user", "timer-user", None, {"content": text}))

            tmux.on_paste = on_paste
            await presence.refresh_active_working()
            result = await rpc(server, "send", credential=operator_auth.decode_envelope(envelope),
                               stream_id=STREAM, message="Show the delayed reply")
            assert result["delivery"] == "landed" and not result.get("provider_queued"), result
            if not delay_user_projection:
                await user_task
            tmux.screen = "Claude Code\n✽ Galloping… (1s · thinking)\n"
            await presence.refresh_active_working()
            assert sessions.get(STREAM)["working"], "landed turn missed its first busy capture"
            now_ms += 3000
            tmux.screen = "Claude Code\n✽ Galloping… (4s · thinking)\n"
            await presence.refresh_active_working()
            assert presence.tracker.get(STREAM, now_ms)["elapsed_ms"] >= 4000
            tmux.screen = "Claude Code\n❯\n"
            now_ms += 3000
            await presence.refresh_active_working()
            assert sessions.get(STREAM)["working"], "timer cleared before the matching reply"
            assert presence.tracker.get(STREAM, now_ms)["elapsed_ms"] >= 7000
            release_projection.set()
            await user_task
            await admit("assistant", "other-final", "unrelated-input", {
                "content": [{"type": "text", "text": "Unrelated reply"}], "stop_reason": "end_turn"})
            now_ms += 1000
            await presence.refresh_active_working()
            assert sessions.get(STREAM)["working"]
            if outcome == "lost_reply":
                now_ms += presence.tracker.watchdog_silence_ms
                await presence.refresh_active_working()
                assert not sessions.get(STREAM)["working"]
                return
            if outcome == "capture_failure":
                capture_ok = False
                await presence.refresh_active_working()
                assert sessions.get(STREAM)["capture_liveness"] == "transport_unknown"
                assert not sessions.get(STREAM)["working"]
                return
            if outcome == "replacement":
                replacement = await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready", pane_pid="456")
                assert replacement["session_generation"] != lifecycle["generation"]
                await presence.refresh_active_working()
                assert not sessions.get(STREAM)["working"]
                assert presence.tracker.get(STREAM, now_ms)["tokens_phase"] == "idle"
                # A predecessor reply still in ingest fails the durable lifecycle comparison.
                await admit("assistant", "stale-final", "timer-user", {
                    "content": [{"type": "text", "text": "Stale reply"}], "stop_reason": "end_turn"})
                assert not any(f.get("event", {}).get("text") == "Stale reply" for f in frames)
                return
            if delay_user_projection:
                # The provider may repaint an old spinner label after an idle gap.
                tmux.screen = "Claude Code\n✽ Galloping… (4s · thinking)\n"
                await presence.refresh_active_working()
                assert presence.tracker.get(STREAM, now_ms)["elapsed_ms"] >= 8000
                tmux.screen = "Claude Code\n❯\n"
                now_ms += 3000
            await admit("attachment", "timer-queued", "timer-user", {}, attachment={
                "type": "queued_command", "origin": {"kind": "human"}, "prompt": "Later input"})
            await admit("attachment", "timer-silent", "timer-queued", {},
                        attachment={"type": "file"})
            await admit("assistant", "timer-final", "timer-silent", {
                "content": [{"type": "text", "text": "Delayed reply"}], "stop_reason": "end_turn"})
            assert any(f.get("event", {}).get("text") == "Delayed reply" for f in frames)
            now_ms += 1000
            await presence.refresh_active_working()
            assert not sessions.get(STREAM)["working"]
            assert presence.tracker.get(STREAM, now_ms)["tokens_phase"] == "idle"
            (tmp_path / "timer-frames.json").write_text(json.dumps({
                "stream_id": STREAM, "generation": lifecycle["generation"],
                "start_ms": start_ms, "send_result": result, "timeline": timeline,
            }, ensure_ascii=False))
        finally:
            release_projection.set()
            if user_task is not None:
                await user_task
            await server.close()
            store.stop()

    asyncio.run(go())


@pytest.mark.parametrize("queued", [False, True])
def test_queue_or_failed_send_does_not_select_a_primed_pane(tmp_path, queued):
    from presence import RemotePresence
    from test_remote_presence import _FakeHosts

    async def go():
        tmux = SilentTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        ingest = bare_ingest(sessions)
        comms.ingest, comms.queue_map, comms.proof_wake = ingest, ingest.queue_map, ingest.proof_wake
        presence = RemotePresence(sessions, _FakeHosts(HOST, {HOST: tmux}, {HOST: True}))
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            await presence.refresh_active_working()
            if queued:
                tmux.on_paste = lambda text: ingest.queue_map.add(STREAM, text)
            else:
                tmux.fail_phase = "not_started"
            result = await comms.send(_send(comms, "send-working-negative", "Queued or failed"))
            if queued:
                assert result["provider_queued"] and result["delivery"] == "landed"
            else:
                assert result["delivery"] == "not_landed"
            tmux.screen = "Claude Code\n✽ Galloping… (1s · thinking)\n"
            await presence.refresh_active_working()
            assert not sessions.get(STREAM)["working"]
        finally:
            store.stop()

    asyncio.run(go())
