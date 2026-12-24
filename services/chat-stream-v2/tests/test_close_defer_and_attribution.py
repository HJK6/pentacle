"""Close guard and attribution for a live synthetic session.

These tests cover two invariants:

1. A `close` verb carrying the client's busy-seat guard refuses a working pane
   with a distinct `close.deferred`
   (not `close.ok`, not a generic `close.failed`) and the row stays open.
2. A close reaching `mark_closed` records caller identity in a durable
   `v2_close_audit` row (actor_kind, closed_by, auth_kind, peer, reason,
   request_id, close_kind, disposition) is written on every audited close and
   surfaced in `inspect`.

Unchanged semantics guarded here: `operator_override` force close still kills a
working pane; the `requires_idle`/`reap` path still fences (reap_fenced), not
defers; self-close and the reconciler sweep still close.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sessions import Sessions  # noqa: E402
from main import assemble_sessions
from server import Server  # noqa: E402
from main import assemble_server
from store import Store  # noqa: E402
from sessions import VerbError

HOST = "hosta"


class _BaseTmux:
    def __init__(self, *, pid: str = "") -> None:
        self.pid = pid
        self.alive = True
        self.kills = 0

    async def has_session(self, name: str) -> bool:
        return self.alive

    async def pane_pid(self, name: str) -> str:
        return self.pid

    async def pane_identity(self, name: str) -> dict[str, str] | None:
        if not self.pid:
            return None
        return {"pane_pid": self.pid, "pane_id": "%1", "tty": "/dev/ttys001",
                "tmux_socket": "/tmp/tmux-example/default", "session_name": name}

    async def kill_session(self, name: str) -> None:
        self.kills += 1
        self.alive = False


class WorkingTmux(_BaseTmux):
    """Capture parses as a busy Codex/Claude pane (working spinner present)."""

    async def capture_checked(self, _name: str, **_: object) -> tuple[bool, str]:
        return True, "Working (esc to interrupt)\n"


class IdleTmux(_BaseTmux):
    async def capture_checked(self, _name: str, **_: object) -> tuple[bool, str]:
        return True, "ready\n"


def _operator() -> dict:
    return {"operator_authenticated": True, "operator_principal": "operator:TEST",
            "connection_client": "mobile", "transport": "v2"}


async def _build(tmux: _BaseTmux, name: str, path: str = ":memory:") -> tuple[Store, Sessions, Server]:
    store = Store(path)
    store.start()
    sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
    server = assemble_server(store=store, sessions=sessions, local_host=HOST)
    await store.open_session(HOST, name, visibility="hidden")
    await sessions.refresh()
    return store, sessions, server


@pytest.mark.parametrize("successor", ["hostb:successor", "", None])
@pytest.mark.parametrize("caller", ["operator", "self", "unauthenticated"])
def test_close_progeny_refused_before_resolution_or_side_effects(monkeypatch, successor, caller):
    async def go():
        tmux = IdleTmux()
        store, sessions, server = await _build(tmux, "progeny")
        sid = f"{HOST}:progeny"
        auth = _operator() if caller == "operator" else (
            {"token_verified": True, "stream_id": sid} if caller == "self" else {})
        async def must_not_resolve(msg):
            raise AssertionError("unsupported progeny reached target resolution")
        monkeypatch.setattr(sessions, "resolve", must_not_resolve)
        try:
            with pytest.raises(VerbError) as raised:
                await server._on_close({"stream_id": sid, "progeny_stream_id": successor,
                                        "operator_confirm": True, "_auth_context": auth})
            assert raised.value.code == "close_progeny_unsupported"
            assert "spawn --handoff" in str(raised.value)
            assert tmux.kills == 0
            assert (await store.fetch_session(HOST, "progeny"))["status"] == "open"
            assert await store.latest_close_audit(sid) is None
        finally:
            store.stop()
    asyncio.run(go())


# --- Runtime close generation fence ----------------------------------------- #

def test_operator_close_forwards_expected_generation_and_never_kills_replacement() -> None:
    """A close frame captured before a same-name respawn is CAS-fenced inside
    ``Sessions.close``.  This is deliberately an interleaving at the server
    boundary: without forwarding ``expected_generation`` the handler reads the
    replacement as its target and kills its pane."""
    async def go() -> None:
        tmux = IdleTmux()
        store, sessions, server = await _build(tmux, "generation-race")
        try:
            original = await store.fetch_session(HOST, "generation-race")
            assert original is not None
            replacement = await store.open_session(HOST, "generation-race", visibility="hidden")
            assert replacement["session_generation"] != original["session_generation"]
            await sessions.refresh()

            reply = await server._on_close({
                "_auth_context": _operator(),
                "stream_id": f"{HOST}:generation-race",
                "expected_generation": original["session_generation"],
            })

            assert reply["type"] == "close.already_closed", reply
            assert tmux.kills == 0
            current = await store.fetch_session(HOST, "generation-race")
            assert current is not None
            assert current["status"] == "open"
            assert current["session_generation"] == replacement["session_generation"]
        finally:
            store.stop()

    asyncio.run(go())


def test_hello_advertises_generation_fenced_close_capability() -> None:
    """Authenticated harnesses can fail closed on runtimes predating the CAS."""
    async def go() -> None:
        store, _sessions, server = await _build(IdleTmux(), "capability")
        try:
            frames = await server._on_hello({"subscribe": {"snapshot": True}})
            snapshot = next(frame for frame in frames if frame.get("type") == "snapshot")
            assert snapshot["capabilities"]["close_expected_generation"] is True
        finally:
            store.stop()

    asyncio.run(go())


# --- Working-session guard --------------------------------------------------- #

def test_on_close_defer_if_working_defers_working_seat() -> None:
    """RED on unfixed tree: the working pane is killed and the reply is
    close.ok. The expected result is close.deferred, with the pane and row open."""
    async def go() -> None:
        tmux = WorkingTmux()
        store, sessions, server = await _build(tmux, "busy")
        try:
            reply = await server._on_close({
                "_auth_context": _operator(),
                "stream_id": f"{HOST}:busy",
                "defer_if_working": True,
            })
            assert reply["type"] == "close.deferred", reply
            assert reply.get("ok") is False
            assert reply.get("deferred") is True
            assert tmux.kills == 0
            row = await store.fetch_session(HOST, "busy")
            assert str(row["status"]) == "open"
        finally:
            store.stop()

    asyncio.run(go())


def test_on_close_force_override_still_kills_working_seat() -> None:
    """operator_override force close is unaffected by defer_if_working."""
    async def go() -> None:
        tmux = WorkingTmux()
        store, sessions, server = await _build(tmux, "force")
        try:
            reply = await server._on_close({
                "_auth_context": _operator(),
                "stream_id": f"{HOST}:force",
                "defer_if_working": True,
                "operator_override": True,
            })
            assert reply["type"] in ("close.ok", "close.already_closed"), reply
            assert tmux.kills == 1
        finally:
            store.stop()

    asyncio.run(go())


def test_reap_idle_working_pane_still_reap_fenced_not_deferred() -> None:
    """The requires_idle/reap path keeps its reap_fenced refusal (not the new
    deferred disposition)."""
    async def go() -> None:
        tmux = WorkingTmux()
        store = Store(":memory:")
        store.start()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        try:
            await store.open_session(HOST, "reap", visibility="hidden")
            await sessions.refresh()
            result = await sessions.reap_idle(HOST, "reap")
            assert result["failed"] is True
            assert result.get("fenced") is True
            assert result.get("deferred") is not True
            assert tmux.kills == 0
        finally:
            store.stop()

    asyncio.run(go())


def test_reap_idle_fences_claude_streaming_reply_without_spinner() -> None:
    """A Claude seat streaming its reply shows no spinner row; the requires_idle
    close must still fence it (two busy seats were closed this way 2026-12-14)."""
    class StreamingTmux(_BaseTmux):
        async def capture_checked(self, _name: str, **_: object) -> tuple[bool, str]:
            return True, (Path(__file__).parent / "fixtures" / "working_state"
                          / "claude_v5_streaming_reply_no_spinner.txt").read_text()

    async def go() -> None:
        tmux = StreamingTmux()
        store = Store(":memory:")
        store.start()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        try:
            await store.open_session(HOST, "reap", visibility="hidden", provider="claude")
            await sessions.refresh()
            result = await sessions.reap_idle(HOST, "reap")
            assert result.get("fenced") is True and result.get("fence_cause") == "working"
            assert tmux.kills == 0
        finally:
            store.stop()

    asyncio.run(go())


class _SwitchTmux(_BaseTmux):
    """Pane that is busy until `busy` is cleared, then idle."""

    busy = True

    async def capture_checked(self, _name: str, **_: object) -> tuple[bool, str]:
        return True, ("Working (esc to interrupt)\n" if self.busy else "ready\n")


class _Alerts:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict]] = []

    def emit(self, kind: str, **fields: object) -> None:
        self.emitted.append((kind, fields))

    async def record(self, kind: str, **fields: object) -> None:
        self.emitted.append((kind, fields))


def test_reap_fenced_working_seat_says_working_and_retry() -> None:
    """A busy seat is refused with wording that names the working flag, says it
    was not closed and to retry; the audit row and alert agree with the reply,
    the seat stays open, and the same close succeeds once it is idle."""
    async def go() -> None:
        tmux = _SwitchTmux()
        alerts = _Alerts()
        store = Store(":memory:")
        store.start()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST, alerts=alerts)
        try:
            await store.open_session(HOST, "reap", visibility="hidden")
            await sessions.refresh()
            r = await sessions.reap_idle(HOST, "reap")
            assert r["fenced"] is True and r["failed"] is True
            assert r["reason"].startswith("reap_fenced:")
            assert "still working" in r["reason"] and "not closed" in r["reason"]
            assert "retry" in r["reason"].lower()
            assert r["fence_cause"] == "working" and r["working"] is True
            assert r["capture_liveness"] == "idle" and r["retry_when"] == "idle"
            assert "working_label" in r
            assert tmux.kills == 0
            audit = await store.latest_close_audit(f"{HOST}:reap")
            assert audit["disposition"] == "fenced" and audit["reason"] == r["reason"]
            kind, fields = alerts.emitted[-1]
            assert kind == "reap_fenced" and fields["reason"] == "seat_working"
            assert fields["fence_cause"] == "working"
            assert fields["stream_id"] == f"{HOST}:reap"
            assert (await store.fetch_session(HOST, "reap"))["status"] == "open"

            tmux.busy = False
            retry = await sessions.reap_idle(HOST, "reap")
            assert retry["failed"] is False and tmux.kills == 1
        finally:
            store.stop()
    asyncio.run(go())


# --- Attribution on every audited close ------------------------------------- #

def test_operator_close_writes_attribution_audit_and_inspect_exposes_it() -> None:
    """RED on unfixed tree: no close_audit exists (no table/method, inspect has
    no close_audit block). Fixed: an audited close records caller identity and
    inspect surfaces closed_by/actor_kind/reason."""
    async def go() -> None:
        tmux = IdleTmux()
        store, sessions, server = await _build(tmux, "idle")
        try:
            reply = await server._on_close({
                "_auth_context": _operator(),
                "stream_id": f"{HOST}:idle",
                "reason": "operator asked",
                "request_id": "req-abc",
            })
            assert reply["type"] == "close.ok", reply

            audit = await store.latest_close_audit(f"{HOST}:idle")
            assert audit is not None
            assert audit["disposition"] == "closed"
            assert audit["close_kind"] == "operator_close"
            assert audit["actor_kind"] == "operator"
            assert audit["auth_kind"] == "operator_authenticated"
            assert audit["reason"] == "operator asked [busy_check=skipped]"
            assert audit["request_id"] == "req-abc"
            # closed_by falls back to the operator principal when the operator
            # connection carries no caller stream id.
            assert audit["closed_by"] == "operator:TEST"

            inspect = await server._on_inspect_stream({"stream_id": f"{HOST}:idle"})
            block = inspect.get("close_audit")
            assert isinstance(block, dict)
            assert block["closed_by"] == "operator:TEST"
            assert block["actor_kind"] == "operator"
            assert block["reason"] == "operator asked [busy_check=skipped]"
        finally:
            store.stop()

    asyncio.run(go())


def test_deferred_close_writes_deferred_audit_row() -> None:
    """A deferred refusal is durably auditable (disposition=deferred) without a
    second retry queue."""
    async def go() -> None:
        tmux = WorkingTmux()
        store, sessions, server = await _build(tmux, "busy2")
        try:
            await server._on_close({
                "_auth_context": _operator(),
                "stream_id": f"{HOST}:busy2",
                "defer_if_working": True,
            })
            audit = await store.latest_close_audit(f"{HOST}:busy2")
            assert audit is not None
            assert audit["disposition"] == "deferred"
            assert audit["actor_kind"] == "operator"
        finally:
            store.stop()

    asyncio.run(go())


class _PeerHosts:
    """Minimal peer pool: 'hostb' is the one known peer host."""

    local_host = HOST
    peer_host = "hostb"

    def __init__(self, tmux: _BaseTmux) -> None:
        self.tmux = tmux

    def known(self, host: str) -> bool:
        return host == self.peer_host

    def is_local(self, host: str) -> bool:
        return host == self.local_host

    async def probe_once(self, host: str) -> bool:
        return host == self.peer_host

    def tmux_for(self, host: str) -> object:
        assert host == self.peer_host
        return self.tmux


def test_peer_defer_if_working_defers_working_seat() -> None:
    """The peer close arm honors defer_if_working too."""
    async def go() -> None:
        tmux = WorkingTmux()
        store = Store(":memory:")
        store.start()
        sessions = assemble_sessions(store, tmux=None, local_host=HOST, hosts=_PeerHosts(tmux))
        try:
            await store.open_session("hostb", "peerbusy", visibility="hidden")
            await sessions.refresh()
            result = await sessions.close(
                "hostb", "peerbusy", "", defer_if_working=True,
            )
            assert result.get("deferred") is True
            assert result.get("failed") is not True
            assert tmux.kills == 0
            row = await store.fetch_session("hostb", "peerbusy")
            assert str(row["status"]) == "open"
            audit = await store.latest_close_audit("hostb:peerbusy")
            assert audit is not None and audit["disposition"] == "deferred"
        finally:
            store.stop()

    asyncio.run(go())


def test_reconciler_death_reap_writes_presumed_dead_audit() -> None:
    """The presumed-dead reconciler path bypasses mark_closed but is still
    attributed (disposition=presumed_dead, actor_kind=reconciler_dead)."""
    async def go() -> None:
        store = Store(":memory:")
        store.start()
        try:
            opened = await store.open_session(HOST, "ghost", visibility="hidden")
            row = await store.mark_reconciled_dead(
                HOST, "ghost",
                expected_generation=opened["session_generation"],
                presumed_dead_at="2026-09-07T00:00:00Z",
                closed_at="2026-09-07T00:00:00Z",
            )
            assert row is not None
            audit = await store.latest_close_audit(f"{HOST}:ghost")
            assert audit is not None
            assert audit["disposition"] == "presumed_dead"
            assert audit["actor_kind"] == "reconciler_dead"
        finally:
            store.stop()

    asyncio.run(go())


def test_self_close_still_closes_and_audits_as_self() -> None:
    """Unchanged semantics: a self-close still closes; it now also audits with a
    close_kind-derived actor when no rich attribution is threaded."""
    async def go() -> None:
        tmux = IdleTmux()
        store = Store(":memory:")
        store.start()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        try:
            await store.open_session(HOST, "selfclose", visibility="hidden")
            await sessions.refresh()
            result = await sessions.close(HOST, "selfclose", "done",
                                          close_kind="session_close")
            assert result.get("failed") is not True
            audit = await store.latest_close_audit(f"{HOST}:selfclose")
            assert audit is not None
            assert audit["disposition"] == "closed"
            assert audit["close_kind"] == "session_close"
            assert audit["actor_kind"] == "self_or_parent"
        finally:
            store.stop()

    asyncio.run(go())


# --- Parent and front desk close: the default busy check -------------------- #

STREAMING_REPLY = (Path(__file__).parent / "fixtures" / "working_state"
                   / "claude_v5_streaming_reply_no_spinner.txt")


class _StateTmux(_BaseTmux):
    """A pane whose capture and tri-state liveness are set by the test."""

    def __init__(self, text: str = "Working (esc to interrupt)\n", *, state: str = "alive",
                 capture_ok: bool = True) -> None:
        super().__init__()
        self.text, self.state, self.capture_ok = text, state, capture_ok
        self.alive = state == "alive"

    async def capture_checked(self, _name: str, **_: object) -> tuple[bool, str]:
        return self.capture_ok, self.text

    async def session_state(self, _name: str) -> str:
        return "gone" if self.state == "alive" and not self.alive else self.state

    async def kill_session(self, name: str) -> None:
        await super().kill_session(name)
        self.state = "gone"


class _OfflinePeer(_PeerHosts):
    async def probe_once(self, host: str) -> bool:
        return False


async def _parent_env(tmux: _BaseTmux, *, host: str = HOST, hosts: object = None,
                      provider: str = "codex") -> tuple[Store, Sessions, Server, dict]:
    store = Store(":memory:")
    store.start()
    sessions = assemble_sessions(store, tmux=None if hosts else tmux, local_host=HOST, hosts=hosts)
    server = assemble_server(store=store, sessions=sessions, local_host=HOST)
    parent = await store.open_session(HOST, "parent", visibility="hidden", role="lead")
    await store.open_session(host, "child", visibility="hidden", provider=provider,
                             parent_stream_id=f"{HOST}:parent")
    await sessions.refresh()
    auth = {"token_verified": True, "stream_id": f"{HOST}:parent",
            "session_generation": parent["session_generation"]}
    return store, sessions, server, auth


def _child_close(auth: dict, *, host: str = HOST, **extra: object) -> dict:
    return {"stream_id": f"{host}:child", "reason": "child finished", "request_id": "close-child",
            "_auth_context": auth, **extra}


async def _audits(store: Store, stream_id: str) -> list[dict]:
    return await store.submit(lambda conn: [dict(zip(("disposition", "reason"), row)) for row in conn.execute(
        "SELECT disposition, reason FROM v2_close_audit WHERE stream_id=? ORDER BY rowid", (stream_id,))])


@pytest.mark.parametrize("pane", ["spinner", "streaming_reply"])
def test_parent_plain_close_refuses_working_seat_with_session_working(pane: str) -> None:
    """A parent's plain close of a busy seat is refused with `session_working`
    and the cause; nothing is killed and the refusal is audited as checked."""
    async def go() -> None:
        text = "Working (esc to interrupt)\n" if pane == "spinner" else STREAMING_REPLY.read_text()
        tmux = _StateTmux(text)
        store, _sessions, server, auth = await _parent_env(
            tmux, provider="codex" if pane == "spinner" else "claude")
        try:
            with pytest.raises(VerbError) as refused:
                await server._on_close(_child_close(auth))
            assert refused.value.code == "session_working"
            assert refused.value.extra["fence_cause"] == "working"
            assert refused.value.extra["retry_when"] == "idle"
            assert "--force" in str(refused.value)
            assert tmux.kills == 0
            assert (await store.fetch_session(HOST, "child"))["status"] == "open"
            audits = await _audits(store, f"{HOST}:child")
            assert [a["disposition"] for a in audits] == ["fenced"]
            assert audits[0]["reason"].endswith("[busy_check=ran]")
        finally:
            store.stop()
    asyncio.run(go())


def test_parent_force_closes_working_seat_and_audits_forced() -> None:
    async def go() -> None:
        tmux = _StateTmux()
        store, _sessions, server, auth = await _parent_env(tmux)
        try:
            reply = await server._on_close(_child_close(auth, force=True))
            assert reply["type"] == "close.ok" and tmux.kills == 1
            audit = await store.latest_close_audit(f"{HOST}:child")
            assert audit["disposition"] == "closed"
            assert audit["reason"] == "child finished [busy_check=forced]"
        finally:
            store.stop()
    asyncio.run(go())


def test_parent_plain_close_of_idle_seat_closes_after_the_check() -> None:
    async def go() -> None:
        tmux = _StateTmux("ready\n")
        store, _sessions, server, auth = await _parent_env(tmux)
        try:
            reply = await server._on_close(_child_close(auth))
            assert reply["type"] == "close.ok" and tmux.kills == 1
            audit = await store.latest_close_audit(f"{HOST}:child")
            assert audit["reason"] == "child finished [busy_check=ran]"
        finally:
            store.stop()
    asyncio.run(go())


def test_parent_operator_override_no_longer_skips_the_check() -> None:
    async def go() -> None:
        tmux = _StateTmux()
        store, _sessions, server, auth = await _parent_env(tmux)
        try:
            with pytest.raises(VerbError) as refused:
                await server._on_close(_child_close(auth, operator_override=True, operator_confirm=True))
            assert refused.value.code == "session_working" and tmux.kills == 0
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("guard", ["defer_if_working", "requires_idle", "reap"])
def test_parent_guard_choice_wins_over_force(guard: str) -> None:
    """Force combined with defer_if_working or reap keeps the guard: defer
    defers, reap/requires_idle fences as before. Neither kills a busy seat."""
    async def go() -> None:
        tmux = _StateTmux()
        store, _sessions, server, auth = await _parent_env(tmux)
        try:
            reply = await server._on_close(_child_close(auth, force=True, **{guard: True}))
            if guard == "defer_if_working":
                assert reply["type"] == "close.deferred"
            else:
                assert reply["type"] == "close.failed" and reply["fenced"] is True
            assert tmux.kills == 0
            assert (await store.fetch_session(HOST, "child"))["status"] == "open"
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("peer", [False, True], ids=["local", "peer"])
def test_parent_plain_close_of_proven_gone_pane_closes(peer: bool) -> None:
    async def go() -> None:
        tmux = _StateTmux(capture_ok=False, state="gone")
        host = "hostb" if peer else HOST
        store, _sessions, server, auth = await _parent_env(
            tmux, host=host, hosts=_PeerHosts(tmux) if peer else None)
        try:
            reply = await server._on_close(_child_close(auth, host=host))
            assert reply["type"] == "close.ok", reply
            assert (await store.fetch_session(host, "child"))["status"] == "closed"
            audit = await store.latest_close_audit(f"{host}:child")
            assert audit["reason"] == "child finished [busy_check=skipped]"
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("case", ["unreachable_local", "offline_peer", "unknown_screen"])
def test_parent_plain_close_without_proof_is_refused(case: str) -> None:
    """An unreachable host or an unreadable screen is not proof the seat is idle
    or gone: the close is refused and the row stays open."""
    async def go() -> None:
        if case == "unreachable_local":
            tmux, host, hosts = _StateTmux(capture_ok=False, state="unreachable"), HOST, None
        elif case == "offline_peer":
            tmux = _StateTmux(capture_ok=False, state="unreachable")
            host, hosts = "hostb", _OfflinePeer(tmux)
        else:
            tmux, host, hosts = _StateTmux(capture_ok=False), HOST, None
        store, _sessions, server, auth = await _parent_env(tmux, host=host, hosts=hosts)
        try:
            with pytest.raises(VerbError) as refused:
                await server._on_close(_child_close(auth, host=host))
            assert refused.value.code == "session_working"
            assert refused.value.extra["fence_cause"] == "capture_unproven"
            assert tmux.kills == 0
            assert (await store.fetch_session(host, "child"))["status"] == "open"
        finally:
            store.stop()
    asyncio.run(go())


def test_reap_fenced_alert_carries_fixed_cause_code() -> None:
    async def go() -> None:
        tmux = _StateTmux()
        alerts = _Alerts()
        store = Store(":memory:")
        store.start()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST, alerts=alerts)
        try:
            await store.open_session(HOST, "reap", visibility="hidden")
            await sessions.refresh()
            await sessions.reap_idle(HOST, "reap")
            from error_adapters import adapt
            kind, fields = alerts.emitted[-1]
            fact = adapt(kind, fields)
            assert fact is not None and fact.code == "reap_fenced" and fact.stage == "working"
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("path", ["report_terminate", "upgrade_canary", "advisor_end",
                                  "host_transfer", "account_control"])
def test_internal_cleanup_closes_keep_todays_behaviour(path: str) -> None:
    """Internal cleanup calls `Sessions.close` directly. The parent/desk busy
    check is set only at the authenticated entry point, so these still close a
    working pane without a busy check, exactly as before."""
    async def go() -> None:
        tmux = _StateTmux()
        store = Store(":memory:")
        store.start()
        sessions = assemble_sessions(store, tmux=tmux, local_host=HOST)
        try:
            row = await store.open_session(HOST, "worker", visibility="hidden")
            await sessions.refresh()
            generation = row["session_generation"]
            kwargs = {
                "report_terminate": {"expected_generation": generation},
                "upgrade_canary": {"close_kind": "session_close", "expected_generation": generation},
                "advisor_end": {"expected_generation": generation, "operator_confirm": True},
                "host_transfer": {"expected_generation": generation, "operator_confirm": True},
                "account_control": {"expected_generation": generation, "close_kind": "account_control",
                                    "allow_absent_pane": True},
            }[path]
            result = await sessions.close(HOST, "worker", path, **kwargs)
            assert result.get("closed") is True and tmux.kills == 1
            audit = await store.latest_close_audit(f"{HOST}:worker")
            assert audit["reason"] == path
        finally:
            store.stop()
    asyncio.run(go())


SUBAGENT_IDLE = (Path(__file__).parent / "fixtures" / "working_state" / "claude_bg_subagent_idle.txt")


def test_guarded_close_refuses_ambiguous_subagent_hint_but_self_close_does_not() -> None:
    """A running subagent keeps `esc to interrupt` on an idle seat. A parent's
    guarded close cannot tell that from a reply, so it refuses; the seat's own
    deferred self-close keeps reading the screen as idle and closes."""
    async def go() -> None:
        tmux = _StateTmux(SUBAGENT_IDLE.read_text())
        store, sessions, server, auth = await _parent_env(tmux, provider="claude")
        try:
            with pytest.raises(VerbError) as refused:
                await server._on_close(_child_close(auth))
            assert refused.value.code == "session_working"
            assert refused.value.extra["fence_cause"] == "subagent_running"
            assert sessions.get(f"{HOST}:child").get("working") is False
            child = await store.fetch_session(HOST, "child")
            reply = await server._on_close({
                "stream_id": f"{HOST}:child", "reason": "done", "request_id": "self-close",
                "_auth_context": {"token_verified": True, "stream_id": f"{HOST}:child",
                                  "session_generation": child["session_generation"]}})
            assert reply["type"] == "close.ok" and tmux.kills == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_operator_plain_close_still_closes_working_seat() -> None:
    async def go() -> None:
        tmux = _StateTmux()
        store, _sessions, server, _auth = await _parent_env(tmux)
        try:
            reply = await server._on_close({"stream_id": f"{HOST}:child", "reason": "operator asked",
                                            "_auth_context": _operator()})
            assert reply["type"] == "close.ok" and tmux.kills == 1
        finally:
            store.stop()
    asyncio.run(go())



# --- Review repairs ---------------------------------------------------------- #

DONE_IDLE = (Path(__file__).parent / "fixtures" / "working_state" / "claude_bg_done_idle.txt")


@pytest.mark.parametrize("extra", [{"defer_if_working": True}, {"defer_if_working": True, "force": True}],
                         ids=["defer", "defer_force"])
def test_parent_defer_still_refuses_a_running_subagent_screen(extra: dict) -> None:
    """Every guarded parent close reads a running subagent's hint as unproven,
    also when it chose defer; only a genuine self-close keeps the idle reading."""
    async def go() -> None:
        tmux = _StateTmux(SUBAGENT_IDLE.read_text())
        store, _sessions, server, auth = await _parent_env(tmux, provider="claude")
        try:
            reply = await server._on_close(_child_close(auth, **extra))
            assert reply["type"] == "close.deferred", reply
            assert tmux.kills == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_guarded_close_reads_completed_subagent_footer_as_idle() -> None:
    """`/tasks to see subagents` is not a running subagent: only a proven
    running-subagent label makes the screen ambiguous."""
    async def go() -> None:
        tmux = _StateTmux(DONE_IDLE.read_text())
        store, _sessions, server, auth = await _parent_env(tmux, provider="claude")
        try:
            reply = await server._on_close(_child_close(auth))
            assert reply["type"] == "close.ok" and tmux.kills == 1
            audit = await store.latest_close_audit(f"{HOST}:child")
            assert audit["disposition"] == "closed" and "[busy_check=ran]" in audit["reason"]
        finally:
            store.stop()
    asyncio.run(go())


def test_parent_close_with_unknown_liveness_is_refused_even_if_capture_reads_idle() -> None:
    """has-session says no, the tri-state probe cannot say gone, and a later
    capture looks idle: that is not proof of death, so the close is refused."""
    async def go() -> None:
        tmux = _StateTmux("ready\n", state="unreachable")
        store, _sessions, server, auth = await _parent_env(tmux)
        try:
            with pytest.raises(VerbError) as refused:
                await server._on_close(_child_close(auth))
            assert refused.value.code == "session_working"
            assert refused.value.extra["fence_cause"] == "pane_unconfirmed"
            assert (await store.fetch_session(HOST, "child"))["status"] == "open"
        finally:
            store.stop()
    asyncio.run(go())


class _UnreachableAfterCapturePeer(_PeerHosts):
    """tmux answers and the screen is idle, then the host probe fails."""

    async def probe_once(self, host: str) -> bool:
        return False


def test_parent_operator_confirm_does_not_retire_an_unreachable_seat() -> None:
    """A parent's `operator_confirm` is not the operator's confirmation: a
    guarded close that loses the host is refused, and no offline retirement
    or deferred kill is stored."""
    async def go() -> None:
        tmux = _StateTmux("ready\n")
        store, _sessions, server, auth = await _parent_env(
            tmux, host="hostb", hosts=_UnreachableAfterCapturePeer(tmux))
        try:
            with pytest.raises(VerbError) as refused:
                await server._on_close(_child_close(auth, host="hostb", operator_confirm=True))
            assert refused.value.code == "session_working"
            assert refused.value.extra["fence_cause"] == "host_unreachable"
            assert (await store.fetch_session("hostb", "child"))["status"] == "open"
            assert await store.get_deferred_reap("hostb:child") is None
            assert tmux.kills == 0
        finally:
            store.stop()
    asyncio.run(go())
