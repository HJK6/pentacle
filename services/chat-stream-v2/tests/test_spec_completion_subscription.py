"""Exercise completion observations, ledger filing, and real notice delivery together."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from claude_jsonl_norm import normalize_claude_jsonl_records
from outbound_notices import OutboundNoticeQueue, ensure_notice_marker
from sessions import VerbError
from store import Store
from store_lifecycle_authority import front_desk_spec
from test_front_desk_digest import HOST, _context_harness, _desk, _iso, service_origin
from test_thread_brief import OPERATOR
from test_thread_filing import insert_lane_event
from test_work_observation_apply_bounds import fresh, scan
from submission_events import EventWatermark
from thread_filing import ThreadLedgerFiling
from thread_ledger import ThreadLedger
from thread_subscription import LEGACY_KEY, NOTICE_KIND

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
                    cutoff = conn.execute("SELECT rowid FROM v2_work_lane_events WHERE event_id='prior-completion'").fetchone()[0]
                    conn.execute("INSERT INTO kv(k,v) VALUES (?,?)", (LEGACY_KEY, json.dumps({
                        "lane_id": LANE, "timing": "immediate", "after_position": cutoff,
                    })))

            await store.submit(queue_prior_completion)
            await ledger.initialize()
            await ledger.request("setting.set", {"name": "thread.filing.enabled", "value": "on"}, OPERATOR)
            peer = {"token_verified": True, "stream_id": f"{HOST}:lane-lead",
                    "session_generation": fixture.sessions.get(f"{HOST}:lane-lead")["session_generation"]}
            # A normal lead may read its own timeline, but cannot change the primary desk preference.
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request("subscription.set", {"lane": LANE, "timing": timing}, peer)
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request("subscription.list", {}, peer)
            [legacy] = (await ledger.request("subscription.list", {}, OPERATOR))["rows"]
            assert (legacy["lane"], legacy["kind"], legacy["timing"]) == (LANE, "spec_completion", "immediate")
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

            def event_ids(conn):
                return dict(conn.execute("SELECT lane_id,event_id FROM v2_work_lane_events "
                    "WHERE operation='item_change' AND json_extract(payload_json,'$.next.status')='completed' "
                    "AND event_id != 'prior-completion'"))

            source_ids = await store.submit(event_ids)
            event_id = source_ids[LANE]
            other_id = source_ids[OTHER_LANE]
            if expected == "immediate":
                await ledger.request("tag.add", {"subject": f"spec_completion:{event_id}",
                    "tag": f"lane:{LANE}"}, OPERATOR)
            default_inputs = [f"GATE {identity}" for identity in ("milestone", other_id)]
            for identity, body in zip(("milestone", other_id), default_inputs, strict=True):
                reply = await fixture.comms.tell({"stream_id": target, "tell_id": f"default:{identity}",
                                                  "message": body})
                assert reply["submission_confirmed"]
                receipt = await store.get_tell_delivery(f"default:{identity}")
                assert receipt["delivery"]["text"] == body
            assert submissions == default_inputs
            await queue.drain_once()
            matching = (await ledger.request("timeline", {"lane": LANE}, OPERATOR))["entries"]
            source_kinds = {row["entry_kind"] for row in matching if row["subject_kind"] != "delivery"}
            assert source_kinds == {"spec_completion", "lane_update"}
            [completion] = [row for row in matching if row["detail"] == ITEM]
            [other] = (await ledger.request("timeline", {"lane": OTHER_LANE}, OPERATOR))["entries"]
            assert other["entry_kind"] == "spec_completion"

            async def decision(identity):
                return await ledger.request("subscription.get", {"event_id": identity}, OPERATOR)

            assert completion["subject_id"] == event_id and other["subject_id"] == other_id
            assert (await decision("prior-completion"))["decision"] == "default"
            assert (await decision(other_id))["decision"] == "default"
            admitted = await decision(event_id)
            assert admitted["decision"] == ("subscription" if expected else "default")
            delivery_rows = [row for row in matching if row["subject_kind"] == "delivery"]
            if expected:
                [delivery] = delivery_rows
                assert delivery["subject_id"] == admitted["notice_id"]
                assert delivery["detail"] == expected
                assert delivery["pointer"]["sources"] == [["spec_completion", "", event_id]]
            else:
                assert delivery_rows == []

            def notices(conn):
                return list(conn.execute("SELECT notice_id, kind, json_extract(metadata,'$.thread_subject[2]') "
                    "FROM v2_outbound_notices WHERE kind IN ('thread_delivery', 'front_desk_held')"))

            original = [tuple(row) for row in await store.submit(notices)]
            assert original == ([(admitted["notice_id"],
                "front_desk_held" if expected == "next_wake" else "thread_delivery", event_id)] if expected else [])

            def replay_lane_events(conn):
                with conn:
                    return conn.execute("UPDATE v2_thread_filing_state SET position=0 WHERE source='lane_events' "
                                        "AND position>0").rowcount

            assert await store.submit(replay_lane_events) == 1
            await queue.drain_once()
            assert (await decision(event_id)) == admitted
            assert [tuple(row) for row in await store.submit(notices)] == original
            assert len(submissions) == (3 if expected == "immediate" else 2)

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
                assert other_id not in extra[0] and "milestone" not in extra[0]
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


async def _immediate_fixture(queue, sessions, store):
    target = f"{HOST}:v2-test"
    generation = sessions.get(target)["session_generation"]
    desk = _desk(store, target, generation)
    store.lifecycle_front_desk = front_desk_spec(desk)
    notice = await queue.enqueue(kind=NOTICE_KIND, dedupe_key="completion-binding",
        recipient_stream_id=target, body="Completion receipt", tell_id="completion-binding",
        metadata={"root_generation": generation, "lane_event_id": "completion-source"})
    return desk, target, generation, notice


async def _replace_primary(desk, target, sessions, store):
    await sessions.open(HOST, "replacement", provider="codex", visibility="visible")
    replacement = f"{HOST}:replacement"
    generation = sessions.get(replacement)["session_generation"]

    def retain_bindings(conn):
        with conn:
            conn.executemany("INSERT INTO v2_assistant_direct_binding "
                "(name,stream_id,generation,revision,updated_at) VALUES (?,?,?,1,?)",
                [(desk.config.name, replacement, generation, _iso(time.time())),
                 ("secondary", target, sessions.get(target)["session_generation"], _iso(time.time()))])

    await store.submit(retain_bindings)
    return replacement, generation


def test_subscription_claim_follows_current_primary(tmp_path):
    from notification_answer_fixture import fixture

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, _, _, sessions, store):
            desk, target, _, notice = await _immediate_fixture(queue, sessions, store)
            replacement, generation = await _replace_primary(desk, target, sessions, store)
            claim = await store.claim_outbound_notice(notice["notice_id"], owner=queue.owner, lease_s=1)
            assert (claim["recipient_stream_id"], json.loads(claim["metadata"])["root_generation"]) == (
                replacement, generation)

    asyncio.run(run())


async def _reopen_primary(sessions, store, generation):
    await store.mark_closed(HOST, "v2-test", closed_at=_iso(time.time()),
                            pane_status="pane_dead", expected_generation=generation)
    await sessions.open(HOST, "v2-test", provider="codex", visibility="visible")


@pytest.mark.parametrize("binding_change", ["replace", "reopen"])
def test_subscription_first_input_intent_requires_current_primary(tmp_path, binding_change):
    from notification_answer_fixture import fixture

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, _, sessions, store):
            desk, target, generation, notice = await _immediate_fixture(queue, sessions, store)
            claim = await store.claim_outbound_notice(notice["notice_id"], owner=queue.owner, lease_s=1)
            assert claim["recipient_stream_id"] == target
            route, body = await comms._route({"stream_id": target, "message": claim["body"]})
            if binding_change == "replace":
                await _replace_primary(desk, target, sessions, store)
            else:
                await _reopen_primary(sessions, store, generation)
            with pytest.raises(VerbError, match="current primary"):
                await comms._prepare_answer_input({"tell_id": claim["tell_id"],
                    "_outbound_notice_kind": NOTICE_KIND, "_outbound_notice_id": claim["notice_id"],
                    "_notification_answer_generation": generation},
                    route, body, EventWatermark(target, 0, "reachable"))
            assert await store.get_tell_delivery(claim["tell_id"]) is None

    asyncio.run(run())


@pytest.mark.parametrize("original_evidence", [True, False])
def test_subscription_original_proof_settles_after_recipient_generation_changes(tmp_path, original_evidence):
    from notification_answer_fixture import fixture

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            _, target, generation, notice = await _immediate_fixture(queue, sessions, store)
            claim = await store.claim_outbound_notice(notice["notice_id"], owner=queue.owner, lease_s=1)
            birth = (await store.fetch_session(HOST, "v2-test"))["created_at"]
            route, body = await comms._route({"stream_id": target, "message": claim["body"]})
            body = ensure_notice_marker(claim["tell_id"], body)
            await comms._prepare_answer_input({"tell_id": claim["tell_id"],
                "_outbound_notice_kind": NOTICE_KIND, "_outbound_notice_id": claim["notice_id"],
                "_notification_answer_generation": generation},
                route, body, EventWatermark(target, 0, "reachable"))
            if original_evidence:
                await provider.user(body)
            await _reopen_primary(sessions, store, generation)
            assert sessions.get(target)["session_generation"] != generation
            assert (await store.fetch_session(HOST, "v2-test"))["created_at"] != birth
            if not original_evidence:
                await provider.user(body)
            assert await store.fail_outbound_notice(notice["notice_id"], owner=queue.owner, error="fixture retry",
                next_attempt_at=time.time(), next_action="read proof", count_attempt=False)
            assert await queue.deliver_now(notice["notice_id"]) is original_evidence
            reply = await store.get_tell_delivery(claim["tell_id"])
            assert reply["reply"]["submission_confirmed"] is original_evidence
            assert reply["reply"]["submission_attempts"] == int(original_evidence)
            assert reply["delivery"]["proof_generation"] == generation
            assert reply["delivery"]["proof_session_created_at"] == birth
            assert provider.pastes == []

    asyncio.run(run())


async def _prepare_subscription_retry(queue, comms, sessions, store):
    _, target, generation, notice = await _immediate_fixture(queue, sessions, store)
    claim = await store.claim_outbound_notice(notice["notice_id"], owner=queue.owner, lease_s=1)
    route, body = await comms._route({"stream_id": target, "message": claim["body"]})
    body = ensure_notice_marker(claim["tell_id"], body)
    await comms._prepare_answer_input({"tell_id": claim["tell_id"],
        "_outbound_notice_kind": NOTICE_KIND, "_outbound_notice_id": claim["notice_id"],
        "_notification_answer_generation": generation},
        route, body, EventWatermark(target, 0, "reachable"))
    assert await store.fail_outbound_notice(notice["notice_id"], owner=queue.owner, error="fixture retry",
        next_attempt_at=time.time(), next_action="read proof", count_attempt=False)
    return target, generation, notice, body


def test_subscription_retry_fences_reopen_during_proof_lookup(tmp_path, monkeypatch):
    from notification_answer_fixture import fixture

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            target, generation, notice, body = await _prepare_subscription_retry(queue, comms, sessions, store)
            lookup = comms.submission_proof.lookup
            promote = store.promote_tell_delivery

            async def replace_once():
                if sessions.get(target)["session_generation"] == generation:
                    await _reopen_primary(sessions, store, generation)
                    await provider.user(body)

            async def lookup_after_reopen(*args, **kwargs):
                await replace_once()
                return await lookup(*args, **kwargs)

            async def promote_after_reopen(*args, **kwargs):
                await replace_once()
                return await promote(*args, **kwargs)

            monkeypatch.setattr(comms.submission_proof, "lookup", lookup_after_reopen)
            monkeypatch.setattr(store, "promote_tell_delivery", promote_after_reopen)
            for _ in range(queue.config.max_attempts + 1):
                assert not await queue.deliver_now(notice["notice_id"])
                reply = await store.get_tell_delivery(notice["tell_id"])
                assert reply["delivery"]["proof_generation"] == generation
                assert not reply["reply"]["submission_confirmed"]
                assert reply["delivery"].get("proof_event_id") is None
                assert await store.list_outbound_notice_ids(kinds={NOTICE_KIND}, force=True) == [notice["notice_id"]]
            assert sessions.get(target)["session_generation"] != generation
            assert provider.pastes == []

    asyncio.run(run())


@pytest.mark.parametrize("proof_case", ["original", "reopened", "sidechain", "nonhuman", "ambiguous"])
def test_subscription_retry_uses_unique_native_claude_proof(tmp_path, proof_case):
    from notification_answer_fixture import fixture

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            await sessions.open(HOST, "v2-test", provider="claude", visibility="visible")
            target, generation, notice, body = await _prepare_subscription_retry(queue, comms, sessions, store)
            record = {"type": "attachment", "sessionId": "fixture-claude", "timestamp": _iso(time.time()),
                      "isSidechain": proof_case == "sidechain", "uuid": "native-one",
                      "attachment": {"type": "queued_command", "prompt": body,
                                     "origin": {"kind": "system" if proof_case == "nonhuman" else "human"}}}
            records = [record]
            if proof_case == "ambiguous":
                records.append({**record, "uuid": "native-two"})
            events = normalize_claude_jsonl_records(records, host=HOST, session_name="v2-test")
            assert len(events) == (0 if proof_case == "nonhuman" else len(records))
            for event in events:
                assert event["kind"] == "USER" and event["raw"]["subtype"] == "queued-command"
                assert await store.append_session_event(target, event, identity=event["raw"]["uuid"], limit=10)
            if proof_case != "original":
                await _reopen_primary(sessions, store, generation)
            expected = proof_case in {"original", "reopened"}
            assert await queue.deliver_now(notice["notice_id"]) is expected
            saved = await store.get_tell_delivery(notice["tell_id"])
            assert saved["reply"]["submission_confirmed"] is expected
            assert saved["delivery"]["proof_generation"] == generation
            if proof_case == "original":
                await service_origin(store, saved["delivery"]["proof_event_id"])
            notice_ids = await store.list_outbound_notice_ids(kinds={NOTICE_KIND}, force=True)
            assert notice_ids == ([] if expected else [notice["notice_id"]])
            assert provider.pastes == []

    asyncio.run(run())


@pytest.mark.parametrize("resolved", [False, True], ids=["legacy", "switched"])
@pytest.mark.parametrize("binding,notice_age,attempt_age,claims,terminal", [
    ("closed", 1, 0, 0, "original_binding_closed"),
    ("open", 40, 0, 9, None),
    ("open", 19, 18, 9, None),
    ("open", 40, 39, 8, None),
    ("open", 40, 39, 9, "retry_bound_exhausted"),
    ("reopened", 1, 0, 0, None),
    ("unknown", 40, 39, 9, "retry_bound_exhausted"),
])
def test_attempted_subscription_settlement_bounds(
        tmp_path, resolved, binding, notice_age, attempt_age, claims, terminal):
    from notification_answer_fixture import fixture
    from outbound_notices import OutboundNoticeConfig
    from thread_subscription import _delivery_id, queue_copy

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            queue.config = OutboundNoticeConfig()
            target = f"{HOST}:v2-test"
            generation = sessions.get(target)["session_generation"]
            desk = _desk(store, target, generation)
            store.lifecycle_front_desk = front_desk_spec(desk)
            await ThreadLedger(store, desk).initialize()
            subject = ("tell", f"{HOST}:lead", "tell:fixture-blocker")
            notice_id = _delivery_id(subject[2], json.dumps(list(subject[:2])))
            entry = SimpleNamespace(subject=subject, kind="tell", detail="blocker", text="Synthetic source")

            def admit(conn):
                with conn:
                    queue_copy(conn, entry, (target, generation), "immediate", lane_id=LANE,
                               position=1, event_id=None, resolved=resolved)

            await store.submit(admit)
            claim = await store.claim_outbound_notice(notice_id, owner=queue.owner, lease_s=30)
            route, body = await comms._route({"stream_id": target, "message": claim["body"]})
            await comms._prepare_answer_input({
                "tell_id": notice_id, "_outbound_notice_kind": NOTICE_KIND,
                "_outbound_notice_id": notice_id, "_notification_answer_generation": generation,
            }, route, body, EventWatermark(target, 0, "reachable"))
            if binding == "reopened":
                await _reopen_primary(sessions, store, generation)
            elif binding == "closed":
                await store.mark_closed(HOST, "v2-test", closed_at=_iso(time.time()),
                                        pane_status="pane_dead", expected_generation=generation)

            def age_attempt(conn):
                now = time.time()
                with conn:
                    # Model a process that stopped after preparation and left its lease expired.
                    conn.execute(
                        "UPDATE v2_outbound_notices SET created_at=?,attempts=?,lease_until=0 "
                        "WHERE notice_id=?", (_iso(now - notice_age), claims, notice_id))
                    conn.execute("UPDATE v2_tell_deliveries SET created_at=? WHERE tell_id=?",
                                 (now - attempt_age, notice_id))
                    if binding == "unknown":
                        conn.execute("DELETE FROM v2_session_generations WHERE host=? AND session_name='v2-test'",
                                     (HOST,))

            await store.submit(age_attempt)
            restarted = OutboundNoticeQueue(store, comms, config=queue.config)
            await restarted.drain_once(force=True)
            saved = await store.outbound_notice_for_dedupe(notice_id)
            meta = json.loads(saved["metadata"])
            assert not saved["delivered_at"]
            assert (saved["tell_id"], saved["recipient_stream_id"], meta["root_generation"]) == (
                notice_id, target, generation,
            )
            assert saved["lease_owner"] is None
            if terminal:
                assert saved["terminal_reason"] == "submission_proof_unavailable"
                evidence = meta["attempted_delivery_failure"]
                assert evidence["settlement_basis"] == terminal
                assert evidence["native_confirmation"] == {"delivery": False, "reply": False}
                assert evidence["submission_attempts"] == 0
                assert evidence["admitted_at"] == saved["created_at"]
                assert len(evidence["request_sha256"]) == len(evidence["wire_sha256"]) == 64
                assert not await restarted.deliver_now(notice_id)
            else:
                assert saved["terminal_at"] is None
                assert saved["last_error"] == "submission_proof_pending"
            assert not provider.pastes

    asyncio.run(run())


def test_attempted_subscription_rejects_stale_claim_and_keeps_racing_positive(tmp_path, monkeypatch):
    from notification_answer_fixture import fixture
    from outbound_notices import OutboundNoticeConfig

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            queue.config = OutboundNoticeConfig()
            target, generation, notice, body = await _prepare_subscription_retry(queue, comms, sessions, store)
            notice_id = notice["notice_id"]
            await store.mark_closed(HOST, "v2-test", closed_at=_iso(time.time()),
                                    pane_status="pane_dead", expected_generation=generation)
            stale = await store.claim_outbound_notice(notice_id, owner=queue.owner, lease_s=30)

            def expire(conn):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (notice_id,))

            await store.submit(expire)
            assert await queue._deliver_claimed(stale) == "retry"
            second = OutboundNoticeQueue(store, comms, config=queue.config)
            active = await store.claim_outbound_notice(notice_id, owner=second.owner, lease_s=30)
            assert active and await queue._deliver_claimed(stale) == "retry"
            assert (await store.outbound_notice_for_dedupe(notice_id))["lease_owner"] == second.owner

            promote = comms.reconcile_notification_answer
            called = False

            async def add_proof_after_lookup(*args):
                nonlocal called
                result = await promote(*args)
                if not called:
                    called = True
                    await provider.user(body)
                return result

            monkeypatch.setattr(comms, "reconcile_notification_answer", add_proof_after_lookup)
            seen = []

            async def delivered(row):
                seen.append(row["tell_id"])

            second.register_kind(NOTICE_KIND, on_delivered=delivered)
            assert await second._deliver_claimed(active) == "delivered"
            saved = await store.outbound_notice_for_dedupe(notice_id)
            assert saved["delivered_at"] and not saved["terminal_at"]
            assert (await store.get_tell_delivery(notice_id))["reply"]["submission_confirmed"] is True
            assert not await second.deliver_now(notice_id)
            assert seen == [notice_id] and not provider.pastes

    asyncio.run(run())


@pytest.mark.parametrize("native_gap", ["missing", "malformed"])
def test_attempted_subscription_persists_unknown_age_across_store_restart(tmp_path, monkeypatch, native_gap):
    import digest_delivery_proof
    from notification_answer_fixture import fixture
    from outbound_notices import OutboundNoticeConfig
    from submission_events import PROOF_TERMINAL_BOUND_S

    config = OutboundNoticeConfig(lease_s=60, max_attempts=2)

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            queue.config = config
            target, generation, notice, _ = await _prepare_subscription_retry(queue, comms, sessions, store)
            notice_id = notice["notice_id"]
            assert not await queue.deliver_now(notice_id)
            assert (await store.outbound_notice_for_dedupe(notice_id))["last_error"] == "submission_proof_pending"
            await store.mark_closed(HOST, "v2-test", closed_at=_iso(time.time()),
                                    pane_status="pane_dead", expected_generation=generation)

            def lose_evidence(conn):
                with conn:
                    if native_gap == "missing":
                        conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (notice_id,))
                    else:
                        conn.execute(
                            "UPDATE v2_tell_deliveries SET reply=json_set(reply,'$.reply.proof_watermark',5) "
                            "WHERE tell_id=?", (notice_id,),
                        )

            await store.submit(lose_evidence)
            assert not await queue.deliver_now(notice_id)
            waiting = await store.outbound_notice_for_dedupe(notice_id)
            observed = json.loads(waiting["metadata"])["submission_uncertainty_observed_at"]
            assert not waiting["terminal_at"] and not provider.pastes

        async with fixture(tmp_path, host=HOST, reuse_session=True) as (_, queue, _, provider, _, store):
            queue.config = config
            assert not await queue.deliver_now(notice_id)
            waiting = await store.outbound_notice_for_dedupe(notice_id)
            assert json.loads(waiting["metadata"])["submission_uncertainty_observed_at"] == observed
            assert not waiting["terminal_at"]
            monkeypatch.setattr(digest_delivery_proof, "time", SimpleNamespace(
                time=lambda: observed + PROOF_TERMINAL_BOUND_S + 1, monotonic=time.monotonic,
            ))
            assert not await queue.deliver_now(notice_id)
            settled = await store.outbound_notice_for_dedupe(notice_id)
            assert settled["terminal_reason"] == "submission_proof_unavailable"
            evidence = json.loads(settled["metadata"])["attempted_delivery_failure"]
            assert evidence["settlement_basis"] == "retry_bound_exhausted"
            assert evidence["proof_gap"] == ("native_receipt_missing" if native_gap == "missing"
                                             else "native_watermark_unverified")
            assert not provider.pastes

    asyncio.run(run())


@pytest.mark.parametrize("missing_reply_watermark", [False, True], ids=["intact", "partial-reply"])
def test_attempted_subscription_keeps_an_already_confirmed_original(tmp_path, missing_reply_watermark):
    from notification_answer_fixture import fixture
    from outbound_notices import OutboundNoticeConfig

    async def run():
        async with fixture(tmp_path, host=HOST) as (_, queue, comms, provider, sessions, store):
            queue.config = OutboundNoticeConfig()
            target, generation, notice, wire = await _prepare_subscription_retry(queue, comms, sessions, store)
            notice_id = notice["notice_id"]
            await provider.user(wire)
            confirmed = await comms.reconcile_notification_answer(notice_id, target, generation)
            assert confirmed["delivery"]["submission_confirmed"] is confirmed["reply"]["submission_confirmed"] is True
            await store.mark_closed(HOST, "v2-test", closed_at=_iso(time.time()),
                                    pane_status="pane_dead", expected_generation=generation)
            if missing_reply_watermark:
                def trim_reply(conn):
                    with conn:
                        conn.execute("UPDATE v2_tell_deliveries SET reply=json_remove(reply,'$.reply.proof_watermark') "
                                     "WHERE tell_id=?", (notice_id,))

                await store.submit(trim_reply)
            original = await store.get_tell_delivery(notice_id)
            assert ("proof_watermark" not in original["reply"]) is missing_reply_watermark
            assert await queue.deliver_now(notice_id)
            settled = await store.outbound_notice_for_dedupe(notice_id)
            assert settled["delivered_at"] and not settled["terminal_at"]
            assert settled["tell_id"] == notice_id and settled["recipient_stream_id"] == target
            assert json.loads(settled["metadata"])["root_generation"] == generation
            assert await store.get_tell_delivery(notice_id) == original
            assert not provider.pastes

    asyncio.run(run())
