"""Thread status uses authenticated CLI transport and leaves chat history alone."""

import asyncio
import json
import os
import subprocess
import sys

import pytest

from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command


async def status_cli(h, action, *extra, changes=None, conflict=False):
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
    if conflict:
        assert proc.returncode == 1, (out, err)
        result = json.loads(out)
        assert result["type"] == "thread_ledger.thread.update.error"
        assert result["error_code"] == "thread_revision_conflict"
        return result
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


@pytest.mark.asyncio
async def test_stale_completion_can_be_corrected_through_cli(tmp_path):
    from test_thread_finish import fence

    async with daemon(tmp_path) as h:
        await public_thread(h)
        question = await input_source(h, "first", "Which colour?")
        await input_source(h, "next", "And the door?")
        latest = await input_source(h, "last", "And the trim?")
        changes = [dict(kind="objective", text="Choose colours", source=question),
                   dict(kind="progress", outcome="Suggested sage", done=True, source=question)]

        async def save(**options):
            return await status_cli(h, "update", "--key", "colours", changes=changes, **options)

        await fence(h, "INSERT INTO v2_chat_send_fences(request_id,thread_id) VALUES ('moving',?)")
        assert "latest_source" not in await save(conflict=True)
        await fence(h, "DELETE FROM v2_chat_send_fences WHERE thread_id=?")
        refused = await save(conflict=True)
        assert (await status_cli(h, "status"))["events"] == []
        assert refused["latest_source"] == latest
        # The lead reads what to do. Without these words one repeated the same save four times while the message waited.
        assert refused["error"].startswith("A newer message waits in this thread, answer it first. Nothing was saved.")
        changes[1].update(source=refused["latest_source"], outcome="Sage, white door and trim")
        assert (await save())["changed"] == 2
        assert (await save())["first_sequence"] == 1
        assert len((await status_cli(h, "status"))["events"]) == 2
        # Without done the older message is still a good source.
        early = [dict(kind="progress", outcome="Suggested sage", source=question)]
        assert (await status_cli(h, "update", "--key", "early", changes=early))["changed"] == 1


@pytest.mark.asyncio
async def test_the_help_shows_a_form_that_the_service_accepts(tmp_path):
    """Leads read the help first. In a trial it showed no form, so they guessed seven times and searched the source."""
    from _shared.thread_update_form import example, form, mark

    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal", "Count the apples")
        assert (await status_cli(h, "update", "--key", "form", changes=example(source)))["changed"] == 4
        await status_cli(h, "update", "--key", "mark", changes=[mark(await input_source(h, "thanks", "Thanks"))])
        shown = subprocess.run([sys.executable, "-m", "agent_orch.cli", "thread-ledger", "thread", "update", "--help"],
                               env={**os.environ, "COLUMNS": "80"}, capture_output=True, text=True, timeout=30)
        assert shown.returncode == 0 and form() in shown.stdout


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
        await tag(h, "valid", h.thread, "remove", none_reason="No work lane applies")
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

        await tag(h, "replacement", h.thread, "remove", none_reason="No work lane applies")
        await tag(h, "met", h.thread, "remove", none_reason="No work lane applies")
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
        await tag(h, "first", h.thread, "remove", none_reason="No work lane applies")
        assert (await read(h))["freshness"]["operator_messages_since_save"] == 1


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
        await tag(h, "first", h.thread, "remove", none_reason="No work lane applies")
        with pytest.raises(ValueError, match="thread_ledger_source_unavailable"):
            await h.ledger.request("timeline", args, OPERATOR)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_registered_plus_pending_sources_and_live_operator_read(tmp_path, monkeypatch):
    from pathlib import Path
    import launch
    from smoke.test_connection_logging_socket import _connection
    from test_assistant_composite_addressing import _run
    from test_thread_direct import install_transcript
    from test_thread_plus_manual import Pane
    from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare
    from thread_ledger import timeline_key

    async def journey(h):
        ledger, filing = await prepare(h)
        machine = _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=machine))
        async with clients(h, tmp_path) as ((_, desktop), (_, phone)), operator(h, phone) as client:
            await enable(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            opened = await client.rpc(SPAWN, request_id="status-plus", **choice())
            assert opened["type"] == SPAWN + ".ok", opened
            identity, binding = opened["thread_id"], opened["chat"]
            sid = binding["stream_id"]
            install_transcript(h, monkeypatch)
            for key, words in (("goal", "Create a music composer"), ("decision", "Choose a waveform")):
                sent = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key, text=words)
                assert sent["submission_confirmed"], sent
            await filing.tick()
            token = Path(launch.stream_token_file_for(machine, sid.split(":", 1)[1])).read_text()
            lead_auth = {"from_stream_id": sid, "stream_token": token}
            async with _connection(h.server) as lead:
                ready = await lead.hello(client="agent-orch", subscribe={"snapshot": False, "mode": "rpc"}, **lead_auth)
                assert ready[0]["type"] == "ready"
                rows = (await lead.rpc("thread_ledger.timeline", thread=identity, **lead_auth))["entries"]
                sources = {row["subject_id"]: {field: row[field] for field in
                                               ("subject_kind", "subject_stream", "subject_id")}
                           for row in rows if row["subject_kind"] == "direct_message"}
                assert list(sorted(sources)) == ["decision", "goal"]
                # Both source identities exist before any assistant final reply.
                assert not any(row["subject_kind"] == "direct_reply" for row in rows)
                result = await lead.rpc("thread_ledger.thread.update", thread_id=identity,
                                        key="native-initial", changes=[
                                            {"kind": "objective", "text": "Music composer", "source": sources["goal"]},
                                            {"kind": "decision", "choice": "Waveform", "source": sources["decision"]},
                                            {"kind": "progress", "outcome": "Waveform selected", "source": sources["decision"]},
                                        ], **lead_auth)
                assert result["type"] == "thread_ledger.thread.update.ok", result
                live = await client.rpc("thread_ledger.thread.status", thread_id=identity)
                assert live["type"] == "thread_ledger.thread.status.ok", live
                assert live["current"]["objective"]["source"]["subject_id"] == "goal"
                assert live["current"]["decisions"][0]["source"]["subject_id"] == "decision"
                assert live["freshness"]["operator_messages_since_save"] == 0
                overview = await client.rpc("thread_ledger.thread.list", overview=True, include_context=True)
                row, = [row for row in overview["threads"] if row["thread_id"] == identity]
                assert row["status_preview"] == "Waveform selected"
                for checker, error in ((lambda c, s: True, "thread_public_append_unauthorized"),
                                       (lambda c, s: None, "thread_public_append_audience_unavailable")):
                    ledger.public_append_standing_checker = checker
                    refused = await lead.rpc("thread_ledger.thread.update", thread_id=identity, key="standing",
                                             changes=[{"kind": "progress", "outcome": "No"}], **lead_auth)
                    assert refused["error_code"] == error
                ledger.public_append_standing_checker = lambda c, s: False
                denied = await client.rpc("thread_ledger.thread.update", thread_id=identity, key="operator",
                                          changes=[{"kind": "progress", "outcome": "No"}])
                assert denied["error_code"] == "thread_ledger_unauthorized"
                full = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
                row, = [item for item in full["entries"] if item["subject_id"] == "decision"]
                anchored = await client.rpc("thread_ledger.timeline", thread=identity, full=True, limit=1,
                                             anchor_key=timeline_key(row))
                if row.get("full_text"):
                    assert anchored["entries"][0]["text"] == "Choose a waveform"
                    assert timeline_key(anchored["entries"][0]) == timeline_key(row)
                else:
                    assert anchored["error_code"] == "thread_ledger_source_unavailable"
            async with operator(h, desktop) as other_client:
                result = await other_client.rpc("thread_ledger.thread.status", thread_id=identity)
                assert result["current"] == live["current"]
            for key in ("next-1", "next-2", "next-2"):
                sent = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key, text=key)
                assert sent["submission_confirmed"]
            await filing.tick()
            counted = await client.rpc("thread_ledger.thread.status", thread_id=identity)
            assert counted["freshness"]["operator_messages_since_save"] == 2

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_v2_voice_sources_restart_and_exact_operator_tap(tmp_path, monkeypatch):
    import test_send_semantics
    import hashlib
    from store import Store, STREAM_TOKEN_HASH_VERSION
    from test_advisor_rule_forward import operator
    from test_thread_wiring import TOKEN
    from smoke.test_connection_logging_socket import _connection
    from test_assistant_composite_addressing import SEAT_B, _run
    from test_thread_answer import READ, bind, reference
    from test_thread_direct import prepare
    from test_thread_overlap import restart
    from test_thread_record import APPEND, enable, opened
    from test_thread_start import clients

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "status.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        identity = await opened(h, "Music composer")
        await enable(h)
        async with clients(h, tmp_path) as (_, (credential, phone)), operator(h, phone) as client:
            disabled = await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            assert disabled["type"] == "thread_ledger.setting.set.ok"
            first = await client.rpc("thread_ledger." + APPEND, thread_id=identity, request_id="voice-1",
                                     input="Build the composer", voice={"duration_s": 4})
            second = await client.rpc("thread_ledger." + APPEND, thread_id=identity, request_id="second",
                                      input="Choose a waveform")
            assert first["state"] == second["state"] == "saved"
            sequence = await bind(h, identity)
            assert await h.store.grant_stream_token(*SEAT_B.split(":"),
                hashlib.sha256(TOKEN.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION) == "ok"
            async with _connection(h.server) as lead:
                await lead.hello(client="agent-orch", from_stream_id=SEAT_B, stream_token=TOKEN,
                                 subscribe={"snapshot": False, "mode": "rpc"})
                voice = await lead.rpc("thread_ledger." + READ, **reference(first, sequence))
                other = await lead.rpc("thread_ledger." + READ, **reference(second, sequence))
                assert voice["type"] == "thread_ledger.thread.read.v2.ok", voice
                assert other["type"] == "thread_ledger.thread.read.v2.ok", other
                assert voice["input"] == "Build the composer" and voice["voice"] == {"duration_s": 4.0}
                assert other["input"] == "Choose a waveform"
                sources = {item["subject_id"]: {field: item[field] for field in
                                               ("subject_kind", "subject_stream", "subject_id")}
                           for item in voice["entries"] if item["subject_kind"] == "operator_message"}
                assert set(sources) == {"voice-1", "second"}
                assert not h.tmux.inputs
                changes = [{"kind": "objective", "text": voice["input"], "source": sources["voice-1"]},
                           {"kind": "decision", "choice": other["input"], "source": sources["second"]}]
                saved = await lead.rpc("thread_ledger.thread.update", thread_id=identity, key="voice-batch",
                                   changes=changes)
                assert saved["type"] == "thread_ledger.thread.update.ok", saved
                before = await client.rpc("thread_ledger.thread.status", thread_id=identity)
                assert before["current"]["objective"]["source"]["subject_id"] == "voice-1"
            ledger, _ = await restart(h, ledger)
            h.server.handlers.update(ledger.wire_handlers())
            after = await client.rpc("thread_ledger.thread.status", thread_id=identity)
            assert after["current"] == before["current"] and after["events"] == before["events"]
            objective = after["current"]["objective"]["source"]
            anchor = [objective["happened_at"], objective["subject_id"],
                      objective["subject_kind"], objective["subject_stream"]]
            exact = await client.rpc("thread_ledger.timeline", thread=identity, full=True,
                                     limit=1, anchor_key=anchor)
            assert exact["type"] == "thread_ledger.timeline.ok", exact
            assert len(exact["entries"]) == 1 and exact["entries"][0]["full_text"]
            assert exact["entries"][0]["text"] == "Build the composer"
            assert exact["entries"][0]["voice"] == {"duration_s": 4.0}
            async with _connection(h.server) as lead:
                await lead.hello(client="agent-orch", from_stream_id=SEAT_B, stream_token=TOKEN,
                                 subscribe={"snapshot": False, "mode": "rpc"})
                replay = await lead.rpc("thread_ledger.thread.update", thread_id=identity, key="voice-batch",
                                    changes=changes)
                assert replay["first_sequence"] == saved["first_sequence"]
                assert replay["last_sequence"] == saved["last_sequence"]
            assert not h.tmux.inputs
            h.server.operator_credential_registry.revoke(credential)
            denied = await client.rpc("thread_ledger.thread.status", thread_id=identity)
            assert denied["type"].endswith(".error") and "current" not in denied
            denied = await client.rpc("thread_ledger.timeline", thread=identity, full=True, limit=1, anchor_key=anchor)
            assert denied["type"].endswith(".error") and "entries" not in denied

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_source_and_lead_rechecked_after_read_snapshot(tmp_path, monkeypatch):
    import test_thread_lead_moves as moves
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "initial", [{"kind": "objective", "text": "Goal", "source": source}])
        original = h.store.read_feature
        changed = False

        async def retag(fn, **kwargs):
            nonlocal changed
            result = await original(fn, **kwargs)
            if not changed and isinstance(result, dict) and "freshness" in result:
                changed = True
                await tag(h, "goal", h.thread, "remove", none_reason="No work lane applies")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(h.store, "read_feature", retag)
            with pytest.raises(ValueError, match="thread_status_source_unavailable"):
                await read(h)
        assert changed and (await read(h))["current"]["objective"] is None
        await tag(h, "goal", h.thread)
        changed = False

        async def replace(fn, **kwargs):
            nonlocal changed
            result = await original(fn, **kwargs)
            if not changed and isinstance(result, dict) and "freshness" in result:
                changed = True
                await command(h, "lead.clear", h.thread)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(h.store, "read_feature", replace)
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await read(h, caller=moves.auth(h.source))
        assert changed
        assert (await read(h))["current"]["objective"]["text"] == "Goal"


@pytest.mark.asyncio
async def test_private_thread_never_reads_or_writes_status(tmp_path):
    import test_thread_lead_moves as moves

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "initial", [{"kind": "objective", "text": "Goal", "source": source}])

        def mark_private(conn):
            with conn:
                conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                             (h.thread, "private-start", "operator:fixture", "digest", "{}"))

        await h.store.submit(mark_private)
        for caller in (OPERATOR, desk, moves.auth(h.source)):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await read(h, caller=caller)
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await update(h, "private", [{"kind": "progress", "outcome": "No"}])


@pytest.mark.asyncio
async def test_batch_and_frame_bounds_do_not_skip_visible_events(tmp_path, monkeypatch):
    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal")
        goal = {"kind": "objective", "text": "Goal", "source": source}
        oversized = [goal] + [{"kind": "check", "check_id": f"check-{i}", "text": "x" * 500,
                              "state": "open", "source": source} for i in range(35)]
        with pytest.raises(ValueError, match="thread_status_invalid"):
            await update(h, "oversized", oversized)
        assert (await read(h))["events"] == []
        await update(h, "initial", [goal])
        for index in range(10):
            await update(h, f"progress-{index}", [{"kind": "progress", "outcome": str(index) + "x" * 400}])
        complete = await read(h)
        monkeypatch.setattr("server.WS_MAX_SIZE", 1800)
        observed = []
        args = {}
        while True:
            page = await read(h, **args)
            assert page["current"] == complete["current"]
            assert page["freshness"] == complete["freshness"]
            assert page["events"]
            assert len(json.dumps({"type": "thread_ledger.thread.status.ok", **page}).encode()) <= 1800
            observed.extend(record["sequence"] for record in page["events"])
            if page["next_before"] is None:
                break
            args = {"before": page["next_before"]}
        assert observed == list(range(11, 0, -1))


def test_protected_home_is_outside_status_scope(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
    from test_thread_assets import protected_home
    from test_thread_direct import prepare
    from test_thread_record import rpc

    async def journey(h):
        await prepare(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        identity = await protected_home(h, tmp_path, monkeypatch)
        desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        lead = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
        for caller in (OPERATOR, desk):
            with pytest.raises(VerbError, match="thread_not_found"):
                await rpc(h, "thread.status", caller, thread_id=identity)
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.status", lead, thread_id=identity)
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.update", lead, thread_id=identity, key="home",
                      changes=[{"kind": "progress", "outcome": "No"}])

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_merged_survivor_keeps_writing_under_its_current_lead(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "initial", [{"kind": "objective", "text": "Goal", "source": source}])
        other = (await command(h, "open", caller=desk, title="Other"))["thread_id"]
        first = await command(h, "show", other)
        survivor = await command(h, "show", h.thread)
        await command(h, "merge", other, caller=desk, survivor_id=h.thread, request_id="join",
                      expected_revision=first["revision"], expected_survivor_revision=survivor["revision"],
                      reason="Synthetic merge")
        await update(h, "merged", [{"kind": "progress", "outcome": "Still here"}])
        assert (await read(h))["current"]["progress"]["outcome"] == "Still here"


@pytest.mark.asyncio
async def test_unrelated_seat_receives_one_refusal_for_every_thread_state(tmp_path):
    from test_thread_lead_moves import auth, seat

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        other = (await command(h, "open", caller=desk, title="Unrelated"))["thread_id"]
        other_seat = await seat(h, "other-lead")
        await command(h, "lead.set", other, stream=other_seat[0])
        caller = auth(other_seat)

        async def probe(identity):
            with pytest.raises(ValueError) as read_error:
                await command(h, "status", identity, caller=caller)
            with pytest.raises(ValueError) as write_error:
                await command(h, "update", identity, caller=caller, key="probe",
                              changes=[{"kind": "progress", "outcome": "No"}])
            return str(read_error.value), str(write_error.value)

        live = await probe(h.thread)
        absent = await probe("thr-" + "0" * 32)
        await command(h, "park", h.thread)
        parked = await probe(h.thread)
        await command(h, "finish", h.thread)
        closed = await probe(h.thread)
        assert live == absent == parked == closed == ("thread_ledger_unauthorized",) * 2


@pytest.mark.usefixtures("virtual_submission_clock")
def test_exact_source_rechecks_full_authority_after_snapshot(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_assistant_composite_addressing import _run
    from test_thread_direct import prepare
    from test_thread_record import APPEND, opened, enable, rpc
    from thread_ledger import timeline_key

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h)
        await enable(h)
        await rpc(h, APPEND, thread_id=identity, request_id="source", input="Exact source text")
        page = await rpc(h, "timeline", thread=identity, full=True)
        row, = [item for item in page["entries"] if item["subject_id"] == "source"]
        assert row["full_text"] is True
        args = dict(thread=identity, full=True, limit=1, anchor_key=timeline_key(row))
        assert (await rpc(h, "timeline", **args))["entries"][0]["text"] == "Exact source text"
        original = h.store.read_feature
        changed = False

        async def revoke(fn, **kwargs):
            nonlocal changed
            result = await original(fn, **kwargs)
            if not changed and isinstance(result, dict) and "entries" in result:
                changed = True
                ledger.public_append_standing_checker = lambda conn, key: key == identity
            return result

        with monkeypatch.context() as patch:
            patch.setattr(h.store, "read_feature", revoke)
            with pytest.raises(VerbError, match="unauthorized|unavailable"):
                await rpc(h, "timeline", **args)
        assert changed

    _run(tmp_path, journey, front_desk=True)


async def list_status_row(h, *, caller=OPERATOR, view=None):
    args = {"overview": True, "include_context": True}
    if view is not None:
        args["view"] = view
    result = await command(h, "list", caller=caller, **args)
    return next(row for row in result["threads"] if row["thread_id"] == h.thread)


@pytest.mark.asyncio
async def test_list_projects_only_current_proven_progress(tmp_path):
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        goal = await input_source(h, "list-goal")
        progress = await input_source(h, "list-progress")
        before = await list_status_row(h)
        assert "status_preview" not in before
        await update(h, "list-objective", [{"kind": "objective", "text": "Objective not a preview", "source": goal}])
        await update(h, "list-result", [{"kind": "progress", "result": "  Waveform\u2003  ready  ",
                                         "next": "Next private planning detail", "owner": "Owner", "source": progress}])
        for view in (None, "open_attention"):
            row = await list_status_row(h, view=view)
            assert row["status_preview"] == "Waveform ready"
            assert {key: value for key, value in row.items() if key != "status_preview"} == before
        assert "status_preview" not in await list_status_row(h, caller=desk)
        await update(h, "list-outcome", [{"kind": "progress", "outcome": "🎵" * 170}])
        expected = "🎵" * 159 + "…"
        assert (await list_status_row(h))["status_preview"] == expected
        await update(h, "list-removed", [{"kind": "progress", "outcome": "Newest hidden", "source": progress}])
        await tag(h, "list-progress", h.thread, "remove", none_reason="No work lane applies")
        assert "status_preview" not in await list_status_row(h)
        assert (await read(h))["current"]["progress"] is None


@pytest.mark.asyncio
async def test_list_unknown_questions_do_not_claim_false_attention(tmp_path):
    async with daemon(tmp_path) as h:
        await public_thread(h)
        h.ledger.questions_path = None
        row = await list_status_row(h, view="open_attention")
        assert "waiting" not in row
        h.ledger.questions_path = tmp_path / "missing-questions.sqlite"
        row = await list_status_row(h)
        assert "waiting" not in row


@pytest.mark.asyncio
async def test_list_preview_source_is_rechecked_after_snapshot(tmp_path, monkeypatch):
    from test_thread_registry import tag

    async with daemon(tmp_path) as h:
        await public_thread(h)
        goal = await input_source(h, "list-goal")
        source = await input_source(h, "list-source")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": goal}])
        await update(h, "progress", [{"kind": "progress", "outcome": "Visible until correction", "source": source}])
        assert (await list_status_row(h))["status_preview"] == "Visible until correction"
        original = h.store.read_feature
        checked = False

        async def changed(fn, **kwargs):
            nonlocal checked
            result = await original(fn, **kwargs)
            if not checked and isinstance(result, dict) and h.thread in result:
                checked = True
                await tag(h, "list-source", h.thread, "remove")
            return result

        monkeypatch.setattr(h.store, "read_feature", changed)
        assert "status_preview" not in await list_status_row(h)
        assert checked


@pytest.mark.asyncio
async def test_list_preview_private_owner_and_other_both_omit(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "list-goal")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": source}])
        await update(h, "progress", [{"kind": "progress", "outcome": "Before private change"}])
        assert (await list_status_row(h))["status_preview"] == "Before private change"

        def make_private(conn):
            with conn:
                conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                             (h.thread, "private-list", "operator:fixture", "digest", "{}"))

        await h.store.submit(make_private)
        for caller in (OPERATOR, {"operator_authenticated": True, "operator_principal": "operator:other"}, desk):
            assert "status_preview" not in await list_status_row(h, caller=caller)


@pytest.mark.asyncio
async def test_list_preview_batch_window_and_malformed_newest(tmp_path):
    import thread_status as status

    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": source}])
        await update(h, "older-progress", [{"kind": "progress", "outcome": "Older progress"}])
        for index in range(status.PREVIEW_BATCH_LIMIT):
            await update(h, f"check-{index}", [{"kind": "check", "check_id": "repeated",
                                               "text": f"Check {index}", "state": "open", "source": source}])
        assert "status_preview" not in await list_status_row(h)
        await update(h, "newest", [{"kind": "progress", "outcome": "New progress"}])
        assert (await list_status_row(h))["status_preview"] == "New progress"
        await update(h, "malformed", [{"kind": "progress", "outcome": "Will be corrupted"}])

        def corrupt(conn):
            with conn:
                conn.execute("""UPDATE v2_thread_status_batches
                    SET changes_json=json_set(changes_json,'$[0].outcome',NULL)
                    WHERE thread_id=? AND retry_key='malformed'""", (h.thread,))

        await h.store.submit(corrupt)
        assert "status_preview" not in await list_status_row(h)


@pytest.mark.asyncio
async def test_list_preview_bounded_batch_query_across_rows(tmp_path, monkeypatch):
    import thread_status as status

    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": source}])
        await update(h, "progress", [{"kind": "progress", "outcome": "Old row"}])
        original = h.store.read_feature
        candidate_queries = []

        async def trace(fn, **kwargs):
            if fn.__name__ not in {"read_previews", "confirm_previews"}:
                return await original(fn, **kwargs)

            def traced(conn):
                queries = []
                conn.set_trace_callback(queries.append)
                try:
                    return fn(conn)
                finally:
                    conn.set_trace_callback(None)
                    candidate_queries.extend(q for q in queries if "CROSS JOIN v2_thread_status_batches b" in q)

            return await original(traced, **kwargs)

        monkeypatch.setattr(h.store, "read_feature", trace)
        assert (await list_status_row(h))["status_preview"] == "Old row"
        assert len(candidate_queries) == 2  # One bounded selection per fresh snapshot.
        candidate_queries.clear()
        for index in range(status.PREVIEW_ROW_LIMIT):
            await command(h, "open", caller=desk, title=f"Other {index}")
        result = await command(h, "list", overview=True, include_context=True)
        assert len(result["threads"]) > status.PREVIEW_ROW_LIMIT
        row, = [row for row in result["threads"] if row["thread_id"] == h.thread]
        assert "status_preview" not in row
        assert len(candidate_queries) == 1  # The first window contains no progress.


@pytest.mark.asyncio
async def test_list_keeps_rows_on_optional_reader_failure(tmp_path, monkeypatch):
    from store import FeatureReadTimeout

    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": source}])
        await update(h, "progress", [{"kind": "progress", "outcome": "Visible"}])
        assert (await list_status_row(h))["status_preview"] == "Visible"
        original = h.store.read_feature

        async def timeout(fn, **kwargs):
            if fn.__name__ == "read_previews":
                raise FeatureReadTimeout("preview reader stalled")
            return await original(fn, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(h.store, "read_feature", timeout)
            row = await list_status_row(h)
            assert row["thread_id"] == h.thread and "status_preview" not in row
        # A replica without the authored status table still returns its list.
        await h.store.submit(lambda conn: conn.execute("DROP TABLE v2_thread_status_batches").fetchall())
        row = await list_status_row(h)
        assert row["thread_id"] == h.thread and "status_preview" not in row


def test_list_preview_frame_budget_keeps_existing_rows(monkeypatch):
    import server
    import thread_status as status

    result = {"threads": [{"thread_id": "first", "title": "One"},
                          {"thread_id": "second", "title": "Two"}]}
    baseline = len(json.dumps({"type": "thread_ledger.thread.list.ok", **result}).encode())
    cost = len(json.dumps({"status_preview": "Visible"}).encode())
    monkeypatch.setattr(server, "WS_MAX_SIZE", baseline + cost)
    status.attach_list_previews(result, {"first": "Visible", "second": "Too much"}, {})
    assert result["threads"] == [{"thread_id": "first", "title": "One", "status_preview": "Visible"},
                                 {"thread_id": "second", "title": "Two"}]


@pytest.mark.usefixtures("virtual_submission_clock")
def test_list_preview_revoked_operator_clears_optional_projection(tmp_path, monkeypatch):
    from test_advisor_rule_forward import operator
    from test_assistant_composite_addressing import _run
    from test_thread_answer import bind, seat
    from test_thread_direct import prepare
    from test_thread_record import APPEND, enable, opened, rpc
    from test_thread_start import clients

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        identity = await opened(h, "Credential proof")
        await enable(h)
        async with clients(h, tmp_path) as (_, (credential, phone)), operator(h, phone) as client:
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            await client.rpc("thread_ledger." + APPEND, thread_id=identity, request_id="goal", input="Goal")
            await bind(h, identity)
            source = {"subject_kind": "operator_message", "subject_stream": "thread:" + identity, "subject_id": "goal"}
            await rpc(h, "thread.update", seat(h), thread_id=identity, key="goal", changes=[
                {"kind": "objective", "text": "Goal", "source": source},
                {"kind": "progress", "outcome": "Operator may see this", "source": source}])
            options = {"overview": True, "include_context": True}
            result = await client.rpc("thread_ledger.thread.list", **options)
            row, = [row for row in result["threads"] if row["thread_id"] == identity]
            assert row["status_preview"] == "Operator may see this"
            original = h.store.read_feature
            revoked = False

            async def revoke(fn, **kwargs):
                nonlocal revoked
                result = await original(fn, **kwargs)
                if not revoked and fn.__name__ == "read_previews" and identity in result:
                    revoked = True
                    h.server.operator_credential_registry.revoke(credential)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(h.store, "read_feature", revoke)
                result = await client.rpc("thread_ledger.thread.list", **options)
            assert revoked
            assert result["error_code"] == "thread_ledger_unauthorized"
            assert "threads" not in result

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_list_preview_newer_progress_before_confirm_omits_stale_text(tmp_path, monkeypatch):
    async with daemon(tmp_path) as h:
        await public_thread(h)
        source = await input_source(h, "goal")
        await update(h, "objective", [{"kind": "objective", "text": "Goal", "source": source}])
        await update(h, "old", [{"kind": "progress", "outcome": "Old progress"}])
        original = h.store.read_feature
        changed = False

        async def revise(fn, **kwargs):
            nonlocal changed
            result = await original(fn, **kwargs)
            if not changed and fn.__name__ == "read_previews" and h.thread in result:
                changed = True
                await update(h, "new", [{"kind": "progress", "outcome": "New progress"}])
            return result

        with monkeypatch.context() as patch:
            patch.setattr(h.store, "read_feature", revise)
            assert "status_preview" not in await list_status_row(h)
        assert changed
        assert (await list_status_row(h))["status_preview"] == "New progress"


def test_list_origin_attention_agrees_across_views(tmp_path):
    from test_thread_filing import run_with_questions, seed_question
    from test_thread_registry import configure, opened

    async def journey(h, db):
        await configure(h)
        identity = await opened(h, "Origin only")
        seed_question(db, "origin-only")
        with db._conn:
            db._conn.execute("UPDATE agent_questions SET origin_thread_id=? WHERE question_id='origin-only'", (identity,))
        options = dict(overview=True, include_context=True)
        for args in (options, dict(options, view="open_attention"), dict(options, state="open", view="open_attention")):
            row, = (await command(h, "list", **args))["threads"]
            assert row["waiting"] is True

    run_with_questions(tmp_path, journey)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_list_revoked_attention_without_progress(tmp_path, monkeypatch):
    from contextlib import closing
    from _shared.notifications_store import NotificationStore
    from test_advisor_rule_forward import operator
    from test_assistant_composite_addressing import _run
    from test_thread_direct import prepare
    from test_thread_filing import seed_question
    from test_thread_record import opened, rpc
    from test_thread_start import clients

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h, "Attention only")
        shown = await rpc(h, "thread.show", thread_id=identity)
        parked = await rpc(h, "thread.park", thread_id=identity, request_id="park-attention",
                           expected_revision=shown["revision"], reason="Operator decision", due_at="2099-01-01T00:00:00Z")
        assert parked["state"] == "parked"
        h.ledger.questions_path = str(tmp_path / "proof.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            seed_question(db, "origin-only")
            with db._conn:
                db._conn.execute("UPDATE agent_questions SET origin_thread_id=? WHERE question_id='origin-only'", (identity,))
        async with clients(h, tmp_path) as (_, (credential, phone)), operator(h, phone) as client:
            options = dict(overview=True, include_context=True, view="open_attention")
            before = await client.rpc("thread_ledger.thread.list", **options)
            row, = [row for row in before["threads"] if row["thread_id"] == identity]
            assert row["waiting"] is True and row["state"] == "parked"
            original = h.store.read_feature
            revoked = False

            async def revoke(fn, **kwargs):
                nonlocal revoked
                result = await original(fn, **kwargs)
                if not revoked and fn.__name__ == "read_previews":
                    h.server.operator_credential_registry.revoke(credential)
                    revoked = True
                return result

            with monkeypatch.context() as patch:
                patch.setattr(h.store, "read_feature", revoke)
                result = await client.rpc("thread_ledger.thread.list", **options)
            assert revoked
            assert result["error_code"] == "thread_ledger_unauthorized"
            assert "threads" not in result

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_list_malformed_pointer_omits_only_its_progress(tmp_path):
    async with daemon(tmp_path) as h:
        desk = await public_thread(h)
        source = await input_source(h, "progress-source")
        await update(h, "one", [{"kind": "objective", "text": "Goal", "source": source},
                               {"kind": "progress", "outcome": "Visible", "source": source}])
        assert (await list_status_row(h))["status_preview"] == "Visible"
        other = (await command(h, "open", caller=desk, title="Other"))["thread_id"]
        baseline = await command(h, "list", overview=True, include_context=True)
        identities = {row["thread_id"] for row in baseline["threads"]}
        def sibling(conn):
            stamp = "2026-12-22T10:00:00Z"
            records = [{"kind": "objective", "text": "Other goal", "sequence": 1, "saved_at": stamp, "source": None},
                       {"kind": "progress", "outcome": "Other visible", "sequence": 2, "saved_at": stamp, "source": None}]
            with conn:
                conn.execute("INSERT INTO v2_thread_status_batches VALUES (?,?, 'node:writer','g','digest',1,2,?,'null',?)",
                             (other, "other-progress", stamp, json.dumps(records)))
        await h.store.submit(sibling)
        for malformed in ("[]", "not JSON"):
            def corrupt(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_entries SET pointer_json=? WHERE subject_kind='operator_message' AND subject_id='progress-source'", (malformed,))
            await h.store.submit(corrupt)
            result = await command(h, "list", overview=True, include_context=True)
            assert {row["thread_id"] for row in result["threads"]} == identities
            previews = {row["thread_id"]: row["status_preview"] for row in result["threads"] if "status_preview" in row}
            assert previews == {other: "Other visible"}


def test_list_question_source_batch_proof_does_not_scan_filing_history(tmp_path):
    import thread_status as status
    import thread_tags as tags
    from test_thread_filing import run_with_questions, seed_question
    from test_thread_registry import configure, opened

    async def journey(h, db):
        await configure(h)
        identities = [await opened(h, f"Thread {index}") for index in range(12)]
        keys = [f"list-proof-{index}" for index in range(len(identities))]
        for key in keys:
            seed_question(db, key)
        sources = [tags.question_entry(tags.question_row(db._conn, key)) for key in keys]
        stamp = "2026-12-22T10:00:00Z"

        def seed(conn, pairs):
            with conn:
                for identity, entry in pairs:
                    tags.ensure_entry(conn, entry)
                    conn.execute("""INSERT INTO v2_thread_tags(subject_kind,subject_stream,subject_id,
                        target_kind,target_id,origin,set_by,set_at) VALUES ('question','',?,'thread',?,'manual','operator:fixture',?)""",
                        (entry.subject[2], identity, stamp))
                    source = dict(zip(status.SOURCE_FIELDS, entry.subject), happened_at=tags.timestamp(tags.instant(entry.happened_at)))
                    records = [{"kind": "objective", "text": "Goal", "sequence": 1, "saved_at": stamp, "source": source},
                               {"kind": "progress", "outcome": "Proven", "sequence": 2, "saved_at": stamp, "source": source}]
                    conn.execute("INSERT INTO v2_thread_status_batches VALUES (?,?, 'node:writer','g','digest',1,2,?,'null',?)",
                                 (identity, "proof", stamp, json.dumps(records)))

        async def measure():
            original = h.store.read_feature
            reads = {}

            async def traced(fn, **kwargs):
                if fn.__name__ not in {"read_previews", "confirm_previews"}:
                    return await original(fn, **kwargs)
                def wrapper(conn):
                    statements, ticks = [], [0]
                    conn.set_trace_callback(statements.append)
                    def count():
                        ticks[0] += 1
                        return 0
                    conn.set_progress_handler(count, 100)
                    try:
                        return fn(conn)
                    finally:
                        conn.set_trace_callback(None)
                        conn.set_progress_handler(None, 0)
                        assert not any("AS members CROSS JOIN" in sql or "AS title" in sql for sql in statements)
                        reads[fn.__name__] = (len(statements), ticks[0])
                return await original(wrapper, **kwargs)

            h.store.read_feature = traced
            try:
                reply = await command(h, "list", overview=True, include_context=True, view="open_attention")
            finally:
                h.store.read_feature = original
            return sum(row.get("status_preview") == "Proven" for row in reply["threads"]), reads

        await h.store.submit(lambda conn: seed(conn, zip(identities[:1], sources[:1])))
        one, cost_one = await measure()
        await h.store.submit(lambda conn: seed(conn, zip(identities[1:], sources[1:])))
        many, cost_many = await measure()
        assert (one, many) == (1, len(identities))
        assert {key: value[0] for key, value in cost_one.items()} == {key: value[0] for key, value in cost_many.items()}

        def dense(conn):
            with conn:
                conn.executemany("INSERT INTO v2_thread_events(thread_id,operation,actor,created_at) VALUES (?,'filed','operator:fixture',?)",
                                 ((identity, stamp) for identity in identities for _ in range(500)))
        await h.store.submit(dense)
        dense_count, dense_cost = await measure()
        assert dense_count == many
        assert {key: value[0] for key, value in dense_cost.items()} == {key: value[0] for key, value in cost_many.items()}
        assert all(dense_cost[key][1] <= value[1] + 2 for key, value in cost_many.items())

    run_with_questions(tmp_path, journey)
