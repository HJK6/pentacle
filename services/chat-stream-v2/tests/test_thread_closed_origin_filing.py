"""Filing and custody for a closed original Chat with a desk-assigned lead."""

import pytest

import test_send_semantics
import thread_chat
import thread_direct
import thread_registry
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import ALIAS, SEAT_A, SEAT_B, SENDER, _run
from test_thread_direct import close_lead, direct, install_fake_launcher, start_args
from test_thread_lane_filing import request, snapshot
from test_thread_lead_resume import resume
from test_thread_overlap import restart
from test_thread_plus_manual import Pane, assert_closed, die, seat, show
from test_thread_record import rpc
from test_thread_registry import OPERATOR, command
from test_thread_spawn import (SPAWN, SpawnCtl, _native_machine, choice, clients, enable,
                               install_transcript, native_event, operator, prepare)
from v2_runtime import iso_now

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")

LANE = "wl-closed"
REFUSED_SOURCE = "thread_public_append_unauthorized"
REFUSED_CUSTODY = "thread_ledger_unauthorized"
# The original Chat is closed with evidence and the last assignment is the current desk's.
GRANTED = ["hidden", "hidden-unresumed", "visible", "last-desk"]
REFUSED = {"no-evidence": REFUSED_SOURCE, "retired-lead": REFUSED_CUSTODY,
           "stale-desk": REFUSED_SOURCE, "operator-last": REFUSED_SOURCE}
HOME = dict(kind="lane", id=LANE)
PROGRESS = [dict(kind="progress", result="Decision filed.", next="Nothing further.", owner="Thread lead")]


def unrelated(source):
    """Status writes other than filing a point and progress. An ordinary lead may save each one."""
    return {"objective": dict(kind="objective", text="A different objective.", source=source),
            "decision": dict(kind="decision", choice="Another decision.", source=source),
            "placed-decision": dict(kind="decision", choice="A decision with a home.", source=source, home=HOME),
            "check": dict(kind="check", check_id="links", text="Links both ways.", state="open", source=source),
            "idea": dict(kind="idea", text="Show them on cards.", source=source),
            "mark": dict(kind="mark", classification="decision", source=source)}


def lane(conn, stream):
    with conn:
        conn.execute("""INSERT INTO v2_assistant_composite_lanes
            (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
            VALUES (?,?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""", (LANE, stream))


def written(conn, tid):
    """Every filing statement and status batch of the thread, with its writer."""
    return ([tuple(r) for r in conn.execute("""SELECT point,home_kind,home_id,writer,generation
                FROM v2_thread_point_statements WHERE thread_id=? ORDER BY position""", (tid,))],
            [tuple(r) for r in conn.execute("""SELECT retry_key,writer,generation
                FROM v2_thread_status_batches WHERE thread_id=? ORDER BY rowid""", (tid,))])


def transfer(conn, tid):
    """The send-right transfer record and the Chat registration. Filing must leave both alone."""
    registration = [tuple(row) for row in conn.execute("""SELECT thread_id,spawn_key,stream_id,generation
        FROM v2_thread_chats WHERE thread_id=?""", (tid,))]
    changes = [tuple(row) for row in conn.execute("""SELECT subject_stream,position,happened_at
        FROM v2_thread_filing_state WHERE source='plus_change' AND subject_id=?""", (tid,))]
    return registration, changes


@pytest.mark.parametrize("case", [*GRANTED, *REFUSED])
def test_closed_origin_filing(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "closed.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        pane, machine = Pane(), _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane, machine=machine))
        await h.store.submit(lambda conn: lane(conn, ledger.composite_stream))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            # Points come only from messages admitted after counting started.
            await filing.tick()
            await h.ledger.request("setting.set", {"name": "thread.status.enforcement.enabled", "value": "on"}, OPERATOR)
            opened = await client.rpc(SPAWN, request_id="closed-" + case, **choice())
            tid, original = opened["thread_id"], opened["chat"]
            sid = original["stream_id"]
            install_transcript(h, monkeypatch)
            sent = await client.rpc("send", to_stream_id=sid, request_id="first",
                                    optimistic_id="first", text="Review this proposal.")
            assert sent["submission_confirmed"]
            await native_event(h, sid, "Reviewed.", "assistant", "response")
            await filing.tick()

            # The original lead leaves one open point and the objective, both from its own message.
            h.gen[sid] = original["generation"]
            source = dict(subject_kind="direct_message", subject_stream=sid, subject_id="first")
            saved = await rpc(h, "thread.update", seat(h, sid), thread_id=tid, key="origin", changes=[
                dict(kind="objective", text="Review this proposal.", source=source),
                dict(kind="decision", choice="Adopt the proposal.", source=source)])
            assert saved["changed"] == 2
            known, = (await rpc(h, "thread.status", seat(h, sid), thread_id=tid))["open_points"]
            assert known["kind"] == "decision" and known["source"]["subject_stream"] == sid

            if case != "hidden-unresumed":
                # A verified native resume leaves a thread-resume assignment before the desk's.
                await die(h, pane, original)
                native = (await h.store.fetch_session(*sid.split(":")))["claude_session_id"]
                ledger, filing = await restart(h, ledger)
                h.composite.thread_ledger = ledger
                h.server.handlers.update(ledger.wire_handlers())
                await resume(client, machine, sid, native)
                h.gen[sid] = (await h.store.fetch_session(*sid.split(":")))["session_generation"]
                assert h.gen[sid] != original["generation"]
                for _ in range(3):
                    await filing.tick()
                assert await h.store.read_feature(lambda c: c.execute("""SELECT count(*) FROM v2_thread_events
                    WHERE thread_id=? AND operation='lead_set' AND actor='thread-resume'""", (tid,)).fetchone()[0]) == 1
            chat = dict(stream_id=sid, generation=h.gen[sid])

            # An ordinary manager close. Only terminated history of this generation is close evidence.
            evidence = {} if case == "no-evidence" else {"death_evidence": "terminated"}
            await h.store.mark_closed(*sid.split(":"), closed_at=iso_now(), pane_status="pane_dead",
                                      expected_generation=chat["generation"], close_kind="manager_close", **evidence)
            await h.sessions.refresh()
            closed = await h.store.fetch_session(*sid.split(":"))
            assert closed["status"] == "closed"
            assert await h.store.read_feature(lambda c: thread_chat.closed_source(c, tid)) is (case != "no-evidence")

            desk, lead = seat(h, SEAT_A), seat(h, SEAT_B)
            if case != "visible":
                await h.store.update_session(*SEAT_B.split(":"), visibility="hidden")
                await h.sessions.refresh()
            if case == "last-desk":
                # An earlier operator assignment neither grants nor disqualifies.
                await command(h, "lead.set", tid, stream=SENDER)
            await command(h, "lead.set", tid, caller=desk, stream=SEAT_B)
            row = await rpc(h, "thread.show", lead, thread_id=tid, include_context=True)
            assert row["lead_qualifies"] and row["lead"] == dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
            chat_before = await h.store.read_feature(lambda c: transfer(c, tid))
            (registered_tid, spawn_key, registered_stream, registered_generation), = chat_before[0]
            assert (registered_tid, registered_stream, registered_generation) == (tid, sid, chat["generation"])
            assert spawn_key.startswith("thread-chat-")
            if case == "visible":
                assignment = await h.store.read_feature(lambda c: c.execute("""SELECT e.sequence
                    FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
                    WHERE e.thread_id=? AND e.operation='lead_set' AND e.actor=? AND e.actor_generation=?
                      AND l.lead_stream_id=? AND l.lead_generation=? ORDER BY e.sequence DESC LIMIT 1""",
                    (tid, SEAT_A, h.gen[SEAT_A], SEAT_B, h.gen[SEAT_B])).fetchone()[0])
                assert chat_before[1] == [(sid, assignment, closed["closed_at"])]
            else:
                assert chat_before[1] == []
            actor = lead
            if case == "retired-lead":
                await close_lead(h, dict(stream_id=SEAT_B, generation=h.gen[SEAT_B]))
            elif case == "stale-desk":
                await h.store.recover_assistant_binding(name=ALIAS, target_stream_id=SENDER,
                                                        target_generation=h.gen[SENDER])
                await h.composite.load_binding()
            elif case == "operator-last":
                # The desk's earlier grant does not cover a later assignment by anyone else.
                await command(h, "lead.set", tid, stream=SENDER)
                actor = seat(h, SENDER)

            file_point = [dict(kind="filing", point=known["point"], home=HOME)]
            origin = [("origin", sid, original["generation"])]
            quiet = h.inputs_at(sid), h.inputs_at(SEAT_B)

            async def home_lane_refused():
                with pytest.raises(VerbError, match=REFUSED_SOURCE):
                    await rpc(h, "thread.file", lead, **request(tid, LANE, row["filing"]["sequence"]))
                shown = await rpc(h, "thread.show", lead, thread_id=tid, include_context=True)
                assert shown["filing"] == row["filing"]

            if case in REFUSED:
                for key, changes in (("file", file_point), ("progress", PROGRESS)):
                    with pytest.raises(VerbError, match=REFUSED[case]):
                        await rpc(h, "thread.update", actor, thread_id=tid, key=key, changes=changes)
                if case == "operator-last":
                    with pytest.raises(VerbError, match=REFUSED_CUSTODY):
                        await rpc(h, "thread.update", lead, thread_id=tid, key="former", changes=file_point)
                assert await h.store.read_feature(lambda c: written(c, tid)) == ([], origin)
                assert quiet == (h.inputs_at(sid), h.inputs_at(SEAT_B))
                return

            # The successor reads the original's open point unchanged.
            assert (await rpc(h, "thread.status", lead, thread_id=tid))["open_points"] == [known]
            if case != "visible":
                await home_lane_refused()
                for name, extra in unrelated(source).items():
                    for key, changes in ((name, [extra]), ("mixed-" + name, [*file_point, *PROGRESS, extra])):
                        with pytest.raises(VerbError, match=f"{REFUSED_SOURCE}|{REFUSED_CUSTODY}"):
                            await rpc(h, "thread.update", lead, thread_id=tid, key=key, changes=changes)
            assert await h.store.read_feature(lambda c: written(c, tid)) == ([], origin)

            # Keep the point filing reachable on frozen Train C after the progress-only refusal.
            progress_only = None
            progress_refused = None
            if case == "hidden":
                try:
                    progress_only = await rpc(h, "thread.update", lead, thread_id=tid, key="progress", changes=PROGRESS)
                except VerbError as exc:
                    if exc.code != REFUSED_SOURCE:
                        raise
                    progress_refused = exc.code
                    assert await h.store.read_feature(lambda c: written(c, tid)) == ([], origin)
                else:
                    status = await rpc(h, "thread.status", lead, thread_id=tid)
                    assert status["open_points"] == [known]
                    assert status["current"]["progress"]["result"] == PROGRESS[0]["result"]
                    assert status["current"]["progress"]["source"] is None
                    assert await h.store.read_feature(lambda c: written(c, tid)) == (
                        [], [*origin, ("progress", SEAT_B, h.gen[SEAT_B])])

            shown_before = await rpc(h, "thread.show", lead, thread_id=tid, include_context=True)
            # Use the operator reply to check append routing around the lead's filing.
            operator_before = await show(client, tid)
            if case != "visible":
                assert operator_before["append_protocol"] == "composite_v1"
            filed = await rpc(h, "thread.update", lead, thread_id=tid, key="file", changes=file_point)
            operator_after = await show(client, tid)
            assert filed["changed"] == 0
            assert filed["points"] == [dict(change=0, id=known["id"], point=known["point"])]
            if case == "visible":
                for reply in (operator_before, operator_after):
                    assert reply["append_protocol"] == "composite_v2"
                    assert "append_target" in reply and reply["append_target"] is None
                    assert reply.get("chat") is None
                    assert reply.get("chat_resume") is None
                    assert reply["lead"] == row["lead"]
            else:
                assert operator_before["append_protocol"] == operator_after["append_protocol"] == "composite_v1"
                for key in ("append_target", "chat_resume"):
                    assert (key in operator_before, operator_before.get(key)) == (
                        key in operator_after, operator_after.get(key))
            if case == "hidden":
                assert progress_refused is None and progress_only is not None, (
                    f"Progress-only save failed before filing: {progress_refused}")
                moved = progress_only
                batch_keys = ["progress", "file"]
            else:
                moved = await rpc(h, "thread.update", lead, thread_id=tid, key="progress", changes=PROGRESS)
                batch_keys = ["file", "progress"]
            assert moved["changed"] == 1
            after = await rpc(h, "thread.status", lead, thread_id=tid)
            assert after["open_points"] == []
            assert after["current"]["objective"]["source"] == known["source"]
            assert after["current"]["progress"]["result"] == "Decision filed."
            assert after["current"]["progress"]["source"] is None
            point, = (await command(h, "points", caller=lead, source=source))["points"]
            assert (point["point"], point["source"], point["home"], point["filed_by"]) == (
                known["point"], known["source"], HOME, SEAT_B)
            assert await h.store.read_feature(lambda c: written(c, tid)) == (
                [(known["point"], "lane", LANE, SEAT_B, h.gen[SEAT_B])],
                [*origin, *((key, SEAT_B, h.gen[SEAT_B]) for key in batch_keys)])

            if case != "visible":
                await home_lane_refused()
            shown = await rpc(h, "thread.show", lead, thread_id=tid, include_context=True)
            assert shown["filing"] == row["filing"]
            with pytest.raises(VerbError, match=REFUSED_CUSTODY):
                await rpc(h, "thread.finish", lead, thread_id=tid)
            with pytest.raises(VerbError, match=REFUSED_CUSTODY):
                await rpc(h, "thread.update", desk, thread_id=tid, key="desk", changes=PROGRESS)
            if case == "visible":
                assert shown_before["lead"] == shown["lead"] == row["lead"]
            else:
                await assert_closed(client, tid)
            assert await h.store.read_feature(lambda c: transfer(c, tid)) == chat_before
            assert await h.store.read_feature(lambda c: thread_chat.closed_source(c, tid))
            # Nothing was typed into the original Chat or the lead while filing.
            assert quiet == (h.inputs_at(sid), h.inputs_at(SEAT_B))

    _run(tmp_path, journey, front_desk=True)


def test_private_thread_stays_closed_to_a_desk_assigned_lead(tmp_path, monkeypatch):
    async def journey(h):
        ledger, _ = await prepare(h)
        launches = []
        install_fake_launcher(h, monkeypatch, launches)
        # Use the retired direct-start fixture only to create a legacy private thread.
        with monkeypatch.context() as seed:
            seed.setattr(thread_registry, "evolution_writes", lambda: True)
            started = await direct(h, "start", start_args(input="Check the private draft."))
        assert thread_registry.evolution_writes() is False

        tid, old = started["thread_id"], started["lead"]
        assert started["pending"] and len(launches) == 1
        assert (await direct(h, "show", {"thread_id": tid}))["lead"] == old
        await enable(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        await h.store.submit(lambda conn: lane(conn, ledger.composite_stream))
        await h.store.mark_closed(*old["stream_id"].split(":"), closed_at=iso_now(), pane_status="pane_dead",
                                  expected_generation=old["generation"], close_kind="manager_close",
                                  death_evidence="terminated")
        await h.sessions.refresh()
        closed = await h.store.fetch_session(*old["stream_id"].split(":"))
        assert (closed["status"], closed["session_generation"]) == ("closed", old["generation"])

        def custody(conn):
            binding = conn.execute("""SELECT l.lead_stream_id,l.lead_generation
                FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
                WHERE e.thread_id=? AND e.operation='lead_set' ORDER BY e.sequence DESC LIMIT 1""",
                (tid,)).fetchone()
            return thread_direct.audience(conn, tid), thread_direct.membership(conn, old["stream_id"]), tuple(binding)

        desk, lead = seat(h, SEAT_A), seat(h, SEAT_B)
        private = ("operator:fixture", tid, (old["stream_id"], old["generation"]))
        assert await h.store.read_feature(custody) == private
        before = await h.store.submit(lambda c: (snapshot(c, tid), written(c, tid)))
        assert before[1] == ([], [])
        with pytest.raises(VerbError) as assignment:
            await rpc(h, "thread.lead.set", desk, thread_id=tid, stream=SEAT_B)
        assert assignment.value.code == "thread_direct_unauthorized"

        for action, args in (("thread.update", dict(thread_id=tid, key="progress", changes=PROGRESS)),
                             ("thread.file", request(tid, LANE, 0))):
            with pytest.raises(VerbError) as refused:
                await rpc(h, action, lead, **args)
            assert refused.value.code == REFUSED_CUSTODY
        assert await h.store.read_feature(custody) == private
        assert await h.store.submit(lambda c: (snapshot(c, tid), written(c, tid))) == before

    _run(tmp_path, journey, front_desk=True)
