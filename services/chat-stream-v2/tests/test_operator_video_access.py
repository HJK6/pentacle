"""Exercise delivery and read authorization after the original video admission."""
from contextlib import asynccontextmanager
from dataclasses import replace
import asyncio
import json

import pytest

from _shared import operator_auth
from operator_videos import PREFIX
from sessions import VerbError
from store import Store
import test_send_semantics
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_B, SENDER, _run
from test_operator_videos import MOBILE, activated_pull, installed, registered_append
from test_scoped_credential import Peer
from test_thread_record import enable, opened, prepare, rpc, show

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.fixture(autouse=True)
def file_store(tmp_path, monkeypatch):
    """An in-memory Store runs every read on its writer. The service reads a file with an archive beside it."""
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "video.db")))


async def archive_bound(h):
    return await h.store.read_feature(
        lambda conn: conn.history_reader and conn.history_archive_path.is_file(), slow=True)


def invalidate(videos, change):
    if change == "off":
        videos.settings = replace(videos.settings, operator_enabled=False)
    else:
        assert change == "revoke"
        videos.operator.registry()[MOBILE["credential_id"]]["revoked_at"] = "2026-01-01T00:00:00Z"


async def grant(h):
    def read(conn):
        row, = conn.execute("SELECT locator,active FROM v2_operator_media").fetchall()
        return tuple(row)
    return await h.store.read_feature(read)


@asynccontextmanager
async def reader(h, videos):
    owner = object()
    h.server._client_send_locks[owner] = asyncio.Lock()

    async def pull(stream, action, **args):
        auth = dict(token_verified=True, stream_id=stream, session_generation=h.gen[stream])
        verb = "chat_attachment." + action
        return await videos.wire_handlers()[verb](dict(
            type=verb, _client_websocket=owner, _auth_context=auth, request_id="fetch-" + action, **args))

    try:
        yield pull
    finally:
        h.server._client_send_locks.pop(owner)
        await videos.abort_connection(owner)


async def denied(call):
    with pytest.raises(VerbError) as error:
        await call
    assert error.value.code == "attachment_unavailable"


@pytest.mark.parametrize("phase,change", [
    ("deliver", "on"), ("queued", "off"), ("queued", "revoke"),
    ("deliver", "off"), ("deliver", "revoke"), ("redeliver", "off"), ("redeliver", "revoke"),
])
def test_home_worker_to_recipient(tmp_path, monkeypatch, phase, change):
    async def journey(h):
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        await h.move_to_b()
        async with installed(h, tmp_path) as (videos, video):
            attempts = []

            async def dispatch(route):
                # Adapt the persisted direct envelope as main._dispatch_assistant_route does.
                attempts.append(route["dispatch_id"])
                envelope = json.loads(route["route_json"])["direct_envelope"]
                host, session = route["route_target"].split(":", 1)
                if phase == "deliver" and change != "on":
                    invalidate(videos, change)
                return await h.comms.send_assistant_backend(dict(
                    host=host, session_name=session, text=envelope["wire_body"],
                    attachments=json.loads(route["attachments_json"]), from_stream_id=route["stream_id"],
                    request_id=route["dispatch_id"], optimistic_id=route["dispatch_id"],
                    _assistant_expected_generation=route["route_target_generation"]))

            h.composite.dispatch = dispatch
            reply = await h.server._on_send(dict(
                stream_id=COMPOSITE_CHAT, message="  Cafe\u0301  ", attachments=[video], msg_id="video-home",
                request_id="send-video-home", _auth_context=dict(MOBILE, video_socket="connection")),
                admit_operator=lambda: lambda: MOBILE["operator_principal"])
            assert reply["assistant_composite"]["message_id"] == "video-home"
            locator, active = await grant(h)
            assert not active
            if phase == "queued":
                invalidate(videos, change)
            if phase == "redeliver":
                pending = []

                async def hold(route):
                    pending.append(route)

                with monkeypatch.context() as patch:
                    patch.setattr(h.composite, "_dispatch_one", hold)
                    await h.composite._run_worker()
                intent, = pending
                assert intent["delivery_state"] == "intent" and not h.tmux.inputs
                invalidate(videos, change)
                await h.composite.redeliver_carried(intent)
            else:
                await h.composite._run_worker()

            route = await h.store.get_assistant_composite_route(
                stream_id=COMPOSITE_CHAT, input_identity="video-home")
            assert attempts == ([] if phase == "queued" else [route["dispatch_id"]])
            if change == "on":
                assert route["delivery_state"] == "landed", route["error_code"]
                assert h.inputs_at(SEAT_B) == len(h.tmux.inputs) == 1
                assert "agent-orch fetch-attachments " + locator in h.tmux.inputs[0][1]
                original = h.tmux.inputs[0][1].split("<assistant-original-input-json>\n", 1)[1]
                assert json.loads(original.split("\n</assistant-original-input-json>", 1)[0])["text"] == "  Cafe\u0301  "
                assert await archive_bound(h)
                await activated_pull(h, videos, "home", b"synthetic film")
            else:
                assert not h.tmux.inputs and await grant(h) == (locator, 0)
                if phase == "queued":
                    assert route["routing_state"] == "routing_failed"
                else:
                    assert route["delivery_state"] == "failed"
                assert route["error_code"] == ("operator_videos_disabled" if change == "off"
                                               else "operator_video_sender_unverified")
                async with reader(h, videos) as pull:
                    await denied(pull(SEAT_B, "open", locator=locator))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("actor", [
    "refresh", "changed", "disconnected", "revoked", "scoped", "seat", "elevated",
    "proxy", "service", "dot", "document",
])
def test_direct_retry_principal(tmp_path, actor):
    async def journey(h):
        async with installed(h, tmp_path) as (videos, video):
            # Restore the daemon's connection and registry checks after the synthetic upload.
            del videos.operator.current
            del videos.operator.registry
            server = h.server
            cid = MOBILE["credential_id"]
            registry = videos.operator.registry()

            async def connect(identity, **trust):
                peer = Peer()
                server._register_client(peer, broadcast=False)
                server._client_identities[peer] = MOBILE["connection_client"]
                server._connection_trust[peer] = operator_auth.ConnectionTrust(
                    transport="v2", credential_id=identity, client_kind=MOBILE["connection_client"],
                    operator_trusted=True, **trust)
                return dict(await server._auth_context(peer, {}), video_socket=peer)

            async def send(auth, item=video):
                return await server._on_send(dict(
                    stream_id=SEAT_B, text="caption", attachments=[item],
                    expected_session_generation=h.gen[SEAT_B], request_id="send-video-retry",
                    optimistic_id="video-retry", _auth_context=auth))

            original = await connect(cid)
            assert (await send(original))["submission_confirmed"]
            before = await h.receipts(SEAT_B)
            server._unregister_client(original["video_socket"])
            retry = await connect(cid)
            if actor == "refresh":
                assert (await send(retry))["coalesced"]
            else:
                if actor == "changed":
                    registry["replacement"] = dict(registry[cid])
                    retry = await connect("replacement")
                    assert retry["operator_authenticated"]
                elif actor == "disconnected":
                    retry = original
                elif actor == "revoked":
                    invalidate(videos, "revoke")
                elif actor == "scoped":
                    scope = {"stream": SEAT_B}
                    registry["scoped"] = dict(registry[cid], scope=scope)
                    retry = await connect("scoped", scope=scope)
                    assert retry["scoped_principal"]
                elif actor == "seat":
                    retry.update(h.peer())
                elif actor == "elevated":
                    retry.update(operator_authority_source="stream_token")
                elif actor == "proxy":
                    retry.update(outbound_finisher=True)
                elif actor == "service":
                    retry.update(service_authenticated=True)
                elif actor == "dot":
                    retry.update(dot_principal=True)
                with pytest.raises(VerbError) as error:
                    if actor == "document":
                        await send(retry, dict(key=video["key"], mime="application/pdf", filename="document.pdf"))
                    else:
                        await send(retry)
                expected = "attachment_invalid" if actor == "document" else "operator_video_sender_unverified"
                assert error.value.code == expected
            assert h.inputs_at(SEAT_B) == len(h.tmux.inputs) == 1
            assert (await h.receipts(SEAT_B))[0] == before[0] == 1

    _run(tmp_path, journey)


@pytest.mark.parametrize("change", ["off", "revoke", "transfer", "merge"])
def test_notice_rechecks_before_activation(tmp_path, monkeypatch, change):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with thread_video(h, tmp_path) as (videos, locator):
            notice = PREFIX + locator
            if change == "transfer":
                await change_thread(h, change)
            claimed = await h.store.claim_outbound_notice(notice, owner="worker", lease_s=60)
            assert claimed["recipient_stream_id"] == SEAT_B
            if change == "merge":
                await change_thread(h, change)
            elif change != "transfer":
                invalidate(videos, change)

            def deliver(conn):
                with conn:
                    videos.operator.notice("worker", conn, notice, dict(
                        to_stream_id=SEAT_B, proof_generation=h.gen[SEAT_B]))

            with pytest.raises(VerbError) as error:
                await videos.write(deliver)
            assert error.value.code == "thread_reply_superseded"
            assert await grant(h) == (locator, 0)
            async with reader(h, videos) as pull:
                for stream in (SEAT_B, SENDER):
                    await denied(pull(stream, "open", locator=locator))

    _run(tmp_path, journey, front_desk=True)


@asynccontextmanager
async def thread_video(h, root, caption="caption"):
    await prepare(h)
    h.thread = await opened(h)
    await enable(h)
    await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)
    async with installed(h, root) as (videos, video):
        detail = await show(h, h.thread, append_protocol="composite_v2")
        result = await registered_append(
            h, thread_id=h.thread, request_id="video-thread", input=caption,
            attachments=[video], operator_video_target=detail["operator_video_target"])
        assert result["state"] == "saved"
        locator, active = await grant(h)
        assert not active
        yield videos, locator


async def change_thread(h, change):
    if change == "transfer":
        from thread_lead_delivery import may_move
        from thread_leads import follow_seat

        def transfer(conn):
            # Exact-generation lead transfer used by store_host_transfer._move_custody.
            with conn:
                assert follow_seat(conn, SEAT_B, h.gen[SEAT_B], SENDER, h.gen[SENDER])
                notice, = conn.execute(
                    "SELECT * FROM v2_outbound_notices WHERE notice_id=?", (PREFIX + locator,)).fetchall()
                assert not may_move(conn, notice, json.loads(notice["metadata"]),
                                    h.gen[SEAT_B], SENDER, h.gen[SENDER])

        locator, _ = await grant(h)
        await h.store.submit(transfer)
        assert (await show(h, h.thread))["lead"]["stream_id"] == SENDER
    else:
        from test_thread_merge_work import combine
        h.survivor = await opened(h, "Destination")
        await rpc(h, "thread.lead.set", thread_id=h.survivor, stream=SENDER)
        # Match test_thread_merge_work for an unfinished message on installations allowing that merge.
        await h.store.put("thread.close.check", "off")
        await combine(h, h.survivor, "join")


@pytest.mark.parametrize("change", ["transfer", "merge"])
def test_thread_access_never_follows_or_revives(tmp_path, monkeypatch, change):
    from test_thread_merge_work import combine
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with thread_video(h, tmp_path) as (videos, locator):
            assert await archive_bound(h)
            await activated_pull(h, videos, "thread", b"synthetic film")
            async with reader(h, videos) as pull:
                await denied(pull(SENDER, "open", locator=locator))
                guessed = ("0" if locator[0] != "0" else "1") + locator[1:]
                await denied(pull(SEAT_B, "open", locator=guessed))
                item, = (await pull(SEAT_B, "open", locator=locator))["files"]
                receipt = item["receipt"]
                guess = ("0" if receipt[0] != "0" else "1") + receipt[1:]
                await denied(pull(SEAT_B, "read", receipt=guess, offset=0, length=1))
                await pull(SEAT_B, "read", receipt=receipt, offset=0, length=1)

                async def refused():
                    for stream in (SEAT_B, SENDER):
                        await denied(pull(stream, "open", locator=locator))
                        await denied(pull(stream, "read", receipt=receipt, offset=1, length=1))
                        await denied(pull(stream, "complete", receipt=receipt))

                await change_thread(h, change)
                await refused()
                if change == "merge":
                    await combine(h, h.survivor, "split", "merge.undo")
                else:
                    await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)
                assert (await show(h, h.thread))["state"] == "open"
                await refused()

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["off", "revoke"])
@pytest.mark.parametrize("stage", ["admission", "staged"])
def test_direct_refusal_at_first_paste(tmp_path, monkeypatch, change, stage):
    async def journey(h):
        async with installed(h, tmp_path) as (videos, video):
            check = videos.operator.before_input
            paste = h.tmux.paste
            attempts = []

            async def interrupt(plan):
                attempts.append(plan.message["request_id"])
                if stage == "admission":
                    invalidate(videos, change)
                await check(plan)

            async def after_staging(*args, **kwargs):
                # load-buffer can yield before the pane accepts the message.
                invalidate(videos, change)
                return await paste(*args, **kwargs)

            monkeypatch.setattr(videos.operator, "before_input", interrupt)
            if stage == "staged":
                monkeypatch.setattr(h.tmux, "paste", after_staging)
            result = await h.server._on_send(dict(
                stream_id=SEAT_B, text="caption", attachments=[video],
                expected_session_generation=h.gen[SEAT_B], request_id="send-video-late",
                optimistic_id="video-late", _auth_context=dict(MOBILE, video_socket="connection")))
            assert attempts == ["send-video-late"] and not h.tmux.inputs
            locator, active = await grant(h)
            assert not active
            async with reader(h, videos) as pull:
                await denied(pull(SEAT_B, "open", locator=locator))
            reason = "operator_videos_disabled" if change == "off" else "operator_video_sender_unverified"
            assert (result["delivery"], result["reason"]) == ("not_landed", reason)

    _run(tmp_path, journey)


def test_pin_from_another_open_thread_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        first = await opened(h)
        second = await opened(h, "Other")
        await enable(h)
        await rpc(h, "thread.lead.set", thread_id=first, stream=SEAT_B)
        await rpc(h, "thread.lead.set", thread_id=second, stream=SENDER)
        async with installed(h, tmp_path) as (_, video):
            one = await show(h, first, append_protocol="composite_v2")
            two = await show(h, second, append_protocol="composite_v2")
            assert one["operator_video_target"] != two["operator_video_target"]
            with pytest.raises(VerbError) as error:
                await registered_append(h, thread_id=second, request_id="wrong-thread", input="caption",
                                        attachments=[video], operator_video_target=one["operator_video_target"])
            assert error.value.code == "thread_revision_conflict"
            assert not await h.store.read_feature(lambda conn: conn.execute(
                "SELECT 1 FROM v2_operator_media").fetchone())

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["off", "revoke", "transfer", "rollback"])
def test_failed_video_notice_is_visible_on_original_turn(tmp_path, monkeypatch, change):
    from outbound_notices import OutboundNoticeQueue
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with thread_video(h, tmp_path) as (videos, locator):
            queue = OutboundNoticeQueue(h.store, h.comms)
            queue.thread_ledger = h.ledger
            if change == "rollback":
                async def unavailable(host):
                    return None
                videos.operator.release = unavailable
            elif change == "transfer":
                await change_thread(h, change)
            else:
                invalidate(videos, change)
            assert not await queue.deliver_now(PREFIX + locator)
            assert not h.tmux.pastes
            assert await grant(h) == (locator, 0)
            status = await rpc(h, "thread.append.status.v2", thread_id=h.thread,
                               original_request_id="video-thread", request_id="check")
            assert status["state"] == "dropped"
            page = await rpc(h, "timeline", thread=h.thread, full=True)
            entry, = [e for e in page["entries"] if e.get("request_id") == "video-thread"]
            assert entry["text"] == "caption"
            assert entry["delivery"] == "not_delivered"
            assert "fetch-attachments" not in str(entry) and locator not in str(entry)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("caption", ["caption", "  Cafe\u0301  ", "   "])
def test_proved_video_survives_worker_stop_before_completion(tmp_path, monkeypatch, caption):
    from outbound_notices import OutboundNoticeQueue
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        async with thread_video(h, tmp_path, caption) as (videos, locator):
            notice = PREFIX + locator
            queue = OutboundNoticeQueue(h.store, h.comms)
            queue.thread_ledger = h.ledger

            paste = h.tmux.paste

            async def landed(name, text, **kwargs):
                await paste(name, text, **kwargs)
                await h.store.append_session_event(SEAT_B, {
                    "stream_id": SEAT_B, "session_id": h.gen[SEAT_B], "provider": "claude",
                    "kind": "USER", "text": text,
                }, identity="video-delivered", limit=500)

            monkeypatch.setattr(h.tmux, "paste", landed)

            async def stop(notice_id, *, owner):
                assert notice_id == notice
                raise asyncio.CancelledError

            with monkeypatch.context() as patch:
                patch.setattr(h.store, "complete_outbound_notice", stop)
                with pytest.raises(asyncio.CancelledError):
                    await queue.deliver_now(notice)
            receipt = await h.store.get_tell_delivery(notice)
            assert receipt["reply"]["delivery_status"] == "delivered"
            assert len(h.tmux.pastes) == 1

            def expire(conn):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (notice,))

            probes = []

            async def unavailable(host):
                probes.append(host)
                return None

            await h.store.submit(expire)
            videos.operator.release = unavailable
            restarted = OutboundNoticeQueue(h.store, h.comms)
            restarted.thread_ledger = h.ledger
            delivered = await restarted.deliver_now(notice)
            page = await rpc(h, "timeline", thread=h.thread, full=True)
            entry, = [e for e in page["entries"] if e.get("request_id") == "video-thread"]
            assert entry["text"] == caption
            assert delivered and not probes and len(h.tmux.pastes) == 1
            assert await grant(h) == (locator, 1)

    _run(tmp_path, journey, front_desk=True)

@pytest.mark.parametrize("route", ["agent", "home", "thread"])
def test_offer_probes_the_current_receiver_and_hides_rollback(tmp_path, route):
    from chat_video_fixture import call

    async def journey(h):
        if route == "home":
            await h.move_to_b()
        if route == "thread":
            await prepare(h)
            h.thread = await opened(h)
            await enable(h)
            await rpc(h, "thread.lead.set", thread_id=h.thread, stream=SEAT_B)
        async with installed(h, tmp_path) as (videos, _):
            if route == "thread":
                detail = await show(h, h.thread, append_protocol="composite_v2")
                dest = dict(kind=route, id=h.thread, assignment=detail["operator_video_target"])
            elif route == "agent":
                dest = dict(kind=route, id=SEAT_B, generation=h.gen[SEAT_B])
            else:
                dest = dict(kind=route, id=COMPOSITE_CHAT)
            calls = []
            async def release(host):
                calls.append(host)
                return "a" * 40 if len(calls) == 1 else None
            videos.operator.release = release
            async def offered(target, auth=MOBILE):
                result = await call(videos, "limits", auth=auth, recipient=target)
                assert result["upload"] is result["receiver_ready"]
                return result["upload"]
            assert not await offered({}, MOBILE)
            assert not await offered(dest, dict(MOBILE, scoped_principal=True))
            if route == "thread":
                assert not await offered(dict(dest, assignment="stale"))
            elif route == "agent":
                assert not await offered(dict(dest, generation="stale"))
            else:
                assert not await offered(dict(dest, id=SEAT_B))
            assert not calls
            assert await offered(dest)
            assert not await offered(dest)
            assert calls == [SEAT_B.split(":")[0]] * 2
            assert (await call(videos, "limits", auth=MOBILE))["upload"]
            assert not h.tmux.pastes
    _run(tmp_path, journey, front_desk=True)
