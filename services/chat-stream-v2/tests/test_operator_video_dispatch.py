"""Wire admission at the daemon dispatcher, including a credential revoked during upload."""
import asyncio
import base64
import json
from types import SimpleNamespace

from _shared import operator_auth
from chat_video_fixture import videos_fixture
from chat_video_settings import VideoSettings
from test_scoped_credential import _scoped_server


def test_registered_dispatch_and_revocation(tmp_path):
    async def run():
        settings = VideoSettings.from_env({"PENTACLE_CHAT_VIDEOS": "1", "PENTACLE_OPERATOR_VIDEOS": "1",
                                            "PENTACLE_OPERATOR_VIDEO_RECEIVERS": "test-host"})
        async with videos_fixture(tmp_path, settings=settings) as (videos, store):
            client = "pentacle-mobile"
            record = {"client_kind": client}
            registry = SimpleNamespace(load=lambda: SimpleNamespace(credentials={"fixture": record}))
            server, peer = _scoped_server(store, registry, "fixture")
            server._register_client(peer, broadcast=False)
            server._client_identities[peer] = client
            server._connection_trust[peer] = operator_auth.ConnectionTrust(
                transport="v2", credential_id="fixture", client_kind=client, operator_trusted=True)
            server.chat_videos = store.chat_videos = videos
            server.handlers.update(videos.wire_handlers())
            if hasattr(videos, "operator"):
                videos.operator.server = server

            async def ask(action, **fields):
                wire = json.dumps(dict(type="chat_video." + action, request_id="dispatch-" + action, **fields))
                reply, = await server._dispatch(wire, websocket=peer)
                return reply

            limits = await ask("limits")
            assert limits["type"] == "chat_video.limits.ok", limits
            assert limits["upload"] is True, "registered mobile operator denied upload"
            begun = await ask("begin", name="example.mov", size_bytes=4)
            assert begun["state"] == "receiving"
            film = begun["video_id"]
            frame = dict(video_id=film, offset=0, data_b64=base64.b64encode(b"film").decode())
            assert (await ask("append", **frame))["next_offset"] == 4
            record["revoked_at"] = "2026-01-01T00:00:00Z"
            refused = await ask("finish", video_id=film, credential_id="another",
                                _auth_context={"operator_authenticated": True, "credential_id": "another"})
            assert refused["error_code"] == "operator_video_sender_unverified", refused
            assert (await ask("limits"))["upload"] is False
            assert await videos.row(film) is None
            assert not videos._uploads and not list(videos.place.scratch.iterdir())

    asyncio.run(run())


def test_receiver_refused_before_paste(tmp_path, virtual_submission_clock):
    from dataclasses import replace
    import pytest
    from sessions import VerbError
    from test_operator_videos import installed, MOBILE, SEAT_B, _run

    async def journey(h):
        async with installed(h, tmp_path) as (videos, video):
            videos.settings = replace(videos.settings, receivers=frozenset({"another-host"}))
            with pytest.raises(VerbError) as caught:
                await h.server._on_send(dict(stream_id=SEAT_B, text="caption", attachments=[video],
                    expected_session_generation=h.gen[SEAT_B], request_id="send-video-no-receiver",
                    optimistic_id="video-no-receiver", _auth_context=dict(MOBILE, video_socket="connection")))
            assert caught.value.code == "operator_video_receiver_unavailable"
            assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey)


def test_thread_picture_grant_is_new_and_assignment_bound(tmp_path, monkeypatch, virtual_submission_clock):
    from test_operator_videos import activated_pull, installed, registered_append, SEAT_B, _run
    from test_thread_record import prepare, opened, enable, rpc
    from test_send_semantics import SHA, PNG
    import pytest
    from sessions import VerbError
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        async with installed(h, tmp_path) as (videos, _):
            path = videos.blobs._path_for(SHA)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(PNG)
            async def picture(key):
                return await registered_append(h, request_id=key, thread_id=identity, input="picture",
                                               attachments=[dict(key=SHA, mime="image/png", bytes=len(PNG))])
            assert (await picture("earlier"))["state"] == "saved"
            await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
            assert (await picture("earlier"))["state"] == "saved"
            assert (await picture("later"))["state"] == "saved"
            def read(conn):
                row, = conn.execute("SELECT * FROM v2_operator_media WHERE kind='thread'").fetchall()
                assert row["logical"] == "later"
                return videos.operator.authorize(conn, row["locator"], SEAT_B, h.gen[SEAT_B], active=False)
            assert (await h.store.read_feature(read))[0]["key"] == SHA
            await activated_pull(h, videos, "thread", PNG)
            await rpc(h, "thread.lead.clear", thread_id=identity)
            with pytest.raises((ValueError, VerbError)):
                await h.store.read_feature(read)

    _run(tmp_path, journey, front_desk=True)


def test_prepared_and_source_limits_are_distinct():
    from chat_video_prepare import REMUX_GROWTH_BYTES
    from chat_video_types import PREPARED_MAX_BYTES
    assert VideoSettings.max_bytes == 200_000_000
    assert PREPARED_MAX_BYTES == VideoSettings.max_bytes + REMUX_GROWTH_BYTES


def test_installed_cli_rollback_closes_listed_receiver(tmp_path, virtual_submission_clock):
    from types import SimpleNamespace
    import pytest
    from sessions import VerbError
    from test_operator_videos import installed, MOBILE, SEAT_B, _run

    async def journey(h):
        async with installed(h, tmp_path) as (videos, video):
            host = SEAT_B.partition(":")[0]
            probes = []
            proof = "a" * 40

            async def run(target, *command, timeout):
                assert target == host
                assert command == ("/bin/agent-orch", "fetch-attachments", "--release-proof")
                probes.append(target)
                return (0, proof) if proof else (2, "unknown command")

            machine = SimpleNamespace(agent_orch_bin_dir="/bin")
            h.server.spawnctl = SimpleNamespace(_launch_machine=lambda _: machine)
            h.server.hosts = SimpleNamespace(run_command=run)
            vars(videos.operator).pop("release", None)
            msg = dict(stream_id=SEAT_B, text="caption", attachments=[video],
                       expected_session_generation=h.gen[SEAT_B], request_id="send-no-cli",
                       optimistic_id="no-cli", _auth_context=dict(MOBILE, video_socket="connection"))
            assert await videos.operator.require_receiver(SEAT_B) == SEAT_B
            proof = None
            with pytest.raises(VerbError) as caught:
                await h.server._on_send(msg)
            assert caught.value.code == "operator_video_receiver_unavailable"
            assert probes == [host, host]
            assert h.inputs_at(SEAT_B) == 0
            assert not await h.store.read_feature(lambda c: c.execute("SELECT 1 FROM v2_operator_media").fetchone())

    _run(tmp_path, journey)
