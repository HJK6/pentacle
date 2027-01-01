"""Idempotent-replay coverage for daemon-v2 send (desktop fourfold-send incident).

Regression for spec_pentacle__desktop_duplicate_send_2026_09: one operator
desktop message produced four provider USER records because the client's retry
path keeps the optimistic_id STABLE and rotates only the request_id, while the
daemon send lane keyed idempotency on request_id alone and "deliberately adds no
dedupe". A retry (rotated request_id) therefore landed a fresh delivery each time.

An operator retry reuses its logical message number in the same recipient
session. The stored sender, text and attachments must also match. A deliberate
second send gets its own number even when the words have not changed.

These are in-process component tests with real Comms/Store/Sessions/SpawnCtl
and fake transport, hosts and blobs. See docs/TEST_COVERAGE.md for the separate
receipt reconciliation, disconnect and client boundaries.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from test_send_semantics import FakeTmux, FakeBlobStore, VALID, _new_comms, _open, HOST, NAME, _run  # noqa: F401
from store import Store, iso_now


STREAM = f"{HOST}:{NAME}"
AUTH = {"operator_principal": "operator:op-1", "operator_authenticated": True}
BODY = "teh bottom space on teh frevenue graph looks off"


async def _open_claude(sessions) -> None:
    await sessions.open(HOST, NAME, provider="claude")


# Retry identity and admission: sequential replay, then held-flight overlap.
def test_rotated_request_id_retry_collapses_to_one_delivery(tmp_path: Path) -> None:
    """The exact incident: four retry-<ms> request_ids sharing one optimistic_id
    and body must produce ONE physical paste, and every request_id still gets its
    own correlated receipt resolving to the single landed delivery."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            base = {"stream_id": STREAM, "text": BODY,
                    "optimistic_id": "optimistic_assistant_v2-d33b331d_1", "_auth_context": AUTH}
            rids = ["retry-1789356725441-i1zgeh", "retry-1789356725967-sh2xt0",
                    "retry-1789356726159-p9dsil", "retry-1789356726334-1r8b8s"]
            results = [await comms.send({**base, "request_id": rid}) for rid in rids]
            assert len(tmux.pastes) == 1, f"expected ONE delivery, got {len(tmux.pastes)}"
            assert results[0]["submission_confirmed"] is True
            for result in results[1:]:
                assert result["coalesced"] is True
                assert result["do_not_resubmit"] is True
            # Each request owns its correlation and mirrors the landed outcome.
            # A replay can point at another replay, rather than the first ID.
            for rid in rids:
                rec = await store.get_send_receipt(STREAM, rid)
                assert rec is not None, f"missing correlated receipt for {rid}"
                assert rec["request_id"] == rid
                assert rec["to_stream_id"] == STREAM
                assert rec["optimistic_id"] == base["optimistic_id"]
                assert rec["state"] == "landed", (rid, rec)
                assert rec["delivery"] == "landed", (rid, rec)
                assert rec["submission_confirmed"] is True, (rid, rec)
        finally:
            store.stop()

    _run(go())


def test_concurrent_overlapping_retries_coalesce(tmp_path: Path) -> None:
    """Retry while the winning paste is held: coalesce without awaiting delivery.

    The replay mirrors the latest accepted pre-paste receipt. Finishing the
    winner does not itself reconcile that replay receipt to landed.
    """
    async def go() -> None:
        class HeldPasteTmux(FakeTmux):
            def __init__(self) -> None:
                super().__init__()
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def paste(self, name: str, text: str) -> None:
                self.entered.set()
                await asyncio.wait_for(self.release.wait(), timeout=5)
                await super().paste(name, text)

        tmux = HeldPasteTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        tasks = []
        try:
            await _open_claude(sessions)
            base = {"stream_id": STREAM, "text": BODY,
                    "optimistic_id": "optimistic_concurrent_1", "_auth_context": AUTH}
            winner = asyncio.create_task(comms.send({**base, "request_id": "retry-a"}))
            tasks.append(winner)
            await asyncio.wait_for(tmux.entered.wait(), timeout=2)
            retry = asyncio.create_task(comms.send({**base, "request_id": "retry-b"}))
            tasks.append(retry)
            result = await asyncio.wait_for(asyncio.shield(retry), timeout=2)
            assert not winner.done(), "retry must finish while the winning paste is held"
            assert tmux.pastes == []
            assert result["coalesced"] is True
            assert result["do_not_resubmit"] is True
            assert result["delivery"] == "accepted"
            assert result["submission_confirmed"] is False
            tmux.release.set()
            landed = await asyncio.wait_for(asyncio.shield(winner), timeout=2)
            assert landed["submission_confirmed"] is True
            assert len(tmux.pastes) == 1, f"expected ONE delivery, got {len(tmux.pastes)}"
            for rid in ("retry-a", "retry-b"):
                rec = await store.get_send_receipt(STREAM, rid)
                assert rec is not None, f"missing correlated receipt for {rid}"
                assert rec["request_id"] == rid
                assert rec["to_stream_id"] == STREAM
                assert rec["optimistic_id"] == base["optimistic_id"]
        finally:
            tmux.release.set()
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2)
            finally:
                store.stop()

    _run(go())


async def _preinsert_receipt(store, *, optimistic_id, request_id, state, delivery,
                             created_at, confirmed, actor="operator:op-1", body=BODY):
    await store.append_send_receipt(
        to_stream_id=STREAM, request_id=request_id, receipt_id=f"receipt-{request_id}",
        state=state, wire_text=body, display_text=body, attachments=[],
        delivery=delivery, submission_confirmed=confirmed, optimistic_id=optimistic_id,
        created_at=created_at, actor_stream_id=actor, actor_trusted=True,
    )


# Intentional sends and failed attempts remain eligible for physical delivery.
def test_new_optimistic_id_same_text_is_delivered(tmp_path: Path) -> None:
    """Intentional identical messages carry a fresh optimistic_id (the client
    counter increments): both must be delivered, no text dedupe."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            await comms.send({"stream_id": STREAM, "text": BODY, "_auth_context": AUTH,
                              "optimistic_id": "optimistic_x_1", "request_id": "send-1"})
            await comms.send({"stream_id": STREAM, "text": BODY, "_auth_context": AUTH,
                              "optimistic_id": "optimistic_x_2", "request_id": "send-2"})
            assert len(tmux.pastes) == 2, f"both intentional sends must deliver, got {len(tmux.pastes)}"
        finally:
            store.stop()

    _run(go())


def test_post_restart_same_text_after_window_is_delivered(tmp_path: Path) -> None:
    """A legacy receipt predating this recipient cannot claim its new session."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            # This receipt has no lifecycle marker and predates session birth.
            await _preinsert_receipt(
                store, optimistic_id="optimistic_assistant_v2-d33b331d_1",
                request_id="retry-old", state="landed", delivery="landed",
                created_at="2000-01-01T00:00:00Z", confirmed=True)
            result = await comms.send({
                "stream_id": STREAM, "text": BODY, "_auth_context": AUTH,
                "optimistic_id": "optimistic_assistant_v2-d33b331d_1", "request_id": "send-new"})
            assert len(tmux.pastes) == 1, "post-restart identical send must be delivered"
            assert not result.get("coalesced")
            assert result["submission_confirmed"] is True
        finally:
            store.stop()

    _run(go())


def test_prior_not_landed_does_not_block_retry(tmp_path: Path) -> None:
    """A genuinely failed (not_landed) prior attempt must NOT suppress a retry."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            await _preinsert_receipt(
                store, optimistic_id="optimistic_y_1", request_id="retry-failed",
                state="not_landed", delivery="not_landed",
                created_at=iso_now(), confirmed=False)
            result = await comms.send({
                "stream_id": STREAM, "text": BODY, "_auth_context": AUTH,
                "optimistic_id": "optimistic_y_1", "request_id": "retry-after-fail"})
            assert len(tmux.pastes) == 1, "retry after a failed attempt must be delivered"
            assert not result.get("coalesced")
        finally:
            store.stop()

    _run(go())


def test_committed_pending_proof_prior_replays_not_resubmit(tmp_path: Path) -> None:
    """A prior committed_pending_proof (submission proof not yet surfaced) is a
    real in-flight delivery: a rotated-request_id retry replays it, no re-paste."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            await _preinsert_receipt(
                store, optimistic_id="optimistic_z_1", request_id="retry-pending",
                state="accepted", delivery="committed_pending_proof",
                created_at=iso_now(), confirmed=False)
            result = await comms.send({
                "stream_id": STREAM, "text": BODY, "_auth_context": AUTH,
                "optimistic_id": "optimistic_z_1", "request_id": "retry-after-pending"})
            assert len(tmux.pastes) == 0, "must not re-paste an in-flight committed send"
            assert result.get("coalesced") is True
            assert result.get("do_not_resubmit") is True
            # The retry's own request_id still resolves, pointing at the replay.
            rec = await store.get_send_receipt(STREAM, "retry-after-pending")
            assert rec is not None and rec["reason"].startswith("coalesced_replay:")
        finally:
            store.stop()

    _run(go())


def test_failed_preclaim_superseded_by_not_landed_allows_retry(tmp_path: Path) -> None:
    """Store-level regression (QA cycle-1 finding): the claim appends an 'accepted'
    row BEFORE materialization; when the send then fails and records a not_landed
    receipt, a rotated retry of the same logical identity must NOT coalesce onto the
    stale accepted preclaim — the latest outcome (not_landed) is authoritative."""
    async def go() -> None:
        store = Store(":memory:")
        store.start()
        try:
            kw = dict(to_stream_id=STREAM, wire_text=BODY, display_text=BODY,
                      attachments=[], optimistic_id="optimistic_fail_1",
                      actor_stream_id="operator:op-1", actor_trusted=True,
                      window_floor="2000-01-01T00:00:00Z")
            c1 = await store.claim_or_coalesce_send(request_id="retry-1", receipt_id="rc1", **kw)
            assert c1["coalesced"] is False, "first send must win the claim"
            # Simulate materialize/submit failure: send() appends a not_landed row.
            await store.append_send_receipt(
                to_stream_id=STREAM, request_id="retry-1", receipt_id="rc1",
                state="not_landed", wire_text=BODY, display_text=BODY, attachments=[],
                delivery="not_landed", submission_confirmed=False,
                optimistic_id="optimistic_fail_1", actor_stream_id="operator:op-1",
                actor_trusted=True)
            c2 = await store.claim_or_coalesce_send(request_id="retry-2", receipt_id="rc2", **kw)
            assert c2["coalesced"] is False, "retry after a genuinely failed send must re-deliver"
        finally:
            store.stop()

    _run(go())


def test_attachment_failure_then_recovery_retry_delivers(tmp_path: Path) -> None:
    """End-to-end regression: an attachment send whose blob fetch fails records a
    not_landed receipt (no paste); after the blob recovers, a rotated-request_id
    retry of the same logical send must produce a fresh delivery, not coalesce."""
    async def go() -> None:
        tmux = FakeTmux()
        blobs = FakeBlobStore(error=ValueError("missing blob"))
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blobs)
        try:
            await _open(comms, sessions)  # claude provider
            base = {"stream_id": STREAM, "message": "caption", "attachments": [VALID],
                    "optimistic_id": "optimistic_att_1", "_auth_context": AUTH}
            r1 = await comms.send({**base, "request_id": "retry-att-1"})
            assert r1["delivery"] == "not_landed"
            assert tmux.pastes == [], "failed fetch must not paste"
            # Blob becomes available; operator retries the same logical message.
            blobs.error = None
            r2 = await comms.send({**base, "request_id": "retry-att-2"})
            assert not r2.get("coalesced"), "retry after failure must not coalesce"
            assert r2["delivery"] == "landed"
            assert len(tmux.pastes) == 1, "recovered retry must deliver exactly once"
        finally:
            store.stop()

    _run(go())


@pytest.mark.parametrize("overlap", [False, True], ids=["after-failure", "coalesced-before-failure"])
@pytest.mark.parametrize("failure", ["fetch", "stage"])
def test_attachment_failure_then_recovery_retry_variants(tmp_path: Path, overlap: bool, failure: str) -> None:
    """Case 07: a known pre-input failure permits one fresh physical attempt."""
    from comms import AttachmentStageError

    async def go() -> None:
        tmux = FakeTmux()
        entered, release = asyncio.Event(), asyncio.Event()

        class HeldBlob(FakeBlobStore):
            async def read_verified(self, *args, **kwargs):
                if overlap and self.error is not None:
                    entered.set()
                    await release.wait()
                return await super().read_verified(*args, **kwargs)

        blobs = HeldBlob(error=ValueError("missing blob"))
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blobs)
        if failure == "stage":
            materialize = comms.attachment_materializer.materialize

            async def fail_staging(*args, **kwargs):
                if blobs.error is not None:
                    if overlap:
                        entered.set()
                        await release.wait()
                    raise AttachmentStageError("fixture staging unavailable")
                return await materialize(*args, **kwargs)

            comms.attachment_materializer.materialize = fail_staging
        original = None
        try:
            await _open(comms, sessions)  # claude provider
            base = {"stream_id": STREAM, "message": "caption", "attachments": [VALID],
                    "optimistic_id": "optimistic_att_1", "_auth_context": AUTH}
            retry = {**base, "request_id": "retry-att-2" if overlap else "retry-att-1"}
            original = asyncio.create_task(comms.send({**base, "request_id": "retry-att-1"}))
            if overlap:
                await asyncio.wait_for(entered.wait(), timeout=3)
                pending = await comms.send(retry)
                assert pending["coalesced"] and pending["delivery"] == "accepted"
                pending_replay = await comms.send(retry)
                assert pending_replay["coalesced"] and pending_replay["delivery"] == "accepted"
                assert pending_replay["receipt_id"] == pending["receipt_id"]
                assert tmux.pastes == []
                release.set()
            r1 = await asyncio.wait_for(original, timeout=3)
            assert (r1["delivery"], r1["reason"]) == ("not_landed", f"attachment_{failure}_failed")
            assert tmux.pastes == [], "failed materialization must not paste"
            # Blob becomes available; operator retries the same logical message.
            blobs.error = None
            r2 = await comms.send(retry)
            assert not r2.get("coalesced"), "retry after failure must not coalesce"
            assert r2["delivery"] == "landed"
            assert r2["receipt_id"] != r1["receipt_id"]
            receipt = await store.get_send_receipt(STREAM, retry["request_id"])
            assert receipt["receipt_id"] == r2["receipt_id"] and receipt["submission_confirmed"]
            replay = await comms.send(retry)
            assert replay["coalesced"] and replay["receipt_id"] == r2["receipt_id"]
            assert len(tmux.pastes) == 1, "recovered retry must deliver exactly once"
        finally:
            release.set()
            try:
                if original is not None and not original.done():
                    await asyncio.wait_for(original, timeout=3)
            finally:
                store.stop()

    _run(go())


async def _append_legacy_mirror(comms, plan, request_id, receipt_id, winner):
    """Persist the snapshot an older daemon would append after resolving a winner."""
    source = winner["replay_source"]
    snapshot = replace(plan, meta={**plan.meta, "_replay_source": source})
    await comms._append_send_receipt(
        snapshot, request_id=request_id, receipt_id=receipt_id,
        state=winner["state"], delivery=winner["delivery"],
        submission_confirmed=winner["submission_confirmed"], attempts=winner.get("attempts"),
        reason=f"coalesced_replay:{source[0]}",
    )


@pytest.mark.parametrize("failures", [1, 2])
def test_alias_can_recover_after_rebound_owner_also_fails(tmp_path, failures):
    async def go():
        entered, release = asyncio.Event(), asyncio.Event()

        class HeldBlob(FakeBlobStore):
            async def read_verified(self, *args, **kwargs):
                if self.error:
                    entered.set()
                    await release.wait()
                return await super().read_verified(*args, **kwargs)

        blob, tmux = HeldBlob(error=ValueError("fixture blob unavailable")), FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blob)
        owners = []

        async def send(request):
            return await comms.send({
                "stream_id": STREAM, "text": "caption", "attachments": [VALID],
                "optimistic_id": "rebound-attachment", "_auth_context": AUTH, "request_id": request,
            })

        try:
            await _open(comms, sessions)
            failed_pairs = set()
            for request in ("send-original", "send-replacement")[:failures]:
                entered.clear()
                release.clear()
                owner = asyncio.create_task(send(request))
                owners.append(owner)
                await asyncio.wait_for(entered.wait(), 2)
                alias = await send("send-alias")
                release.set()
                failed = await owner
                assert failed["reason"] == "attachment_fetch_failed" and not tmux.pastes
                assert alias["coalesced"] and alias["receipt_id"] == failed["receipt_id"]
                failed_pairs.add(failed["receipt_id"])
            assert len(failed_pairs) == failures
            blob.error = None
            recovered, contender = await asyncio.gather(send("send-alias"), send("send-alias"))
            read = await store.get_send_receipt(STREAM, "send-alias")
            assert recovered["receipt_id"] == contender["receipt_id"] == read["receipt_id"]
            assert read["state"] == "landed" and read["receipt_id"] not in failed_pairs
            assert (await send("send-alias"))["receipt_id"] == read["receipt_id"]
            assert len(tmux.pastes) == 1
        finally:
            release.set()
            await asyncio.gather(*owners, return_exceptions=True)
            store.stop()

    _run(go())


@pytest.mark.parametrize("ordering", ["replacement-pending", "same-key-landed", "same-key-user-proof"])
def test_delayed_attachment_mirrors_do_not_hide_replacement(tmp_path, monkeypatch, ordering):
    """Hold old mirrors across failure and recovery and count actual pane inputs."""
    async def go():
        fetch_started = [asyncio.Event(), asyncio.Event()]
        release_fetch = [asyncio.Event(), asyncio.Event()]
        held_aliases = {key: asyncio.Event() for key in ("send-mirror", "send-second-mirror")}
        release_aliases = asyncio.Event()

        class HeldBlob(FakeBlobStore):
            fetch_count = 0

            async def read_verified(self, *args, **kwargs):
                index = self.fetch_count
                self.fetch_count += 1
                if index < len(fetch_started):
                    fetch_started[index].set()
                    await release_fetch[index].wait()
                if index == 0:
                    raise ValueError("first attachment fetch failed")
                return await super().read_verified(*args, **kwargs)

        blobs = HeldBlob()
        tmux = FakeTmux(fail_phase="body_maybe_pasted" if ordering == "same-key-user-proof" else None)
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blobs)
        read = store.get_send_receipt
        reply = comms._coalesced_send_result

        async def hold_first_mirror_reply(plan, *, request_id, receipt_id, winner):
            started = held_aliases.get(request_id)
            if started is not None and not started.is_set():
                started.set()
                await release_aliases.wait()
                await _append_legacy_mirror(comms, plan, request_id, receipt_id, winner)
            return await reply(plan, request_id=request_id, receipt_id=receipt_id, winner=winner)

        monkeypatch.setattr(comms, "_coalesced_send_result", hold_first_mirror_reply)
        original = {"stream_id": STREAM, "request_id": "send-original", "text": "caption", "attachments": [VALID],
                    "optimistic_id": "optimistic-delayed-mirror", "_auth_context": AUTH}
        mirrors = [{**original, "request_id": key} for key in held_aliases]
        recovery = original if ordering == "replacement-pending" else mirrors[0]
        tasks = []

        def send(message):
            task = asyncio.create_task(comms.send(message))
            tasks.append(task)
            return task

        try:
            async with asyncio.timeout(8):
                await _open(comms, sessions)
                failed = send(original)
                await fetch_started[0].wait()
                delayed = [send(message) for message in mirrors]
                for started in held_aliases.values():
                    await started.wait()
                release_fetch[0].set()
                assert (await failed)["reason"] == "attachment_fetch_failed" and not tmux.pastes

                replacement = send(recovery)
                await fetch_started[1].wait()
                owner = await read(STREAM, recovery["request_id"])
                if ordering != "replacement-pending":
                    release_fetch[1].set()
                    assert (await replacement)["receipt_id"] == owner["receipt_id"]
                release_aliases.set()
                assert all(reply["coalesced"] for reply in await asyncio.gather(*delayed))

                current = await read(STREAM, recovery["request_id"])
                assert current["receipt_id"] == owner["receipt_id"], current
                if ordering == "replacement-pending":
                    replays = await asyncio.gather(*(send(message) for message in mirrors))
                    assert all(reply.get("coalesced") and reply["receipt_id"] == owner["receipt_id"]
                               for reply in replays), replays
                    assert not tmux.pastes
                    release_fetch[1].set()
                    assert (await replacement)["delivery"] == "landed"
                elif ordering == "same-key-user-proof":
                    event = dict(kind="USER", stream_id=STREAM, provider="claude", text=tmux.pastes[0],
                                 timestamp=iso_now(), request_id=recovery["request_id"], receipt_id=owner["receipt_id"])
                    assert await store.append_session_event(STREAM, event, identity="replacement-user", limit=100)
                landed = await read(STREAM, recovery["request_id"])
                assert (landed["receipt_id"], landed["state"], landed["submission_confirmed"]) == (
                    owner["receipt_id"], "landed", True,
                )
                replay = await comms.send(recovery)
                assert replay["coalesced"] and replay["receipt_id"] == owner["receipt_id"]
                claims = await store.submit(lambda conn: conn.execute(
                    "SELECT COUNT(DISTINCT receipt_id) FROM v2_send_receipts WHERE to_stream_id=? "
                    "AND (reason IS NULL OR reason NOT LIKE 'coalesced_replay:%')", (STREAM,),
                ).fetchone()[0])
                assert blobs.fetch_count == claims == 2 and len(tmux.pastes) == 1
        finally:
            release_aliases.set()
            for ready in release_fetch:
                ready.set()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                store.stop()

    _run(go())


@pytest.mark.parametrize("reason", ["attachment_fetch_failed", "attachment_stage_failed"])
def test_persisted_delayed_alias_keeps_landed_owner_visible(tmp_path, reason):
    """Plain lookup must recover the current row from the historical append order."""
    import json

    async def go():
        path = str(tmp_path / "sessions.db")
        logical = dict(to_stream_id=STREAM, wire_text=BODY, display_text=BODY, attachments=[VALID],
                       optimistic_id="optimistic-persisted-mirror", actor_stream_id="operator:op-1")
        first = dict(**logical, request_id="send-first", receipt_id="receipt-first")
        recovery = dict(**logical, request_id="send-recovery", receipt_id="receipt-recovery")
        mirror = {**recovery, "receipt_id": "receipt-delayed-alias"}
        store = Store(path)
        store.start()
        try:
            await store.open_session(HOST, NAME, provider="claude")
            await store.append_send_receipt(**first, state="accepted", delivery="accepted",
                                            submission_confirmed=False)
            await store.append_send_receipt(**first, state="not_landed", delivery="not_landed",
                                            submission_confirmed=False, reason=reason)
            await store.append_send_receipt(**recovery, state="accepted", delivery="accepted",
                                            submission_confirmed=False)
            await store.append_send_receipt(**recovery, state="landed", delivery="landed",
                                            submission_confirmed=True, attempts=1)
            await store.append_send_receipt(**mirror, state="accepted", delivery="accepted",
                                            submission_confirmed=False, reason="coalesced_replay:send-first",
                                            meta_json=json.dumps({"_replay_source": ["send-first", "receipt-first"]}))
        finally:
            store.stop()

        store = Store(path)
        store.start()
        try:
            receipt = await store.get_send_receipt(STREAM, recovery["request_id"])
            assert (receipt["receipt_id"], receipt["delivery"], receipt.get("attempts")) == (
                recovery["receipt_id"], "landed", 1,
            ), receipt
            event = await store.stamp_event_with_send_receipt(dict(kind="USER", stream_id=STREAM, text=BODY))
            assert event["receipt_id"] == recovery["receipt_id"], event
            retry = await store.claim_or_coalesce_send(
                **logical, request_id=recovery["request_id"], receipt_id="unexpected-physical-claim",
                window_floor="2000-01-01T00:00:00Z",
            )
            assert retry["coalesced"] and retry["winner"]["receipt_id"] == recovery["receipt_id"]
        finally:
            store.stop()

    _run(go())


@pytest.mark.parametrize("witness", [
    "missing-link", "different-actor", "possibly-pasted", "conflicting-physical", "conflicting-mirror",
])
def test_unproved_alias_failure_keeps_duplicate_suppression(witness):
    import json

    async def go():
        logical = dict(to_stream_id=STREAM, wire_text=BODY, display_text=BODY, attachments=[VALID],
                       optimistic_id="optimistic-unproved-failure", actor_stream_id="operator:op-1")
        original = {**logical, "request_id": "send-source", "receipt_id": "receipt-source"}
        if witness == "different-actor":
            original["actor_stream_id"] = "operator:op-2"
        proof = {"_input_proof": {"proof_watermark": 0}} if witness == "possibly-pasted" else {}
        store = Store(":memory:")
        store.start()
        try:
            await store.append_send_receipt(**original, state="accepted", delivery="accepted",
                                            submission_confirmed=False, meta_json=json.dumps(proof))
            if witness == "conflicting-physical":
                await store.append_send_receipt(**original, state="landed", delivery="landed",
                                                submission_confirmed=True, attempts=1)
            await store.append_send_receipt(**original, state="not_landed", delivery="not_landed",
                                            submission_confirmed=False, reason="attachment_fetch_failed")
            source = {} if witness == "missing-link" else {"_replay_source": ["send-source", "receipt-source"]}
            confirmed = witness == "conflicting-mirror"
            state = "landed" if confirmed else "accepted"
            await store.append_send_receipt(**logical, request_id="send-alias", receipt_id="receipt-alias",
                                            state=state, delivery=state, submission_confirmed=confirmed,
                                            reason="coalesced_replay:send-source", meta_json=json.dumps(source))
            retry = await store.claim_or_coalesce_send(**logical, request_id="send-alias", receipt_id="unwanted-claim",
                                                      window_floor="2000-01-01T00:00:00Z")
            assert retry["coalesced"] and not retry["winner"]["submission_confirmed"], retry
            receipt = await store.get_send_receipt(STREAM, "send-alias")
            assert receipt["receipt_id"] == "receipt-alias" and receipt["state"] == "accepted", receipt
        finally:
            store.stop()

    _run(go())


def test_mobile_launch_id_scheme_unaffected(tmp_path: Path) -> None:
    """Mobile/launch sends use send-<..> request_ids with distinct
    optimistic_<stream>_launch-<..>_N ids per logical message: each delivers."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            await comms.send({"stream_id": STREAM, "text": "launch one", "_auth_context": AUTH,
                              "optimistic_id": "optimistic_assistant_launch-abc_1", "request_id": "send-l1"})
            await comms.send({"stream_id": STREAM, "text": "launch two", "_auth_context": AUTH,
                              "optimistic_id": "optimistic_assistant_launch-abc_2", "request_id": "send-l2"})
            assert len(tmux.pastes) == 2, f"distinct launch sends must each deliver, got {len(tmux.pastes)}"
        finally:
            store.stop()

    _run(go())


# Provider-native queue state survives first and chained replay independently.
def test_coalesced_replay_of_provider_queued_send_keeps_queued(tmp_path: Path) -> None:
    """A rotated retry (e.g. a reconnect replay) of a send the provider still
    holds in its native queue must keep reporting provider_queued, or the client
    would caption Sent while the message has not become a turn.
    spec_pentacle__chat_queued_message_state_2026_10 (final QA finding 2)."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            await store.append_send_receipt(
                to_stream_id=STREAM, request_id="queued-first", receipt_id="receipt-queued-first",
                state="landed", wire_text=BODY, display_text=BODY, attachments=[],
                delivery="landed", submission_confirmed=True, optimistic_id="optimistic_q_1",
                reason="provider_queued", created_at=iso_now(),
                actor_stream_id="operator:op-1", actor_trusted=True,
            )
            result = await comms.send({
                "stream_id": STREAM, "text": BODY, "_auth_context": AUTH,
                "optimistic_id": "optimistic_q_1", "request_id": "queued-replay"})
            assert len(tmux.pastes) == 0
            assert result.get("coalesced") is True
            assert result.get("delivery") == "landed"
            assert result.get("provider_queued") is True
            rec = await store.get_send_receipt(STREAM, "queued-replay")
            assert rec is not None
            assert rec["reason"] == "coalesced_replay:queued-first;provider_queued"
        finally:
            store.stop()

    _run(go())


def test_chained_coalesced_replays_of_provider_queued_send_stay_queued(tmp_path: Path) -> None:
    """Two successive rotated retries: the second coalesces onto the first
    replay's receipt (newest by rowid), whose reason carries the queued marker
    as a suffix. Both replays must keep provider_queued, with no re-paste.
    spec_pentacle__chat_queued_message_state_2026_10 (final QA re-read finding)."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            await store.append_send_receipt(
                to_stream_id=STREAM, request_id="queued-first", receipt_id="receipt-queued-first",
                state="landed", wire_text=BODY, display_text=BODY, attachments=[],
                delivery="landed", submission_confirmed=True, optimistic_id="optimistic_q_2",
                reason="provider_queued", created_at=iso_now(),
                actor_stream_id="operator:op-1", actor_trusted=True,
            )
            for request_id in ("queued-replay-1", "queued-replay-2"):
                result = await comms.send({
                    "stream_id": STREAM, "text": BODY, "_auth_context": AUTH,
                    "optimistic_id": "optimistic_q_2", "request_id": request_id})
                assert result.get("coalesced") is True, request_id
                assert result.get("provider_queued") is True, request_id
                rec = await store.get_send_receipt(STREAM, request_id)
                assert rec is not None and rec["reason"].endswith(";provider_queued"), (request_id, rec)
            assert len(tmux.pastes) == 0
        finally:
            store.stop()

    _run(go())


@pytest.mark.parametrize("outcome", ["pool", "uncertain"])
def test_late_copy_of_a_failed_message_does_not_send_again(tmp_path, monkeypatch, outcome):
    """Two tabs keep the same message but issue separate requests when Retry is pressed."""
    from datetime import datetime, timedelta, timezone
    from sessions import VerbError
    import store as receipts

    async def go():
        tmux = FakeTmux(fail_phase="body_maybe_pasted" if outcome == "uncertain" else None)
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open_claude(sessions)
            start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
            elapsed = 0

            def timestamp(offset=0):
                return (start + timedelta(seconds=elapsed + offset)).strftime("%Y-%m-%dT%H:%M:%SZ")

            monkeypatch.setattr(receipts, "iso_now", timestamp)
            monkeypatch.setattr(comms, "_send_dedupe_window_floor", lambda: timestamp(-60))
            message = dict(stream_id=STREAM, text=BODY, _auth_context=AUTH,
                           optimistic_id="optimistic_agent_51ac66fd856d44d68800f672eb611668")
            first_tab, restored_tab = dict(message), dict(message)

            async def at_limit(target, msg):
                raise VerbError("pool_at_cap", "test limit", phase="not_started")

            with monkeypatch.context() as cap:
                if outcome == "pool":
                    cap.setattr(comms, "_pool_ingress", at_limit)
                original = await comms.send(dict(message, request_id="send-original"))
                if outcome == "pool":
                    assert original["error_code"] == "pool_at_cap" and not tmux.pastes
                    replay = await comms.send(dict(message, request_id="send-original"))
                    assert replay["error_code"] == "pool_at_cap" and not tmux.pastes
                else:
                    assert len(tmux.pastes) == 1 and not original["submission_confirmed"]
            tmux.fail_phase = None
            elapsed = 1
            first = await comms.send(dict(first_tab, request_id="retry-first"))
            assert len(tmux.pastes) == 1
            if outcome == "pool":
                assert first["submission_confirmed"] and first["receipt_id"] != original["receipt_id"]
            else:
                assert first["coalesced"]
            elapsed += 61
            second = await comms.send(dict(restored_tab, request_id="retry-second"))
            assert len(tmux.pastes) == 1, f"{len(tmux.pastes)} inputs for one message"
            assert second["coalesced"] and second["do_not_resubmit"]
            assert second["receipt_id"] == first["receipt_id"]
            assert (await store.get_send_receipt(STREAM, "retry-second"))["optimistic_id"] == message["optimistic_id"]
        finally:
            store.stop()

    _run(go())


def test_retry_after_two_copies_share_a_definite_refusal(tmp_path):
    from sessions import VerbError

    async def go():
        checking, release = asyncio.Event(), asyncio.Event()

        class RefuseFirst(FakeTmux):
            async def paste(self, name, text):
                if not checking.is_set():
                    checking.set()
                    await asyncio.wait_for(release.wait(), 5)
                    raise VerbError("choice_list_open", "test refusal", phase="not_started")
                await super().paste(name, text)

        tmux = RefuseFirst()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        message = dict(stream_id=STREAM, text=BODY, _auth_context=AUTH, optimistic_id="shared-message")

        async def retry(request):
            return await comms.send(dict(message, request_id=request))

        try:
            await _open_claude(sessions)
            first = asyncio.create_task(retry("retry-first"))
            try:
                await asyncio.wait_for(checking.wait(), 2)
                other = await asyncio.wait_for(retry("retry-copy"), 2)
                assert other["coalesced"] and not other["submission_confirmed"]
            finally:
                release.set()
                refused = await first
            assert refused["delivery"] == "not_landed" and not tmux.pastes
            recovered = await retry("retry-new")
            assert tmux.pastes == [BODY]
            assert recovered["submission_confirmed"]
            again = await retry("retry-later")
            assert again["coalesced"] and again["receipt_id"] == recovered["receipt_id"]
            assert tmux.pastes == [BODY]
        finally:
            store.stop()

    _run(go())
