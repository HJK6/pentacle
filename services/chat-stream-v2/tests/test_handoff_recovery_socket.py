"""Authenticated socket regressions with real panes and isolated durable stores.

Run with v2-pytest. The ordinary two-hop path controls for the three failure
boundaries: interrupted custody, concurrent registration and duplicate keys.
"""

import asyncio
import hashlib
import json
import time

import pytest
import question_guard_support as guards
import websockets

from tests.smoke.test_lifecycle_continuity_socket import (
    COMMAND,
    HOST,
    SOURCE,
    SPEC,
    STREAM_TOKEN_HASH_VERSION,
    _ask,
    daemon,
    spawn_payload,
)


@pytest.mark.parametrize("interrupted", [False, True], ids=["direct", "resume-second"])
def test_question_and_timed_wake_follow_two_successive_handoffs(tmp_path, monkeypatch, interrupted):
    async def run():
        async with daemon(tmp_path) as (store, _sessions, ctl, notify, rpc):
            ask = _ask("q-trip", producer=SOURCE)
            ask.pop("_auth_context")
            assert (await rpc(ask))["type"] == "prompt.ask.ok"
            initial = await notify._db.call("get_agent_question", "q-trip")
            guard = guards.wire_guard(store, notify, ctl)
            addresses = []

            async def observe_card(frame):
                card = frame.get("notification") or {}
                if card.get("notification_id") == initial["notification_id"]:
                    addresses.append(card["answer_to_stream_id"])

            monkeypatch.setattr(notify, "_broadcast", observe_card)
            # Keep the permitted start identical. An implicit new parent
            # changes the bound action and must still fail guard checks.
            action = spawn_payload(
                "permitted", top_level=True, spec_id=SPEC, question_id="q-trip", question_permit_value="yes"
            )
            pending = await rpc(action)
            assert pending["error_code"] == "question_pending", pending
            prev = "source"
            auth = {}
            now = time.time()
            wake = await store.register_watch_wake(
                "wake",
                SOURCE,
                initial["producer_session_generation"],
                {
                    "request_id": "trip",
                    "due_at": now + 3600,
                    "note": "Verify destination",
                    "urgent": False,
                },
                now=now,
            )
            for name in ["second", "third"]:
                target = HOST + ":" + name
                predecessor = HOST + ":" + prev
                payload = spawn_payload(name, handoff=True, handoff_from_stream_id=predecessor, **auth)
                if interrupted and name == "third":
                    async def fail_transfer(*args):
                        raise TimeoutError("interrupted between question and guard writes")

                    with monkeypatch.context() as patch:
                        patch.setattr(guard, "transfer_bindings", fail_transfer)
                        stopped = (await rpc(payload))["handoff"]
                    assert (stopped["stage"], stopped["recovery"]) == ("prompts", "retryable")
                    assert addresses == [HOST + ":second"]
                    owners = stopped["owners"]
                    assert owners[target]["questions"] == ["q-trip"]
                    assert owners[target]["permissions"] == owners[target]["reminders"] == []
                    assert owners[predecessor]["questions"] == []
                    assert [p["question_id"] for p in owners[predecessor]["permissions"]] == ["q-trip"]
                    assert owners[predecessor]["reminders"] == [wake["id"]]
                    reply = await rpc(payload)
                    assert reply["handoff"]["successor_generation"] == stopped["successor_generation"]
                    assert reply["handoff"]["retries"] == 1
                else:
                    reply = await rpc(payload)
                assert reply["type"] == "spawn.ok", (
                    reply.get("error_code"),
                    reply.get("error"),
                )
                assert reply["handoff"]["state"] == "complete", reply["handoff"]
                assert (await store.fetch_session(HOST, prev))["status"] == "closed"
                gen = (await store.fetch_session(HOST, name))["session_generation"]
                q = await notify._db.call("get_agent_question", "q-trip")
                assert (
                    q["state"],
                    q["producer_stream_id"],
                    q["producer_session_generation"],
                ) == ("open", target, gen)
                assert q["notification_id"] == initial["notification_id"]
                card = await notify._db.call("get_notification", q["notification_id"])
                assert card["answer_to_stream_id"] == target
                w = await store.list_watch_wake("wake", target, gen)
                assert [i["id"] for i in w if i["state"] == "active"] == [wake["id"]]
                token = "disposable-" + name
                await store.grant_stream_token(
                    HOST,
                    name,
                    hashlib.sha256(token.encode()).hexdigest(),
                    STREAM_TOKEN_HASH_VERSION,
                )
                auth = {"from_stream_id": target, "stream_token": token}
                prev = name
            assert addresses == [HOST + ":second", HOST + ":third"]
            (binding,) = await guard.bindings_for("q-trip")
            assert binding[1]["owner_epoch"] == 3
            assert binding[1]["owner_stream_id"] == target
            source_message = await guards.seed_operator_message(store, "Yes", to_stream_id=target)
            stale = await guards.relay_answer(
                notify,
                "q-trip",
                selections=["yes"],
                source=source_message,
                stream_id=SOURCE,
                generation=initial["producer_session_generation"],
            )
            assert stale["type"] == "prompt.error"
            assert (await notify._db.call("get_agent_question", "q-trip"))["state"] == "open"
            response = await rpc(
                dict(
                    type="prompt.answer",
                    request_id="last-answer",
                    source_message_id=source_message,
                    question_id="q-trip",
                    selections=["yes"],
                    **auth,
                )
            )
            assert response["type"] == "prompt.answer.ok", response.get("error_code")
            assert (await notify._db.call("get_agent_question", "q-trip"))["answer"]["selections"] == ["yes"]
            changed = {**action, **auth, "request_id": "changed-parent"}
            changed.pop("top_level")
            refused = await rpc(changed)
            assert refused["error_code"] == "question_guard_conflict"
            allowed = await rpc({**action, **auth})
            assert allowed["type"] == "spawn.ok", allowed
            duplicate = await rpc({**action, **auth, "request_id": "again"})
            assert duplicate["replayed"] and duplicate["admitted_count"] == 1
            assert duplicate["stream_id"] == allowed["stream_id"]
            await store.evaluate_watch_wake({}, now=now + 3601)
            await store.evaluate_watch_wake({}, now=now + 3602)
            dest = await store.submit(
                lambda c: [
                    row[0]
                    for row in c.execute(
                        "SELECT recipient_stream_id FROM v2_outbound_notices WHERE kind='wake' AND body LIKE '%Verify destination%'"
                    )
                ]
            )
            assert dest == [HOST + ":third"]

    asyncio.run(run())


@pytest.mark.parametrize("external", [False, True], ids=["self", "parent"])
def test_accepted_late_wake_cannot_disappear(tmp_path, external):
    async def run():
        async with daemon(tmp_path, with_reconciler=True) as (
            store,
            sessions,
            _ctl,
            _notify,
            rpc,
            port,
            _,
        ):
            name = "source"
            token = "fixture-source-token"
            if external:
                name = "child"
                token = "fixture-source-child"
                await sessions.tmux.new_session(name, COMMAND)
                await sessions.open(
                    HOST,
                    name,
                    parent_stream_id=SOURCE,
                    provider="claude",
                    effective_model="claude-opus-5-5",
                    effective_effort="high",
                )
                await store.grant_stream_token(
                    HOST,
                    name,
                    hashlib.sha256(token.encode()).hexdigest(),
                    STREAM_TOKEN_HASH_VERSION,
                )
            sid = HOST + ":" + name
            source = await store.fetch_session(HOST, name)

            async def register():
                auth = {"from_stream_id": sid, "stream_token": token}
                async with websockets.connect(f"ws://127.0.0.1:{port}") as socket:
                    assert json.loads(await socket.recv())["type"] == "welcome"
                    await socket.send(json.dumps({"type": "hello", "client": "lifecycle-smoke", **auth}))
                    frames = [json.loads(await socket.recv()) for _ in range(2)]
                    assert any(frame["type"] == "snapshot" for frame in frames)
                    await socket.send(
                        json.dumps(
                            {
                                "type": "wake.register",
                                "request_id": "late",
                                "in": "1h",
                                **auth,
                            }
                        )
                    )
                    while True:
                        reply = json.loads(await socket.recv())
                        if reply.get("request_id") == "late":
                            return reply

            # Wait for actual admission at the actor or lifecycle lock, or a
            # committed registration on a daemon missing the lifecycle fence.
            reached = asyncio.Event()
            require_actor = store.require_current_actor
            lifecycle = sessions._lifecycle_lock
            register_wake = store.register_watch_wake

            async def actor(*args, **kwargs):
                result = await require_actor(*args, **kwargs)
                if not external and args[0] == sid:
                    reached.set()
                return result

            def lock(host, seat):
                if external and seat == name:
                    reached.set()
                return lifecycle(host, seat)

            async def registered(*args, **kwargs):
                result = await register_wake(*args, **kwargs)
                reached.set()
                return result

            original = store.handoff_custody_move
            attempts = []

            async def arrive(*args, **kwargs):
                store.require_current_actor = actor
                sessions._lifecycle_lock = lock
                store.register_watch_wake = registered
                task = asyncio.create_task(register())
                attempts.append(task)
                await asyncio.wait_for(reached.wait(), 3)
                return await original(*args, **kwargs)

            store.handoff_custody_move = arrive
            reply = await rpc(spawn_payload("next", handoff=True, handoff_from_stream_id=sid))
            assert reply["type"] == "spawn.ok", reply.get("error_code")
            assert reply["handoff"]["state"] == "complete", reply["handoff"]
            assert len(attempts) == 1
            result = await asyncio.wait_for(attempts[0], 3)
            assert (await store.fetch_session(HOST, name))["status"] == "closed"
            new = await store.fetch_session(HOST, "next")
            prior = await store.submit(
                lambda db: db.execute(
                    "SELECT state FROM v2_watch_wake WHERE owner=? AND owner_generation=?",
                    (sid, source["session_generation"]),
                ).fetchall()
            )
            current = await store.list_watch_wake("wake", HOST + ":next", new["session_generation"])
            if result.get("ok"):
                assert [i["id"] for i in current if i["state"] == "active"] == [result["wake"]["id"]], (
                    "accepted reminder lost"
                )
            else:
                assert not prior and not current
                assert result["error_code"] in (
                    "stale_generation",
                    "actor_generation_changed",
                )

    asyncio.run(run())


@pytest.mark.parametrize("committed", [False, True])
def test_same_handoff_retry_after_temporary_watch_error(tmp_path, committed, monkeypatch):
    async def run():
        async with daemon(tmp_path) as (store, _sessions, _ctl, notify, rpc):
            ask = _ask("q-trip-retry", producer=SOURCE)
            ask.pop("_auth_context")
            assert (await rpc(ask))["type"] == "prompt.ask.ok"
            now = time.time()
            source = await store.fetch_session(HOST, "source")
            await store.register_watch_wake(
                "wake",
                SOURCE,
                source["session_generation"],
                {
                    "request_id": "retry",
                    "due_at": now + 3600,
                    "note": "one reminder",
                    "urgent": False,
                },
                now=now,
            )
            cards = []

            async def observe_card(frame):
                if frame["type"] == "notification":
                    cards.append(frame["notification"]["notification_id"])

            monkeypatch.setattr(notify, "_broadcast", observe_card)
            original = store.transfer_watch_custody

            async def fail(*args, **kwargs):
                if committed:
                    await original(*args, **kwargs)
                raise TimeoutError("temporary watch transfer failure")

            store.transfer_watch_custody = fail
            payload = spawn_payload("next", handoff=True, handoff_from_stream_id=SOURCE)
            result = await rpc(payload.copy())
            assert result["handoff"]["stage"] == "watch_custody"
            first = await store.fetch_session(HOST, "next")
            store.transfer_watch_custody = original
            retried = await rpc(payload.copy())
            current = await store.fetch_session(HOST, "next")
            assert current["session_generation"] == first["session_generation"]
            q = await notify._db.call("get_agent_question", "q-trip-retry")
            old = await store.submit(
                lambda db: db.execute(
                    "SELECT id FROM v2_watch_wake WHERE owner=? AND owner_generation=?",
                    (SOURCE, source["session_generation"]),
                ).fetchall()
            )
            new = await store.list_watch_wake("wake", HOST + ":next", current["session_generation"])
            assert len(old) == 0 and len(new) == 1, (
                "same request did not complete the outstanding wake transfer"
            )
            assert q["producer_stream_id"] == HOST + ":next"
            assert cards == [q["notification_id"]]
            assert retried["handoff"]["state"] == "complete"
            assert retried["handoff"]["watches_moved"] == 1

    asyncio.run(run())


def test_watch_collision_must_not_split_ownership(tmp_path):
    async def run():
        async with daemon(tmp_path) as (store, _sessions, ctl, notify, rpc):
            ask = _ask("q-trip-collision", producer=SOURCE)
            ask.pop("_auth_context")
            assert (await rpc(ask))["type"] == "prompt.ask.ok"
            now = time.time()
            payload = {
                "request_id": "same-key",
                "due_at": now + 3600,
                "note": "same payload",
                "urgent": False,
            }
            source = await store.fetch_session(HOST, "source")
            await store.register_watch_wake("wake", SOURCE, source["session_generation"], payload, now=now)
            original = ctl._finish_handoff

            async def create_conflict(msg, successor_stream_id):
                target = await store.fetch_session(*successor_stream_id.split(":", 1))
                await store.register_watch_wake(
                    "wake",
                    successor_stream_id,
                    target["session_generation"],
                    payload,
                    now=now,
                )
                return await original(msg, successor_stream_id)

            ctl._finish_handoff = create_conflict
            result = await rpc(spawn_payload("next", handoff=True, handoff_from_stream_id=SOURCE))
            assert result["type"] == "spawn.ok", result.get("error_code")
            state = result["handoff"]
            assert state["state"] == "incomplete" and state["stage"] == "watch_custody", state.get("stage")
            assert (await store.fetch_session(HOST, "source"))["status"] == "open"
            pending = await store.list_watch_wake("wake", SOURCE, source["session_generation"])
            assert len(pending) == 1 and pending[0]["state"] == "active"
            q = await notify._db.call("get_agent_question", "q-trip-collision")
            assert q["producer_stream_id"] == SOURCE, (
                "conflict left the question with a different owner from its timed wake"
            )
            assert state["recovery"] == "retryable" and "same key" in state["next_action"]
            target = HOST + ":next"
            generation = state["successor_generation"]
            (existing,) = await store.list_watch_wake("wake", target, generation)
            await ctl.reconcile_spawn_intents(limit=1, recurring=True)
            (row,) = (await ctl.spawn_status({"target": "spawn-next"}, HOST))["outcomes"]
            final = row["handoff"]
            assert final["state"] == "complete", final
            (mapping,) = final["rekeyed"]
            inherited = pending[0]["id"]
            assert mapping["id"] == inherited and mapping["old_request_id"] == "same-key"
            rows = {w["id"]: w for w in await store.list_watch_wake("wake", target, generation)}
            assert len(rows) == 2 and rows[existing["id"]] == existing
            assert rows[inherited]["request_id"] == mapping["request_id"] != "same-key"
            assert (await notify._db.call("get_agent_question", "q-trip-collision"))[
                "producer_stream_id"
            ] == target
            assert await store.evaluate_watch_wake({}, now=now + 3601) == 2
            assert await store.evaluate_watch_wake({}, now=now + 3602) == 0

    asyncio.run(run())


@pytest.mark.parametrize("closed", [False, True])
def test_restart_finds_delivered_work_without_client(tmp_path, monkeypatch, closed):
    async def run():
        async with daemon(tmp_path, keep_panes=True) as (store, _sessions, _ctl, _notify, rpc):
            ask = _ask("q-restart", producer=SOURCE)
            ask.pop("_auth_context")
            assert (await rpc(ask))["type"] == "prompt.ask.ok"
            wake = await rpc(dict(type="wake.register", request_id="persist", **{"in": "1h"}))
            assert wake["ok"]

            async def broken(*args, **kwargs):
                raise TimeoutError("fixture interruption")

            monkeypatch.setattr(
                store, "record_handoff_outcome" if closed else "transfer_watch_custody", broken
            )
            result = await rpc(spawn_payload("next", handoff=True, handoff_from_stream_id=SOURCE))
            assert result["handoff"]["state"] == ("indeterminate" if closed else "incomplete")
            generation = result["handoff"]["successor_generation"]
        async with daemon(tmp_path, restart=True) as (store, _sessions, ctl, notify, _):
            await ctl.reconcile_spawn_intents()
            (outcome,) = (await ctl.spawn_status({"target": "spawn-next"}, HOST))["outcomes"]
            assert outcome["handoff"]["state"] == "complete", outcome["handoff"]
            assert outcome["handoff"]["successor_generation"] == generation
            assert (await store.fetch_session(HOST, "source"))["status"] == "closed"
            (row,) = await store.list_watch_wake("wake", HOST + ":next", generation)
            assert row["id"] == wake["wake"]["id"] and row["state"] == "active"
            q = await notify._db.call("get_agent_question", "q-restart")
            assert q["producer_session_generation"] == generation and q["state"] == "open"

    asyncio.run(run())


def test_failed_handoff_preserves_expired_successor_references(tmp_path, monkeypatch, caplog):
    async def run():
        async with daemon(tmp_path) as (store, sessions, ctl, notify, rpc):
            guard = guards.wire_guard(store, notify, ctl)
            ask = _ask("q-stranded", producer=SOURCE)
            ask.pop("_auth_context")
            assert (await rpc(ask))["type"] == "prompt.ask.ok"
            action = spawn_payload(
                "held", top_level=True, spec_id=SPEC, question_id="q-stranded", question_permit_value="yes"
            )
            assert (await rpc(action))["error_code"] == "question_pending"
            wake = await rpc(dict(type="wake.register", request_id="persist", **{"in": "1h"}))

            async def stop(*args, **kwargs):
                raise TimeoutError()

            monkeypatch.setattr(store, "transfer_watch_custody", stop)
            reply = await rpc(spawn_payload("next", handoff=True, handoff_from_stream_id=SOURCE))
            receipt = reply["handoff"]
            assert receipt["recovery"] == "retryable"
            await sessions.close(HOST, "next")
            await ctl.reconcile_spawn_intents()
            (outcome,) = (await ctl.spawn_status({"target": "spawn-next"}, HOST))["outcomes"]
            result = outcome["handoff"]
            assert result["recovery"] == "manual" and "key=spawn-next" in caplog.text
            assert result["affected"]["questions"] == ["q-stranded"]
            assert result["question_history"]["q-stranded"] == {
                "state": "expired",
                "producer_stream_id": HOST + ":next",
                "producer_session_generation": receipt["successor_generation"],
            }
            ((_, action),) = await guard.bindings_for("q-stranded")
            assert result["owners"][HOST + ":next"]["permissions"] == [
                {"question_id": "q-stranded", "action_sha256": action["action_sha256"]}
            ]
            assert result["owners"][SOURCE]["reminders"] == [wake["wake"]["id"]]
            assert (await store.fetch_session(HOST, "source"))["status"] == "open"
            assert not await store.fetch_session(HOST, "held")

    asyncio.run(run())
