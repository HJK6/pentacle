"""A seat reopened on the same transcript must not replay its history as new.

Event de-duplication is keyed by the seat's lifecycle (`session_created_at`).
A resume reopens the row with a new lifecycle, and ingest re-reads the
transcript from the start. Records an earlier lifecycle of the same stream
already recorded are kept for the new lifecycle's history, but they are not
live events: no `chat.event` frame and no mirror publication. That holds also
after retention moved the earlier lifecycle's records to the archive.
"""

import asyncio
from contextlib import closing
import json
import os
import shutil
import sqlite3
import time

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from ingest import _identity_key, append_ingested_event
from main import assemble_retention
import retention
from store import Store
import store_capacity_retry
from mirror_fixtures import _file_db_dir, file_db  # noqa: F401
from test_assistant_prose_mirror import _operator_trigger
from test_codex_capacity_retry import SID as CODEX_SEAT, Harness
from test_retention import cfg
from v2_runtime import iso_now

ASSISTANT = "fixture-chat:assistant"
ROOT = "fixture-root:visible"
SEAT = "fixture-root:worker"


def _config(generation: str) -> AssistantCompositeConfig:
    return AssistantCompositeConfig.from_env({
        "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
        "PENTACLE_ASSISTANT_STRICT_PUBLICATION": "0",
        "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": ASSISTANT,
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": generation,
    })


def _event(text: str, message_id: str) -> dict:
    return {"stream_id": ROOT, "provider": "claude", "kind": "ASSIST_TEXT", "text": text,
            "timestamp": "2026-10-07T13:05:00.000Z",
            "raw": {"source_session_identity": "fixture-session", "message_id": message_id}}


async def _open(store: Store, pane_pid: str) -> tuple[dict, str]:
    row = await store.open_session("fixture-root", "visible", provider="claude", pane_pid=pane_pid,
                                   claude_session_id="11111111-2222-4333-8444-555555555555")
    composite = AssistantComposite(store, config=_config(row["session_generation"]))
    await composite.ensure_projection()
    try:
        # Each lifecycle needs an admitted operator input so replay suppression,
        # rather than unknown-trigger suppression, controls its mirror oracle.
        seq = await _operator_trigger(store, composite,
            identity="resume-operator-" + pane_pid, pane_pid=pane_pid)
        operator_wire = next(event["text"] for event in await store.fetch_session_event_tail(ROOT, limit=50)
                             if event["daemon_seq"] == seq)
    finally:
        await composite.stop()
    return await store.fetch_open_session_lifecycle(ROOT, pane_pid=pane_pid), operator_wire


async def _mirrored(store: Store) -> list[str]:
    return [e["text"] for e in await store.fetch_session_event_tail(ASSISTANT, limit=50)
            if e["kind"] == "ASSIST_TEXT"]


def test_resumed_seat_rereads_history_silently_and_new_records_are_live():
    async def _go():
        store = Store(file_db())
        store.start()
        try:
            frames: list[dict] = []

            async def broadcast(frame):
                frames.append(frame)

            first, _ = await _open(store, "4242")
            old = _event("Earlier front-desk answer", "m-1")
            assert await append_ingested_event(store, broadcast, old, recent_limit=50, lifecycle=first)
            assert await _mirrored(store) == ["Earlier front-desk answer"]
            live_before = len(frames)
            assert live_before >= 1

            # Resume: the same stream and transcript, a new lifecycle.
            await asyncio.sleep(1.1)  # the row's created_at has one-second resolution here
            second, operator_wire = await _open(store, "4343")
            assert second["session_created_at"] != first["session_created_at"]
            assert second["generation"] != first["generation"]

            replayed = await append_ingested_event(store, broadcast, old, recent_limit=50, lifecycle=second)
            assert replayed is None, "a record an earlier lifecycle recorded is not a new event"
            assert len(frames) == live_before, "no live frame for re-read history"
            assert await _mirrored(store) == ["Earlier front-desk answer"], "no second mirror publication"
            # The new lifecycle still has its history.
            history = [e["text"] for e in await store.fetch_session_event_tail(ROOT, limit=50)]
            assert history == [operator_wire, "Earlier front-desk answer"]

            fresh = _event("First answer after the resume", "m-2")
            assert await append_ingested_event(store, broadcast, fresh, recent_limit=50, lifecycle=second)
            assert len(frames) > live_before
            assert await _mirrored(store) == ["Earlier front-desk answer", "First answer after the resume"]
            assert [e["text"] for e in await store.fetch_session_event_tail(ROOT, limit=50)] == [
                operator_wire, "Earlier front-desk answer", "First answer after the resume"]
            # Re-reading within the same lifecycle stays a plain duplicate.
            assert await append_ingested_event(store, broadcast, fresh, recent_limit=50, lifecycle=second) is None
        finally:
            store.stop()

    asyncio.run(_go())


def test_same_stream_name_with_other_records_is_not_treated_as_replay():
    """A different conversation under the same stream name has other identities."""
    async def _go():
        store = Store(file_db())
        store.start()
        try:
            async def broadcast(frame):
                return None

            first, _ = await _open(store, "4242")
            assert await append_ingested_event(store, broadcast, _event("old", "m-1"), recent_limit=50, lifecycle=first)
            await asyncio.sleep(1.1)
            second, _ = await _open(store, "4343")
            assert second["session_created_at"] != first["session_created_at"]
            assert await append_ingested_event(store, broadcast, _event("old", "m-other"), recent_limit=50,
                                               lifecycle=second)
            assert await _mirrored(store) == ["old", "old"]
        finally:
            store.stop()

    asyncio.run(_go())


async def _seat(store: Store, life: int, name: str = "worker") -> dict:
    """Open the plain seat's lifecycle number `life`."""
    await store.open_session("fixture-root", name, provider="claude", pane_pid=str(4000 + life),
                             created_at=f"2026-10-0{life}T00:00:00Z")
    return await store.fetch_open_session_lifecycle(f"fixture-root:{name}", pane_pid=str(4000 + life))


def _said(*message_ids: str, stream_id: str = SEAT) -> list[dict]:
    return [{**_event("text of " + message_id, message_id), "stream_id": stream_id} for message_id in message_ids]


async def _read(store: Store, lifecycle: dict, events: list[dict]) -> list:
    """Ingest one batch; a record that is not new yields None."""
    return await store.append_session_events_lifecycle_cas([
        {"stream_id": event["stream_id"], "event": event, "identity": _identity_key(event), "lifecycle": lifecycle}
        for event in events], limit=5000)


@pytest.fixture
def replay_check_only(monkeypatch):
    """Leave out the lookup of the sent message (`tell_proof.send_proofs`).

    On the real path it follows each committed append and reads the archive
    through the Store connection. It raises when the archive is unusable, and its
    attachment blocks a pass's next archive commit. Both are older than the replay
    check. So a test with this fixture shows that the check neither stops an append
    nor locks the archive, not that ingest as a whole does neither.
    """
    async def nothing(_store, _event):
        return None

    monkeypatch.setattr(Store, "_reconcile_ingested_tell", nothing)


async def _close(store: Store, stream_id: str) -> None:
    assert await store.mark_closed(*stream_id.split(":"), closed_at=iso_now(), pane_status="pane_dead")


async def _close_and_archive(store: Store, stream_id: str) -> None:
    await _close(store, stream_id)
    await assemble_retention(store, cfg()).run_pass()
    assert await store.submit(lambda conn: conn.execute(
        "SELECT count(*) FROM session_event_tail WHERE stream_id=?", (stream_id,)).fetchone()[0]) == 0


def _archive_of(store: Store):
    return retention.default_archive_path(store.path)


def _run(body) -> None:
    async def _go():
        store = Store(file_db())
        store.start()
        try:
            await body(store)
        finally:
            store.stop()

    asyncio.run(_go())


def test_archived_history_is_reread_silently_and_new_records_are_live():
    async def body(store):
        frames: list[dict] = []

        async def broadcast(frame):
            frames.append(frame)

        first, _ = await _open(store, "4242")
        old = _event("Earlier front-desk answer", "m-1")
        assert await append_ingested_event(store, broadcast, old, recent_limit=50, lifecycle=first)
        live_before = len(frames)
        await _close_and_archive(store, ROOT)

        await asyncio.sleep(1.1)  # the row's created_at has one-second resolution here
        second, operator_wire = await _open(store, "4343")
        assert second["session_created_at"] != first["session_created_at"]
        replayed = await append_ingested_event(store, broadcast, old, recent_limit=50, lifecycle=second)
        assert replayed is None, "a record in the archive is not a new event"
        assert len(frames) == live_before, "no live frame for archived history"
        assert await _mirrored(store) == ["Earlier front-desk answer"], "no second mirror publication"

        fresh = _event("First answer after the resume", "m-2")
        assert await append_ingested_event(store, broadcast, fresh, recent_limit=50, lifecycle=second)
        assert len(frames) > live_before
        assert await _mirrored(store) == ["Earlier front-desk answer", "First answer after the resume"]
        assert [e["text"] for e in await store.fetch_session_event_tail(ROOT, limit=50)] == [
            operator_wire, "Earlier front-desk answer", "First answer after the resume"]

    _run(body)


def test_an_archived_overload_error_types_no_continue():
    async def _go():
        h = Harness(file_db())
        try:
            await h.open()
            old = await h.error("turn-1")
            assert (await h.state())["state"] == "waiting"
            await _close_and_archive(h.store, CODEX_SEAT)

            await asyncio.sleep(1.1)
            await h.store.open_session(
                *CODEX_SEAT.split(":"), provider="codex", pane_pid="8123", pane_status="pane_alive",
                bootstrap_state="ready", observer_binding={"generation": "resumed", "pane_pid": "8123"},
                session_generation="resumed")
            await h.open(reopen=True)
            replayed = await h.append(old)
            h.now += 2 * store_capacity_retry.WAIT_S
            await h.controller.tick()
            assert h.tmux.pastes == [], "a resumed seat must not go on with old work"
            assert replayed == [None]

            # An overload error of the resumed chat itself is still answered.
            await h.error("turn-2")
            await h.due()
            assert h.tmux.pastes == ["continue"]
        finally:
            h.close()

    asyncio.run(_go())


@pytest.mark.parametrize("stage", ["archive_precommit", "archive_committed", "hot_deleted"])
def test_a_record_is_recognised_in_every_phase_of_its_move(monkeypatch, stage):
    """In the live table only, in both files, in the archive only."""
    async def body(store):
        old = _said("m-1", "m-2", "m-3")
        assert all(await _read(store, await _seat(store, 1), old))
        await _close(store, SEAT)

        def stop(reached, table, _rows):
            if (reached, table) == (stage, retention.EVENT_TABLE):
                raise RuntimeError("retention stopped here")

        with monkeypatch.context() as patch:
            patch.setattr(retention, "history_checkpoint", stop)
            with pytest.raises(RuntimeError, match="retention stopped here"):
                await assemble_retention(store, cfg()).run_pass()

        second = await _seat(store, 2)
        assert await _read(store, second, old) == [None, None, None]
        assert all(await _read(store, second, _said("m-4")))
        await _close_and_archive(store, SEAT)

    _run(body)


def test_rereading_between_two_batches_does_not_hinder_retention(replay_check_only):
    """The replay check must leave no lock on the archive: retention commits to it next."""
    async def body(store):
        old = _said(*(f"m-{i}" for i in range(60)))
        await _read(store, await _seat(store, 1), old)
        await _close_and_archive(store, SEAT)
        second = await _seat(store, 2)
        other = "fixture-root:other"
        await _read(store, await _seat(store, 1, "other"), _said(*(f"o-{i}" for i in range(8)), stream_id=other))
        await _close(store, other)

        job = assemble_retention(store, cfg(batch_size=1, tail_keep=1000))
        submit, replayed = job._submit, []

        async def then_reread(fn):
            result = await submit(fn)
            if old:
                replayed.extend(await _read(store, second, [old.pop()]))
            return result

        job._submit = then_reread
        assert (await job.run_pass()).events_moved == 8
        assert len(replayed) > 8 and set(replayed) == {None}

    _run(body)


def _without(archive, outage: str):
    """Break the archive in one way; return the repair."""
    def change(sql):
        with closing(sqlite3.connect(archive)) as db, db:
            db.execute(sql)

    if outage == "missing":
        away = archive.with_suffix(".away")
        os.replace(archive, away)
        return lambda: os.replace(away, archive)
    if outage == "unindexed":
        with closing(sqlite3.connect(archive)) as db:
            ddl = db.execute("SELECT sql FROM sqlite_master WHERE name=?",
                             (retention.ARCHIVE_IDENTITY_INDEX,)).fetchone()[0]
        change(f"DROP INDEX {retention.ARCHIVE_IDENTITY_INDEX}")
        return lambda: change(ddl)
    with closing(sqlite3.connect(archive)) as db:
        pair = db.execute("SELECT pair_id FROM v2_receipt_route_archive").fetchone()[0]
    change("UPDATE v2_receipt_route_archive SET pair_id='another-database'")
    return lambda: change(f"UPDATE v2_receipt_route_archive SET pair_id='{pair}'")


@pytest.mark.parametrize("outage", ["missing", "unindexed", "foreign"])
def test_an_unusable_archive_costs_one_log_line_and_no_record(caplog, replay_check_only, outage):
    async def body(store):
        old = _said("m-1", "m-2")
        assert all(await _read(store, await _seat(store, 1), old))
        await _close_and_archive(store, SEAT)
        second = await _seat(store, 2)
        repair = _without(_archive_of(store), outage)

        # The history repeats, as it did before the archive was looked at.
        assert all(await _read(store, second, [old[0], *_said("m-3")]))
        assert all(await _read(store, second, _said("m-4")))
        stored = await store.submit(lambda conn: [json.loads(row[0])["text"] for row in conn.execute(
            "SELECT event_json FROM session_event_tail WHERE stream_id=? ORDER BY event_id", (SEAT,))])
        assert stored == ["text of m-1", "text of m-3", "text of m-4"]
        lines = [entry for entry in caplog.records if "archived events unavailable" in entry.getMessage()]
        assert len(lines) == 1, "one line per outage, not per record or batch"

        repair()
        assert await _read(store, second, [old[1]]) == [None], "the outage must not be remembered"

    _run(body)


def test_stored_row_replay_check_recovers_on_the_next_read():
    """Routing rechecks a stored record outside either append transaction."""
    async def body(store):
        old = _said("m-1")
        await _read(store, await _seat(store, 1), old)
        await _close_and_archive(store, SEAT)
        resumed = await _seat(store, 2)
        await _read(store, resumed, [*old, *_said("m-2")])
        created = resumed["session_created_at"]
        old_id, new_id = await store.submit(lambda conn: [row[0] for row in conn.execute(
            "SELECT event_id FROM session_event_tail WHERE stream_id=? AND session_created_at=? ORDER BY event_id",
            (SEAT, created))])

        async def replayed(event_id):
            return await store.submit(lambda conn: store.recorded_in_other_run_conn(conn, SEAT, created, event_id))

        restore = _without(_archive_of(store), "missing")
        try:
            assert not await replayed(old_id)
        finally:
            restore()
        assert await replayed(old_id)
        assert not await replayed(new_id)

    _run(body)


def test_an_older_copy_of_the_archive_hides_no_new_record():
    """Only what retention moved after the copy was made repeats."""
    async def body(store):
        archive = _archive_of(store)
        kept, lost = _said("m-1"), _said("m-2")
        assert all(await _read(store, await _seat(store, 1), kept))
        await _close_and_archive(store, SEAT)
        shutil.copy(archive, archive.with_suffix(".older"))
        assert all(await _read(store, await _seat(store, 2), lost))
        await _close_and_archive(store, SEAT)
        third = await _seat(store, 3)
        os.replace(archive.with_suffix(".older"), archive)

        known, repeated, new = await _read(store, third, [*kept, *lost, *_said("m-3")])
        assert known is None and repeated and new

    _run(body)


def test_the_archive_is_opened_only_when_a_record_could_be_in_it(monkeypatch):
    async def body(store):
        old = _said("m-1", "m-2", "m-3")
        await _read(store, await _seat(store, 1), old)
        await _close_and_archive(store, SEAT)
        opened, open_archive = [], retention.ArchivedEvents._open
        monkeypatch.setattr(retention.ArchivedEvents, "_open",
                            staticmethod(lambda *pair: opened.append(pair) or open_archive(*pair)))

        # A seat without an earlier lifecycle asks once, for its lifecycles.
        ordinary = await _seat(store, 1, "ordinary")
        for message_id in ("n-1", "n-2", "n-3"):
            assert all(await _read(store, ordinary, _said(message_id, stream_id="fixture-root:ordinary")))
        assert len(opened) == 1

        # A resumed seat opens it once per batch, not per record.
        assert await _read(store, await _seat(store, 2), old) == [None, None, None]
        assert len(opened) == 2

    _run(body)


def test_the_archive_is_searched_by_its_identity_index_only():
    async def body(store):
        await _read(store, await _seat(store, 1), _said("m-1"))
        await _close_and_archive(store, SEAT)
        with closing(sqlite3.connect(_archive_of(store))) as db:
            for sql, parameters in ((retention.ARCHIVED_LIFECYCLES, (SEAT,)),
                                    (retention.ARCHIVED_EVENT, (SEAT, "2026-10-01T00:00:00Z", "identity"))):
                steps = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, parameters)
                         if "session_event_tail" in row[3]]
                assert steps and all(step.startswith("SEARCH session_event_tail USING COVERING INDEX "
                                                     + retention.ARCHIVE_IDENTITY_INDEX) for step in steps), steps
            assert "(stream_id=? AND session_created_at=? AND identity=?)" in steps[0]

    _run(body)


def test_a_long_chat_is_read_again_within_a_bounded_time():
    """Against four archived lifecycles of 10000 records each, beside a seat without a past.

    Codex and satellite records arrive in batches of up to 500, local Claude
    records in a transaction each.
    """
    async def body(store):
        old = _said(*(f"m-{i}" for i in range(350)))
        new = _said(*(f"n-{i}" for i in range(350)))
        await _read(store, await _seat(store, 5), old)
        await _close_and_archive(store, SEAT)
        with closing(sqlite3.connect(_archive_of(store))) as db, db:
            db.executemany(
                "INSERT INTO session_event_tail (event_id,stream_id,session_created_at,event_key,event_json,"
                "event_ts,recorded_at,identity) VALUES (?,?,?,?,?,?,?,?)",
                ((1_000_000 + n, SEAT, f"2026-10-0{1 + n % 4}T00:00:00Z", f"key-{n}", '{"text":"' + "x" * 1000 + '"}',
                  "2026-10-01T00:00:00Z", 0.0, f"identity-{n}") for n in range(40_000)))

        async def read_again(kind, lifecycle, stream_id):
            known, fresh = ([{**event, "stream_id": stream_id} for event in events] for events in (old, new))
            started = time.perf_counter()
            batch = await _read(store, lifecycle, [*known[:250], *fresh[:250]])
            after_batch = time.perf_counter()
            single = [(await _read(store, lifecycle, [event]))[0] for event in [*known[250:], *fresh[250:]]]
            after_single = time.perf_counter()
            print(f"{kind}: batch_of_500_ms={(after_batch - started) * 1000:.1f} "
                  f"one_record_ms={(after_single - after_batch) * 1000 / len(single):.2f}")
            assert after_batch - started < 5, "one batch held the writer too long"
            assert after_single - after_batch < 5
            return batch, single

        await read_again("ordinary", await _seat(store, 1, "ordinary"), "fixture-root:ordinary")
        batch, single = await read_again("resumed", await _seat(store, 6), SEAT)
        assert batch[:250] == [None] * 250 and all(batch[250:])
        assert single[:100] == [None] * 100 and all(single[100:])

    _run(body)
