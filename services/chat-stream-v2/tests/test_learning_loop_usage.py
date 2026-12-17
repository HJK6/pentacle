"""Reconcile native vectors using independent integer and price oracles."""
import json
import sqlite3

import pytest

import learning_loops
import store_usage
from guidance_cursor import stamp
from learning_config import fingerprint
from learning_usage import reconcile
from usage_accounting import native_usage
from test_usage_accounting import codex, claude


@pytest.fixture
def db():
    c = sqlite3.connect(":memory:")
    learning_loops.initialize(c)
    for ddl in store_usage.DDL:
        c.execute(ddl)
    yield c
    c.close()


def attempt(c, ident, aid, seat, events=None, kind="review", state="reviewed"):
    c.execute("INSERT INTO learning_run(run,id,state) VALUES(?,?,?)", (aid, ident, state))
    c.execute("""INSERT INTO learning_attempt(attempt,run,kind,actor,seat_generation,state,shared,records)
                 VALUES(?,?,?,?,'generation',?,?,?)""",
              (aid, aid, kind, seat, state, events is not None, json.dumps(events or [])))


def observe(c, seat, provider, raw, native="thread", model="claude-opus-5", when=100):
    obs, err = native_usage(provider, raw, native)
    assert not err
    c.execute("""INSERT OR REPLACE INTO v2_usage_records VALUES('local',?,?,?,?,'generation',?)""",
              (provider, obs.native_session_id, obs.record_key, seat, json.dumps(obs.tokens)))
    c.execute("""INSERT OR REPLACE INTO v2_usage_state VALUES(?,'generation','local','start',?,1,'{}','[]')""",
              (seat, stamp(when)))
    if provider == "claude":
        c.execute("INSERT OR REPLACE INTO v2_usage_provenance VALUES('local','claude',?,?,?,?)",
                  (obs.native_session_id, obs.record_key, stamp(when), model))
    return obs


def usage(c, ident="first", **params):
    return reconcile(c, {"prices": {}}, ident, **params)


def test_native_retries_unknowns_reset_and_window(db):
    attempt(db, "first", "a", "review")
    attempt(db, "first", "b", "retry", kind="retry", state="failed")
    attempt(db, "second", "c", "follow", kind="discussion")
    assert usage(db)["total_tokens"] is None
    observe(db, "review", "codex", codex())
    assert usage(db)["known_tokens"] == 120
    assert usage(db, run="a", since=99)["incomplete"]
    db.execute("INSERT INTO v2_usage_codex_responses VALUES('local','thread','one',?,'gpt-6-astra',100,40,0,20,7)", (stamp(100),))
    observe(db, "review", "codex", codex())
    observe(db, "retry", "codex", codex(10, 2, 5, 2), "new")
    db.execute("INSERT INTO v2_usage_codex_responses VALUES('local','new','two',?,'gpt-6-astra',10,2,0,5,2)", (stamp(110),))
    totals = usage(db)
    assert totals["total_tokens"] == 135
    assert totals["estimated_api_usd"] == pytest.approx((68*10 + 42 + 25*50)/1e6)
    assert usage(db, since=100, until=110)["total_tokens"] == 120
    assert usage(db, since=110)["total_tokens"] == 15
    assert usage(db, run="a")["attempts"][0]["models"]["codex/gpt-6-astra"]["reasoning"] == 7
    raw = claude()
    raw["message"]["usage"].update(input_tokens=9, cache_read_input_tokens=8, cache_creation_input_tokens=7)
    observe(db, "follow", "claude", raw)
    observe(db, "follow", "claude", raw)
    assert usage(db, "second")["total_tokens"] == 44
    assert usage(db, "second")["estimated_api_usd"] == pytest.approx((9*5 + 8*.5 + 7*6.25 + 20*25)/1e6)
    raw["message"]["usage"]["output_tokens"] += 5
    observe(db, "follow", "claude", raw, model="unknown")
    assert usage(db, "second")["total_tokens"] == 49
    assert usage(db, "second")["estimated_api_usd"] is None
    db.execute("INSERT INTO v2_usage_codex_thread_flags VALUES('local','thread','counter_reset','one',NULL,'now')")
    assert usage(db)["incomplete"] and usage(db)["known_tokens"] == 15


def test_unique_event_ownership_and_proven_prefix(db):
    first, second = [fingerprint(["codex", "thread", event]) for event in ("one", "two")]
    attempt(db, "first", "a", "shared", [first])
    attempt(db, "second", "b", "shared", [second], "verification")
    observe(db, "shared", "codex", codex())
    for i, name in enumerate(("one", "two"), 1):
        db.execute("INSERT INTO v2_usage_codex_responses VALUES('local','thread',?,?,'test',100,40,0,20,7)",
                   (name, stamp(i)))
        db.execute("INSERT INTO v2_usage_codex_thread_proof VALUES('local','thread',?,?,?,?,?,?,?,'backfill',?)",
                   (name, i, i*100, i*40, 0, i*20, i*7, stamp(i)))
    assert usage(db)["incomplete"]
    db.execute("INSERT INTO v2_usage_identity(host,provider,native_session_id,account_source,conflict) VALUES('local','codex','thread','managed_binding',0)")
    assert usage(db)["total_tokens"] == usage(db, "second")["total_tokens"] == 120
    db.execute("UPDATE learning_attempt SET records=? WHERE attempt='b'", (json.dumps([first, second]),))
    assert usage(db)["known_tokens"] == 0
    assert usage(db, "second")["known_tokens"] == 120
    assert all(usage(db, k)["unattributed"] == 1 and usage(db, k)["incomplete"] for k in ("first", "second"))
    db.execute("UPDATE v2_usage_codex_thread_proof SET thread_cached_input=70 WHERE transcript_seq=2")
    assert usage(db, "second")["known_tokens"] == 0


def test_failed_without_a_send_and_empty_scan_are_zero(db):
    assert usage(db)["total_tokens"] == 0
    attempt(db, "first", "failed", None, state="not_sent")
    assert usage(db)["total_tokens"] == 0
