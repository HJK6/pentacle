"""History pages keep their delivery lookup until a delivery change commits."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

import store as store_module
from store import Store
from test_read_projection_deliveries import BIRTH, corpus
from test_receipt_route_retention import append

STREAM = "host-a:proof"
PAGES, PAGE = 8, 8
pytestmark = pytest.mark.asyncio


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "history.db"
    store = Store(str(path))
    store.start()
    try:
        yield store
    finally:
        assert store.stop(timeout=60)


async def seed(store):
    """The mixed proof corpus, padded with peer tells to 64 events, plus other targets."""
    await append(store)  # The first receipt pairs the history archive, so pages use the history reader.
    assert store._history_binding is not None
    await corpus(store)

    def write(conn):
        for i in range(PAGES * PAGE - 10):
            text = f"[from host-b:sender] [tell:pad-{i}]\npadding {i}"
            event = {"kind": "TELL", "stream_id": STREAM, "text": text, "timestamp": BIRTH,
                     "raw": {"peer_wire_text": text, "sender": "host-b:sender", "peer_payload": i},
                     "message_envelope": {"kind": "peer_delivery"}}
            seq = conn.execute(
                "INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,event_ts,recorded_at)"
                " VALUES(?,?,?,?,?,?)", (STREAM, BIRTH, f"pad-{i}", json.dumps(event), BIRTH, 1.0)).lastrowid
            delivery = {"tell_id": f"pad-{i}", "to_stream_id": STREAM, "text": text, "proof_generation": "gen",
                        "proof_session_created_at": BIRTH, "proof_watermark": 0,
                        "proof_watermark_state": "reachable", "request_payload_hash": f"pad-{i}",
                        "sender_kind": "peer", "sender_verified": True, "from_stream_id": "host-b:sender",
                        "sender_generation": "sender-gen", "proof_event_id": seq}
            conn.execute("INSERT INTO v2_tell_deliveries VALUES(?,?,1)",
                         (f"pad-{i}", json.dumps({"payload_digest": f"pad-{i}", "delivery": delivery})))
        conn.executemany("INSERT INTO v2_tell_deliveries VALUES(?,?,1)", (
            (f"other-{i}", json.dumps({"delivery": {"to_stream_id": f"host-c:seat-{i % 5}", "text": f"other {i}"}}))
            for i in range(200)))
        conn.commit()
    await store.submit(write)


class Builds:
    """Counts delivery-table scans on the history reader."""

    def __init__(self):
        self.statements = []

    def __int__(self):
        return sum(sql.startswith("SELECT tell_id,reply,json_extract") for sql in self.statements)


async def trace(store):
    builds = Builds()
    def install(conn):
        conn.set_trace_callback(builds.statements.append)
        return conn.history_reader
    assert await store.read_history(install) is True
    return builds


async def page(store, before=None):
    return await store.fetch_session_event_page(STREAM, before_daemon_seq=before, limit=PAGE, history=True)


async def fresh(store, before=None):
    """The same page from a lookup built for this read alone."""
    await store.read_history(lambda conn: setattr(conn, "projection_version", None))
    return await page(store, before)


async def walk(store, between=None):
    pages, before = [], None
    for index in range(PAGES):
        if index and between is not None:
            await between()
        rows = await page(store, before)
        pages.append(rows)
        before = rows[0]["daemon_seq"]
    return pages


def dumps(value):
    return json.dumps(value, sort_keys=True)


async def unrelated(store):
    await store.put("unrelated", str(asyncio.get_running_loop().time()))


async def write(store, sql, params=(), *, rollback=False):
    def op(conn):
        conn.execute(sql, params)
        (conn.rollback if rollback else conn.commit)()
    await store.submit(op)


def external(store, sql, params=()):
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute(sql, params)


async def revision(store):
    return await store.submit(lambda conn: conn.execute(
        "SELECT revision FROM v2_tell_delivery_revision WHERE singleton=1").fetchone()[0])


async def test_unrelated_commits_between_pages_scan_deliveries_once(db):
    await seed(db)
    builds = await trace(db)
    data_versions = []

    async def between():
        before = await db.read_history(lambda c: c.execute("PRAGMA main.data_version").fetchone()[0])
        await unrelated(db)
        data_versions.append((before, await db.read_history(
            lambda c: c.execute("PRAGMA main.data_version").fetchone()[0])))

    pages = await walk(db, between)
    assert sum(map(len, pages)) == PAGES * PAGE
    assert len(data_versions) == PAGES - 1 and all(a != b for a, b in data_versions)  # Each commit is seen.
    assert int(builds) == 1
    assert dumps(pages) == dumps([await fresh(db, rows[-1]["daemon_seq"] + 1) for rows in pages])


@pytest.mark.parametrize("change", ["insert", "update", "delete"])
async def test_each_delivery_change_drops_the_lookup(db, change):
    await seed(db)
    builds = await trace(db)
    await page(db)
    start = await revision(db)
    sql = {"insert": ("INSERT INTO v2_tell_deliveries VALUES('added','{}',1)", ()),
           "update": ("UPDATE v2_tell_deliveries SET reply=? WHERE tell_id='other-1'", ('{"delivery":{}}',)),
           "delete": ("DELETE FROM v2_tell_deliveries WHERE tell_id='peer'", ())}[change]
    await write(db, *sql)
    assert await revision(db) != start
    shared = await page(db)
    assert int(builds) == 2
    assert dumps(shared) == dumps(await fresh(db))


@pytest.mark.parametrize("change", ["insert", "delete"])
async def test_rolled_back_write_serves_neither_stale_nor_phantom_rows(db, change):
    await seed(db)
    builds = await trace(db)
    expected = await page(db)
    start = await revision(db)
    sql = {"insert": "INSERT INTO v2_tell_deliveries SELECT 'phantom',reply,1 FROM v2_tell_deliveries"
                     " WHERE tell_id='pad-0'",
           "delete": "DELETE FROM v2_tell_deliveries WHERE tell_id LIKE 'pad-%'"}[change]

    await db.submit(lambda conn: (conn.execute("BEGIN IMMEDIATE"), conn.execute(sql)))
    try:
        assert dumps(await page(db)) == dumps(expected)  # The reader sees only committed rows.
    finally:
        await db.submit(lambda conn: conn.rollback())
    assert await revision(db) == start
    assert dumps(await page(db)) == dumps(expected) == dumps(await fresh(db))
    assert int(builds) == 2  # The first page and the fresh one only.


async def test_advisor_rule_tombstone_reinsert_ends_with_current_lookup(db):
    await seed(db)
    reply = {"payload_digest": "rule", "advisor_rule_intent": {"fd_stream_id": "host-d:desk", "fd_generation": "g"},
             "delivery": {"to_stream_id": STREAM, "text": "rule"}}
    await write(db, "INSERT INTO v2_tell_deliveries VALUES('rule',?,1)", (json.dumps(reply),))
    builds = await trace(db)
    await page(db)
    start = await revision(db)
    await write(db, "DELETE FROM v2_tell_deliveries WHERE tell_id='rule'")
    kept = await db.submit(lambda conn: json.loads(conn.execute(
        "SELECT reply FROM v2_tell_deliveries WHERE tell_id='rule'").fetchone()[0]))
    assert "advisor_rule_tombstone" in kept and "delivery" not in kept
    assert await revision(db) != start
    shared = await page(db)
    assert int(builds) == 2
    assert dumps(shared) == dumps(await fresh(db))


@pytest.mark.parametrize("recursive", [False, True])
async def test_insert_or_replace_moves_the_revision(db, recursive):
    await seed(db)
    await db.submit(lambda conn: conn.execute(f"PRAGMA recursive_triggers={'ON' if recursive else 'OFF'}"))
    builds = await trace(db)
    await page(db)
    start = await revision(db)
    await write(db, "INSERT OR REPLACE INTO v2_tell_deliveries VALUES('peer','{}',2)")
    assert await revision(db) != start
    shared = await page(db)
    assert int(builds) == 2
    assert dumps(shared) == dumps(await fresh(db))


async def test_second_process_writes_are_seen(db):
    await seed(db)
    builds = await trace(db)
    await page(db)
    external(db, "INSERT INTO kv VALUES('outside','commit')")
    await page(db)
    assert int(builds) == 1
    external(db, "DELETE FROM v2_tell_deliveries WHERE tell_id='peer'")
    shared = await page(db)
    assert int(builds) == 2
    assert dumps(shared) == dumps(await fresh(db))


async def test_commit_between_snapshot_and_revision_read(db, monkeypatch):
    await seed(db)
    expected = await page(db)
    builds = await trace(db)
    original, landed = store_module._history_delivery_key, []

    def key(conn):
        if not landed:
            external(db, "DELETE FROM v2_tell_deliveries WHERE tell_id LIKE 'pad-%'")
            landed.append(True)
        return original(conn)

    await db.read_history(lambda conn: setattr(conn, "projection_version", None))
    monkeypatch.setattr(store_module, "_history_delivery_key", key)
    assert dumps(await page(db)) == dumps(expected)  # The page and its key share one snapshot.
    assert landed and int(builds) == 1
    after = await page(db)
    # The new revision has no matching tells on this page.
    assert int(builds) == 1
    assert sum(sql.startswith("SELECT (SELECT count(*) FROM v2_tell_deliveries)")
               for sql in builds.statements) == 2
    assert dumps(after) != dumps(expected)
    assert dumps(after) == dumps(await fresh(db))


async def test_missing_revision_falls_back_to_data_version(db):
    await seed(db)

    def drop(conn):
        for action in ("insert", "update", "delete"):
            conn.execute(f"DROP TRIGGER v2_tell_delivery_revision_{action}")
        conn.execute("DROP TABLE v2_tell_delivery_revision")
        conn.commit()
    await db.submit(drop)
    builds = await trace(db)
    await page(db)
    await page(db)
    assert int(builds) == 1
    await unrelated(db)
    await page(db)
    assert int(builds) == 2  # Today's behaviour: any commit drops it.
    await write(db, "DELETE FROM v2_tell_deliveries WHERE tell_id='peer'")
    shared = await page(db)
    assert int(builds) == 3
    assert dumps(shared) == dumps(await fresh(db))


async def test_missing_revision_row_falls_back(db):
    await seed(db)
    await write(db, "DELETE FROM v2_tell_delivery_revision")
    builds = await trace(db)
    await page(db)
    await unrelated(db)
    await page(db)
    assert int(builds) == 2
    await write(db, "DELETE FROM v2_tell_deliveries WHERE tell_id='peer'")
    assert dumps(await page(db)) == dumps(await fresh(db))


async def test_database_from_before_the_revision_gains_it_at_start(tmp_path):
    path = tmp_path / "restored.db"
    old = Store(str(path))
    old.start()
    try:
        await seed(old)
    finally:
        assert old.stop(timeout=60)
    with closing(sqlite3.connect(path)) as conn, conn:
        for action in ("insert", "update", "delete"):
            conn.execute(f"DROP TRIGGER v2_tell_delivery_revision_{action}")
        conn.execute("DROP TABLE v2_tell_delivery_revision")
        conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='peer'")
    restored = Store(str(path))
    restored.start()
    try:
        assert await revision(restored) == 0
        builds = await trace(restored)
        first = await page(restored)
        await unrelated(restored)
        assert dumps(await page(restored)) == dumps(first)
        assert int(builds) == 1
        await write(restored, "DELETE FROM v2_tell_deliveries WHERE tell_id='overlap'")
        assert await revision(restored) == 1
        assert dumps(await page(restored)) == dumps(await fresh(restored))
    finally:
        assert restored.stop(timeout=60)


async def test_kept_lookup_output_is_byte_identical_to_fresh_over_mixed_fixture(db):
    await seed(db)
    shared = await walk(db, lambda: unrelated(db))
    for rows in shared:
        before = rows[-1]["daemon_seq"] + 1
        assert dumps(rows) == dumps(await fresh(db, before))


@pytest.mark.parametrize("case", ["edit", "replace", "rowid", "outside", "move", "overflow", "fault"])
async def test_history_rechecks_changes_or_rebuilds_on_uncertainty(db, monkeypatch, case):
    await seed(db)
    before = await page(db)
    builds = await trace(db)
    start = await revision(db)
    change = "UPDATE v2_tell_deliveries SET reply='{}' WHERE tell_id='pad-53'"
    if case == "replace":
        await db.submit(lambda c: c.execute("PRAGMA recursive_triggers=OFF"))
        change = "INSERT OR REPLACE INTO v2_tell_deliveries VALUES('pad-53','{}',1)"
    elif case == "rowid":
        await db.submit(lambda c: c.execute("PRAGMA recursive_triggers=OFF"))
        change = ("INSERT OR REPLACE INTO v2_tell_deliveries(rowid,tell_id,reply,created_at) "
                  "SELECT rowid,'new-key','{}',1 FROM v2_tell_deliveries WHERE tell_id='pad-53'")
    elif case == "move":
        change = "UPDATE v2_tell_deliveries SET tell_id='new-key', reply='{}' WHERE tell_id='pad-53'"
    elif case == "outside":
        # The rolled-back trigger and the outside commit cancel numerically.
        await db.submit(lambda c: (c.execute("BEGIN"), c.execute(
            "UPDATE v2_tell_deliveries SET created_at=2 WHERE tell_id='other-1'"), c.rollback(),
            external(db, change)))
        change = "UPDATE v2_tell_deliveries SET created_at=2 WHERE tell_id='other-2'"
    elif case == "overflow":
        await write(db, "UPDATE v2_tell_deliveries SET created_at=2 WHERE tell_id LIKE 'other-%'")
    elif case == "fault":
        def broken(conn):
            raise RuntimeError("injected after commit")
        monkeypatch.setattr(await db.submit(lambda c: c.delivery_lookup), "_data_version", broken)
    await write(db, change)
    assert await revision(db) > start
    updated = await page(db)
    assert updated != before
    partial = [sql for sql in builds.statements if sql.startswith("SELECT tell_id,reply,json_extract")
               and "WHERE rowid IN" in sql]
    assert bool(partial) == (case in {"edit", "replace", "rowid"})
    assert dumps(updated) == dumps(await fresh(db))


async def test_new_normalized_rival_and_its_removal_are_visible(db):
    await seed(db)
    original = await page(db)
    await write(db, """INSERT INTO v2_tell_deliveries SELECT 'rival',json_set(reply,
        '$.delivery.tell_id','rival','$.delivery.text',json_extract(reply,'$.delivery.text') || '  '),1
        FROM v2_tell_deliveries WHERE tell_id='pad-53'""")
    disputed = await page(db)
    assert disputed != original
    assert dumps(disputed) == dumps(await fresh(db))
    await write(db, "UPDATE v2_tell_deliveries SET reply='{}' WHERE tell_id='rival'")
    assert dumps(await page(db)) == dumps(original)
