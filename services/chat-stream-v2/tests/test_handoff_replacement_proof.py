"""A changed handoff retry launches only when the earlier attempt provably made no seat.

Named accounts are off in this fixture, so an account request is refused
before launch the same way a blocked pool is.

The daemon admits a corrected request that names earlier keys only when each
was refused before its claim and left no spawn record. A created or possibly
created attempt that then failed is never replaced automatically, even when the
pane is gone. Ledger records only veto.
"""
from __future__ import annotations

import asyncio

import pytest

from sessions import VerbError
import spawnctl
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


def test_refused_attempt_allows_one_corrected_launch():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        await _refused(ctl.spawn({**base, "account": "blocked", "idempotency_key": "k1", "request_id": "r1"}, HOST),
                       "account_feature_off")
        assert tmux.created == 0
        reply = await ctl.spawn(
            {**base, "idempotency_key": "k2", "request_id": "r2", "supersedes_idempotency_keys": ["k1"]}, HOST)
        assert reply["type"] == "spawn.ok", reply
        await asyncio.gather(*list(ctl._background_spawns))
        assert tmux.created == 1
        assert (await env.store.fetch_session(HOST, "src"))["close_kind"] == "handed_off"

    scenario(run)


def test_superseded_key_never_launches_and_a_failed_correction_holds(monkeypatch):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        await _refused(ctl.spawn({**base, "account": "blocked", "idempotency_key": "k1", "request_id": "r1"}, HOST),
                       "account_feature_off")

        async def never_ready(self, name, *_args, **_kwargs):
            tmux.live.discard(name)
            return False

        monkeypatch.setattr(SpawnCtl, "_await_marker", never_ready)
        monkeypatch.setattr(spawnctl, "PROMPT_SPAWN_RETRY_ATTEMPTS", 1)
        try:
            await ctl.spawn({**base, "idempotency_key": "k2", "request_id": "r2",
                             "supersedes_idempotency_keys": ["k1"]}, HOST)
        except VerbError:
            pass
        await _settled(ctl, "k2", expect_outcome=True)
        assert tmux.created == 1
        monkeypatch.undo()
        # A late request on the original key, now admissible, never launches.
        await _refused(ctl.spawn({**base, "idempotency_key": "k1", "request_id": "r3"}, HOST),
                       "idempotency_key_superseded")
        # The failed correction itself was created, so it is never replaced.
        with pytest.raises(VerbError) as exc:
            await ctl.spawn({**base, "idempotency_key": "k3", "request_id": "r4",
                             "supersedes_idempotency_keys": ["k1", "k2"]}, HOST)
        assert exc.value.code == "handoff_replacement_unproved"
        assert tmux.created == 1
        await _source_unchanged(env, source)

    scenario(run)


@pytest.mark.parametrize("failure", ["failed_after_creation", "creation_unconfirmed"])
def test_created_or_possibly_created_attempt_is_never_replaced(monkeypatch, failure):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        if failure == "failed_after_creation":
            async def never_ready(self, name, *_args, **_kwargs):
                tmux.live.discard(name)  # the pane exits during boot
                return False

            monkeypatch.setattr(SpawnCtl, "_await_marker", never_ready)
            monkeypatch.setattr(spawnctl, "PROMPT_SPAWN_RETRY_ATTEMPTS", 1)
        else:
            async def timed_out(name, command, cwd=None, env=None):
                tmux.created += 1
                raise VerbError("tmux_timeout", "no reply")

            async def unknown(self, name, tmux):
                return "unknown"

            tmux.new_session = timed_out
            monkeypatch.setattr(SpawnCtl, "_wait_for_created_session", unknown)
        try:
            await ctl.spawn({**base, "idempotency_key": "k1", "request_id": "r1"}, HOST)
        except VerbError:
            pass
        settled = await _settled(ctl, "k1", expect_outcome=failure == "failed_after_creation")
        assert tmux.created == 1 and settled.get("state") != "delivered", settled
        # The pane scan is empty for a rolled-back seat; it still grants nothing.
        assert not (tmux.live - {"src"})
        monkeypatch.undo()
        tmux.new_session = SpawnTmux.new_session.__get__(tmux)
        with pytest.raises(VerbError) as exc:
            await ctl.spawn({**base, "idempotency_key": "k2", "request_id": "r2",
                             "supersedes_idempotency_keys": ["k1"]}, HOST)
        assert exc.value.code == "handoff_replacement_unproved"
        assert exc.value.extra["superseded_key"] == "k1"
        assert "release owner" in exc.value.extra["next_action"]
        assert tmux.created == 1
        await _source_unchanged(env, source)

    scenario(run)


def test_unknown_earlier_attempt_is_unproved():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        with pytest.raises(VerbError) as exc:
            await ctl.spawn({**base, "idempotency_key": "k2", "request_id": "r2",
                             "supersedes_idempotency_keys": ["never-received"]}, HOST)
        assert exc.value.code == "handoff_replacement_unproved"
        assert tmux.created == 0
        await _source_unchanged(env, source)

    scenario(run)


def test_refusal_proof_is_spent_once_the_key_is_claimed(monkeypatch):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        await _refused(ctl.spawn({**base, "account": "blocked", "idempotency_key": "k1", "request_id": "r1"}, HOST),
                       "account_feature_off")

        async def never_ready(self, name, *_args, **_kwargs):
            tmux.live.discard(name)
            return False

        monkeypatch.setattr(SpawnCtl, "_await_marker", never_ready)
        monkeypatch.setattr(spawnctl, "PROMPT_SPAWN_RETRY_ATTEMPTS", 1)
        try:
            await ctl.spawn({**base, "idempotency_key": "k1", "request_id": "r1b"}, HOST)
        except VerbError:
            pass
        await _settled(ctl, "k1", expect_outcome=True)
        assert tmux.created == 1
        monkeypatch.undo()
        # Even without the spawn records, the claimed key has no refusal proof.
        await env.store.submit(lambda conn: conn.execute(
            "DELETE FROM v2_spawn_outcomes WHERE idempotency_key='k1'") and conn.commit())
        with pytest.raises(VerbError) as exc:
            await ctl.spawn({**base, "idempotency_key": "k2", "request_id": "r2",
                             "supersedes_idempotency_keys": ["k1"]}, HOST)
        assert exc.value.code == "handoff_replacement_unproved"
        assert tmux.created == 1
        await _source_unchanged(env, source)

    scenario(run)


@pytest.mark.parametrize("change", [
    {"supersedes_idempotency_keys": "k1"},
    {"supersedes_idempotency_keys": ["k2"]},
    {"supersedes_idempotency_keys": [""]},
    {"supersedes_idempotency_keys": ["k1"], "handoff": False, "handoff_from_stream_id": None},
])
def test_superseded_keys_are_validated(change):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        msg = {**base, "idempotency_key": "k2", "request_id": "r2", **change}
        await _refused(ctl.spawn({k: v for k, v in msg.items() if v is not None}, HOST), "supersedes_invalid")
        assert tmux.created == 0

    scenario(run)
