"""Operator video admission and recipient checks, using synthetic identities and local files."""
import asyncio
from contextlib import asynccontextmanager
import base64
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from chat_video_fixture import AUTH, OPERATOR, SETTINGS, CopyPreparer, call, store_film, videos_fixture
from main import assemble_blobs, assemble_chat_videos
from test_assistant_composite_addressing import _run, COMPOSITE_CHAT, SEAT_B
from sessions import VerbError

MOBILE = dict(OPERATOR, transport="v2", operator_trusted=True, connection_client="pentacle-mobile")
TARGET = AUTH["stream_id"]
GEN = AUTH["session_generation"]


def configure(videos):
    registry = {MOBILE["credential_id"]: {"client_kind": MOBILE["connection_client"]}}
    async def release(host):
        return "a" * 40
    videos.operator.release = release
    videos.operator.registry = lambda: registry
    videos.operator.current = lambda owner, auth: owner == "connection"
    videos.settings = replace(SETTINGS, operator_enabled=True,
                              receivers=frozenset({TARGET.split(":")[0], SEAT_B.split(":")[0]}))
    return registry


def test_receivers_must_be_explicit_hosts():
    from chat_video_settings import VideoSettings
    name = "PENTACLE_OPERATOR_VIDEO_RECEIVERS"
    assert not VideoSettings.from_env({}).receivers
    assert VideoSettings.from_env({name: "one, two"}).receivers == {"one", "two"}
    for invalid in ("*", "host:seat", "host,", "a b", "a//b", "."):
        with pytest.raises(ValueError):
            VideoSettings.from_env({name: invalid})


def test_disabled_by_default_does_not_disable_agent(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _):
            assert not (await call(videos, "limits", auth=MOBILE))["upload"]
            assert (await call(videos, "limits"))["upload"]
            with pytest.raises(VerbError) as caught:
                await call(videos, "begin", auth=MOBILE, name="one.mp4", size_bytes=1)
            assert caught.value.code == "operator_videos_disabled"
    asyncio.run(run())


@pytest.mark.parametrize("bad", [
    {"service_authenticated": True}, {"scoped_principal": True}, {"dot_principal": True},
    {"outbound_finisher": True}, {"operator_authority_source": "stream_token"},
    {"operator_trusted": False}, {"credential_id": "another"}, {"transport": "legacy"},
])
def test_refuse_non_operator(tmp_path, bad):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _):
            configure(videos)
            with pytest.raises(VerbError):
                await call(videos, "begin", auth={**MOBILE, **bad}, name="one.mp4", size_bytes=1)
    asyncio.run(run())


def test_uploader_and_canonical_facts(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _):
            registry = configure(videos)
            video = await store_film(videos, auth=MOBILE)
            op = videos.operator
            sender = op.sender(MOBILE, "connection")
            raw = [{**video, "filename": "spoof.mp4", "duration_ms": 1}]
            item, = await op.resolve(raw, sender)
            assert item["filename"] == "clip.mp4" and item["duration_ms"] == 1500
            assert "uploader" not in item
            for wrong in ([dict(item, key="1"*64)], [item, item], [dict(item, upload_id="vid-" + "0"*32)]):
                with pytest.raises(VerbError):
                    await op.resolve(wrong, sender)
            registry["other"] = dict(registry["synthetic"])
            other = op.sender(dict(MOBILE, credential_id="other", operator_principal="operator:other"), "connection")
            with pytest.raises(VerbError) as caught:
                await op.resolve(raw, other)
            assert caught.value.code == "operator_video_sender_unverified"
            registry["synthetic"]["revoked_at"] = "revoked"
            with pytest.raises(VerbError):
                await op.resolve(raw, sender)
            with pytest.raises(ValueError):
                await videos.for_message([video["upload_id"]], "test:assistant")
    asyncio.run(run())


@pytest.mark.parametrize("change", ["switch", "generation", "revoked", "connection", "seat", "receipt", "receiver"])
def test_recipient_and_final_fence(tmp_path, change):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            registry = configure(videos)
            op = videos.operator
            video = await store_film(videos, auth=MOBILE)
            sender = replace(op.sender(MOBILE, "connection"), receiver_target=TARGET)
            items = await op.resolve([video], sender)

            def seed(conn):
                host, name = TARGET.split(":")
                conn.execute("INSERT INTO sessions(host,session_name,visibility,created_at) VALUES(?,?,?,?)",
                             (host, name, "hidden", "2026-01-01"))
                conn.execute("INSERT OR REPLACE INTO v2_session_generations VALUES(?,?,?)", (host, name, GEN))
                with conn:
                    return op.record(conn, sender, "direct", TARGET, "logical", "send-test", "caption",
                                     items, TARGET, GEN)
            locator = await store.submit(seed)
            await store.append_send_receipt(to_stream_id=TARGET, request_id="send-test", receipt_id="receipt-test",
                state="landed", wire_text=op.command(locator), display_text="caption", attachments=items,
                delivery="landed", submission_confirmed=True, optimistic_id="logical",
                actor_stream_id=MOBILE["operator_principal"], actor_trusted=True,
                meta_json=json.dumps({"_send_lifecycle": ["2026-01-01", GEN]}))
            owner = object()
            async def pull(action, **fields):
                return await op.pull({"type": "chat_attachment." + action, "_auth_context": AUTH,
                                      "_client_websocket": owner, "request_id": "test", **fields})
            with pytest.raises(VerbError):
                await pull("open", locator="0" * 32)
            await op.before_input(SimpleNamespace(
                message={"_media_locator": locator, "_video_sender": sender},
                route={"final_target": TARGET}, lifecycle=("2026-01-01", GEN)))
            reply = await pull("open", locator=locator)
            receipt = reply["files"][0]["receipt"]
            assert receipt not in str(items) and "path" not in str(reply)
            piece = await pull("read", receipt=receipt, offset=0, length=4)
            assert base64.b64decode(piece["data_b64"]) == b"synt"
            if change == "switch":
                videos.settings = replace(videos.settings, operator_enabled=False)
            elif change == "generation":
                def restart(conn):
                    with conn:
                        conn.execute("UPDATE v2_session_generations SET generation='changed'")
                await store.submit(restart)
            elif change == "revoked":
                registry.clear()
            elif change == "receiver":
                videos.settings = replace(videos.settings, receivers=frozenset({"elsewhere"}))
            elif change == "connection":
                owner = object()
            elif change == "seat":
                async def pull(action, **fields):
                    return await op.pull({"type": "chat_attachment." + action, "_client_websocket": owner,
                                          "_auth_context": dict(AUTH, stream_id="foreign:agent"), **fields})
            else:
                receipt = "bad"
            for action in ("read", "complete"):
                with pytest.raises(VerbError):
                    await pull(action, receipt=receipt, offset=4, length=4)
    asyncio.run(run())


def test_web_sender_stays_bound_to_viewer_and_credential(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _):
            registry = configure(videos)
            registry["synthetic"]["client_kind"] = "pentacle"
            web = dict(MOBILE, connection_client="pentacle", video_viewer="a"*64)
            video = await store_film(videos, auth=web)
            op = videos.operator
            assert await op.resolve([video], op.sender(web, "connection"))
            for viewer in ("", "b"*64, None, True):
                with pytest.raises(VerbError) as caught:
                    await op.resolve([video], op.sender(dict(web, video_viewer=viewer), "connection"))
                assert caught.value.code == "operator_video_sender_unverified"
    asyncio.run(run())


@asynccontextmanager
async def installed(h, root):
    blobs = assemble_blobs(str(root / "blobs"), attachment_store=h.store)
    await blobs.start()
    videos = assemble_chat_videos(h.server, blobs, root / "videos", settings=SETTINGS, preparer=CopyPreparer())
    registry = configure(videos)
    h.server.operator_credential_registry = SimpleNamespace(load=lambda: SimpleNamespace(credentials=registry))
    await videos.start()
    try:
        yield videos, await store_film(videos, auth=MOBILE)
    finally:
        await videos.stop()


async def activated_pull(h, videos, kind, expected):
    """Exercise delivery activation, complete retrieval and one-use receipt on a synthetic seat socket."""
    from operator_videos import PREFIX

    op = videos.operator
    def find(conn):
        row, = conn.execute("SELECT locator,active FROM v2_operator_media WHERE kind=?", (kind,)).fetchall()
        return row["locator"], row["active"]
    locator, active = await h.store.read_feature(find)
    owner = object()
    h.server._client_send_locks[owner] = asyncio.Lock()
    auth = dict(AUTH, stream_id=SEAT_B, session_generation=h.gen[SEAT_B])

    async def pull(action, **fields):
        verb = "chat_attachment." + action
        return await videos.wire_handlers()[verb]({"type": verb, "_client_websocket": owner,
            "_auth_context": auth, "request_id": "fetch-" + action, **fields})

    try:
        if kind == "thread":
            assert not active
            with pytest.raises(VerbError):
                await pull("open", locator=locator)
            notice = PREFIX + locator
            claimed = await h.store.claim_outbound_notice(notice, owner="fixture", lease_s=60)
            assert claimed and claimed["recipient_stream_id"] == SEAT_B
            def deliver(conn):
                with conn:
                    op.notice("fixture", conn, notice, {"to_stream_id": SEAT_B, "proof_generation": h.gen[SEAT_B]})
            await videos.write(deliver)
        else:
            assert active
        item, = (await pull("open", locator=locator))["files"]
        assert item["size"] == len(expected) and item["key"] == hashlib.sha256(expected).hexdigest()
        piece = await pull("read", receipt=item["receipt"], offset=0, length=item["size"])
        assert base64.b64decode(piece["data_b64"], validate=True) == expected
        assert (await pull("complete", receipt=item["receipt"]))["type"] == "chat_attachment.complete.ok"
        with pytest.raises(VerbError):
            await pull("read", receipt=item["receipt"], offset=0, length=1)
        again, = (await pull("open", locator=locator))["files"]
        assert again["receipt"] != item["receipt"]
    finally:
        h.server._client_send_locks.pop(owner)
        await videos.abort_connection(owner)
    assert owner not in op.connections


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("caption", ["", "same caption", "  Cafe\u0301 \n again  ", "   "])
def test_direct_receipt_before_paste_and_retry(tmp_path, caption):
    async def journey(h):
        async with installed(h, tmp_path) as (videos, video):
            msg = dict(stream_id=SEAT_B, text=caption, attachments=[video],
                       expected_session_generation=h.gen[SEAT_B], request_id="send-video-1",
                       optimistic_id="video-1", _auth_context=dict(MOBILE, video_socket="connection"))
            first = await h.server._on_send(msg)
            assert first["submission_confirmed"], first
            wire = h.tmux.inputs[-1][1]
            assert not caption or "\n" + caption in wire
            event = await h.store.stamp_event_with_send_receipt(
                dict(kind="USER", stream_id=SEAT_B, text=wire, request_id=msg["request_id"]))
            assert event["text"] == caption and event["optimistic_id"] == "video-1"
            receipt = await h.store.get_send_receipt(SEAT_B, msg["request_id"])
            assert receipt["request_id"] == msg["request_id"] and receipt["to_stream_id"] == SEAT_B
            assert receipt["state"] == "landed"
            assert event["attachments"][0]["upload_id"] == video["upload_id"]
            assert event["session_generation"] == h.gen[SEAT_B]
            def granted(conn):
                locator, = conn.execute("SELECT locator FROM v2_operator_media WHERE kind='direct'").fetchone()
                return videos.operator.authorize(conn, locator, SEAT_B, h.gen[SEAT_B])
            assert (await h.store.read_feature(granted))[0]["upload_id"] == video["upload_id"]
            await activated_pull(h, videos, "direct", b"synthetic film")
            assert (await h.server._on_send(msg))["coalesced"]
            assert h.inputs_at(SEAT_B) == 1
            for delta in (dict(attachments=[]), dict(text="changed"), dict(expected_session_generation="changed"),
                          dict(attachments=[dict(video, key="1"*64)])):
                with pytest.raises((VerbError, ValueError)):
                    await h.server._on_send(dict(msg, **delta))
            videos.settings = replace(videos.settings, operator_enabled=False)
            with pytest.raises(VerbError) as caught:
                await h.server._on_send(msg)
            assert caught.value.code == "operator_videos_disabled"
            assert h.inputs_at(SEAT_B) == 1
    _run(tmp_path, journey)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_home_rebind_cannot_inherit_movie(tmp_path):
    async def journey(h):
        async with installed(h, tmp_path) as (_, video):
            msg = dict(stream_id=COMPOSITE_CHAT, message="", attachments=[video], msg_id="video-home",
                       request_id="send-video-home", _auth_context=dict(MOBILE, video_socket="connection"))
            async def send():
                return await h.server._on_send(msg, admit_operator=lambda: lambda: MOBILE["operator_principal"])
            assert (await send())["assistant_composite"]["message_id"] == "video-home"
            assert (await send())["assistant_composite"]["duplicate"]
            await h.move_to_b()
            with pytest.raises(VerbError):
                await send()
    _run(tmp_path, journey, front_desk=True)


async def registered_append(h, **fields):
    """Supply the same admission callback as the dispatcher for this synthetic mobile connection."""
    name = "thread_ledger.thread.append.v2"
    handler = h.ledger.wire_handlers()[name]
    auth = dict(MOBILE, video_socket="connection")
    return await handler(dict(type=name, _auth_context=auth, **fields),
                         admit_operator=lambda: lambda: MOBILE["operator_principal"])


@pytest.mark.usefixtures("virtual_submission_clock")
def test_thread_lead_pinned_at_append_and_rechecked(tmp_path, monkeypatch):
    from test_thread_record import prepare, opened, enable, rpc, show
    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        async with installed(h, tmp_path) as (videos, video):
            detail = await show(h, identity, append_protocol="composite_v2")
            assert "operator_video_target" not in detail
            await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
            detail = await show(h, identity, append_protocol="composite_v2")
            pin = detail["operator_video_target"]
            async def append(value):
                return await registered_append(h, thread_id=identity, request_id="send-thread", input="",
                                               attachments=[video], operator_video_target=value)
            for value in ("stale", ""):
                with pytest.raises(VerbError):
                    await append(value)
            assert (await append(pin))["state"] == "saved"
            assert (await append(pin))["state"] == "saved"
            def verify(conn):
                locator, = conn.execute("SELECT locator FROM v2_operator_media WHERE kind='thread'").fetchone()
                return videos.operator.authorize(conn, locator, SEAT_B, h.gen[SEAT_B], active=False)
            assert (await h.store.read_feature(verify))[0]["key"] == video["key"]
            await activated_pull(h, videos, "thread", b"synthetic film")
            import thread_record
            monkeypatch.setattr(thread_record, "PROTOCOL", None)
            with pytest.raises((VerbError, ValueError)):
                await h.store.read_feature(verify)
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["finish", "park", "media"])
def test_ineligible_thread_rejects_previous_pin(tmp_path, monkeypatch, virtual_submission_clock, change):
    import thread_record
    from test_thread_record import prepare, opened, enable, rpc, show
    from test_thread_wake import decide, FUTURE
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        async with installed(h, tmp_path) as (_, video):
            await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
            async def detail():
                return await show(h, identity, append_protocol="composite_v2")
            pin = (await detail())["operator_video_target"]
            if change == "media":
                monkeypatch.setattr(thread_record, "MEDIA_PROTOCOL", None)
            else:
                await decide(h, identity, change, "decision", **(
                    {"evidence": "Done"} if change == "finish" else {"due_at": FUTURE}))
            assert "operator_video_target" not in await detail()
            with pytest.raises(VerbError) as caught:
                await registered_append(h, thread_id=identity, request_id="stale-video",
                                        input="", attachments=[video], operator_video_target=pin)
            assert caught.value.code == "chat_video_other_chat"
            assert not await h.store.read_feature(lambda conn: conn.execute("SELECT 1 FROM v2_operator_media").fetchone())
    _run(tmp_path, journey, front_desk=True)
