"""A preparation abandoned by an earlier daemon boot reconciles on exact proof."""
import asyncio
import json
import logging
import sqlite3

import pytest

from codex_rollout_norm import normalize_codex_rollout_record
from comms import Comms
from ingest import Ingest, IngestConfig
from ledger import Ledger
from main import assemble_sessions
from spawnctl import SpawnCtl
from store import Store
from test_tell_late_proof_controls import setup, short_initial_wait  # noqa: F401


class DaemonKilled(BaseException):
    pass


def native_event(wire):
    return normalize_codex_rollout_record({"type": "response_item", "timestamp": "2026-11-29T18:00:00Z",
        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": wire}]}},
        host="localhost", session_name="v2-late-proof", session_id="native-session")[0]


async def ingest(store, target, wire, ingress, identity="native-exact-input"):
    event = native_event(wire)
    assert event["kind"] == "TELL"
    if ingress == "single":
        return await store.append_session_event(target, event, identity=identity, limit=500)
    return (await store.append_session_events_lifecycle_cas(
        [{"stream_id": target, "event": event, "identity": identity}], limit=500))[0]


async def peer_setup(path):
    store, sessions, comms, tmux, request = await setup(path)
    sender = "localhost:v2-sender"
    request.update(from_stream_id=sender, _auth_context={"stream_id": sender, "token_verified": True})
    return store, sessions, comms, tmux, request


async def killed_before_finalize(path, *, ingest_before_death=None):
    """Boot 1: persist the preparation, paste once, then die before finalize."""
    store, sessions, comms, tmux, request = await peer_setup(path)
    promote = store.promote_tell_delivery
    seq = None
    async def die(*args, **kwargs):
        nonlocal seq
        if kwargs.get("prepared_result") is None:
            return await promote(*args, **kwargs)
        if ingest_before_death:
            seq = await ingest(store, request["stream_id"], tmux.pastes[0], ingest_before_death)
            # The live sender still owns this preparation: ingest must not take it.
            held = await store.get_tell_delivery(request["tell_id"])
            assert held["delivery"]["delivery_status"] == "proof_unavailable"
            assert held["delivery"]["submission_attempts"] == 0
        raise DaemonKilled()
    store.promote_tell_delivery = die
    try:
        with pytest.raises(DaemonKilled):
            await comms.tell(request)
        prepared = await store.get_tell_delivery(request["tell_id"])
        assert prepared["delivery"]["prepared_boot_id"] == store.boot_id
        assert "prepared_boot_id" not in prepared["reply"]
        assert len(tmux.pastes) == 1
    finally:
        store.stop()
    return tmux, request, prepared, seq


async def reboot(path, tmux):
    store = Store(str(path)); store.start()
    sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
    await sessions.refresh()
    return store, sessions, Comms(store, sessions, SpawnCtl(store, sessions, tmux=tmux))


def assert_promoted(saved, prepared, seq):
    for part in (saved["reply"], saved["delivery"]):
        assert part["delivery_status"] == "delivered" and part["submission_confirmed"] is True
        assert part["proof_event_id"] == seq and part["submission_attempts"] == 1
    assert saved["ledger_row_id"] == prepared["ledger_row_id"]


async def native_occurrences(store, target, wire):
    from tell_proof import delivery_wire
    tail = await store.fetch_session_event_tail(target, limit=500)
    return sum(1 for event in tail if delivery_wire(event) == wire)


@pytest.mark.parametrize("ingress", ["single", "batch"])
def test_ingest_after_restart_promotes_earlier_boot_preparation_before_any_replay(tmp_path, ingress):
    async def run():
        path = tmp_path / "boot.db"
        tmux, request, prepared, _ = await killed_before_finalize(path)
        store, sessions, comms = await reboot(path, tmux)
        try:
            assert store.boot_id != prepared["delivery"]["prepared_boot_id"]
            seq = await ingest(store, request["stream_id"], tmux.pastes[0], ingress)
            assert seq
            saved = await store.get_tell_delivery(request["tell_id"])  # plain read, no same-ID tell yet
            assert_promoted(saved, prepared, seq)
            assert await native_occurrences(store, request["stream_id"], tmux.pastes[0]) == 1
            assert len(tmux.pastes) == 1 and tmux.enter_only == 0
            assert await ingest(store, request["stream_id"], tmux.pastes[0], ingress) is None
            assert await store.get_tell_delivery(request["tell_id"]) == saved
            assert await store.reconcile_prior_boot_tells() == 0
            replay = await comms.tell(request)
            assert replay["duplicate"] and replay["proof_event_id"] == seq
            assert len(tmux.pastes) == 1 and tmux.enter_only == 0
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("ingress", ["single", "batch"])
def test_boot_sweep_promotes_input_the_dead_boot_already_ingested(tmp_path, ingress):
    async def run():
        path = tmp_path / "boot.db"
        tmux, request, prepared, seq = await killed_before_finalize(path, ingest_before_death=ingress)
        assert seq
        store, sessions, comms = await reboot(path, tmux)
        try:
            assert (await store.get_tell_delivery(request["tell_id"]))["delivery"]["delivery_status"] \
                == "proof_unavailable"
            assert await store.reconcile_prior_boot_tells() == 1
            saved = await store.get_tell_delivery(request["tell_id"])
            assert_promoted(saved, prepared, seq)
            assert await store.reconcile_prior_boot_tells() == 0
            assert await store.get_tell_delivery(request["tell_id"]) == saved
            assert await native_occurrences(store, request["stream_id"], tmux.pastes[0]) == 1
            assert len(tmux.pastes) == 1 and tmux.enter_only == 0
        finally:
            store.stop()
    asyncio.run(run())


def test_boot_sweep_without_proof_keeps_custody(tmp_path):
    async def run():
        path = tmp_path / "boot.db"
        tmux, request, prepared, _ = await killed_before_finalize(path)
        store, sessions, comms = await reboot(path, tmux)
        try:
            assert await store.reconcile_prior_boot_tells() == 0
            assert await store.get_tell_delivery(request["tell_id"]) == prepared
            await ingest(store, request["stream_id"], tmux.pastes[0].replace("same input", "other input"), "single")
            assert await store.get_tell_delivery(request["tell_id"]) == prepared
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("ingress", ["single", "batch"])
def test_unstamped_preparation_is_unchanged_by_ingest_and_sweep(tmp_path, ingress):
    async def run():
        path = tmp_path / "boot.db"
        tmux, request, prepared, _ = await killed_before_finalize(path)
        store = Store(str(path)); store.start()
        def unstamp(conn):
            payload = json.loads(conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?",
                                              (request["tell_id"],)).fetchone()[0])
            payload["delivery"].pop("prepared_boot_id")
            conn.execute("UPDATE v2_tell_deliveries SET reply=? WHERE tell_id=?",
                         (json.dumps(payload), request["tell_id"]))
            conn.commit()
        await store.submit(unstamp)
        legacy = await store.get_tell_delivery(request["tell_id"])
        store.stop()
        store, sessions, comms = await reboot(path, tmux)
        try:
            assert await store.reconcile_prior_boot_tells() == 0
            assert await ingest(store, request["stream_id"], tmux.pastes[0], ingress)
            assert await store.reconcile_prior_boot_tells() == 0
            assert await store.get_tell_delivery(request["tell_id"]) == legacy
            assert len(tmux.pastes) == 1 and tmux.enter_only == 0
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("ingress", ["single", "batch"])
def test_current_boot_preparation_stays_excluded(tmp_path, ingress):
    async def run():
        path = tmp_path / "boot.db"
        store, sessions, comms, tmux, request = await peer_setup(path)
        promote = store.promote_tell_delivery
        async def stall(*args, **kwargs):
            if kwargs.get("prepared_result") is not None:
                raise RuntimeError("finalizer unavailable")
            return await promote(*args, **kwargs)
        store.promote_tell_delivery = stall
        try:
            with pytest.raises(RuntimeError):
                await comms.tell(request)
            prepared = await store.get_tell_delivery(request["tell_id"])
            assert prepared["delivery"]["prepared_boot_id"] == store.boot_id
            await ingest(store, request["stream_id"], tmux.pastes[0], ingress)
            assert await store.reconcile_prior_boot_tells() == 0
            assert await store.get_tell_delivery(request["tell_id"]) == prepared
        finally:
            store.stop()
    asyncio.run(run())


def test_boot_sweep_skips_a_raising_row_and_promotes_the_rest(tmp_path, caplog):
    async def run():
        path = tmp_path / "boot.db"
        tmux, request, prepared, seq = await killed_before_finalize(path, ingest_before_death="single")
        store, sessions, comms = await reboot(path, tmux)
        try:
            def plant_bad_rows(conn):
                # Earlier-boot candidates on another target, on both sides of the
                # good row, so one raises before it whatever the scan order.
                payload = json.loads(conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?",
                                                  (request["tell_id"],)).fetchone()[0])
                for rowid, tell_id in ((-1, "bad-before"), (1_000_000, "bad-after")):
                    payload["delivery"].update(tell_id=tell_id, to_stream_id="localhost:v2-other")
                    conn.execute("INSERT INTO v2_tell_deliveries(rowid,tell_id,reply,created_at) "
                                 "VALUES (?,?,?,0)", (rowid, tell_id, json.dumps(payload)))
                conn.commit()
            await store.submit(plant_bad_rows)
            promote, tried = store.promote_tell_delivery, []
            async def writer_error(tell_id, *args, **kwargs):
                tried.append(tell_id)
                if tell_id.startswith("bad-"):
                    raise sqlite3.OperationalError("disk I/O error")
                return await promote(tell_id, *args, **kwargs)
            store.promote_tell_delivery = writer_error
            with caplog.at_level(logging.INFO, logger="chat_streamd_v2.store"):
                assert await store.reconcile_prior_boot_tells() == 1
            assert sorted(tried) == ["bad-after", "bad-before", request["tell_id"]]
            assert_promoted(await store.get_tell_delivery(request["tell_id"]), prepared, seq)
            for tell_id in ("bad-before", "bad-after"):
                assert f"skipped tell_id={tell_id}: disk I/O error" in caplog.text
            assert "candidates=3 promoted=1 elapsed_ms=" in caplog.text
        finally:
            store.stop()
    asyncio.run(run())


def test_boot_id_is_absent_from_client_and_cli_surfaces(tmp_path):
    async def run():
        path = tmp_path / "boot.db"
        tmux, request, prepared, _ = await killed_before_finalize(path)
        dead_boot = prepared["delivery"]["prepared_boot_id"]
        store, sessions, comms = await reboot(path, tmux)
        try:
            target = request["stream_id"]
            seq = await ingest(store, target, tmux.pastes[0], "single")
            replay = await comms.tell(request)
            fresh = await comms.tell(dict(request, tell_id="after-reboot", message="fresh input"))
            ledger = Ledger(store, sessions)
            host, _, name = target.partition(":")
            surfaces = {
                "tell.ok replay": replay,
                "tell.ok fresh": fresh,
                "ledger_get": await ledger.ledger_get({"tell_id": request["tell_id"]}),
                "inbound_audit": await ledger.inbound_audit({"host": host, "session_name": name}),
                "send-receipt": await store.get_send_receipt(target, request["tell_id"]),
                "inventory": [sessions.list_open(), await store.list_open_sessions_with_event_summary()],
                "proof tail": await store.fetch_session_event_tail_for_proof(
                    target, after_daemon_seq=0, limit=50),
                "history tail": await store.fetch_session_event_tail(target, limit=50),
            }
            assert surfaces["tell.ok replay"]["proof_event_id"] == seq
            assert surfaces["ledger_get"]["tell"]["delivery_status"] == "delivered"
            assert surfaces["send-receipt"] is None  # tells write no send receipt
            for name, frame in surfaces.items():
                text = json.dumps(frame, default=str)
                for boot in (dead_boot, store.boot_id):
                    assert boot not in text, name
                assert "prepared_boot_id" not in text, name
        finally:
            store.stop()
    asyncio.run(run())


def test_ingest_sweeps_once_after_its_first_completed_pass(monkeypatch):
    calls = []

    class SweepStore:
        async def reconcile_prior_boot_tells(self):
            calls.append(("sweep", passes))
            return 0

    job = Ingest(SweepStore(), None, None, None, local_host="test", recent_limit=1,
                 config=IngestConfig(first_delay_s=0))
    passes = 0
    async def run_pass():
        nonlocal passes
        passes += 1
        if passes == 1:
            raise RuntimeError("first pass fails")
        if passes == 4:
            raise asyncio.CancelledError
        return 0
    async def no_sleep(delay):
        return None
    monkeypatch.setattr(job, "run_pass", run_pass)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(job.run_forever())
    assert calls == [("sweep", 2)]


def test_failing_sweep_is_not_an_ingest_pass_failure(monkeypatch, caplog):
    calls, delays = [], []

    class SweepStore:
        async def reconcile_prior_boot_tells(self):
            calls.append(("sweep", passes))
            raise RuntimeError("sweep fails")

    job = Ingest(SweepStore(), None, None, None, local_host="test", recent_limit=1,
                 config=IngestConfig(first_delay_s=0, interval_s=7, backoff_base_s=1))
    passes = 0
    async def run_pass():
        nonlocal passes
        passes += 1
        if passes == 3:
            raise asyncio.CancelledError
        return 0
    async def record_sleep(delay):
        delays.append(delay)
    real_timeout = asyncio.timeout

    def record_wait(delay):
        # Ingest waits its turn as one bounded wait on the hint event (S2 PR 2).
        delays.append(delay)
        return real_timeout(0)
    monkeypatch.setattr(job, "run_pass", run_pass)
    monkeypatch.setattr(asyncio, "sleep", record_sleep)
    monkeypatch.setattr(asyncio, "timeout", record_wait)
    with caplog.at_level(logging.WARNING, logger="chat_streamd_v2.ingest"):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(job.run_forever())
    assert calls == [("sweep", 1)]  # one attempt per boot, not repeated
    assert delays == [0, 7, 7]  # the next pass keeps the ordinary cadence: no backoff
    assert "prior-boot tell sweep failed; not retried this boot: sweep fails" in caplog.text
    assert "ingest pass failed" not in caplog.text
