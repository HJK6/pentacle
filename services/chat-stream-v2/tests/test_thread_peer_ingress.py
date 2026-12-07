"""Exercise the Server verbs, Comms, SQLite custody and the real filing tick.

The portable fixture replaces only pane I/O. The pre-placement daemon
delivers both inputs but leaves their ledger subjects absent. Installed
provider delivery has its own release check.
"""
from datetime import datetime, timedelta, timezone
import json

import pytest

import store_lifecycle_authority
import thread_tags as tags
from test_assistant_composite_addressing import SEAT_A, SENDER, _run
from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR, seed_brief
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def setup_filing(h, *, enabled=True):
    h.store.lifecycle_front_desk = store_lifecycle_authority.front_desk_spec(h.composite)
    ledger = h.server.thread_ledger
    await ledger.initialize()
    await h.store.submit(seed_brief)
    def assign(conn):
        with conn:
            conn.execute("UPDATE sessions SET assigned_spec_id=? WHERE host || ':' || session_name=?",
                         (MEMBER, SENDER))
    await h.store.submit(assign)
    filing = ThreadLedgerFiling(ledger)
    if enabled:
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        await filing.tick()
    return ledger, filing


def test_real_peer_verbs_file_actual_lane_once(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        received = await h.tell(tell_id="same-key", text="GATE Check the assigned lane")
        sent = await h.send(request_id="same-key")
        assert received["submission_confirmed"]
        assert sent["submission_confirmed"] and sent["to_stream_id"] == SEAT_A
        assert h.inputs_at(SEAT_A) == 2

        def source_witness(conn):
            tells = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id='same-key'").fetchall()
            sends = conn.execute("""SELECT DISTINCT request_id FROM v2_send_receipts
                WHERE to_stream_id=? AND state='landed' AND delivery='landed'
                AND submission_confirmed=1""", (SEAT_A,)).fetchall()
            assert len(tells) == 1
            delivery = json.loads(tells[0][0])["delivery"]
            assert delivery["sender_verified"] is True and delivery["to_stream_id"] == SEAT_A
            assert [row[0] for row in sends] == ["same-key"]
        await h.store.submit(source_witness)
        await filing.tick()
        await h.tell(tell_id="same-key", text="GATE Check the assigned lane")
        await h.send(request_id="same-key")
        await filing.tick()

        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        entries = {row["subject_id"]: row for row in result["entries"]}
        assert set(entries) == {"tell:same-key", "send:same-key"}
        assert len(result["entries"]) == 2
        assert h.inputs_at(SEAT_A) == 2
        assert entries["tell:same-key"]["detail"] == "gate"
        assert entries["send:same-key"]["detail"] == "none"
        for key, entry in entries.items():
            assert entry["entry_kind"] == "tell"
            assert entry["author"] == SENDER
            assert entry["pointer"]["placement"] == {
                "work_item": MEMBER, "goal": GOAL, "lane": LANE,
                "basis": "observed_at_first_filing", "unknown": None,
            }
            episodes = await ledger.request("tags", {"subject": "tell:" + key, "stream": SEAT_A}, OPERATOR)
            assert {(row["target_kind"], row["target_id"], row["origin"]) for row in episodes["episodes"]} == {
                ("goal", GOAL, "default"), ("lane", LANE, "default"),
            }
    _run(tmp_path, body, front_desk=True)


def test_prepared_tell_is_rechecked_after_filing_restart(tmp_path, monkeypatch):
    import asyncio

    async def body(h):
        ledger, filing = await setup_filing(h)
        finalizing = asyncio.Event()
        release = asyncio.Event()
        promote = h.store.promote_tell_delivery

        async def pause_finalizing(*args, **kwargs):
            if kwargs.get("prepared_result") is not None:
                finalizing.set()
                await release.wait()
            return await promote(*args, **kwargs)

        monkeypatch.setattr(h.store, "promote_tell_delivery", pause_finalizing)
        task = asyncio.create_task(h.tell(tell_id="late-proof"))
        try:
            await asyncio.wait_for(finalizing.wait(), timeout=3)
            prepared = await h.store.get_tell_delivery("late-proof")
            assert prepared["delivery"]["delivery_status"] == "proof_unavailable"
            await filing.tick()
            assert not (await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR))["entries"]
            pending = await h.store.submit(lambda conn: conn.execute(
                "SELECT subject_id FROM v2_thread_filing_state WHERE source='peer_tell_pending'").fetchall())
            assert [row[0] for row in pending] == ["late-proof"]
        finally:
            release.set()
            assert (await task)["submission_confirmed"]
        confirmed = await h.store.get_tell_delivery("late-proof")
        assert confirmed["ledger_row_id"] == prepared["ledger_row_id"]
        filing = ThreadLedgerFiling(ledger)
        await filing.tick()
        await h.tell(tell_id="late-proof")
        await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        assert [row["subject_id"] for row in result["entries"]] == ["tell:late-proof"]
        assert result["entries"][0]["pointer"]["tell_rowid"] == prepared["ledger_row_id"]
        assert h.inputs_at(SEAT_A) == 1
    _run(tmp_path, body, front_desk=True)


def test_first_landing_and_desk_binding_survive_replay_and_rebind(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await h.tell(tell_id="direct", to_stream_id=SEAT_A)
        first = await h.send(request_id="direct", to_stream_id=SEAT_A, inbox=None,
                             optimistic_id="same-optimistic")
        replay = await h.send(request_id="rotated", to_stream_id=SEAT_A, inbox=None,
                              optimistic_id="same-optimistic")
        assert first["submission_confirmed"] and replay["coalesced"]
        await h.move_to_b()
        await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        entries = {row["subject_id"]: row for row in result["entries"]}
        assert set(entries) == {"tell:direct", "send:direct"}
        assert all(row["pointer"]["recipient_generation"] == h.gen[SEAT_A] for row in entries.values())
        assert all(row["pointer"]["placement"]["lane"] == LANE for row in entries.values())
        assert h.inputs_at(SEAT_A) == 2
    _run(tmp_path, body, front_desk=True)


def test_audit_witness_and_first_stamp_survive_tags_and_source_loss(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h)
        before = tags.timestamp(datetime.now(timezone.utc).replace(microsecond=0))
        await h.tell(tell_id="placed", text="START Assigned work")
        await ledger.request("tag.add", {"subject": "tell:tell:placed", "tag": "lane:wl-manual"}, OPERATOR)
        await filing.tick()
        async def timeline():
            result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
            return {row["subject_id"]: row for row in result["entries"]}
        original = (await timeline())["tell:placed"]
        assert original["pointer"]["placement"]["lane"] == LANE
        async def live_tags(subject):
            result = await ledger.request("tags", {"subject": subject, "stream": SEAT_A}, OPERATOR)
            return {tags.tag_text((row["target_kind"], row["target_id"])) for row in result["episodes"]
                    if row["retired_at"] is None}
        assert await live_tags("tell:tell:placed") == {"lane:wl-manual"}
        async def audit():
            return (await ledger.request("audit", {"since": before}, OPERATOR))["peer_ingress"]

        def remove_membership(conn):
            with conn:
                index = json.loads(conn.execute("SELECT state_json FROM v2_work_index_state").fetchone()[0])
                index["goal_observations"][GOAL]["facts"].pop("lane_id")
                conn.execute("UPDATE v2_work_index_state SET state_json=?", (json.dumps(index),))
        await h.store.submit(remove_membership)
        await h.send(request_id="goal-only")
        await filing.tick()
        assert await live_tags("tell:send:goal-only") == {f"goal:{GOAL}"}
        await ledger.request("tag.add", {"subject": "tell:send:goal-only", "tag": f"lane:{LANE}"}, OPERATOR)
        await h.tell(tell_id="remaining")
        summary = await audit()
        assert (summary["total"], summary["placed"], summary["unfiled"], summary["by_reason"]) == (
            3, 1, 1, {"no_member_lane": 1})
        assert summary["examples"]["no_member_lane"] == [["tell", SEAT_A, "send:goal-only"]]

        await ledger.request("rebuild", {}, OPERATOR)
        rebuilt = (await timeline())["tell:placed"]
        assert rebuilt["pointer"] == original["pointer"]
        assert rebuilt["detail"] == "start"
        def expire_source(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='placed'")
        await h.store.submit(expire_source)
        await ledger.request("rebuild", {}, OPERATOR)
        rebuilt = (await timeline())["tell:placed"]
        assert rebuilt["source_missing"] and rebuilt["pointer"] == original["pointer"]
        assert await audit() == summary
        future = tags.timestamp(datetime.now(timezone.utc) + timedelta(days=1))
        assert (await ledger.request("audit", {"since": future}, OPERATOR))["peer_ingress"]["total"] == 0
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("reason,work,goal", [
    ("recipient_unverified", MEMBER, GOAL),
    ("sender_unauthenticated", None, None),
    ("sender_not_found", None, None),
    ("no_assignment", None, None),
    ("membership_unavailable", MEMBER, GOAL),
    ("work_item_not_observed", MEMBER, None),
    ("no_member_lane", MEMBER, GOAL),
    ("several_lanes", MEMBER, GOAL),
])
def test_unknown_placement_retains_known_targets(tmp_path, reason, work, goal):
    async def body(h):
        ledger, filing = await setup_filing(h)
        await h.tell(tell_id="input")

        def change_evidence(conn):
            with conn:
                if reason in {"recipient_unverified", "sender_unauthenticated"}:
                    path = ("$.delivery.front_desk_binding.generation" if reason == "recipient_unverified"
                            else "$.delivery.sender_generation")
                    conn.execute("UPDATE v2_tell_deliveries SET reply=json_remove(reply,?)", (path,))
                elif reason == "sender_not_found":
                    conn.execute("""UPDATE v2_session_generations SET generation='replacement'
                        WHERE host || ':' || session_name=?""", (SENDER,))
                elif reason == "no_assignment":
                    conn.execute("UPDATE sessions SET assigned_spec_id=NULL WHERE host || ':' || session_name=?",
                                 (SENDER,))
                elif reason == "work_item_not_observed":
                    conn.execute("DELETE FROM v2_work_item_observations WHERE spec_id=?", (MEMBER,))
                else:
                    index = json.loads(conn.execute("SELECT state_json FROM v2_work_index_state").fetchone()[0])
                    if reason == "membership_unavailable":
                        index["available"] = False
                    else:
                        index["goal_observations"][GOAL]["facts"].pop("lane_id")
                    conn.execute("UPDATE v2_work_index_state SET state_json=?", (json.dumps(index),))
                    if reason == "several_lanes":
                        conn.execute("UPDATE v2_assistant_composite_lanes SET members_json=?", (json.dumps([MEMBER]),))
                        conn.execute("""INSERT INTO v2_assistant_composite_lanes
                            (lane_id,stream_id,phase,title,work_state,created_at,updated_at,members_json)
                            SELECT 'wl-other',stream_id,phase,'Second lane',work_state,created_at,updated_at,members_json
                            FROM v2_assistant_composite_lanes WHERE lane_id=?""", (LANE,))
        await h.store.submit(change_evidence)
        await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        assert [row["pointer"]["placement"] for row in result["entries"]] == [{
            "basis": "observed_at_first_filing", "work_item": work, "goal": goal, "lane": None, "unknown": reason,
        }]
        tags_result = await ledger.request("tags", {"subject": "tell:tell:input", "stream": SEAT_A}, OPERATOR)
        assert [(row["target_kind"], row["target_id"]) for row in tags_result["episodes"]] == (
            [("goal", goal)] if goal else [("none", "")])
    _run(tmp_path, body, front_desk=True)


def test_filing_off_and_failed_page_leave_transport_outcomes_intact(tmp_path, monkeypatch):
    import thread_peer_ingress as peer

    async def body(h):
        ledger, filing = await setup_filing(h)
        await ledger.request("setting.set", {"name": tags.FILING, "value": "off"}, OPERATOR)
        for suffix in ("off", "error", "on"):
            assert (await h.tell(tell_id=f"tell-{suffix}"))["submission_confirmed"]
            assert (await h.send(request_id=f"send-{suffix}", text=f"Request while filing is {suffix}"))[
                "submission_confirmed"]
            if suffix == "off":
                assert not await filing.tick()
                await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
            elif suffix == "error":
                def fail(*_args, **_kwargs):
                    raise RuntimeError("fixture write failure")
                with monkeypatch.context() as patch:
                    patch.setattr(peer, "file_messages", fail)
                    await filing.tick()
                result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
                assert result["entries"] == []
            else:
                await filing.tick()
        result = await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR)
        assert len(result["entries"]) == h.inputs_at(SEAT_A) == 6
        assert (await ledger.request("audit", {}, OPERATOR))["peer_ingress"]["unfiled"] == 0
    _run(tmp_path, body, front_desk=True)


def test_activation_fences_history_and_excludes_non_peer_delivery(tmp_path):
    async def body(h):
        ledger, filing = await setup_filing(h, enabled=False)
        def schema(conn):
            return [tuple(row) for row in conn.execute("SELECT name,sql FROM sqlite_schema ORDER BY name")]
        before_schema = await h.store.submit(schema)
        assert (await h.tell(tell_id="history", text="GATE Before activation"))["submission_confirmed"]
        assert (await h.send(request_id="history", text="GATE Before activation"))["submission_confirmed"]
        await ledger.request("setting.set", {"name": tags.FILING, "value": "on"}, OPERATOR)
        await filing.tick()
        held = await h.tell(tell_id="held", text="Routine report")
        assert held["delivery_status"] == "persisted"
        assert (await h.send(request_id="held", text="Routine send"))["delivery"] == "persisted"
        service = await h.tell(tell_id="service", text="GATE Service input",
                               from_stream_id="daemon:worker", _auth_context={"service_authenticated": True})
        assert service["submission_confirmed"]
        wrapped = await h.comms.tell({
            "to_stream_id": SEAT_A, "tell_id": "wrapper", "from_stream_id": SENDER,
            "text": "GATE Typed notice", "_auth_context": h.peer(), "_outbound_notice_kind": "report",
            "_assistant_operator_authenticated": True,
        })
        assert wrapped["submission_confirmed"]
        self_auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        assert (await h.tell(tell_id="self", text="GATE Desk self-input", from_stream_id=SEAT_A,
                             _auth_context=self_auth))["submission_confirmed"]
        assert (await h.send(request_id="self", text="GATE Desk self-input", from_stream_id=SEAT_A,
                             to_stream_id=SEAT_A, inbox=None, _auth_context=self_auth))["submission_confirmed"]
        assert (await h.tell(tell_id="real", text="GATE After activation"))["submission_confirmed"]
        assert (await h.send(request_id="real", text="GATE After activation"))["submission_confirmed"]
        await filing.tick()
        entries = (await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR))["entries"]
        assert {row["subject_id"] for row in entries} == {"tell:real", "send:real"}
        summary = (await ledger.request("audit", {}, OPERATOR))["peer_ingress"]
        assert (summary["total"], summary["placed"], summary["unfiled"]) == (2, 2, 0)
        assert before_schema == await h.store.submit(schema)
    _run(tmp_path, body, digest=True, front_desk=True)


def test_genuine_peer_tell_files_without_its_held_context(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(h):
        ledger, filing = await setup_filing(h)
        monkeypatch.setattr(h.comms, "_ingest_reads", lambda target: target == SEAT_A)

        async def paste(name, text, *, on_enter=None):
            assert name == SEAT_A.split(":", 1)[1]
            if on_enter:
                on_enter(time.monotonic())
            await h.store.append_session_event(SEAT_A, {
                "kind": "USER", "provider": "claude", "text": text, "timestamp": tags.timestamp(),
                "raw": {"jsonl_record_uuid": "peer-held-context"},
            }, identity="peer-held-context", limit=100)

        monkeypatch.setattr(h.tmux, "paste", paste)
        held = await h.tell(tell_id="held-for-peer", text="Quiet context")
        assert held["delivery_status"] == "persisted"
        await h.composite.front_desk_digest.tick()
        received = await h.tell(tell_id="trigger-with-context", text="GATE Keep the trigger")
        assert received["submission_confirmed"]

        def delivery(conn):
            row = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?",
                               ("trigger-with-context",)).fetchone()
            return json.loads(row[0])["delivery"]

        receipt = await h.store.read_feature(delivery)
        assert receipt["front_desk_attachment"]["batch_ids"]
        assert "Quiet context" in receipt["text"]
        await filing.tick()
        [entry] = (await ledger.request("timeline", {"stream": SEAT_A}, OPERATOR))["entries"]
        assert entry["subject_id"] == "tell:trigger-with-context"
        assert entry["opening_words"] == "GATE Keep the trigger"
        assert entry["detail"] == "gate"

    _run(tmp_path, body, digest=True, front_desk=True)
