"""Strict publication suppresses implicit replies, independently of the mirror flag."""
import pytest
import desk_stamp
from test_assistant_dispatch_turn_final import run
from mirror_fixtures import _file_db_dir, mirror_fate_agreement  # noqa: F401
from test_assistant_prose_mirror import ASSISTANT, ROOT
import asyncio
import json
import shlex
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from assistant_lane_rulings import AssistantLaneRulings
from assistant_composite import AssistantCompositeConfig


async def mirror_count(store):
    return await store.submit(lambda conn: conn.execute(
        "SELECT count(*) FROM session_event_tail WHERE stream_id=? AND identity LIKE 'assistant-mirror:%'",
        (ASSISTANT,)).fetchone()[0])


def test_environment_defaults_are_primary_on_and_daff_off():
    assert AssistantCompositeConfig.from_env({}).strict_publication_default is True
    assert AssistantCompositeConfig.from_env({}, name='daff', env_prefix='DAFF_').strict_publication_default is False
    assert AssistantCompositeConfig.from_env({'PENTACLE_ASSISTANT_DAFF_STRICT_PUBLICATION': 'on'},
                                             name='daff', env_prefix='DAFF_').strict_publication_default is True


def test_primary_turn_final_never_publishes_implicitly():
    async def body(h):
        route = await h.route("one-door")
        await h.dispatch_user(route, "one-door-user")
        await h.ingest("ASSIST_TEXT", "Unpublished turn prose", "one-door-final", final=True)
        assert await h.answers() == []
        assert await mirror_count(h.store) == 0
        assert await h.publications(route["dispatch_id"]) == []
    run(body, strict=True)


def test_strict_dispatch_includes_acknowledgment_publish_flags():
    async def body(h):
        route = await h.route("acknowledgment-flags")
        wire = json.loads(route["route_json"])["direct_envelope"]["wire_body"]
        assert (
            f"--request-id publish:{route['dispatch_id']}:ack "
            "--publish-kind status --response-state acknowledged"
        ) in wire
    run(body, strict=True)


def test_strict_publication_override_takes_effect_on_next_turn():
    async def body(h):
        assert await h.store.strict_publication_state(ASSISTANT) == {"enabled": True, "source": "env"}
        def override(conn):
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('assistant.strict_publication.enabled','off')")
            conn.commit()
        await h.store.submit(override)
        assert await h.store.strict_publication_state(ASSISTANT) == {"enabled": False, "source": "kv"}
        route = await h.route("rollback")
        await h.dispatch_user(route, "rollback-user")
        await h.ingest("ASSIST_TEXT", "restored mirror", "rollback-final", final=True)
        assert [e["text"] for e in await h.answers()] == ["restored mirror"]
        msg = {"request_id": "rollback-note", "composite_stream_id": ASSISTANT,
               "publish_kind": "status", "message": "old behavior", "note_type": "result",
               "ref": "message:not-present", "_auth_context": {"token_verified": True,
               "stream_id": ROOT, "session_generation": h.generation}}
        await h.composite.publish(msg, actor_stream_id=ROOT)
        assert (await h.composite.publish(dict(msg, note_type="relay", ref="tell:other"), actor_stream_id=ROOT))["duplicate"]
    run(body, strict=True)


@pytest.mark.parametrize("sender_kind,wire", [
    ("peer", "[from peer:seat] [tell:strict-trigger]\nhello"),
    ("service", "[pentacle-notice:strict-trigger] wake"),
])
def test_peer_and_notice_turn_text_is_not_mirrored(sender_kind, wire):
    async def body(h):
        from comms import payload_digest
        seat = await h.store.fetch_session(*ROOT.split(':', 1))
        digest = payload_digest(ROOT, wire)
        await h.store.put_tell_delivery('strict-trigger', {'payload_digest': digest,
            'reply': {'tell_id': 'strict-trigger', 'to_stream_id': ROOT, 'delivery_status': 'committed_pending_proof'},
            'delivery': {'tell_id': 'strict-trigger', 'to_stream_id': ROOT, 'text': wire,
                'sender_verified': True, 'sender_kind': sender_kind,
                'from_stream_id': 'peer:seat' if sender_kind == 'peer' else None,
                'sender_generation': 'peer-generation' if sender_kind == 'peer' else None,
                'proof_generation': seat['session_generation'], 'proof_session_created_at': seat['created_at'],
                'proof_watermark': 0, 'proof_watermark_state': 'reachable', 'request_payload_hash': digest,
                'delivery_status': 'committed_pending_proof'}})
        await h.ingest('USER', wire, 'trigger-user')
        receipt = await h.store.get_tell_delivery('strict-trigger')
        assert receipt['reply']['delivery_status'] == 'delivered'
        await h.ingest('ASSIST_TEXT', 'unpublished prose', 'trigger-final', final=True)
        assert await h.answers() == []
        assert await mirror_count(h.store) == 0
    run(body, strict=True)


def test_turn_end_notifies_once_and_copied_ack_is_accepted():
    async def body(h):
        await h.store.put("thread.first_reply_enforcement", "off")  # Direct publication contract.
        route = await h.route("unanswered")
        await h.dispatch_user(route, "unanswered-user")
        await h.ingest("ASSIST_TEXT", "done", "unanswered-final", final=True)
        def notices(conn):
            return [dict(r) for r in conn.execute("SELECT * FROM v2_outbound_notices WHERE kind='dispatch_no_reply'")]
        rows = await h.store.submit(notices)
        assert len(rows) == 1
        assert route["dispatch_id"] in rows[0]["body"]
        command = rows[0]["body"].split("Acknowledgment: ", 1)[1].splitlines()[0]
        words = shlex.split(command)[3:]
        msg = {words[i][2:].replace("-", "_"): words[i + 1] for i in range(0, len(words), 2)}
        result = await h.composite.publish(msg, actor_stream_id=ROOT)
        assert result["duplicate"] is False
        await h.dispatch_user(route, "unanswered-user-again")
        await h.ingest("ASSIST_TEXT", "done", "unanswered-final-again", final=True)
        assert len(await h.store.submit(notices)) == 1
    run(body, strict=True)


def test_old_frozen_dispatch_envelope_still_matches():
    async def body(h):
        route = await h.route('old-envelope')
        payload = json.loads(route['route_json'])
        added = ("Only a publish reaches the operator; turn text is never delivered. "
                 f"Use --request-id publish:{route['dispatch_id']}:ack "
                 "--publish-kind status --response-state acknowledged for an acknowledgment and "
                 f"publish:{route['dispatch_id']} for the final. End the turn with the single word done.\n")
        wire = payload['direct_envelope']['wire_body']
        assert added in wire
        payload['direct_envelope']['wire_body'] = wire.replace(added, '')
        def freeze(conn):
            conn.execute('UPDATE v2_assistant_composite_routes SET route_json=? WHERE route_id=?',
                         (json.dumps(payload), route['route_id']))
            conn.commit()
        await h.store.submit(freeze)
        route['route_json'] = json.dumps(payload)
        await h.dispatch_user(route, 'old-envelope-user')
        await h.ingest('ASSIST_TEXT', 'done', 'old-envelope-final', final=True)
        count = await h.store.submit(lambda conn: conn.execute(
            "SELECT count(*) FROM v2_outbound_notices WHERE notice_id=?",
            ('dispatch_no_reply:' + route['dispatch_id'],)).fetchone()[0])
        assert count == 1
    run(body, strict=True)


def test_legacy_assistant_boundary_does_not_attach_old_dispatch_to_notice():
    async def body(h):
        route = await h.route('legacy-boundary')
        await h.dispatch_user(route, 'legacy-user')
        await h.store.append_session_events_lifecycle_cas([{
            'stream_id': ROOT, 'identity': 'legacy-assistant',
            'event': {'stream_id': ROOT, 'kind': 'ASSIST_TEXT', 'text': 'old row',
                      'raw': {'source_session_identity': 'fixture-session', 'jsonl_record_uuid': 'legacy'}},
            'lifecycle': await h.store.fetch_open_session_lifecycle(ROOT, pane_pid='4242')}], limit=100)
        await h.ingest('ASSIST_TEXT', 'done', 'new-final', final=True)
        count = await h.store.submit(lambda conn: conn.execute(
            "SELECT count(*) FROM v2_outbound_notices WHERE kind='dispatch_no_reply'").fetchone()[0])
        assert count == 0
    run(body, strict=True)


@pytest.mark.parametrize("state,kind,suffix", [("acknowledged", "status", ":ack"), ("final", "prose", "")])
def test_published_reply_prevents_notice_and_marker(state, kind, suffix):
    async def body(h):
        route = await h.route("already-published")
        await h.dispatch_user(route, "published-user")
        await h.composite.publish({"request_id": "publish:" + route["dispatch_id"] + suffix,
            "composite_stream_id": ASSISTANT, "dispatch_id": route["dispatch_id"],
            "reply_to_message_id": "already-published", "publish_kind": kind,
            "response_state": state, "message": "Published"}, actor_stream_id=ROOT)
        await h.ingest("ASSIST_TEXT", "done", "published-final", final=True)
        notices = await h.store.submit(lambda conn: conn.execute(
            "SELECT count(*) FROM v2_outbound_notices WHERE kind='dispatch_no_reply'").fetchone()[0])
        assert notices == 0
        timings = json.loads(route["route_json"])["timings"]
        landed = datetime.fromisoformat(timings["landed_at"].replace("Z", "+00:00")).timestamp()
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=None))
        await service._mark_unanswered(landed + 301)
        assert [event["text"] for event in await h.answers()] == ["Published"]
    run(body, strict=True)


def test_unanswered_marker_at_300_seconds_once():
    async def body(h):
        from dataclasses import replace
        # Binding loads rebuild config from env_config, so the title must live there.
        h.composite.env_config = replace(h.composite.env_config, title="Fixture Assistant")
        h.composite.config = replace(h.composite.config, title="Fixture Assistant")
        route = await h.route("marker-input")
        stamp = json.loads(route["route_json"])["timings"]["landed_at"]
        landed = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite,
                                                       broadcast=None))
        await service._mark_unanswered(landed + 299)
        assert await h.answers() == []
        await service._mark_unanswered(landed + 300)
        await service._mark_unanswered(landed + 301)
        answers = await h.answers()
        assert len(answers) == 1
        assert answers[0]["publish_kind"] == "unanswered"
        assert answers[0]["reply_to_message_id"] == "marker-input"
        assert answers[0]["text"] == "No reply from Fixture Assistant yet to this message."
    run(body, strict=True)


def test_periodic_pass_marks_landed_dispatch_unanswered():
    async def body(h):
        route = await h.route("periodic-input")
        timings = json.loads(route["route_json"])["timings"]
        stamp = timings.get("landed_at") or timings["delivery_recorded_at"]
        landed = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite,
                                                       broadcast=None))
        async def no_authority_check():
            pass
        service._check_authority_loss = no_authority_check
        with patch("assistant_lane_rulings.time.time", return_value=landed + 300):
            await service.tick()
        assert [event["publish_kind"] for event in await h.answers()] == ["unanswered"]
    run(body, strict=True)


def test_unanswered_marker_is_not_recreated_after_store_restart(tmp_path):
    from dataclasses import replace
    from assistant_composite import AssistantComposite
    from store import Store
    from test_assistant_dispatch_turn_final import Harness
    from test_assistant_prose_mirror import _config
    async def body():
        store = Store(str(tmp_path / 'sessions.db'))
        store.start()
        composite = None
        try:
            root = await store.open_session('fixture-root', 'visible', provider='claude', pane_pid='4242')
            async def dispatch(_route):
                return {'delivery': 'landed'}
            composite = AssistantComposite(store, config=replace(_config(root['session_generation']),
                                           strict_publication_default=True), dispatch=dispatch)
            await composite.ensure_projection()
            harness = Harness(store, composite, root['session_generation'])
            route = await harness.route('restart-marker')
            stamp = json.loads(route['route_json'])['timings']['landed_at']
            landed = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
            service = AssistantLaneRulings(SimpleNamespace(store=store, assistant_composite=composite, broadcast=None))
            await service._mark_unanswered(landed + 300)
            await composite.stop()
            composite = None
            store.stop()
            store = Store(str(tmp_path / 'sessions.db'))
            store.start()
            composite = AssistantComposite(store, config=replace(_config(root['session_generation']),
                                           strict_publication_default=True), dispatch=dispatch)
            await composite.ensure_projection()
            harness = Harness(store, composite, root['session_generation'])
            service = AssistantLaneRulings(SimpleNamespace(store=store, assistant_composite=composite, broadcast=None))
            await service._mark_unanswered(landed + 301)
            assert [event['publish_kind'] for event in await harness.answers()] == ['unanswered']
        finally:
            if composite is not None:
                await composite.stop()
            store.stop()
    asyncio.run(body())


def test_proactive_message_reference_resolves_archived_route(tmp_path):
    from dataclasses import replace
    from assistant_composite import AssistantComposite
    from store import Store
    from test_assistant_prose_mirror import _config
    from test_receipt_route_retention import OLD, move
    import retention
    async def body():
        store = Store(str(tmp_path / 'sessions.db')); store.start()
        composite = None
        try:
            root = await store.open_session('fixture-root', 'visible', provider='codex', pane_pid='4242')
            composite = AssistantComposite(store, config=replace(_config(root['session_generation']),
                                           strict_publication_default=True))
            await composite.ensure_projection()
            await store.admit_assistant_composite_input(stream_id=ASSISTANT, input_identity='old-input',
                input_request_id='old-request', body='Set up reminders', attachments=[],
                reply_to_message_id=None, reply_to_question_id=None, actor_stream_id=None)
            def age(conn):
                conn.execute("UPDATE v2_assistant_composite_routes SET routing_state='resolved',delivery_state='landed',created_at=?,updated_at=? WHERE input_identity='old-input'", (OLD, OLD))
                conn.commit()
            await store.submit(age)
            assert (await move(store, retention.ROUTE_TABLE))['moved'] == 1
            assert await store.submit(lambda conn: conn.execute("SELECT count(*) FROM v2_assistant_composite_routes WHERE input_identity='old-input'").fetchone()[0]) == 0
            result = await composite.publish({'request_id': 'archived-ref', 'composite_stream_id': ASSISTANT,
                'publish_kind': 'status', 'message': 'Scheduled reminder', 'note_type': 'reminder',
                'ref': 'message:old-input', '_auth_context': {'token_verified': True, 'stream_id': ROOT,
                'session_generation': root['session_generation']}}, actor_stream_id=ROOT)
            assert not result['duplicate']
        finally:
            if composite is not None:
                await composite.stop()
            store.stop()
    asyncio.run(body())


def test_provider_login_publish_accepted_with_caller_reference():
    import subprocess
    import sys

    from tools.disposable_smoke import disposable_composite
    from tools.proactive_note_probe import prepare
    from tools import provider_account_operator_login as login

    async def body():
        async with disposable_composite(operator_composite='operator-excluded:assistant') as harness:
            composite = await prepare(harness)
            ledger = harness['server'].thread_ledger
            await ledger.initialize()
            composite.thread_ledger = ledger
            auth = {'operator_authenticated': True, 'operator_principal': 'operator:fixture'}
            await ledger.request('setting.set', {'name': 'thread.tags.required', 'value': 'on'}, auth)
            target = harness['target']

            def cli(argv, **kwargs):
                return subprocess.run([sys.executable, '-m', 'agent_orch.cli', *argv[1:]],
                                      env=harness['cli_env'], **kwargs)

            def command(argv):
                if argv[:2] == ['prompt', 'ask']:
                    return {'type': 'prompt.ask.ok', 'question': {'question_id': 'q', 'notification_id': 'n'},
                            'notification': {'surfaced_to_stream_id': target}}
                return login._command(argv, run=cli)

            result = await asyncio.to_thread(
                login.publish_url, 'https://auth.openai.com/oauth/authorize?state=synthetic',
                'login-op', 'message:note-trigger', command=command, verify=lambda: target,
            )
            assert result['publication_id'] == 'login-op-url'
            events = await harness['store'].fetch_session_event_tail(target, limit=10)
            [event] = [row for row in events if row.get('message_id') == 'publication:login-op-url']
            assert event['note_type'] == 'problem' and event['ref'] == 'message:note-trigger'
            tagged = await ledger.request('tags', {'subject': 'publication:login-op-url'}, auth)
            assert [episode['target_kind'] for episode in tagged['episodes']] == ['none']

    asyncio.run(body())


def test_proactive_note_validation_deduplication_and_replay():
    async def body(h):
        await h.route("reference")
        def message(key, text, **extra):
            return {"request_id": key, "composite_stream_id": ASSISTANT, "publish_kind": "prose",
                    "message": text, "_auth_context": {"token_verified": True, "stream_id": ROOT,
                    "session_generation": h.generation}, **extra}
        with pytest.raises(ValueError, match="assistant_publish_note_type_required"):
            await h.composite.publish(message("missing-type", "hello"), actor_stream_id=ROOT)
        with pytest.raises(ValueError, match="assistant_publish_ref_required"):
            await h.composite.publish(message("missing-ref", "hello", note_type="result"), actor_stream_id=ROOT)
        with pytest.raises(ValueError, match="assistant_publish_ref_not_found"):
            await h.composite.publish(message("bad-ref", "hello", note_type="result", ref="message:absent"), actor_stream_id=ROOT)
        with pytest.raises(ValueError, match="assistant_publish_ref_kind_not_allowed"):
            await h.composite.publish(message("bad-kind", "hello", note_type="relay", ref="lane:foo"), actor_stream_id=ROOT)
        first = message("first", "Hello **world**", note_type="result", ref="message:reference")
        result = await h.composite.publish(first, actor_stream_id=ROOT)
        assert (await h.composite.publish(first, actor_stream_id=ROOT))["duplicate"] is True
        with pytest.raises(ValueError, match="assistant_publish_conflict"):
            await h.composite.publish(dict(first, note_type="problem"), actor_stream_id=ROOT)
        with pytest.raises(ValueError, match=f"assistant_publish_duplicate_text:{result['event_id']}"):
            await h.composite.publish(message("second", "hello   world", note_type="relay", ref="message:reference"), actor_stream_id=ROOT)
        event = (await h.answers())[0]
        assert event["note_type"] == "result" and event["ref"] == "message:reference"
        stored = await h.store.submit(lambda conn: conn.execute(
            "SELECT canonical_payload_json FROM v2_assistant_composite_publications WHERE publication_key='first'").fetchone())
        assert json.loads(stored[0])["ref"] == "message:reference"
        def age(conn):
            conn.execute("UPDATE session_event_tail SET recorded_at=recorded_at-3660 WHERE event_id=?", (result["event_id"],))
            conn.commit()
        await h.store.submit(age)
        assert not (await h.composite.publish(message("later", "hello world", note_type="relay", ref="message:reference"), actor_stream_id=ROOT))["duplicate"]
    run(body, strict=True)


def test_proactive_reference_kinds_and_status_duplicates():
    async def body(h):
        route = await h.route("references")
        def seed(conn):
            conn.execute("INSERT INTO v2_assistant_composite_lanes(lane_id,stream_id,phase,summary,created_at,updated_at,work_state) VALUES ('lane1',?,'execution','x','now','now','active')", (ASSISTANT,))
            conn.execute("INSERT INTO v2_reports(report_id,from_stream_id,status,ingested_at,created_at) VALUES ('report1',?,'done','now',0)", (ROOT,))
            conn.execute("INSERT INTO v2_watch_wake(id,kind,owner,owner_generation,request_id,fingerprint,state,data) VALUES ('wake1','idle',?,'g','r','f','active','{}')", (ROOT,))
            conn.execute("INSERT INTO v2_schedules(schedule_id,request_id,owner_stream_id,owner_spec_ids_json,owner_spec_provenance_json,target_host,requested_provider,requested_model,requested_effort,resolved_provider,resolved_model,resolved_effort,fires_at_utc,state,created_at,updated_at) VALUES ('schedule1','schedule-r',?,'[]','[]','h','codex','m','high','codex','m','high','2026-01-01T00:00:00Z','pending','now','now')", (ROOT,))
            conn.execute("INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES ('tell1','{}',0)")
            conn.commit()
        await h.store.submit(seed)
        refs = [("result", "message:" + route["dispatch_id"]), ("problem", "lane:lane1"),
                ("result", "report:report1"), ("reminder", "wake:wake1"), ("relay", "tell:tell1"),
                ("reminder", "wake:schedule1")]
        for index, (kind, ref) in enumerate(refs):
            msg = {"request_id": f"note-{index}", "composite_stream_id": ASSISTANT,
                   "publish_kind": "status", "message": f"Different status {index}",
                   "note_type": kind, "ref": ref, "_auth_context": {"token_verified": True,
                   "stream_id": ROOT, "session_generation": h.generation}}
            result = await h.composite.publish(msg, actor_stream_id=ROOT)
            if index == 0:
                changed = dict(msg, request_id="duplicate-status", message="different **STATUS**   0")
                with pytest.raises(ValueError, match=f"assistant_publish_duplicate_text:{result['event_id']}"):
                    await h.composite.publish(changed, actor_stream_id=ROOT)
                def age(conn):
                    conn.execute("UPDATE session_event_tail SET recorded_at=recorded_at-3660 WHERE event_id=?", (result["event_id"],))
                    conn.commit()
                await h.store.submit(age)
                assert not (await h.composite.publish(changed, actor_stream_id=ROOT))["duplicate"]
    run(body, strict=True)


def test_desk_credential_is_persisted_and_dispatch_replies_are_refused(monkeypatch):
    credential = "6a54b9a1-406f-4d5f-8ffb-818b703e6a56"
    monkeypatch.setattr(desk_stamp, "load", lambda: {credential: "test-desk"})

    async def body(h):
        await h.composite.accept_input({"message": "desk message", "msg_id": "desk-1"},
                                       operator_principal="operator:" + credential)
        for _ in range(200):
            route = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity="desk-1")
            if route and route["delivery_state"] == "landed":
                break
            await asyncio.sleep(.01)
        assert json.loads(route["route_json"])["desk_dispatch"] is True
        monkeypatch.setattr(desk_stamp, "load", lambda: {})
        assert (await h.activity("desk-1"))["response_state"] == "reply_not_required"
        for kind, state, suffix in (("prose", "final", ""), ("status", "acknowledged", ":ack"),
                                    ("status", None, ":status")):
            msg = {"request_id": "publish:" + route["dispatch_id"] + suffix,
                   "composite_stream_id": ASSISTANT, "dispatch_id": route["dispatch_id"],
                   "reply_to_message_id": "desk-1", "publish_kind": kind,
                   "response_state": state, "message": "reply"}
            with pytest.raises(ValueError, match="assistant_publish_desk_dispatch"):
                await h.composite.publish(msg, actor_stream_id=ROOT)
        await h.dispatch_user(route, "desk-user")
        await h.ingest("ASSIST_TEXT", "done", "desk-final", final=True)
        count = await h.store.submit(lambda conn: conn.execute(
            "SELECT count(*) FROM v2_outbound_notices WHERE kind='dispatch_no_reply'").fetchone()[0])
        assert count == 0
        timings = json.loads(route["route_json"])["timings"]
        landed = datetime.fromisoformat(timings["landed_at"].replace("Z", "+00:00")).timestamp()
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=None))
        await service._mark_unanswered(landed + 301)
        assert await h.answers() == []
        assert await mirror_count(h.store) == 0
        reply = await h.composite.publish({"request_id": "relay-desk", "composite_stream_id": ASSISTANT,
            "publish_kind": "prose", "message": "Relayed desk message", "note_type": "relay",
            "ref": "message:desk-1", "_auth_context": {"token_verified": True, "stream_id": ROOT,
            "session_generation": h.generation}}, actor_stream_id=ROOT)
        assert not reply["duplicate"]
    run(body, strict=True)


def test_batch_cannot_answer_a_desk_dispatch(monkeypatch):
    credential = '6a54b9a1-406f-4d5f-8ffb-818b703e6a56'
    monkeypatch.setattr(desk_stamp, 'load', lambda: {credential: 'test-desk'})
    async def body(h):
        await h.store.put("thread.first_reply_enforcement", "off")  # Direct publication contract.
        await h.composite.accept_input({'message': 'desk relay', 'msg_id': 'batch-desk'},
                                       operator_principal='operator:' + credential)
        for _ in range(200):
            desk = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity='batch-desk')
            if desk and desk['delivery_state'] == 'landed':
                break
            await asyncio.sleep(.01)
        assert json.loads(desk['route_json'])['desk_dispatch'] is True
        operator = await h.route('batch-operator')
        assert 'batch-desk' in json.loads(operator['route_json'])['direct_envelope']['wire_body']
        with pytest.raises(ValueError, match='assistant_publish_desk_dispatch'):
            await h.composite.publish({'request_id': 'publish:' + operator['dispatch_id'],
                'composite_stream_id': ASSISTANT, 'dispatch_id': operator['dispatch_id'],
                'reply_to_message_id': 'batch-operator', 'reply_to_message_ids': ['batch-operator', 'batch-desk'],
                'publish_kind': 'prose', 'response_state': 'final', 'message': 'Combined answer'}, actor_stream_id=ROOT)
        assert not await h.answers()
    run(body, strict=True)


@pytest.mark.parametrize("client", ["web", "mobile", "voice", "room-microphone"])
def test_operator_body_cannot_spoof_desk_classification(monkeypatch, client):
    monkeypatch.setattr(desk_stamp, "load", lambda: {"6a54b9a1-406f-4d5f-8ffb-818b703e6a56": "test-desk"})
    async def body(h):
        await h.composite.accept_input({"message": "[from test-desk]\noperator input", "msg_id": client},
                                       operator_principal="operator:9f1dd120-ea56-4a1b-8f8d-a33e73355268")
        route = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity=client)
        assert not json.loads(route["route_json"] or "{}").get("desk_dispatch")
    run(body, strict=True)


def test_strict_proactive_replay_survives_rollback_and_rejects_conflict():
    async def body(h):
        await h.route('rollback-reference')
        msg = {'request_id': 'rollback-replay', 'composite_stream_id': ASSISTANT,
               'publish_kind': 'status', 'message': 'Hello', 'note_type': 'result',
               'ref': 'message:rollback-reference', '_auth_context': {'token_verified': True,
               'stream_id': ROOT, 'session_generation': h.generation}}
        first = await h.composite.publish(msg, actor_stream_id=ROOT)
        def rollback(conn):
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('assistant.strict_publication.enabled','off')")
            conn.commit()
        await h.store.submit(rollback)
        replay = await h.composite.publish(msg, actor_stream_id=ROOT)
        assert replay['duplicate'] and replay['event_id'] == first['event_id']
        with pytest.raises(ValueError, match='assistant_publish_conflict'):
            await h.composite.publish(dict(msg, note_type='problem'), actor_stream_id=ROOT)
    run(body, strict=True)


def test_marker_route_receipt_survives_generation_change_without_new_index():
    async def body(h):
        route = await h.route('cross-generation')
        stamp = json.loads(route['route_json'])['timings']['landed_at']
        landed = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=None))
        await service._mark_unanswered(landed + 300)
        def move_marker(conn):
            conn.execute("UPDATE session_event_tail SET session_created_at='prior-generation' WHERE stream_id=? AND identity=?",
                         (ASSISTANT, 'dispatch-unanswered:' + route['dispatch_id']))
            conn.commit()
            return {r[1] for r in conn.execute('PRAGMA index_list(session_event_tail)')}
        indexes = await h.store.submit(move_marker)
        assert 'idx_session_event_tail_stream_identity' not in indexes
        stored = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity='cross-generation')
        assert json.loads(stored['route_json'])['unanswered_marker_recorded'] == 1
        await h.composite._update_route(route['route_id'], routing_state='resolved', route_payload={'admission_mode': 'direct_primary'})
        stored = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity='cross-generation')
        assert json.loads(stored['route_json'])['unanswered_marker_recorded'] == 1
        await service._mark_unanswered(landed + 301)
        count = await h.store.submit(lambda c: c.execute("SELECT count(*) FROM session_event_tail WHERE stream_id=? AND identity=?", (ASSISTANT, 'dispatch-unanswered:' + route['dispatch_id'])).fetchone()[0])
        assert count == 1
    run(body, strict=True)


def test_rollback_dispatch_uses_legacy_packet():
    async def body(h):
        def rollback(conn):
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('assistant.strict_publication.enabled','off')")
            conn.commit()
        await h.store.submit(rollback)
        route = await h.route('legacy-packet')
        wire = json.loads(route['route_json'])['direct_envelope']['wire_body']
        assert 'Only a publish reaches the operator' not in wire
        assert 'End the turn with the single word done.' not in wire
    run(body, strict=True)


def test_daff_packet_matches_pre_strict_packet():
    from assistant_composite import direct_dispatch_envelope
    config = AssistantCompositeConfig.from_env({}, name='daff', env_prefix='DAFF_')
    route = {'input_identity': 'operator-input', 'body': 'Hello', 'attachments_json': '[]'}
    args = {'dispatch_id': 'dispatch-1', 'target': 'daff:seat', 'generation': 'g'}
    wire = direct_dispatch_envelope(config, route, **args)['wire_body']
    strict = direct_dispatch_envelope(config, route, strict_publication=True, **args)['wire_body']
    added = ('Only a publish reaches the operator; turn text is never delivered. '
             'Use --request-id publish:dispatch-1:ack --publish-kind status --response-state acknowledged '
             'for an acknowledgment and publish:dispatch-1 for the final. '
             'End the turn with the single word done.\n')
    assert wire.encode() == strict.replace(added, '').encode()
    assert added in strict


def test_publication_dispatch_index_reuses_history_index():
    async def body(h):
        indexes = await h.store.submit(lambda c: {r[1] for r in c.execute('PRAGMA index_list(v2_assistant_composite_publications)')})
        assert 'idx_history_publication_dispatch' in indexes
        assert 'idx_v2_assistant_publications_dispatch' not in indexes
    run(body, strict=True)


def test_marker_sweep_failure_does_not_block_ruling_reconciliation(caplog):
    async def body(h):
        service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=None))
        checked = []
        async def failed_sweep():
            raise RuntimeError('synthetic marker read failure')
        async def authority_check():
            checked.append(True)
        service._mark_unanswered = failed_sweep
        service._check_authority_loss = authority_check
        await service.tick()
        assert checked == [True]
        assert 'assistant unanswered-marker check failed; will retry' in caplog.text
    run(body, strict=True)


def _note(h, key, text, **extra):
    return {"request_id": key, "composite_stream_id": ASSISTANT, "publish_kind": "status",
            "message": text, "_auth_context": {"token_verified": True, "stream_id": ROOT,
            "session_generation": h.generation}, **extra}


async def _seed_note_refs(h):
    def seed(conn):
        conn.execute("INSERT INTO v2_assistant_composite_lanes(lane_id,stream_id,phase,summary,created_at,updated_at,work_state) VALUES ('lane1',?,'execution','x','now','now','active')", (ASSISTANT,))
        conn.execute("INSERT INTO v2_reports(report_id,from_stream_id,status,ingested_at,created_at) VALUES ('report1',?,'done','now',0)", (ROOT,))
        conn.execute("INSERT INTO v2_watch_wake(id,kind,owner,owner_generation,request_id,fingerprint,state,data) VALUES ('wake1','idle',?,'g','r','f','active','{}')", (ROOT,))
        for tell in ("tell1", "tell2"):
            conn.execute("INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES (?,'{}',0)", (tell,))
        conn.commit()
    await h.store.submit(seed)


def test_started_change_other_notes_publish_like_result():
    async def body(h):
        await _seed_note_refs(h)
        result = await h.composite.publish(_note(h, "n-result", "Result note", note_type="result", ref="tell:tell1"), actor_stream_id=ROOT)
        started = await h.composite.publish(_note(h, "n-started", "Started note", note_type="started", ref="tell:tell1"), actor_stream_id=ROOT)
        change = await h.composite.publish(_note(h, "n-change", "Change note", note_type="change", ref="report:report1"), actor_stream_id=ROOT)
        other = await h.composite.publish(_note(h, "n-other", "Other note", note_type="other", ref="wake:wake1",
                                                note_reason="  operator asked to hear about new hosts  "), actor_stream_id=ROOT)
        assert not any(r["duplicate"] for r in (result, started, change, other))
        events = {e["text"]: e for e in await h.answers()}
        base = events["Result note"]
        varying = {"text", "message_id", "timestamp", "daemon_seq", "event_id", "note_type", "ref", "note_reason", "seq"}
        for text, note_type in (("Started note", "started"), ("Change note", "change"), ("Other note", "other")):
            event = events[text]
            assert event["note_type"] == note_type and event["raw"]["note_type"] == note_type
            assert {k: v for k, v in event.items() if k not in varying | {"raw"}} == {
                k: v for k, v in base.items() if k not in varying | {"raw"}}
            assert set(event["raw"]) - {"note_reason"} == set(base["raw"])
        assert events["Other note"]["note_reason"] == "operator asked to hear about new hosts"
        assert all("operator asked" not in e["text"] for e in events.values())
        stored = await h.store.submit(lambda conn: conn.execute(
            "SELECT canonical_payload_json FROM v2_assistant_composite_publications WHERE publication_key='n-other'").fetchone())
        assert json.loads(stored[0])["note_reason"] == "operator asked to hear about new hosts"
    run(body, strict=True)


@pytest.mark.parametrize("note_type,reason", [
    ("other", None), ("other", "   "), ("other", "x" * 201), ("other", 7),
    ("result", "why"), ("started", "why"), ("change", "why"), ("problem", "why"),
])
def test_note_reason_required_for_other_and_refused_elsewhere(note_type, reason):
    async def body(h):
        await _seed_note_refs(h)
        extra = {} if reason is None else {"note_reason": reason}
        with pytest.raises(ValueError, match="assistant_publish_reason_required"):
            await h.composite.publish(_note(h, "reason", "Reason note", note_type=note_type, ref="tell:tell1", **extra), actor_stream_id=ROOT)
        assert (await h.composite.publish(_note(h, "reason-ok", "Reason boundary", note_type="other", ref="tell:tell1",
                                                note_reason="y" * 200), actor_stream_id=ROOT))["duplicate"] is False
    run(body, strict=True)


@pytest.mark.parametrize("ref", ["report:report1", "wake:wake1"])
def test_started_refuses_report_and_wake_refs(ref):
    async def body(h):
        await _seed_note_refs(h)
        with pytest.raises(ValueError, match="assistant_publish_ref_kind_not_allowed"):
            await h.composite.publish(_note(h, "bad-started", "Started badly", note_type="started", ref=ref), actor_stream_id=ROOT)
        for index, ok in enumerate(("tell:tell1", "lane:lane1")):
            await h.composite.publish(_note(h, f"ok-started-{index}", f"Started ok {index}", note_type="started", ref=ok), actor_stream_id=ROOT)
    run(body, strict=True)


@pytest.mark.parametrize("note_type", ["started", "change"])
def test_started_and_change_repeat_guard_is_per_ref_per_day(note_type):
    async def body(h):
        await _seed_note_refs(h)
        first_msg = _note(h, "first", "First note", note_type=note_type, ref="tell:tell1")
        first = await h.composite.publish(first_msg, actor_stream_id=ROOT)
        with pytest.raises(ValueError, match=f"assistant_publish_repeat:{first['event_id']}$"):
            await h.composite.publish(_note(h, "second", "Second note", note_type=note_type, ref="tell:tell1"), actor_stream_id=ROOT)
        replay = await h.composite.publish(first_msg, actor_stream_id=ROOT)
        assert replay["duplicate"] is True and replay["event_id"] == first["event_id"]
        assert not (await h.composite.publish(_note(h, "result", "Result same ref", note_type="result", ref="tell:tell1"), actor_stream_id=ROOT))["duplicate"]
        assert not (await h.composite.publish(_note(h, "other-ref", "Other ref", note_type=note_type, ref="tell:tell2"), actor_stream_id=ROOT))["duplicate"]
        def age(conn, seconds):
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - seconds)) + ".000000Z"
            conn.execute("UPDATE v2_assistant_composite_publications SET created_at=? WHERE publication_key='first'", (stamp,))
            conn.commit()
        await h.store.submit(lambda conn: age(conn, 24 * 3600 - 60))
        with pytest.raises(ValueError, match=f"assistant_publish_repeat:{first['event_id']}$"):
            await h.composite.publish(_note(h, "third", "Third note", note_type=note_type, ref="tell:tell1"), actor_stream_id=ROOT)
        await h.store.submit(lambda conn: age(conn, 24 * 3600 + 60))
        assert not (await h.composite.publish(_note(h, "later", "Later note", note_type=note_type, ref="tell:tell1"), actor_stream_id=ROOT))["duplicate"]
    run(body, strict=True)


def test_repeat_guard_read_is_bounded_by_the_window():
    import strict_publication
    async def body(h):
        def work(conn):
            plan = " ".join(str(row[-1]) for row in conn.execute(
                "EXPLAIN QUERY PLAN " + strict_publication.REPEAT_GUARD_SQL, (ASSISTANT, "2026-01-01T00:00:00.000000Z")))
            steps = [0]
            def tick():
                steps[0] += 1
            strict_publication.recent_proactive_notes(conn, ASSISTANT)  # prepare outside the count
            conn.set_progress_handler(tick, 1)
            try:
                strict_publication.recent_proactive_notes(conn, ASSISTANT)
            finally:
                conn.set_progress_handler(None, 1)
            return plan, steps[0]
        def seed(conn):
            conn.executemany(
                "INSERT INTO v2_assistant_composite_publications(publication_key,stream_id,payload_digest,"
                "canonical_payload_json,dispatch_id,publish_kind,event_id,created_at) VALUES (?,?,?,?,?,?,?,?)",
                [(f"old-{i}", ASSISTANT, "d", json.dumps({"note_type": "started", "ref": "tell:tell1"}), "",
                  "status", 1_000_000 + i, "2025-01-01T00:00:00.000000Z") for i in range(10_000)])
            conn.commit()
        _, before = await h.store.submit(work)
        await h.store.submit(seed)
        plan, after = await h.store.submit(work)
        assert "USING INDEX idx_v2_assistant_publications_window (stream_id=? AND created_at>?)" in plan, plan
        assert after == before
    run(body, strict=True)


def test_pre_release_note_without_reason_replays_unchanged():
    async def body(h):
        await _seed_note_refs(h)
        msg = _note(h, "pre-release", "Pre release note", note_type="result", ref="tell:tell1")
        first = await h.composite.publish(msg, actor_stream_id=ROOT)
        stored = await h.store.submit(lambda conn: conn.execute(
            "SELECT canonical_payload_json FROM v2_assistant_composite_publications WHERE publication_key='pre-release'").fetchone()[0])
        assert "note_reason" not in json.loads(stored)
        replay = await h.composite.publish(msg, actor_stream_id=ROOT)
        assert replay["duplicate"] is True and replay["event_id"] == first["event_id"]
    run(body, strict=True)


def test_strict_off_strips_note_reason_like_note_type():
    async def body(h):
        def off(conn):
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('assistant.strict_publication.enabled','off')")
            conn.commit()
        await h.store.submit(off)
        await h.composite.publish(_note(h, "loose", "Loose note", note_type="other", ref="tell:none",
                                        note_reason="why"), actor_stream_id=ROOT)
        stored = await h.store.submit(lambda conn: conn.execute(
            "SELECT canonical_payload_json FROM v2_assistant_composite_publications WHERE publication_key='loose'").fetchone()[0])
        assert not {"note_type", "ref", "note_reason"} & json.loads(stored).keys()
        event = (await h.answers())[-1]
        assert not {"note_type", "ref", "note_reason"} & (event.keys() | event["raw"].keys())
    run(body, strict=True)


def test_other_notes_query_is_documented_and_lists_reasons():
    import pathlib
    import strict_publication
    doc = (pathlib.Path(__file__).resolve().parents[3] / "docs" / "reference" / "assistant.md").read_text()
    assert strict_publication.OTHER_NOTES_SQL in " ".join(doc.split())
    async def body(h):
        await _seed_note_refs(h)
        await h.composite.publish(_note(h, "o1", "Other one", note_type="other", ref="tell:tell1", note_reason="first reason"), actor_stream_id=ROOT)
        await h.composite.publish(_note(h, "r1", "Result one", note_type="result", ref="tell:tell1"), actor_stream_id=ROOT)
        rows = await h.store.submit(lambda conn: [tuple(r) for r in conn.execute(
            strict_publication.OTHER_NOTES_SQL, (ASSISTANT, "2000-01-01T00:00:00Z"))])
        assert [(r[2], r[3]) for r in rows] == [("tell:tell1", "first reason")]
        plan = await h.store.submit(lambda conn: " ".join(str(r[-1]) for r in conn.execute(
            "EXPLAIN QUERY PLAN " + strict_publication.OTHER_NOTES_SQL, (ASSISTANT, "x"))))
        assert "USING INDEX" in plan and "kv" not in strict_publication.OTHER_NOTES_SQL
    run(body, strict=True)


@pytest.mark.parametrize("note_type", ["started", "change"])
@pytest.mark.parametrize("age,refused", [(86400.25, False), (86399.75, True)])
def test_repeat_window_keeps_fractional_seconds(note_type, age, refused):
    import calendar
    import strict_publication
    stamp = "2026-11-14T04:21:40.500000Z"
    then = calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")) + 0.5
    async def body(h):
        await _seed_note_refs(h)
        first = await h.composite.publish(_note(h, "first", "First note", note_type=note_type, ref="tell:tell1"), actor_stream_id=ROOT)
        await h.store.submit(lambda conn: (conn.execute(
            "UPDATE v2_assistant_composite_publications SET created_at=? WHERE publication_key='first'", (stamp,)), conn.commit()))
        clock = SimpleNamespace(time=lambda: then + age, strftime=time.strftime, gmtime=time.gmtime)
        with patch.object(strict_publication, "time", clock):
            later = _note(h, "later", "Later note", note_type=note_type, ref="tell:tell1")
            if refused:
                with pytest.raises(ValueError, match=f"assistant_publish_repeat:{first['event_id']}$"):
                    await h.composite.publish(later, actor_stream_id=ROOT)
            else:
                assert not (await h.composite.publish(later, actor_stream_id=ROOT))["duplicate"]
    run(body, strict=True)
