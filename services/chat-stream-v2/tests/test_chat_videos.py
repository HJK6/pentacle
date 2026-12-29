"""Upload, storage and removal of chat videos, with made-up bytes and no tools."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import errno

import pytest

from attachment_retention import sweep_managed
from chat_video_fixture import (
    AUTH, OPERATOR, OTHER_SEAT, SETTINGS, CopyPreparer, RoomyPlace, call, change, films, rows, send_pieces, settled,
    store_film, videos_fixture, work_files,
)
from chat_video_place import place_key
from chat_video_prepare import PREPARATION_OVERHEAD, NotPlayable
from chat_video_settings import VideoSettings
from chat_videos import IDLE_SECONDS, ChatVideos, stamp
from sessions import VerbError

OLD = stamp(datetime.now(timezone.utc) - timedelta(hours=25))


async def refused(awaitable):
    with pytest.raises(VerbError) as caught:
        await awaitable
    return caught.value.code, str(caught.value)


def test_a_film_is_stored_with_its_facts(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            body = bytes(range(256)) * 9000  # three pieces
            video = await store_film(videos, body, name="../My clip.MOV")
            row, = await rows(store)
            assert video["upload_id"] == row["video_id"] and video["mime"] == "video/mp4"
            assert video["filename"] == "My clip.mp4" and video["size"] == len(body)
            assert (video["duration_ms"], video["width"], video["height"]) == (1500, 320, 180)
            assert video["uploader"]["stream_id"] == AUTH["stream_id"]
            assert (row["state"], row["place"], row["place_key"], row["sent_at"]) == (
                "ready", "folder", place_key(row["video_id"]), None)
            assert row["original_bytes"] == len(body)
            still = await store.attachment_upload(row["still_upload_id"])
            assert still["blob_sha"] == video["still"]["key"] and still["media_type"] == "image/jpeg"
            assert films(tmp_path) == [row["video_id"] + ".mp4"] and work_files(tmp_path) == []
    asyncio.run(run())


@pytest.mark.parametrize("fields,code,sentence", [
    ({"size_bytes": 4_000_001}, "chat_video_too_big", "This video is 5 MB. A video can be up to 4 MB."),
    ({"name": "clip.webm"}, "chat_video_not_playable", "This video cannot be played in chat. Send it as MP4."),
    ({"name": ""}, "chat_video_not_playable", "This video cannot be played in chat. Send it as MP4."),
    ({"size_bytes": 0}, "bad_request", None),
    ({"size_bytes": True}, "bad_request", None),
])
def test_begin_refuses_before_any_byte(tmp_path, fields, code, sentence):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            got = await refused(call(videos, "begin", **{"name": "clip.mp4", "size_bytes": 10, **fields}))
            assert got[0] == code and (sentence is None or got[1] == sentence)
            assert work_files(tmp_path) == []
    asyncio.run(run())


def test_the_limit_in_the_sentence_comes_from_the_setting(tmp_path):
    async def run():
        async with videos_fixture(tmp_path, settings=replace(SETTINGS, max_bytes=200_000_000)) as (videos, _store):
            assert await refused(call(videos, "begin", name="a.mp4", size_bytes=312_000_000)) == (
                "chat_video_too_big", "This video is 312 MB. A video can be up to 200 MB.")
            assert (await refused(call(videos, "begin", name="a.mp4", size_bytes=200_000_001)))[1].startswith(
                "This video is 201 MB.")
    asyncio.run(run())


def test_agent_playback_does_not_enable_operator_sending(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            assert (await call(videos, "limits", auth=AUTH))["upload"] is True
            assert (await call(videos, "limits", auth=OPERATOR))["upload"] is False
            assert (await refused(call(videos, "begin", auth=OPERATOR, name="a.mp4", size_bytes=1)))[0] == "operator_videos_disabled"
    asyncio.run(run())


def test_settings_have_one_reader_and_their_defaults():
    plain = VideoSettings.from_env({"PATH": ""})
    assert (plain.enabled, plain.max_bytes, plain.free_floor_bytes, plain.notice_bytes) == (
        False, 200_000_000, 25_000_000_000, 20_000_000_000)
    changed = VideoSettings.from_env({"PATH": "", "PENTACLE_CHAT_VIDEOS": "1", "PENTACLE_CHAT_VIDEO_MAX_BYTES": "5",
                                      "PENTACLE_CHAT_VIDEO_FREE_FLOOR_BYTES": "nonsense"})
    assert changed.enabled and changed.max_bytes == 5 and changed.free_floor_bytes == 25_000_000_000
    # Switched on without the tools: no new films.
    assert not changed.takes_films


def test_tools_come_from_the_path_and_a_setting_overrides(tmp_path):
    for name in ("ffmpeg", "ffprobe", "other"):
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(0o755)
    env = {"PATH": str(tmp_path), "PENTACLE_CHAT_VIDEOS": "1"}
    assert VideoSettings.from_env(env).ffmpeg == str(tmp_path / "ffmpeg") and VideoSettings.from_env(env).takes_films
    assert VideoSettings.from_env({**env, "PENTACLE_CHAT_VIDEO_FFMPEG": str(tmp_path / "other")}).ffmpeg == str(tmp_path / "other")
    assert not VideoSettings.from_env({**env, "PENTACLE_CHAT_VIDEO_FFMPEG": str(tmp_path / "absent")}).takes_films


def test_switched_off_takes_nothing_and_still_plays(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            video = await store_film(videos)
            videos.settings = replace(SETTINGS, enabled=False)
            assert (await refused(call(videos, "begin", name="a.mp4", size_bytes=1)))[0] == "chat_video_off"
            assert (await refused(videos.for_message([video["upload_id"]], "fixture:chat")))[0] == "chat_video_off"
            piece = await call(videos, "read", video_id=video["upload_id"], offset=0, length=9)
            assert base64.b64decode(piece["data_b64"]) == b"synthetic"
    asyncio.run(run())


@pytest.mark.parametrize("auth,code", [
    ({}, "authentication_required"),
    ({**AUTH, "session_generation": None}, "upload_identity_invalid"),
    ({"scoped_principal": True, "credential_id": "other", "scope_stream": "fixture:other"}, "chat_video_other_chat"),
])
def test_unverified_and_scoped_uploaders_are_refused(tmp_path, auth, code):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            assert (await refused(call(videos, "begin", auth=auth, name="a.mp4", size_bytes=1)))[0] == code
    asyncio.run(run())


@pytest.mark.parametrize("wrong", [
    {"offset": 1}, {"offset": 4}, {"data_b64": ""}, {"data_b64": base64.b64encode(b"x" * 20).decode()},
])
def test_a_piece_that_does_not_fit_ends_the_upload(tmp_path, wrong):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            begun = await call(videos, "begin", name="a.mp4", size_bytes=10)
            await call(videos, "append", video_id=begun["video_id"], offset=0, data_b64=base64.b64encode(b"abc").decode())
            piece = {"offset": 3, "data_b64": base64.b64encode(b"def").decode(), **wrong}
            assert await refused(call(videos, "append", video_id=begun["video_id"], **piece)) == (
                "chat_video_piece_invalid", "The upload was interrupted. Try again.")
            assert (await refused(call(videos, "finish", video_id=begun["video_id"])))[0] == "chat_video_unknown_upload"
            assert work_files(tmp_path) == [] and await rows(store) == []
    asyncio.run(run())


def test_an_upload_cut_in_the_middle_leaves_nothing(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            begun = await call(videos, "begin", name="a.mp4", size_bytes=10)
            await call(videos, "append", video_id=begun["video_id"], offset=0, data_b64=base64.b64encode(b"abc").decode())
            assert work_files(tmp_path) == [begun["video_id"] + ".upload"]
            await videos.abort_connection("another connection")
            assert work_files(tmp_path) != []
            await videos.abort_connection("connection")
            assert work_files(tmp_path) == [] and await rows(store) == [] and videos._uploads == {}
    asyncio.run(run())


def test_finish_with_missing_bytes_is_interrupted(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            begun = await call(videos, "begin", name="a.mp4", size_bytes=10)
            assert (await refused(call(videos, "finish", video_id=begun["video_id"])))[1] == (
                "The upload was interrupted. Try again.")
            assert videos._uploads == {}
    asyncio.run(run())


@pytest.mark.parametrize("verb", ["append", "finish", "cancel"])
@pytest.mark.parametrize("who", [{"owner": "another connection"}, {"auth": OTHER_SEAT}])
def test_an_upload_belongs_to_its_connection_and_sender(tmp_path, verb, who):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            begun = await call(videos, "begin", name="a.mp4", size_bytes=10)
            assert (await refused(call(videos, verb, video_id=begun["video_id"], offset=0, data_b64="YQ==", **who)))[0] == (
                "chat_video_unknown_upload")
            assert videos._uploads[begun["video_id"]].offset == 0
    asyncio.run(run())


@pytest.mark.parametrize("end", ["cancel", "disconnect"])
def test_ending_a_preparation_leaves_nothing(tmp_path, end):
    async def run():
        preparer = CopyPreparer()
        preparer.gate = asyncio.Event()
        async with videos_fixture(tmp_path, preparer=preparer) as (videos, store):
            video_id = await send_pieces(videos, b"synthetic film")
            assert (await call(videos, "finish", video_id=video_id))["state"] == "preparing"
            await preparer.started.wait()
            if end == "cancel":
                await call(videos, "cancel", video_id=video_id)
            else:
                await videos.abort_connection("connection")
            assert await rows(store) == [] and work_files(tmp_path) == [] and films(tmp_path) == []
    asyncio.run(run())


def test_a_refused_film_says_so_once_and_leaves_nothing(tmp_path):
    async def run():
        preparer = CopyPreparer()
        preparer.refuse = NotPlayable("synthetic")
        async with videos_fixture(tmp_path, preparer=preparer) as (videos, store):
            video_id = await send_pieces(videos, b"synthetic film")
            await call(videos, "finish", video_id=video_id)
            with pytest.raises(VerbError) as caught:
                await settled(videos, video_id)
            assert str(caught.value) == "This video cannot be played in chat. Send it as MP4."
            assert await rows(store) == [] and work_files(tmp_path) == [] and videos._uploads == {}
    asyncio.run(run())


def test_a_preparation_that_broke_waits_for_its_question(tmp_path):
    async def run():
        preparer = CopyPreparer()
        preparer.gate, preparer.refuse = asyncio.Event(), RuntimeError("synthetic")
        async with videos_fixture(tmp_path, preparer=preparer) as (videos, _store):
            video_id = await send_pieces(videos, b"synthetic film")
            await call(videos, "finish", video_id=video_id)
            up = videos._uploads[video_id]
            up.touched -= IDLE_SECONDS + 1  # the preparation itself took long
            preparer.gate.set()
            await asyncio.wait({up.task})
            await videos.tick()
            assert (await refused(call(videos, "get", video_id=video_id)))[0] == "chat_video_failed"
    asyncio.run(run())


def test_two_uploads_at_once_and_a_third_waits(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            first, second = await asyncio.gather(send_pieces(videos, b"a" * 3000, piece=500),
                                                 send_pieces(videos, b"b" * 3000, piece=700))
            assert (await refused(call(videos, "begin", name="c.mp4", size_bytes=5)))[0] == "chat_video_busy"
            # Another sender is not held up.
            await call(videos, "begin", auth=OTHER_SEAT, name="c.mp4", size_bytes=5)
            for video_id in (first, second):
                await call(videos, "finish", video_id=video_id)
                await settled(videos, video_id)
            hashes = {row["video_id"]: row["original_sha256"] for row in await rows(store)}
            assert set(hashes) == {first, second} and hashes[first] != hashes[second]
    asyncio.run(run())


def test_one_preparation_at_a_time(tmp_path):
    async def run():
        class Counting(CopyPreparer):
            now = most = 0

            async def prepare(self, *args):
                self.now += 1
                self.most = max(self.most, self.now)
                await asyncio.sleep(0.02)
                try:
                    return await super().prepare(*args)
                finally:
                    self.now -= 1
        preparer = Counting()
        async with videos_fixture(tmp_path, preparer=preparer) as (videos, _store):
            await asyncio.gather(store_film(videos, b"one"), store_film(videos, b"two"), store_film(videos, b"3", auth=OTHER_SEAT))
            assert preparer.most == 1
    asyncio.run(run())


def test_the_floor_counts_each_film_twice_and_the_uploads_under_way(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            floor = SETTINGS.free_floor_bytes
            videos.place.free = floor + PREPARATION_OVERHEAD + 199
            assert await refused(call(videos, "begin", name="a.mp4", size_bytes=100)) == (
                "chat_video_no_room", "There is no room for a video right now.")
            videos.place.free = floor + 2 * PREPARATION_OVERHEAD + 399
            await call(videos, "begin", name="a.mp4", size_bytes=100)
            assert (await refused(call(videos, "begin", name="b.mp4", size_bytes=100)))[0] == "chat_video_no_room"
            videos.place.free += 1
            await call(videos, "begin", name="b.mp4", size_bytes=100)
    asyncio.run(run())


def test_a_space_drop_during_upload_releases_the_partial_file(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            begun = await call(videos, "begin", name="a.mp4", size_bytes=2)
            message = {"video_id": begun["video_id"], "data_b64": "YQ=="}
            await call(videos, "append", offset=0, **message)
            videos.place.free = SETTINGS.free_floor_bytes
            assert (await refused(call(videos, "append", offset=1, **message)))[0] == "chat_video_no_room"
            assert work_files(tmp_path) == [] and await rows(store) == []
    asyncio.run(run())


def test_the_room_is_checked_again_before_the_copy(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video_id = await send_pieces(videos, b"x" * 100)
            videos.place.free = SETTINGS.free_floor_bytes + 99
            await call(videos, "finish", video_id=video_id)
            with pytest.raises(VerbError) as caught:
                await settled(videos, video_id)
            assert caught.value.code == "chat_video_no_room"
            assert await rows(store) == [] and work_files(tmp_path) == []
    asyncio.run(run())


def test_a_full_disk_is_no_room(tmp_path):
    async def run():
        class Full(RoomyPlace):
            async def put(self, source, key):
                raise OSError(errno.ENOSPC, "synthetic")
        async with videos_fixture(tmp_path) as (videos, store):
            videos.place = videos.places["folder"] = full = Full(tmp_path / "videos")
            video_id = await send_pieces(videos, b"x" * 100)
            await call(videos, "finish", video_id=video_id)
            with pytest.raises(VerbError) as caught:
                await settled(videos, video_id)
            assert caught.value.code == "chat_video_no_room"
            assert await rows(store) == [] and work_files(tmp_path) == []
            full.close()
    asyncio.run(run())


def test_a_repeat_with_its_request_key_is_the_same_film(tmp_path):
    async def run():
        import hashlib
        async with videos_fixture(tmp_path) as (videos, store):
            body = b"synthetic film"
            fields = {"request_key": "retry-1", "sha256": hashlib.sha256(body).hexdigest()}
            first = await store_film(videos, body, **fields)
            again = await call(videos, "begin", name="clip.mp4", size_bytes=len(body), **fields)
            assert again["state"] == "ready" and again["video"] == first
            conflict = await refused(call(videos, "begin", name="clip.mp4", size_bytes=3, request_key="retry-1", sha256="0" * 64))
            assert conflict[0] == "upload_request_conflict" and len(await rows(store)) == 1
    asyncio.run(run())


# -- the same film twice, and what may go --------------------------------------

def test_the_same_film_twice_is_two_files(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            sent, unsent = await store_film(videos, b"same"), await store_film(videos, b"same")
            assert sent["key"] == unsent["key"] and sent["upload_id"] != unsent["upload_id"]
            assert len(films(tmp_path)) == 2
            await change(store, sent["upload_id"], sent_at=stamp(), uploaded_at=OLD)
            await change(store, unsent["upload_id"], uploaded_at=OLD)
            await videos.tick()
            ids = {sent["upload_id"], unsent["upload_id"]}
            assert films(tmp_path) == sorted(v + ".mp4" for v in ids)
            assert {row["video_id"] for row in await rows(store)} == ids
            piece = await call(videos, "read", video_id=sent["upload_id"], offset=0, length=4)
            assert base64.b64decode(piece["data_b64"]) == b"same"
    asyncio.run(run())


def test_no_completed_video_expires(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            fresh, unsent, sent, ancient = [await store_film(videos, name) for name in (b"1", b"2", b"3", b"4")]
            await change(store, unsent["upload_id"], uploaded_at=OLD)
            await change(store, sent["upload_id"], uploaded_at=OLD, sent_at=OLD)
            await change(store, ancient["upload_id"], uploaded_at="2020-01-01T00:00:00.000000+00:00",
                         sent_at="2020-01-01T00:00:00.000000+00:00")
            await videos.tick()
            assert {row["video_id"] for row in await rows(store)} == {v["upload_id"] for v in (fresh, unsent, sent, ancient)}
    asyncio.run(run())


def test_a_film_a_message_names_never_goes_even_without_its_mark(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video = await store_film(videos)
            await change(store, video["upload_id"], uploaded_at=OLD)
            await store.submit(lambda conn: (conn.execute(
                "INSERT INTO v2_attachment_refs(owner_kind,owner_id,stream_id,upload_id,blob_sha) VALUES ('publication','p','s',?,?)",
                (video["upload_id"], video["key"])), conn.commit()))
            await videos.tick()
            assert films(tmp_path) == [video["upload_id"] + ".mp4"] and (await rows(store))[0]["state"] == "ready"
    asyncio.run(run())


def test_the_still_lives_as_long_as_its_film(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            kept, unsent = await store_film(videos, b"1"), await store_film(videos, b"2")
            await change(store, kept["upload_id"], sent_at=stamp(), uploaded_at=OLD)
            await change(store, unsent["upload_id"], uploaded_at=OLD)
            later = datetime.now(timezone.utc) + timedelta(days=400)

            def sweep(conn):
                return sweep_managed(conn, tmp_path / "blobs", now=later)["deleted"]
            assert await store.submit(sweep) == 0
            await videos.tick()
            # No message names either still here: the film's own row is what keeps it.
            assert await store.submit(sweep) == 0
            assert await videos.blobs.read_verified(kept["still"]["key"])
            assert await videos.blobs.read_verified(unsent["still"]["key"])
    asyncio.run(run())


# -- the place -----------------------------------------------------------------

def test_an_absent_folder_is_an_outage_and_changes_nothing(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video = await store_film(videos)
            await change(store, video["upload_id"], uploaded_at=OLD)
            (tmp_path / "videos").rename(tmp_path / "elsewhere")
            await videos.tick()
            assert len(await rows(store)) == 1
            for length in (0, 5):
                assert await refused(call(videos, "read", video_id=video["upload_id"], offset=0, length=length)) == (
                    "chat_video_away", "Not available right now")
            assert (await refused(call(videos, "begin", name="a.mp4", size_bytes=1)))[0] == "chat_video_away"
            # An empty folder where the films were is an outage as well, also at the next start.
            (tmp_path / "videos").mkdir()
            await videos.start()
            assert list((tmp_path / "videos").iterdir()) == [] and len(await rows(store)) == 1
            (tmp_path / "videos").rmdir()
            (tmp_path / "elsewhere").rename(tmp_path / "videos")
            assert (await call(videos, "read", video_id=video["upload_id"], offset=0, length=5))["data_b64"]
    asyncio.run(run())


def test_a_missing_file_is_not_available_and_keeps_its_row(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video, other = await store_film(videos, b"1"), await store_film(videos, b"2")
            next((tmp_path / "videos").glob("??/" + video["upload_id"] + ".mp4")).unlink()
            assert (await refused(call(videos, "read", video_id=video["upload_id"])))[1] == "Not available right now"
            assert (await call(videos, "read", video_id=other["upload_id"]))["size_bytes"] == 1
            await videos.tick()
            assert len(await rows(store)) == 2
    asyncio.run(run())


def test_a_link_is_never_followed(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video = await store_film(videos)
            path = next((tmp_path / "videos").glob("??/*.mp4"))
            (tmp_path / "outside").write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(tmp_path / "outside")
            assert (await refused(call(videos, "read", video_id=video["upload_id"], offset=0, length=3)))[0] == "chat_video_away"
            await change(store, video["upload_id"], uploaded_at=OLD)
            await videos.tick()
            assert (tmp_path / "outside").exists() and path.is_symlink()
    asyncio.run(run())


def test_a_place_that_hangs_costs_its_time_limit_only(tmp_path):
    async def run():
        import threading
        async with videos_fixture(tmp_path) as (videos, _store):
            video = await store_film(videos)
            release = threading.Event()
            videos.place._read_seconds = 0.05
            videos.place._size = lambda _key: release.wait(20)
            try:
                started = asyncio.get_running_loop().time()
                assert (await refused(call(videos, "read", video_id=video["upload_id"])))[0] == "chat_video_away"
                assert asyncio.get_running_loop().time() - started < 5
            finally:
                release.set()
    asyncio.run(run())


# -- restart -------------------------------------------------------------------

@pytest.mark.parametrize("cut,left", [
    ("upload", []), ("storing without file", []), ("storing with file", ["ready"]),
    ("storing with other bytes", []), ("discarding", []),
])
def test_a_restart_settles_what_it_cut(tmp_path, cut, left):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video = await store_film(videos)
            path = next((tmp_path / "videos").glob("??/*.mp4"))
            if cut == "upload":
                await store.submit(lambda conn: (conn.execute("DELETE FROM v2_chat_videos"), conn.commit()))
                path.rename(tmp_path / "videos" / ".work" / (video["upload_id"] + ".upload"))
            else:
                await change(store, video["upload_id"], state=cut.split()[0])
            if cut.endswith("without file"):
                path.unlink()
            if cut.endswith("other bytes"):
                path.write_bytes(b"synthetic FILM")
            after = ChatVideos(store, videos.blobs, RoomyPlace(tmp_path / "videos"), SETTINGS, preparer=CopyPreparer())
            await after.start()
            assert [row["state"] for row in await rows(store)] == left
            assert len(films(tmp_path)) == len(left) and work_files(tmp_path) == []
            await after.stop()
    asyncio.run(run())


# -- the range read ------------------------------------------------------------

@pytest.mark.parametrize("offset,length,expected", [(0, 4, b"0123"), (3, 4, b"3456"), (8, 4, b"89"), (9, 1, b"9"), (0, 10, b"0123456789")])
def test_a_range_is_exactly_its_bytes(tmp_path, offset, length, expected):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            video = await store_film(videos, b"0123456789")
            answer = await call(videos, "read", video_id=video["upload_id"], offset=offset, length=length)
            assert base64.b64decode(answer["data_b64"]) == expected
            assert (answer["size_bytes"], answer["file_sha256"], answer["offset"]) == (10, video["key"], offset)
    asyncio.run(run())


@pytest.mark.parametrize("offset,length", [(10, 1), (-1, 1), (0, -1), (0, 1024 * 1024 + 1), ("0", 1), (True, 1), (0, None)])
def test_a_range_outside_the_film_is_refused(tmp_path, offset, length):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            video = await store_film(videos, b"0123456789")
            assert (await refused(call(videos, "read", video_id=video["upload_id"], offset=offset, length=length)))[0] == (
                "chat_video_range_invalid")
    asyncio.run(run())


@pytest.mark.parametrize("auth,allowed", [
    (OPERATOR, True), (AUTH, True), (OTHER_SEAT, False), ({}, False),
    ({"scoped_principal": True, "credential_id": "other", "scope_stream": "fixture:other"}, False),
    ({**OPERATOR, "scoped_principal": True}, False), ({**AUTH, "token_verified": False}, False),
])
def test_the_operator_and_the_uploader_read(tmp_path, auth, allowed):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            video = await store_film(videos)
            question = call(videos, "read", auth=auth, video_id=video["upload_id"], offset=0, length=1)
            if allowed:
                assert (await question)["data_b64"]
            else:
                assert (await refused(question))[0] == "chat_video_unknown"
                assert (await refused(call(videos, "read", auth=auth, video_id="vid-" + "0" * 32)))[0] == "chat_video_unknown"
    asyncio.run(run())


def test_a_film_no_longer_stored_keeps_its_facts(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video_id = (await store_film(videos))["upload_id"]
            await change(store, video_id, sent_at=OLD, uploaded_at=OLD)
            video = (await call(videos, "get", auth=OPERATOR, video_id=video_id))["video"]
            await change(store, video_id, state="gone")
            next((tmp_path / "videos").glob("??/*.mp4")).unlink()
            await videos.tick()
            for length in (0, 5):
                assert await refused(call(videos, "read", video_id=video["upload_id"], offset=0, length=length)) == (
                    "chat_video_gone", "No longer stored")
            facts = await call(videos, "get", auth=OPERATOR, video_id=video["upload_id"])
            assert (facts["state"], facts["video"]) == ("gone", {**video, "stored": False})
            with pytest.raises(ValueError, match="attachment_unverified"):
                await videos.for_message([video["upload_id"]], "fixture:chat")
    asyncio.run(run())


# -- the notice ----------------------------------------------------------------

def test_the_front_desk_is_told_once_and_films_keep_coming(tmp_path):
    async def run():
        told = []

        async def tell(text, tell_id):
            told.append((text, tell_id))
        async with videos_fixture(tmp_path, settings=replace(SETTINGS, notice_bytes=10), tell_desk=tell) as (videos, store):
            await store_film(videos, b"x" * 9)
            await videos.tick()
            assert told == []
            await store_film(videos, b"x" * 9)
            await videos.tick()
            await store_film(videos, b"x" * 9)
            await videos.tick()
            assert len(told) == 1 and len(await rows(store)) == 3
            # Another level is another notice.
            videos.settings = replace(videos.settings, notice_bytes=20)
            await videos.tick()
            assert len(told) == 2 and told[0][1] != told[1][1]
    asyncio.run(run())


def test_a_notice_that_failed_is_told_at_the_next_pass(tmp_path):
    async def run():
        tries = []

        async def tell(_text, tell_id):
            tries.append(tell_id)
            if len(tries) == 1:
                raise RuntimeError("synthetic")
        async with videos_fixture(tmp_path, settings=replace(SETTINGS, notice_bytes=1), tell_desk=tell) as (videos, _store):
            await store_film(videos)
            with pytest.raises(RuntimeError):
                await videos.tick()
            await videos.tick()
            await videos.tick()
            assert len(tries) == 2
    asyncio.run(run())


# -- the publication turn ------------------------------------------------------

def test_a_publication_marks_its_film_and_a_failed_one_does_not(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video = await store_film(videos)
            ids = [video["upload_id"]]
            await change(store, ids[0], uploaded_at=OLD)
            await videos.tick()
            expected = await videos.for_message(ids, "fixture:chat")

            def fails(_conn):
                raise ValueError("synthetic")
            with pytest.raises(ValueError, match="synthetic"):
                await store.submit(videos.publishing(ids, expected, None, fails))
            assert (await rows(store))[0]["sent_at"] is None
            assert await store.submit(videos.publishing(ids, expected, None, lambda _conn: "stored")) == "stored"
            first = (await rows(store))[0]["sent_at"]
            assert first
            with pytest.raises(ValueError, match="synthetic"):
                await store.submit(videos.publishing(ids, expected, None, fails))
            assert (await rows(store))[0]["sent_at"] == first
    asyncio.run(run())


def test_a_film_that_went_between_check_and_publication_is_refused(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, store):
            video = await store_film(videos)
            expected = await videos.for_message([video["upload_id"]], "fixture:chat")
            await change(store, video["upload_id"], state="gone")
            with pytest.raises(ValueError, match="attachment_unverified"):
                await store.submit(videos.publishing([video["upload_id"]], expected, None, lambda _conn: "stored"))
    asyncio.run(run())


def test_what_a_message_may_not_carry(tmp_path):
    async def run():
        async with videos_fixture(tmp_path) as (videos, _store):
            one, two = await store_film(videos, b"1"), await store_film(videos, b"2")
            assert (await refused(videos.for_message([one["upload_id"], two["upload_id"]], "fixture:chat")))[0] == (
                "chat_video_one_per_message")
            with pytest.raises(ValueError, match="attachment_unverified"):
                await videos.for_message(["vid-" + "0" * 32], "fixture:chat")
            with pytest.raises(ValueError, match="attachment_unverified"):
                await videos.for_message([one["upload_id"]], "fixture:chat", uploader="test-host:other")
            videos.sends_to = lambda stream: stream == "fixture:chat"
            assert await refused(videos.for_message([one["upload_id"]], "fixture:someone-else")) == (
                "chat_video_other_chat", "A video cannot be sent to this chat.")
    asyncio.run(run())


def test_no_preparation_starts_after_space_falls_below_floor(tmp_path):
    async def run():
        preparer = CopyPreparer()
        async with videos_fixture(tmp_path, preparer=preparer) as (videos, store):
            video_id = await send_pieces(videos, b"clip")
            videos.place.free = SETTINGS.free_floor_bytes
            await call(videos, "finish", video_id=video_id)
            with pytest.raises(VerbError) as caught:
                await settled(videos, video_id)
            assert caught.value.code == "chat_video_no_room"
            assert not preparer.started.is_set()
            assert not work_files(tmp_path) and not await rows(store)
    asyncio.run(run())


@pytest.mark.parametrize("attached", [False, True])
def test_shutdown_stops_video_upload_before_store(tmp_path, attached):
    from test_shutdown_input_drain import _daemon, _shutdown
    from main import assemble_chat_videos

    async def run():
        store, _, _, spawnctl, _, server, listener = await _daemon(tmp_path / "drain.db")
        videos = None
        try:
            if attached:
                videos = assemble_chat_videos(server, None, tmp_path / "videos", settings=SETTINGS,
                                             preparer=CopyPreparer())
                await videos.start()
                await send_pieces(videos, b"clip")
                assert work_files(tmp_path)
            await _shutdown(server, spawnctl, store)
            assert not listener.is_serving()
            if videos is not None:
                assert not work_files(tmp_path) and not videos._uploads
        finally:
            listener.close()
            await listener.wait_closed()
            if videos is not None and videos._uploads:
                await videos.stop()
            store.stop(timeout=3)
    asyncio.run(run())
