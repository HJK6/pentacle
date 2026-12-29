"""An open discussion needs a lead even with an empty operator inbox."""

from time import time

import pytest
import test_send_semantics
from account_store import AccountStore
from store import Store
from test_account_rotation import binding, observation
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_outbound_notices import _DelayedUserProof
from test_thread_direct import prepare
from test_thread_overlap import restart
from test_thread_record import APPEND, enable, opened, rpc
from test_thread_work_notice import bind, drain, notices
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def start(h, lead=True):
    h.composite.thread_ledger, _ = await prepare(h)
    await enable(h)
    h.thread = await opened(h)
    await h.store.update_session(*SEAT_B.split(":", 1), provider="codex")
    if lead:
        await bind(h, SEAT_B)


async def meter(h, pct, *, age=0, failed=False, denied=False, allowed=None, conflict=False,
                generation=None, window="weekly", provider="codex", credits=False):
    def update(conn):
        account = binding(host=SEAT_B.split(":")[0], provider=provider)
        store = AccountStore(conn, {"enabled": True}, initialize=False)
        if not store.bound(account.key):
            store.register(account)
            store.bind_session(dict(stream_id=SEAT_B, session_generation=generation or h.gen[SEAT_B],
                                    account_binding=account.public()))
        now = time()
        reading = observation(account, now - age)
        reading["windows"]["weekly"].update(pct=pct, reset_at=now + 3600)
        reading["windows"] = {window: reading["windows"]["weekly"]}
        reading["ordinary_usage_allowed"] = allowed
        if credits:
            reading["credits_available"] = True
        if conflict:
            reading["provider_id"] = "other"
        if failed:
            reading["collection"] = "failed"
        store.observe(account.key, reading, now=now)
        if denied:
            store.failure(account.key, "auth", now=now)
    await h.store.submit(update)


async def sweep(h):
    await return_due(h.composite)
    await drain(h)


@pytest.mark.parametrize("case", ["unassigned", "dead", "exhausted", "refused", "provider_stop", "native",
                                  "restart", "recovered", "replaced", "unknown_between"])
def test_staffing_without_pending_request(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "staff.db")))

    async def journey(h):
        await start(h, case != "unassigned")
        if case == "dead":
            await h.store.update_session(*SEAT_B.split(":", 1), pane_status="pane_dead")
        elif case != "unassigned":
            await meter(h, 15 if case in ("refused", "provider_stop") else 100,
                        denied=case == "refused", allowed=False if case == "provider_stop" else None,
                        window="codex:10080" if case == "native" else "weekly")
        proof = h.comms.submission_proof = _DelayedUserProof()
        await sweep(h)
        assert h.inputs_at(SEAT_A) == 1
        row, = await notices(h)
        assert h.thread in row["body"] and not row["delivered_at"]
        proof.landed = True
        await drain(h)
        settled, = await notices(h)
        assert settled["notice_id"] == row["notice_id"] and settled["delivered_at"]
        assert h.inputs_at(SEAT_A) == 1
        if case == "exhausted":
            await rpc(h, APPEND, thread_id=h.thread, request_id="later", input="Private")
        if case == "restart":
            h.composite.thread_ledger, _ = await restart(h, h.ledger)
        if case == "replaced":
            await bind(h, SENDER)
        if case == "unknown_between":
            await meter(h, 0, failed=True)
            await sweep(h)
            await meter(h, 100)
        await sweep(h)
        assert h.inputs_at(SEAT_A) == 1 and not h.inputs_at(SEAT_B)
        if case == "recovered":
            await meter(h, 10)
            await sweep(h)
            await meter(h, 100)
            await sweep(h)
            await sweep(h)
            assert h.inputs_at(SEAT_A) == 2
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["idle", "missing", "failed", "stale", "rebind", "recovered", "pending",
                                  "conflict", "generation", "parked", "unknown_pane", "other", "allowed"])
def test_staffing_controls(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h, case != "pending")
        if case == "pending":
            await rpc(h, APPEND, thread_id=h.thread, request_id="first", input="Private")
        elif case == "unknown_pane":
            await h.store.update_session(*SEAT_B.split(":", 1), pane_status="pane_unknown")
        elif case == "parked":
            from test_thread_wake import FUTURE, decide
            await decide(h, h.thread, "defer", "wait", due_at=FUTURE)
        elif case != "missing":
            await meter(h, 99 if case == "idle" else 100, age=9000 if case == "stale" else 0,
                        failed=case == "failed", conflict=case == "conflict",
                        generation="old" if case == "generation" else None,
                        window="special:300" if case == "other" else "weekly",
                        allowed=True if case == "allowed" else None)
        await return_due(h.composite)
        if case == "rebind":
            await bind(h, SENDER)
        if case == "recovered":
            await meter(h, 15)
        await drain(h)
        await sweep(h)
        # A lost agent was replaced here before the desk heard of it. The new one still has to read the thread.
        assert h.inputs_at(SEAT_A) == int(case in ("pending", "rebind"))
        assert not h.inputs_at(SEAT_B)
    _run(tmp_path, journey, front_desk=True)


def test_recheck_before_desk_input_and_rearm(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h)
        await meter(h, 100)
        await return_due(h.composite)
        assert len(await notices(h)) == 1
        await meter(h, 5)
        await drain(h)
        assert not h.inputs_at(SEAT_A)
        await meter(h, 100)
        await sweep(h)
        assert h.inputs_at(SEAT_A) == 1
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["desk", "finished"])
def test_staffing_rechecks_scope_and_desk(tmp_path, monkeypatch, case):
    from test_thread_wake import decide

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h, lead=False)
        await return_due(h.composite)
        assert len(await notices(h)) == 1
        if case == "desk":
            await h.move_to_b()
        else:
            await decide(h, h.thread, "finish", "close", evidence="Done")
        await drain(h)
        await sweep(h)
        await sweep(h)
        assert not h.inputs_at(SEAT_A)
        assert h.inputs_at(SEAT_B) == int(case == "desk")
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("scope", ["private", "home"])
def test_protected_discussions_never_reach_the_desk(tmp_path, monkeypatch, scope):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await start(h, lead=False)

        def protect(conn):
            with conn:
                if scope == "private":
                    conn.execute("""INSERT INTO v2_thread_direct_starts
                        (thread_id,request_id,operator,intent_digest,launch_json) VALUES (?,?,?,?,?)""",
                        (h.thread, "private", "operator:fixture", "digest", "{}"))
                else:
                    conn.execute("""INSERT INTO v2_assistant_home_threads
                        (thread_id,stream_id,canonical) VALUES (?,?,0)""", (h.thread, h.ledger.composite_stream))

        await h.store.submit(protect)
        await sweep(h)
        assert not await notices(h)
        assert not h.inputs_at(SEAT_A)
    _run(tmp_path, journey, front_desk=True)


def test_staffed_lane_with_exhausted_account_needs_one_alert(tmp_path, monkeypatch):
    from test_thread_lane_continuity import mapped

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await mapped(h)
        await meter(h, 100, provider="claude", window="five_hour")
        await sweep(h)
        await sweep(h)
        row, = await notices(h)
        assert h.inputs_at(SEAT_A) == 1 and h.thread in row["body"]
        assert "out of usage" in row["body"]
    _run(tmp_path, journey, front_desk=True)
