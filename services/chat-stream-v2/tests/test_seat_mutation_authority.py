"""One seat-mutation authority rule, exercised through real sockets and storage.

A caller may change another seat only as itself, its direct parent, the bound
front desk, or the operator; `report` trusts only the server auth context.
"""
import asyncio
import hashlib
import json

import pytest
from websockets.asyncio.client import connect

from _shared import operator_auth
from ledger import Ledger
from store import STREAM_TOKEN_HASH_VERSION
from test_loopback_privileged_rpc import scratch_daemon


HOST = "fixture-host"


async def _seat(daemon, store, name, *, parent=None, **fields):
    await daemon.sessions.open(HOST, name, parent_stream_id=parent, provider="shell",
                               visibility="hidden", **fields)
    token = f"synthetic-proof-{name}"
    await store.grant_stream_token(HOST, name, hashlib.sha256(token.encode()).hexdigest(),
                                   STREAM_TOKEN_HASH_VERSION)
    return f"{HOST}:{name}", token


async def _fleet(daemon, store):
    """parent -> child; an unrelated stranger; a desk seat."""
    daemon.ledger = Ledger(store, sessions=daemon.sessions)
    parent = await _seat(daemon, store, "parent")
    child = await _seat(daemon, store, "child", parent=parent[0], self_close_on_completion=True)
    stranger = await _seat(daemon, store, "stranger")
    desk = await _seat(daemon, store, "desk")
    return {"parent": parent, "child": child, "stranger": stranger, "desk": desk}


async def rpc(daemon, verb, *, as_seat=None, credential=None, **fields):
    async with connect(f"ws://127.0.0.1:{daemon.port}") as ws:
        welcome = json.loads(await ws.recv())
        assert welcome["type"] == "welcome"
        if credential:
            proof = operator_auth.make_proof(
                credential["proof_key"], welcome["auth"]["operator"]["nonce"],
                credential["credential_id"], credential["client_kind"],
            )
            await ws.send(json.dumps({"type": "hello", "client": credential["client_kind"],
                "auth_v2": {"scheme": operator_auth.AUTH_SCHEME,
                    "credential_id": credential["credential_id"], "proof": proof},
                "subscribe": {"mode": "rpc", "snapshot": False}}))
            assert json.loads(await ws.recv())["type"] == "ready"
        if as_seat is not None:
            fields = {"from_stream_id": as_seat[0], "stream_token": as_seat[1], **fields}
        await ws.send(json.dumps({"type": verb, "request_id": "authority-probe", **fields}))
        while True:
            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            if reply.get("request_id") == "authority-probe":
                return reply


def _operator(daemon):
    _, envelope = daemon.operator_credential_registry.issue("pentacle")
    return operator_auth.decode_envelope(envelope)


def _bind_desk(daemon, desk_stream_id):
    async def holds(auth):
        return bool((auth or {}).get("token_verified")) and auth.get("stream_id") == desk_stream_id
    daemon.sessions.assistant.manager_holds = holds


def _report_frame(from_stream_id, report_id):
    return {"from_stream_id": from_stream_id, "report_id": report_id, "msg_id": 0,
            "status": "done", "summary": "synthetic completion", "findings": [],
            "no_findings": True, "next_action": "none"}


# -- C1: report identity --------------------------------------------------------

@pytest.mark.parametrize("claim", ["none", "stranger"])
def test_tokenless_loopback_report_for_other_seat_refused(tmp_path, monkeypatch, claim):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            frame = _report_frame(seats["child"][0], f"forged-{claim}")
            if claim == "stranger":
                frame["caller_stream_id"] = seats["stranger"][0]
            reply = await rpc(daemon, "report", **frame)
            assert reply["type"] == "report.error"
            assert reply["error_code"] == "report_unauthorized"
            assert await store.get_report(f"forged-{claim}") is None
            assert (await store.fetch_session(HOST, "child"))["status"] == "open"
    asyncio.run(run())


def test_token_report_naming_another_seat_refused(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            frame = _report_frame(seats["child"][0], "forged-token")
            frame["stream_token"] = seats["stranger"][1]
            frame["caller_stream_id"] = seats["stranger"][0]
            reply = await rpc(daemon, "report", **frame)
            assert reply["type"] == "report.error"
            assert reply["error_code"] == "report_unauthorized"
            assert await store.get_report("forged-token") is None
    asyncio.run(run())


def test_token_report_for_own_seat_completes(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            reply = await rpc(daemon, "report", as_seat=seats["stranger"],
                              **_report_frame(seats["stranger"][0], "own-report"))
            assert reply["type"] == "report.ok", reply
            row = await store.get_report("own-report")
            assert row is not None and row["from_stream_id"] == seats["stranger"][0]
    asyncio.run(run())


# -- C2: rename, set_visibility, status_card ----------------------------------

MUTATIONS = {
    "rename": ({"display_name": "Retitled by probe"}, lambda row: row.get("title") == "Retitled by probe"),
    "set_visibility": ({"visibility": "visible"}, lambda row: row.get("visibility") == "visible"),
    "status_card": ({"goal": "Goal by probe"},
                    lambda row: (row.get("status_card") or {}).get("goal") == "Goal by probe"),
}


def _card(row):
    card = row.get("status_card")
    return json.loads(card) if isinstance(card, str) else card


@pytest.mark.parametrize("verb", sorted(MUTATIONS))
@pytest.mark.parametrize("principal", ["stranger", "tokenless"])
def test_rename_visibility_status_card_stranger_refused(tmp_path, monkeypatch, verb, principal):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            before = await store.fetch_session(HOST, "child")
            fields, _ = MUTATIONS[verb]
            as_seat = seats["stranger"] if principal == "stranger" else None
            reply = await rpc(daemon, verb, as_seat=as_seat, stream_id=seats["child"][0], **fields)
            assert reply["type"] == f"{verb}.error"
            assert reply["error_code"] == "seat_mutation_unauthorized"
            after = await store.fetch_session(HOST, "child")
            assert (after.get("title"), after.get("visibility"), _card(after)) == (
                before.get("title"), before.get("visibility"), _card(before))
    asyncio.run(run())


@pytest.mark.parametrize("verb", sorted(MUTATIONS))
@pytest.mark.parametrize("principal", ["self", "parent", "desk", "operator"])
def test_rename_visibility_status_card_self_parent_desk_operator_allowed(
        tmp_path, monkeypatch, verb, principal):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            kwargs = {}
            if principal == "operator":
                kwargs["credential"] = _operator(daemon)
            else:
                if principal == "desk":
                    _bind_desk(daemon, seats["desk"][0])
                kwargs["as_seat"] = seats[{"self": "child"}.get(principal, principal)]
            fields, landed = MUTATIONS[verb]
            reply = await rpc(daemon, verb, stream_id=seats["child"][0], **fields, **kwargs)
            assert reply["type"] == f"{verb}.ok", reply
            row = await store.fetch_session(HOST, "child")
            assert landed({**row, "status_card": _card(row)})
    asyncio.run(run())


# -- may_mutate_seat unit cases -------------------------------------------------

def test_may_mutate_seat_principals(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            _bind_desk(daemon, seats["desk"][0])
            child = await store.fetch_session(HOST, "child")
            parent = await store.fetch_session(HOST, "parent")
            check = daemon.sessions.may_mutate_seat

            def seat(stream_id, generation):
                return {"token_verified": True, "stream_id": stream_id, "session_generation": generation}

            stranger = await store.fetch_session(HOST, "stranger")
            desk = await store.fetch_session(HOST, "desk")
            assert await check(seat(child["stream_id"], child["session_generation"]), child) is None
            assert await check(seat(child["stream_id"], "stale-generation"), child) == "seat_mutation_unauthorized"
            assert await check(seat(parent["stream_id"], parent["session_generation"]), child) is None
            assert await check(seat(desk["stream_id"], desk["session_generation"]), child) is None
            assert await check({"operator_authenticated": True}, child) is None
            assert await check(seat(stranger["stream_id"], stranger["session_generation"]), child) == (
                "seat_mutation_unauthorized")
            assert await check({"peer_loopback": True}, child) == "seat_mutation_unauthorized"
            closed = {**child, "status": "closed"}
            assert await check(seat(child["stream_id"], child["session_generation"]), closed) == (
                "seat_mutation_unauthorized")
            assert await check(seat(parent["stream_id"], parent["session_generation"]), None) == (
                "seat_mutation_unauthorized")
    asyncio.run(run())


# -- C4: spawn parent by launch mode ---------------------------------------------
# The named spawn suites (test_spawn_auth_context*.py) are skip-gated on
# PENTACLE_LIVE_TESTS, so the launch-mode cases live here where the gate runs them.

def _capture_spawns(daemon):
    captured = []

    async def spawn(msg, local_host):
        captured.append(msg)
        return {"type": "spawn.ok", "stream_id": f"{HOST}:spawned"}
    daemon.spawnctl.spawn = spawn
    return captured


def _spawn_frame(**fields):
    return {"provider": "shell", "host": HOST, "objective": "synthetic child", **fields}


def test_ordinary_spawn_defaults_parent_to_caller(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            captured = _capture_spawns(daemon)
            reply = await rpc(daemon, "spawn", as_seat=seats["parent"], **_spawn_frame())
            assert reply["type"] == "spawn.ok", reply
            assert captured[-1]["parent_stream_id"] == seats["parent"][0]
            # An explicit parent the caller may act for passes unchanged.
            reply = await rpc(daemon, "spawn", as_seat=seats["parent"],
                              **_spawn_frame(parent_stream_id=seats["child"][0]))
            assert reply["type"] == "spawn.ok", reply
            assert captured[-1]["parent_stream_id"] == seats["child"][0]
    asyncio.run(run())


@pytest.mark.parametrize("principal", ["stranger", "tokenless"])
def test_ordinary_spawn_foreign_parent_refused(tmp_path, monkeypatch, principal):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            captured = _capture_spawns(daemon)
            as_seat = seats["stranger"] if principal == "stranger" else None
            reply = await rpc(daemon, "spawn", as_seat=as_seat,
                              **_spawn_frame(parent_stream_id=seats["parent"][0]))
            assert reply["type"] == "spawn.error"
            assert reply["error_code"] == "seat_mutation_unauthorized"
            assert captured == []
    asyncio.run(run())


def test_top_level_spawn_has_no_parent(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            captured = _capture_spawns(daemon)
            reply = await rpc(daemon, "spawn", as_seat=seats["parent"], **_spawn_frame(top_level=True))
            assert reply["type"] == "spawn.ok", reply
            assert not captured[-1].get("parent_stream_id")
            # A tokenless top-level spawn (no parent named) is unchanged too.
            reply = await rpc(daemon, "spawn", **_spawn_frame())
            assert reply["type"] == "spawn.ok", reply
            assert not captured[-1].get("parent_stream_id")
    asyncio.run(run())


def test_handoff_spawn_has_no_parent(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            captured = _capture_spawns(daemon)
            reply = await rpc(daemon, "spawn", as_seat=seats["parent"], **_spawn_frame(
                handoff=True, handoff_from_stream_id=seats["parent"][0]))
            assert reply["type"] == "spawn.ok", reply
            assert not captured[-1].get("parent_stream_id")
    asyncio.run(run())


def test_resume_spawn_lineage_unchanged(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            captured = _capture_spawns(daemon)
            reply = await rpc(daemon, "spawn", as_seat=seats["parent"], **_spawn_frame(
                provider="claude", resume_session_id="00000000-0000-4000-8000-000000000001"))
            assert reply["type"] == "spawn.ok", reply
            # Resume restores the stored lineage in SpawnCtl; the caller is not stamped.
            assert not captured[-1].get("parent_stream_id")
    asyncio.run(run())


def test_scheduled_spawn_lineage_unchanged(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            captured = _capture_spawns(daemon)
            # A schedule fires in-process as the daemon scheduler service with the
            # stored parent; the seat-mutation rule does not re-judge it.
            reply = await daemon._on_spawn({
                "type": "spawn", **_spawn_frame(parent_stream_id=seats["child"][0]),
                "_auth_context": {"service_authenticated": True, "service_actor": "daemon:scheduler"},
            })
            assert reply["type"] == "spawn.ok", reply
            assert captured[-1]["parent_stream_id"] == seats["child"][0]
    asyncio.run(run())


# -- QA round 1 regressions --------------------------------------------------------

def test_token_report_via_stream_id_alias_for_other_seat_refused(tmp_path, monkeypatch):
    """`stream_id` is an alias for the reporting seat; it is held to the same rule."""
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            frame = _report_frame(seats["child"][0], "forged-alias")
            frame.pop("from_stream_id")
            frame.update(stream_id=seats["child"][0], stream_token=seats["stranger"][1])
            reply = await rpc(daemon, "report", **frame)
            assert reply["type"] == "report.error"
            assert reply["error_code"] == "report_unauthorized"
            assert await store.get_report("forged-alias") is None
            assert (await store.fetch_session(HOST, "child"))["status"] == "open"
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["top_level", "handoff"])
def test_foreign_parent_refused_whatever_the_launch_mode(tmp_path, monkeypatch, mode):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            captured = _capture_spawns(daemon)
            extra = {"top_level": True} if mode == "top_level" else {
                "handoff": True, "handoff_from_stream_id": seats["stranger"][0]}
            reply = await rpc(daemon, "spawn", as_seat=seats["stranger"],
                              **_spawn_frame(parent_stream_id=seats["parent"][0], **extra))
            assert reply["type"] == "spawn.error"
            assert reply["error_code"] == "seat_mutation_unauthorized"
            assert captured == []
    asyncio.run(run())
