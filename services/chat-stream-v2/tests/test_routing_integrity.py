"""R25 alert-only regressions for daemon-v2 routing integrity."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

from routing_integrity import RoutingIntegrity
from server import Server
from store import Store


HOST = "hosta"
NAME = "codex-routing"



def test_unpark_is_retired_without_token_verification() -> None:
    assert not hasattr(RoutingIntegrity, "unpark")
    assert not Server._token_auth_requested({"type": "unpark"})


def test_fresh_routing_episode_schema_has_no_park_or_ack_columns_or_api(tmp_path) -> None:
    async def run() -> None:
        store = Store(str(tmp_path / "schema.db"))
        store.start()
        try:
            columns = await store.submit(
                lambda conn: {row[1] for row in conn.execute("PRAGMA table_info(v2_routing_integrity)")}
            )
            assert {
                "parked", "parked_by", "acknowledged_at", "acknowledged_by",
                "acknowledgement_reason",
            }.isdisjoint(columns)
            assert not hasattr(store, "acknowledge_routing_integrity")
        finally:
            store.stop()

    asyncio.run(run())


def test_historical_routing_ack_columns_remain_readable_without_startup_migration(tmp_path) -> None:
    async def run() -> None:
        database = tmp_path / "historical-routing.db"
        original = Store(str(database))
        original.start()
        original.stop()
        with sqlite3.connect(database) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(v2_routing_integrity)")}
            for column in ("acknowledged_by", "acknowledgement_reason"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE v2_routing_integrity ADD COLUMN {column} TEXT")

        reopened = Store(str(database))
        reopened.start()
        try:
            columns = await reopened.submit(
                lambda conn: {row[1] for row in conn.execute("PRAGMA table_info(v2_routing_integrity)")}
            )
            assert {"acknowledged_by", "acknowledgement_reason"}.issubset(columns)
            assert await reopened.routing_integrity_episode(f"{HOST}:{NAME}") is None
        finally:
            reopened.stop()

    asyncio.run(run())


# Saved-position journeys (design §3c, review amendment 4). Each journey drives
# the real append verbs: local ingest's `append_ingested_event` and the remote
# `EventPush.handle_push`. Faults are SQLite triggers on the Store's writer, so
# the routing write itself fails or races without patching the observer.
from ingest import append_ingested_event  # noqa: E402
from sessions import Sessions  # noqa: E402
from main import assemble_sessions
from test_event_push import _push, _sink  # noqa: E402

SONNET = ("claude-sonnet-4-8", "low")


async def _broadcast(_frame: dict) -> None:
    return None


async def _claude(tmp_path, name: str = "claude-routing", **fields):
    store = Store(str(tmp_path / "positions.db"))
    store.start()
    sessions = assemble_sessions(store, local_host=HOST)
    await sessions.open(
        HOST, name, provider="claude", requested_model="claude-opus-4-8",
        requested_effort="high", pane_status="pane_alive", **fields,
    )
    return store, sessions


def _assist(uuid: str, tuple_value: tuple[str, str], *, name: str = "claude-routing") -> dict:
    return {
        "stream_id": f"{HOST}:{name}", "provider": "claude", "kind": "ASSIST_TEXT",
        "text": uuid, "timestamp": "2026-11-29T05:00:00Z",
        "raw": {"jsonl_record_uuid": uuid, "jsonl_event_index": 1,
                "model": tuple_value[0], "effort": tuple_value[1]},
    }


async def _local(store, routing, event: dict) -> int | None:
    return await append_ingested_event(store, _broadcast, event, recent_limit=500,
                                       routing_integrity=routing)


async def _effective(store, name: str = "claude-routing") -> tuple[str, str]:
    row = await store.fetch_session(HOST, name)
    return row["effective_model"], row["effective_effort"]


async def _positions(store, name: str = "claude-routing") -> list[tuple[str, int]]:
    return await store.submit(lambda conn: [tuple(row) for row in conn.execute(
        "SELECT session_created_at, position FROM v2_hook_positions"
        " WHERE consumer='routing_integrity' AND stream_id=? ORDER BY position",
        (f"{HOST}:{name}",),
    )])


async def _seq(store, uuid: str, name: str = "claude-routing") -> int:
    return await store.submit(lambda conn: conn.execute(
        "SELECT event_id FROM session_event_tail WHERE stream_id=?"
        " AND json_extract(event_json, '$.text')=?",
        (f"{HOST}:{name}", uuid),
    ).fetchone()[0])


async def _fail_routing_writes(store) -> None:
    await store.submit(lambda conn: conn.execute(
        "CREATE TEMP TRIGGER fail_routing BEFORE UPDATE OF effective_model ON sessions"
        " BEGIN SELECT RAISE(ABORT, 'injected routing write failure'); END"))


async def _heal_routing_writes(store) -> None:
    await store.submit(lambda conn: conn.execute("DROP TRIGGER fail_routing"))


async def _drift_audits(store, name: str = "claude-routing") -> int:
    return await store.submit(lambda conn: conn.execute(
        "SELECT COUNT(*) FROM v2_routing_integrity_audit WHERE stream_id=?"
        " AND event_type='routing_drift'", (f"{HOST}:{name}",)).fetchone()[0])


def test_crash_after_append_keeps_old_position_until_replay_completes_it(tmp_path) -> None:
    async def run() -> None:
        store, sessions = await _claude(tmp_path)
        try:
            routing = RoutingIntegrity(store, sessions)
            first = await _local(store, routing, _assist("crash-1", ("claude-opus-4-8", "high")))
            birth = (await store.fetch_session(HOST, "claude-routing"))["created_at"]
            assert await _positions(store) == [(birth, first)]

            # The append commits, then the daemon dies before the observation.
            crashed = await _local(store, None, _assist("crash-2", SONNET))
            assert crashed is not None
            assert await _positions(store) == [(birth, first)]
            assert await _effective(store) == ("claude-opus-4-8", "high")

            # Replay after restart: a new observer, the duplicate append.
            restarted = RoutingIntegrity(store, sessions)
            assert await _local(store, restarted, _assist("crash-2", SONNET)) is None
            assert await _effective(store) == SONNET
            assert (await store.routing_integrity_episode(f"{HOST}:claude-routing")) is not None
            assert await _positions(store) == [(birth, crashed)]
        finally:
            store.stop()

    asyncio.run(run())


def test_failed_routing_write_does_not_suppress_the_same_tuple(tmp_path) -> None:
    async def run() -> None:
        store, sessions = await _claude(tmp_path)
        try:
            routing = RoutingIntegrity(store, sessions)
            await _local(store, routing, _assist("ok-1", ("claude-opus-4-8", "high")))
            await _fail_routing_writes(store)
            failed: list[str] = []
            await append_ingested_event(store, _broadcast, _assist("fail-1", SONNET), recent_limit=500,
                                        routing_integrity=routing, on_incomplete=failed.append)
            assert failed == ["routing_observation"]
            assert await _effective(store) == ("claude-opus-4-8", "high")
            await _heal_routing_writes(store)

            later = await _local(store, routing, _assist("fail-2", SONNET))
            assert await _effective(store) == SONNET
            birth = (await store.fetch_session(HOST, "claude-routing"))["created_at"]
            assert await _positions(store) == [(birth, later)]
        finally:
            store.stop()

    asyncio.run(run())


def test_replaced_generation_inherits_neither_position_nor_dedup(tmp_path) -> None:
    async def run() -> None:
        store, sessions = await _claude(tmp_path, created_at="2026-11-29T01:00:00Z")
        try:
            routing = RoutingIntegrity(store, sessions)
            old = await _local(store, routing, _assist("gen-1", SONNET))
            assert await _effective(store) == SONNET
            await sessions.close(HOST, "claude-routing", "replaced", operator_confirm=True)
            await sessions.open(
                HOST, "claude-routing", provider="claude", requested_model="claude-opus-4-8",
                requested_effort="high", pane_status="pane_alive",
            )
            reopened = await store.fetch_session(HOST, "claude-routing")
            assert reopened["created_at"] != "2026-11-29T01:00:00Z"
            assert reopened["effective_model"] in (None, "")

            new = await _local(store, routing, _assist("gen-2", SONNET))
            assert await _effective(store) == SONNET
            assert sorted(await _positions(store)) == sorted([
                ("2026-11-29T01:00:00Z", old), (reopened["created_at"], new),
            ])
        finally:
            store.stop()

    asyncio.run(run())


def test_local_replay_and_remote_resend_converge_on_one_outcome(tmp_path) -> None:
    async def run() -> None:
        store, sessions = await _claude(tmp_path, name="claude-local")
        await sessions.open(
            HOST, "claude-remote", provider="claude", requested_model="claude-opus-4-8",
            requested_effort="high", pane_status="pane_alive",
        )
        try:
            routing = RoutingIntegrity(store, sessions)
            push, _casts, _ = _sink(store, routing_integrity=routing)
            local = _assist("replay-local", SONNET, name="claude-local")
            remote = _assist("replay-remote", SONNET, name="claude-remote")
            await _fail_routing_writes(store)
            await _local(store, routing, local)
            assert (await push.handle_push(_push(push, [remote], host=HOST)))["inserted"] == 1
            await _heal_routing_writes(store)

            for _ in range(2):
                # Local ingest resumes from its saved byte offset and re-appends;
                # the satellite resends after its accepted duplicate.
                assert await _local(store, routing, local) is None
                assert (await push.handle_push(_push(push, [remote], host=HOST)))["inserted"] == 0
            for name, uuid in (("claude-local", "replay-local"), ("claude-remote", "replay-remote")):
                assert await _effective(store, name) == SONNET
                assert await _drift_audits(store, name) == 1
                birth = (await store.fetch_session(HOST, name))["created_at"]
                assert await _positions(store, name) == [(birth, await _seq(store, uuid, name))]
        finally:
            store.stop()

    asyncio.run(run())


def test_page_racing_a_later_append_commits_only_what_it_read(tmp_path) -> None:
    async def run() -> None:
        store, sessions = await _claude(tmp_path)
        try:
            routing = RoutingIntegrity(store, sessions)
            sid = f"{HOST}:claude-routing"
            birth = (await store.fetch_session(HOST, "claude-routing"))["created_at"]
            late = json.dumps(_assist("race-late", ("claude-haiku-4-8", "medium")))
            # The later row lands inside the transaction that commits the page.
            await store.submit(lambda conn: conn.execute(
                "CREATE TEMP TRIGGER late_append AFTER UPDATE OF effective_model ON sessions"
                " WHEN NEW.effective_model='claude-sonnet-4-8' BEGIN"
                " INSERT OR IGNORE INTO session_event_tail"
                "(stream_id, session_created_at, event_key, event_json, recorded_at)"
                f" VALUES ({_sql(sid)}, {_sql(birth)}, 'race-late', {_sql(late)}, 0); END"))
            page = await _local(store, routing, _assist("race-page", SONNET))
            assert await _effective(store) == SONNET
            assert await _seq(store, "race-late") > page
            assert await _positions(store) == [(birth, page)]

            # Any later observation of the stream processes the later row.
            await _local(store, routing, _assist("race-page", SONNET))
            assert await _effective(store) == ("claude-haiku-4-8", "medium")
            assert await _positions(store) == [(birth, await _seq(store, "race-late"))]
        finally:
            store.stop()

    asyncio.run(run())


def _sql(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def test_conflicting_position_writer_rolls_back_and_rereads(tmp_path) -> None:
    async def run() -> None:
        store, sessions = await _claude(tmp_path)
        try:
            calls: list[str] = []

            def second_writer(_stream_id: str, _generation: str) -> bool:
                # Called off the writer, between the page snapshot and its commit.
                calls.append(_stream_id)
                if len(calls) == 1:
                    other = sqlite3.connect(tmp_path / "positions.db")
                    with other:
                        other.execute("UPDATE v2_hook_positions SET revision=revision+1")
                    other.close()
                return False

            routing = RoutingIntegrity(store, sessions, assistant_backend_binding=second_writer)
            await _local(store, routing, _assist("conflict-1", ("claude-opus-4-8", "high")))
            await store.submit(lambda conn: conn.executescript(
                "CREATE TEMP TABLE routing_writes(model TEXT);"
                "CREATE TEMP TRIGGER count_routing_writes AFTER UPDATE OF effective_model ON sessions"
                " BEGIN INSERT INTO routing_writes VALUES (NEW.effective_model); END;"))
            event = _assist("conflict-2", SONNET)
            event["raw"]["usage"] = {"input_tokens": 1000, "output_tokens": 10}
            event["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
            later = await _local(store, routing, event)

            assert len(calls) == 3  # derive, re-derive after the conflict, then effects
            assert await store.submit(lambda conn: [row[0] for row in conn.execute(
                "SELECT model FROM routing_writes")]) == ["claude-sonnet-4-8"]
            assert await _effective(store) == SONNET
            assert (await store.fetch_session(HOST, "claude-routing"))["context_tokens"] == 1010
            birth = (await store.fetch_session(HOST, "claude-routing"))["created_at"]
            assert await _positions(store) == [(birth, later)]
            assert await store.submit(lambda conn: conn.execute(
                "SELECT revision FROM v2_hook_positions").fetchone()[0]) == 3
        finally:
            store.stop()

    asyncio.run(run())


class _Notify:
    def __init__(self, *, fail: bool) -> None:
        self.fail, self.sent = fail, []

    async def create_internal_notification(self, **fields) -> None:
        if self.fail:
            raise RuntimeError("injected notice failure")
        self.sent.append(fields["dedup_key"])


def test_restart_after_commit_before_notice_sends_it_on_replay(tmp_path) -> None:
    async def run() -> None:
        store, sessions = await _claude(tmp_path)
        try:
            sid = f"{HOST}:claude-routing"
            event = _assist("notice-1", SONNET)
            incomplete: list[str] = []
            seq = await append_ingested_event(
                store, _broadcast, event, recent_limit=500, on_incomplete=incomplete.append,
                routing_integrity=RoutingIntegrity(store, sessions, notify=_Notify(fail=True)))
            assert incomplete == ["routing_notification"]
            episode = await store.routing_integrity_episode(sid)
            assert episode is not None and episode["notified_at"] is None
            birth = (await store.fetch_session(HOST, "claude-routing"))["created_at"]
            assert await _positions(store) == [(birth, seq)]

            # Restart: a new observer; the replayed duplicate append wakes the stream.
            notify = _Notify(fail=False)
            restarted = RoutingIntegrity(store, sessions, notify=notify)
            assert await _local(store, restarted, event) is None
            assert notify.sent == [f"routing_integrity:{episode['episode_id']}"]
            assert (await store.routing_integrity_episode(sid))["notified_at"] is not None
            await _local(store, restarted, event)
            assert len(notify.sent) == 1
        finally:
            store.stop()

    asyncio.run(run())
