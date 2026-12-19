"""A source generation gets at most one claimed handoff attempt.

A request refused before its claim made no seat, so a corrected request may
follow. Once an attempt is claimed it may have made a seat, so no other
request for that source generation launches: not the same key, not a changed
payload, not a new key. Only an admitted replay reuses it. An empty pane or
process scan grants nothing.

Named accounts are off in this fixture, so an account request is refused
before launch the same way a blocked pool is.
"""
from __future__ import annotations

import asyncio

import pytest

import spawnctl
from sessions import VerbError
from spawnctl import SpawnCtl
from test_lifecycle_authority import HOST, SpawnTmux, _refused, scenario


async def _setup(env):
    tmux = SpawnTmux()
    env.tmux = env.sessions.tmux = tmux
    await env.open("src", role="lead", token_hash="src-hash", provider="claude",
                   effective_model="claude-opus-4-8", effective_effort="high")
    source = await env.seat("src")
    ctl = SpawnCtl(env.store, env.sessions, tmux=tmux)
    base = {"objective": "Continue on another account", "handoff": True, "handoff_from_stream_id": f"{HOST}:src",
            "command": "stub", "ready_marker": "READY", "role": "lead", "_auth_context": source}
    return tmux, source, ctl, base


async def _settled(ctl, key, *, expect_outcome):
    """The attempt's spawn record once its background boot has finished."""
    deadline = asyncio.get_running_loop().time() + 30
    while True:
        status = await ctl.spawn_status({"target": key}, HOST)
        if status["outcomes"] or (status["reservations"] and not expect_outcome):
            return (status["outcomes"] or status["reservations"])[0]
        assert asyncio.get_running_loop().time() < deadline, status
        await asyncio.sleep(0.02)


async def _source_unchanged(env, source):
    row = await env.store.fetch_session(HOST, "src")
    assert row["status"] == "open" and row["close_kind"] is None
    assert row["session_generation"] == source["session_generation"]
    assert row["token_hash"] == "src-hash"


async def _unproved(ctl, msg, earlier):
    with pytest.raises(VerbError) as exc:
        await ctl.spawn(msg, HOST)
    assert exc.value.code == "handoff_replacement_unproved", exc.value.code
    assert exc.value.extra["earlier_key"] == earlier
    assert "release owner" in exc.value.extra["next_action"]


def _fail_after_creation(monkeypatch, tmux):
    async def never_ready(self, name, *_args, **_kwargs):
        tmux.live.discard(name)  # the pane exits during boot
        return False

    monkeypatch.setattr(SpawnCtl, "_await_marker", never_ready)
    monkeypatch.setattr(spawnctl, "PROMPT_SPAWN_RETRY_ATTEMPTS", 1)


def _creation_unconfirmed(monkeypatch, tmux):
    async def timed_out(name, command, cwd=None, env=None):
        tmux.created += 1
        raise VerbError("tmux_timeout", "no reply")

    async def unknown(self, name, tmux):
        return "unknown"

    monkeypatch.setattr(tmux, "new_session", timed_out)
    monkeypatch.setattr(SpawnCtl, "_wait_for_created_session", unknown)


def test_refused_attempt_allows_one_corrected_launch():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        await _refused(ctl.spawn({**base, "account": "blocked", "idempotency_key": "k1", "request_id": "r1"}, HOST),
                       "account_feature_off")
        assert tmux.created == 0
        reply = await ctl.spawn({**base, "idempotency_key": "k2", "request_id": "r2"}, HOST)
        assert reply["type"] == "spawn.ok", reply
        await asyncio.gather(*list(ctl._background_spawns))
        assert tmux.created == 1
        assert (await env.store.fetch_session(HOST, "src"))["close_kind"] == "handed_off"

    scenario(run)


@pytest.mark.parametrize("failure", ["failed_after_creation", "creation_unconfirmed"])
@pytest.mark.parametrize("retry", ["same_request", "same_key_changed", "new_key"])
def test_created_or_possibly_created_attempt_is_never_replaced(monkeypatch, failure, retry):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        (_fail_after_creation if failure == "failed_after_creation" else _creation_unconfirmed)(monkeypatch, tmux)
        first = {**base, "idempotency_key": "k1", "request_id": "r1"}
        try:
            await ctl.spawn(first, HOST)
        except VerbError:
            pass
        settled = await _settled(ctl, "k1", expect_outcome=failure == "failed_after_creation")
        assert tmux.created == 1 and settled.get("state") != "delivered", settled
        # The pane scan is empty for a rolled-back seat; it still grants nothing.
        assert not (tmux.live - {"src"})
        monkeypatch.undo()
        again = {"same_request": {**first, "request_id": "r2"},
                 "same_key_changed": {**first, "request_id": "r2", "objective": "Use the other account"},
                 "new_key": {**base, "idempotency_key": "k2", "request_id": "r2"}}[retry]
        if failure == "creation_unconfirmed" and retry != "new_key":
            # The reservation still holds the possibly created pane, so the
            # same key replays it or conflicts. Neither launches.
            try:
                reply = await ctl.spawn(again, HOST)
                assert reply.get("state") == "starting", reply
            except VerbError as exc:
                assert exc.code == "idempotency_key_conflict" and retry == "same_key_changed", exc.code
        else:
            await _unproved(ctl, again, "k1")
        assert tmux.created == 1
        await _source_unchanged(env, source)

    scenario(run)


def test_concurrent_attempts_launch_once_and_admitted_replay_still_replays():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        gate, entered = asyncio.Event(), asyncio.Event()
        create = tmux.new_session

        async def held(name, command, cwd=None, env=None):
            entered.set()
            await gate.wait()
            await create(name, command, cwd=cwd, env=env)

        tmux.new_session = held
        # Operator-authenticated senders bypass the seat's own effect lock.
        other = {**base, "_auth_context": {"operator_authenticated": True}}
        first = asyncio.create_task(ctl.spawn({**other, "idempotency_key": "k1", "request_id": "r1"}, HOST))
        await asyncio.wait_for(entered.wait(), 5)
        await _unproved(ctl, {**other, "idempotency_key": "k2", "request_id": "r2"}, "k1")
        replay = asyncio.create_task(ctl.spawn({**other, "idempotency_key": "k1", "request_id": "r3"}, HOST))
        gate.set()
        reply = await asyncio.wait_for(first, 10)
        assert reply["type"] == "spawn.ok", reply
        again = await asyncio.wait_for(replay, 10)
        assert again.get("stream_id") == reply["stream_id"], again
        await asyncio.gather(*list(ctl._background_spawns))
        assert tmux.created == 1

    scenario(run)


def test_a_reopened_source_generation_may_hand_off_again(monkeypatch):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        _fail_after_creation(monkeypatch, tmux)
        try:
            await ctl.spawn({**base, "idempotency_key": "k1", "request_id": "r1"}, HOST)
        except VerbError:
            pass
        await _settled(ctl, "k1", expect_outcome=True)
        monkeypatch.undo()
        await env.store.update_session(HOST, "src", status="closed")
        await env.open("src", role="lead", token_hash="src-hash", provider="claude",
                       effective_model="claude-opus-4-8", effective_effort="high")
        reopened = await env.seat("src")
        assert reopened["session_generation"] != source["session_generation"]
        reply = await ctl.spawn({**base, "_auth_context": reopened, "idempotency_key": "k2", "request_id": "r2"},
                                HOST)
        assert reply["type"] == "spawn.ok", reply
        await asyncio.gather(*list(ctl._background_spawns))
        assert tmux.created == 2

    scenario(run)
