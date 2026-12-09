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
from test_front_desk_digest import HOST, _context_harness, _desk, _iso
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
                    cutoff = conn.execute("SELECT rowid FROM v2_work_lane_events WHERE event_id='prior-completion'").fetchone()[0]
                    conn.execute("INSERT INTO kv(k,v) VALUES (?,?)", (LEGACY_KEY, json.dumps({
                        "lane_id": LANE, "timing": "immediate", "after_position": cutoff,
                    })))

            await store.submit(queue_prior_completion)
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
                return list(conn.execute("SELECT notice_id, kind, json_extract(metadata,'$.lane_event_id') "
                    "FROM v2_outbound_notices WHERE kind IN (?, 'front_desk_held')", (NOTICE_KIND,)))

            original = [tuple(row) for row in await store.submit(notices)]
            assert original == ([(admitted["notice_id"],
                "front_desk_held" if expected == "next_wake" else NOTICE_KIND, event_id)] if expected else [])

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
            notice_ids = await store.list_outbound_notice_ids(kinds={NOTICE_KIND}, force=True)
            assert notice_ids == ([] if expected else [notice["notice_id"]])
            assert provider.pastes == []

    asyncio.run(run())
