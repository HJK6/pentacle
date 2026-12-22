"""The destination owns its keys. The inherited reminder keeps its immutable ID."""

import asyncio

import pytest
from test_lifecycle_continuity import HOST, SOURCE, environment


@pytest.mark.parametrize("incoming", ["register", "cancel"])
@pytest.mark.parametrize("existing", ["register", "cancel"])
def test_shared_replay_namespace(incoming, existing):
    async def run():
        async with environment() as (store, _, _, _, _, opened):
            source = await store.fetch_session(HOST, "source")
            target = await opened("next")
            old = SOURCE, source["session_generation"]
            new = HOST + ":next", target["session_generation"]
            payload = {"due_at": 200, "note": "same", "urgent": False}

            async def register(pair, operation):
                key = "overlap" if operation == "register" else pair[0]
                row = await store.register_watch_wake("wake", *pair, dict(payload, request_id=key), now=100)
                if operation == "cancel":
                    await store.cancel_watch_wake("wake", *pair, row["id"], request_id="overlap")
                return row["id"]

            inherited = await register(old, incoming)
            retained = await register(new, existing)
            assert inherited != retained

            async def snapshot():
                return [await store.list_watch_wake("wake", *pair) for pair in (old, new)]

            before = await snapshot()
            with pytest.raises(ValueError, match="watch_request_conflict"):
                await store.prepare_handoff_watches(*old, *new)
            with pytest.raises(ValueError, match="watch_request_conflict"):
                await store.transfer_watch_custody(*old, *new)
            assert await snapshot() == before

            def lost_fence(conn, mapping):
                raise RuntimeError("lost revision")

            with pytest.raises(RuntimeError, match="lost revision"):
                await store.prepare_handoff_watches(*old, *new, record=lost_fence)
            assert await snapshot() == before
            (change,) = await store.prepare_handoff_watches(*old, *new, record=lambda conn, changes: changes)
            replacement = change["request_id"]
            assert replacement not in {"overlap", old[0], new[0]}
            assert change == {
                "request_id": replacement,
                "old_request_id": "overlap",
                "operation": incoming,
                "id": inherited,
            }
            assert await store.transfer_watch_custody(*old, *new) == 1
            rows = {r["id"]: r for r in await store.list_watch_wake("wake", *new)}
            assert rows[retained] == before[1][0]
            if incoming == "cancel":
                assert rows[inherited]["cancellation_request_ids"] == [replacement]
                await store.cancel_watch_wake("wake", *new, inherited, request_id=replacement)
            else:
                assert rows[inherited]["request_id"] == replacement
                replay = await store.register_watch_wake(
                    "wake", *new, dict(payload, request_id=replacement), now=110
                )
                assert replay["id"] == inherited
            assert await store.evaluate_watch_wake({}, now=200) == (incoming == "register") + (
                existing == "register"
            )
            assert await store.evaluate_watch_wake({}, now=201) == 0

    asyncio.run(run())


@pytest.mark.parametrize("path", ["self", "parent", "scheduled"])
@pytest.mark.parametrize("side", ["source", "next"])
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("arrives_first", [False, True])
@pytest.mark.parametrize("kind", ["watch", "wake"])
def test_handoff_serializes_mutation(monkeypatch, path, side, cancel, arrives_first, kind):
    """Reach the actual owner lifecycle lock in both orders. A client timeout
    during a blocked request must never be interpreted as a cancellation."""
    import hashlib

    from store import STREAM_TOKEN_HASH_VERSION
    from test_handoff_recovery import request
    from watch_wake import WatchWake

    async def run():
        async with environment() as (store, sessions, ctl, _, _, opened):
            msg = await request(store, sessions, opened, path)
            api = WatchWake(store, sessions, clock=lambda: 100)
            sid = HOST + ":" + side
            token = "fixture-" + side
            request_started, reached = asyncio.Event(), asyncio.Event()
            register, cancel_wake = store.register_watch_wake, store.cancel_watch_wake
            wait_lock = sessions._lifecycle_lock
            handoff_call, custody = ctl._finish_handoff, store.handoff_custody_move
            mutation = None
            original = None

            async def prepare(msg, target):
                nonlocal mutation, original
                generation = (await store.fetch_session(HOST, side))["session_generation"]
                await store.grant_stream_token(
                    HOST, side, hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION
                )
                payload = {
                    "type": "wake.register",
                    "request_id": "register",
                    "in": "1h",
                    "stream_token": token,
                    "_auth_context": {
                        "token_verified": True,
                        "stream_id": sid,
                        "session_generation": generation,
                    },
                }
                if kind == "watch":
                    child = await opened("watched", parent_stream_id=sid, no_watch=True)
                    payload.pop("in")
                    payload.update(type="watch.register", on="end", child_stream_id=child["stream_id"])
                if cancel:
                    original = (await api.handle(payload))[kind]["id"]
                    payload.update(type=kind + ".cancel", request_id="cancel", id=original)

                def observed_lock(host, name):
                    lock = wait_lock(host, name)
                    if name == side and lock.locked():
                        reached.set()
                    return lock

                async def wait_before_commit(*args, **kwargs):
                    request_started.set()
                    await asyncio.wait_for(reached.wait(), 3)
                    return await (cancel_wake if cancel else register)(*args, **kwargs)

                async def after_move(*args, **kwargs):
                    nonlocal mutation
                    if not arrives_first:
                        mutation = asyncio.create_task(api.handle(payload))
                        await asyncio.wait_for(reached.wait(), 3)
                        with pytest.raises(TimeoutError):
                            await asyncio.wait_for(asyncio.shield(mutation), 0)
                    return await custody(*args, **kwargs)

                monkeypatch.setattr(sessions, "_lifecycle_lock", observed_lock)
                monkeypatch.setattr(store, "handoff_custody_move", after_move)
                if arrives_first:
                    monkeypatch.setattr(
                        store, "cancel_watch_wake" if cancel else "register_watch_wake", wait_before_commit
                    )
                    mutation = asyncio.create_task(api.handle(payload))
                    await asyncio.wait_for(request_started.wait(), 3)
                return await handoff_call(msg, target)

            monkeypatch.setattr(ctl, "_finish_handoff", prepare)
            result = (await asyncio.wait_for(ctl.spawn(msg, HOST), 8))["handoff"]
            assert result["state"] == "complete", result
            response = await asyncio.wait_for(mutation, 3)
            rows = await store.list_watch_wake(kind, HOST + ":next", result["successor_generation"])
            refused = side == "source" and not arrives_first
            if refused:
                assert response["error_code"] == "stale_generation"
                assert len(rows) == int(cancel)
            else:
                assert response["ok"], response
                assert len(rows) == 1
                assert rows[0]["id"] == (original if cancel else response[kind]["id"])
            if rows:
                assert rows[0]["request_id"] == "register"
                assert rows[0].get("cancellation_request_ids", []) == (
                    ["cancel"] if cancel and not refused else []
                )
                assert rows[0]["state"] == ("cancelled" if cancel and not refused else "active")
            if kind == "watch":
                await sessions.close(HOST, "watched")
                await store.evaluate_watch_wake({}, now=3701)
                items = await store.list_watch_wake(kind, HOST + ":next", result["successor_generation"])
                assert all(row["state"] != "active" for row in items)
                return
            due = int(bool(rows) and (not cancel or refused))
            assert await store.evaluate_watch_wake({}, now=3701) == due
            assert await store.evaluate_watch_wake({}, now=3702) == 0

    asyncio.run(run())
