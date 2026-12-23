"""Thread status uses authenticated CLI transport and leaves chat history alone."""

import asyncio
import json
import os
import sys

import pytest

from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command


async def status_cli(h, action, *extra, changes=None):
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": h.source[0],
           "AGENT_ORCH_STREAM_TOKEN": h.token, "AGENT_ORCH_WS_URL": h.url,
           "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", "thread-ledger", "thread", action,
        h.thread, "--json", *extra, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(
            json.dumps(changes).encode() if changes is not None else None), 15)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == 0, (out, err)
    result = json.loads(out)
    assert result["type"] == f"thread_ledger.thread.{action}.ok"
    return result


@pytest.mark.asyncio
async def test_empty_status_through_cli(tmp_path):
    async with daemon(tmp_path) as h:
        before = await command(h, "show", h.thread)
        result = await status_cli(h, "status")
        assert result["current"] == {"objective": None, "checks": [], "decisions": [], "progress": None}
        assert result["freshness"] == {"objective_present": False, "last_visible_save_at": None,
                                       "progress_at": None, "operator_messages_since_save": None}
        assert result["events"] == [] and result["next_before"] is None
        assert await command(h, "show", h.thread) == before


async def public_thread(h):
    from test_assistant_recovery_command import OLD
    import test_thread_lead_moves as moves

    current = await h.store.fetch_session(*OLD.split(":"))
    desk = moves.auth((OLD, current["session_generation"]))
    await h.ledger.request("setting.set", {"name": "thread.append.v2.enabled", "value": "on"}, OPERATOR)
    await command(h, "lead.clear", h.thread)
    h.thread = (await command(h, "open", caller=desk, title="Music composer"))["thread_id"]
    await moves.set_lead(h)
    return desk


async def input_source(h, key, text="Proceed"):
    from test_thread_registry import tag, timeline

    await h.composite.accept_input({"message": text, "msg_id": key, "request_id": key},
                                   operator_principal="operator:fixture", desk_dispatch=False,
                                   operator_admission=lambda: "operator:fixture")
    async with asyncio.timeout(3):
        while True:
            route = await h.store.get_assistant_composite_route(stream_id=h.composite.config.stream_id, input_identity=key)
            if route and route["routing_state"] == "resolved" and route["delivery_state"] == "landed":
                break
            await asyncio.sleep(0.01)
    await tag(h, key, h.thread)
    row, = [item for item in await timeline(h, h.thread) if item["subject_id"] == key]
    return {field: row[field] for field in ("subject_kind", "subject_stream", "subject_id")}


@pytest.mark.asyncio
async def test_authored_facts_and_retry_through_cli(tmp_path):
    from test_thread_post_wire import snapshot

    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal", "Build the music composer")
        choice1 = await input_source(h, "decision-1", "Use a waveform")
        choice2 = await input_source(h, "decision-2", "Make both clients usable")
        before = await h.store.submit(snapshot)
        previous = await command(h, "show", h.thread)
        changes = [
            {"kind": "objective", "text": "Build the music composer", "source": source},
            {"kind": "check", "check_id": "phone", "text": "Phone screen", "state": "open", "source": choice2},
            {"kind": "decision", "choice": "Use a waveform", "source": choice1},
            {"kind": "decision", "choice": "Both clients", "source": choice2},
            {"kind": "progress", "result": "Layout prepared", "next": "Test controls", "owner": "Lead"},
        ]
        saved = await status_cli(h, "update", "--key", "first", changes=changes)
        assert saved["changed"] == 5 and saved["first_sequence"] == 1 and saved["last_sequence"] == 5
        replay = await status_cli(h, "update", "--key", "first", changes=changes)
        assert {k: v for k, v in replay.items() if k != "request_id"} == {
            k: v for k, v in saved.items() if k != "request_id"}
        read = await status_cli(h, "status")
        assert read["current"]["objective"]["text"] == changes[0]["text"]
        assert [d["sequence"] for d in read["current"]["decisions"]] == [4, 3]
        assert read["current"]["checks"][0]["state"] == "open"
        assert read["current"]["progress"]["source"] is None
        assert [e["sequence"] for e in read["events"]] == [5, 4, 3, 2, 1]
        no_op = await status_cli(h, "update", "--key", "unchanged", changes=changes)
        assert no_op["changed"] == 0
        assert (await status_cli(h, "status"))["freshness"] == read["freshness"]
        assert await command(h, "show", h.thread) == previous
        after = await h.store.submit(snapshot)
        assert after == before


async def update(h, key, changes, *, caller=None):
    from test_thread_lead_moves import auth

    return await command(h, "update", h.thread, caller=caller or auth(h.source), key=key, changes=changes)


async def read(h, **args):
    return await command(h, "status", h.thread, **args)


@pytest.mark.asyncio
async def test_proof_validation_and_atomic_failure(tmp_path):
    import thread_tags as tags
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "valid")
        false_source = await input_source(h, "forged")
        objective = {"kind": "objective", "text": "Goal", "source": source}
        progress = {"kind": "progress", "outcome": "Finished"}
        with pytest.raises(ValueError, match="thread_status_objective_required"):
            await update(h, "first-missing", [progress])
        for caller in (desk, OPERATOR):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await update(h, "bad-writer", [objective], caller=caller)

        def revoke_route_origin(conn):
            with conn:
                conn.execute(f"UPDATE {tags.ROUTE_TABLE} SET operator_origin=NULL WHERE input_identity='forged'")

        await h.store.submit(revoke_route_origin)
        for changes, error in (
            ([objective, {"kind": "decision", "choice": "Forged", "source": false_source}],
             "thread_status_source_unavailable"),
            ([objective, {"kind": "decision", "choice": "Unknown", "source": {**source, "author": "operator"}}],
             "thread_status_invalid"),
            ([objective, {"kind": "check", "check_id": "verify", "text": "Test", "state": "met"}],
             "thread_status_invalid"),
            ([objective, {"kind": "progress", "outcome": "x" * 501}], "thread_status_invalid"),
            ([objective, {"kind": "decision", "choice": "A", "source": {**source, "subject_id": "absent"}}],
             "thread_status_source_unavailable"),
            ([objective, {"kind": "decision", "choice": "A", "source": source, "supersedes": 9}],
             "thread_status_decision_invalid"),
        ):
            with pytest.raises(ValueError, match=error):
                await update(h, "same-key", changes)
            assert (await read(h))["events"] == []
        accepted = await update(h, "same-key", [objective])
        assert accepted["first_sequence"] == 1
        with pytest.raises(ValueError, match="thread_status_key_conflict"):
            await update(h, "same-key", [dict(objective, text="Changed")])
        await tag(h, "valid", h.thread, "remove")
        after = await read(h)
        assert after["current"]["objective"] is None and after["events"] == []
        assert after["freshness"]["objective_present"] is None
        assert after["freshness"]["operator_messages_since_save"] is None


@pytest.mark.asyncio
async def test_history_page_and_supersession_do_not_resurrect_lost_source(tmp_path):
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        await public_thread(h)
        goal = await input_source(h, "goal")
        original = await input_source(h, "original")
        replacement = await input_source(h, "replacement")
        check_source = await input_source(h, "met")
        await update(h, "initial", [
            {"kind": "objective", "text": "Goal", "source": goal},
            {"kind": "decision", "choice": "First", "source": original},
            {"kind": "check", "check_id": "ready", "text": "Ready", "state": "open", "source": goal},
        ])
        for index in range(1, 26):
            await update(h, f"progress-{index}", [{"kind": "progress", "outcome": f"Result {index}"}])
        await update(h, "revision", [
            {"kind": "decision", "choice": "Changed", "source": replacement, "supersedes": 2},
            {"kind": "check", "check_id": "ready", "text": "Ready", "state": "met", "source": check_source},
        ])
        top = await read(h)
        assert [record["sequence"] for record in top["events"]] == list(range(30, 5, -1))
        assert top["next_before"] == 6
        older = await read(h, before=top["next_before"])
        assert [record["sequence"] for record in older["events"]] == list(range(5, 0, -1))
        assert older["next_before"] is None
        assert older["current"] == top["current"] and older["freshness"] == top["freshness"]
        filtered = await read(h, decisions=True)
        assert [(d["sequence"], d["active"]) for d in filtered["events"]] == [(29, True), (2, False)]
        assert filtered["current"] == top["current"]
        for invalid in (0, -1, True, "6"):
            with pytest.raises(ValueError, match="thread_status_invalid"):
                await read(h, before=invalid)

        await tag(h, "replacement", h.thread, "remove")
        await tag(h, "met", h.thread, "remove")
        hidden = await read(h)
        assert hidden["current"]["decisions"] == [] and hidden["current"]["checks"] == []
        assert hidden["freshness"]["operator_messages_since_save"] is None
        assert hidden["events"][0]["sequence"] == 28
        assert (await read(h, decisions=True))["events"][0]["active"] is False


@pytest.mark.asyncio
async def test_freshness_follows_distinct_operator_occurrences_and_coverage(tmp_path):
    from thread_filing import ThreadLedgerFiling
    from store_lifecycle_authority import front_desk_spec
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        await public_thread(h)
        h.store.lifecycle_front_desk = front_desk_spec(h.composite)
        await h.ledger.request("setting.set", {"name": "thread.filing.enabled", "value": "on"}, OPERATOR)
        filing = ThreadLedgerFiling(h.ledger)
        await filing.tick()
        goal = await input_source(h, "goal")
        await filing.tick()
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": goal}])
        before = await read(h)
        assert before["freshness"]["operator_messages_since_save"] == 0
        await input_source(h, "first")
        assert (await read(h))["freshness"]["operator_messages_since_save"] is None
        await input_source(h, "second")
        await input_source(h, "second")  # Exact input replay, same source.
        await filing.tick()
        after = await read(h)
        assert after["freshness"]["operator_messages_since_save"] == 2
        assert after["freshness"]["last_visible_save_at"] == before["freshness"]["last_visible_save_at"]
        await tag(h, "first", h.thread, "remove")
        assert (await read(h))["freshness"]["operator_messages_since_save"] == 1
        await h.ledger.request("setting.set", {"name": "thread.filing.enabled", "value": "off"}, OPERATOR)
        assert (await read(h))["freshness"]["operator_messages_since_save"] is None


@pytest.mark.asyncio
async def test_current_lead_custody_and_closed_operator_read(tmp_path):
    import test_thread_lead_moves as moves
    from test_thread_post_wire import grant

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        objective = {"kind": "objective", "text": "Goal", "source": source}
        await update(h, "initial", [objective])
        old = h.source
        replacement = await moves.seat(h, "replacement")
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await update(h, "wrong", [objective], caller=moves.auth(replacement))
        await command(h, "lead.set", h.thread, stream=replacement[0])
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await update(h, "initial", [objective], caller=moves.auth(old))
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await read(h, caller=moves.auth(old))
        h.source, h.token = replacement, await grant(h, replacement)
        with pytest.raises(ValueError, match="thread_status_key_conflict"):
            await update(h, "initial", [objective])
        assert (await status_cli(h, "status"))["current"]["objective"]["text"] == "Goal"
        await update(h, "result", [{"kind": "progress", "outcome": "Done"}])
        await command(h, "park", h.thread)
        assert (await read(h))["current"]["progress"]["outcome"] == "Done"
        with pytest.raises(ValueError):
            await update(h, "parked", [objective])
        await command(h, "finish", h.thread)
        assert (await read(h, caller=desk))["current"]["progress"]["outcome"] == "Done"


@pytest.mark.asyncio
async def test_exact_ordinary_anchor_never_returns_an_adjacent_row(tmp_path):
    import test_thread_lead_moves as moves
    from test_thread_registry import tag, timeline
    from thread_ledger import timeline_key

    async with daemon(tmp_path) as h:
        await public_thread(h)
        await input_source(h, "first", "Read exactly this")
        await input_source(h, "second", "Adjacent")
        rows = await timeline(h, h.thread, full=True)
        row, = [item for item in rows if item["subject_id"] == "first"]
        anchor = timeline_key(row)
        args = {"thread": h.thread, "full": True, "limit": 1, "anchor_key": anchor}
        result = await h.ledger.request("timeline", args, OPERATOR)
        assert len(result["entries"]) == 1
        assert timeline_key(result["entries"][0]) == anchor
        assert result["entries"][0]["full_text"] and result["entries"][0]["text"] == "Read exactly this"
        for change in ({"limit": 2}, {"full": False}, {"before": anchor[0]}, {"after_key": anchor}):
            with pytest.raises(ValueError, match="thread_after_key_invalid"):
                await h.ledger.request("timeline", args | change, OPERATOR)
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await h.ledger.request("timeline", args, moves.auth(h.source))
        with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
            await h.ledger.request("timeline", args | {"anchor_key": [anchor[0], "absent", *anchor[2:]]}, OPERATOR)
        await tag(h, "first", h.thread, "remove")
        with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
            await h.ledger.request("timeline", args, OPERATOR)
