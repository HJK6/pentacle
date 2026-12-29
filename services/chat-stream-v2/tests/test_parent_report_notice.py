"""A busy parent's original report carrier, through the real report and tmux staging paths."""
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from agent_stop import Agents
from ledger import Ledger, child_report_ready_tell_id
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_outbound_notices import _stored_notice
from test_thread_peer_ingress import setup_filing
from thread_delivery_events import outbox_audit
from thread_tags import timestamp
from tmux_transport import Tmux

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
REPORT = "busy-parent"
NOTICE = child_report_ready_tell_id(REPORT)


async def event(h, kind, text, identity):
    await h.store.append_session_event(h.parent, {
        "kind": kind, "text": text, "provider": "claude", "timestamp": timestamp(),
        "raw": {"jsonl_record_uuid": identity},
    }, identity=identity, limit=100)


async def prepare(h, monkeypatch, failure, parent=SEAT_B):
    h.parent = parent
    await setup_filing(h)
    h.server.ledger = Ledger(h.store, sessions=h.sessions, comms=h.comms)
    h.comms.ingest = SimpleNamespace(hint=lambda *_: False, generation_of=lambda r: r["session_generation"])
    monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == parent)
    await h.store.update_session(*h.sessions.split(SENDER), parent_stream_id=parent)
    await h.sessions.refresh()
    h.staged, h.pastes, h.keys = [], [], []
    pane = Tmux(host=SEAT_B.split(":")[0], agents=Agents())

    async def run(verb, *args, **opts):
        if verb == "load-buffer":
            h.staged.append(Path(args[-1]).read_text())
            if failure == "move" and len(h.staged) == 1:
                await h.move_to_b()
        if verb == "capture-pane" and failure == "choice" and len(h.staged) == 1:
            return 0, "Allow this action?\n❯ 1. Yes\n  2. No"
        if verb == "paste-buffer":
            h.pastes.append(h.staged[-1])
        if verb == failure and len(h.staged) == 1:
            return 1, "transient failure"
        if verb == "send-keys":
            h.keys.append(args[-1])
            if failure != "late" and not getattr(h, "withhold", False):
                await event(h, "USER", h.pastes[-1], "proof")
        return (0, "0  %1") if verb == "display-message" else (0, "")

    pane.run = run
    monkeypatch.setattr(h.tmux, "paste", pane.paste)
    await event(h, "TOOL_USE", "running", "before")
    h.report = {"type": "report", "from_stream_id": SENDER, "report_id": REPORT,
                "msg_id": 0, "status": "done", "summary": "Private completed work for the busy parent",
                "findings": [], "no_findings": True, "next_action": "Read this report", "_auth_context": h.peer()}
    result = await h.server._on_report(h.report)
    assert result["durability_ack"]
    await event(h, "TOOL_RESULT", "finished", "after")
    await event(h, "USER", "unrelated input", "unrelated")
    return h.server.ledger.outbound


@pytest.mark.parametrize("failure", ["load-buffer", "choice"])
def test_failed_load_before_input_recovers_once(tmp_path, monkeypatch, failure):
    async def journey(h):
        queue = await prepare(h, monkeypatch, failure)
        row = await _stored_notice(h.store, NOTICE)
        assert not await h.store.get_tell_delivery(NOTICE)
        assert row["next_attempt_at"] <= time.time() + 5
        assert len(h.staged) == 1 and not h.pastes
        assert await queue.deliver_now(NOTICE)
        assert (await h.server._on_report(h.report))["durability_ack"]
        assert len(h.staged) == 2 and h.pastes == [h.staged[0]] and len(h.keys) == 1
        assert (await _stored_notice(h.store, NOTICE))["delivered_at"]
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("failure", ["paste-buffer", "late"])
def test_possible_input_warns_once_then_proof_clears(tmp_path, monkeypatch, failure):
    async def journey(h):
        queue = await prepare(h, monkeypatch, failure)
        digest = h.composite.front_desk_digest
        digest.mode = "on"
        now = time.time() + 180
        await queue.deliver_now(NOTICE)
        assert len(h.pastes) == 1 and len(h.keys) == int(failure == "late")
        audit = await h.store.read_feature(lambda conn: outbox_audit(conn, now=now))
        assert [r["notice_id"] for r in audit["overdue"]] == [NOTICE]
        for _ in range(2):
            await digest.tick(now=now)
        warning, = await digest._rows(SEAT_A)
        assert NOTICE in warning["body"] and SEAT_B in warning["body"]
        assert h.report["summary"] not in warning["body"]
        await event(h, "USER", h.pastes[0], "proof")
        assert await queue.deliver_now(NOTICE)
        await digest.tick(now=now + 180)
        assert not await digest._rows(SEAT_A)
        assert not digest.offers
        assert not (await h.store.read_feature(lambda conn: outbox_audit(conn, now=now + 180)))["overdue"]
        assert len(h.pastes) == 1 and len(h.keys) == int(failure == "late")
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("legacy", [False, True])
def test_receipt_loss_never_reopens_possible_input(tmp_path, monkeypatch, legacy):
    async def journey(h):
        queue = await prepare(h, monkeypatch, "late")
        def lose_receipt(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (NOTICE,))
                if legacy:
                    conn.execute("UPDATE v2_outbound_notices SET metadata=json_remove(metadata,"
                                 "'$.report_input','$.report_claim','$.report_reserved_at') WHERE notice_id=?", (NOTICE,))
        await h.store.submit(lose_receipt)
        await queue.deliver_now(NOTICE)
        assert len(h.pastes) == len(h.keys) == 1
        now = time.time() + 180
        audit = await h.store.read_feature(lambda conn: outbox_audit(conn, now=now))
        assert [r["notice_id"] for r in audit["overdue"]] == [NOTICE]
        digest = h.composite.front_desk_digest
        await digest.tick(now=now)
        assert len(await digest._rows(SEAT_A)) == 1
    _run(tmp_path, journey, front_desk=True)


def test_reclaim_by_same_owner_fences_staged_worker(tmp_path, monkeypatch):
    async def journey(h):
        queue = await prepare(h, monkeypatch, "load-buffer")
        async def claim():
            return await h.store.claim_outbound_notice(NOTICE, owner=queue.owner, lease_s=60, force=True)
        first = await claim()
        def expire(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (NOTICE,))
        await h.store.submit(expire)
        second = await claim()
        assert second["attempts"] == first["attempts"] + 1
        assert not await h.store.claim_outbound_notice(
            NOTICE, owner=first["lease_owner"], lease_s=60, renew=True)
        assert await queue._deliver_claimed(first) == "retry"
        assert not h.pastes and not await h.store.get_tell_delivery(NOTICE)
        assert await queue._deliver_claimed(second) == "delivered"
        assert len(h.pastes) == len(h.keys) == 1
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("failure", ["load-buffer", "paste-buffer", "late"])
def test_restart_observes_the_paste_boundary(tmp_path, monkeypatch, failure):
    from store import Store
    import test_send_semantics

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "daemon.db")))

    async def journey(h):
        await prepare(h, monkeypatch, failure)
        h.store.stop()
        h.store.start()
        queue = Ledger(h.store, sessions=h.sessions, comms=h.comms).outbound
        if failure != "load-buffer":
            assert not await queue.deliver_now(NOTICE)
            await event(h, "USER", h.pastes[0], "proof")
        assert await queue.deliver_now(NOTICE)
        assert len(h.pastes) == 1 and len(h.keys) == int(failure != "paste-buffer")
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("deadline", [True, False])
def test_withdrawal_keeps_unrelated_member(tmp_path, monkeypatch, deadline):
    from thread_delivery_cutover import attachment_allowed

    async def journey(h):
        queue = await prepare(h, monkeypatch, "late")
        digest = h.composite.front_desk_digest
        digest.mode = "on"
        await h.store.enqueue_outbound_notice(notice_id="other", tell_id="other", kind="front_desk_held",
            dedupe_key="other", recipient_stream_id=SEAT_A, body="Other work", metadata={"root_generation": h.gen[SEAT_A]})
        now = time.time() + 180
        await digest.tick(now=now)
        batch, = digest.offers
        assert NOTICE in digest.offers[batch]["body"] and "Other work" in digest.offers[batch]["body"]
        if deadline:
            await digest.tick(now=now + digest.deadline_s())
            assert not digest.offers
        await event(h, "USER", h.pastes[0], "proof")
        assert await queue.deliver_now(NOTICE)
        assert not await h.store.read_feature(lambda conn: attachment_allowed(
            conn, SEAT_A, h.gen[SEAT_A], {"batch_ids": [batch]}))
        assert not await queue.deliver_now(batch)
        await digest.tick(now=now)
        other, = digest.offers.values()
        assert "Other work" in other["body"] and NOTICE not in other["body"]
        assert len(h.pastes) == len(h.keys) == 1
    _run(tmp_path, journey, front_desk=True)


def test_safe_retry_cannot_cross_parent_generation(tmp_path, monkeypatch):
    async def journey(h):
        queue = await prepare(h, monkeypatch, "load-buffer")
        def replace_parent(conn):
            with conn:
                conn.execute("UPDATE v2_session_generations SET generation='replacement' "
                             "WHERE host=? AND session_name=?", h.sessions.split(SEAT_B))
        await h.store.submit(replace_parent)
        assert not await queue.deliver_now(NOTICE)
        assert not h.pastes and not h.keys
        assert not await h.store.get_tell_delivery(NOTICE)
    _run(tmp_path, journey, front_desk=True)


def test_digest_poll_warns_during_backoff_then_delivers_once(tmp_path, monkeypatch):
    from outbound_notices import NOTICE_BACKOFF_MAX_S, NOTICE_INTERVAL_S

    async def journey(h):
        queue = await prepare(h, monkeypatch, "late")
        digest = queue.front_desk_digest = h.composite.front_desk_digest
        digest.mode = "on"
        start = time.time()
        def age(conn):
            with conn:
                conn.execute("UPDATE v2_tell_deliveries SET created_at=? WHERE tell_id=?",
                             (start - 125, NOTICE))
                conn.execute("UPDATE v2_outbound_notices SET next_attempt_at=? WHERE notice_id=?",
                             (start + NOTICE_BACKOFF_MAX_S, NOTICE))
        await h.store.submit(age)
        assert 125 + NOTICE_INTERVAL_S <= 180
        assert not (await h.store.read_feature(lambda c: outbox_audit(c, now=start-6)))["overdue"]
        await queue.drain_once()
        batch, = digest.offers
        assert NOTICE in digest.offers[batch]["body"]
        await digest.tick(now=start + digest.deadline_s() + 5)
        await queue.deliver_now(batch)
        await queue.deliver_now(batch)
        assert len(h.pastes) == 2 and h.pastes[1].count(NOTICE) == 1
        assert h.report["summary"] not in h.pastes[1]
        await event(h, "USER", h.pastes[0], "proof")
        assert await queue.deliver_now(NOTICE)
        await digest.tick()
        assert not digest.offers and not await digest._rows(SEAT_A)
        assert not (await h.store.read_feature(outbox_audit))["overdue"]
        assert len(h.pastes) == 2
    _run(tmp_path, journey, front_desk=True)


def test_late_proof_keeps_settlement_history_and_clears_warning(tmp_path, monkeypatch):
    from outbound_notices import _iso_from_epoch

    async def journey(h):
        queue = await prepare(h, monkeypatch, "late")
        digest = h.composite.front_desk_digest
        digest.mode = "on"
        await digest.tick(now=time.time() + 180)
        assert digest.offers
        def age(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET created_at=? WHERE notice_id=?",
                             (_iso_from_epoch(time.time() - 1801), NOTICE))
        await h.store.submit(age)
        assert not await queue.deliver_now(NOTICE)
        settled = await _stored_notice(h.store, NOTICE)
        assert settled["terminal_reason"].startswith("unproved_after_deadline")
        await event(h, "USER", h.pastes[0], "proof")
        await h.comms.reconcile_notification_answer(NOTICE, SEAT_B, h.gen[SEAT_B])
        await digest.tick(now=time.time() + 1802)
        assert not digest.offers and not await digest._rows(SEAT_A)
        saved = await _stored_notice(h.store, NOTICE)
        assert saved["terminal_at"] == settled["terminal_at"]
        assert json.loads(saved["metadata"])["late_proof"]["proof_event_id"]
        assert not await queue.deliver_now(NOTICE)
        assert len(h.pastes) == len(h.keys) == 1
    _run(tmp_path, journey, front_desk=True)


def test_stale_staging_failure_cannot_release_new_lease(tmp_path, monkeypatch):
    async def journey(h):
        queue = await prepare(h, monkeypatch, "load-buffer")
        # A stalled load resumes with an error after a second claim by the same worker.
        async def overlap(name, text, **kwargs):
            from sessions import VerbError
            def expire(conn):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (NOTICE,))
            await h.store.submit(expire)
            h.newest = await h.store.claim_outbound_notice(NOTICE, owner=queue.owner, lease_s=60, force=True)
            raise VerbError("paste_failed", "failed while staging", phase="not_started")

        monkeypatch.setattr(h.tmux, "paste", overlap)
        assert not await queue.deliver_now(NOTICE)
        assert (await _stored_notice(h.store, NOTICE))["lease_owner"] == h.newest["lease_owner"]
        assert not h.pastes
    _run(tmp_path, journey, front_desk=True)


def test_proof_while_deadline_batch_is_staged_prevents_paste(tmp_path, monkeypatch):
    async def journey(h):
        queue = await prepare(h, monkeypatch, "late")
        digest = h.composite.front_desk_digest
        digest.mode = "on"
        await digest.tick(now=time.time() + 180)
        batch, = digest.offers
        await digest.tick(now=time.time() + digest.deadline_s() + 5)
        paste = h.tmux.paste
        entered = []

        async def interleave(name, text, *, before_body):
            async def stage():
                entered.append(name)
                await event(h, "USER", h.pastes[0], "proof")
                assert await queue.deliver_now(NOTICE)
                await before_body()
            await paste(name, text, before_body=stage)

        monkeypatch.setattr(h.tmux, "paste", interleave)
        assert not await queue.deliver_now(batch)
        assert entered and len(h.pastes) == len(h.keys) == 1
        assert not await h.store.get_tell_delivery(batch)
        assert (await _stored_notice(h.store, batch))["terminal_reason"] == "report_warning_withdrawn"
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("failure", ["load-buffer", "paste-buffer"])
@pytest.mark.parametrize("transfer", [False, True], ids=["desk", "watch"])
def test_only_unreserved_report_follows_desk_move(tmp_path, monkeypatch, failure, transfer):
    async def journey(h):
        queue = await prepare(h, monkeypatch, failure, parent=SEAT_A)
        if transfer:
            await h.store.transfer_watch_custody(SEAT_A, h.gen[SEAT_A], SEAT_B, h.gen[SEAT_B])
            expected = SEAT_B if failure == "load-buffer" else SEAT_A
            assert (await _stored_notice(h.store, NOTICE))["recipient_stream_id"] == expected
        await h.move_to_b()
        if failure == "load-buffer":
            assert not h.pastes and not await h.store.get_tell_delivery(NOTICE)
            h.parent = SEAT_B
            monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_B)
            assert await queue.deliver_now(NOTICE)
            assert len(h.pastes) == len(h.keys) == 1
            assert (await _stored_notice(h.store, NOTICE))["recipient_stream_id"] == SEAT_B
        else:
            assert not await queue.deliver_now(NOTICE)
            assert len(h.pastes) == 1 and not h.keys
            assert (await _stored_notice(h.store, NOTICE))["recipient_stream_id"] == SEAT_A
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("prove_early", [False, True])
def test_choice_outlasts_settlement_before_first_input(tmp_path, monkeypatch, prove_early):
    from outbound_notices import _iso_from_epoch

    async def journey(h):
        queue = await prepare(h, monkeypatch, "choice")
        digest = h.composite.front_desk_digest
        digest.mode = "on"

        def hold(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET created_at=? WHERE notice_id=?",
                             (_iso_from_epoch(time.time() - 31 * 60), NOTICE))

        await h.store.submit(hold)
        await digest.tick()
        assert not h.pastes and not await digest._rows(SEAT_A)
        h.withhold = True
        assert not await queue.deliver_now(NOTICE)
        settled = await _stored_notice(h.store, NOTICE)
        assert settled["terminal_reason"].startswith("unproved_after_deadline")
        now = time.time()
        await digest.tick(now=now + 60)
        assert not digest.offers
        if not prove_early:
            for _ in range(2):
                await digest.tick(now=now + 125)
            warning, = await digest._rows(SEAT_A)
            assert NOTICE in warning["body"]
        await event(h, "USER", h.pastes[0], "proof")
        await h.comms.reconcile_notification_answer(NOTICE, SEAT_B, h.gen[SEAT_B])
        await digest.tick(now=now + 360)
        assert not digest.offers and not await digest._rows(SEAT_A)
        assert (await _stored_notice(h.store, NOTICE))["terminal_at"] == settled["terminal_at"]
        assert len(h.pastes) == len(h.keys) == 1
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("attempts,reason", [(0, None), (1, "choice_list_open"), (1, "screen_unreadable")])
def test_legacy_hold_without_an_input_clock_stays_quiet(tmp_path, monkeypatch, attempts, reason):
    async def journey(h):
        await prepare(h, monkeypatch, "choice")

        def legacy(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET attempts=?,last_error=?,metadata=json_remove("
                             "metadata,'$.report_input','$.report_claim','$.report_reserved_at') WHERE notice_id=?",
                             (attempts, reason, NOTICE))

        await h.store.submit(legacy)
        now = time.time() + 300
        await h.composite.front_desk_digest.tick(now=now)
        assert not await h.composite.front_desk_digest._rows(SEAT_A)
        assert not (await h.store.read_feature(lambda c: outbox_audit(c, now=now)))["overdue"]
        assert not h.pastes
    _run(tmp_path, journey, front_desk=True)


def test_desk_moves_after_staging_before_reservation(tmp_path, monkeypatch):
    async def journey(h):
        queue = await prepare(h, monkeypatch, "move", parent=SEAT_A)
        row = await _stored_notice(h.store, NOTICE)
        assert len(h.staged) == 1 and not h.pastes and not await h.store.get_tell_delivery(NOTICE)
        assert not row["terminal_at"] and not row["delivered_at"]

        def expire(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (NOTICE,))

        await h.store.submit(expire)
        h.parent = SEAT_B
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_B)
        assert await queue.deliver_now(NOTICE)
        assert (await _stored_notice(h.store, NOTICE))["recipient_stream_id"] == SEAT_B
        assert h.pastes == [h.staged[0]] and len(h.keys) == 1
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("transfer", [False, True], ids=["desk", "watch"])
@pytest.mark.parametrize("attempted", [False, True], ids=["fresh", "lost-receipt"])
def test_legacy_report_recipient_after_move(tmp_path, monkeypatch, transfer, attempted):
    async def journey(h):
        queue = await prepare(h, monkeypatch, "late" if attempted else "choice", parent=SEAT_A)

        def legacy(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (NOTICE,))
                conn.execute("UPDATE v2_outbound_notices SET metadata=json_remove(metadata,"
                             "'$.report_input','$.report_claim','$.report_reserved_at') WHERE notice_id=?", (NOTICE,))

        await h.store.submit(legacy)
        if transfer:
            await h.store.transfer_watch_custody(SEAT_A, h.gen[SEAT_A], SEAT_B, h.gen[SEAT_B])
        await h.move_to_b()
        h.parent = SEAT_B
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_B)
        assert (await queue.deliver_now(NOTICE)) == (not attempted)
        row = await _stored_notice(h.store, NOTICE)
        target = SEAT_A if attempted else SEAT_B
        assert row["recipient_stream_id"] == target
        assert json.loads(row["metadata"])["root_generation"] == h.gen[target]
        assert len(h.pastes) == len(h.keys) == 1
        if attempted:
            digest = h.composite.front_desk_digest
            await digest.tick(now=time.time() + 180)
            warning, = await digest._rows(SEAT_B)
            assert NOTICE in warning["body"] and SEAT_A in warning["body"]
    _run(tmp_path, journey, front_desk=True)


def test_warning_read_timeout_rechecks_in_digest_writer(tmp_path, monkeypatch):
    import parent_report_notice
    from store import FeatureReadTimeout

    async def journey(h):
        await prepare(h, monkeypatch, "late")
        digest = h.composite.front_desk_digest
        digest.mode = "on"
        now = time.time() + 180
        original = parent_report_notice.uncertain
        reads = 0

        def timeout_once(conn, at, *, unqueued=False):
            nonlocal reads
            if unqueued:
                reads += 1
                if reads == 1:
                    raise FeatureReadTimeout("warning lookup timed out")
            return original(conn, at, unqueued=unqueued)

        monkeypatch.setattr(parent_report_notice, "uncertain", timeout_once)
        await digest.tick(now=now)
        assert reads == 2
        warning, = await digest._rows(SEAT_A)
        assert NOTICE in warning["body"]
        await digest.tick(now=now)
        assert await digest._rows(SEAT_A) == [warning]
        assert len(h.pastes) == 1
    _run(tmp_path, journey, front_desk=True)
