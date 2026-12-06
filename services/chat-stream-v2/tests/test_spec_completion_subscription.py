"""Exercise completion observations, ledger filing, and real notice delivery together."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from outbound_notices import OutboundNoticeQueue
from store import Store
from store_lifecycle_authority import front_desk_spec
from test_front_desk_digest import HOST, _context_harness, _desk, _iso
from test_thread_brief import OPERATOR
from test_thread_filing import insert_lane_event
from test_work_observation_apply_bounds import fresh, scan
from thread_filing import ThreadLedgerFiling
from thread_ledger import ThreadLedger

LANE = "wl-subscription-fixture"
OTHER_LANE = "wl-other-fixture"
ITEM = "spec_demo__subscription"
OTHER_ITEM = "spec_demo__ordinary"


@pytest.mark.parametrize("mode,timing,enabled,deadline,owner,expected", [
    ("off", "immediate", "1", "3600", "lead", "immediate"),
    ("on", "next_wake", "1", "3600", "lead", "next_wake"),
    ("off", "next_wake", "1", "3600", "lead", None),
    ("observe", "next_wake", "1", "3600", "lead", None),
    ("on", "next_wake", "0", "3600", "lead", None),
    ("on", "next_wake", "1", "1800", "lead", None),
    ("off", "immediate", "1", "3600", "desk", None),
])
def test_completion_subscription_admits_one_match_and_preserves_default_inputs(
        tmp_path, monkeypatch, mode, timing, enabled, deadline, owner, expected):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", mode)
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_ENABLED", enabled)
    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_S", deadline)

    async def run():
        store = Store(str(tmp_path / "store.db"))
        store.start()
        try:
            fixture = await _context_harness(store, parent=False)
            await fixture.open("lane-lead", role="lead", visibility="hidden", user_event_count=0)
            await fixture.observe()
            target = f"{HOST}:child"
            lead = target if owner == "desk" else f"{HOST}:lane-lead"
            desk = _desk(store, target, fixture.sessions.get(target)["session_generation"])
            await desk.load_binding()
            await desk.ensure_projection()
            store.lifecycle_front_desk = front_desk_spec(desk)
            fixture.comms.assistant_ingress_policy = desk.suppress_routine_backend_ingress
            fixture.comms.front_desk_digest = desk.front_desk_digest
            fixture.comms.ingest = SimpleNamespace(
                local_host=HOST, generation_of=lambda row: row["session_generation"], hint=lambda *_: False,
            )
            ledger = ThreadLedger(store, desk)
            await ledger.initialize()
            queue = OutboundNoticeQueue(store, fixture.comms)
            queue.front_desk_digest = desk.front_desk_digest
            queue.thread_filing = ThreadLedgerFiling(ledger)
            submissions = []

            async def paste(name, text, **kwargs):
                assert name == "child"
                submissions.append(text)
                if kwargs.get("on_enter"):
                    kwargs["on_enter"](time.monotonic())
                await store.append_session_event(target, {
                    "stream_id": target, "provider": "claude", "kind": "USER",
                    "text": text, "timestamp": _iso(time.time()),
                    "raw": {"jsonl_record_uuid": f"completion-submission-{len(submissions)}"},
                }, identity=f"completion-submission-{len(submissions)}", limit=100)

            monkeypatch.setattr(fixture.tmux, "paste", paste)
            await ledger.request("setting.set", {"name": "thread.filing.enabled", "value": "on"}, OPERATOR)
            now = time.time()

            def seed_lanes(conn):
                with conn:
                    for lane, item in ((LANE, ITEM), (OTHER_LANE, OTHER_ITEM)):
                        conn.execute("""INSERT INTO v2_assistant_composite_lanes
                            (lane_id,stream_id,phase,title,work_state,members_json,bound_stream_id,
                             bound_generation,created_at,updated_at)
                            VALUES (?,?,'execution',?,'active',?,?,?,?,?)""",
                            (lane, desk.config.stream_id, lane, json.dumps([item]), lead,
                             fixture.sessions.get(lead)["session_generation"], _iso(now), _iso(now)))

            await store.submit(seed_lanes)
            await store.reconcile_work_observations(scan(now, fresh(ITEM), fresh(OTHER_ITEM)),
                                                    settle_s=0, sweep=True)

            def queue_prior_completion(conn):
                with conn:
                    insert_lane_event(conn, "prior-completion", lane=LANE, happened=_iso(now))

            await store.submit(queue_prior_completion)
            peer = {"token_verified": True, "stream_id": f"{HOST}:lane-lead",
                    "session_generation": fixture.sessions.get(f"{HOST}:lane-lead")["session_generation"]}
            # A normal lead may read its own timeline, but cannot change the primary desk preference.
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request("subscription.set", {"lane": LANE, "timing": timing}, peer)
            await ledger.request("subscription.set", {"lane": LANE, "timing": "immediate"}, OPERATOR)
            configured = await ledger.request("subscription.set", {"lane": LANE, "timing": timing}, OPERATOR)
            assert configured["timing"] == timing
            assert configured["effective_timing"] == (timing if owner == "desk" else expected)
            if expected == "immediate":
                store.stop()
                store.start()
            assert (await ledger.request("subscription.get", {}, OPERATOR)) == configured
            completed = [fresh(spec, digest="completed") for spec in (ITEM, OTHER_ITEM)]
            for item in completed:
                item["facts"].update(status="completed", terminal="completed", status_text="Work complete")
            await store.reconcile_work_observations(scan(now + 1, *completed), settle_s=0, sweep=True)

            def add_wrong_kind(conn):
                with conn:
                    update = {"lane_id": LANE, "summary": "Synthetic milestone", "kind": "milestone",
                              "source": {"id": "milestone"}, "update_id": "milestone"}
                    conn.execute("""INSERT INTO v2_assistant_composite_publications
                        (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,
                         publish_kind,event_id,created_at)
                        VALUES ('milestone',?,'fixture',?,'','lane_update',31,?)""",
                        (desk.config.stream_id, json.dumps({"lane_update": update}), _iso(now + 1)))
                    insert_lane_event(conn, "milestone", lane=LANE, operation="update",
                                      update_kind="milestone", publication=31, happened=_iso(now + 1))

            await store.submit(add_wrong_kind)
            for label in ("same lane wrong kind", "other lane same kind"):
                await fixture.comms.tell({"stream_id": target, "tell_id": label, "message": f"GATE {label}"})
            assert submissions == ["GATE same lane wrong kind", "GATE other lane same kind"]
            await queue.drain_once()
            matching = (await ledger.request("timeline", {"lane": LANE}, OPERATOR))["entries"]
            assert {row["entry_kind"] for row in matching} == {"spec_completion", "lane_update"}
            [completion] = [row for row in matching if row["detail"] == ITEM]
            [other] = (await ledger.request("timeline", {"lane": OTHER_LANE}, OPERATOR))["entries"]
            assert other["entry_kind"] == "spec_completion"

            async def decision(identity):
                return await ledger.request("subscription.get", {"event_id": identity}, OPERATOR)

            event_id = completion["subject_id"]
            assert (await decision("prior-completion"))["decision"] == "default"
            assert (await decision(other["subject_id"]))["decision"] == "default"
            admitted = await decision(event_id)
            assert admitted["decision"] == ("subscription" if expected else "default")

            # Removal owns future events only. An admitted held member still rides its next wake.
            assert (await ledger.request("subscription.remove", {}, OPERATOR))["effective_timing"] is None
            assert (await decision(event_id)) == admitted
            if expected == "next_wake":
                assert len(submissions) == 2
                await desk.front_desk_digest.tick()
                notice = await queue.enqueue(kind="wake", dedupe_key="trigger", recipient_stream_id=target,
                                             body="Independent trigger", tell_id="trigger")
                assert await queue.deliver_now(notice["notice_id"])
                assert submissions[2].startswith(notice["body"])
            if expected is None:
                assert len(submissions) == 2
                await fixture.comms.tell({"stream_id": target, "tell_id": "default-match",
                                          "message": "GATE completion on the default route"})
                assert submissions[2:] == ["GATE completion on the default route"]
            else:
                extra = submissions[2:]
                assert len(extra) == 1, "one new primary desk provider input for the matching completion"
                assert event_id in extra[0]
                assert other["subject_id"] not in extra[0] and "Synthetic milestone" not in extra[0]
                await desk.front_desk_digest.tick(now=time.time() + 3601)

            def add_after_removal(conn):
                with conn:
                    insert_lane_event(conn, "after-removal", lane=LANE, happened=_iso(now + 2))

            await store.submit(add_after_removal)
            await ledger.request("rebuild", {}, OPERATOR)
            await queue.drain_once()
            assert len(submissions) == 3
            assert (await decision("after-removal"))["decision"] == "default"
            assert (await decision(event_id)) == admitted
        finally:
            store.stop()

    asyncio.run(run())
