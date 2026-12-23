"""Token lookups search the after-ready sessions index instead of scanning."""
import asyncio

from store import STREAM_TOKEN_HASH_VERSION, Store

HASH = "a" * 64


def _seed(conn):
    rows = (
        ("node", "closed-old", "closed", HASH),
        ("node", "open-seat", "open", HASH),
        ("node", "closed-new", "closed", HASH),
        ("node", "closed-a", "closed", "b" * 64),
        ("node", "closed-b", "closed", "b" * 64),
        ("node", "other", "open", "c" * 64),
    )
    for host, name, status, token in rows:
        conn.execute(
            "INSERT INTO sessions (host, session_name, visibility, created_at, status,"
            " token_hash, token_hash_version) VALUES (?, ?, 'hidden', '2026-01-01T00:00:00Z', ?, ?, ?)",
            (host, name, status, token, STREAM_TOKEN_HASH_VERSION))
    conn.execute("INSERT INTO v2_session_generations (host, session_name, generation)"
                 " VALUES ('node', 'closed-b', 'gen-b')")


async def _traced(store, call):
    """Run a lookup and return its result with the expanded SELECTs it sent."""
    seen = []
    await store.submit(lambda c: c.set_trace_callback(seen.append))
    try:
        result = await call()
    finally:
        await store.submit(lambda c: c.set_trace_callback(None))
    return result, [s for s in seen if s.lstrip().startswith("SELECT") and "token_hash=" in s]


def _plan(conn, sql):
    return [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def test_token_lookups_use_index_and_keep_results(tmp_path):
    store = Store(str(tmp_path / "store.db"), daemon_start=True)
    store.start()

    async def run():
        indexes = lambda c: {r[0] for r in c.execute(
            "SELECT name FROM sqlite_schema WHERE type='index' AND tbl_name='sessions'")}
        await store.submit(_seed)
        assert "idx_sessions_token_hash" not in await store.submit(indexes)  # Not on the start path.
        await store.build_lookup_indexes()

        owner, sql = await _traced(store, lambda: store.stream_id_for_token_hash(HASH))
        assert owner == "node:open-seat"
        plan = await store.submit(lambda c: _plan(c, sql[0]))
        assert any("idx_sessions_token_hash" in d for d in plan), plan

        state, sql = await _traced(store, lambda: store.stream_token_state(HASH))
        assert state == {"stream_id": "node:open-seat", "status": "open",
                         "token_hash_version": STREAM_TOKEN_HASH_VERSION, "session_generation": ""}
        plan = await store.submit(lambda c: _plan(c, sql[0]))
        assert any("SEARCH s USING INDEX idx_sessions_token_hash" in d for d in plan), plan

        # Closed-only hash: newest rowid wins, with its generation.
        state = await store.stream_token_state("b" * 64)
        assert state["stream_id"] == "node:closed-b" and state["session_generation"] == "gen-b"
        assert await store.stream_id_for_token_hash("b" * 64) is None
        assert await store.stream_token_state("d" * 64) is None
        assert await store.stream_id_for_token_hash("d" * 64) is None

    try:
        asyncio.run(run())
    finally:
        assert store.stop()
