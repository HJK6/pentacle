"""S2 PR 3: the S3 sweep (S2.md §3 item 4, r4).

A close that carries confirmed-death evidence ends the dead generation's
pasted, unproven sends with `not_landed` / `seat_closed_unproven` in the same
transaction, and tells an agent sender once. Every other close sweeps nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest

import store as store_module
from receipt_proof import SWEPT_REASON
from main import assemble_server, assemble_sessions
from retention import RetentionError
from send_timing import SendTiming
from store import Store

HOST = "localhost"
NAME = "s-sweep-target"
TARGET = f"{HOST}:{NAME}"
SENDER = f"{HOST}:s-sweep-sender"
#: The comms journeys' target (`test_send_semantics`).
TARGET_SEND = "localhost:send-target"


class _Tmux:
    """A local pane that is live until killed, or already confirmed gone."""

    def __init__(self, live: bool = True) -> None:
        self.live = live

    async def has_session(self, _name: str) -> bool:
        return self.live

    async def session_state(self, _name: str) -> str:
        return "alive" if self.live else "gone"

    async def pane_pid(self, _name: str) -> str:
        return ""

    async def pane_identity(self, _name: str) -> None:
        return None

    async def kill_session(self, _name: str) -> None:
        self.live = False


class _GonePeerTmux:
    async def session_state(self, _name: str) -> str:
        return "gone"

    async def kill_session(self, _name: str) -> None:
        return None


class _PeerHosts:
    local_host = HOST

    def __init__(self, reachable: bool = True) -> None:
        self.reachable = reachable

    def known(self, host: str) -> bool:
        return host == "peer"

    def is_local(self, host: str) -> bool:
        return host == HOST

    async def probe_once(self, host: str) -> bool:
        return self.reachable and host == "peer"

    def tmux_for(self, _host: str) -> object:
        return _GonePeerTmux()


async def _fixture(monkeypatch, *, host: str = HOST, live: bool = True, terminate: str = "ok",
                   hosts: _PeerHosts | None = None):
    store = Store(":memory:")
    store.start()
    sessions = assemble_sessions(store, tmux=_Tmux(live), local_host=HOST, hosts=hosts)

    async def terminate_pane(_name):
        return terminate, "4242", {"reap_status": "reaped", "survivors": []}

    monkeypatch.setattr(sessions, "_terminate_pane", terminate_pane)
    row = await store.open_session(host, NAME, visibility="visible", provider="claude")
    await sessions.refresh()
    return store, sessions, row


async def _seed(store, row, request, *, state="accepted", delivery="committed_pending_proof",
                reason="submit_unconfirmed", proof=True, sender=SENDER, generation=None,
                confirmed=False, receipt=None, actor=None):
    target = f"{row['host']}:{row['session_name']}"
    meta = {"_input_proof": {"proof_generation": generation or row["session_generation"],
                             "proof_session_created_at": row["created_at"]}} if proof else {}
    return await store.append_send_receipt(
        to_stream_id=target, request_id=request, receipt_id=receipt or f"receipt-{request}",
        state=state, wire_text=f"[from {sender}] [send:{request}]\nfixture body", display_text="fixture body",
        attachments=[], delivery=delivery, submission_confirmed=confirmed, reason=reason, attempts=1,
        from_stream_id=sender, actor_stream_id=actor, meta_json=json.dumps(meta))


async def _latest(store, request, target=TARGET):
    return await store.submit(lambda c: dict(c.execute(
        "SELECT state, delivery, reason FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? "
        "ORDER BY rowid DESC LIMIT 1", (target, request)).fetchone()))


async def _notices(store):
    return await store.submit(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind=?", (store_module.SWEEP_NOTICE_KIND,))])


async def _evidence(store, host=HOST):
    return await store.submit(lambda c: [r[0] for r in c.execute(
        "SELECT death_evidence FROM v2_session_generation_history WHERE host=? AND session_name=?",
        (host, NAME))])


def _swept(row) -> bool:
    return row["state"] == "not_landed" and row["reason"] == SWEPT_REASON


# -- the sweep ---------------------------------------------------------------

@pytest.mark.parametrize(("live", "terminate", "evidence"), [
    (True, "ok", "terminated"), (True, "carcass", "carcass"), (False, "ok", "absent_confirmed"),
])
def test_confirmed_death_close_sweeps_the_unproven_send_and_tells_the_sender_once(
        monkeypatch, live, terminate, evidence):
    async def go():
        store, sessions, row = await _fixture(monkeypatch, live=live, terminate=terminate)
        try:
            await _seed(store, row, "send-unproven")
            submits = []
            original = store.mark_closed

            async def counted(*args, **kwargs):
                submits.append(kwargs.get("death_evidence"))
                return await original(*args, **kwargs)

            monkeypatch.setattr(store, "mark_closed", counted)
            result = await sessions.close(HOST, NAME, "fixture", allow_absent_pane=not live)
            assert result["failed"] is False
            assert submits == [evidence]  # one close transaction carries the sweep
            assert _swept(await _latest(store, "send-unproven"))
            notices = await _notices(store)
            assert len(notices) == 1 and notices[0]["recipient_stream_id"] == SENDER
            assert notices[0]["dedupe_key"] == f"send_swept:{TARGET}:send-unproven:receipt-send-unproven"
            body = notices[0]["body"]
            assert "the seat closed before delivery was proven" in body
            assert "may or may not have been read" in body
            assert await _evidence(store) == [evidence]
        finally:
            store.stop()

    asyncio.run(go())


def test_remote_confirmed_gone_close_sweeps(monkeypatch):
    async def go():
        store, sessions, row = await _fixture(monkeypatch, host="peer", hosts=_PeerHosts())
        try:
            await _seed(store, row, "send-remote")
            result = await sessions.close("peer", NAME, "fixture")
            assert result["failed"] is False
            assert _swept(await _latest(store, "send-remote", target=f"peer:{NAME}"))
            assert await _evidence(store, host="peer") == ["remote_absent"]
        finally:
            store.stop()

    asyncio.run(go())


@pytest.mark.parametrize("close", ["offline", "reconciler", "spawn_rollback", "handoff"])
def test_a_close_without_death_evidence_sweeps_nothing_and_looks_nothing_up(monkeypatch, close):
    async def go():
        host = "peer" if close == "offline" else HOST
        store, sessions, row = await _fixture(
            monkeypatch, host=host, hosts=_PeerHosts(reachable=False) if close == "offline" else None)
        calls = []
        monkeypatch.setattr(store_module, "_sweep_unproven_sends_conn", lambda *a, **k: calls.append(a))
        try:
            await _seed(store, row, "send-kept")
            generation = row["session_generation"]
            if close == "offline":
                result = await sessions.close(host, NAME, "fixture", operator_confirm=True)
                assert result["failed"] is False
            elif close == "reconciler":
                assert await store.mark_reconciled_dead(
                    HOST, NAME, expected_generation=generation,
                    presumed_dead_at="2026-11-30T00:00:00Z", closed_at="2026-11-30T00:00:00Z") is not None
            elif close == "spawn_rollback":
                assert await sessions.mark_closed(HOST, NAME, "rollback", close_kind="spawn_rollback",
                                                  expected_generation=generation) is not None
            else:  # terminates a live pane through the generic close
                result = await sessions.close(HOST, NAME, "handed_off", close_kind="handed_off",
                                              expected_generation=generation)
                assert result["failed"] is False
            assert calls == []
            latest = await _latest(store, "send-kept", target=f"{host}:{NAME}")
            assert latest["state"] == "accepted" and latest["delivery"] == "committed_pending_proof"
            assert await _notices(store) == []
            assert await _evidence(store, host=host) == [None]
        finally:
            store.stop()

    asyncio.run(go())


def test_spawn_rollback_through_the_generic_close_sets_no_evidence(monkeypatch):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            await _seed(store, row, "send-boot")
            result = await sessions.close(HOST, NAME, "rollback", close_kind="spawn_rollback")
            assert result["failed"] is False
            assert (await _latest(store, "send-boot"))["state"] == "accepted"
            assert await _evidence(store) == [None]
        finally:
            store.stop()

    asyncio.run(go())


@pytest.mark.parametrize("case", ["landed_then_pending", "front_desk_held", "claim_without_input_proof",
                                  "foreign_generation", "landed_provider_queued"])
def test_ineligible_receipts_are_not_swept(monkeypatch, case):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            request = f"send-{case}"
            if case == "landed_then_pending":
                await _seed(store, row, request, delivery="accepted", reason=None)
                await _seed(store, row, request, state="landed", delivery="landed", reason=None, confirmed=True)
                await _seed(store, row, request)
            elif case == "front_desk_held":
                await _seed(store, row, request, delivery="persisted", reason="front_desk_held")
            elif case == "claim_without_input_proof":
                await _seed(store, row, request, delivery="accepted", reason=None, proof=False)
            elif case == "foreign_generation":
                await _seed(store, row, request, generation="an-earlier-generation")
            else:
                await _seed(store, row, request, state="landed", delivery="landed",
                            reason="provider_queued", confirmed=True)
            before = await store.get_send_receipt(TARGET, request)
            await sessions.close(HOST, NAME, "fixture")
            assert await store.get_send_receipt(TARGET, request) == before
            assert not _swept(await _latest(store, request))
            assert await _notices(store) == []
        finally:
            store.stop()

    asyncio.run(go())


def test_a_daemon_senders_swept_receipt_notifies_no_one(monkeypatch):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            await _seed(store, row, "send-daemon", sender="daemon:notices")
            await _seed(store, row, "send-daemon-actor", sender=SENDER, actor="daemon:send-now")
            await sessions.close(HOST, NAME, "fixture")
            assert _swept(await _latest(store, "send-daemon"))
            assert _swept(await _latest(store, "send-daemon-actor"))
            assert await _notices(store) == []
        finally:
            store.stop()

    asyncio.run(go())


def test_the_lookup_stops_at_its_limit_and_logs_the_overflow(monkeypatch, caplog):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        monkeypatch.setattr(store_module, "SWEEP_LIMIT", 2)
        try:
            for n in range(3):
                await _seed(store, row, f"send-{n}")
            with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.store"):
                await sessions.close(HOST, NAME, "fixture")
            assert [_swept(await _latest(store, f"send-{n}")) for n in range(3)] == [False, True, True]
            assert len(await _notices(store)) == 2
            assert any("receipt_sweep_overflow" in r.getMessage() and "count=1" in r.getMessage()
                       for r in caplog.records)
        finally:
            store.stop()

    asyncio.run(go())


def test_a_sweep_error_rolls_back_the_sweep_only_and_the_close_commits(monkeypatch, caplog):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)

        def coverage_gap(*_a, **_k):
            raise RetentionError("history archive coverage gap or conflicting identity")

        try:
            await _seed(store, row, "send-first")
            await _seed(store, row, "send-second")
            real = store_module._effective_send_receipt_row
            seen = []

            def second_fails(conn, target, request, **kwargs):
                seen.append(request)
                return real(conn, target, request, **kwargs) if len(seen) == 1 else coverage_gap()

            monkeypatch.setattr(store_module, "_effective_send_receipt_row", second_fails)
            with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.store"):
                result = await sessions.close(HOST, NAME, "fixture")
            assert result["failed"] is False
            assert (await store.fetch_session(HOST, NAME))["status"] == "closed"
            # The first request was swept before the error; the savepoint undoes it too.
            assert len(seen) == 2
            for request in ("send-first", "send-second"):
                assert (await _latest(store, request))["state"] == "accepted"
            assert await _notices(store) == []
            assert any("sweep_failed" in r.getMessage() and "RetentionError" in r.getMessage()
                       for r in caplog.records)
        finally:
            store.stop()

    asyncio.run(go())


def test_a_missing_history_row_still_sweeps(monkeypatch):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            await _seed(store, row, "send-no-history")
            await store.submit(lambda c: (c.execute(
                "DELETE FROM v2_session_generation_history WHERE host=? AND session_name=?", (HOST, NAME)),
                c.commit()))
            await sessions.close(HOST, NAME, "fixture")
            assert _swept(await _latest(store, "send-no-history"))
        finally:
            store.stop()

    asyncio.run(go())


# -- after the sweep -----------------------------------------------------------

def test_late_proof_after_the_sweep_is_logged_and_never_promotes(monkeypatch, caplog):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            await _seed(store, row, "send-late")
            await sessions.close(HOST, NAME, "fixture")
            with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.store"):
                assert await store.promote_send_receipt_queued(TARGET, "send-late") is None
                again = await _seed(store, row, "send-late", state="landed", delivery="landed",
                                    reason=None, confirmed=True)
            assert again["reason"] == SWEPT_REASON
            assert _swept(await _latest(store, "send-late"))
            lines = [r.getMessage() for r in caplog.records if "late_proof_after_sweep" in r.getMessage()]
            assert len(lines) == 2 and all("request_id=send-late" in line for line in lines)
        finally:
            store.stop()

    asyncio.run(go())


def test_the_desktop_receipt_read_returns_the_swept_row_for_a_closed_target(monkeypatch):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            await _seed(store, row, "send-desktop", sender=None)
            await sessions.close(HOST, NAME, "fixture")
            assert sessions.get(TARGET) is None
            server = assemble_server(store=store, sessions=sessions)
            (reply,) = await server._dispatch(json.dumps(
                {"type": "send.receipt.get", "to_stream_id": TARGET, "request_id": "send-desktop"}))
            assert reply["type"] == "send.receipt.get.ok"
            (receipt,) = reply["receipts"]
            assert receipt["delivery"] == "not_landed" and receipt["reason"] == SWEPT_REASON
            assert await _notices(store) == []  # an operator send has no agent sender
        finally:
            store.stop()

    asyncio.run(go())


def test_a_close_in_the_proof_window_drops_the_foreground_final_append(tmp_path, monkeypatch):
    from test_send_semantics import FakeTmux, NAME as SEND_NAME, HOST as SEND_HOST, _new_comms

    async def go():
        tmux = FakeTmux(submit_on_paste=False)
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await sessions.open(SEND_HOST, SEND_NAME, provider="claude", bootstrap_state="ready")
            row = await store.fetch_session(SEND_HOST, SEND_NAME)
            closed = asyncio.Event()
            paste = tmux.paste

            async def paste_then_close(name, text):
                await paste(name, text)

                async def close():
                    await asyncio.sleep(0.05)
                    await store.mark_closed(SEND_HOST, SEND_NAME, closed_at="2026-11-30T00:00:00Z",
                                            pane_status="pane_dead", close_kind="session_close",
                                            expected_generation=row["session_generation"],
                                            death_evidence="terminated")
                    closed.set()

                asyncio.get_running_loop().create_task(close())

            monkeypatch.setattr(tmux, "paste", paste_then_close)
            result = await comms.send({"stream_id": f"{SEND_HOST}:{SEND_NAME}", "message": "work",
                                       "request_id": "send-window", "from_stream_id": SENDER})
            assert closed.is_set()
            assert result["delivery"] == "not_landed" and result["reason"] == SWEPT_REASON
            # Terminal, so no "confirmation pending, reconcile" advice (review F6).
            assert result.get("confirmation_pending") is not True and "reconcile" not in result
            states = await store.submit(lambda c: [tuple(r) for r in c.execute(
                "SELECT state, delivery, reason FROM v2_send_receipts WHERE request_id=? ORDER BY rowid",
                ("send-window",))])
            # The claim and the pre-paste anchor, then the sweep; the send's own
            # committed_pending_proof row was never appended.
            assert states[-1] == ("not_landed", "not_landed", SWEPT_REASON)
            assert {s[0] for s in states[:-1]} == {"accepted"} and len(states) == 3
            assert len(await _notices(store)) == 1
        finally:
            store.stop()

    asyncio.run(go())


def test_a_same_id_resubmit_after_a_same_name_reopen_pastes_once_into_the_new_seat(tmp_path):
    from test_send_semantics import FakeTmux, NAME as SEND_NAME, HOST as SEND_HOST, _new_comms

    async def go():
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        target = f"{SEND_HOST}:{SEND_NAME}"
        try:
            await sessions.open(SEND_HOST, SEND_NAME, provider="claude", bootstrap_state="ready")
            first = await store.fetch_session(SEND_HOST, SEND_NAME)
            await _seed(store, first, "send-again")
            await sessions._mark_closed_locked(SEND_HOST, SEND_NAME, "fixture",
                                               expected_generation=first["session_generation"],
                                               death_evidence="terminated")
            assert _swept(await _latest(store, "send-again", target=target))
            await sessions.open(SEND_HOST, SEND_NAME, provider="claude", bootstrap_state="ready")
            second = await store.fetch_session(SEND_HOST, SEND_NAME)
            assert second["session_generation"] != first["session_generation"]
            pastes = len(tmux.pastes)
            result = await comms.send({"stream_id": target, "message": "work", "request_id": "send-again"})
            assert len(tmux.pastes) == pastes + 1
            assert result["delivery"] == "landed"
            latest = await store.get_send_receipt(target, "send-again")
            assert latest["delivery"] == "landed"
        finally:
            store.stop()

    asyncio.run(go())


async def _bound_close_journey(tmp_path, monkeypatch, requests, *, between=None, during=None):
    """Sends of one text end `committed_pending_proof`, ingest binds one real
    USER echo to them, and `Sessions.close` (graph and lifecycle locks, as in
    production) closes the seat with confirmed death. Once the close's tracked
    follow-up task finishes, return each request's receipt as `send.receipt.get`
    reads it, and the notices (file store: the existing transition reads only a
    file-backed store). `during(sessions, close_task)` runs while the close does."""
    import comms as comms_module
    import test_send_semantics
    from test_send_semantics import FakeTmux, NAME as SEND_NAME, HOST as SEND_HOST, _new_comms

    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_POLL_S", 0.001)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _path: Store(str(tmp_path / "sessions.db")))
    class ClosableTmux(FakeTmux):
        """A live pane until killed, for the real close path (as `_Tmux`)."""
        has_session, session_state = _Tmux.has_session, _Tmux.session_state
        pane_pid, pane_identity, kill_session = _Tmux.pane_pid, _Tmux.pane_identity, _Tmux.kill_session
        live = True

    tmux = ClosableTmux(submit_on_paste=False)
    comms, store, sessions = _new_comms(tmux, tmp_path)
    target = f"{SEND_HOST}:{SEND_NAME}"
    try:
        await sessions.open(SEND_HOST, SEND_NAME, provider="claude", bootstrap_state="ready")
        row = await store.fetch_session(SEND_HOST, SEND_NAME)
        # Stamps are whole seconds; the transition refuses a claim in its birth second.
        await asyncio.sleep(1.05)
        for request in requests:
            result = await comms.send({"stream_id": target, "message": "read work", "request_id": request,
                                       "from_stream_id": SENDER})
            assert result["delivery"] == "committed_pending_proof"
        echo = {"kind": "USER", "stream_id": target, "provider": "claude", "uuid": "echo-bound",
                "text": tmux.pastes[0], "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        await store.append_session_event(target, echo, identity="echo-bound", limit=500)
        for request in requests:
            bound = await store.submit(lambda c: c.execute(
                "SELECT meta_json FROM v2_send_receipts WHERE request_id=? ORDER BY rowid DESC LIMIT 1",
                (request,)).fetchone()[0])
            assert json.loads(bound)["_input_proof"]["proof_event_id"]  # bound, still pending
        if between is not None:
            between(store, target)

        async def terminate_pane(_name):
            return "ok", "4242", {"reap_status": "reaped", "survivors": []}
        monkeypatch.setattr(sessions, "_terminate_pane", terminate_pane)
        close = asyncio.ensure_future(sessions.close(SEND_HOST, SEND_NAME, "fixture",
                                                     expected_generation=row["session_generation"]))
        if during is not None:
            await during(sessions, close)
        assert (await close)["failed"] is False
        await asyncio.gather(*getattr(store, "_after_close_tasks", ()))
        server = assemble_server(store=store, sessions=sessions)
        receipts = {}
        for request in requests:
            (reply,) = await server._dispatch(json.dumps(
                {"type": "send.receipt.get", "to_stream_id": target, "request_id": request}))
            (receipts[request],) = reply["receipts"]
        return receipts, await _notices(store)
    finally:
        store.stop()


def test_a_bound_echo_is_promoted_by_the_existing_transition_after_the_close(tmp_path, monkeypatch):
    """Review F1 (repair 2, option 2): the close skips a bound-echo row, the
    existing `late_user_proof` transition runs after the commit, and a row it
    promotes is not swept and tells no one."""
    async def go():
        receipts, notices = await _bound_close_journey(tmp_path, monkeypatch, ["send-bound"])
        receipt = receipts["send-bound"]
        assert receipt["delivery"] == "landed" and receipt["reason"] == "late_user_proof", receipt
        assert receipt["submission_confirmed"] is True
        assert notices == []

    asyncio.run(go())


def test_one_echo_for_two_identical_sends_promotes_neither_and_sweeps_both(tmp_path, monkeypatch):
    """Review re-read R1: one echo binds every identical pending send; the
    existing transition refuses (peers == 2), so both are swept with notices."""
    async def go():
        receipts, notices = await _bound_close_journey(tmp_path, monkeypatch, ["send-a", "send-b"])
        assert all(_swept(receipt) for receipt in receipts.values()), receipts
        keys = sorted(n["dedupe_key"].rsplit(":", 1)[0] for n in notices)
        assert keys == [f"send_swept:{TARGET_SEND}:send-a", f"send_swept:{TARGET_SEND}:send-b"]

    asyncio.run(go())


def test_a_slow_proof_after_the_close_holds_no_lock(tmp_path, monkeypatch):
    """Re-read R2: the existing transition (archive scan up to 3 s) runs in a
    tracked task after the close returns, so a graph-lock user is not blocked."""
    from store import Store as StoreClass

    reconcile = StoreClass.reconcile_send_receipt

    async def slow(self, *args, **kwargs):
        await asyncio.sleep(0.5)  # a slow archive scan
        return await reconcile(self, *args, **kwargs)
    monkeypatch.setattr(StoreClass, "reconcile_send_receipt", slow)
    waits = []

    async def acquire(sessions, close):
        await asyncio.sleep(0.1)
        started = time.monotonic()
        async with sessions._graph_lock:
            waits.append(time.monotonic() - started)

    async def go():
        receipts, notices = await _bound_close_journey(tmp_path, monkeypatch, ["send-bound"], during=acquire)
        assert waits and waits[0] < 0.2, waits
        receipt = receipts["send-bound"]
        assert receipt["delivery"] == "landed" and receipt["reason"] == "late_user_proof", receipt
        assert notices == []

    asyncio.run(go())


def test_a_bound_send_promoted_by_another_path_after_the_close_is_not_swept(tmp_path, monkeypatch):
    """Between the transition and the recheck, a late enqueue promotes the
    send; the recheck sees `landed` and sweeps nothing."""
    async def go():
        def promote_instead(store, target):
            async def other_path(to_stream_id, request_id, **_kwargs):
                return await store.promote_send_receipt_queued(to_stream_id, request_id)
            monkeypatch.setattr(store, "reconcile_send_receipt", other_path)

        receipts, notices = await _bound_close_journey(tmp_path, monkeypatch, ["send-bound"], between=promote_instead)
        receipt = receipts["send-bound"]
        assert receipt["delivery"] == "landed" and receipt["reason"] == "provider_queued", receipt
        assert notices == []

    asyncio.run(go())


def test_a_host_transfer_source_close_sweeps_a_composite_receipt_and_tells_no_one(monkeypatch):
    """Review F2: the composite owns the route and redelivers it to the
    successor, so its backend receipt is swept with no notice."""
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        composite = "localhost:s-sweep-composite"
        await store.open_session(HOST, "s-sweep-composite", visibility="visible", provider="composite")
        try:
            await _seed(store, row, "send-backend", sender=composite)
            result = await sessions.close(HOST, NAME, reason="committed host transfer",
                                          expected_generation=row["session_generation"], operator_confirm=True)
            assert result["failed"] is False
            assert _swept(await _latest(store, "send-backend"))
            assert await _notices(store) == []
        finally:
            store.stop()

    asyncio.run(go())


# -- the hourly line -----------------------------------------------------------

def test_the_hourly_line_counts_pending_receipts_by_seat_alive_and_gone(monkeypatch, caplog):
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        other = await store.open_session(HOST, "s-sweep-alive", visibility="visible", provider="claude")
        try:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 120))
            for target_row, request in ((row, "send-gone"), (other, "send-alive"), (other, "send-fresh")):
                await _seed(store, target_row, request)
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_send_receipts SET created_at=? WHERE request_id IN ('send-gone','send-alive')",
                (stamp,)), c.commit()))
            await store.submit(lambda c: (c.execute(
                "UPDATE sessions SET status='closed' WHERE session_name=?", (NAME,)), c.commit()))
            # A fixed clock: from a real monotonic start, (start + 3600) - start can
            # round to just under the hour and the window never rolls.
            timing = SendTiming(clock=lambda: 1000.0)
            timing.pending_probe = store.pending_send_receipt_counts
            with caplog.at_level(logging.INFO, logger="chat_streamd_v2.store"):
                timing.flush(4600.0)
                assert timing._pending_tasks, "the hour rolled and the pending probe was scheduled"
                await asyncio.wait_for(asyncio.gather(*timing._pending_tasks), 10)
            assert timing.failures == 0
            (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("send_pending ")]
            assert json.loads(line.split(" ", 1)[1]) == {
                "pending_over_60s_seat_alive": 1, "pending_over_60s_seat_gone": 1, "bound_unpromoted_over_60s": 0}
        finally:
            store.stop()

    asyncio.run(go())


def test_a_stuck_send_in_a_quiet_hour_is_counted_once(monkeypatch, caplog):
    """Review F3: the line covers the time since the previous window started,
    so a send that was fresh at the last roll is counted at the next one."""
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            await _seed(store, row, "send-stuck")
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200))
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_send_receipts SET created_at=? WHERE request_id='send-stuck'", (stamp,)), c.commit()))
            timing = SendTiming()
            timing.pending_probe = store.pending_send_receipt_counts
            with caplog.at_level(logging.INFO, logger="chat_streamd_v2.store"):
                # The previous roll was the stuck send itself, two quiet hours ago.
                timing.flush(timing._window_start + 7200)
                await asyncio.gather(*timing._pending_tasks)
            (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("send_pending ")]
            assert json.loads(line.split(" ", 1)[1]) == {
                "pending_over_60s_seat_alive": 1, "pending_over_60s_seat_gone": 0, "bound_unpromoted_over_60s": 0}
        finally:
            store.stop()

    asyncio.run(go())


def test_a_bound_echo_leaves_the_alarm_for_its_own_field(monkeypatch):
    """Planner diff read: a pending receipt whose echo ingest bound is counted
    as `bound_unpromoted_over_60s`, not in the seat-alive alarm."""
    async def go():
        store, sessions, row = await _fixture(monkeypatch)
        try:
            await _seed(store, row, "send-unbound")
            bound = await _seed(store, row, "send-bound")
            meta = {"_input_proof": {"proof_generation": row["session_generation"],
                                     "proof_session_created_at": row["created_at"], "proof_event_id": 7}}
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_send_receipts SET meta_json=? WHERE request_id='send-bound' AND rowid=?",
                (json.dumps(meta), bound["receipt_rowid"])), c.commit()))
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 120))
            await store.submit(lambda c: (c.execute("UPDATE v2_send_receipts SET created_at=?", (stamp,)), c.commit()))
            assert await store.pending_send_receipt_counts() == {
                "pending_over_60s_seat_alive": 1, "pending_over_60s_seat_gone": 0, "bound_unpromoted_over_60s": 1}
        finally:
            store.stop()

    asyncio.run(go())
