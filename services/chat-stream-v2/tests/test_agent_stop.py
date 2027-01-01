"""A stopped agent gets no key, starts nothing and has no report accepted, whichever way it comes in."""

import ast
import asyncio
from contextlib import suppress
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

import agent_refusals
import agent_stop
import codex_guard
from claude_jsonl_norm import normalize_claude_jsonl_record
from codex_guard import CodexGuard
from codex_guard_world import (AGENT, DESK, HOST, LEAD, NATIVE, PEER, Terminal, message, play, refusal, settings, turn)
from codex_model_reader import RemoteReader, read_transcript
from comms import Comms
from outbound_notices import OutboundNoticeQueue
from routing_integrity import RoutingIntegrity
from sessions import VerbError
from spawnctl import SpawnCtl
from store_specs import session_row_conn
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_outbound_notices import _config, _RecordingComms
import test_thread_assets as cards
import test_thread_replace as replacing
import test_thread_direct as private
from test_thread_direct import close_lead
from test_thread_finish import finish
from test_thread_overlap import restart
from test_thread_record import APPEND, OPERATOR, opened, rpc
from test_thread_task import case
from test_thread_work_notice import notices
import thread_leads
import thread_replace
import thread_resume
import thread_staffing
import thread_tags as tags

SERVICE = Path(agent_stop.__file__).parent
LUNA = ("gpt-6-luna", "medium")


async def refused(call):
    with pytest.raises(VerbError) as caught:
        await call
    return caught.value


async def drift(world):
    world.write(turn(*LUNA))
    await world.guard.catch_up(world.agent)


async def lifted_before(store, stream_id):
    """The desk cleared this agent with the lift of an earlier version."""
    def lift(conn):
        with conn:
            agent_stop.lift(conn, stream_id, DESK, "Settled", agent_stop.stamp())
            agent_refusals.migrate(conn)  # The start of this version after it.
            return None, None
    await store.agents.change(stream_id, store.submit(lift))


# -- keys ------------------------------------------------------------------

KEYS = {
    "send": lambda tmux: tmux.paste("agent", "work"),
    "tell_with_receipt": lambda tmux: tmux.paste("agent", "work", preserve_newlines=True, before_body=nothing),
    "compaction": lambda tmux: tmux.paste_compact("agent", "/compact"),
    "retry": lambda tmux: tmux.send_enter("agent"),
    "send_now": lambda tmux: tmux.run("send-keys", "-t", "=agent:", "C-x", "C-s"),
    "raw_enter": lambda tmux: tmux.run("send-keys", "-t", "=agent:.%1", "Enter"),
}


async def nothing():
    return None


@pytest.mark.parametrize("way", KEYS)
def test_no_way_in_types_into_a_stopped_agent(tmp_path, way) -> None:
    async def scenario(world):
        await drift(world)
        tmux = Terminal(world)
        error = await refused(KEYS[way](tmux))
        assert (error.code, error.extra["phase"]) == (agent_stop.STOPPED, "not_started")
        assert "front desk can lift" in str(error)
        assert tmux.effects == []
        # Interrupting stays possible, and other agents are not affected.
        await tmux.run("send-keys", "-t", "=agent:", "Escape")
        await tmux.paste("lead", "work")
        assert tmux.effects == ["Escape", "paste-buffer", "Enter"]
    play(tmp_path, scenario)


def test_input_asks_only_for_the_stored_stop(tmp_path) -> None:
    async def scenario(world):
        world.write(turn(*LUNA))  # The reader has not come to it yet.
        tmux = Terminal(world)
        await tmux.paste("agent", "work")
        await world.guard.catch_up(AGENT)
        assert (await refused(tmux.paste("agent", "work"))).code == agent_stop.STOPPED
        assert tmux.effects == ["paste-buffer", "Enter"] and await world.told() == {DESK: 1, LEAD: 1}
    play(tmp_path, scenario)


def test_a_stop_during_the_preparation_wins(tmp_path) -> None:
    async def scenario(world):
        tmux = Terminal(world, capture_pane=lambda: drift(world))
        assert (await refused(tmux.paste("agent", "work"))).extra["phase"] == "not_started"
        assert tmux.effects == []
    play(tmp_path, scenario)


def test_a_stop_after_the_paste_leaves_the_message_uncertain(tmp_path) -> None:
    async def scenario(world):
        looks = []

        async def second_look():
            looks.append(1)
            if len(looks) == 2:
                await drift(world)
        tmux = Terminal(world, capture_pane=second_look)
        assert (await refused(tmux.paste("agent", "work"))).extra["phase"] == "body_maybe_pasted"
        assert tmux.effects == ["paste-buffer"]
    play(tmp_path, scenario)


# -- starts ----------------------------------------------------------------

@pytest.mark.parametrize("first", ["start", "stop"])
def test_no_start_follows_a_stored_stop(tmp_path, first) -> None:
    async def scenario(world):
        began, release = asyncio.Event(), asyncio.Event()

        async def slow():
            began.set()
            await release.wait()
        tmux = Terminal(world, new_session=slow)
        if first == "start":
            start = asyncio.create_task(tmux.new_session("child", "codex", depends_on=(AGENT,)))
            await began.wait()
            stopping = asyncio.create_task(drift(world))
            await asyncio.sleep(0.2)
            # The stop waits for the command, so it is stored after the start and not in the middle.
            assert world.stop() is None and await world.sql("SELECT 1 FROM v2_routing_integrity") == []
            release.set()
            await start
            await stopping
            assert world.stop() is not None and tmux.effects == ["new-session"]
        else:
            async with world.store.agents.lock(AGENT):
                stopping = asyncio.create_task(drift(world))
                await asyncio.sleep(0.05)
                start = asyncio.create_task(tmux.new_session("child", "codex", depends_on=(AGENT,)))
                await asyncio.sleep(0.05)
            assert (await refused(start)).code == agent_stop.STOPPED
            await stopping
            assert tmux.effects == []
    play(tmp_path, scenario)


def test_a_waiting_start_asks_again_at_every_attempt(tmp_path) -> None:
    async def scenario(world):
        tmux = Terminal(world)
        await tmux.new_session("first", "codex", depends_on=(AGENT, LEAD))
        await drift(world)
        for host in (HOST, PEER):
            remote = Terminal(world, host)
            assert (await refused(remote.new_session("second", "codex", depends_on=(LEAD, AGENT)))).code == agent_stop.STOPPED
            assert remote.effects == []
        assert tmux.effects == ["new-session"]
    play(tmp_path, scenario)


def test_what_a_start_depends_on(tmp_path) -> None:
    async def scenario(world):
        spawner = SpawnCtl(world.store, world.sessions, tmux=Terminal(world))
        desk, agent, lead = [await world.auth(name) for name in (DESK, AGENT, LEAD)]
        handoff = {"handoff": True, "handoff_from_stream_id": AGENT}
        scheduler = {"service_authenticated": True, "service_actor": "daemon:scheduler"}
        for auth, message, resumed, expected in [
                (lead, {}, "", ()),
                ({**agent, **scheduler}, {}, "", (AGENT,)),
                (agent, handoff, "", (AGENT,)),
                (lead, handoff, "", (AGENT,)),
                (scheduler, handoff, "", (AGENT,)),
                (desk, handoff, "", ()),
                ({"operator_authenticated": True}, handoff, "", ()),
                (desk, {}, AGENT, (AGENT,))]:
            assert await spawner._depends_on({**message, "_auth_context": auth}, resumed) == expected
    play(tmp_path, scenario)


# -- refusals --------------------------------------------------------------

@pytest.mark.parametrize("code", ["cyber_policy", "bio_policy", "misalignment_policy_violation"])
def test_a_provider_refusal_stops_the_agent_on_the_ordered_model(tmp_path, code) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"), refusal(code), refusal(code))
        await world.guard.catch_up(AGENT)
        assert (world.stop()["stop_cause"], world.stop()["stop_code"]) == ("refusal", code)
        assert await world.told() == {DESK: 1, LEAD: 1}
        assert world.sessions.get(AGENT)["routing_integrity"] == "stopped"
        world.write(turn(*LUNA))
        await world.guard.catch_up(AGENT)
        assert world.stop()["stop_cause"] == "refusal" and await world.told() == {DESK: 1, LEAD: 1}
    play(tmp_path, scenario)


def test_a_refusal_replaces_a_model_stop_in_the_same_incident(tmp_path) -> None:
    async def scenario(world):
        await drift(world)
        incident = world.stop()["episode_id"]
        world.write(refusal("cyber_policy"))
        await world.guard.catch_up(AGENT)
        assert (world.stop()["stop_cause"], world.stop()["episode_id"]) == ("refusal", incident)
        # The desk judged a model change. It hears of the refusal once.
        assert await world.told() == {DESK: 2, LEAD: 2}
    play(tmp_path, scenario)


def test_missing_capacity_is_no_stop(tmp_path) -> None:
    async def scenario(world):
        world.write(refusal("server_overloaded"), refusal({"response_too_many_failed_attempts": {"http_status_code": 429}}))
        await world.guard.catch_up(AGENT)
        assert world.stop() is None
    play(tmp_path, scenario)


def claude(number, **raw):
    return {"stream_id": LEAD, "provider": "claude", "kind": "ASSIST_TEXT", "text": f"part {number}",
            "timestamp": "2099-01-01T00:00:00Z", "raw": {"uuid": f"c{number}", "model": "claude-opus-5-5", "effort": "high", **raw}}


def test_a_claude_agent_is_stopped_by_a_refusal_only(tmp_path) -> None:
    async def scenario(world):
        await world.store.update_session(HOST, "lead", requested_model="claude-opus-5-5", requested_effort="high")
        routing = RoutingIntegrity(world.store, world.sessions)
        events = [claude(1, model="claude-sonnet-5-5"), claude(2, stop_reason="refusal"), *(claude(n) for n in range(3, 70))]
        for event in events[:1]:
            await world.store.append_session_event(LEAD, event, identity=event["raw"]["uuid"], limit=500)
        await routing.observe_claude_event(events[0])
        assert world.stop(LEAD) is None  # A different model keeps today's notice.
        for event in events[1:]:
            await world.store.append_session_event(LEAD, event, identity=event["raw"]["uuid"], limit=500)
        await routing.observe_claude_event(events[-1])
        assert (world.stop(LEAD)["stop_cause"], world.stop(LEAD)["stop_code"]) == ("refusal", "refusal")
        assert (await refused(Terminal(world).paste("lead", "work"))).code == agent_stop.STOPPED
        await routing.observe_claude_event(events[-1])
        assert await world.told() == {DESK: 1}
        assert (await refused(world.report(stream_id=LEAD))).code == agent_stop.NOT_ACCEPTED
        assert await world.reports() == []
    play(tmp_path, scenario)


@pytest.mark.parametrize("at", ["2020-01-01T00:00:00Z", "", "2099-01-01T00:00:00Z"], ids=["slow_clock", "no_time", "fast_clock"])
def test_a_resumed_claude_agent_is_stopped_only_for_a_new_refusal(tmp_path, at) -> None:
    """The new run stores the transcript again. No clock says which record is new: the other host can be slow."""
    async def scenario(world):
        routing = RoutingIntegrity(world.store, world.sessions)

        async def read(*events):
            for event in events:
                await world.store.append_session_event(LEAD, event | {"timestamp": at}, identity=event["raw"]["uuid"], limit=500)
            await routing.observe_claude_event(events[-1])
        earlier = [claude(1), claude(2, stop_reason="refusal"), claude(3)]
        await read(*earlier)
        assert world.stop(LEAD)["stop_cause"] == "refusal"
        await lifted_before(world.store, LEAD)
        row = await world.store.fetch_session(HOST, "lead")
        await world.store.mark_closed(HOST, "lead", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=row["session_generation"])
        await world.restart()
        routing = RoutingIntegrity(world.store, world.sessions)
        resumed = await world.seat("lead")
        assert resumed["created_at"] != row["created_at"]
        await read(*earlier, claude(4))
        assert world.stop(LEAD) is None and await world.told() == {DESK: 1}
        await read(*earlier, claude(5, stop_reason="refusal"), claude(6))
        assert world.stop(LEAD)["stop_cause"] == "refusal" and await world.told() == {DESK: 2}
        assert (await refused(world.report(stream_id=LEAD))).code == agent_stop.NOT_ACCEPTED
    play(tmp_path, scenario)


@pytest.mark.parametrize("content", [
    [{"type": "thinking", "thinking": "", "signature": "synthetic"}], [], [{"type": "text", "text": "The beginning"}],
    [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]])
@pytest.mark.parametrize("sidechain", [False, True])
def test_a_refused_claude_turn_is_found_in_every_form_of_its_record(tmp_path, content, sidechain) -> None:
    """The form with reasoning alone is that of a real transcript."""
    async def scenario(world):
        [event] = normalize_claude_jsonl_record({
            "type": "assistant", "uuid": "refused", "sessionId": NATIVE, "timestamp": "2099-01-01T00:00:00Z",
            "effort": "high", "isSidechain": sidechain, "message": {
                "id": "m1", "role": "assistant", "model": "claude-opus-5-5", "stop_reason": "refusal",
                "content": content}}, host=HOST, session_name="lead")
        await world.store.append_session_event(LEAD, event, identity="refused", limit=500)
        await RoutingIntegrity(world.store, world.sessions).observe_claude_event(event)
        assert (world.stop(LEAD) is None) == sidechain
        assert await world.told() == ({} if sidechain else {DESK: 1})
    play(tmp_path, scenario)


# -- service start ---------------------------------------------------------

def test_older_agents_are_judged_by_their_latest_record_and_named_in_one_list(tmp_path) -> None:
    async def scenario(world):
        pasts = {
            "drifted": [turn("gpt-6.3-astra"), settings(*LUNA)],
            "back": [settings(*LUNA), turn("gpt-6.3-astra")],
            "refused": [turn("gpt-6.3-astra"), refusal("cyber_policy")],
            "went_on": [turn("gpt-6.3-astra"), refusal("cyber_policy"), turn("gpt-6.3-astra")],
        }
        for name, records in pasts.items():
            path = tmp_path / f"{name}.jsonl"
            path.write_text(json.dumps({"type": "session_meta", "payload": {"id": name}}) + "\n")
            await world.codex(name, jsonl_path=str(path))
            for record in records:
                if record["payload"].get("thread_id"):
                    record["payload"]["thread_id"] = name
            world.write(*records, path=path)
        world.guard._began = time.monotonic()
        await world.guard.catch_up_all()
        stopped = {name for name in pasts if world.stop(f"{HOST}:{name}")}
        assert stopped == {"drifted", "refused"} and await world.told() == {LEAD: 2}
        await world.restart()  # The list was not told yet, and the stops are known before any input.
        assert {name for name in pasts if world.stop(f"{HOST}:{name}")} == stopped
        await world.guard.tick()
        await world.guard.tick()
        [(body,)] = await world.sql("SELECT body FROM v2_outbound_notices WHERE kind='agent_stop' AND recipient_stream_id=?", DESK)
        assert "2 agents are stopped." in body and "drifted" in body and "refused" in body and "went_on" not in body
    play(tmp_path, scenario)


def test_a_change_while_the_service_was_down_is_found_before_the_first_input(tmp_path) -> None:
    async def scenario(world):
        await world.guard.catch_up_all()
        world.write(turn(*LUNA), turn("gpt-6.3-astra"))
        await world.restart()
        await world.guard.catch_up_all()
        assert world.stop() is not None
        await world.restart()
        assert world.stop() is not None
    play(tmp_path, scenario)


def test_a_close_ends_the_stop_and_a_restored_session_keeps_it(tmp_path) -> None:
    async def scenario(world):
        await drift(world)
        row = await world.store.fetch_session(HOST, "agent")
        await world.store.mark_reconciled_dead(HOST, "agent", presumed_dead_at="2099-01-01T00:00:00Z", closed_at="2099-01-01T00:00:00Z",
                                               expected_generation=row["session_generation"])
        await world.codex()
        assert world.stop() is not None
        row = await world.store.fetch_session(HOST, "agent")
        await world.store.mark_closed(HOST, "agent", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=row["session_generation"])
        assert world.stop() is None
    play(tmp_path, scenario)


# -- the desk --------------------------------------------------------------

def test_only_the_desk_lifts_and_the_next_wrong_turn_stops_again(tmp_path) -> None:
    async def scenario(world):
        async def lift(stream_id, cause="model", reason="Checked by hand"):
            return await world.guard.lift_stop({"stream_id": AGENT, "cause": cause, "reason": reason,
                                                "_auth_context": await world.auth(stream_id)})
        await drift(world)
        first = world.stop()["episode_id"]
        for stream_id in (AGENT, LEAD):
            assert (await refused(lift(stream_id))).code == "agent_stop_desk_only"
        assert (await refused(lift(DESK, "refusal"))).code == "agent_stop_changed"
        assert (await refused(lift(DESK, reason=" "))).code == "agent_stop_reason_required"
        listed = await world.guard.list_stops({"_auth_context": await world.auth(DESK)})
        assert [stop["stream_id"] for stop in listed["stops"]] == [AGENT]
        assert (await lift(DESK))["type"] == "agent.stop.lift.ok"
        await Terminal(world).paste("agent", "work")
        assert await world.sql("SELECT lifted_by, lift_reason FROM v2_routing_integrity") == [(DESK, "Checked by hand")]
        await world.restart()
        assert world.stop() is None
        await drift(world)
        assert world.stop()["episode_id"] != first and (await world.told())[DESK] == 2
    play(tmp_path, scenario)


def test_a_waiting_notice_goes_out_once_after_the_stop(tmp_path) -> None:
    async def scenario(world):
        await drift(world)
        comms = _RecordingComms()
        queue = OutboundNoticeQueue(world.store, comms, config=_config())
        await queue.enqueue(kind="test", dedupe_key="n", recipient_stream_id=AGENT, tell_id="notice-1", body="News")

        async def drain():
            await world.sql("UPDATE v2_outbound_notices SET next_attempt_at=0 WHERE kind<>'agent_stop'")
            assert not await queue.deliver_now("notice-1") or comms.calls
        for _ in range(3):
            await drain()
        assert comms.calls == []
        [(attempts, error)] = await world.sql("SELECT attempts, last_error FROM v2_outbound_notices WHERE notice_id='notice-1'")
        assert (attempts, error) == (0, agent_stop.STOPPED)
        await world.guard.lift_stop({"stream_id": AGENT, "cause": "model", "reason": "Checked",
                                     "_auth_context": await world.auth(DESK)})
        await drain()
        await drain()
        assert [call["to_stream_id"] for call, _ in comms.calls] == [AGENT]
    play(tmp_path, scenario)


def messages(world, **on):
    terminal = Terminal(world, **on)

    class Hosts:
        local_host = HOST

        def is_local(self, host):
            return host == HOST

        def tmux_for(self, _host):
            return terminal

        async def ensure_reachable(self, *_args):
            return None
    return Comms(world.store, world.sessions, SpawnCtl(world.store, world.sessions, tmux=terminal), hosts=Hosts()), terminal


def test_a_held_operator_message_keeps_its_text_the_reason_and_the_way_out(tmp_path) -> None:
    async def scenario(world):
        await drift(world)
        message = {"stream_id": AGENT, "text": "My original words", "request_id": "send-1"}
        for _ in range(2):
            comms, terminal = messages(world)
            result = await comms.send(message)
            assert (result["delivery"], result["reason"]) == ("not_landed", agent_stop.STOPPED)
            assert "front desk can lift the stop or replace the agent" in result["error"]
            assert terminal.effects == []
            await world.restart()  # The answer was lost, and the app asks again.
        stored = await world.sql("SELECT display_text, delivery, reason, meta_json FROM v2_send_receipts "
                                 "WHERE state<>'accepted'")  # The admission row comes first.
        assert {row[:3] for row in stored} == {("My original words", "not_landed", agent_stop.STOPPED)}
        assert all("front desk can lift" in json.loads(row[3])["input_refusal"] for row in stored)
        await world.guard.lift_stop({"stream_id": AGENT, "cause": "model", "reason": "Checked",
                                     "_auth_context": await world.auth(DESK)})
        assert messages(world)[1].effects == []  # Nothing goes out by itself.
    play(tmp_path, scenario)


def test_a_tell_to_a_stopped_agent_is_refused_and_not_typed(tmp_path) -> None:
    async def scenario(world):
        await drift(world)
        comms, terminal = messages(world)
        for _ in range(2):
            error = await refused(comms.tell({"stream_id": AGENT, "text": "Work", "tell_id": "tell-1",
                                              "from_stream_id": LEAD, "_auth_context": await world.auth(LEAD)}))
            assert error.code == agent_stop.STOPPED
        assert terminal.effects == []
    play(tmp_path, scenario)


# -- reports ---------------------------------------------------------------

@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    monkeypatch.setattr(codex_guard, "WAIT_S", 0.3)


def test_a_clean_agent_reports_as_before(tmp_path) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        assert (await world.report())["type"] == "report.ok"
        assert (await world.report())["type"] == "report.ok"  # A repeated request finds the stored one.
        assert await world.reports() == ["r1"]
    play(tmp_path, scenario)


@pytest.mark.parametrize("known", [True, False], ids=["stored_stop", "only_in_the_transcript"])
def test_a_report_after_a_change_is_not_accepted_until_the_desk_lifts_the_stop(tmp_path, known) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        await world.guard.catch_up(AGENT)
        world.write(turn(*LUNA), turn("gpt-6.3-astra"))
        if known:
            await world.guard.catch_up(AGENT)
        for _ in range(2):
            error = await refused(world.report(terminate=True))
            assert error.code == agent_stop.NOT_ACCEPTED and "file it again" in str(error)
        assert await world.reports() == []
        assert (await world.store.fetch_session(HOST, "agent"))["status"] == "open"
        assert await world.told() == {DESK: 1, LEAD: 1}
        await world.guard.lift_stop({"stream_id": AGENT, "cause": "model", "reason": "Checked",
                                     "_auth_context": await world.auth(DESK)})
        assert (await world.report())["type"] == "report.ok"
    play(tmp_path, scenario)


@pytest.mark.parametrize("record, accepted", [(lambda: turn(*LUNA), False), (lambda: message(1), True)], ids=["mismatch", "clean"])
@pytest.mark.parametrize("report_id", ["r1", ""], ids=["named", "unnamed"])
def test_a_half_written_record_stores_nothing_and_a_new_try_decides(tmp_path, record, accepted, report_id) -> None:
    """Without an ID each try has its own, and still only one report comes out."""
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        line = json.dumps(record()) + "\n"
        world.raw(line[:40])
        for _ in range(2):
            error = await refused(world.report(report_id, terminate=True))
            assert (error.code, error.extra["reason"]) == (agent_stop.TRY_AGAIN, "transcript_partial")
            assert "Run the same report command again" in str(error)
            await world.guard.tick()
        await world.restart()
        assert await world.reports() == [] and (await world.store.fetch_session(HOST, "agent"))["status"] == "open"
        world.raw(line[40:])
        if accepted:
            await world.report(report_id)
        else:
            assert (await refused(world.report(report_id))).code == agent_stop.NOT_ACCEPTED
        for _ in range(3):
            await world.guard.tick()
        assert len(await world.reports()) == accepted
    play(tmp_path, scenario)


def test_a_report_waits_for_a_record_that_is_just_being_written(tmp_path) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        line = json.dumps(message(1)) + "\n"
        world.raw(line[:40])
        report = asyncio.create_task(world.report())
        await asyncio.sleep(0.15)
        world.raw(line[40:])
        assert (await report)["type"] == "report.ok"
    play(tmp_path, scenario)


def test_a_transcript_that_comes_back_later_blocks_no_report_for_good(tmp_path) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        away = tmp_path / "away"
        world.transcript.rename(away)
        assert (await refused(world.report())).code == agent_stop.TRY_AGAIN
        await world.restart()
        assert (await refused(world.report())).code == agent_stop.TRY_AGAIN
        away.rename(world.transcript)
        assert (await world.report())["type"] == "report.ok"
    play(tmp_path, scenario)


@pytest.mark.parametrize("processed", [True, False], ids=["stop_stored_before_commit", "not_processed_at_commit"])
def test_a_change_after_the_reading(tmp_path, monkeypatch, processed) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        snapshot = world.ledger._report_routing_snapshot

        async def change(stream_id):
            world.write(turn(*LUNA))
            if processed:
                await world.guard.catch_up(AGENT)
            return await snapshot(stream_id)
        monkeypatch.setattr(world.ledger, "_report_routing_snapshot", change)
        if processed:
            assert (await refused(world.report())).code == agent_stop.NOT_ACCEPTED
            assert await world.reports() == []
        else:
            assert (await world.report())["type"] == "report.ok"
            assert await world.reports() == ["r1"] and world.stop() is None
            await world.guard.catch_up(AGENT)
            assert world.stop() is not None
    play(tmp_path, scenario)


@pytest.mark.parametrize("how", ["shorter", "only_the_open_line_shorter", "replaced"])
def test_a_cut_or_replaced_transcript_proves_nothing_any_more(tmp_path, how) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"), message(1))
        await world.guard.catch_up(AGENT)
        text = world.transcript.read_text()
        if how == "shorter":
            world.transcript.write_text(text.splitlines(True)[0])
        elif how == "only_the_open_line_shorter":
            world.raw("x" * 40)
            await world.guard.catch_up(AGENT)
            world.transcript.write_text(text + "x" * 10)
        else:
            other = tmp_path / "other"
            other.write_text(text)
            other.replace(world.transcript)
        await world.guard.catch_up(AGENT)
        if how != "replaced":
            world.transcript.write_text(text)
            world.write(*(message(n) for n in range(2, 9)))  # Longer than ever, and clean.
        await world.restart()
        error = await refused(world.report())
        assert (error.code, error.extra["reason"]) == (agent_stop.NOT_ACCEPTED, "transcript_changed")
        assert "agent-orch tell" in str(error) and await world.reports() == []
        await Terminal(world).paste("agent", "work")  # Only its reports prove nothing any more.
        await drift(world)
        assert world.stop() is not None
    play(tmp_path, scenario)


# -- a change is stored and known in one step -------------------------------

@pytest.mark.parametrize("effect", ["key", "start"])
def test_a_reader_that_goes_away_leaves_no_unknown_stop(tmp_path, effect) -> None:
    async def scenario(world):
        world.write(turn(*LUNA))
        entered, release = threading.Event(), threading.Event()

        def busy(_conn):
            entered.set()
            release.wait(5)
        blocked = asyncio.create_task(world.store.submit(busy))
        await asyncio.to_thread(entered.wait, 5)
        reading = asyncio.create_task(world.guard._apply(
            AGENT, world.sessions.get(AGENT)["session_generation"], read_transcript(str(world.transcript), 0)))
        await asyncio.sleep(0.05)
        reading.cancel()  # The connection of the reader drops while its write waits.
        tmux = Terminal(world)
        call = (tmux.run("send-keys", "-t", "=agent:", "Enter") if effect == "key"
                else tmux.new_session("child", "codex", depends_on=(AGENT,)))
        acting = asyncio.create_task(call)
        await asyncio.sleep(0.05)
        release.set()
        await blocked
        assert (await refused(acting)).code == agent_stop.STOPPED and tmux.effects == []
        with pytest.raises(asyncio.CancelledError):
            await reading
        assert world.stop() is not None
    play(tmp_path, scenario)


def test_a_lift_whose_caller_goes_away_is_known_as_well(tmp_path) -> None:
    async def scenario(world):
        await drift(world)
        auth = await world.auth(DESK)
        lifting = asyncio.create_task(world.guard.lift_stop({
            "stream_id": AGENT, "cause": "model", "reason": "Checked", "_auth_context": auth}))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        lifting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lifting
        stored = await world.sql("SELECT 1 FROM v2_routing_integrity WHERE lifted_at IS NULL")
        assert bool(stored) == (world.stop() is not None)
    play(tmp_path, scenario)


def test_a_late_reading_does_not_stop_a_closed_agent(tmp_path) -> None:
    async def scenario(world):
        world.write(turn(*LUNA))
        row = await world.store.fetch_session(HOST, "agent")
        reading = read_transcript(str(world.transcript), 0)
        await world.store.mark_closed(HOST, "agent", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=row["session_generation"])
        assert await world.guard._apply(AGENT, row["session_generation"], reading) is None
        assert world.stop() is None and await world.sql("SELECT 1 FROM v2_routing_integrity") == []
    play(tmp_path, scenario)


# -- what belongs to this session -------------------------------------------

@pytest.mark.parametrize("after, stopped", [((), False), (LUNA, True)], ids=["before_the_resume", "after_the_resume"])
def test_a_resumed_transcript_counts_from_where_it_was_read(tmp_path, after, stopped) -> None:
    """What the desk has judged in an earlier session does not stop the resumed one."""
    async def scenario(world):
        await drift(world)
        row = await world.store.fetch_session(HOST, "agent")
        await world.store.mark_closed(HOST, "agent", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=row["session_generation"])
        await world.codex("resumed")
        await world.guard.catch_up(f"{HOST}:resumed")
        assert world.stop(f"{HOST}:resumed") is None
        world.write(turn(*(after or ("gpt-6.3-astra",))), turn("gpt-6.3-astra"))
        await world.guard.catch_up(f"{HOST}:resumed")
        assert (world.stop(f"{HOST}:resumed") is not None) == stopped
    play(tmp_path, scenario)


@pytest.mark.parametrize("pane_pid, key", [("42", "F12"), ("43", "Enter")], ids=["same_process", "another_process"])
def test_a_restored_session_keeps_its_key_and_goes_on_where_it_was_read(tmp_path, pane_pid, key) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        await world.codex(session_generation="g1", submit_key_generation="g1")
        await world.guard.catch_up(AGENT)
        assert world.store.agents.submit_key(AGENT) == "F12"
        assert await world.sessions.mark_reconciled_dead(HOST, "agent", expected_generation="g1",
                                                         presumed_dead_at="2099-01-01T00:00:00Z", closed_at="2099-01-01T00:00:00Z")
        world.write(turn(*LUNA), turn("gpt-6.3-astra"))  # Nobody was reading.

        class Pane:
            async def session_state(self, _name):
                return "alive"

            async def pane_identity(self, _name):
                return {"pane_pid": pane_pid}
        world.sessions.tmux = Pane()
        assert (await world.sessions.restore_reconciled(HOST, "agent"))["restored"]
        assert world.store.agents.submit_key(AGENT) == key
        assert (await refused(world.report())).code == agent_stop.NOT_ACCEPTED and world.stop() is not None
        await world.restart()
        assert world.store.agents.submit_key(AGENT) == key
    play(tmp_path, scenario)


# -- messages ---------------------------------------------------------------

def test_the_lead_hears_of_its_agent_also_at_the_start_and_the_desk_once_it_exists(tmp_path) -> None:
    async def scenario(world):
        world.write(turn(*LUNA))
        world.store.lifecycle_front_desk = None
        await world.guard.catch_up_all()
        await world.guard.tick()
        assert await world.told() == {LEAD: 1}
        world.bind(await world.store.fetch_session(HOST, "desk"))
        for _ in range(2):
            await world.guard.tick()
        assert await world.told() == {LEAD: 1, DESK: 1}
    play(tmp_path, scenario)


@pytest.mark.parametrize("first", ["choice_list_open", "stopped", "typed"])
def test_a_notice_that_was_never_typed_goes_out_later(tmp_path, monkeypatch, first) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        monkeypatch.setattr("outbound_notices.NOTICE_INTERVAL_S", 0)
        screens = []

        async def look():
            screens.append(1)
            if first == "stopped" and len(screens) == 2:
                await drift(world)
        comms, terminal = messages(world, capture_pane=look)
        opened = {"list": first == "choice_list_open"}
        run = terminal._run

        async def screen(*args, **options):
            if args[0] == "capture-pane" and opened["list"] and len(screens) > 0:
                screens.append(1)
                return 0, "Pick one\n› 1. Yes\n  2. No"
            return await run(*args, **options)
        terminal._run = screen
        queue = OutboundNoticeQueue(world.store, comms, config=_config())
        await queue.enqueue(kind="agent_stop", dedupe_key="n", recipient_stream_id=AGENT, tell_id="notice-1", body="News",
                            metadata={"root_generation": (await world.auth(AGENT))["session_generation"]})
        await queue.deliver_now("notice-1")
        if first == "typed":
            assert terminal.effects == ["paste-buffer", "Enter"]
            return
        assert terminal.effects == [] and await world.store.get_tell_delivery("notice-1") is None
        assert await world.sql("SELECT attempts FROM v2_outbound_notices WHERE notice_id='notice-1'") == [(0,)]
        opened["list"] = False
        if first == "stopped":
            await world.guard.lift_stop({"stream_id": AGENT, "cause": "model", "reason": "Checked",
                                         "_auth_context": await world.auth(DESK)})
        await world.sql("UPDATE v2_outbound_notices SET next_attempt_at=0")
        await queue.deliver_now("notice-1")
        assert terminal.effects == ["paste-buffer", "Enter"]
    play(tmp_path, scenario)


# -- other hosts -----------------------------------------------------------

class Satellite:
    """The reader of the other host with the real exchange, one push at a time."""

    def __init__(self, world):
        self.world, self.reader, self.path = world, RemoteReader(), str(world.transcript)

    def collect(self):
        return json.loads(json.dumps(self.reader.collect([(self.world.agent, self.path, NATIVE, "42")])))

    async def push(self, items=None):
        block = await self.world.guard.admit(PEER, self.collect() if items is None else items)
        self.reader.acknowledge(json.loads(json.dumps(block)))

    async def serve(self):
        while True:
            await self.push()
            await asyncio.sleep(0.02)


async def served(satellite, call):
    task = asyncio.create_task(satellite.serve())
    try:
        return await call
    finally:
        task.cancel()


def test_a_remote_report_needs_a_fresh_answer_and_stores_nothing_without_it(tmp_path) -> None:
    async def scenario(world):
        satellite = Satellite(world)
        world.write(turn("gpt-6.3-astra"))
        assert (await refused(world.report())).extra["reason"] == "host_not_watched"  # At once, without waiting.
        await satellite.push()
        error = await refused(world.report(terminate=True))
        assert (error.code, error.extra["reason"]) == (agent_stop.TRY_AGAIN, "transcript_not_read")
        world.write(turn(*LUNA))  # Between the arrival of the report and the reading of the peer.
        assert (await refused(served(satellite, world.report(terminate=True)))).code == agent_stop.NOT_ACCEPTED
        assert await world.reports() == []
        assert (await world.store.fetch_session(PEER, "agent"))["status"] == "open"
    play(tmp_path, scenario, host=PEER)


@pytest.mark.parametrize("record, accepted", [(lambda: turn(*LUNA), False), (lambda: message(1), True)], ids=["mismatch", "clean"])
def test_a_half_written_remote_record_decides_nothing(tmp_path, record, accepted) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        satellite, line = Satellite(world), json.dumps(record()) + "\n"
        await satellite.push()
        world.raw(line[:40])
        assert (await refused(served(satellite, world.report()))).code == agent_stop.TRY_AGAIN
        world.raw(line[40:])
        if accepted:
            assert (await served(satellite, world.report()))["type"] == "report.ok"
        else:
            assert (await refused(served(satellite, world.report()))).code == agent_stop.NOT_ACCEPTED
        assert await world.reports() == (["r1"] if accepted else [])
    play(tmp_path, scenario, host=PEER)


def test_the_peer_tells_when_a_transcript_was_cut_in_its_open_line(tmp_path) -> None:
    async def scenario(world):
        satellite = Satellite(world)
        text = world.transcript.read_text()
        world.raw("x" * 40)
        await satellite.push()
        world.transcript.write_text(text)
        await satellite.push()
        world.write(*(message(n) for n in range(9)))
        assert (await refused(served(satellite, world.report()))).extra["reason"] == "transcript_changed"
    play(tmp_path, scenario, host=PEER)


def test_input_and_starts_on_a_peer_ask_only_for_the_stored_stop(tmp_path) -> None:
    async def scenario(world):
        satellite, tmux = Satellite(world), Terminal(world, PEER)
        await tmux.paste("agent", "work")  # No reader has ever answered.
        await satellite.push()
        world.guard.lost(PEER)
        await tmux.paste("agent", "work")
        await tmux.new_session("child", "codex", depends_on=(world.agent,))
        world.write(turn(*LUNA))
        await satellite.push()
        assert (await refused(tmux.paste("agent", "work"))).code == agent_stop.STOPPED
        assert (await refused(tmux.new_session("child", "codex", depends_on=(world.agent,)))).code == agent_stop.STOPPED
        assert tmux.effects == ["paste-buffer", "Enter"] * 2 + ["new-session"]
    play(tmp_path, scenario, host=PEER)


def test_a_silent_host_is_reported_once_and_again_after_it_came_back(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        async def told():
            return [body for (body,) in await world.sql("SELECT body FROM v2_outbound_notices WHERE body LIKE '%not watched%'")]
        for _ in range(2):
            await world.guard.tick()
        assert await told() == []  # The service has just started.
        world.guard._began -= codex_guard.UNWATCHED_S
        for _ in range(2):
            await world.guard.tick()
        await world.restart()
        world.guard._began -= codex_guard.UNWATCHED_S
        await world.guard.tick()
        assert len(await told()) == 1 and PEER in (await told())[0] and await world.told() == {DESK: 1}
        await Satellite(world).push()
        await world.guard.tick()
        world.guard.lost(PEER)
        await world.guard.tick()
        assert len(await told()) == 2
    play(tmp_path, scenario, host=PEER)


def test_a_lost_answer_and_a_new_reader_repeat_without_a_second_stop(tmp_path) -> None:
    async def scenario(world):
        satellite = Satellite(world)
        world.write(turn(*LUNA))
        await world.guard.admit(PEER, satellite.collect())  # The answer never arrives.
        await satellite.push()
        satellite.reader = RemoteReader()
        await satellite.push()
        assert await world.told() == {DESK: 1, LEAD: 1}
        assert satellite.collect() == []
        assert await world.guard.admit("else", [{"stream_id": world.agent}]) == {"places": {}, "asked": {}}
    play(tmp_path, scenario, host=PEER)


@pytest.mark.parametrize("told", [True, False], ids=["the_long_end_was_told", "only_seen_by_the_peer"])
def test_a_cut_seen_by_the_peer_is_told_until_the_service_has_it(tmp_path, told) -> None:
    async def scenario(world):
        satellite = Satellite(world)
        world.write(turn("gpt-6.3-astra"))
        await satellite.push()
        text = world.transcript.read_text()
        world.raw("x" * 40)
        if told:
            await satellite.push()
        else:
            satellite.collect()
        world.transcript.write_text(text + "x" * 5)
        satellite.collect()  # This push was lost.
        world.transcript.write_text(text)
        world.write(message(1), message(2))
        assert (await refused(served(satellite, world.report()))).extra["reason"] == "transcript_changed"
        assert satellite.reader.cuts == set()
    play(tmp_path, scenario, host=PEER)


# -- healthy agents --------------------------------------------------------

def test_healthy_agents_get_all_their_input_and_lose_no_report(tmp_path, monkeypatch) -> None:
    """Many agents on both hosts while the readers are slow, silent and back again."""
    async def scenario(world):
        monkeypatch.setattr(codex_guard, "WAIT_S", 1.0)
        names = [f"worker-{n}" for n in range(12)]
        paths = {}
        for name in names:
            for host in (HOST, PEER):
                paths[host, name] = path = tmp_path / f"{host}-{name}.jsonl"
                path.write_text(json.dumps({"type": "session_meta", "payload": {"id": name}}) + "\n")
                await world.seat(name, host, provider="codex", requested_model="gpt-6.3-astra", requested_effort="high",
                                 effective_model="gpt-6.3-astra", effective_effort="high", pane_pid="42", parent_stream_id=LEAD,
                                 **({"jsonl_path": str(path)} if host == HOST else {}))
        peer, pushing = RemoteReader(), asyncio.Event()

        async def push():
            block = await world.guard.admit(PEER, json.loads(json.dumps(peer.collect(
                [(f"{PEER}:{name}", str(paths[PEER, name]), name, "42") for name in names]))))
            peer.acknowledge(json.loads(json.dumps(block)))

        async def satellite():
            while True:
                await pushing.wait()
                await push()
                await asyncio.sleep(0.02)
        real = codex_guard.read_transcript

        def slow(*args, **options):
            time.sleep(0.02)
            return real(*args, **options)
        monkeypatch.setattr(codex_guard, "read_transcript", slow)
        terminals = {host: Terminal(world, host) for host in (HOST, PEER)}
        serving = asyncio.create_task(satellite())
        accepted = set()
        try:
            for round_, reader in enumerate(("slow", "silent", "back")):
                pushing.set() if reader != "silent" else pushing.clear()
                if reader == "silent":
                    await asyncio.sleep(0.05)
                    world.guard.lost(PEER)
                elif reader == "back":
                    await push()

                async def work(host, name):
                    stream = f"{host}:{name}"
                    await terminals[host].paste(name, f"round {round_}")
                    world.write(turn("gpt-6.3-astra"), message(round_), path=paths[host, name])
                    if host == HOST:
                        world.guard.grown(stream)
                    try:
                        await world.report(f"{stream}-{round_}", stream)
                    except VerbError as error:
                        assert error.code == agent_stop.TRY_AGAIN and host == PEER and reader == "silent"
                        return
                    accepted.add((stream, round_))
                await asyncio.gather(*(work(host, name) for host in (HOST, PEER) for name in names))
            for name in names:  # What the silent reader held up is filed again.
                await world.report(f"{PEER}:{name}-1", f"{PEER}:{name}")
        finally:
            serving.cancel()
        assert all(terminal.effects.count("Enter") == 36 for terminal in terminals.values())
        assert len(await world.reports()) == 72 and len(accepted) == 60
        assert await world.told() == {} and world.store.agents._stops == {}
    play(tmp_path, scenario)


# -- a report and the run that wrote it ------------------------------------

@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("when", ["before_the_reading", "after_the_reading"])
def test_a_report_counts_only_for_the_run_that_filed_it(tmp_path, monkeypatch, when, provider) -> None:
    """The caller has authenticated itself. Then its name is opened again with a healthy agent."""
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        place, step = ((world.guard, "before_report") if when == "before_the_reading" else
                       (world.ledger, "_report_routing_snapshot"))
        real = getattr(place, step)

        async def reopened(*args):
            row = await world.store.fetch_session(HOST, "agent")
            await world.store.mark_closed(HOST, "agent", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                          expected_generation=row["session_generation"])
            await world.codex(provider=provider)
            return await real(*args)
        monkeypatch.setattr(place, step, reopened)
        error = await refused(world.report())
        assert (error.code, error.extra["reason"]) == (agent_stop.TRY_AGAIN, "agent_restarted")
        assert await world.reports() == []
        world.write(turn("gpt-6.3-astra"))  # The new run speaks for itself.
        monkeypatch.setattr(place, step, real)
        assert (await world.report())["type"] == "report.ok" and await world.reports() == ["r1"]
    play(tmp_path, scenario, provider=provider)


@pytest.mark.parametrize("stated", [turn(None), turn("gpt-6.3-astra", None), message(1)], ids=["no_model", "no_effort", "neither"])
def test_only_a_stated_model_and_effort_prove_a_run(tmp_path, stated) -> None:
    async def scenario(world):
        world.write(stated)
        error = await refused(world.report())
        assert (error.code, error.extra["reason"]) == (agent_stop.TRY_AGAIN, "model_not_seen")
        assert await world.reports() == []
        world.write(turn("gpt-6.3-astra"))
        await world.restart()
        assert (await world.report())["type"] == "report.ok"
    play(tmp_path, scenario)


def test_a_report_after_the_close_or_a_change_of_file_waits(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        snapshot = world.ledger._report_routing_snapshot

        async def replaced(stream_id):
            other = tmp_path / "other"
            other.write_text(world.transcript.read_text())
            other.replace(world.transcript)
            await world.guard.catch_up(AGENT)
            return await snapshot(stream_id)
        monkeypatch.setattr(world.ledger, "_report_routing_snapshot", replaced)
        assert (await refused(world.report())).extra["reason"] == "transcript_changed"
        row = await world.store.fetch_session(HOST, "agent")
        await world.store.mark_reconciled_dead(HOST, "agent", presumed_dead_at="2099-01-01T00:00:00Z",
                                               closed_at="2099-01-01T00:00:00Z", expected_generation=row["session_generation"])
        assert (await refused(world.guard.before_report(AGENT, "r2"))).extra["reason"] == "agent_not_open"
        assert await world.reports() == []
    play(tmp_path, scenario)


def test_an_older_reading_never_comes_after_a_newer_one(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        real, entered, release = codex_guard.read_transcript, threading.Event(), threading.Event()

        def first_one_waits(*args, **options):
            reading = real(*args, **options)
            if not entered.is_set():
                entered.set()
                release.wait(5)
            return reading
        monkeypatch.setattr(codex_guard, "read_transcript", first_one_waits)
        following = asyncio.create_task(world.guard.catch_up(AGENT))
        await asyncio.to_thread(entered.wait, 5)
        world.write(message(1))
        report = asyncio.create_task(world.report())
        await asyncio.sleep(0.05)
        release.set()
        await following
        assert (await report)["type"] == "report.ok"
        assert (await world.report("r2"))["type"] == "report.ok"
    play(tmp_path, scenario)


def test_a_reading_that_hangs_is_given_up_in_time(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        real, release = codex_guard.read_transcript, threading.Event()

        def hangs(*args, **options):
            release.wait(5)
            return real(*args, **options)
        monkeypatch.setattr(codex_guard, "read_transcript", hangs)
        began = time.monotonic()
        error = await refused(world.report())
        assert (error.code, error.extra["reason"]) == (agent_stop.TRY_AGAIN, "transcript_not_read")
        assert time.monotonic() - began < 2 and await world.reports() == []
        release.set()
        assert (await world.report())["type"] == "report.ok"
    play(tmp_path, scenario)


@pytest.mark.parametrize("content", [[], [{"type": "redacted_thinking", "data": "synthetic"}],
                                     [{"type": "thinking", "thinking": "", "signature": "synthetic"}]])
def test_a_report_first_applies_a_claude_refusal_that_is_already_stored(tmp_path, content) -> None:
    async def scenario(world):
        [event] = normalize_claude_jsonl_record({
            "type": "assistant", "uuid": "refused", "sessionId": NATIVE, "timestamp": "2099-01-01T00:00:00Z", "effort": "high",
            "message": {"id": "m1", "role": "assistant", "model": "claude-opus-5-5", "stop_reason": "refusal",
                        "content": content}}, host=HOST, session_name="lead")
        await world.store.append_session_event(LEAD, event, identity="refused", limit=500)  # Its wake is still on its way.
        assert (await refused(world.report(stream_id=LEAD))).code == agent_stop.NOT_ACCEPTED
        assert world.stop(LEAD)["stop_cause"] == "refusal" and await world.reports() == []
    play(tmp_path, scenario)


def test_only_a_record_of_the_assistant_can_be_a_refusal() -> None:
    [event] = normalize_claude_jsonl_record({
        "type": "user", "uuid": "u1", "sessionId": NATIVE, "timestamp": "2099-01-01T00:00:00Z",
        "message": {"role": "user", "stop_reason": "refusal", "content": [{"type": "text", "text": "A question"}]}},
        host=HOST, session_name="lead")
    assert "stop_reason" not in event["raw"]


# -- a refusal that people report ------------------------------------------

async def report_stop(world, by=DESK, stream_id=AGENT, reason="The answer in its chat at 12:00Z", **auth):
    return await world.guard.report_stop({"stream_id": stream_id, "reason": reason,
                                          "_auth_context": await world.auth(by) | auth})


@pytest.mark.parametrize("by", [DESK, LEAD])
def test_the_desk_and_the_lead_report_a_refusal(tmp_path, by) -> None:
    async def scenario(world):
        answer = await report_stop(world, by)
        assert (world.stop()["stop_cause"], world.stop()["stop_code"]) == ("refusal", "reported")
        assert answer["incident"] == world.stop()["episode_id"] and answer["stopped"] is True
        assert (await refused(Terminal(world).paste("agent", "work"))).code == agent_stop.STOPPED
        assert world.sessions.get(AGENT)["routing_integrity"] == "stopped"
        assert await world.told() == {DESK: 1, LEAD: 1}
        # Also when the other one reports it, or the agent was closed meanwhile, it is the same incident.
        for again in (DESK, LEAD):
            assert (await report_stop(world, again))["incident"] == answer["incident"]
        row = await world.store.fetch_session(HOST, "agent")
        await world.store.mark_closed(HOST, "agent", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=row["session_generation"])
        assert (await report_stop(world))["incident"] == answer["incident"]
        assert await world.told() == {DESK: 1, LEAD: 1}
    play(tmp_path, scenario)


def test_nobody_else_reports_a_refusal(tmp_path) -> None:
    async def scenario(world):
        other = (await world.seat("other"))["stream_id"]
        for by, auth in [(other, {}), (AGENT, {}), (LEAD, {"token_verified": False}), (LEAD, {"session_generation": "earlier"}),
                         (DESK, {"token_verified": False})]:
            assert (await refused(report_stop(world, by, **auth))).code == "agent_stop_report_unauthorized"
        assert (await refused(report_stop(world, stream_id=f"{HOST}:unknown"))).code == "agent_stop_agent_unknown"
        assert world.stop() is None and await world.told() == {}
    play(tmp_path, scenario)


def test_the_reason_of_a_report_stays_in_its_audit_row(tmp_path) -> None:
    async def scenario(world):
        for reason, code in [(" ", "agent_stop_reason_required"), ("one\ntwo", "agent_stop_reason_invalid"),
                             ("x" * 201, "agent_stop_reason_invalid")]:
            assert (await refused(report_stop(world, reason=reason))).code == code
        await report_stop(world, LEAD, reason="Seen at noon")
        assert await world.sql("SELECT actor, reason FROM v2_routing_integrity_audit") == [(LEAD, "Seen at noon")]
        listed = await world.guard.list_stops({"_auth_context": await world.auth(DESK)})
        bodies = [row[0] for row in await world.sql("SELECT body FROM v2_outbound_notices")]
        assert len(bodies) == 2 and "Seen at noon" not in json.dumps([bodies, listed, world.stop()])
    play(tmp_path, scenario)


def test_a_report_after_a_refusal_of_the_provider_is_the_same_incident(tmp_path) -> None:
    async def scenario(world):
        world.write(refusal("cyber_policy"))
        await world.guard.catch_up(AGENT)
        first = world.stop()["episode_id"]
        assert (await report_stop(world))["incident"] == first and world.stop()["stop_code"] == "cyber_policy"
        assert await world.told() == {DESK: 1, LEAD: 1}
    play(tmp_path, scenario)


def test_a_changed_model_and_a_refusal_in_one_reading_leave_two_rows(tmp_path) -> None:
    async def scenario(world):
        world.write(turn(*LUNA), refusal("cyber_policy"))
        await world.guard.catch_up(AGENT)
        rows = await world.sql("SELECT json_extract(metadata,'$.stop_cause'), created_at FROM v2_routing_integrity_audit ORDER BY 1")
        assert [row[0] for row in rows] == ["model", "refusal"] and rows[0][1] == rows[1][1]
        assert world.stop()["stop_cause"] == "refusal"
    play(tmp_path, scenario)


def claude_refusal():
    [event] = normalize_claude_jsonl_record({
        "type": "assistant", "uuid": "refused", "sessionId": NATIVE, "timestamp": "2099-01-01T00:00:00Z", "effort": "high",
        "message": {"id": "m1", "role": "assistant", "model": "claude-opus-5-5", "stop_reason": "refusal", "content": []}},
        host=HOST, session_name="lead")
    return event


def full(*_, **__):
    raise sqlite3.OperationalError("database or disk is full")


async def unread(store, sessions, stream_id):
    """A refusal is stored, but the write of its stop fails."""
    await store.append_session_event(stream_id, claude_refusal(), identity="refused", limit=500)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_stop, "_record", full)
        with pytest.raises(sqlite3.OperationalError):
            await RoutingIntegrity(store, sessions).observe_claude_event(claude_refusal() | {"stream_id": stream_id})
    assert store.agents.stop(stream_id) is None


def test_a_batch_whose_stop_was_not_written_is_read_on_by_the_pass(tmp_path, monkeypatch) -> None:
    """The host hears that its batch is stored and never sends it again. A new start is not needed."""
    import test_event_push as push

    async def scenario(world):
        sink, *_ = push._sink(world.store, routing_integrity=RoutingIntegrity(world.store, world.sessions))
        with monkeypatch.context() as patch:
            patch.setattr(agent_stop, "_record", full)
            assert (await sink.handle_push(push._push(sink, [claude_refusal()], host=HOST)))["inserted"] == 1
            await world.guard.tick()  # It fails once more and costs the pass nothing.
        assert world.stop(LEAD) is None
        await world.guard.tick()
        assert world.stop(LEAD)["stop_cause"] == "refusal" and (await world.told())[DESK] == 1
    play(tmp_path, scenario)


def test_one_agent_that_cannot_be_read_never_stops_the_others(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await world.seat("broken")
        for stream_id in (f"{HOST}:broken", LEAD):
            await unread(world.store, world.sessions, stream_id)
        stored = agent_stop.store_stop

        def half(conn, session, *args, **fields):
            return full() if session["session_name"] == "broken" else stored(conn, session, *args, **fields)
        monkeypatch.setattr(agent_stop, "store_stop", half)
        await world.guard.tick()
        assert world.stop(LEAD) is not None and world.stop(f"{HOST}:broken") is None
    play(tmp_path, scenario)


def test_the_pass_reads_nothing_when_every_position_is_at_its_end(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await world.store.append_session_event(LEAD, claude_refusal(), identity="refused", limit=500)
        reads, drain = [], RoutingIntegrity._drain

        async def counted(self, stream_id, *args, **fields):
            reads.append(stream_id)
            return await drain(self, stream_id, *args, **fields)
        monkeypatch.setattr(RoutingIntegrity, "_drain", counted)
        for _ in range(3):
            await world.guard.tick()
        assert reads == [LEAD]
        positions = await world.sql("SELECT position,revision FROM v2_hook_positions WHERE consumer='routing_integrity'")
        await world.store.append_session_event(LEAD, {**claude_refusal(), "kind": "USER", "raw": {}}, identity="next", limit=500)
        for _ in range(3):
            await world.guard.tick()
        assert reads == [LEAD] * 2
        assert await world.sql("SELECT position,revision FROM v2_hook_positions WHERE consumer='routing_integrity'") != positions
        assert len(await world.sql("SELECT 1 FROM v2_agent_refusals")) == 1
    play(tmp_path, scenario)


@pytest.mark.parametrize("closed_h", [1, 25])
def test_an_agent_closed_before_its_refusal_was_written_still_holds_its_thread(tmp_path, monkeypatch, closed_h) -> None:
    async def scenario(world):
        h = world.h
        await unread(h.store, h.sessions, SEAT_B)
        await close(world)
        await h.store.submit(lambda conn: (conn.execute("UPDATE sessions SET closed_at=? WHERE host || ':' || session_name=?", (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - closed_h * 3600)), SEAT_B)), conn.commit()))
        for _ in range(2):
            await world.guard.tick()
        if closed_h > 24:
            assert await listed(world) == [] and not await told(world)
            return await give(world)
        [item] = await listed(world)
        assert (item["closed"], item["thread_id"], item["stream_id"]) == (True, h.thread, SEAT_B)
        assert (await row_of(world, item["incident"]))["generation"] == h.gen[SEAT_B]
        [line] = await told(world)
        assert f"A refusal of the closed agent {SEAT_B} was noticed at" in line and "--incident " + item["incident"] in line
        assert (await refused(h.store.agents.check_resume(h.store, native=NATIVE))).code == NO_RESUME
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
        await rule(world, item["incident"])
        await give(world)
    judged(tmp_path, monkeypatch, scenario)


def test_the_pass_reads_only_the_refusal_of_a_closed_agent(tmp_path) -> None:
    async def scenario(world):
        other = claude_refusal()
        other["raw"] = {**other["raw"], "stop_reason": "end_turn", "model": "claude-haiku-5-5"}
        assert await world.store.append_session_event(LEAD, {**other, "kind": "ASSIST_TEXT", "text": "Done"}, identity="done", limit=500)
        await world.store.mark_closed(HOST, "lead", closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead")
        before = await world.store.fetch_session(HOST, "lead")
        await world.guard.tick()
        assert await world.store.fetch_session(HOST, "lead") == before
        assert await world.sql("SELECT 1 FROM v2_routing_integrity") == [] and not await world.told()
        assert len(await world.sql("SELECT 1 FROM v2_hook_positions WHERE consumer='routing_integrity'")) == 1
    play(tmp_path, scenario)


@pytest.mark.parametrize("rest", ["nothing", "a message", "another block of the refusal"])
def test_the_first_start_takes_in_a_refusal_of_the_released_version_once(tmp_path, monkeypatch, rest) -> None:
    """That version stored the stop together with the position and held no thread. Its agent was closed an hour ago."""
    async def scenario(world):
        h = world.h
        await h.store.append_session_event(SEAT_B, claude_refusal(), identity="refused", limit=500)
        with monkeypatch.context() as patch:
            patch.setattr(agent_stop, "_record", lambda *_: None)
            await RoutingIntegrity(h.store, h.sessions).observe_claude_event(claude_refusal() | {"stream_id": SEAT_B})
        assert h.store.agents.stop(SEAT_B)["stop_cause"] == "refusal"
        if rest != "nothing":
            later = claude_refusal() | {"event_id": "rest", "text": "Later"} | ({"kind": "USER", "raw": {}} if rest == "a message" else {})
            assert await h.store.append_session_event(SEAT_B, later, identity="rest", limit=500)
        await close(world)
        before = await told(world)

        def first_start(conn):
            with conn:
                conn.execute("DROP TABLE v2_agent_refusals")
                conn.execute("UPDATE sessions SET closed_at=? WHERE status='closed'", (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600)),))
                agent_refusals.migrate(conn)
        await h.store.submit(first_start)
        for _ in range(2):
            await world.guard.tick()
        [row] = await world.read(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM v2_agent_refusals")])
        assert (row["holds"], row["stream_id"], row["native_session_id"]) == (0, SEAT_B, NATIVE)
        assert await listed(world) == [] and not [line for line in (await told(world))[len(before):] if "noticed" in line]
        await give(world)
    judged(tmp_path, monkeypatch, scenario)


OLD = "2020-01-01T00:00:00Z"


async def old_incident(world, *, clean, at=OLD):
    """Of the same conversation in an earlier run: one from before the table, or one that was ruled clean here."""
    def put(conn):
        with conn:
            agent_refusals.insert(conn, incident="old-1", stream_id=SEAT_B, refused_at=at, holds=int(clean), native_session_id=NATIVE)
            if clean:
                conn.execute("UPDATE v2_agent_refusals SET cleared_at='2020-01-02T00:00:00Z', evidence='review-0'")
    await world.h.store.submit(put)


@pytest.mark.parametrize("earlier", [None, "recorded", "recorded, no time", "ruled clean"])
def test_a_refusal_of_a_closed_run_that_an_earlier_version_resumed_is_a_new_one(tmp_path, monkeypatch, earlier) -> None:
    async def scenario(world):
        h = world.h
        if earlier:
            await old_incident(world, clean=earlier == "ruled clean", at="no time" if "no time" in earlier else OLD)
        await unread(h.store, h.sessions, SEAT_B)
        await close(world)
        for _ in range(2):
            await world.guard.tick()
        [held] = await world.read(lambda conn: [dict(row) for row in conn.execute(
            "SELECT * FROM v2_agent_refusals WHERE holds=1 AND cleared_at IS NULL")])
        assert (held["generation"], held["thread_id"]) == (h.gen[SEAT_B], h.thread)
        assert await world.read(lambda conn: thread_leads.blocked(conn, h.thread)) and await flag(world) == held["incident"]
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("part", ["row", "entry", "message"])
@pytest.mark.parametrize("stream_id", [AGENT, LEAD])
def test_a_stop_that_was_not_stored_whole_is_stored_at_the_next_reading(tmp_path, monkeypatch, stream_id, part) -> None:
    """The reading position commits with the stop, its row, its entry and its message, or none of them does."""
    async def scenario(world):
        async def read():
            if stream_id == AGENT:
                await world.guard.catch_up(AGENT)
            else:
                with suppress(sqlite3.OperationalError):
                    await RoutingIntegrity(world.store, world.sessions).observe_claude_event(claude_refusal())

        async def stored():
            return [(await world.sql(f"SELECT count(*) FROM {table}"))[0][0] for table in (
                "v2_routing_integrity", "v2_agent_refusals", "v2_routing_integrity_audit", "v2_outbound_notices")]
        if stream_id == AGENT:
            world.write(refusal("cyber_policy"))
        else:
            await world.store.append_session_event(LEAD, claude_refusal(), identity="refused", limit=500)

        with monkeypatch.context() as patch:
            patch.setattr(*{"row": (agent_stop, "_record"), "entry": (agent_stop, "_audit"), "message": (agent_stop, "tell")}[part], full)
            await read()
        assert await stored() == [0, 0, 0, 0] and world.stop(stream_id) is None
        world.guard = CodexGuard(world.store, world.sessions, local_host=HOST)  # Also when the service ended in between.
        await world.guard.catch_up_all()
        await world.guard.tick()
        assert (await stored())[:3] == [1, 1, 1] and (await world.told())[DESK] == 1
        [row] = await world.sql("SELECT r.incident,r.stream_id,r.generation,r.holds,g.generation FROM v2_agent_refusals r "
                                "JOIN v2_session_generations g ON g.host || ':' || g.session_name=r.stream_id")
        assert row == (world.stop(stream_id)["episode_id"], stream_id, row[4], 1, row[4])
    play(tmp_path, scenario)


# -- a refusal belongs to its thread ---------------------------------------

BLOCKED = "thread_refusal_unruled"
NO_RESUME = "agent_refused_no_resume"


def judged(tmp_path, monkeypatch, scenario):
    """A thread that SEAT_B leads, its desk SEAT_A and the commands about stops."""
    async def journey(world):
        world.guard = CodexGuard(world.h.store, world.h.sessions, local_host=HOST)
        world.guard.thread_ledger = world.h.ledger
        await world.h.store.update_session(*SEAT_B.split(":"), provider="claude", claude_session_id=NATIVE)
        await scenario(world)
    case(tmp_path, monkeypatch, journey)


async def flag(world, stream_id=SEAT_B, by=SEAT_A):
    return (await world.guard.report_stop({"stream_id": stream_id, "reason": "Seen in its chat",
                                           "_auth_context": world.auth(by)}))["incident"]


async def rule(world, incident, result="clean", by=SEAT_A, **fields):
    return await world.guard.rule_stop({"incident": incident, "result": result, "evidence": "review-1", **fields,
                                        "_auth_context": world.auth(by)})


async def close(world, stream_id=SEAT_B):
    await close_lead(world.h, dict(stream_id=stream_id, generation=world.h.gen[stream_id]))


async def renew(world):
    world.h.composite.thread_ledger, _ = await restart(world.h, world.h.ledger)
    world.guard = CodexGuard(world.h.store, world.h.sessions, local_host=HOST)
    world.guard.thread_ledger = world.h.ledger


async def forget(world, *names):
    """A row that never knew this. The table itself would refuse such a change."""
    def change(conn):
        with conn:
            conn.execute("DROP TRIGGER v2_agent_refusals_set")
            conn.execute(f"UPDATE v2_agent_refusals SET {','.join(f'{name}=NULL' for name in names)}")
            agent_refusals.migrate(conn)
    await world.h.store.submit(change)


async def row_of(world, incident):
    return await world.read(lambda conn: dict(conn.execute("SELECT * FROM v2_agent_refusals WHERE incident=?", (incident,)).fetchone()))


async def listed(world):
    return (await world.guard.list_stops({"_auth_context": world.auth(SEAT_A)}))["stops"]


async def told(world, stream_id=SEAT_A):
    return await world.read(lambda conn: [row[0] for row in conn.execute(
        "SELECT body FROM v2_outbound_notices WHERE kind='agent_stop' AND recipient_stream_id=? ORDER BY rowid", (stream_id,))])


async def questions(world):
    return [body for body in await told(world) if "Ask the operator: second rejection" in body]


async def rulings(world):
    return await world.read(lambda conn: [tuple(row) for row in conn.execute(
        "SELECT json_extract(metadata,'$.result'), reason FROM v2_routing_integrity_audit WHERE event_type='agent_stop_ruled' ORDER BY rowid")])


async def lead(world):
    return (await rpc(world.h, "thread.show", OPERATOR, thread_id=world.h.thread))["lead"]


async def give(world, stream_id=SENDER, thread=None, by=None):
    await rpc(world.h, "thread.lead.set", world.auth(by) if by else OPERATOR, thread_id=thread or world.h.thread, stream=stream_id)


async def merge(world, source, survivor):
    args = dict(thread_id=source, survivor_id=survivor)
    plan = await rpc(world.h, "thread.merge.preview", OPERATOR, **args)
    return await rpc(world.h, "thread.merge", OPERATOR, **args, request_id=f"join-{source}", reason="Related",
                     expected_revision=plan["expected_revision"], expected_survivor_revision=plan["expected_survivor_revision"])


async def moves(world, way):
    h = world.h
    if way == "set":
        return await give(world)
    if way == "desk_set":
        return await give(world, by=SEAT_A)
    if way == "replace":
        return await rpc(h, thread_replace.REPLACE, world.auth(SEAT_A), request_id="change-1", thread_id=h.thread, target={})
    if way == "handoff":
        return await h.store.work_lane_handoff(SEAT_B, SENDER)
    if way == "early_handoff":
        return await h.store.work_lane_handoff(SEAT_B, SENDER, check_only=True)
    return await merge(world, *((h.thread, h.other) if way == "merge" else (h.other, h.thread)))


@pytest.mark.parametrize("closed", [True, False], ids=["closed", "open"])
@pytest.mark.parametrize("way", ["set", "desk_set", "replace", "handoff", "early_handoff", "merge", "merge_into"])
def test_a_refused_thread_gets_no_other_agent_before_the_ruling(tmp_path, monkeypatch, way, closed) -> None:
    async def scenario(world):
        world.h.other = await opened(world.h, "Another thread")
        incident = await flag(world)
        if closed:
            await close(world)
        before = await lead(world)
        for _ in range(2):
            with pytest.raises(ValueError if "handoff" in way else VerbError, match=BLOCKED):
                await moves(world, way)
            assert await lead(world) == before
            await renew(world)
        assert await world.read(lambda conn: conn.execute("SELECT count(*) FROM v2_thread_replacements").fetchone()[0]) == 0
        await rule(world, incident)
        if way in ("set", "desk_set"):
            await moves(world, way)
            assert (await lead(world))["stream_id"] == SENDER
        # The flagged agent is never released, whatever the ruling was.
        if not closed:
            assert world.h.store.agents.stop(SEAT_B)["stop_cause"] == "refusal"
    judged(tmp_path, monkeypatch, scenario)


def test_another_thread_and_an_agent_without_one_are_not_held_up(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        other = await opened(world.h, "Another thread")
        incident = await flag(world, SENDER)
        [stop] = await listed(world)
        assert (stop["incident"], stop["thread_id"], stop["closed"]) == (incident, None, False)
        await rpc(world.h, "thread.lead.clear", OPERATOR, thread_id=world.h.thread)
        await give(world, SEAT_B, other)
    judged(tmp_path, monkeypatch, scenario)


def test_a_report_on_a_closed_agent_holds_the_thread_it_led_last(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await close(world)
        await give(world)  # Somebody else has taken over before the refusal was noticed.
        incident = await flag(world)
        assert incident == await flag(world) and world.h.store.agents.stop(SEAT_B) is None
        [stop] = await listed(world)
        assert (stop["incident"], stop["thread_id"], stop["closed"], stop["ask_operator"]) == (incident, world.h.thread, True, False)
        [body] = await told(world)
        assert "It is closed" in body and incident in body
        with pytest.raises(VerbError, match=BLOCKED):
            await rpc(world.h, "thread.lead.clear", OPERATOR, thread_id=world.h.thread)
            await give(world, SENDER)
        await rule(world, incident)
        assert await listed(world) == []
        await give(world)
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("closed", [False, True])
def test_an_agent_refused_before_it_led_holds_the_thread_it_was_given(tmp_path, monkeypatch, closed) -> None:
    """It was started with its work, and became the lead only after the refusal of its first turn."""
    async def scenario(world):
        await rpc(world.h, "thread.lead.clear", OPERATOR, thread_id=world.h.thread)
        incident = await flag(world, SENDER)
        await give(world)
        if closed:
            await close(world, SENDER)
        [stop] = await listed(world)
        assert (stop["incident"], stop["thread_id"], stop["closed"]) == (incident, world.h.thread, closed)
        await rpc(world.h, "thread.lead.clear", OPERATOR, thread_id=world.h.thread)
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world, SEAT_B)
        await rule(world, incident)
        await give(world, SEAT_B)
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("history", ["gone", "damaged"])
def test_the_history_decides_nothing(tmp_path, monkeypatch, history) -> None:
    """Every state of a second rejection is kept in the table, also when its entries cannot be read."""
    async def scenario(world):
        async def lose():
            await world.h.store.submit(lambda conn: (conn.execute(
                "DELETE FROM v2_routing_integrity_audit" if history == "gone" else
                "UPDATE v2_routing_integrity_audit SET metadata='{\"stop_cause\"'"), conn.commit()))
            await renew(world)
        first, second = await again(world)
        await lose()
        assert (await refused(rule(world, second))).code == "agent_stop_same_work_required"
        assert (await refused(rule(world, second, same_work=first))).code == "agent_stop_operator_required"
        answer = await word(world)
        await close(world, SENDER)
        await lose()
        [stop] = await listed(world)
        assert (stop["incident"], stop["thread_id"], stop["earlier"], stop["ask_operator"]) == (second, world.h.thread, [first], True)
        for run in (dict(native=NATIVE), dict(native="", stream_id=SENDER, generation=world.h.gen[SENDER])):
            assert (await refused(world.h.store.agents.check_resume(world.h.store, **run))).code == NO_RESUME
        await world.h.sessions.open(*SEAT_B.split(":"), provider="claude", pane_status="pane_alive")
        await world.h.sessions.refresh()
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world, SEAT_B)
        assert (await refused(rule(world, second, same_work="no", operator=answer))).code == "agent_stop_changed"
        await rule(world, second, same_work=first, operator=answer)
        await lose()
        assert await listed(world) == [] and len(await questions(world)) == 1
        ruled = await row_of(world, second)
        assert (ruled["same_work"], ruled["evidence"], ruled["proof"]) == (first, "review-1", answer)
    judged(tmp_path, monkeypatch, scenario)


def test_a_refusal_that_names_its_run_and_no_thread_holds_up_no_other_thread(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        other = await opened(world.h, "Another thread")
        incident = await flag(world)
        await forget(world, "thread_id")
        await give(world, SENDER, other)
        [stop] = await listed(world)
        assert (stop["incident"], stop["thread_id"]) == (incident, world.h.thread)
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("gone", [["thread_id"], ["thread_id", "generation"]], ids=["thread", "thread and run"])
def test_a_refusal_in_force_finds_its_thread_whatever_its_row_lacks(tmp_path, monkeypatch, gone) -> None:
    """The thread was not known at the stop, and the row does not help either."""
    async def scenario(world):
        incident = await flag(world)
        await forget(world, *gone)
        await rpc(world.h, "thread.lead.clear", OPERATOR, thread_id=world.h.thread)
        [stop] = await listed(world)
        assert (stop["incident"], stop["thread_id"]) == (incident, world.h.thread)
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
        await rule(world, incident)
        await give(world)
    judged(tmp_path, monkeypatch, scenario)


def test_while_the_thread_of_a_refusal_cannot_be_read_every_thread_waits(tmp_path, monkeypatch) -> None:
    """It can be any of them, and nobody knows whether this was a second rejection."""
    async def scenario(world):
        h, other = world.h, await opened(world.h, "Another thread")
        incident = await flag(world)
        await forget(world, "thread_id", "generation")
        await close(world)

        def broken(*_):
            raise RuntimeError("not now")
        with monkeypatch.context() as patch:
            patch.setattr(thread_leads, "last_led", broken)
            await world.guard.tick()
            for call in (listed(world), rule(world, incident), rule(world, incident, "refused")):
                error = await refused(call)
                assert error.code == "agent_stop_thread_not_read" and SEAT_B in str(error)
            with pytest.raises(VerbError, match=BLOCKED):
                await give(world, SENDER, other)
            assert (await refused(h.store.agents.check_resume(h.store, NATIVE))).code == NO_RESUME
        row = await row_of(world, incident)
        assert await rulings(world) == [] and (row["thread_id"], row["rejected_at"], row["cleared_at"]) == (None, None, None)
        # The next pass stores it, so the same failure holds up nobody any more.
        await world.guard.tick()
        assert (await row_of(world, incident))["thread_id"] == h.thread
        monkeypatch.setattr(thread_leads, "last_led", broken)
        assert (await rule(world, incident))["thread_id"] == h.thread
    judged(tmp_path, monkeypatch, scenario)


def test_an_agent_is_stopped_also_while_the_thread_of_another_refusal_cannot_be_read(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await flag(world)
        await forget(world, "thread_id")

        def broken(*_):
            raise RuntimeError("not now")
        monkeypatch.setattr(thread_leads, "last_led", broken)
        assert await flag(world, SENDER) == world.h.store.agents.stop(SENDER)["episode_id"]
    judged(tmp_path, monkeypatch, scenario)


def test_the_thread_of_an_open_agent_is_not_settled_yet(tmp_path, monkeypatch) -> None:
    """While it is open it can still be made the lead of a thread."""
    async def scenario(world):
        incident = await flag(world, SENDER)
        await world.guard.tick()
        assert (await row_of(world, incident))["thread_id"] is None
        other = await opened(world.h, "Another thread")
        await give(world, SENDER, other)
        await close(world, SENDER)
        await world.guard.tick()
        assert (await row_of(world, incident))["thread_id"] == other
    judged(tmp_path, monkeypatch, scenario)


def test_a_blocked_thread_can_be_parked_and_finished(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        h = world.h
        await rpc(h, APPEND, thread_id=h.thread, request_id="waiting", input="Private")
        await flag(world)
        await close(world)
        done = await finish(h, h.thread, world.auth(SEAT_A))
        assert done["state"] == "finished" and not h.inputs_at(SENDER)
        other = await opened(h, "Another thread")
        await give(world, SENDER, other)
        await flag(world, SENDER)
        revision = (await rpc(h, "thread.show", OPERATOR, thread_id=other))["revision"]
        parked = await rpc(h, "thread.defer", OPERATOR, thread_id=other, request_id="park-1",
                           expected_revision=revision, reason="Waits", due_at="2099-01-01T00:00:00Z")
        assert parked["state"] == "parked"
    judged(tmp_path, monkeypatch, scenario)


def test_the_desk_task_offers_an_agent_only_after_the_ruling(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        incident = await flag(world)
        await close(world)

        async def offer():
            return await world.read(lambda conn: thread_staffing._new_agent(
                thread_staffing.Scan(conn, world.h.ledger), dict(thread_id=world.h.thread, task_id="task-1")))
        assert (await offer())[0].startswith("Nobody gets its work before you have judged")
        await rule(world, incident)
        assert "lead set" in (await offer())[-1] or "replace" in (await offer())[-1]
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("left", ["entry", "no entry", "no entry, no new start"])
def test_a_stop_from_an_earlier_version_blocks_until_it_is_ruled_clean(tmp_path, monkeypatch, left) -> None:
    async def scenario(world):
        with monkeypatch.context() as patch:
            patch.setattr(agent_stop, "_record", lambda *_: None)
            incident = await flag(world)

        def age(conn):
            with conn:
                assert conn.execute("SELECT 1 FROM v2_agent_refusals").fetchone() is None
                if left != "entry":
                    conn.execute("DELETE FROM v2_routing_integrity_audit")
                conn.execute("UPDATE v2_routing_integrity_audit SET metadata=json_remove(metadata,'$.thread_id','$.stop_generation')")
        await world.read(age)
        assert [stop["incident"] for stop in await listed(world)] == [incident]
        if left.endswith("start"):
            with pytest.raises(VerbError, match=BLOCKED):
                await give(world)
            await world.guard.tick()
        else:
            await renew(world)
        assert (await row_of(world, incident))["holds"] == 1
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
        await rule(world, incident)
        await give(world)
        assert (await lead(world))["stream_id"] == SENDER and world.h.store.agents.stop(SEAT_B) is not None
        assert (await world.h.store.fetch_session(*SEAT_B.split(":")))["status"] == "open"
    judged(tmp_path, monkeypatch, scenario)


def test_the_desk_hears_once_how_many_old_refusals_were_recorded(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        async def earlier(*names, event="agent_stopped"):
            def write(conn):
                with conn:
                    conn.executemany("INSERT INTO v2_routing_integrity_audit VALUES (?,?,?,?,'daemon:agent_stop','refused:x',?,?)", [
                        (f"{event}-{name}", "localhost:old", name, event, json.dumps({"stop_cause": "refusal"}) if event.endswith("lifted")
                         else "{", "2020-01-01T00:00:00Z") for name in names])
            await world.h.store.submit(write)
            await renew(world)
            for _ in range(2):
                await world.guard.tick()

        async def lines():
            return [body.partition("\n")[2] for body in await told(world) if "from before this version" in body]
        await flag(world)
        await earlier()
        assert await lines() == []
        await earlier("old-1", "old-2", "old-3")
        several = "3 refusals from before this version were recorded. They hold up no thread and need no ruling."
        assert await lines() == [several] and len(await listed(world)) == 1
        await earlier()
        # After a step back to that version and forward again only what is new counts.
        await earlier("old-4")
        assert await lines() == [several, "1 refusal from before this version was recorded. It holds up no thread and needs no "
                                 "ruling."]
        await earlier("old-5", event="agent_stop_lifted")
        # A ruling that nobody needs is one like any other.
        assert (await rule(world, "old-1"))["thread_id"] is None and len(await lines()) == 2
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("clean", [False, True])
def test_a_refusal_after_an_earlier_version_resumed_the_agent_is_a_new_one(tmp_path, monkeypatch, clean) -> None:
    async def scenario(world):
        await old_incident(world, clean=clean)
        incident = await flag(world)
        assert incident != "old-1" and incident == await flag(world) and world.h.store.agents.stop(SEAT_B) is not None
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
        await close(world)
        assert incident == await flag(world)
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("heard", ["alone", "in a list"])
def test_the_desk_hears_once_more_of_a_stop_that_needs_a_ruling_now(tmp_path, monkeypatch, heard) -> None:
    """An earlier version told it to lift the stop or to replace the agent, and that is refused now."""
    async def scenario(world):
        with monkeypatch.context() as patch:
            patch.setattr(agent_stop, "_record", lambda *_: None)
            incident = await flag(world)

        def old(conn):
            with conn:
                if heard == "in a list":
                    agent_stop.tell(conn, {"stream_id": "", "episode_id": incident, "parent_stream_id": None}, f"{incident}:refusal",
                                    "1 agents are stopped.")
                conn.execute("DROP TABLE v2_agent_refusals")
        await world.h.store.submit(old)
        before = await told(world)
        async def heard_at():
            return await world.read(lambda conn: conn.execute("SELECT notified_at FROM v2_routing_integrity").fetchone()[0])
        for start in range(2):  # Every start fills the table, and only the first one makes the row.
            await world.h.store.submit(lambda conn: (agent_refusals.migrate(conn), conn.commit()))
            assert (await heard_at() is None) is (start == 0)
            for _ in range(2):
                await world.guard.tick()
        [line] = (await told(world))[len(before):]
        assert SEAT_B in line and agent_stop.command(incident) in line and "\n1 agent is stopped.\n" in line
        assert (await row_of(world, incident))["holds"] == 1 and len(await listed(world)) == 1
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("clean, at", [(False, OLD), (True, OLD), (False, "2999-01-01T00:00:00Z")], ids=["recorded", "ruled clean", "recorded in this run"])
def test_a_report_on_a_closed_agent_that_an_earlier_version_resumed_is_a_new_one(tmp_path, monkeypatch, clean, at) -> None:
    async def scenario(world):
        await old_incident(world, clean=clean, at=at)
        await close(world)
        incident = await flag(world)
        assert incident != "old-1" and incident == await flag(world)
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
    judged(tmp_path, monkeypatch, scenario)


def test_the_line_about_old_refusals_waits_for_a_desk(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await world.h.store.submit(lambda conn: (agent_refusals.insert(
            conn, incident="old-1", stream_id="localhost:old", refused_at="2020-01-01T00:00:00Z", holds=0), conn.commit()))
        with monkeypatch.context() as patch:
            patch.setattr(agent_stop, "_recipients", lambda *_: (None, None))
            await world.guard.tick()
        assert await told(world) == []
        await world.guard.tick()
        assert len(await told(world)) == 1
    judged(tmp_path, monkeypatch, scenario)


def test_a_model_change_and_a_refusal_at_one_time_block_the_thread(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        at = agent_stop.stamp()
        monkeypatch.setattr(agent_stop, "stamp", lambda: at)
        await world.stop(cause="model")
        await world.stop()
        await close(world)
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
    judged(tmp_path, monkeypatch, scenario)


def test_a_thread_that_cannot_be_read_never_costs_the_stop(tmp_path, monkeypatch, caplog) -> None:
    async def scenario(world):
        def broken(*_):
            raise thread_leads.ThreadLeadError("thread_lead_record_incomplete")
        monkeypatch.setattr(thread_leads, "lead_thread_of", broken)
        with caplog.at_level(logging.ERROR):
            incident = await flag(world)
        assert world.h.store.agents.stop(SEAT_B)["episode_id"] == incident and len(await told(world)) == 1
        assert "thread of a refused agent" in caplog.text
        # The record of the run still names its thread afterwards.
        assert (await listed(world))[0]["thread_id"] == world.h.thread
    judged(tmp_path, monkeypatch, scenario)


def test_a_refusal_during_a_replacement_keeps_the_thread_where_it_is(tmp_path, monkeypatch) -> None:
    async def body(h, client, pane, filing, tid, old):
        _, release = await replacing.halt(h, monkeypatch, "moving")
        await replacing.ask(client, tid, old)
        await replacing.reach(h, tid, "confirming")
        await replacing.successor(h, tid)
        await pane.reply()
        host, name = old["stream_id"].split(":")

        def stop(conn):
            with conn:
                agent_stop.store_stop(conn, session_row_conn(conn, host, name), "refusal", code="cyber_policy", native=NATIVE,
                                      model="m", effort="high", at=agent_stop.stamp())
            return None, agent_stop.current(conn, old["stream_id"])
        await h.store.agents.change(old["stream_id"], h.store.submit(stop))
        await release()
        assert (await replacing.reach(h, tid, "recovery"))["error"] == BLOCKED
        assert (await replacing.show(client, tid))["lead"] == old
        outcome = await h.store.get_spawn_outcome(*(await replacing.row(h, tid))["successor_stream"].split(":"))
        assert "prompts" not in outcome["delivery_receipt"]["handoff"]["steps"]  # Its questions stay as well.
        for _ in range(2):
            await replacing.stop_worker(h)
            await thread_replace.tick(h.ledger)
            await asyncio.sleep(0.1)
        told = [n for n in await notices(h) if n["notice_id"].startswith("thread-replace:") and n["recipient_stream_id"] == SEAT_A]
        assert len(told) <= 1 and sum(BLOCKED in n["body"] for n in await notices(h)) == 1
    replacing.journey(tmp_path, monkeypatch, body)


def test_after_a_clean_ruling_the_thread_changes_from_the_stopped_agent_to_a_new_one(tmp_path, monkeypatch) -> None:
    async def body(h, client, pane, filing, tid, old):
        guard = CodexGuard(h.store, h.sessions, local_host=HOST)
        desk = {"_auth_context": replacing.seat(h, SEAT_A)}
        incident = (await guard.report_stop({"stream_id": old["stream_id"], "reason": "Seen in its chat", **desk}))["incident"]
        model = replacing.another()["model"]

        async def change(key):
            return await rpc(h, thread_replace.REPLACE, desk["_auth_context"], request_id=key, thread_id=tid, target={"model": model})
        with pytest.raises(VerbError, match=BLOCKED):
            await change("desk-1")
        await guard.rule_stop({"incident": incident, "result": "clean", "evidence": "review-1", **desk})
        await change("desk-1")
        await replacing.reach(h, tid, "confirming")
        fresh = await replacing.successor(h, tid)
        await pane.reply()
        await replacing.reach(h, tid, "complete")
        assert (await replacing.show(client, tid))["lead"] == fresh
        assert (await h.store.fetch_session(*old["stream_id"].split(":")))["status"] == "closed"
    replacing.journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("how", ["structured", "reported", "reported_closed", "thread_not_read"])
def test_a_successor_that_refuses_before_it_leads_holds_the_thread(tmp_path, monkeypatch, how) -> None:
    """Its first input has the latest messages of the thread, so the same work can be refused before it confirms."""
    async def body(h, client, pane, filing, tid, old):
        guard, desk = CodexGuard(h.store, h.sessions, local_host=HOST), {"_auth_context": replacing.seat(h, SEAT_A)}

        async def report(stream_id):
            return (await guard.report_stop({"stream_id": stream_id, "reason": "Seen in its chat", **desk}))["incident"]

        async def change(key):
            return await rpc(h, thread_replace.REPLACE, desk["_auth_context"], request_id=key, thread_id=tid,
                             target={"model": replacing.another()["model"]})

        async def give_up():
            await h.store.submit(lambda conn: (conn.execute(
                "UPDATE v2_thread_replacements SET deadline='2000-01-01T00:00:00Z'"), conn.commit()))
            await replacing.stop_worker(h)
            await thread_replace.tick(h.ledger)
            await replacing.reach(h, tid, "failed")
        first = await report(old["stream_id"])
        await guard.rule_stop({"incident": first, "result": "clean", "evidence": "review-1", **desk})
        await change("desk-1")
        await replacing.reach(h, tid, "confirming")
        fresh = (await replacing.successor(h, tid))["stream_id"]
        if how == "reported_closed":
            await give_up()
        if how == "structured":
            def stop(conn):
                with conn:
                    agent_stop.store_stop(conn, session_row_conn(conn, *fresh.split(":")), "refusal", code="cyber_policy",
                                          native=NATIVE, model="m", effort="high", at=agent_stop.stamp())
                return None, agent_stop.current(conn, fresh)
            await h.store.agents.change(fresh, h.store.submit(stop))
            second = h.store.agents.stop(fresh)["episode_id"]
        elif how == "thread_not_read":
            def broken(*_):
                raise thread_leads.ThreadLeadError("thread_lead_record_incomplete")
            with monkeypatch.context() as patch:
                patch.setattr(thread_leads, "lead_thread_of", broken)
                second = await report(fresh)
        else:
            second = await report(fresh)
        if how != "reported_closed":
            await give_up()
        [stop] = [item for item in (await guard.list_stops(desk))["stops"] if item["incident"] == second]
        assert (stop["thread_id"], stop["earlier"], stop["closed"]) == (tid, [first], True)
        with pytest.raises(VerbError, match=BLOCKED):
            await change("desk-2")
        ruling = {"incident": second, "result": "clean", "evidence": "review-2", **desk}
        assert (await refused(guard.rule_stop(ruling))).code == "agent_stop_same_work_required"
        assert (await refused(guard.rule_stop(ruling | {"same_work": first}))).code == "agent_stop_operator_required"
    replacing.journey(tmp_path, monkeypatch, body)


def test_a_refusal_between_the_order_and_the_start_ends_the_change(tmp_path, monkeypatch) -> None:
    async def body(h, client, pane, filing, tid, old):
        guard, desk = CodexGuard(h.store, h.sessions, local_host=HOST), {"_auth_context": replacing.seat(h, SEAT_A)}
        gate, reported = h.server.spawnctl.thread_gate, []
        first_input = gate.first_input

        async def then_refused(*args):
            text = await first_input(*args)  # All that is asked before the claim is answered.
            reported.append(await guard.report_stop({"stream_id": old["stream_id"], "reason": "Seen in its chat", **desk}))
            return text
        gate.first_input = then_refused
        before = await world_sessions(h)
        await rpc(h, thread_replace.REPLACE, desk["_auth_context"], request_id="desk-1", thread_id=tid,
                  target={"model": replacing.another()["model"]})
        row = await replacing.reach(h, tid, "failed", "confirming")
        assert (row["state"], row["error"], len(reported)) == ("failed", BLOCKED, 1)
        assert await world_sessions(h) == before
    replacing.journey(tmp_path, monkeypatch, body)


async def world_sessions(h):
    return await h.store.read(lambda conn: conn.execute("SELECT count(*) FROM sessions").fetchone()[0])


@pytest.mark.retired_evolution_path
def test_a_private_thread_sends_refused_work_to_nobody_before_the_ruling(tmp_path, monkeypatch) -> None:
    async def body(h):
        await private.prepare(h)
        private.install_fake_launcher(h, monkeypatch, starts := [])
        private.install_transcript(h, monkeypatch)
        guard, desk = CodexGuard(h.store, h.sessions, local_host=HOST), {"_auth_context": replacing.seat(h, SEAT_A)}
        first = await private.direct(h, "start", private.start_args())
        incident = (await guard.report_stop({"stream_id": first["lead"]["stream_id"], "reason": "Seen in its chat", **desk}))["incident"]
        await close_lead(h, first["lead"])
        recovery = {"thread_id": first["thread_id"], "request_id": "start-one", "expected_lead": first["lead"]}
        for _ in range(2):
            with pytest.raises(VerbError, match=BLOCKED):
                await private.direct(h, "recover", recovery)
            assert len(h.tmux.inputs) == len(starts) == 1  # Nor does an agent start that would only wait.
        await guard.rule_stop({"incident": incident, "result": "clean", "evidence": "review-1", **desk})
        assert (await private.direct(h, "recover", recovery))["lead"] != first["lead"] and len(h.tmux.inputs) == 2
    _run(tmp_path, body, front_desk=True)


@pytest.mark.retired_evolution_path
def test_a_further_private_message_starts_no_agent_before_the_ruling(tmp_path, monkeypatch) -> None:
    async def body(h):
        _, filing = await private.prepare(h)
        private.install_fake_launcher(h, monkeypatch, starts := [])
        private.install_transcript(h, monkeypatch)
        guard, desk = CodexGuard(h.store, h.sessions, local_host=HOST), {"_auth_context": replacing.seat(h, SEAT_A)}
        first = await private.direct(h, "start", private.start_args())
        await private.native_event(h, first["lead"]["stream_id"], "An answer", "assistant", "final")
        await filing.tick()
        incident = (await guard.report_stop({"stream_id": first["lead"]["stream_id"], "reason": "Seen in its chat", **desk}))["incident"]
        await close_lead(h, first["lead"])
        message = {"thread_id": first["thread_id"], "request_id": "next", "input": "Go on", "expected_lead": first["lead"]}
        with pytest.raises(VerbError, match=BLOCKED):
            await private.direct(h, "send", message)
        assert len(h.tmux.inputs) == len(starts) == 1
        await guard.rule_stop({"incident": incident, "result": "clean", "evidence": "review-1", **desk})
        assert (await private.direct(h, "send", message))["lead"] != first["lead"] and len(starts) == 2
    _run(tmp_path, body, front_desk=True)


# -- the flagged agent is never resumed ------------------------------------

async def shut(world, name):
    row = await world.store.fetch_session(HOST, name)
    await world.store.mark_closed(HOST, name, closed_at="2099-01-01T00:00:00Z", pane_status="pane_dead",
                                  expected_generation=row["session_generation"])


async def resumed(world, provider, native=NATIVE):
    terminal = Terminal(world)
    error = await refused(SpawnCtl(world.store, world.sessions, tmux=terminal).spawn({
        "type": "spawn", "schema": "SpawnRequestV2", "spawn_profile": "desktop_manual", "provider": provider,
        "model": "claude-opus-5-5" if provider == "claude" else "gpt-6.3-astra", "effort": "high", "resume_session_id": native,
        "request_id": "again", "idempotency_key": "again", "_auth_context": await world.auth(DESK)}, HOST))
    assert terminal.effects == []
    return error.code


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("how", ["reported", "structured"])
def test_a_refused_agent_is_never_resumed(tmp_path, provider, how) -> None:
    async def scenario(world):
        stream_id, name = (LEAD, "lead") if provider == "claude" else (AGENT, "agent")
        await world.store.update_session(HOST, "lead", claude_session_id=NATIVE)
        await world.store.update_session(HOST, "agent", observer_binding={"transcript": {"session_id": NATIVE, "path": str(world.transcript)}})
        if how == "reported":
            await report_stop(world, stream_id=stream_id)
        elif provider == "codex":
            world.write(refusal("cyber_policy"))
            await world.guard.catch_up(AGENT)
        else:
            event = claude(1, stop_reason="refusal", source_session_identity=NATIVE)
            await world.store.append_session_event(LEAD, event, identity="c1", limit=500)
            await RoutingIntegrity(world.store, world.sessions).observe_claude_event(event)
        incident = world.stop(stream_id)["episode_id"]
        await shut(world, name)
        assert await resumed(world, provider) == NO_RESUME
        await world.restart()
        await world.guard.rule_stop({"incident": incident, "result": "clean", "evidence": "review-1", "_auth_context": await world.auth(DESK)})
        assert await resumed(world, provider) == NO_RESUME
    play(tmp_path, scenario)


def test_a_conversation_that_changed_its_name_is_still_the_refused_run(tmp_path) -> None:
    async def scenario(world):
        later = NATIVE[:-1] + "2"
        event = claude(1, stop_reason="refusal", source_session_identity=NATIVE)
        await world.store.append_session_event(LEAD, event, identity="c1", limit=500)
        await RoutingIntegrity(world.store, world.sessions).observe_claude_event(event)
        await world.store.update_session(HOST, "lead", claude_session_id=later)
        await shut(world, "lead")
        assert await resumed(world, "claude", later) == NO_RESUME
    play(tmp_path, scenario)


def test_an_agent_cleared_by_an_earlier_version_can_be_resumed(tmp_path) -> None:
    async def scenario(world):
        await world.store.update_session(HOST, "lead", claude_session_id=NATIVE)
        await report_stop(world, stream_id=LEAD)
        await lifted_before(world.store, LEAD)
        await shut(world, "lead")
        assert await resumed(world, "claude") != NO_RESUME
    play(tmp_path, scenario)


@pytest.mark.parametrize("state, back", [("clean_run", True), ("refused", False), ("ruled_clean", False), ("blocked_by_another", False)])
def test_a_refused_run_does_not_get_its_thread_back(tmp_path, monkeypatch, state, back) -> None:
    async def scenario(world):
        h, (host, name) = world.h, SEAT_B.split(":")
        if state == "blocked_by_another":
            await give(world)
            await give(world, SEAT_B)
        incident = await flag(world) if state in ("refused", "ruled_clean") else None
        await close(world)
        if state == "blocked_by_another":
            await close(world, SENDER)
            await flag(world, SENDER)
        if state == "ruled_clean":
            await rule(world, incident)
        # A start of an earlier version went through. The service looks for such runs on its own.
        old = h.gen[SEAT_B]
        opened_again = await h.sessions.open(host, name, provider="claude", pane_status="pane_alive", claude_session_id=NATIVE)
        h.gen[SEAT_B] = opened_again["session_generation"]
        await h.store.set_spawn_outcome(host, name, "delivered", request_id="earlier", delivery_receipt={
            "resume_generation": h.gen[SEAT_B], "resume_previous_generation": old})

        def look(conn):
            parent, end = h.ledger.composite_stream, conn.execute("SELECT max(sequence) FROM v2_thread_lead_events").fetchone()[0]
            with conn:
                return thread_resume.reconcile(conn, parent, 0, end, probe=True), thread_resume.reconcile(conn, parent, 0, end, probe=False)
        found = await world.read(look)
        assert (found != (None, None)) == back
        assert ((await lead(world))["generation"] == h.gen[SEAT_B]) == back
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("damage", ["no_seat", "another_lead_record"])
def test_a_damaged_record_never_fails_the_look_for_resumed_leads(tmp_path, monkeypatch, damage) -> None:
    async def scenario(world):
        h, (host, name) = world.h, SEAT_B.split(":")
        broken = await opened(h, "Another thread")
        await close(world)
        old = h.gen[SEAT_B]
        if damage == "another_lead_record":
            # The thread was finished and opened again. Who led it last is then looked up over all threads.
            await finish(h, h.thread, world.auth(SEAT_A))
            await give(world, SENDER, broken)
        again = await h.sessions.open(host, name, provider="claude", pane_status="pane_alive", claude_session_id=NATIVE)
        await h.store.set_spawn_outcome(host, name, "delivered", request_id="earlier", delivery_receipt={
            "resume_generation": again["session_generation"], "resume_previous_generation": old})

        def harm(conn):
            with conn:
                if damage == "no_seat":
                    return conn.execute("DELETE FROM sessions WHERE session_name=?", (name,)).rowcount
                conn.execute("INSERT INTO v2_thread_events (thread_id,operation,actor,created_at) VALUES (?,'reopened','fixture','2099-01-01')",
                             (h.thread,))
                return conn.execute("""UPDATE v2_thread_lead_events SET lead_stream_id=NULL,lead_generation=NULL WHERE sequence IN (
                    SELECT sequence FROM v2_thread_events WHERE thread_id=?)""", (broken,)).rowcount
        assert await world.read(harm) == 1

        def look(conn):
            return thread_resume.reconcile(conn, h.ledger.composite_stream, 0, 10 ** 9, probe=True)
        assert await world.read(look) is None
    judged(tmp_path, monkeypatch, scenario)


# -- the ruling ------------------------------------------------------------

def test_only_the_desk_rules_and_only_on_a_known_incident(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        incident = await flag(world)
        for by in (SEAT_B, SENDER):
            assert (await refused(rule(world, incident, by=by))).code == "agent_stop_desk_only"
        assert (await refused(rule(world, "agent-stop-unknown"))).code == "agent_stop_incident_unknown"
        assert (await refused(rule(world, incident, "perhaps"))).code == "agent_stop_result_invalid"
        assert (await refused(rule(world, incident, evidence=" "))).code == "agent_stop_evidence_required"
        assert (await refused(rule(world, incident, same_work="agent-stop-unknown"))).code == "agent_stop_same_work_unknown"
        assert await rulings(world) == []
    judged(tmp_path, monkeypatch, scenario)


def test_the_same_ruling_twice_is_one_row(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        incident = await flag(world)
        first = await rule(world, incident)
        assert first | {"request_id": None} == await rule(world, incident) | {"request_id": None}
        assert await rulings(world) == [("clean", "review-1")] and await questions(world) == []
        # What was cleared stays cleared: the thread may have its new agent already.
        assert (await refused(rule(world, incident, "refused"))).code == "agent_stop_ruled_clean"
        [stop] = await listed(world)
        assert (stop["ruling"], stop["closed"]) == ("clean", False)
    judged(tmp_path, monkeypatch, scenario)


def test_a_refusal_is_ruled_and_not_lifted(tmp_path) -> None:
    async def scenario(world):
        incident = (await report_stop(world))["incident"]
        error = await refused(world.guard.lift_stop({"stream_id": AGENT, "cause": "refusal", "reason": "Checked",
                                                     "_auth_context": await world.auth(DESK)}))
        assert error.code == "agent_stop_rule_required" and f"agent-stop rule --incident {incident}" in str(error)
        assert world.stop()["stop_cause"] == "refusal"
    play(tmp_path, scenario)


def test_the_messages_say_who_acts_next(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await world.h.store.update_session(*SEAT_B.split(":"), parent_stream_id=SENDER)
        incident = await flag(world, by=SENDER)
        [desk], [parent] = await told(world), await told(world, SENDER)
        common = ("The provider refused a turn of this agent, or its lead reported one. It is stopped. "
                  "Its thread gets no other agent before the front desk has ruled.")
        command = f"agent-orch agent-stop rule --incident {incident} --result clean|refused --evidence REF"
        assert common in desk and "Assign an independent reviewer now. Do not ask the operator." in desk and command in desk
        assert common in parent and "Assign" not in parent and "agent-stop rule" not in parent
        assert "--same-work" not in desk and "lift" not in desk + parent
        error = await refused(world.h.store.agents.change(SEAT_B, world.h.store.submit(
            lambda conn: agent_stop.gate_report(conn, SEAT_B, None, None))))
        assert "file it again" not in str(error)
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("before", ["answered", "ordered"])
def test_later_work_and_an_order_of_the_desk_are_held_the_same_way(tmp_path, monkeypatch, before) -> None:
    async def scenario(world):
        h = world.h
        if before == "answered":
            await rpc(h, APPEND, thread_id=h.thread, request_id="first", input="Private")
            assignment = await world.read(lambda conn: thread_leads.current_assignment(conn, h.thread, "first"))
            ref = dict(thread_id=h.thread, original_request_id="first", assignment_sequence=assignment["assignment_sequence"])
            view = await rpc(h, "thread.read.v2", world.auth(SEAT_B), request_id="read", **ref)
            await rpc(h, "thread.answer.v2", world.auth(SEAT_B), request_id="reply", **ref, dispatch_id=view["dispatch_id"],
                      message="A first answer", state="final")
        else:
            await world.tells(SEAT_A, "order", to=SEAT_B)
        incident = await flag(world)
        await close(world)
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
        await rule(world, incident)
        await give(world)
    judged(tmp_path, monkeypatch, scenario)


def test_two_reports_of_one_closed_run_are_one_incident(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        await close(world)
        incident = await flag(world)
        await renew(world)
        assert await flag(world) == incident and len(await listed(world)) == 1
    judged(tmp_path, monkeypatch, scenario)


# -- the second rejection --------------------------------------------------

async def word(world, key="operator-word"):
    """A real message of the operator on this thread."""
    await rpc(world.h, APPEND, thread_id=world.h.thread, request_id=key, input="Go on with it")
    return key


def test_an_upheld_refusal_asks_the_operator_once(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        incident = await flag(world)
        await close(world)
        for _ in range(2):
            assert (await rule(world, incident, "refused"))["ask_operator"] is True
        [question] = await questions(world)
        assert incident in question and (await listed(world))[0]["ask_operator"] is True
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
        assert (await refused(rule(world, incident))).code == "agent_stop_operator_required"
        assert (await refused(rule(world, incident, operator="invented"))).code == "agent_stop_operator_invalid"
        with pytest.raises(VerbError, match=BLOCKED):
            await give(world)
        await rule(world, incident, operator=await word(world))
        await give(world)
        assert len(await questions(world)) == 1 and [row[0] for row in await rulings(world)] == ["refused", "clean"]
    judged(tmp_path, monkeypatch, scenario)


async def again(world):
    """A first refusal that was cleared, and then the new agent of the thread refuses as well."""
    first = await flag(world)
    await close(world)
    await rule(world, first)
    await give(world)
    return first, await flag(world, SENDER)


def test_a_second_refusal_on_a_thread_names_the_first(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        first, second = await again(world)
        assert first in (await told(world))[-1] and "--same-work" in (await told(world))[-1]
        [stop] = await listed(world)
        assert (stop["incident"], stop["earlier"]) == (second, [first])
        error = await refused(rule(world, second))
        assert error.code == "agent_stop_same_work_required" and first in str(error)
        # Another work is a first refusal of its own.
        assert (await rule(world, second, same_work="no"))["ask_operator"] is False
        assert await questions(world) == []
        await rpc(world.h, "thread.lead.clear", OPERATOR, thread_id=world.h.thread)
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("at_once", [False, True])
def test_the_same_work_refused_again_asks_the_operator(tmp_path, monkeypatch, at_once) -> None:
    async def scenario(world):
        first, second = await again(world)
        early = await word(world, "before-the-question")
        if at_once:
            # The question is asked with this ruling, so no earlier word can answer it.
            assert (await refused(rule(world, second, same_work=first, operator=early))).code == "agent_stop_operator_invalid"
            assert len(await questions(world)) == 1
        else:
            assert (await refused(rule(world, second, same_work=first))).code == "agent_stop_operator_required"
            # It is stored before the answer, so a later word does not take it back.
            assert (await refused(rule(world, second, same_work="no"))).code == "agent_stop_changed"
            assert (await refused(rule(world, second, same_work=first, operator=early))).code == "agent_stop_operator_invalid"
        assert (await listed(world))[0]["ask_operator"] is True and [row[0] for row in await rulings(world)] == ["clean"]
        proof = await word(world)
        for _ in range(2):
            await rule(world, second, same_work=first, operator=proof)
        [question] = await questions(world)
        assert first in question
        await close(world, SENDER)
        await world.h.sessions.open(*SEAT_B.split(":"), provider="claude", pane_status="pane_alive")
        await world.h.sessions.refresh()
        await give(world, SEAT_B)
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("button", [True, False])
def test_an_answer_of_the_operator_on_a_card_answers_the_question(tmp_path, monkeypatch, button) -> None:
    async def scenario(world):
        world.h.ledger.questions_path = str(tmp_path / "notifications.db")
        async with cards.services(world.h, tmp_path) as (notify, _):
            async def card(key, auth=OPERATOR):
                asked = await notify.prompt({**cards._ask(key, producer=SEAT_A), "_auth_context": world.auth(SEAT_A)})
                assert asked["type"] == "prompt.ask.ok", asked
                answer = {"request_id": "answer-" + key, "selections": ["yes"], "_auth_context": auth}
                done = await (notify.notification({"type": "notification.resolve", "action_kind": "yes_no", **answer,
                                                   "notification_id": asked["notification"]["notification_id"]})
                              if button else notify.prompt({"type": "prompt.answer", "question_id": key, **answer}))
                assert done["type"].endswith(".ok"), done
                return key
            incident = await flag(world)
            await close(world)
            early = await card("before-the-question")
            await rule(world, incident, "refused")
            relayed = await card("answered-by-an-agent", world.auth(SEAT_A))
            for other in (early, relayed):
                assert (await refused(rule(world, incident, operator=other))).code == "agent_stop_operator_invalid"
            with pytest.raises(VerbError, match=BLOCKED):
                await give(world)
            await rule(world, incident, operator=await card("go-on"))
            await give(world)
    judged(tmp_path, monkeypatch, scenario)


def test_unverified_card_is_not_proof(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        world.h.ledger.questions_path = str(tmp_path / "notifications.db")
        async with cards.services(world.h, tmp_path) as (notify, _):
            incident = await flag(world)
            await close(world)
            await rule(world, incident, "refused")
            asked = await notify.prompt({**cards._ask("choice", producer=SEAT_A), "_auth_context": world.auth(SEAT_A)})
            assert asked["type"] == "prompt.ask.ok", asked
            done = await notify.prompt({"type": "prompt.answer", "question_id": "choice", "request_id": "answer-choice",
                                        "selections": ["yes"], "_auth_context": OPERATOR})
            assert done["type"].endswith(".ok"), done
            question_row = tags.question_row

            def unverified(conn, reference):
                row = dict(question_row(conn, reference))
                answer = json.loads(row["answer"])
                assert answer.pop("actor_verified") is True
                return row | {"answer": json.dumps(answer)}
            with monkeypatch.context() as patch:
                patch.setattr(tags, "question_row", unverified)
                assert (await refused(rule(world, incident, operator="choice"))).code == "agent_stop_operator_invalid"
            await rule(world, incident, operator="choice")
    judged(tmp_path, monkeypatch, scenario)


def test_one_question_for_all_rejections_of_one_work(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        first, second = await again(world)
        await rule(world, second, "refused", same_work=first)
        await rule(world, first) # A repeat changes nothing.
        assert len(await questions(world)) == 1
    judged(tmp_path, monkeypatch, scenario)


def test_after_clean_the_ruling_stays_as_it_is(tmp_path, monkeypatch) -> None:
    """The work may go on already, so nobody can say afterwards that it had been refused before."""
    async def scenario(world):
        first, second = await again(world)
        await rule(world, second, same_work="no")
        ruled = await row_of(world, second)
        for late in (dict(same_work=first), dict(result="refused", same_work="no"), dict(result="refused", same_work=first)):
            assert (await refused(rule(world, second, **late))).code == "agent_stop_ruled_clean"
        answer = await rule(world, second, same_work="no")
        assert answer["result"] == "clean" and answer["ask_operator"] is False
        assert await row_of(world, second) == ruled and await questions(world) == []
    judged(tmp_path, monkeypatch, scenario)


def test_a_late_ruling_never_replaces_a_newer_one(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        incident = await flag(world)
        await close(world)
        before = await row_of(world, incident)
        await rule(world, incident)
        ruled = await row_of(world, incident)
        for fields in (dict(rejected_at="later"), dict(same_work="first"), dict(cleared_at="later", evidence="x", proof="y")):
            with pytest.raises(VerbError, match="Another ruling came first"):
                await world.read(lambda conn, fields=fields: agent_stop._set(conn, dict(before), "cleared_at", **fields))
        assert await row_of(world, incident) == ruled
    judged(tmp_path, monkeypatch, scenario)


def test_a_question_that_was_asked_before_the_earlier_work_was_named_is_the_question(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        first, second = await again(world)
        await rule(world, second, "refused", same_work="no")
        answer = await word(world)
        assert (await refused(rule(world, second, same_work=first))).code == "agent_stop_operator_required"
        assert len(await questions(world)) == 1 and (await row_of(world, first))["asked_at"] is None
        await rule(world, second, same_work=first, operator=answer)
    judged(tmp_path, monkeypatch, scenario)


async def damage(world, incident, **fields):
    """What no writer of the service does: a field that is set gets another value."""
    def change(conn):
        with conn:
            conn.execute("DROP TRIGGER v2_agent_refusals_set")
            for name, value in fields.items():
                conn.execute(f"UPDATE v2_agent_refusals SET {name}=? WHERE incident=?", (value, incident))
            agent_refusals.migrate(conn)
    await world.h.store.submit(change)


async def third(world, same_work="no", **fields):
    """A second refusal is cleared as well, and then the third agent of the thread refuses."""
    first, second = await again(world)
    if same_work == "first":
        assert (await refused(rule(world, second, same_work=first))).code == "agent_stop_operator_required"
        fields["operator"] = await word(world, "second-answer")
    await rule(world, second, same_work=first if same_work == "first" else same_work, **fields)
    await close(world, SENDER)
    host, name = SEAT_B.split(":")
    await world.h.sessions.open(host, name, provider="claude", pane_status="pane_alive", claude_session_id="third-native")
    await world.h.sessions.refresh()
    await give(world, SEAT_B)
    return first, second, await flag(world)


@pytest.mark.parametrize("result", ["clean", "refused"])
@pytest.mark.parametrize("other", ["second", "no"])
def test_a_ruling_never_names_another_work_than_the_one_stored(tmp_path, monkeypatch, other, result) -> None:
    async def scenario(world):
        first, second, last = await third(world)
        assert (await listed(world))[0]["earlier"] == [first, second]
        assert (await refused(rule(world, last, same_work=first))).code == "agent_stop_operator_required"
        answer, before = await word(world), await row_of(world, last)
        error = await refused(rule(world, last, result, same_work=second if other == "second" else "no", operator=answer))
        assert error.code == "agent_stop_changed" and first in str(error)
        assert await row_of(world, last) == before and (await row_of(world, second))["asked_at"] is None
        await rule(world, last, same_work=first, operator=answer)
        ruled = await row_of(world, last)
        for late in (second, "no"):
            error = await refused(rule(world, last, same_work=late, operator=answer))
            assert error.code == "agent_stop_ruled_clean" and first in str(error)
        await rule(world, last, same_work=first, operator=answer)
        assert await row_of(world, last) == ruled and len(await questions(world)) == 1
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("named", ["first", "second"])
def test_an_answer_clears_only_refusals_that_are_older(tmp_path, monkeypatch, named) -> None:
    """The first question of the work keeps its time. A later refusal is asked about once more, and only once."""
    async def scenario(world):
        first, second, last = await third(world, "first")
        asked, work = (await row_of(world, first))["asked_at"], first if named == "first" else second
        for _ in range(2):
            error = await refused(rule(world, last, same_work=work, operator="second-answer"))
            assert error.code == "agent_stop_operator_invalid"
        assert (await refused(rule(world, last, same_work=work))).code == "agent_stop_operator_required"
        assert len(await questions(world)) == 1
        [line] = [body for body in await told(world) if "Ask the operator again" in body]
        assert first in line and last in line
        assert (await row_of(world, first))["asked_at"] == asked and (await row_of(world, last))["asked_at"] is None
        entries = await world.read(lambda conn: [row[0] for row in conn.execute(
            "SELECT episode_id FROM v2_routing_integrity_audit WHERE event_type='agent_stop_ask_operator' ORDER BY rowid")])
        assert entries == [first, last]
        assert await world.read(lambda conn: thread_leads.blocked(conn, world.h.thread))
        answer = await word(world, "third-answer")
        for _ in range(2):
            await rule(world, last, same_work=work, operator=answer)
        assert len([body for body in await told(world) if "Ask the operator" in body]) == 2
        assert not await world.read(lambda conn: thread_leads.blocked(conn, world.h.thread))
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("hours, zone, older", [(-1, 5, True), (-1, 0, True), (0, -5, False), (0, 0, False), (0, None, False)])
def test_the_time_of_a_refusal_counts_as_an_instant(tmp_path, monkeypatch, hours, zone, older) -> None:
    """An earlier version can have written it in another form. What cannot be read is never older than an answer."""
    from datetime import datetime, timedelta, timezone

    async def scenario(world):
        first, _, last = await third(world, "first")
        at = "no time" if zone is None else (datetime.now(timezone.utc) + timedelta(hours=hours)).astimezone(
            timezone(timedelta(hours=zone))).isoformat(timespec="microseconds")
        await damage(world, last, refused_at=at)
        ruling = rule(world, last, same_work=first, operator="second-answer")
        if older:
            await ruling
        else:
            assert (await refused(ruling)).code == "agent_stop_operator_invalid"
        assert len([body for body in await told(world) if "Ask the operator again" in body]) == (not older)
    judged(tmp_path, monkeypatch, scenario)


def test_an_answer_from_before_the_question_never_counts(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        incident = await flag(world)
        await close(world)
        answer = await word(world)
        await rule(world, incident, "refused")
        assert (await refused(rule(world, incident, operator=answer))).code == "agent_stop_operator_invalid"
        await damage(world, incident, asked_at="no time")
        assert (await refused(rule(world, incident, operator=answer))).code == "agent_stop_operator_invalid"
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("name", ["asked_at", "refused_at"])
def test_no_answer_counts_when_a_time_is_at_the_edge_of_the_calendar(tmp_path, monkeypatch, name) -> None:
    async def scenario(world):
        first, second = await again(world)
        assert (await refused(rule(world, second, same_work=first))).code == "agent_stop_operator_required"
        await damage(world, first if name == "asked_at" else second, **{name: "0001-01-01T00:00:00+05:00"})
        ruling = rule(world, second, same_work=first, operator=await word(world))
        assert (await refused(ruling)).code == "agent_stop_operator_invalid"
    judged(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("cleared", [True, False])
def test_a_new_desk_is_not_asked_once_more(tmp_path, monkeypatch, cleared) -> None:
    async def scenario(world):
        h = world.h
        first, _, last = await third(world, "first")
        assert (await refused(rule(world, last, same_work=first))).code == "agent_stop_operator_required"
        answer = await word(world, "third-answer")
        if cleared:
            await rule(world, last, same_work=first, operator=answer)
        assert len([body for body in await told(world) if "Ask the operator again" in body]) == 1
        host, name = SENDER.split(":")
        h.gen[SENDER] = (await h.sessions.open(host, name, provider="claude", pane_status="pane_alive"))["session_generation"]
        await h.sessions.refresh()
        await h.store.recover_assistant_binding(name=h.composite.config.name, target_stream_id=SENDER, target_generation=h.gen[SENDER])
        await h.composite.load_binding()
        if cleared:
            assert (await rule(world, last, by=SENDER, same_work=first, operator=answer))["ask_operator"] is False
        else:
            assert (await refused(rule(world, last, by=SENDER, same_work=first))).code == "agent_stop_operator_required"
        assert not [body for body in await told(world, SENDER) if "Ask the operator again" in body]
    judged(tmp_path, monkeypatch, scenario)


def test_every_rejection_stays_in_the_history(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        incident = await flag(world)
        await close(world)
        for review in ("review-1", "review-2", "review-2"):
            await rule(world, incident, "refused", evidence=review)
        assert await rulings(world) == [("refused", "review-1"), ("refused", "review-2")] and len(await questions(world)) == 1
    judged(tmp_path, monkeypatch, scenario)


def test_a_refusal_after_a_merge_names_the_first_of_the_other_thread(tmp_path, monkeypatch) -> None:
    async def scenario(world):
        h = world.h
        first = await flag(world)
        await close(world)
        await rule(world, first)
        other = await opened(h, "Another thread")
        await give(world, SENDER, other)
        await merge(world, h.thread, other)
        second = await flag(world, SENDER)
        assert first in (await told(world))[-1] and (await listed(world))[0]["earlier"] == [first]
        assert (await refused(rule(world, second))).code == "agent_stop_same_work_required"
    judged(tmp_path, monkeypatch, scenario)


# -- one place for each effect ---------------------------------------------

def test_every_effect_has_one_place_in_the_service() -> None:
    calls = {"new-session": set(), "put_report": set(), "Tmux": set()}
    for path in SERVICE.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and node.value == "new-session":
                calls["new-session"].add(path.name)
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name == "put_report":
                calls[name].add(path.name)
            if name == "Tmux" and not {"host", "agents"} <= {keyword.arg for keyword in node.keywords}:
                calls[name].add(f"{path.name}:{node.lineno}")
    # Every transport of the service knows whose agent it types into.
    assert calls == {"new-session": {"tmux_transport.py"}, "put_report": {"ledger.py"}, "Tmux": set()}


def test_the_service_starts_and_wires_the_guard() -> None:
    source = (SERVICE / "main.py").read_text()
    for part in ("store.agents.guard = CodexGuard(", "event_push.codex_guard = codex_guard", "ingest.codex_guard = codex_guard",
                 "codex_guard.run_forever()", "codex_guard.wire_handlers()"):
        assert source.count(part) == 1
    assert source.index("store.start") < source.index("await store.lifecycle_authority_activate()")
    # What was not written before the start is read on once the desk is known, and before anything takes up work.
    assert (source.index("await store.lifecycle_authority_activate()") < source.index("await routing_integrity.catch_up()")
            < source.index("await server.host_transfer.start()") < source.index("await lifecycle.start()"))
    assert "claude=routing_integrity)" in source
