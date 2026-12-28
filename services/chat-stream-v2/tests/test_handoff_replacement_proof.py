"""A source generation reserves at most one handoff successor.

The spawn claim records one successor (name and generation) per authenticated
source generation before any pane exists. A request refused before its claim
made no seat, so a corrected request may follow. Once claimed, the attempt may
have made a seat whose initial prompt is already working, so no other request
for that source generation launches: not the same key, not a changed payload,
not a new key, not a keyless one. Only an admitted replay reuses it. An empty
pane or process scan grants nothing. Keys decide nothing about ownership, and
only the reserved successor may take work or custody.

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
    return exc.value.extra.get("earlier_successor")


def _held_creation(tmux):
    gate, entered = asyncio.Event(), asyncio.Event()
    create = tmux.new_session

    async def held(name, command, cwd=None, env=None):
        entered.set()
        await gate.wait()
        await create(name, command, cwd=cwd, env=env)

    tmux.new_session = held
    return gate, entered


async def _successors(env):
    return await env.store.submit(lambda conn: conn.execute(
        "SELECT source_stream_id, session_name, successor_generation, idempotency_key "
        "FROM v2_handoff_successors ORDER BY claimed_at").fetchall())


def _fail_after_creation(monkeypatch, tmux):
    async def never_ready(self, name, *_args, **_kwargs):
        tmux.live.discard(name)  # the pane exits during boot
        return False

    monkeypatch.setattr(SpawnCtl, "_await_marker", never_ready)
    monkeypatch.setattr(spawnctl, "PROMPT_SPAWN_RETRY_ATTEMPTS", 1)


def _creation_unconfirmed(monkeypatch, tmux):
    async def timed_out(name, command, cwd=None, env=None, depends_on=()):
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


def test_concurrent_same_source_requests_launch_once_including_keyless():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        gate, entered = _held_creation(tmux)
        # Operator-authenticated senders bypass the seat's own effect lock.
        other = {**base, "_auth_context": {"operator_authenticated": True}}
        first = asyncio.create_task(ctl.spawn(dict(other), HOST))  # no key, no request id
        await asyncio.wait_for(entered.wait(), 5)
        winner = await _unproved(ctl, dict(other), "")
        assert await _unproved(ctl, {**other, "idempotency_key": "k2", "request_id": "r2"}, "") == winner
        assert await _unproved(ctl, {**other, "request_id": "r3"}, "") == winner
        gate.set()
        reply = await asyncio.wait_for(first, 10)
        assert reply["type"] == "spawn.ok" and reply["stream_id"] == winner, reply
        await asyncio.gather(*list(ctl._background_spawns))
        assert tmux.created == 1
        rows = await _successors(env)
        seat = await env.seat(winner.split(":", 1)[1])
        assert [(r[0], f"{HOST}:{r[1]}", r[2]) for r in rows] == [
            (f"{HOST}:src", winner, seat["session_generation"])]

    scenario(run)


def test_independent_sources_sharing_a_key_both_keep_protection(monkeypatch):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        await env.open("other", role="lead", token_hash="other-hash", provider="claude",
                       effective_model="claude-opus-4-8", effective_effort="high")
        other_seat = await env.seat("other")
        other = {**base, "handoff_from_stream_id": f"{HOST}:other", "_auth_context": other_seat}
        _fail_after_creation(monkeypatch, tmux)
        for msg, request in ((base, "r1"), (other, "r2")):
            try:
                await ctl.spawn({**msg, "idempotency_key": "k1", "request_id": request}, HOST)
            except VerbError:
                pass
            await asyncio.gather(*list(ctl._background_spawns), return_exceptions=True)
        assert tmux.created == 2
        monkeypatch.undo()
        # Each source's record stands on its own; the shared key erased neither.
        await _unproved(ctl, {**base, "idempotency_key": "k3", "request_id": "r3"}, "k1")
        await _unproved(ctl, {**other, "idempotency_key": "k4", "request_id": "r4"}, "k1")
        assert tmux.created == 2
        await _source_unchanged(env, source)
        assert sorted(r[0] for r in await _successors(env)) == [f"{HOST}:other", f"{HOST}:src"]

    scenario(run)


def test_unchanged_retry_with_a_fresh_request_id_replays_the_receipt():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        # The source hands off, so an unchanged retry comes from its operator.
        request = {**base, "_auth_context": {"operator_authenticated": True}, "idempotency_key": "k1"}
        first = await ctl.spawn({**request, "request_id": "r1"}, HOST)
        assert first["type"] == "spawn.ok", first
        await asyncio.gather(*list(ctl._background_spawns))
        again = await ctl.spawn({**request, "request_id": "r2"}, HOST)
        assert again.get("stream_id") == first["stream_id"], again
        assert tmux.created == 1

    scenario(run)


def test_reopened_source_is_a_new_generation_with_its_own_successor(monkeypatch):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        _fail_after_creation(monkeypatch, tmux)
        first = {**base, "idempotency_key": "k1", "request_id": "r1"}
        try:
            await ctl.spawn(first, HOST)
        except VerbError:
            pass
        await _settled(ctl, "k1", expect_outcome=True)
        monkeypatch.undo()
        await _unproved(ctl, {**first, "request_id": "r2"}, "k1")
        await env.store.update_session(HOST, "src", status="closed")
        await env.open("src", role="lead", token_hash="src-hash", provider="claude",
                       effective_model="claude-opus-4-8", effective_effort="high")
        reopened = await env.seat("src")
        assert reopened["session_generation"] != source["session_generation"]
        # A stale token of the earlier generation launches nothing.
        with pytest.raises(Exception, match="generation"):
            await ctl.spawn({**first, "request_id": "r3", "idempotency_key": "k3"}, HOST)
        assert tmux.created == 1
        reply = await ctl.spawn({**base, "_auth_context": reopened, "idempotency_key": "k1", "request_id": "r4"},
                                HOST)
        assert reply["type"] == "spawn.ok", reply
        await asyncio.gather(*list(ctl._background_spawns))
        assert tmux.created == 2

    scenario(run)


def test_lost_reply_and_late_stale_contact_give_no_second_work_or_custody():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        await env.open("child", role="worker", parent_stream_id=f"{HOST}:src")
        gate, entered = _held_creation(tmux)
        # Operator-authenticated senders bypass the seat's own effect lock.
        other = {**base, "_auth_context": {"operator_authenticated": True}}
        first = asyncio.create_task(ctl.spawn({**other, "idempotency_key": "k1", "request_id": "r1"}, HOST))
        await asyncio.wait_for(entered.wait(), 5)
        # The caller's reply is lost; its retry under a fresh key launches nothing.
        winner = await _unproved(ctl, {**other, "idempotency_key": "k2", "request_id": "r2"}, "k1")
        # A late seat that is not the reserved successor asks for the handoff's
        # custody. It gets none and is closed through the normal close path.
        await env.open("late", role="lead", token_hash="late-hash")
        refused = await asyncio.wait_for(ctl._finish_handoff(other, f"{HOST}:late"), 10)
        assert (refused["error_code"], refused["stage"]) == ("handoff_successor_stale", "successor"), refused
        assert refused["children_moved"] == 0 and refused["prompts_moved"] == 0
        assert (await env.store.fetch_session(HOST, "late"))["status"] == "closed"
        assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == f"{HOST}:src"
        await _source_unchanged(env, source)
        gate.set()
        reply = await asyncio.wait_for(first, 10)
        await asyncio.gather(*list(ctl._background_spawns))
        assert reply["stream_id"] == winner and tmux.created == 1
        assert (await env.store.fetch_session(HOST, "src"))["close_kind"] == "handed_off"
        assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == winner
        assert (await env.store.fetch_session(*winner.split(":", 1)))["status"] == "open"

    scenario(run)


class _Daff:
    class config:
        name = "daff"

    broadcast = None

    async def binding(self):
        return {}


async def _daff_recovery(env, ctl, tells, cards):
    from recovery import DaffRecovery

    async def tell(text):
        tells.append(text)

    async def no_sleep(_seconds):
        pass

    async def card(host, name, fields):
        cards.append(fields["update"])

    env.sessions.set_status_card = card
    real = ctl.spawn

    async def spawn(msg, host):  # the fixture's stub pane stands in for Claude
        return await real({**msg, "command": "stub", "ready_marker": "READY"}, host)

    ctl.spawn = spawn
    return DaffRecovery(sessions=env.sessions, spawnctl=ctl, store=env.store, local_host=HOST,
                        composites=lambda: {}, flush_composite_tells=None, tell_primary=tell,
                        startup_prompt="daff startup", sleep=no_sleep)


def test_daff_recovery_stops_and_degrades_once_an_attempt_was_claimed(monkeypatch):
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        tells, cards = [], []
        recovery = await _daff_recovery(env, ctl, tells, cards)
        _fail_after_creation(monkeypatch, tmux)
        attempts = []
        spawn = ctl.spawn

        async def counted(msg, host):
            attempts.append(msg["idempotency_key"])
            reply = await spawn(msg, host)
            await asyncio.gather(*list(ctl._background_spawns), return_exceptions=True)
            await _settled(ctl, msg["idempotency_key"], expect_outcome=True) if len(attempts) == 1 else None
            return reply

        ctl.spawn = counted
        row = await env.store.fetch_session(HOST, "src")
        assert await recovery._recover(row, _Daff()) is False
        assert len(attempts) == 2 and tmux.created == 1
        assert len(tells) == 1 and "release owner" in tells[0] and attempts[0] in tells[0]
        assert cards and "may have created a seat" in cards[-1]

    scenario(run)


def test_daff_recovery_still_retries_after_a_pre_claim_refusal():
    async def run(env):
        tmux, source, ctl, base = await _setup(env)
        tells, cards = [], []
        recovery = await _daff_recovery(env, ctl, tells, cards)
        spawn = ctl.spawn
        attempts = []

        async def first_refused(msg, host):
            attempts.append(msg["idempotency_key"])
            # Named accounts are off, so this attempt is refused before its claim.
            return await spawn({**msg, "account": "blocked"} if len(attempts) == 1 else msg, host)

        ctl.spawn = first_refused
        recovery.store.recover_assistant_binding = _noop
        row = await env.store.fetch_session(HOST, "src")
        daff = _Daff()
        daff.load_binding = daff.recover = _noop
        recovery._flush = _noop
        assert await recovery._recover(row, daff) is True
        await asyncio.gather(*list(ctl._background_spawns))
        assert len(attempts) == 2 and tmux.created == 1 and not tells

    scenario(run)


async def _noop(*_args, **_kwargs):
    return 0


def test_handoff_recovery_also_refuses_an_unreserved_successor():
    async def run(env):
        import handoff

        tmux, source, ctl, base = await _setup(env)
        await env.open("child", role="worker", parent_stream_id=f"{HOST}:src")
        await env.open("late", role="lead", token_hash="late-hash")
        late = await env.store.fetch_session(HOST, "late")
        # Recovery resumes an operation for a seat the source never reserved.
        operation = handoff.Operation(ctl, {
            "predecessor": f"{HOST}:src", "successor": f"{HOST}:late",
            "source_generation": source["session_generation"],
            "successor_generation": late["session_generation"],
            "kind": "direct", "reparent_children": True,
            "steps": {}, "children_moved": 0, "prompts_moved": 0,
        }, recovering=True)
        result = await asyncio.wait_for(operation.run(dict(base)), 10)
        assert (result["error_code"], result["stage"]) == ("handoff_successor_stale", "successor"), result
        assert (await env.store.fetch_session(HOST, "late"))["status"] == "closed"
        assert (await env.store.fetch_session(HOST, "child"))["parent_stream_id"] == f"{HOST}:src"
        await _source_unchanged(env, source)
        assert tmux.created == 0

    scenario(run)
