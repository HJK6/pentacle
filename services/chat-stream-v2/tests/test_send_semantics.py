"""Contract coverage for daemon-v2 send semantics."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path

import pytest

import comms as comms_module
import send_timing
from comms import Comms
from send_timing import SendTiming
from sessions import Sessions, VerbError
from main import assemble_sessions
from spawnctl import SpawnCtl
from store import Store


HOST = "localhost"
REMOTE = "hostb"
NAME = "send-target"
PNG = b"\x89PNG\r\n\x1a\nfixture-png"
SHA = hashlib.sha256(PNG).hexdigest()


def _submitted(text: str) -> str:
    return f"\u23fa {text}\n\u276f \n"


class FakeTmux:
    def __init__(
        self,
        *,
        submit_on_paste: bool = True,
        submit_on_retry: bool = False,
        fail_phase: str | None = None,
        fail_enter: bool = False,
    ) -> None:
        self.submit_on_paste = submit_on_paste
        self.submit_on_retry = submit_on_retry
        self.fail_phase = fail_phase
        self.fail_enter = fail_enter
        self.paste_error = None
        self.screen = "\u276f \n"
        self.pastes: list[str] = []
        self.enters = 0
        self.escapes = 0
        self.staged: list[tuple[str, bytes]] = []

    async def capture(self, _name: str) -> str:
        return self.screen

    async def paste(self, _name: str, text: str) -> None:
        if self.paste_error is not None:
            raise self.paste_error
        self.pastes.append(text)
        if self.fail_phase:
            raise VerbError("paste_failed", "simulated paste failure", phase=self.fail_phase)
        if self.submit_on_paste:
            self.screen = f"{self.screen.rstrip()}\n{_submitted(text)}"

    async def send_enter(self, _name: str) -> None:
        self.enters += 1
        if self.fail_enter:
            raise VerbError("paste_failed", "simulated Enter failure", phase="enter_failed")
        if self.submit_on_retry and self.pastes:
            self.screen = _submitted(self.pastes[-1])

    async def run(self, *args: str, **_kwargs) -> tuple[int, str]:
        if args[:1] == ("send-keys",) and "Escape" in args:
            self.escapes += 1
        return 0, ""

    async def stage_text(self, path: str, data: bytes) -> None:
        self.staged.append((path, data))


class FakeBlobStore:
    def __init__(self, blobs: dict[str, bytes] | None = None, error: Exception | None = None) -> None:
        self.blobs = blobs or {SHA: PNG}
        self.error = error
        self.reads: list[str] = []

    async def read_verified(self, sha: str, *, max_bytes: int) -> bytes:
        self.reads.append(sha)
        if self.error is not None:
            raise self.error
        data = self.blobs[sha]
        if len(data) > max_bytes:
            raise ValueError("blob exceeds attachment limit")
        if hashlib.sha256(data).hexdigest() != sha:
            raise ValueError("blob digest mismatch")
        return data


class FakeHosts:
    local_host = HOST

    def __init__(self, tmux: FakeTmux, *, remote_tmux: FakeTmux | None = None, fail_stage: bool = False) -> None:
        self.local_tmux = tmux
        self.remote_tmux = remote_tmux or tmux
        self.fail_stage = fail_stage

    def is_local(self, host: str) -> bool:
        return host == HOST

    def tmux_for(self, host: str) -> FakeTmux:
        return self.local_tmux if host == HOST else self.remote_tmux

    async def ensure_reachable(self, _host: str, _what: str) -> None:
        return None

    async def run_command(self, _host: str, *_args: str, **_kwargs) -> tuple[int, str]:
        if self.fail_stage:
            return 1, "staging unavailable"
        return 0, "/tmp/public-fixture/.cache/pentacle-stream/attachments\n"


def _new_comms(
    tmux: FakeTmux,
    tmp_path: Path,
    *,
    blob_store: FakeBlobStore | None = None,
    hosts: FakeHosts | None = None,
) -> tuple[Comms, Store, Sessions]:
    store = Store(":memory:")
    store.start()
    sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
    comms = Comms(
        store,
        sessions,
        SpawnCtl(store, sessions, tmux=tmux),
        hosts=hosts,
        blob_store=blob_store or FakeBlobStore(),
        attachment_root=tmp_path / "attachments",
    )
    return comms, store, sessions


async def _open(comms: Comms, sessions: Sessions, host: str = HOST) -> None:
    await sessions.open(host, NAME, provider="claude")


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(("markers", "expected_class", "outcome"), [
    ({}, "ordinary", "landed"),
    ({"_auth_context": {"operator_authenticated": True, "credential_id": "fixture",
                        "operator_principal": "operator:fixture"}}, "operator", "landed"),
    ({"qa_surface": "fixture"}, "qa_commission", "landed"),
    ({}, "ordinary", "error"),
    ({}, "ordinary", "not_landed"),
    ({}, "backend", "landed"),
])
def test_send_attempt_logs(tmp_path, monkeypatch, caplog, markers, expected_class, outcome):
    request_id = "sensitive-request-fixture"
    body = "sensitive-message-fixture"
    token = "sensitive-stream-token-fixture"
    logger = "chat_streamd_v2.store"
    caplog.set_level(logging.INFO, logger=logger)

    async def no_qa_admission(*args, **kwargs):
        return None

    monkeypatch.setattr(comms_module.qa_dispatch, "admit", no_qa_admission)

    async def go():
        tmux = FakeTmux(fail_phase="not_started" if outcome == "not_landed" else None)
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            msg = {"stream_id": f"{HOST}:{NAME}", "text": body,
                   "request_id": request_id, "stream_token": token, **markers}
            if outcome == "error":
                with pytest.raises(VerbError):
                    await comms.send({**msg, "stream_id": f"{HOST}:missing"})
            elif expected_class == "backend":
                assert (await comms.send_assistant_backend(msg))["submission_confirmed"] is True
            else:
                assert (await comms.send(msg))["delivery"] == outcome
        finally:
            store.stop()

    _run(go())
    lines = [r.message for r in caplog.records if r.name == logger
             and r.message.startswith(("send_start ", "send_attempt "))]
    assert [line.split(" ", 1)[0] for line in lines] == ["send_start", "send_attempt"]
    assert all(secret not in line for line in lines for secret in (request_id, body, token))
    start, finish = [json.loads(line.split(" ", 1)[1]) for line in lines]
    assert start["request_hash"] == finish["request_hash"] == hashlib.sha256(request_id.encode()).hexdigest()[:16]
    assert finish["class"] == expected_class
    assert finish["outcome"] == outcome
    assert finish["submission_confirmed"] is (outcome == "landed")
    assert finish["proof_polls"] == 0
    assert "user_append_to_confirm_ms" not in finish
    assert "user_append_to_confirm_reason" not in finish


def test_send_attempt_logs_plan_refusal_code(tmp_path, monkeypatch, caplog):
    logger = "chat_streamd_v2.store"
    caplog.set_level(logging.INFO, logger=logger)

    async def no_qa_admission(*args, **kwargs):
        return None

    monkeypatch.setattr(comms_module.qa_dispatch, "admit", no_qa_admission)

    async def go():
        comms, store, sessions = _new_comms(FakeTmux(), tmp_path)
        try:
            await _open(comms, sessions)
            with pytest.raises(VerbError) as refused:
                await comms.send({"stream_id": f"{HOST}:{NAME}", "text": "",
                                  "request_id": "send-plan-refusal-fixture"})
            return refused.value.code
        finally:
            store.stop()

    code = _run(go())
    [finish] = [json.loads(r.message.split(" ", 1)[1]) for r in caplog.records
                if r.name == logger and r.message.startswith("send_attempt ")]
    assert finish["outcome"] == "error"
    assert finish["code"] == code == "bad_request"


@pytest.mark.parametrize("fault", ["classification", "completion_fields"])
def test_send_timing_fault_preserves_reply_and_counts_failure(tmp_path, monkeypatch, caplog, fault):
    counter = SendTiming()
    monkeypatch.setattr(comms_module, "send_counter", counter)
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")

    if fault == "classification":
        classify = comms_module.qa_dispatch.classified
        fail_once = True

        def classify_with_fault(msg, row):
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise ValueError("fixture classification failure")
            return classify(msg, row)

        monkeypatch.setattr(comms_module.qa_dispatch, "classified", classify_with_fault)
    else:
        def invalid_fields(_timing):
            raise ValueError("fixture completion fields failure")

        monkeypatch.setattr(send_timing.SendAttempt, "fields", invalid_fields)

    async def go():
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await _open(comms, sessions)
            result = await comms.send({"stream_id": f"{HOST}:{NAME}", "text": "fixture message",
                                       "request_id": "fixture-timing-fault"})
            assert result["type"] == "send.result"
            assert result["delivery"] == "landed"
            assert result["submission_confirmed"] is True
            assert tmux.pastes == ["fixture message"]
        finally:
            store.stop()

    _run(go())
    assert counter.failures == 1
    completions = [json.loads(line.split(" ", 1)[1]) for line in caplog.messages
                   if line.startswith("send_attempt ")]
    if fault == "classification":
        [completion] = completions
        assert completion["class"] == "unknown"
        assert completion["request_hash"] == hashlib.sha256(b"fixture-timing-fault").hexdigest()[:16]
    else:
        assert completions == []


def test_send_attempt_emits_after_comms_returns_and_counts_log_failure(tmp_path, monkeypatch):
    counter = SendTiming()
    monkeypatch.setattr(comms_module, "send_counter", counter)
    log_info = send_timing.log.info

    async def go():
        emitted = asyncio.Event()
        comms, store, sessions = _new_comms(FakeTmux(), tmp_path)

        def fail_completion(fmt, *args, **kwargs):
            if fmt == "%s %s" and args[0] == "send_attempt":
                emitted.set()
                raise OSError("fixture logging failure")
            log_info(fmt, *args, **kwargs)

        monkeypatch.setattr(send_timing.log, "info", fail_completion)
        try:
            await _open(comms, sessions)
            result = await comms.send({"stream_id": f"{HOST}:{NAME}", "text": "fixture message"})
            assert result["submission_confirmed"] is True
            assert not emitted.is_set()
            await asyncio.wait_for(emitted.wait(), timeout=1)
            assert counter.failures == 1
        finally:
            store.stop()

    _run(go())


@pytest.mark.parametrize("bootstrap_state", ["queued", "starting", "failed", "ready", None, "started"])
def test_claude_first_send_requires_bootstrap_ready(tmp_path: Path, bootstrap_state: str | None) -> None:
    """Admission is addressability, not permission to paste into a booting CLI."""
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state=bootstrap_state)
            blocked = bootstrap_state in {"queued", "starting", "failed"}
            try:
                result = await comms.send({
                    "stream_id": f"{HOST}:{NAME}", "text": "synthetic first turn",
                    "request_id": "send-bootstrap-discriminator", "optimistic_id": "opt-bootstrap",
                })
            except VerbError as exc:
                assert blocked
                assert exc.code == "bootstrap_not_ready"
                assert exc.extra["phase"] == "not_started"
                assert exc.extra["action_committed"] is False
            else:
                assert not blocked
                assert result["submission_confirmed"] is True
            assert len(tmux.pastes) == (0 if blocked else 1)
            assert tmux.enters == 0
            if blocked:
                receipt = await store.get_send_receipt(f"{HOST}:{NAME}", "send-bootstrap-discriminator")
                assert receipt["delivery"] == "not_landed"
                assert receipt["attempts"] == 0
                assert receipt["reason"] == "bootstrap_not_ready"
        finally:
            store.stop()

    _run(go())


def test_composite_backend_send_reuses_transport_without_ordinary_qa_progress(tmp_path: Path, monkeypatch, caplog) -> None:
    """Only the daemon-only wrapper suppresses ordinary QA admission."""
    timing = SendTiming()
    monkeypatch.setattr(comms_module, "send_counter", timing)
    caplog.set_level(logging.INFO, logger="chat_streamd_v2.store")

    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        admitted: list[dict] = []

        async def admit(*_args, **kwargs):
            admitted.append(dict(kwargs))
            return None

        monkeypatch.setattr(comms_module.qa_dispatch, "admit", admit)
        try:
            await _open(comms, sessions)
            backend = await comms.send_assistant_backend({
                "stream_id": f"{HOST}:{NAME}", "text": "internal backend turn",
                "request_id": "backend-1", "optimistic_id": "backend-1",
            })
            assert backend["submission_confirmed"] is True
            assert admitted == []

            direct = await comms.send({
                "stream_id": f"{HOST}:{NAME}", "text": "ordinary direct turn",
                "request_id": "direct-1", "optimistic_id": "direct-1",
            })
            assert direct["submission_confirmed"] is True
            assert len(admitted) == 1
            timing.flush(time.monotonic(), force=True)
            [line] = [message for message in caplog.messages if message.startswith("send_latency ")]
            window = json.loads(line.removeprefix("send_latency "))
            assert window["attempts"] == 1
            assert window.get("backend_attempts") == 1
        finally:
            store.stop()

    _run(go())


def test_claude_starting_blocks_before_attachment_materialization(tmp_path: Path) -> None:
    async def go() -> None:
        tmux, blobs = FakeTmux(), FakeBlobStore()
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blobs)
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="starting",
                                initial_prompt_delivery="not_requested")
            with pytest.raises(VerbError, match="not ready"):
                await comms.send({"stream_id": f"{HOST}:{NAME}", "attachments": [
                    {"key": SHA, "mime": "image/png"}], "request_id": "send-starting-image"})
            assert blobs.reads == []
            assert tmux.pastes == [] and tmux.staged == [] and tmux.enters == 0
            assert not (tmp_path / "attachments").exists()
        finally:
            store.stop()
    _run(go())


def test_claude_readiness_rechecked_after_materialization(tmp_path: Path) -> None:
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        materialize = comms._materialize_send_plan
        async def change_state(plan):
            result = await materialize(plan)
            await store.update_session(HOST, NAME, bootstrap_state="starting")
            return result
        comms._materialize_send_plan = change_state
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            result = await comms.send({"stream_id": f"{HOST}:{NAME}", "text": "race",
                                       "request_id": "send-ready-race"})
            assert result["delivery"] == "not_landed"
            assert result["reason"] == "bootstrap_not_ready"
            assert tmux.pastes == [] and tmux.enters == 0
            comms._materialize_send_plan = materialize
            await store.update_session(HOST, NAME, bootstrap_state="ready")
            result = await comms.send({"stream_id": f"{HOST}:{NAME}", "text": "ready now",
                                       "request_id": "send-ready-transition"})
            assert result["submission_confirmed"] is True
            assert tmux.pastes == ["ready now"] and tmux.enters == 0
        finally:
            store.stop()
    _run(go())


@pytest.mark.parametrize("cancel_send", [False, True])
@pytest.mark.parametrize("writer", ["publish", "adopt_delivered", "adopt_indeterminate"])
def test_claude_bootstrap_publication_serializes_with_input(tmp_path: Path, cancel_send: bool, writer: str) -> None:
    """The real bootstrap publisher cannot invalidate an admitted in-flight input."""
    async def go() -> None:
        captured, release_capture = asyncio.Event(), asyncio.Event()
        order: list[str] = []
        class PausedTmux(FakeTmux):
            async def capture(self, name: str) -> str:
                if not captured.is_set():
                    captured.set()
                    await release_capture.wait()
                return await super().capture(name)
            async def paste(self, name: str, text: str) -> None:
                row = await store.fetch_session(HOST, NAME)
                assert row["bootstrap_state"] == "ready"
                order.append("paste")
                await super().paste(name, text)
        tmux = PausedTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        send_task = publish_task = acquire_waiter = None
        try:
            # The public contract cancel fence makes _adopt_interrupted_spawn fail closed
            # without a matching nonce-bearing reservation for its request_id.
            # Seed it (adopt variants only) and open the row under the SAME fence
            # so open() accepts the reserved name; the publish variant reserves
            # nothing and its send/lock timing is untouched.
            adopt_fence = "synthetic-adoption" if writer != "publish" else None
            if adopt_fence:
                await store.reserve_stream_id(
                    HOST, NAME, ttl_s=600, request_id=adopt_fence, nonce="synthetic-nonce",
                )
            await sessions.open(
                HOST, NAME, provider="claude", bootstrap_state="ready", fence=adopt_fence,
            )
            send_task = asyncio.create_task(comms.send({
                "stream_id": f"{HOST}:{NAME}", "text": "serialized input",
                "request_id": "send-publish-race",
            }))
            await asyncio.wait_for(captured.wait(), 2)
            async def publish() -> None:
                if writer == "publish":
                    await comms.spawnctl._publish_spawn_state(HOST, NAME, "starting")
                else:
                    async def no_reset(*_args, **_kwargs):
                        return False
                    async def settled(*_args, **_kwargs):
                        return ("delivered" if writer == "adopt_delivered" else "indeterminate",
                                "synthetic_evidence", "synthetic_reason")
                    comms.spawnctl._reset_blocked_spawn_recorded = no_reset
                    comms.spawnctl._settle_adoption = settled
                    await comms.spawnctl._adopt_interrupted_spawn(
                        HOST, NAME, "synthetic-adoption", {"open_fields": {"objective": "Exercise adoption and input serialization"}, "brief": "initial brief"}, tmux,
                    )
                order.append("publication")
            lock = sessions._lifecycle_lock(HOST, NAME)
            acquire_attempted = asyncio.Event()
            acquire = lock.acquire
            async def observe_acquire():
                acquire_attempted.set()
                return await acquire()
            lock.acquire = observe_acquire
            publish_task = asyncio.create_task(publish())
            # This is the existing authority lock, not a second input-only lock.
            assert lock.locked()
            acquire_waiter = asyncio.create_task(acquire_attempted.wait())
            await asyncio.wait({acquire_waiter, publish_task}, timeout=2,
                               return_when=asyncio.FIRST_COMPLETED)
            assert acquire_attempted.is_set(), "writer bypassed the lifecycle mutex"
            assert not publish_task.done()
            if cancel_send:
                send_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await send_task
            else:
                release_capture.set()
                result = await asyncio.wait_for(send_task, 2)
                assert result["submission_confirmed"] is True
            await asyncio.wait_for(publish_task, 2)
            assert order == (["publication"] if cancel_send else ["paste", "publication"])
            assert (await store.fetch_session(HOST, NAME))["bootstrap_state"] == (
                "started" if writer == "adopt_delivered" else "starting")
            assert not sessions._lifecycle_lock(HOST, NAME).locked()
        finally:
            release_capture.set()
            for task in (send_task, publish_task, acquire_waiter):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (send_task, publish_task, acquire_waiter) if task), return_exceptions=True)
            store.stop()
    _run(go())


def test_claude_published_starting_wins_before_send_and_emits_unlocked(tmp_path: Path) -> None:
    async def go() -> None:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        emitted: list[bool] = []
        class Emitter:
            async def emit_if_changed(self, *, immediate: bool) -> None:
                assert not sessions._lifecycle_lock(HOST, NAME).locked()
                emitted.append(immediate)
        try:
            await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
            sessions._inventory_emitter = Emitter()
            await comms.spawnctl._publish_spawn_state(HOST, NAME, "starting")
            with pytest.raises(VerbError, match="not ready"):
                await comms.send({"stream_id": f"{HOST}:{NAME}", "text": "not admitted"})
            assert emitted == [True]
            assert tmux.pastes == [] and tmux.enters == 0
        finally:
            store.stop()
    _run(go())


def test_photo_only_accept_materialize_echo(tmp_path: Path) -> None:
    async def go() -> tuple[dict, FakeTmux, FakeBlobStore, Store]:
        tmux = FakeTmux()
        blobs = FakeBlobStore()
        stale = tmp_path / "attachments" / f"{SHA}.png"
        stale.parent.mkdir()
        stale.write_bytes(b"stale materialization")
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blobs)
        await _open(comms, sessions)
        result = await comms.send({
            "stream_id": f"{HOST}:{NAME}", "attachments": [{"key": SHA, "mime": "image/png"}],
            "optimistic_id": "opt-photo", "msg_id": "m-photo", "request_id": "send-photo-only",
        })
        return result, tmux, blobs, store

    result, tmux, blobs, store = _run(go())
    try:
        assert result["delivery"] == "landed"
        assert result["submission_confirmed"] is True
        assert result["attempt"] == 1
        assert result["receipt_id"]
        projected = _run(store.get_send_receipt(f"{HOST}:{NAME}", "send-photo-only"))
        assert projected is not None and projected["state"] == "landed"
        assert projected["content_kind"] == "attachment_only"
        assert projected["attachment_count"] == 1
        assert projected["receipt_id"] == result["receipt_id"]
        assert blobs.reads == [SHA]
        assert len(tmux.pastes) == 1
        path = tmp_path / "attachments" / f"{SHA}.png"
        assert path.read_bytes() == PNG
        assert tmux.pastes[0] == f"Look at the image file at {path}, then respond to the user's message."
    finally:
        store.stop()


def test_caption_image_accept_materialize_echo(tmp_path: Path) -> None:
    async def go() -> tuple[dict, FakeTmux, Store]:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        await _open(comms, sessions)
        result = await comms.send({
            "stream_id": f"{HOST}:{NAME}", "message": "  see this  ",
            "attachments": [{"key": SHA, "mime": "image/png", "bytes": len(PNG)}],
            "optimistic_id": "opt-caption", "msg_id": "m-caption",
        })
        return result, tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["delivery"] == "landed"
        path = tmp_path / "attachments" / f"{SHA}.png"
        assert tmux.pastes == [f"Look at the image file at {path}, then respond to the user's message: see this"]
    finally:
        store.stop()


def test_remote_attachment_materializes_on_agent_host(tmp_path: Path) -> None:
    async def go() -> tuple[dict, FakeTmux, Store]:
        local_tmux = FakeTmux()
        remote_tmux = FakeTmux()
        hosts = FakeHosts(local_tmux, remote_tmux=remote_tmux)
        comms, store, sessions = _new_comms(
            local_tmux, tmp_path, hosts=hosts,
        )
        await _open(comms, sessions, REMOTE)
        result = await comms.send({
            "stream_id": f"{REMOTE}:{NAME}", "attachments": [{"key": SHA, "mime": "image/png"}],
        })
        return result, remote_tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["host"] == REMOTE
        assert len(tmux.staged) == 1
        path, data = tmux.staged[0]
        assert path == f"/tmp/public-fixture/.cache/pentacle-stream/attachments/{SHA}.png"
        assert data == PNG
        assert tmux.pastes == [f"Look at the image file at {path}, then respond to the user's message."]
    finally:
        store.stop()


VALID = {"key": SHA, "mime": "image/png"}


@pytest.mark.parametrize(
    ("attachments", "expected"),
    [
        ({}, "attachment_invalid"),
        ([{}], "attachment_invalid"),
        ([{**VALID, "key": "g" * 64}], "attachment_invalid"),
        ([{**VALID, "mime": "image/gif"}], "attachment_invalid"),
        ([{**VALID, "width": True}], "attachment_invalid"),
        ([{**VALID, "height": -1}], "attachment_invalid"),
        ([{**VALID, "bytes": 25 * 1024 * 1024 + 1}], "attachment_invalid"),
        ([VALID] * 6, "attachment_invalid"),
    ],
)
def test_attachment_rejections_are_pre_paste(tmp_path: Path, attachments, expected: str) -> None:
    async def go() -> tuple[VerbError | None, FakeTmux, FakeBlobStore, Store]:
        tmux = FakeTmux()
        blobs = FakeBlobStore()
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blobs)
        await _open(comms, sessions)
        try:
            await comms.send({"stream_id": f"{HOST}:{NAME}", "message": "caption", "attachments": attachments})
        except VerbError as exc:
            return exc, tmux, blobs, store
        return None, tmux, blobs, store

    error, tmux, blobs, store = _run(go())
    try:
        assert error is not None and error.code == expected
        assert tmux.pastes == []
        assert blobs.reads == []
    finally:
        store.stop()


def test_attachment_fetch_failure_is_durable_not_landed(tmp_path: Path) -> None:
    async def go() -> tuple[dict, FakeTmux, FakeBlobStore, Store]:
        tmux = FakeTmux()
        blobs = FakeBlobStore(error=ValueError("missing blob"))
        comms, store, sessions = _new_comms(tmux, tmp_path, blob_store=blobs)
        await _open(comms, sessions)
        result = await comms.send({
            "stream_id": f"{HOST}:{NAME}", "message": "caption", "attachments": [VALID],
            "request_id": "send-fetch-failure",
        })
        return result, tmux, blobs, store

    result, tmux, blobs, store = _run(go())
    try:
        assert result["delivery"] == "not_landed"
        assert result["receipt_id"]
        projected = _run(store.get_send_receipt(f"{HOST}:{NAME}", "send-fetch-failure"))
        assert projected is not None and projected["state"] == "not_landed"
        assert projected["reason"] == "attachment_fetch_failed"
        assert blobs.reads == [SHA]
        assert tmux.pastes == []
    finally:
        store.stop()


def test_remote_attachment_staging_failure_is_durable_not_landed(tmp_path: Path) -> None:
    async def go() -> tuple[dict, FakeTmux, Store]:
        local_tmux = FakeTmux()
        remote_tmux = FakeTmux()
        hosts = FakeHosts(local_tmux, remote_tmux=remote_tmux, fail_stage=True)
        comms, store, sessions = _new_comms(local_tmux, tmp_path, hosts=hosts)
        await _open(comms, sessions, REMOTE)
        result = await comms.send({
            "stream_id": f"{REMOTE}:{NAME}", "attachments": [VALID],
            "request_id": "send-stage-failure",
        })
        return result, remote_tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["delivery"] == "not_landed"
        projected = _run(store.get_send_receipt(f"{REMOTE}:{NAME}", "send-stage-failure"))
        assert projected is not None and projected["state"] == "not_landed"
        assert projected["reason"] == "attachment_stage_failed"
        assert tmux.pastes == []
    finally:
        store.stop()


@pytest.mark.parametrize(
    ("phase", "expected_state", "expected_delivery"),
    [
        ("not_started", "not_landed", "not_landed"),
        ("body_maybe_pasted", "accepted", "committed_pending_proof"),
        ("enter_failed", "accepted", "committed_pending_proof"),
    ],
)
def test_paste_failure_phase_appends_durable_receipt(
    tmp_path: Path, phase: str, expected_state: str, expected_delivery: str,
) -> None:
    async def go() -> tuple[dict, Store]:
        tmux = FakeTmux(fail_phase=phase)
        comms, store, sessions = _new_comms(tmux, tmp_path)
        await _open(comms, sessions)
        result = await comms.send({
            "stream_id": f"{HOST}:{NAME}", "message": "will fail", "optimistic_id": "opt-fail",
            "request_id": f"send-paste-{phase}",
        })
        return result, store

    result, store = _run(go())
    try:
        assert result["delivery"] == expected_delivery
        projected = _run(store.get_send_receipt(f"{HOST}:{NAME}", f"send-paste-{phase}"))
        assert projected is not None and projected["state"] == expected_state
    finally:
        store.stop()


def test_text_only_contract_matrix(tmp_path: Path) -> None:
    async def go() -> tuple[list[dict], FakeTmux, Store]:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        await _open(comms, sessions)
        replies = [
            await comms.send({"stream_id": f"{HOST}:{NAME}", "message": "preferred", "text": "ignored"}),
            await comms.send({"stream_id": f"{HOST}:{NAME}", "text": "text alias"}),
            await comms.send({"stream_id": f"{HOST}:{NAME}", "message": "\x1b[31mclean\x1b[0m", "sanitize": True}),
            await comms.send({"stream_id": f"{HOST}:{NAME}", "message": "urgent", "urgent": True}),
        ]
        return replies, tmux, store

    replies, tmux, store = _run(go())
    try:
        assert all(reply["delivery"] == "landed" for reply in replies)
        assert tmux.pastes == ["preferred", "text alias", "clean", "urgent"]
        assert tmux.escapes == 1
    finally:
        store.stop()


def test_sanitize_does_not_hide_invalid_attachment_container(tmp_path: Path) -> None:
    tmux = FakeTmux()
    comms, store, sessions = _new_comms(tmux, tmp_path)
    try:
        _run(sessions.open(HOST, NAME, provider="codex"))
        with pytest.raises(VerbError) as raised:
            _run(
                comms.send(
                    {
                        "stream_id": f"{HOST}:{NAME}",
                        "message": "\x1b[31m",
                        "sanitize": True,
                        "attachments": {},
                    }
                )
            )
        assert raised.value.code == "attachment_invalid"
        assert not tmux.pastes
    finally:
        store.stop()


def test_whitespace_only_text_rejects_before_paste(tmp_path: Path) -> None:
    async def go() -> tuple[VerbError | None, FakeTmux, Store]:
        tmux = FakeTmux()
        comms, store, sessions = _new_comms(tmux, tmp_path)
        await _open(comms, sessions)
        try:
            await comms.send({"stream_id": f"{HOST}:{NAME}", "message": "  \n\t"})
        except VerbError as exc:
            return exc, tmux, store
        return None, tmux, store

    error, tmux, store = _run(go())
    try:
        assert error is not None and error.code == "bad_request"
        assert tmux.pastes == []
    finally:
        store.stop()


def test_stale_history_does_not_confirm_identical_active_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import comms as comms_module

    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_POLL_S", 0.001)
    tmux = FakeTmux(submit_on_paste=False)
    tmux.screen = "⏺ repeat\n❯ repeat\n"
    comms, store, sessions = _new_comms(tmux, tmp_path)
    try:
        _run(sessions.open(HOST, NAME, provider="codex"))
        result = _run(comms.send({"stream_id": f"{HOST}:{NAME}", "message": "repeat"}))
        assert result["delivery"] == "not_landed"
        assert result["submission_confirmed"] is False
        assert result["reason"] == "active_draft"
        assert result["attempts"] == 2
        assert tmux.pastes == ["repeat"]
        assert tmux.enters == 1
    finally:
        store.stop()


def test_enter_retry_never_repastes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import comms

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def go() -> tuple[dict, FakeTmux, Store]:
        tmux = FakeTmux(submit_on_paste=False, submit_on_retry=True)
        tmux.screen = "⏵⏵ bypass permissions on\n❯ retry me"
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await _open(comms_obj, sessions)
        result = await comms_obj.send({"stream_id": f"{HOST}:{NAME}", "message": "retry me"})
        return result, tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["delivery"] == "landed"
        assert result["submission_confirmed"] is True
        assert result["attempt"] == 2
        assert tmux.pastes == ["retry me"]
        assert tmux.enters == 1
    finally:
        store.stop()


def test_unexpected_injection_failure_stays_durably_pending(tmp_path: Path) -> None:
    tmux = FakeTmux()
    tmux.paste_error = RuntimeError("tmux disconnected")
    comms, store, sessions = _new_comms(tmux, tmp_path)

    try:
        asyncio.run(_open(comms, sessions))
        result = asyncio.run(comms.send({
            "stream_id": f"{HOST}:{NAME}", "text": "hello", "request_id": "send-paste-exception",
        }))
        assert result["delivery"] == "committed_pending_proof"
        assert result["action_status"] == "committed"
        assert result["confirmation_status"] == "pending"
        assert result["do_not_resubmit"] is True
        assert "DO NOT RESUBMIT" in result["retry_guidance"]
        projected = asyncio.run(store.get_send_receipt(f"{HOST}:{NAME}", "send-paste-exception"))
        assert projected is not None and projected["state"] == "accepted"
    finally:
        store.stop()


def test_unconfirmed_never_landed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import comms

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def go() -> tuple[dict, FakeTmux, Store]:
        tmux = FakeTmux(submit_on_paste=False, submit_on_retry=False)
        tmux.screen = (
            "OpenAI Codex\n─────────\n› never landed\n"
            "  gpt-5-codex high"
        )
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await sessions.open(HOST, NAME, provider="codex")
        result = await comms_obj.send({"stream_id": f"{HOST}:{NAME}", "message": "never landed"})
        return result, tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["delivery"] == "not_landed"
        assert result["submission_confirmed"] is False
        assert result["reason"] == "active_draft"
        assert result["attempts"] == 2
        assert tmux.pastes == ["never landed"]
        assert tmux.enters == 1
    finally:
        store.stop()


def test_claude_native_queue_is_committed_pending_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message natively queued into a BUSY claude seat — pasted, left the composer
    (not in the active draft), not yet echoed into history within the evidence window
    — is committed_pending_proof, never a hard not_landed. Claude queues mid-turn input
    natively exactly like codex (boot_ready DRAFT/SUBMIT predicates + the design note at
    boot_ready.py), so it must classify symmetrically with codex, not fail.

    Regression for spec_pentacle__mobile_send_status_reconcile_2026_09 (bug_ref:
    send-status-reconcile): the phone/Nexus 'send failed' on a genuinely-queued message.
    Claude accepted the submission into its native queue before the user event
    appeared; the receipt must preserve that pending commitment.
    """
    import comms

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def go() -> tuple[dict, FakeTmux, Store]:
        # Busy claude pane: input caret present and EMPTY; the queued brief is neither in
        # history (unsubmitted) nor in the draft box (it sits in claude's native queue).
        tmux = FakeTmux(submit_on_paste=False, submit_on_retry=False)
        tmux.screen = "✻ Compacting conversation…\n─────\n❯ \n  ⏵⏵ accept edits on"
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
        result = await comms_obj.send({
            "stream_id": f"{HOST}:{NAME}", "message": "brief for a busy claude seat",
            "request_id": "send-claude-native-queue",
        })
        return result, tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["delivery"] == "committed_pending_proof"
        assert result["submission_confirmed"] is False
        assert result["action_status"] == "committed"
        assert result["confirmation_status"] == "pending"
        assert result["do_not_resubmit"] is True
        # The pasted brief left the composer (native queue); no draft => no false not_landed.
        assert tmux.pastes == ["brief for a busy claude seat"]
        projected = asyncio.run(
            store.get_send_receipt(f"{HOST}:{NAME}", "send-claude-native-queue")
        )
        assert projected is not None and projected["state"] == "accepted"
    finally:
        store.stop()


def test_claude_active_draft_still_not_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard against over-broadening the queue fix: a claude brief left UNSUBMITTED in the
    active draft box (genuinely not committed to the target) still classifies not_landed
    with reason active_draft, so a truly-undelivered send still fails with retry.
    spec_pentacle__mobile_send_status_reconcile_2026_09 (bug_ref: send-status-reconcile).
    """
    import comms

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def go() -> tuple[dict, FakeTmux, Store]:
        tmux = FakeTmux(submit_on_paste=False, submit_on_retry=False)
        tmux.screen = "✻ Working…\n─────\n❯ stuck in the draft box\n"
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
        result = await comms_obj.send({
            "stream_id": f"{HOST}:{NAME}", "message": "stuck in the draft box",
            "request_id": "send-claude-active-draft",
        })
        return result, tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["delivery"] == "not_landed"
        assert result["submission_confirmed"] is False
        assert result["reason"] == "active_draft"
        projected = asyncio.run(
            store.get_send_receipt(f"{HOST}:{NAME}", "send-claude-active-draft")
        )
        assert projected is not None and projected["state"] == "not_landed"
    finally:
        store.stop()


def test_claude_no_live_composer_is_not_landed_not_silently_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive-evidence gate: when the brief has left the composer but the pane is
    NOT a live claude composer (no ❯ caret — a stale/dead or non-provider pane), the
    send is a genuine non-delivery and must classify not_landed (reason
    no_claude_composer), never a silent committed_pending_proof. Absence of an active
    draft alone is not proof of commit.
    spec_pentacle__mobile_send_status_reconcile_2026_09 (bug_ref: send-status-reconcile),
    QA finding: false-positive commit branch.
    """
    import comms

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)

    async def go() -> tuple[dict, FakeTmux, Store]:
        # No ❯ input caret: a dead/non-provider pane. paste "succeeds" against the
        # pty but nothing is committed, and the post-paste capture has no draft.
        tmux = FakeTmux(submit_on_paste=False, submit_on_retry=False)
        tmux.screen = "bash-5.2$ some unrelated shell output\n(no claude tui here)"
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
        result = await comms_obj.send({
            "stream_id": f"{HOST}:{NAME}", "message": "brief into a dead pane",
            "request_id": "send-claude-no-composer",
        })
        return result, tmux, store

    result, tmux, store = _run(go())
    try:
        assert result["delivery"] == "not_landed"
        assert result["submission_confirmed"] is False
        assert result["reason"] == "no_claude_composer"
        projected = asyncio.run(
            store.get_send_receipt(f"{HOST}:{NAME}", "send-claude-no-composer")
        )
        assert projected is not None and projected["state"] == "not_landed"
    finally:
        store.stop()


# -- provider native queue (spec_pentacle__chat_queued_message_state_2026_10) --

# Claude Code 2.1.289, captured from a live pane 2026-10-05:
# input sent mid-turn is held above the spinner with a "send now" hint.
CLAUDE_BUSY = (
    "● Bash(python3 -c 'import time; time.sleep(300)')\n"
    "  ⎿  Running… (2m 20s · timeout 10m)\n"
    "     (ctrl+b ctrl+b (twice) to run in background)\n"
    "✽ Computing… (2m 22s · ↓ 89 tokens)\n"
    "─────────────────────────────\n"
    "❯ \n"
    "─────────────────────────────\n"
    "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt\n"
)


def _claude_queued(text: str) -> str:
    return (
        "● Bash(python3 -c 'import time; time.sleep(300)')\n"
        "  ⎿  Running… (2m 26s · timeout 10m)\n"
        "     (ctrl+b ctrl+b (twice) to run in background)\n"
        f"❯ {text}\n"
        "  ctrl+x ctrl+s to send now\n"
        "· Computing… (2m 29s · ↓ 89 tokens)\n"
        "─────────────────────────────\n"
        "❯ Press up to edit queued messages\n"
        "─────────────────────────────\n"
        "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt\n"
    )


class ClaudeQueueTmux(FakeTmux):
    def __init__(self) -> None:
        super().__init__(submit_on_paste=False)
        self.screen = CLAUDE_BUSY

    async def paste(self, _name: str, text: str) -> None:
        self.pastes.append(text)
        self.screen = _claude_queued(text)


def test_claude_native_queue_send_result_carries_provider_queued(tmp_path: Path) -> None:
    """A send held in Claude's native queue is delivered but not yet a turn: the
    result stays landed for existing consumers and adds provider_queued, and the
    durable receipt records reason provider_queued."""
    async def go() -> tuple[dict, Store]:
        tmux = ClaudeQueueTmux()
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
        result = await comms_obj.send({
            "stream_id": f"{HOST}:{NAME}", "message": "queued repro message alpha one",
            "request_id": "send-claude-provider-queued",
        })
        return result, store

    result, store = _run(go())
    try:
        assert result["delivery"] == "landed"
        assert result["submission_confirmed"] is True
        assert result["provider_queued"] is True
        receipt = asyncio.run(store.get_send_receipt(f"{HOST}:{NAME}", "send-claude-provider-queued"))
        assert receipt is not None and receipt["state"] == "landed"
        assert receipt["reason"] == "provider_queued"
    finally:
        store.stop()


def test_idle_landed_send_has_no_provider_queued(tmp_path: Path) -> None:
    async def go() -> tuple[dict, Store]:
        tmux = FakeTmux()
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await sessions.open(HOST, NAME, provider="claude", bootstrap_state="ready")
        result = await comms_obj.send({
            "stream_id": f"{HOST}:{NAME}", "message": "plain idle send",
            "request_id": "send-claude-idle",
        })
        return result, store

    result, store = _run(go())
    try:
        assert result["delivery"] == "landed"
        assert "provider_queued" not in result
        receipt = asyncio.run(store.get_send_receipt(f"{HOST}:{NAME}", "send-claude-idle"))
        assert receipt is not None and not receipt.get("reason")
    finally:
        store.stop()


class CodexQueueTmux(FakeTmux):
    def __init__(self) -> None:
        super().__init__(submit_on_paste=False)
        self.screen = "OpenAI Codex\n• Running python3 -c 'import time; time.sleep(75)'\n─────────\n› \n  gpt-6-luna low"

    async def paste(self, _name: str, text: str) -> None:
        self.pastes.append(text)
        self.screen = (
            "OpenAI Codex\n"
            "• Running python3 -c 'import time; time.sleep(75)'\n"
            "Messages to be submitted after next tool call (press esc to interrupt and send immediately)\n"
            f"↳ {text}\n"
            "─────────\n"
            "› \n"
            "  gpt-6-luna low"
        )


def test_codex_native_queue_send_result_carries_provider_queued(tmp_path: Path) -> None:
    async def go() -> tuple[dict, Store]:
        tmux = CodexQueueTmux()
        comms_obj, store, sessions = _new_comms(tmux, tmp_path)
        await sessions.open(HOST, NAME, provider="codex")
        result = await comms_obj.send({
            "stream_id": f"{HOST}:{NAME}", "message": "codex queued probe",
            "request_id": "send-codex-provider-queued",
        })
        return result, store

    result, store = _run(go())
    try:
        assert result["delivery"] == "landed"
        assert result["provider_queued"] is True
        receipt = asyncio.run(store.get_send_receipt(f"{HOST}:{NAME}", "send-codex-provider-queued"))
        assert receipt is not None and receipt["reason"] == "provider_queued"
    finally:
        store.stop()
