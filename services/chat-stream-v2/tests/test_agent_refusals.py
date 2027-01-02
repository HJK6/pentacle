"""The table of refusals: what the database refuses on every connection, and what it takes over from an earlier version."""
import json
import sqlite3

import pytest

import agent_refusals
import agent_stop
from store_routing import ROUTING_INTEGRITY_AUDIT_DDL, ROUTING_INTEGRITY_DDL

NOW = "2099-01-01T00:00:00Z"
LATER = "2099-01-02T00:00:00Z"


def another(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture
def conn(tmp_path):
    first = another(tmp_path / "chat.db")
    for ddl in (ROUTING_INTEGRITY_DDL, ROUTING_INTEGRITY_AUDIT_DDL):
        first.execute(ddl)
    agent_stop.migrate(first)
    first.close()
    # The rules stand in the database, so a connection that knows nothing of the service keeps them too.
    conn = another(tmp_path / "chat.db")
    for name in ("first", "second", "third"):
        agent_refusals.insert(conn, incident=name, stream_id="fixture:agent", refused_at=NOW)
    yield conn
    conn.close()


def change(conn, name="second", /, **fields):
    return conn.execute(f"UPDATE v2_agent_refusals SET {','.join(f'{field}=?' for field in fields)} WHERE incident=?",
                        (*fields.values(), name))


def row(conn, incident="second"):
    return dict(conn.execute("SELECT * FROM v2_agent_refusals WHERE incident=?", (incident,)).fetchone())


CLEARED = dict(cleared_at=LATER, evidence="review-1")


# -- what the database refuses ---------------------------------------------

@pytest.mark.parametrize("fields", [
    dict(incident=None), dict(incident=""), dict(incident=b"x"), dict(stream_id=None), dict(stream_id=""), dict(stream_id=b"x"),
    dict(refused_at=None), dict(refused_at=""), dict(refused_at=b"x"), dict(holds=None), dict(holds=2), dict(holds="yes"),
    *(dict([(name, value)]) for name in agent_refusals.OPTIONAL[:4] for value in ("", b"x")),
    dict(holds=0, generation="run"), dict(holds=0, thread_id="thread"),
    *(dict([(name, "first")]) for name in agent_refusals.OPTIONAL[4:])])
def test_a_half_row_is_never_written(conn, fields) -> None:
    whole = dict(incident="new", stream_id="fixture:agent", refused_at=NOW, holds=1)
    values = whole | fields
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"INSERT INTO v2_agent_refusals ({','.join(values)}) VALUES ({','.join('?' * len(values))})", tuple(values.values()))
    conn.execute(f"INSERT INTO v2_agent_refusals ({','.join(whole)}) VALUES (?,?,?,?)", tuple(whole.values()))


@pytest.mark.parametrize("fields", [
    *(dict([(name, value)]) for name in ("rejected_at", "asked_at", "lift", "same_work") for value in ("", b"x")),
    dict(cleared_at=LATER), dict(evidence="review-1"), dict(CLEARED, cleared_at=""), dict(CLEARED, evidence=""),
    dict(CLEARED, evidence=b"x"), dict(CLEARED, proof=""), dict(CLEARED, proof=b"x"), dict(proof="message-1")])
def test_a_half_ruling_is_never_written(conn, fields) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        change(conn, **fields)
    assert change(conn, **CLEARED).rowcount == 1


@pytest.mark.parametrize("second", [dict(rejected_at=LATER), dict(same_work="first")])
def test_after_a_second_rejection_only_a_proof_clears(conn, second) -> None:
    change(conn, **second)
    with pytest.raises(sqlite3.IntegrityError):
        change(conn, **CLEARED)
    change(conn, **CLEARED, proof="message-1")
    # Nor does a rejection come after a ruling that had no proof.
    change(conn, "third", **CLEARED)
    with pytest.raises(sqlite3.IntegrityError):
        change(conn, "third", **second)


@pytest.mark.parametrize("name", ["third", "second", "nowhere"])
def test_the_same_work_was_refused_earlier(conn, name) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="agent_refusal_same_work"):
        change(conn, same_work=name)
    change(conn, same_work="first")


def test_after_a_ruling_no_earlier_work_is_named(conn) -> None:
    change(conn, **CLEARED, proof="message-1")
    before = row(conn)
    with pytest.raises(sqlite3.IntegrityError, match="agent_refusal_same_work"):
        change(conn, same_work="first")
    assert row(conn) == before


def test_the_question_is_asked_where_the_work_began(conn) -> None:
    change(conn, same_work="first")
    with pytest.raises(sqlite3.IntegrityError, match="agent_refusal_asked"):
        change(conn, asked_at=LATER)
    change(conn, "first", asked_at=LATER)
    # A question that was asked before the earlier work was named stays where it is.
    change(conn, "third", rejected_at=LATER, asked_at=LATER)
    change(conn, "third", same_work="first")


def test_what_is_set_stays(conn) -> None:
    fields = dict(generation="run", native_session_id="native", code="reported", thread_id="thread", rejected_at=NOW,
                  asked_at=NOW, cleared_at=NOW, evidence="review-1", proof="message-1", lift="audit-1")
    change(conn, asked_at=fields["asked_at"])
    change(conn, same_work="first")
    change(conn, **fields)
    before = row(conn)
    for name, value in dict(fields, same_work="first", number=2, incident="second", stream_id="fixture:agent", refused_at=NOW).items():
        for other in (77,) if name == "number" else (None, "other"):
            with pytest.raises(sqlite3.IntegrityError, match="agent_refusal_set"):
                change(conn, **{name: other})
        change(conn, **{name: value})
    with pytest.raises(sqlite3.IntegrityError, match="agent_refusal_set"):
        change(conn, "first", holds=0)
    assert row(conn) == before


def test_a_refusal_is_never_deleted_or_replaced(conn) -> None:
    change(conn, rejected_at=LATER)
    before = [tuple(item) for item in conn.execute("SELECT * FROM v2_agent_refusals")]
    with pytest.raises(sqlite3.IntegrityError, match="agent_refusal_kept"):
        conn.execute("DELETE FROM v2_agent_refusals WHERE incident='second'")
    for incident, number in (("second", None), ("fourth", 2)):
        conn.execute("INSERT OR REPLACE INTO v2_agent_refusals (number,incident,stream_id,refused_at,holds) VALUES (?,?,'x',?,1)",
                     (number, incident, LATER))
    with pytest.raises(sqlite3.IntegrityError, match="agent_refusal_set"):
        conn.execute("UPDATE OR REPLACE v2_agent_refusals SET incident='second' WHERE incident='first'")
    agent_refusals.insert(conn, incident="second", stream_id="fixture:other", refused_at=LATER)
    assert [tuple(item) for item in conn.execute("SELECT * FROM v2_agent_refusals")] == before


# -- what an earlier version left ------------------------------------------

def entry(conn, incident, event="agent_stopped", cause="refusal", at=NOW, metadata=None, reason=None, stream_id="fixture:old"):
    """An entry as the released version writes it, with its own fields and no thread and no run."""
    said = {"requested_model": "m", "requested_effort": "high", "effective_model": "m", "effective_effort": "high",
            "stop_cause": cause, "stop_code": "reported" if cause == "refusal" else None, "stop_session": f"native-{incident}"}
    reason = reason or ("refused:reported" if cause == "refusal" else "requested=m/high;effective=n/high")
    conn.execute("INSERT INTO v2_routing_integrity_audit VALUES (?,?,?,?,?,?,?,?)",
                 (f"{incident}-{event}-{cause}", stream_id, incident, event, "daemon:agent_stop", reason,
                  json.dumps(said) if metadata is None else metadata, at))


def in_force(conn, incident, stream_id="fixture:agent", cause="refusal"):
    conn.execute("""INSERT INTO v2_routing_integrity (stream_id,host,session_name,provider,episode_id,reason,first_observed_at,
        updated_at,stop_cause,stop_code,stop_session,stopped_at) VALUES (?,'fixture','agent','claude',?,?,?,?,?,'reported',?,?)""",
                 (stream_id, incident, "refused:reported", NOW, NOW, cause, f"native-{incident}", NOW))


def taken(conn):
    return {item["incident"]: (item["holds"], item["native_session_id"], item["lift"]) for item in conn.execute(
        "SELECT * FROM v2_agent_refusals WHERE number>3 ORDER BY number")}


def test_the_stops_and_lifts_of_an_earlier_version_are_taken_in(conn) -> None:
    entry(conn, "closed")
    entry(conn, "lifted", at=LATER)
    entry(conn, "lifted", "agent_stop_lifted", at=LATER)
    entry(conn, "changed-model", cause="model")
    entry(conn, "changed-model", "agent_stop_lifted", cause="model")
    entry(conn, "both", cause="model")
    entry(conn, "both", at=LATER)
    in_force(conn, "both")
    in_force(conn, "no-entry", "fixture:other")  # Its entry was lost when both causes came at one time.
    in_force(conn, "only-model", "fixture:third", "model")
    expected = {"closed": (0, "native-closed", None), "lifted": (0, "native-lifted", "lifted-agent_stop_lifted-refusal"),
                "both": (1, "native-both", None), "no-entry": (1, "native-no-entry", None)}
    for _ in range(3):
        agent_stop.migrate(conn)
        assert taken(conn) == expected
    assert row(conn, "closed")["refused_at"] == NOW and row(conn, "both")["code"] == "reported"


@pytest.mark.parametrize("damaged", ["{}", "null", "[]", "{", "[" * 100_000, '{"stop_cause":["refusal"],"stop_session":7}',
                                     '{"stop_cause":"refusal","stop_session":{},"stop_code":""}',
                                     '{"stop_cause":"refusal","stop_session":"\\ud800"}'])
def test_a_damaged_entry_of_an_earlier_version_is_recorded_and_holds_nothing(conn, damaged, caplog) -> None:
    entry(conn, "damaged", metadata=damaged)
    entry(conn, "damaged-model", cause="model", metadata="{")
    entry(conn, "damaged-in-force", metadata=damaged)
    entry(conn, "whole")
    in_force(conn, "damaged-in-force")
    for _ in range(2):
        agent_stop.migrate(conn)
    assert taken(conn) == {"damaged": (0, None, None), "damaged-in-force": (1, "native-damaged-in-force", None),
                           "whole": (0, "native-whole", None)} and not caplog.records


@pytest.mark.parametrize("damage", ["_audit SET metadata=CAST(x'7bff' AS TEXT)", "_audit SET reason=CAST(x'ff' AS TEXT)",
                                    " SET stopped_at=NULL,updated_at=''", " SET stop_session=x'ff'", " SET episode_id=''"])
def test_no_damage_in_the_stops_or_the_history_stops_the_start(conn, damage) -> None:
    entry(conn, "closed")
    in_force(conn, "now")
    conn.execute("UPDATE v2_routing_integrity" + damage)
    agent_stop.migrate(conn)
    agent_stop.remember(conn)
    assert "closed" in taken(conn) and len(agent_stop.refusals(conn)) == 5
    assert conn.execute("SELECT 'text'").fetchone()[0] == "text"


def test_an_entry_that_the_table_refuses_never_stops_the_start(conn, caplog) -> None:
    entry(conn, "no-agent", stream_id="")
    entry(conn, "whole")
    agent_stop.migrate(conn)
    assert list(taken(conn)) == ["whole"] and "no-agent" in caplog.text


def test_after_a_step_back_and_forward_a_lift_ends_the_row_and_nothing_else_changes(conn) -> None:
    """The earlier version has run in between. It stopped another agent, and it lifted a stop that this one had stored."""
    change(conn, rejected_at=NOW, asked_at=NOW)
    before = row(conn), row(conn, "third")
    entry(conn, "second")
    entry(conn, "first", "agent_stop_lifted", at=LATER)
    entry(conn, "meanwhile", at=LATER)
    agent_stop.migrate(conn)
    assert row(conn, "first")["lift"] == "first-agent_stop_lifted-refusal" and (row(conn), row(conn, "third")) == before
    assert taken(conn) == {"meanwhile": (0, "native-meanwhile", None)}
