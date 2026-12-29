"""A prepared film in each of the three places an agent can send it to."""
import asyncio
import base64
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat_video_fixture import (
    AUTH, OPERATOR, SETTINGS, CopyPreparer, call, change, films, rows, send_pieces, store_film, work_files,
)
from chat_video_prepare import NotPlayable
from main import assemble_blobs, assemble_chat_videos
from sessions import VerbError
from test_inbound_admission_bounds import clients, eventually
from test_managed_attachment_publish import ASSISTANT, ROOT, publication_fixture
from test_managed_attachment_upload import upload
import test_thread_lead_moves as moves
from test_thread_dashboard_link import cli
from test_thread_post_wire import daemon, mode, snapshot
from test_thread_registry import timeline

OWN = AUTH["stream_id"]


@asynccontextmanager
async def assembled(server, blobs, root):
    server.broadcast = AsyncMock()
    videos = assemble_chat_videos(server, blobs, root, settings=SETTINGS, preparer=CopyPreparer())
    await videos.start()
    try:
        yield videos
    finally:
        await videos.stop()


@asynccontextmanager
async def sending(tmp_path):
    async with publication_fixture(tmp_path) as (blobs, store, server, msg):
        async with assembled(server, blobs, tmp_path / "videos") as videos:
            yield SimpleNamespace(blobs=blobs, store=store, server=server, msg=msg, videos=videos)


async def answers(store, stream=ASSISTANT):
    return [event for event in await store.fetch_session_event_tail(stream, limit=20)
            if event["kind"] in {"ASSIST", "ASSIST_TEXT"}]


def refs(store):
    return store.submit(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM v2_attachment_refs")])


async def code(awaitable):
    with pytest.raises((VerbError, ValueError)) as caught:
        await awaitable
    return getattr(caught.value, "code", None) or str(caught.value)


# -- the front desk chat -------------------------------------------------------

def test_a_publication_carries_its_film_once(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            video = await store_film(h.videos)
            h.msg["attachment_ids"] = [video["upload_id"]]
            first = await h.server._on_assistant_publish(h.msg)
            retry = await h.server._on_assistant_publish(h.msg)
            assert retry["duplicate"] and retry["event_id"] == first["event_id"]
            event, = await answers(h.store)
            carried, = event["attachments"]
            assert carried == {**{name: value for name, value in video.items() if name != "stored"},
                               "publisher": {"stream_id": ROOT,
                                             "generation": h.msg["_auth_context"]["session_generation"]}}
            assert carried["mime"] == "video/mp4" and carried["duration_ms"] == 1500
            assert carried["still"]["mime"] == "image/jpeg"
            assert await h.blobs.read_verified(carried["still"]["key"])
            row, = await rows(h.store)
            assert row["sent_at"]
            assert await refs(h.store) == [{
                "owner_kind": "publication", "owner_id": h.msg["request_id"], "stream_id": ASSISTANT,
                "upload_id": video["upload_id"], "blob_sha": video["key"]}]
    asyncio.run(run())


def test_a_publication_that_fails_leaves_its_film_unsent(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            video = await store_film(h.videos)
            await h.store.submit(lambda conn: conn.execute(
                "CREATE TRIGGER synthetic_ref_failure BEFORE INSERT ON v2_attachment_refs "
                "BEGIN SELECT RAISE(ABORT,'synthetic failure'); END"))
            h.msg["attachment_ids"] = [video["upload_id"]]
            with pytest.raises(Exception, match="synthetic failure"):
                await h.server._on_assistant_publish(h.msg)
            assert not await answers(h.store) and not await refs(h.store)
            assert (await rows(h.store))[0]["sent_at"] is None
    asyncio.run(run())


def test_a_film_travels_alone(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            video, paper = await store_film(h.videos), await upload(h.blobs)
            for ids in ([video["upload_id"], paper["upload_id"]], [paper["upload_id"], video["upload_id"]]):
                h.msg["attachment_ids"] = ids
                assert await code(h.server._on_assistant_publish(h.msg)) == "chat_video_one_per_message"
            assert not await answers(h.store) and not await refs(h.store)
            h.msg["attachment_ids"] = [paper["upload_id"]]
            await h.server._on_assistant_publish(h.msg)
            event, = await answers(h.store)
            assert event["attachments"][0]["mime"] == "application/pdf"
            assert "still" not in event["attachments"][0]
    asyncio.run(run())


def test_another_persons_assistant_takes_no_film(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            video = await store_film(h.videos)
            other = SimpleNamespace(is_stream=lambda stream: stream == "fixture-chat:other")
            h.server.assistant_composites = {"assistant": h.server.assistant_composite, "other": other}
            ids = [video["upload_id"]]
            assert await code(h.server._assistant_publication_attachments(ids, {"stream_id": "fixture-chat:other"})) == (
                "chat_video_other_chat")
            carried, = await h.server._assistant_publication_attachments(ids, {"stream_id": ASSISTANT})
            assert carried["upload_id"] == video["upload_id"]
    asyncio.run(run())


def test_an_unknown_film_is_an_unverified_attachment(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            h.msg["attachment_ids"] = ["vid-" + "0" * 32]
            assert await code(h.server._on_assistant_publish(h.msg)) == "assistant_publish_attachment_unverified"
            assert not await answers(h.store)
    asyncio.run(run())


def drawn_by_clients(film):
    """The rule of the shared client code, whose examples are the fixture."""
    def whole(value, most):
        return type(value) is int and 0 < value <= most

    def sized(part, size, most):
        return whole(part.get(size), most) and all(whole(part.get(side), 16_384) for side in ("width", "height"))
    still = film.get("still") or {}
    return (film.get("mime") == "video/mp4" and still.get("mime") == "image/jpeg"
            and all(re.fullmatch("[0-9a-f]{64}", str(part.get("key"))) for part in (film, still))
            and re.fullmatch("vid-[0-9a-f]{32}", str(film.get("upload_id"))) is not None
            and sized(film, "size", 2**53) and sized(still, "bytes", 25 * 1024 * 1024)
            and whole(film.get("duration_ms"), 86_400_000) and len(film.get("filename") or "") <= 255)


def test_every_client_draws_what_a_message_carries(tmp_path):
    examples = json.loads((Path(__file__).parent / "fixtures/chat_video_attachment_v1.json").read_text())
    assert all(drawn_by_clients(example["attachment"]) for example in examples["valid"])
    assert not any(drawn_by_clients(example["attachment"]) for example in examples["invalid"])

    async def run():
        async with sending(tmp_path) as h:
            video = await store_film(h.videos, name="ü" * 125 + ".mov")
            h.msg["attachment_ids"] = [video["upload_id"]]
            await h.server._on_assistant_publish(h.msg)
            event, = await answers(h.store)
            assert drawn_by_clients(event["attachments"][0])
            assert set(examples["valid"][0]["attachment"]) <= set(event["attachments"][0])
    asyncio.run(run())


# -- the agent's own chat ------------------------------------------------------

def test_an_agent_posts_its_film_in_its_own_chat_once(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            await h.store.open_session(*OWN.split(":"), provider="codex")
            video = await store_film(h.videos)
            first = await call(h.videos, "post", video_id=video["upload_id"], caption=" Look ")
            retry = await call(h.videos, "post", video_id=video["upload_id"], caption=" Look ")
            assert first["stream_id"] == OWN and not first["duplicate"] and retry["duplicate"]
            event, = await answers(h.store, OWN)
            assert event["text"] == "Look" and event["attachment_count"] == 1
            assert event["content_kind"] == "video_and_text" and event["attachments"][0]["key"] == video["key"]
            h.server.broadcast.assert_awaited_once()
            sent, = h.server.broadcast.await_args.args
            assert sent["type"] == "chat.event" and sent["event"]["daemon_seq"] == first["event_id"]
            assert (await rows(h.store))[0]["sent_at"]
    asyncio.run(run())


def test_the_own_chat_is_for_a_verified_agent_and_its_own_film(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            mine = await store_film(h.videos)
            theirs = await store_film(h.videos, b"another", auth={**AUTH, "stream_id": "test-host:other"})
            # Even a stored film without an agent owner cannot be claimed by a seat.
            operators = await store_film(h.videos, b"a third")
            await change(h.store, operators["upload_id"], auth_kind="operator", principal_id="operator:synthetic",
                         seat_stream_id=None, seat_generation=None, credential_id="synthetic")
            for auth in (OPERATOR, {}, {**AUTH, "token_verified": False}):
                assert await code(call(h.videos, "post", auth=auth, video_id=mine["upload_id"])) == (
                    "stream_ownership_unverified")
            for video in (theirs, operators, {"upload_id": "vid-" + "0" * 32}):
                assert await code(call(h.videos, "post", video_id=video["upload_id"])) == "chat_video_unknown"
            assert not await answers(h.store, OWN)
            assert not any(row["sent_at"] for row in await rows(h.store))
    asyncio.run(run())


# -- a thread ------------------------------------------------------------------

@asynccontextmanager
async def threaded(tmp_path):
    async with daemon(tmp_path) as h:
        blobs = assemble_blobs(str(tmp_path / "blobs"), attachment_store=h.store)
        await blobs.start()
        h.server.blobs, h.server.comms = blobs, SimpleNamespace(blob_store=blobs)
        await mode(h, "post")
        async with assembled(h.server, blobs, tmp_path / "videos") as h.videos:
            yield h


def post(h, seat, key, video, message="", **fields):
    return h.ledger.request("thread.post", {"thread_id": h.thread, "key": key, "message": message,
                                            "attachment_ids": [video["upload_id"]], **fields}, moves.auth(seat))


@pytest.mark.asyncio
async def test_a_thread_lead_posts_a_film_and_the_thread_reads_it_back(tmp_path):
    async with threaded(tmp_path) as h:
        video = await store_film(h.videos, auth=moves.auth(h.source))
        first = await post(h, h.source, "film", video)
        retry = await post(h, h.source, "film", video)
        assert not first["duplicate"] and retry["duplicate"] and retry["event_id"] == first["event_id"]
        assert (await rows(h.store))[0]["sent_at"]
        await post(h, h.source, "said", await store_film(h.videos, b"another", auth=moves.auth(h.source)), "Look")

        read = {row["subject_id"]: row for row in await timeline(h, h.thread, full=True)}
        row = read[first["publication_key"]]
        assert row["text"] == video["filename"] and row["attachments"] == [video]
        assert "dashboard_link" not in row and all(value is not None for value in row.values())
        assert read[f"thread-post:{h.thread}:said"]["text"] == "Look"
        assert not any(row.get("attachments") for row in await timeline(h, h.thread))

        # A message's copy never changes. The row of the thread says how the film is now.
        await change(h.store, video["upload_id"], state="gone")
        read = {row["subject_id"]: row for row in await timeline(h, h.thread, full=True)}
        assert read[first["publication_key"]]["attachments"] == [{**video, "stored": False}]


@pytest.mark.asyncio
async def test_a_thread_takes_a_film_only_from_its_lead_and_only_the_leads_own(tmp_path):
    async with threaded(tmp_path) as h:
        stranger = await moves.seat(h, "stranger")
        mine = await store_film(h.videos, auth=moves.auth(h.source))
        theirs = await store_film(h.videos, b"another", auth=moves.auth(stranger))
        earlier = await store_film(h.videos, b"a third", auth=moves.auth((h.source[0], "an-earlier-generation")))
        before = await h.store.submit(snapshot)
        assert await code(post(h, stranger, "k", theirs)) == "thread_lead_unverified"
        for video in (theirs, earlier, {"upload_id": "vid-" + "0" * 32}):
            assert await code(post(h, h.source, "k", video)) == "assistant_publish_attachment_unverified"
        for fields in ({"status": True}, {"attachment_ids": []}, {"attachment_ids": ["a-picture"]},
                       {"attachment_ids": mine["upload_id"]}):
            assert await code(post(h, h.source, "k", mine, **fields)) == "thread_post_invalid:attachment_ids"
        assert await h.store.submit(snapshot) == before
        assert not any(row["sent_at"] for row in await rows(h.store))


@pytest.mark.asyncio
async def test_a_thread_post_without_words_or_film_is_unchanged(tmp_path):
    async with threaded(tmp_path) as h:
        args = {"thread_id": h.thread, "key": "blank"}
        assert await code(h.ledger.request("thread.post", {**args, "message": ""}, moves.auth(h.source))) == (
            "thread_post_invalid:message")
        assert not (await h.ledger.request("thread.post", {**args, "message": " "}, moves.auth(h.source)))["duplicate"]


async def send_file(h, *argv, rc=0):
    code, out, err = await cli(h, h.source, h.token, "send-file", *map(str, argv))
    assert code == rc, (out, err)
    return [json.loads(line) for line in out.splitlines()]


@pytest.mark.asyncio
async def test_the_command_sends_a_film_to_a_thread_and_to_the_own_chat(tmp_path):
    """The real command over the real connection. Only the preparation is made up."""
    async with threaded(tmp_path) as h:
        path = tmp_path / "Clip one.mov"
        path.write_bytes(b"synthetic film" * 100_000)
        receipt, posted = await send_file(h, path, "--thread", h.thread, "--request-id", "once")
        assert receipt["filename"] == "Clip one.mp4" and receipt["size"] == path.stat().st_size
        again, retry = await send_file(h, path, "--thread", h.thread, "--request-id", "once")
        assert again == receipt and retry["duplicate"] and retry["event_id"] == posted["event_id"]
        row = next(row for row in await timeline(h, h.thread, full=True) if row["subject_id"] == posted["publication_key"])
        assert row["attachments"][0]["upload_id"] == receipt["upload_id"]

        own, = await send_file(h, "--upload-id", receipt["upload_id"], "--own", "--caption", "Look")
        event = (await answers(h.store, h.source[0]))[-1]
        assert own["type"] == "chat_video.post.ok" and event["text"] == "Look"
        assert event["attachments"][0]["upload_id"] == receipt["upload_id"]
        assert len(await rows(h.store)) == 1 and not work_files(tmp_path)

        h.videos.preparer.refuse = NotPlayable("synthetic")
        path.write_bytes(b"another film")
        refusal, = await send_file(h, path, "--own", rc=1)
        assert (refusal["error_code"], refusal["error"]) == (
            "chat_video_not_playable", "This video cannot be played in chat. Send it as MP4.")
        assert not work_files(tmp_path)


# -- the connection ------------------------------------------------------------

def test_a_closed_connection_ends_its_upload(tmp_path, monkeypatch):
    async def run():
        async with sending(tmp_path) as h:
            async def auth(_websocket, _msg):
                return dict(AUTH)
            monkeypatch.setattr(h.server, "_auth_context", auth)
            # The server asks for the open seat behind the request, as it has one for every verified sender.
            await h.store.open_session(*OWN.split(":"), provider="claude", session_generation=AUTH["session_generation"])
            async with clients(h.server, 1) as (ws,):
                async def ask(verb, **fields):
                    ws.request("chat_video." + verb, verb, **fields)
                    await eventually(lambda: any(frame.get("request_id") == verb for frame in ws.sent))
                    answer = next(frame for frame in ws.sent if frame.get("request_id") == verb)
                    assert answer["type"] == f"chat_video.{verb}.ok", answer
                    return answer
                begun = await ask("begin", name="clip.mp4", size_bytes=8)
                appended = await ask("append", video_id=begun["video_id"], offset=0,
                                     data_b64=base64.b64encode(b"half").decode())
                assert appended["next_offset"] == 4 and work_files(tmp_path)
            assert not h.videos._uploads and not work_files(tmp_path)
    asyncio.run(run())


def test_a_restart_in_the_middle_of_an_upload_leaves_nothing(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            await send_pieces(h.videos, b"half of it")
            leftover, = (tmp_path / "videos" / ".work").iterdir()
            cut = leftover.read_bytes()
        leftover.write_bytes(cut)
        (tmp_path / "again").mkdir()
        async with publication_fixture(tmp_path / "again") as (blobs, store, server, _msg):
            async with assembled(server, blobs, tmp_path / "videos"):
                assert not work_files(tmp_path) and not films(tmp_path) and not await rows(store)
    asyncio.run(run())


def test_the_service_says_whether_it_takes_films(tmp_path):
    async def run():
        async with sending(tmp_path) as h:
            answer = await call(h.videos, "limits", auth=OPERATOR)
            assert (answer["upload"], answer["max_bytes"]) == (False, SETTINGS.max_bytes)
            assert (await call(h.videos, "limits"))["upload"] is True
            assert set(h.videos.wire_handlers()) <= set(h.server.handlers)
            assert {"chat_video.read", "chat_video.get"} <= h.server.lock_free_reads
    asyncio.run(run())


@pytest.mark.parametrize("upgrade", [False, True], ids=["fresh", "upgrade"])
def test_automatic_video_admission_checks_desk_tools_and_limits(tmp_path, monkeypatch, upgrade):
    from chat_video_settings import PREFIX, SWITCH

    async def run():
        for name in ("ffmpeg", "ffprobe"):
            tool = tmp_path / name
            tool.write_text("#!/bin/sh\n")
            tool.chmod(0o755)
            monkeypatch.setenv(PREFIX + name.upper(), str(tool))
        monkeypatch.delenv(SWITCH, raising=False)
        root = tmp_path / "videos"
        async with publication_fixture(tmp_path) as (blobs, store, server, _):
            server.broadcast = AsyncMock()
            if upgrade:
                async with assembled(server, blobs, root) as previous:
                    film = await store_film(previous)
            for mode in ("off", "missing", "automatic"):
                with monkeypatch.context() as patch:
                    if mode == "off":
                        patch.setenv(SWITCH, "0")
                    elif mode == "missing":
                        patch.setenv(PREFIX + "FFPROBE", str(tmp_path / "absent"))
                    videos = assemble_chat_videos(server, blobs, root, preparer=CopyPreparer())
                    await videos.start()
                    try:
                        videos.place.free_bytes = AsyncMock(return_value=100_000_000_000)
                        if upgrade:
                            data = await call(videos, "read", video_id=film["upload_id"], offset=0, length=9)
                            assert data["data_b64"]
                        if mode != "automatic":
                            assert not videos.takes_films
                            continue
                        with patch.context() as unbound:
                            unbound.setattr(server, "assistant_composite", None)
                            assert not videos.takes_films
                        assert (await call(videos, "limits"))["upload"]
                        with pytest.raises(VerbError) as large:
                            await call(videos, "begin", name="film.mp4", size_bytes=200_000_001)
                        assert large.value.code == "chat_video_too_big"
                        videos.place.free_bytes.return_value = 25_000_000_000
                        assert not (await call(videos, "limits"))["upload"]
                        with pytest.raises(VerbError) as full:
                            await call(videos, "begin", name="film.mp4", size_bytes=1)
                        assert full.value.code == "chat_video_no_room"
                        videos.place.free_bytes.return_value = 100_000_000_000
                        assert (await store_film(videos))["upload_id"]
                    finally:
                        await videos.stop()
    asyncio.run(run())
