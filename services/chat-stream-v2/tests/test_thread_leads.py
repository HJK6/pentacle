"""Lead commands and read grants through the ledger's actual role and write paths."""
from types import SimpleNamespace

import pytest

import thread_tags as tags
from test_assistant_owed import ASSISTANT, ROOT, auth
from test_thread_brief import OPERATOR
from test_thread_publish_tags import run
from test_thread_registry import BASE, command, configure, opened, timeline
from test_thread_tags import ADVISOR, OTHER

NEXT = "fixture-root:next"
DENIED = "^thread_ledger_unauthorized$"


async def seat(h, sid=OTHER, **fields):
    row = await h.store.open_session(*sid.split(":"), provider="codex", pane_status="pane_alive", **fields)
    return {"token_verified": True, "stream_id": sid, "session_generation": row["session_generation"]}


async def close(h, caller):
    await h.store.mark_closed(*caller["stream_id"].split(":"), closed_at=tags.timestamp(),
                              pane_status="pane_dead", expected_generation=caller["session_generation"])


def binding(caller):
    return {"stream_id": caller["stream_id"], "generation": caller["session_generation"]}


async def check_reads(h, identity, caller, *, error=None):
    for action, args in [("thread.show", {"thread_id": identity}), ("timeline", {"thread": identity}),
                         ("timeline", {"thread": identity, "full": True})]:
        if error:
            with pytest.raises(ValueError, match=error):
                await h.ledger.request(action, args, caller)
        else:
            assert await h.ledger.request(action, args, caller) == await h.ledger.request(action, args, OPERATOR)


def test_set_repeat_close_reopen_and_rebind(tmp_path, monkeypatch):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Focus")
        other = await opened(h, "Other")
        first = await seat(h)
        authorize = h.ledger._authorize

        def transaction(conn, action, caller):
            if action in ("thread.lead.set", "thread.lead.clear"):
                assert conn.in_transaction
            return authorize(conn, action, caller)

        monkeypatch.setattr(h.ledger, "_authorize", transaction)
        shown = await command(h, "lead.set", identity, stream=OTHER, caller=auth(h), generation="forged")
        assert shown == await command(h, "show", identity)
        assert shown["lead"] == binding(first) and shown["lead_qualifies"] is True
        assert OTHER in shown["text"] and first["session_generation"] in shown["text"]
        await check_reads(h, identity, first)
        before = await timeline(h, identity)
        event, = [e for e in before if e["detail"] == "lead_set"]
        assert event["author"] == ROOT and event["pointer"]["actor_generation"] == h.generation
        assert await command(h, "lead.set", identity, stream=OTHER) == shown
        assert await timeline(h, identity) == before
        await close(h, first)
        stale = await command(h, "show", identity)
        assert stale["lead"] == binding(first) and stale["lead_qualifies"] is False
        await check_reads(h, identity, first, error=DENIED)
        reopened = await seat(h)
        assert binding(reopened) != binding(first)
        assert await command(h, "show", identity) == stale
        await check_reads(h, identity, reopened, error=DENIED)
        await check_reads(h, identity, first, error=DENIED)
        with pytest.raises(ValueError, match="^thread_lead_seat_busy$"):
            await command(h, "lead.set", other, stream=OTHER)
        assert len(await timeline(h, other)) == 1
        rebound = await command(h, "lead.set", identity, stream=OTHER)
        assert rebound["lead"] == binding(reopened) and rebound["lead_qualifies"]
        after = await timeline(h, identity)
        assert len(after) == len(before) + 1
        added, = [r for r in after if r not in before]
        assert added["detail"] == "lead_set" and first["session_generation"] in added["opening_words"]
        await check_reads(h, identity, reopened)
        await check_reads(h, identity, first, error=DENIED)
        await command(h, "lead.clear", identity, caller=auth(h))
        await check_reads(h, identity, reopened, error=DENIED)
    run(tmp_path, body)


def test_replace_clear_park_finish_and_rebuild(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "History")
        other = await opened(h, "Free seat")
        first, second = await seat(h), await seat(h, NEXT)

        async def events():
            rows = await timeline(h, identity)
            return [{k: v for k, v in r.items() if k != "written_at"} for r in rows]

        async def change(action, expected, **args):
            before = await events()
            shown = await command(h, action, identity, **args)
            after = await events()
            assert len(after) == len(before) + bool(expected)
            assert all(r in after for r in before)
            if expected:
                added, = [r for r in after if r not in before]
                assert added["detail"] == expected
            if action in ("lead.clear", "park", "finish", "reopen"):
                assert shown["lead"] is None and not shown["lead_qualifies"]
            return added if expected else None

        await change("lead.clear", None)
        await change("lead.set", "lead_set", stream=OTHER)
        replaced = await change("lead.set", "lead_set", stream=NEXT)
        for caller in (first, second):
            assert all(part in replaced["opening_words"] for part in binding(caller).values())
        await check_reads(h, identity, first, error=DENIED)
        await check_reads(h, identity, second)
        cleared = await change("lead.clear", "lead_cleared")
        assert all(part in cleared["opening_words"] for part in binding(second).values())
        await change("lead.clear", None)
        await check_reads(h, identity, second, error=DENIED)
        for action, expected in [("park", "parked"), ("finish", "finished")]:
            await change("lead.set", "lead_set", stream=NEXT)
            await change(action, expected)
            await change("lead.clear", None)
            await check_reads(h, identity, second, error=DENIED)
            before = await events()
            with pytest.raises(ValueError, match="^thread_transition_invalid$"):
                await command(h, "lead.set", identity, stream=NEXT)
            assert await events() == before
            await command(h, "lead.set", other, stream=NEXT)
            await command(h, "lead.clear", other)
            await change("reopen", "reopened")
        await change("lead.set", "lead_set", stream=OTHER)
        await change("rename", "renamed", title="Still led")
        shown = await command(h, "show", identity)
        assert shown["lead"] == binding(first) and shown["state"] == "open"
        before = await events()
        await h.ledger.request("rebuild", {}, OPERATOR)
        assert await events() == before and await command(h, "show", identity) == shown
    run(tmp_path, body)


def test_eligibility_transfer_and_handoff_proof(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Eligibility")
        first = await seat(h)
        successor = await seat(h, NEXT, handoff_from_stream_id=OTHER)
        proof = await h.store.submit(lambda c: c.execute("""SELECT predecessor_stream_id, predecessor_generation
            FROM v2_assistant_direct_handoff_proofs WHERE successor_stream_id=? AND successor_generation=?""",
            (NEXT, successor["session_generation"])).fetchone())
        assert tuple(proof) == (OTHER, first["session_generation"])

        async def refused(sid, error="thread_lead_seat_ineligible"):
            before = await timeline(h, identity)
            with pytest.raises(ValueError, match=f"^{error}$"):
                await command(h, "lead.set", identity, stream=sid)
            assert await timeline(h, identity) == before

        for sid in (ROOT, ASSISTANT, "host:absent", None):
            await refused(sid)
        await refused(NEXT, "thread_lead_handoff_in_flight")
        await close(h, first)
        await refused(OTHER)
        assert (await command(h, "lead.set", identity, stream=NEXT))["lead"] == binding(successor)
        await command(h, "lead.clear", identity)
        reopened = await seat(h)
        assert reopened != first
        await command(h, "lead.set", identity, stream=NEXT)
        await command(h, "lead.clear", identity)

        # A new successor's proof now names the reopened generation. After
        # transfer commit that exact predecessor stays open but retired.
        await close(h, successor)
        successor = await seat(h, NEXT, handoff_from_stream_id=OTHER)
        await refused(NEXT, "thread_lead_handoff_in_flight")

        def transfer(conn, state):
            with conn:
                conn.execute("""INSERT OR REPLACE INTO v2_host_transfers
                    VALUES ('move','chat','i','d','digest',?,0,'{}')""", (state,))
                conn.execute("""INSERT OR REPLACE INTO v2_host_transfer_seats
                    (command_id,source,source_generation,target,target_generation)
                    VALUES ('move',?,?,?,?)""", (OTHER, reopened["session_generation"],
                                                  NEXT, successor["session_generation"]))
        await h.store.submit(lambda c: transfer(c, "prepared"))
        await refused(NEXT)
        await h.store.submit(lambda c: transfer(c, "committed"))
        await refused(OTHER)
        assert (await command(h, "lead.set", identity, stream=NEXT))["lead_qualifies"]
    run(tmp_path, body)


def test_access_advisor_and_switch(tmp_path):
    async def body(h):
        await configure(h)
        one, two = await opened(h, "One"), await opened(h, "Two")
        lead, advisor = await seat(h), await seat(h, ADVISOR)
        h.ledger.server = SimpleNamespace(lane_rulings=SimpleNamespace(
            binding_conn=lambda _: {"state": "ready", **binding(advisor)}))
        await command(h, "lead.set", one, stream=OTHER)
        await check_reads(h, one, lead)
        await check_reads(h, two, lead, error=DENIED)
        with pytest.raises(ValueError, match=DENIED):
            await command(h, "list", caller=lead)
        before = await timeline(h, two)
        with pytest.raises(ValueError, match="^thread_lead_seat_busy$"):
            await command(h, "lead.set", two, stream=OTHER)
        assert await timeline(h, two) == before
        await command(h, "lead.set", two, stream=ADVISOR)
        assert len((await command(h, "list", caller=advisor))["threads"]) == 2
        for caller in (advisor, auth(h)):
            for identity in (one, two):
                await check_reads(h, identity, caller)
        before = await timeline(h, one)
        for caller in (lead, advisor, auth(h) | {"session_generation": "old"},
                       OPERATOR | {"scoped_principal": True}, OPERATOR | {"dot_principal": True}):
            for action in ("lead.set", "lead.clear"):
                with pytest.raises(ValueError, match=DENIED):
                    await command(h, action, one, stream=ADVISOR, caller=caller)
        await configure(h, BASE)
        for caller in (OPERATOR, auth(h)):
            for action in ("lead.set", "lead.clear"):
                with pytest.raises(ValueError, match="^thread_disabled$"):
                    await command(h, action, one, stream=OTHER, caller=caller)
        for caller in (OPERATOR, lead, advisor, auth(h)):
            await check_reads(h, one, caller, error="^thread_disabled$")
        await configure(h)
        assert await timeline(h, one) == before
        await check_reads(h, one, lead)
    run(tmp_path, body)


def test_missing_lead_row_refuses_commands_and_reads_but_rebuilds(tmp_path):
    async def body(h):
        await configure(h)
        identity = await opened(h, "Broken")
        lead = await seat(h)
        await command(h, "lead.set", identity, stream=OTHER)

        def damage(conn):
            with conn:
                conn.execute("DELETE FROM v2_thread_lead_events")
        await h.store.submit(damage)
        code = "^thread_lead_record_incomplete$"
        await check_reads(h, identity, lead, error=code)
        for action in ("show", "lead.set", "lead.clear"):
            with pytest.raises(ValueError, match=code):
                await command(h, action, identity, stream=OTHER)
        await h.ledger.request("rebuild", {}, OPERATOR)
        rows = await timeline(h, identity)
        assert len(rows) == 2
        event, = [r for r in rows if r["detail"] == "lead_set"]
        assert event["opening_words"] == "lead record incomplete"
    run(tmp_path, body)
