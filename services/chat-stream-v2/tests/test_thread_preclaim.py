"""A durable reservation must protect the interval before physical input."""

import pytest
import test_send_semantics
import thread_public_append as app
from store import Store
from test_assistant_composite_addressing import SEAT_B, _run
from test_thread_direct import OPERATOR, prepare, install_transcript
from test_thread_public_filing import turn
from test_thread_overlap import restart

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize("scenario", ["reserved", "acquire", "restart", "duplicate"])
def test_no_competing_native_owner(tmp_path, monkeypatch, scenario):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "claim.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        a = await turn(h, SEAT_B, "reservation-a")
        b = {**a, "request_id": "reservation-b", "input": "Other input"}

        def reserve(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return app.reserve(conn, ledger, a, OPERATOR)

        primary = await ledger.write(reserve)
        assert not primary["send_attempted"]
        if scenario == "restart":
            ledger, _ = await restart(h, ledger)
        if scenario == "duplicate":
            assert (await ledger.write(reserve))["request_id"] == a["request_id"]
            with pytest.raises(ValueError, match="request_conflict"):
                await ledger.write(lambda c: app.reserve(c, ledger, {**a, "input": "conflicting"}, OPERATOR))
        elif scenario == "acquire":

            def attempt(conn):
                # Simulate two overlapping pre-upgrade rows. Rechecking at acquisition
                # must refuse to give the newer reservation a competing lease.
                import hashlib

                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """INSERT INTO v2_thread_public_appends
                        (request_id,thread_id,operator,lead_stream_id,lead_generation,input_digest)
                        VALUES (?,?,?,?,?,?)""",
                        (
                            b["request_id"],
                            b["thread_id"],
                            primary["operator"],
                            SEAT_B,
                            h.gen[SEAT_B],
                            hashlib.sha256(b["input"].encode()).hexdigest(),
                        ),
                    )
                    claim = {
                        "request_id": b["request_id"],
                        "thread_id": b["thread_id"],
                        "stream_id": SEAT_B,
                        "generation": h.gen[SEAT_B],
                    }
                    return app.acquire_send_fence(conn, ledger, claim, (101, 102), (201, 202))
                finally:
                    conn.rollback()

            assert not await ledger.write(attempt)
        else:
            with pytest.raises(ValueError, match="pending"):
                await ledger.request("thread.append", b, OPERATOR)
        assert h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)
