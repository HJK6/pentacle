"""Front desk admission and durable digest behavior, through production store paths."""
import asyncio

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from store import Store


def test_direct_front_desk_holds_routine_tell_but_other_parents_keep_delivery():
    async def run():
        store=Store(':memory:'); store.start()
        try:
            composite=AssistantComposite(store, config=AssistantCompositeConfig(enabled=True,
                name='assistant', stream_id='h:assistant', direct_primary_stream_id='h:desk',
                direct_primary_generation='g', astra_stream_id='h:desk'))
            held=await composite.suppress_routine_backend_ingress(target_stream_id='h:desk',
                body='receipt: working', msg={'tell_id':'start-1'}, verb='tell')
            assert held is not None and held['delivery_status']=='persisted'
            assert await composite.suppress_routine_backend_ingress(target_stream_id='h:parent',
                body='receipt: working',msg={'tell_id':'start-2'},verb='tell') is None
        finally: store.stop()
    asyncio.run(run())

import json
import time
from types import SimpleNamespace

import pytest

from front_desk_digest import DIGEST_TOKEN, WAKE_TOKEN, FrontDeskDigest, HELD_KIND
from outbound_notices import OutboundNoticeQueue
from screen_monitor_principal import ACTOR as MONITOR_ACTOR
from test_context_nudges import _context_harness
from test_nudges import HOST, _iso, _new_store


def _desk(store, target, generation):
    composite=AssistantComposite(store, config=AssistantCompositeConfig(enabled=True,
        name='assistant',stream_id=f'{HOST}:assistant',direct_primary_stream_id=target,
        direct_primary_generation=generation,astra_stream_id=target))
    return composite


@pytest.mark.parametrize('verb,actor,original,body,wakes', [
    ('tell', MONITOR_ACTOR, 'CODEX RESET SIGNAL TEST: synthetic', 'stamped signal', True),
    ('tell', MONITOR_ACTOR, 'CODEX RESET WATCHER FAILURE: synthetic', 'stamped failure', True),
    ('tell', MONITOR_ACTOR, None, 'CODEX RESET SIGNAL TEST: copied', False),
    ('tell', 'other-service', 'CODEX RESET SIGNAL TEST: copied', 'stamped copy', False),
    ('tell', MONITOR_ACTOR, 'ordinary status', 'CODEX RESET SIGNAL TEST: copied', False),
    ('tell', MONITOR_ACTOR, ' CODEX RESET SIGNAL TEST: copied', 'stamped copy', False),
    ('send', MONITOR_ACTOR, 'CODEX RESET SIGNAL TEST: copied', 'stamped copy', False),
])
def test_only_proven_monitor_alert_tells_bypass_digest(verb,actor,original,body,wakes):
    async def run():
        store=Store(':memory:');store.start()
        try:
            desk=_desk(store,'h:desk','g').front_desk_digest
            reply=await desk.ingress(target_stream_id='h:desk',body=body,
                msg={'tell_id':'monitor-alert','from_stream_id':actor,
                     '_wmi_brief_ingress_body':original},verb=verb)
            assert (reply is None) is wakes
            assert len(await desk._rows('h:desk')) == (0 if wakes else 1)
        finally:store.stop()
    asyncio.run(run())


def test_wire_cannot_forge_monitor_alert_provenance(tmp_path):
    from test_assistant_composite_addressing import _run, SEAT_A
    async def check(h):
        text='CODEX RESET SIGNAL TEST: copied'
        reply=(await h.server._dispatch(json.dumps({'type':'tell','to_stream_id':SEAT_A,
            'tell_id':'copied-monitor','from_stream_id':MONITOR_ACTOR,'text':text,
            '_wmi_brief_ingress_body':text})))[0]
        assert reply['delivery_status']=='persisted'
        assert h.inputs_at(SEAT_A)==0 and len(await h.holds())==1
    _run(tmp_path,check,digest=True)


def test_preexisting_monitor_hold_still_recovers_then_folds_without_resend():
    async def run():
        store=Store(':memory:');store.start()
        try:
            desk=_desk(store,'h:desk','g').front_desk_digest
            text='CODEX RESET SIGNAL TEST: retained proof'
            body=f'[from {MONITOR_ACTOR}] [tell:old-proof]\n'+text
            nid=desk._held_id('h:desk','tell','old-proof')
            await store.enqueue_outbound_notice(notice_id=nid,tell_id=nid,kind=HELD_KIND,
                dedupe_key=nid,recipient_stream_id='h:desk',source_stream_id=MONITOR_ACTOR,
                body=body,metadata={'root_generation':'g'})
            reply=await desk.ingress(target_stream_id='h:desk',body=body,
                msg={'tell_id':'old-proof','from_stream_id':MONITOR_ACTOR,
                     '_wmi_brief_ingress_body':text},verb='tell')
            assert reply['front_desk_hold_id']==nid and reply['submission_confirmed'] is False
            assert len(await desk._rows('h:desk'))==1
            await desk.tick(now=time.time()+3601)
            assert not await desk._rows('h:desk')
            pending=await store.list_outbound_notice_ids(force=True)
            assert len(pending)==1
            assert (await store.outbound_notice_for_dedupe(pending[0]))['kind']=='lane_digest'
        finally:store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('body,msg', [
    ('GATE: ready', {}), ('BLOCKER: missing decision', {}),
    ('operator input', {'_auth_context':{'operator_authenticated':True}}),
    ('[notification_answer] answer', {'_outbound_notice_kind':'notification_answer'}),
    ('[child_report_ready] ready', {'_outbound_notice_kind':'report'}),
    ('timed wake', {'_outbound_notice_kind':'wake'}),
    ('native delivery failure', {'_outbound_notice_kind':'spawn_delivery_failed'}),
    ('DOT EMAIL HANDOFF — [email from Dot]', {'_auth_context':{'operator_authenticated':True}}),
    ('[Assistant lane ruling] '+json.dumps({'state':'release_blocked','action':'spawn'}),
        {'_outbound_notice_kind':'assistant_lane_ruling_result'}),
    ('[Assistant lane ruling] '+json.dumps({'state':'revised','action':'spawn'}),
        {'_outbound_notice_kind':'assistant_lane_ruling_result'}),
    ('[Assistant lane ruling] '+json.dumps({'state':'denied','action':'spawn'}),
        {'_outbound_notice_kind':'assistant_lane_ruling_result'}),
])
def test_wake_is_byte_identical_and_alone_while_digest_is_held(body,msg,tmp_path):
    async def run():
        store=Store(str(tmp_path/'store.db'));store.start()
        try:
            h=await _context_harness(store,parent=False)
            target=f'{HOST}:child'
            composite=_desk(store,target,h.sessions.get(target)['session_generation'])
            h.comms.assistant_ingress_policy=composite.suppress_routine_backend_ingress
            h.comms.front_desk_digest=composite.front_desk_digest
            await h.comms.tell({'stream_id':target,'message':'receipt: work','tell_id':'held-start'})
            await h.comms.tell({'stream_id':target,'message':'receipt: done','tell_id':'held-end'})
            assert not h.tmux.pasted
            await h.comms.tell({'stream_id':target,'message':body,'tell_id':'wake',**msg})
            assert h.tmux.pasted==[body]
            assert len(await composite.front_desk_digest._rows(target))==2
            store.stop();store.start()
            await composite.front_desk_digest.tick(now=time.time()+100)
            assert await store.list_outbound_notice_ids(force=True)==[]
            assert len(await composite.front_desk_digest._rows(target))==2
            assert h.tmux.pasted==[body]
        finally:store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["off", "on"])
def test_ordinary_hold_rides_existing_notice_submission(mode, tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", mode)

    async def run():
        store = Store(str(tmp_path / "store.db"))
        store.start()
        try:
            h = await _context_harness(store, parent=False)
            target = f"{HOST}:child"
            composite = _desk(store, target, h.sessions.get(target)["session_generation"])
            digest = composite.front_desk_digest
            h.comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            h.comms.front_desk_digest = digest
            h.comms.ingest = SimpleNamespace(local_host=HOST)
            queue = OutboundNoticeQueue(store, h.comms)
            queue.front_desk_digest = digest
            submissions = []

            async def paste(name, text, **kwargs):
                submissions.append(text)
                if kwargs.get("on_enter"):
                    kwargs["on_enter"](time.monotonic())
                await store.append_session_event(target, {
                    "stream_id": target, "provider": "claude", "kind": "USER",
                    "text": text, "timestamp": _iso(time.time()),
                    "raw": {"jsonl_record_uuid": f"submission-{len(submissions)}"},
                }, identity=f"submission-{len(submissions)}", limit=100)

            monkeypatch.setattr(h.tmux, "paste", paste)
            await h.comms.tell({
                "stream_id": target, "message": "receipt: work ready", "tell_id": "routine",
            })
            assert submissions == []
            await digest.tick()
            notice = await queue.enqueue(
                kind="wake", dedupe_key="immediate", recipient_stream_id=target,
                body="Handle the immediate input first.", tell_id="immediate",
            )
            assert await queue.deliver_now(notice["notice_id"])
            assert len(submissions) == 1
            assert submissions[0].startswith(notice["body"])
            if mode == "on":
                assert "receipt: work ready" in submissions[0]
                await digest.tick(now=time.time() + 3605)
                assert not await store.list_outbound_notice_ids(force=True)
            else:
                assert submissions == [notice["body"]]
                assert len(await digest._rows(target)) == 1
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["off", "on"])
def test_quiet_holds_share_the_oldest_deadline(mode, tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", mode)

    async def run():
        store = Store(str(tmp_path / "store.db"))
        store.start()
        try:
            h = await _context_harness(store, parent=False)
            target = f"{HOST}:child"
            composite = _desk(store, target, h.sessions.get(target)["session_generation"])
            digest = composite.front_desk_digest
            h.comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            h.comms.front_desk_digest = digest
            start = time.time()
            members = []
            for offset, label in [(0, "first"), (20, "second"), (40, "third")]:
                reply = await h.comms.tell({"stream_id": target, "message": f"receipt: {label}",
                                            "tell_id": f"quiet-{label}"})
                member = reply["front_desk_hold_id"]
                members.append(member)
                def stamp(conn):
                    with conn:
                        conn.execute("UPDATE v2_outbound_notices SET created_at=? WHERE notice_id=?",
                                     (_iso(start + offset), member))
                await store.submit(stamp)
                await digest.tick(now=start + offset)
            await digest.tick(now=start + 3599)
            assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
            await digest.tick(now=start + 3600.01)
            due = await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
            assert len(due) == 1
            row = await store.submit(lambda conn: conn.execute(
                "SELECT metadata,body FROM v2_outbound_notices WHERE notice_id=?", (due[0],)
            ).fetchone())
            assert json.loads(row["metadata"])["member_notice_ids"] == members
            assert all(f"receipt: {label}" in row["body"] for label in ("first", "second", "third"))
            await digest.tick(now=start + 3700)
            assert await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True) == due
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("scenario", ["wake", "quiet", "reopen_oversized", "switch_off", "off", "oldest_too_large"])
def test_oversized_holds_keep_the_oldest_fitting_prefix(scenario, tmp_path, monkeypatch):
    import front_desk_digest
    from notification_answer_fixture import fixture

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "off" if scenario == "off" else "on")
    limit = front_desk_digest.CONTEXT_BYTES

    async def run():
        async with fixture(tmp_path, host="fixture-host") as (_, queue, comms, provider, sessions, store):
            target = "fixture-host:v2-test"

            def bind_digest():
                composite = _desk(store, target, sessions.get(target)["session_generation"])
                comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
                comms.front_desk_digest = queue.front_desk_digest = composite.front_desk_digest
                return composite.front_desk_digest

            digest = bind_digest()
            comms.ingest = SimpleNamespace(local_host="fixture-host")
            if scenario == "reopen_oversized":
                monkeypatch.setattr(front_desk_digest, "CONTEXT_BYTES", limit * 2)
            start = time.time()
            member_ids = []
            for offset, label in [(0, "oldest"), (20, "later")]:
                size = 3000 if scenario == "oldest_too_large" and label == "oldest" else 1600
                result = await comms.tell({"stream_id": target, "tell_id": f"hold-{label}",
                                           "message": f"receipt: {label} " + "é" * size})
                member = result["front_desk_hold_id"]
                member_ids.append(member)

                def stamp(conn):
                    with conn:
                        conn.execute("UPDATE v2_outbound_notices SET created_at=? WHERE notice_id=?",
                                     (_iso(start + offset), member))

                await store.submit(stamp)
                await digest.tick(now=start + offset)

            original_rows = await digest._rows(target)
            batch_id = next(iter(digest.offers), None)
            if scenario in {"reopen_oversized", "switch_off"}:
                monkeypatch.setattr(front_desk_digest, "CONTEXT_BYTES", limit)
                if scenario == "switch_off":
                    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "off")
                    assert digest.offers[batch_id]["metadata"]["member_notice_ids"] == member_ids[:1]
                store.stop()
                store.start()
                digest = bind_digest()
                await digest.tick(now=start + 21)
                assert list(digest.offers) == ([batch_id] if scenario == "reopen_oversized" else [])

            attaches = scenario in {"wake", "reopen_oversized"}
            if scenario != "quiet":
                await queue.enqueue(kind="wake", dedupe_key="wake", recipient_stream_id=target,
                                    body="Handle the immediate input first.", tell_id="wake")
                assert await queue.deliver_now("wake")
                assert len(provider.pastes) == 1
                assert ("receipt: oldest" in provider.pastes[0]) == attaches
                assert "receipt: later" not in provider.pastes[0]
            if attaches:
                await digest.tick(now=start + 3600.01)
                settled = await store.outbound_notice_for_dedupe(batch_id)
                assert settled["delivered_at"] is not None
                metadata = json.loads(settled["metadata"])
                assert metadata["member_notice_ids"] == member_ids[:1]
                assert metadata["delivery_path"] == "genuine_wake" and metadata["proof_event_id"]
                assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
                await digest.tick(now=start + 3620.01)
            else:
                await digest.tick(now=start + 3600.01)

            due, = await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
            expected = member_ids[1:] if attaches else member_ids
            deadline = await store.outbound_notice_for_dedupe(due)
            assert json.loads(deadline["metadata"])["member_notice_ids"] == expected
            assert deadline["body"] == digest._block(original_rows[1:] if attaches else original_rows, due)
            assert await queue.deliver_now(due)
            assert "receipt: later" in provider.pastes[-1]
            assert ("receipt: oldest" in provider.pastes[-1]) != attaches
            await digest.tick(now=start + 3700)
            assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)

    asyncio.run(run())


@pytest.mark.parametrize("scenario", [
    "timer_first", "trigger_first", "late_after_reopen", "formatter_fault", "not_started", "working",
])
def test_next_wake_reservation_keeps_one_owner(scenario, tmp_path, monkeypatch, caplog):
    from notification_answer_fixture import fixture
    from sessions import VerbError

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")
    caplog.set_level("INFO", logger="chat_streamd_v2.front_desk_digest")

    async def run():
        async with fixture(tmp_path, host="fixture-host") as (_, queue, comms, provider, sessions, store):
            target = "fixture-host:v2-test"
            generation = sessions.get(target)["session_generation"]

            def wire(bound=target, bound_generation=generation):
                composite = _desk(store, bound, bound_generation)
                comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
                comms.front_desk_digest = queue.front_desk_digest = composite.front_desk_digest
                comms.ingest = SimpleNamespace(local_host="fixture-host")
                return composite.front_desk_digest

            digest = wire()
            await comms.tell({"stream_id": target, "message": "receipt: retained", "tell_id": "held"})
            await digest.tick()
            batch_id = next(iter(digest.offers))
            assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
            await queue.enqueue(kind="wake", dedupe_key="trigger", recipient_stream_id=target,
                                body="Immediate input.", tell_id="trigger")
            original_paste = provider.paste
            due = time.time() + 3605
            if scenario == "timer_first":
                await digest.tick(now=due)
            elif scenario == "working":
                sessions.apply_live(target, working=True)
            elif scenario == "formatter_fault":
                digest.offers[batch_id]["body"] = "\x1b"
            elif scenario == "not_started":
                async def refuse(_name, _text):
                    raise VerbError("test_refusal", "input did not start", phase="not_started")
                provider.paste = refuse
            elif scenario == "late_after_reopen":
                async def paste_unobserved(_name, text):
                    provider.pastes.append(text)
                provider.paste = paste_unobserved

            if scenario == "trigger_first":
                provider.pause_before = True
                trigger = asyncio.create_task(queue.deliver_now("trigger"))
                try:
                    await asyncio.wait_for(provider.entered.wait(), timeout=2)
                    await digest.tick(now=due)
                    assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
                finally:
                    provider.release.set()
                delivered = await trigger
            else:
                delivered = await queue.deliver_now("trigger")
            provider.paste = original_paste
            assert delivered is (scenario not in {"late_after_reopen", "not_started"})

            if scenario in {"trigger_first", "late_after_reopen"}:
                assert len(provider.pastes) == 1 and "receipt: retained" in provider.pastes[0]
                if scenario == "late_after_reopen":
                    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "off")
                    store.stop()
                    store.start()
                    await sessions.open("fixture-host", "replacement", provider="codex", pane_status="pane_alive")
                    replacement = "fixture-host:replacement"
                    digest = wire(replacement, sessions.get(replacement)["session_generation"])
                    await digest.tick(now=due)
                    assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
                    await provider.user(provider.pastes[0])
                await digest.tick(now=due)
                row = await store.outbound_notice_for_dedupe(batch_id)
                assert row["delivered_at"]
                assert row["recipient_stream_id"] == target
                assert json.loads(row["metadata"])["delivery_path"] == "genuine_wake"
                assert len(provider.pastes) == 1
                facts = [json.loads(message.split(" event=", 1)[1]) for message in caplog.messages
                         if message.startswith("subsystem=front_desk_digest event=")]
                lifecycle = [fact for fact in facts if fact["id"] == batch_id]
                assert [fact["disposition"] for fact in lifecycle] == ["reserved", "attached", "settled"]
                assert all(fact["member_ids"] == lifecycle[0]["member_ids"] for fact in lifecycle)
                assert all(fact["generation"] == generation for fact in lifecycle)
                assert lifecycle[1]["receipt_id"] == lifecycle[2]["receipt_id"] == "trigger"
                assert lifecycle[1]["trigger_id"] == lifecycle[2]["trigger_id"]
                assert lifecycle[2]["proof_event_id"]
                assert lifecycle[2]["late_proof"]
            else:
                if provider.pastes:
                    assert "receipt: retained" not in provider.pastes[0]
                await digest.tick(now=due)
                assert await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True) == [batch_id]
                assert await queue.deliver_now(batch_id)
                assert "receipt: retained" in provider.pastes[-1]
                assert len([text for text in provider.pastes if "receipt: retained" in text]) == 1
                assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)

    asyncio.run(run())


@pytest.mark.parametrize("wrong_owner", [False, True], ids=["bound", "wrong-owner"])
def test_attached_send_settles_from_the_stamped_native_input(tmp_path, monkeypatch, wrong_owner):
    from codex_rollout_norm import normalize_codex_rollout_record
    from ingest import append_ingested_event
    from notification_answer_fixture import fixture
    from submission_events import provider_text_digest
    from v2_runtime import iso_now

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")
    monkeypatch.setattr("comms.SUBMISSION_EVIDENCE_TIMEOUT_S", 0.05)

    async def run():
        async with fixture(tmp_path, host="fixture-host") as (_, _, comms, provider, sessions, store):
            target = "fixture-host:v2-test"
            composite = _desk(store, target, sessions.get(target)["session_generation"])
            digest = comms.front_desk_digest = composite.front_desk_digest
            comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            comms.ingest = SimpleNamespace(local_host="fixture-host",
                generation_of=lambda row: row["session_generation"], hint=lambda *_: False)
            trigger = "Check the queue."
            request = "send-front-desk-trigger"
            await comms.tell({"stream_id": target, "message": "receipt: held work", "tell_id": "held"})
            await digest.tick()
            batch_id, = digest.offers
            event_id = None

            async def discard(_frame):
                pass

            async def ingest(wire):
                nonlocal event_id
                event, = normalize_codex_rollout_record({
                    "type": "response_item", "timestamp": iso_now(),
                    "payload": {"type": "message", "id": "native-trigger", "role": "user",
                                "content": [{"type": "input_text", "text": wire}]}},
                    host="fixture-host", session_name="v2-test", session_id="native-session")
                if wrong_owner:
                    wrong = await store.append_send_receipt(
                        to_stream_id=target, request_id="send-some-other-input", receipt_id="receipt-other",
                        state="accepted", wire_text=wire, display_text=trigger,
                        attachments=[], delivery="accepted", submission_confirmed=False)
                    event.update(request_id=wrong["request_id"], receipt_id=wrong["receipt_id"])
                event_id = await append_ingested_event(store, discard, event, recent_limit=100)

            provider.user = ingest
            original_paste = provider.paste

            async def paste(name, text, *, on_enter=None):
                if on_enter is not None:
                    on_enter(time.monotonic())
                await original_paste(name, text)

            provider.paste = paste
            result = await comms.send({"stream_id": target, "text": trigger, "request_id": request,
                                       "_auth_context": {"operator_authenticated": True}})
            wire, = provider.pastes
            assert wire.startswith(trigger) and "receipt: held work" in wire
            event = await store.submit(lambda conn: json.loads(conn.execute(
                "SELECT event_json FROM session_event_tail WHERE event_id=?", (event_id,)).fetchone()[0]))
            assert event["text"] == trigger
            assert event["provider_text_digest"] == provider_text_digest(wire)
            assert event["receipt_id"] == ("receipt-other" if wrong_owner else result["receipt_id"])

            monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "off")
            await digest.tick(now=time.time() + 3605)
            batch = await store.outbound_notice_for_dedupe(batch_id)
            assert bool(batch["delivered_at"]) is not wrong_owner
            assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
            if not wrong_owner:
                metadata = json.loads(batch["metadata"])
                assert metadata["delivery_path"] == "genuine_wake"
                assert metadata["proof_event_id"] == event_id
                assert metadata["trigger_receipt_id"] == result["receipt_id"]

    asyncio.run(run())


@pytest.mark.parametrize("case", ["carrier_proven", "proven_then_closed", "closed_seat", "unproven",
                                  "typed_trigger_text"])
def test_attempted_digest_follows_its_carrier(tmp_path, monkeypatch, case):
    import front_desk_digest
    from codex_rollout_norm import normalize_codex_rollout_record
    from ingest import append_ingested_event
    from notification_answer_fixture import fixture
    from v2_runtime import iso_now

    # Read at run time so the base code fails on the asserted outcome, not on import.
    grace = getattr(front_desk_digest, "UNPROVED_CARRIER_GRACE_S", 3600.0)

    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")
    monkeypatch.setattr("comms.SUBMISSION_EVIDENCE_TIMEOUT_S", 0.05)

    async def run():
        async with fixture(tmp_path, host="fixture-host") as (_, _, comms, provider, sessions, store):
            target = "fixture-host:v2-test"
            composite = _desk(store, target, sessions.get(target)["session_generation"])
            digest = comms.front_desk_digest = composite.front_desk_digest
            comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            comms.ingest = SimpleNamespace(local_host="fixture-host",
                generation_of=lambda row: row["session_generation"], hint=lambda *_: False)
            await comms.tell({"stream_id": target, "message": "receipt: held work", "tell_id": "held"})
            await digest.tick()
            batch_id, = digest.offers

            async def no_native_input(_wire):
                pass

            async def paste(name, text, *, on_enter=None):
                if on_enter is not None:
                    on_enter(time.monotonic())
                provider.pastes.append(text)

            provider.user, provider.paste = no_native_input, paste
            trigger = "yes" if case == "typed_trigger_text" else "Check the queue."
            await comms.send({"stream_id": target, "text": trigger, "request_id": "send-trigger",
                              "_auth_context": {"operator_authenticated": True}})
            deadline = json.loads((await store.outbound_notice_for_dedupe(batch_id))["metadata"])["deadline"]
            carrier_proof = None
            if case in {"carrier_proven", "proven_then_closed"}:
                carrier_proof = await store.submit(lambda conn: conn.execute(
                    "SELECT max(event_id) FROM session_event_tail WHERE stream_id=?", (target,)).fetchone()[0] or 7)
                attempts = FrontDeskDigest._attempts
                monkeypatch.setattr(FrontDeskDigest, "_attempts", staticmethod(lambda conn, earliest: {
                    nid: [dict(a, proof_state="proven", proof_event_id=carrier_proof) for a in found]
                    for nid, found in attempts(conn, earliest).items()}))
            if case == "typed_trigger_text":
                # The operator later types the same bare text natively, with no request id.
                async def discard(_frame):
                    pass
                event, = normalize_codex_rollout_record({
                    'type': 'response_item', 'timestamp': iso_now(),
                    'payload': {'type': 'message', 'id': 'typed-user', 'role': 'user',
                                'content': [{'type': 'input_text', 'text': trigger}]}},
                    host='fixture-host', session_name='v2-test', session_id='typed-transcript')
                await append_ingested_event(store, discard, event, recent_limit=100)
            if case in {"closed_seat", "proven_then_closed"}:
                def close(conn):
                    with conn:
                        conn.execute("UPDATE sessions SET status='closed' "
                                     "WHERE host='fixture-host' AND session_name='v2-test'")
                await store.submit(close)
            proofs = []
            real = FrontDeskDigest._recipient_proof
            monkeypatch.setattr(FrontDeskDigest, "_recipient_proof", staticmethod(
                lambda conn, attempt: proofs.append(attempt) or real(conn, attempt)))

            async def batch_at(now):
                await digest.tick(now=now)
                return await store.outbound_notice_for_dedupe(batch_id)

            if case in {"unproven", "typed_trigger_text"}:
                held = await batch_at(deadline + grace - 1)
                assert held["terminal_at"] is None and held["delivered_at"] is None and proofs
            batch = await batch_at(deadline + grace)
            member_id, = json.loads(batch["metadata"])["member_notice_ids"]
            member = await store.submit(lambda conn: dict(conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE notice_id=?", (member_id,)).fetchone()))
            if case in {"carrier_proven", "proven_then_closed"}:
                # A carrier proven in its original binding was delivered, even once that seat closed.
                assert batch["delivered_at"] and batch["terminal_at"] is None, batch["terminal_reason"]
                assert json.loads(batch["metadata"])["proof_event_id"] == carrier_proof
                assert member["delivered_at"]
            else:
                assert batch["delivered_at"] is None
                assert batch["terminal_reason"] == {"closed_seat": "superseded_binding",
                                                    "unproven": "unconfirmed_after_bound",
                                                    "typed_trigger_text": "unconfirmed_after_bound"}[case]
                assert member["terminal_reason"] == "folded_into_digest" and member["delivered_at"] is None
            scanned = len(proofs)
            await batch_at(deadline + 2 * grace)
            assert len(proofs) == scanned

    asyncio.run(run())


def test_delivery_does_not_claim_lane_from_a_previous_membership(tmp_path):
    async def run():
        store = Store(str(tmp_path / "store.db"))
        store.start()
        try:
            sender, target = "fixture:sender", "fixture:desk"
            item = "spec_fixture__lane_attribution"
            digest = _desk(store, target, "desk-generation").front_desk_digest
            digest.sessions = lambda: {sender: {"assigned_spec_id": item, "session_generation": "current"}}

            async def add_lane(lane_id):
                def insert(conn):
                    with conn:
                        conn.execute("INSERT OR IGNORE INTO v2_work_index_state VALUES (1,?)",
                                     (json.dumps({"available": True}),))
                        conn.execute("INSERT INTO v2_assistant_composite_lanes "
                                     "(lane_id,stream_id,phase,created_at,updated_at,work_state,members_json) "
                                     "VALUES (?,?,'execution',?,?,'active',?)",
                                     (lane_id, "fixture:assistant", _iso(time.time()), _iso(time.time()),
                                      json.dumps([item])))
                await store.submit(insert)

            def fact(generation):
                return digest.delivery(target, {"_auth_context": {
                    "token_verified": True, "stream_id": sender, "session_generation": generation,
                }}, "tell", "sample")

            await add_lane("first")
            await digest.tick()
            initial = fact("current")
            await add_lane("second")
            before_next_tick = fact("current")
            assert before_next_tick["lane"] is None
            await digest.tick()
            for observed in (initial, before_next_tick, fact("current")):
                assert observed["work_item"] == item
                assert observed["lane"] is None
                assert observed["attribution_basis"] == "unknown"
                assert observed["attribution_reason"] == "current_membership_unverified"
            stale = fact("stale")
            assert stale["work_item"] is None and stale["lane"] is None
            assert stale["attribution_reason"] == "no_current_authenticated_assignment"
        finally:
            store.stop()

    asyncio.run(run())


def test_delivery_vocabulary_uses_the_same_subject_after_terminal_failure(tmp_path, monkeypatch, caplog):
    from notification_answer_fixture import fixture

    monkeypatch.setenv("PENTACLE_FRONT_DESK_DIGEST_S", "0")
    caplog.set_level("INFO", logger="chat_streamd_v2.front_desk_digest")

    async def run():
        async with fixture(tmp_path, host="fixture-host") as (_, queue, comms, _, sessions, store):
            target = "fixture-host:v2-test"
            composite = _desk(store, target, sessions.get(target)["session_generation"])
            digest = composite.front_desk_digest
            comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            comms.front_desk_digest = queue.front_desk_digest = digest
            dropped = {"stream_id": target, "message": "context_advisory: other seat", "tell_id": "drop"}
            first = await comms.tell(dropped)
            assert (await comms.tell(dropped))["duplicate"] is True
            decision = (await store.get_tell_delivery(first["tell_id"]))["delivery"]["front_desk_delivery"]
            assert decision["id"] != first["tell_id"] and decision["timing"] == "dropped"
            await comms.tell({"stream_id": target, "message": "receipt: metadata", "tell_id": "held"})
            await digest.tick()
            batch_id, = await store.list_outbound_notice_ids(kinds={"lane_digest"})
            for expected in ("retry", "terminal"):
                row = await store.claim_outbound_notice(batch_id, owner=queue.owner, lease_s=5, force=True)
                assert await queue._retry(row, "test definitive transport failure", "inspect") == expected
                saved = await store.outbound_notice_for_dedupe(batch_id)
                meta = json.loads(saved["metadata"])
                assert (meta["event_kind"], meta["event_detail"]) == (
                    ("delivery", "next_wake") if expected == "retry" else ("failure", "delivery"))
            await queue._terminal(row, "test duplicate outcome", "inspect", undeliverable=True)
            facts = [json.loads(record.getMessage().split(" event=", 1)[1])
                     for record in caplog.records if " event=" in record.getMessage()]
            assert [fact["id"] for fact in facts if fact["disposition"] == "drop"] == [decision["id"]]
            assert [fact["id"] for fact in facts if fact["disposition"] == "failure"] == [batch_id]
            assert not await store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)

    asyncio.run(run())


@pytest.mark.parametrize('body,msg,dropped',[
    ('progress: begin',{},False),('progress: done',{},False),('receipt: landed',{},False),
    ('concur: proceed',{},False),('child inactivity threshold',{'_outbound_notice_kind':'watch'},False),
    ('tree idle',{'_outbound_notice_kind':'tree_idle'},True),
    ('context_advisory: h:child crossed threshold',{},True),
    ('[Assistant lane ruling] '+json.dumps({'state':'done','action':'spawn','conditions':None}),
        {'_outbound_notice_kind':'assistant_lane_ruling_result'},True),
])
def test_digest_or_dropped_class_never_submits_immediately(body,msg,dropped):
    async def run():
        store=Store(':memory:');store.start()
        try:
            desk=_desk(store,'h:desk','g').front_desk_digest
            reply=await desk.ingress(target_stream_id='h:desk',body=body,
                msg={'tell_id':'held',**msg},verb='tell')
            assert reply['delivery_status']=='persisted'
            assert len(await desk._rows('h:desk'))==(0 if dropped else 1)
            assert await store.list_outbound_notice_ids(force=True)==[]
        finally:store.stop()
    asyncio.run(run())


def test_deadline_anchored_to_oldest_restart_safe_no_empty_digest(tmp_path,monkeypatch):
    async def run():
        store=Store(str(tmp_path/'store.db'));store.start()
        try:
            desk=_desk(store,'h:desk','g').front_desk_digest
            async def hold(identity,stamp):
                await desk.ingress(target_stream_id='h:desk',body='receipt: '+identity,
                    msg={'tell_id':identity},verb='tell')
                await store.submit(lambda conn: (conn.execute('UPDATE v2_outbound_notices SET created_at=? WHERE body=?',
                    (_iso(stamp),'receipt: '+identity)),conn.commit()))
            await desk.tick(now=10000)
            assert not await store.list_outbound_notice_ids(force=True)
            await hold('first',1000);await hold('second',4500)
            await desk.tick(now=4599)
            assert not await store.list_outbound_notice_ids(force=True)
            store.stop();store.start()
            await desk.tick(now=4600)
            ids=await store.list_outbound_notice_ids(force=True)
            assert len(ids)==1
            row=await store.outbound_notice_for_dedupe(ids[0])
            assert row['kind']=='lane_digest'
            assert 'receipt: first' in row['body'] and 'receipt: second' in row['body']
            await desk.tick(now=9000)
            assert await store.list_outbound_notice_ids(force=True)==ids
        finally:store.stop()
    asyncio.run(run())


def test_successful_spawn_ruling_emits_no_frontdesk_notice_but_others_do():
    from assistant_lane_rulings import AssistantLaneRulings
    async def run():
        store=Store(':memory:');store.start()
        try:
            server=SimpleNamespace(store=store,assistant_composite=_desk(store,'h:desk','g'))
            rulings=AssistantLaneRulings(server)
            request={'ruling_request_id':'r1','requester_stream_id':'h:desk','requester_generation':'g',
                'authority_stream_id':'h:advisor','state':'done','action':'spawn','conditions':None,
                'target_stream_id':'h:child','ruling':'approve','reason':'okay','outcome_json':'{}'}
            await rulings._result_notice(request)
            assert not await store.list_outbound_notice_ids(force=True)
            for state in ['release_blocked','revised','denied']:
                await rulings._result_notice({**request,'ruling_request_id':state,'state':state})
            await rulings._result_notice({**request,'ruling_request_id':'other-parent','requester_stream_id':'h:other'})
            assert len(await store.list_outbound_notice_ids(force=True))==4
        finally:store.stop()
    asyncio.run(run())


async def service_origin(store, event_id):
    """Read the original provider input, before projection removes any held context."""
    from tell_proof import input_origin

    def read(conn):
        raw, = conn.execute("SELECT event_json FROM session_event_tail WHERE event_id=?", (event_id,)).fetchone()
        return input_origin(conn, json.loads(raw), event_id)

    origin = await store.submit(read)
    assert origin["verified"] and origin["kind"] == "service"
    return origin


def test_notification_answer_with_held_items_preserves_trusted_envelope(tmp_path, monkeypatch):
    _notification_answer_with_held_items(tmp_path, monkeypatch, "off")


@pytest.mark.parametrize("mode", ["observe", "on"])
def test_notification_answer_on_next_wake(tmp_path, monkeypatch, mode):
    _notification_answer_with_held_items(tmp_path, monkeypatch, mode)


def _notification_answer_with_held_items(tmp_path, monkeypatch, mode):
    from notification_answer_fixture import fixture
    from test_notify_answer_resolution import _seed_live_shaped_question
    from message_envelopes import match_message_envelope
    from test_thread_filing import filed_entries, initialize_start
    from thread_filing import ThreadLedgerFiling
    from thread_ledger import ThreadLedger
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", mode)
    async def run():
        async with fixture(tmp_path,host='fixture-host') as (notify,queue,comms,provider,sessions,store):
            target='fixture-host:v2-test'
            composite=_desk(store,target,sessions.get(target)['session_generation'])
            comms.assistant_ingress_policy=composite.suppress_routine_backend_ingress
            comms.front_desk_digest=composite.front_desk_digest
            queue.front_desk_digest=composite.front_desk_digest
            comms.ingest=SimpleNamespace(local_host='fixture-host')
            ledger = ThreadLedger(store, composite)
            ledger.questions_path = tmp_path / "notifications.db"
            await ledger.initialize()
            await ledger.write(initialize_start)
            queue.thread_filing = ThreadLedgerFiling(ledger)
            await comms.tell({'stream_id':target,'message':'receipt: finished','tell_id':'held-end'})
            await composite.front_desk_digest.tick()
            question=await _seed_live_shaped_question(notify,producer_stream_id=target,question_id='q-digest-answer')
            await notify.notification({'type':'notification.resolve','request_id':'digest-answer',
                'notification_id':question['notification_id'],'action_kind':'yes_no','choice':True,
                'selections':['approve'],'_auth_context':{'operator_authenticated':True}})
            assert await queue.drain_once(force=True)==1
            assert len(provider.pastes)==1
            tail=await store.fetch_session_event_tail(target,limit=500)
            answer=next(e for e in tail if e['kind']=='USER' and '[notification.answer]' in e.get('text',''))
            assert answer.get('raw',{}).get('daemon_notice',{}).get('kind')=='notification_answer'
            assert match_message_envelope(answer['text'])['kind']=='notification_answer'
            if mode == 'on':
                assert provider.pastes[0].startswith(answer['text'])
                assert 'receipt: finished' in provider.pastes[0]
                origin = await service_origin(store, answer["daemon_seq"])
                assert origin["front_desk_trigger"] == answer["text"]
                await composite.front_desk_digest.tick()
                assert not await composite.front_desk_digest._rows(target)
            else:
                assert provider.pastes == [answer['text']]
                assert len(await composite.front_desk_digest._rows(target)) == 1
            await queue.thread_filing.tick()
            filed = await store.read_feature(lambda conn: filed_entries(conn, "answer"))
            assert len(filed) == 1
            await queue.thread_filing.tick()
            assert await store.read_feature(lambda conn: filed_entries(conn, "answer")) == filed
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["off", None])
def test_due_digest_uses_one_normal_outbound_submission_and_never_repeats(tmp_path,monkeypatch,mode):
    if mode is None:
        monkeypatch.delenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", raising=False)
    else:
        monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", mode)
    from notification_answer_fixture import fixture
    from message_envelopes import match_message_envelope
    from watch_wake import WatchWake
    async def run():
        async with fixture(tmp_path,host='fixture-host') as (_notify,queue,comms,provider,sessions,store):
            target='fixture-host:v2-test'
            composite=_desk(store,target,sessions.get(target)['session_generation'])
            comms.assistant_ingress_policy=composite.suppress_routine_backend_ingress
            comms.front_desk_digest=composite.front_desk_digest
            queue.front_desk_digest=composite.front_desk_digest
            # The inherited lane-digest switch must not disable the new deadline.
            monkeypatch.setenv('PENTACLE_LANE_DIGEST_S','0')
            sessions.apply_live(target,online=True,pane_status='pane_alive')
            await store.update_session('fixture-host','v2-test',pane_status='pane_alive')
            WatchWake(store,sessions,queue,root_binding=composite.front_desk_digest.binding)
            await comms.tell({'stream_id':target,'message':'receipt: work','tell_id':'held-start'})
            await comms.tell({'stream_id':target,'message':'receipt: done','tell_id':'held-end'})
            assert await queue.drain_once(force=True)==0 and provider.pastes==[]
            if mode == "off":
                monkeypatch.setenv('PENTACLE_FRONT_DESK_DIGEST_S','0')
            else:
                # A reserved wake keeps the absolute deadline saved at first receipt.
                digest = composite.front_desk_digest
                await digest.tick(now=next(iter(digest.offers.values()))["deadline"])
            assert await queue.drain_once(force=True)==1
            assert len(provider.pastes)==1
            envelope=match_message_envelope(provider.pastes[0])
            assert envelope['kind']=='lane_digest' and len(envelope['lanes'])==2
            assert await queue.drain_once(force=True)==0
            assert len(provider.pastes)==1
    asyncio.run(run())


def test_other_assistant_keeps_original_ingress_behavior():
    async def run():
        store=Store(':memory:');store.start()
        try:
            composite=AssistantComposite(store,config=AssistantCompositeConfig(enabled=True,name='daff',
                stream_id='h:daff',direct_primary_stream_id='h:desk',direct_primary_generation='g'))
            assert await composite.suppress_routine_backend_ingress(target_stream_id='h:desk',
                body='START: begin',msg={'tell_id':'start'},verb='tell') is None
        finally:store.stop()
    asyncio.run(run())


def test_operator_send_stays_alone_and_peer_send_is_held(tmp_path):
    from ingest import append_ingested_event
    from notification_answer_fixture import fixture
    from v2_runtime import iso_now

    async def run():
        async with fixture(tmp_path,host='fixture-host') as (_notify,_queue,comms,provider,sessions,store):
            target='fixture-host:v2-test'
            async def discard(_frame):
                pass

            async def user(text):
                await append_ingested_event(store, discard, {
                    "kind": "USER", "stream_id": target, "provider": "codex", "text": text,
                    "timestamp": iso_now(), "raw": {"record_id": f"front-desk-{len(provider.pastes)}"},
                }, recent_limit=500)

            provider.user = user
            composite=_desk(store,target,sessions.get(target)['session_generation'])
            comms.front_desk_digest=composite.front_desk_digest
            first=await comms.send({'stream_id':target,'text':'START: peer','request_id':'peer-send'})
            assert first['delivery']=='persisted' and provider.pastes==[]
            await user('START: peer')
            again=await comms.send({'stream_id':target,'text':'START: peer','request_id':'peer-send'})
            assert again['delivery']=='persisted' and len(await composite.front_desk_digest._rows(target))==1
            assert not (await store.get_send_receipt(target, 'peer-send'))["submission_confirmed"]
            result=await comms.send({'stream_id':target,'text':'operator command','request_id':'operator-send',
                '_auth_context':{'operator_authenticated':True}})
            assert result['delivery']=='landed' and provider.pastes==['operator command']
            assert len(await composite.front_desk_digest._rows(target))==1
    asyncio.run(run())


def test_held_sends_preserve_rotated_request_dedupe_and_correlated_receipts(tmp_path):
    from notification_answer_fixture import fixture
    async def run():
        async with fixture(tmp_path,host='fixture-host') as (_notify,_queue,comms,provider,sessions,store):
            target='fixture-host:v2-test'
            composite=_desk(store,target,sessions.get(target)['session_generation'])
            comms.front_desk_digest=composite.front_desk_digest
            common={'stream_id':target,'text':'START: one logical send','optimistic_id':'stable-optimistic'}
            await comms.send({**common,'request_id':'r1'})
            retry=await comms.send({**common,'request_id':'r2'})
            assert len(await composite.front_desk_digest._rows(target))==1
            assert retry['coalesced'] is True and retry['delivery']=='persisted'
            delivery_ids = []
            for request in ['r1','r2']:
                rows=await store.submit(lambda conn, request=request: [dict(r) for r in conn.execute(
                    'SELECT * FROM v2_send_receipts WHERE request_id=? ORDER BY rowid',(request,))])
                assert rows and rows[-1]['delivery']=='persisted'
                delivery_ids.append(json.loads(rows[-1]['meta_json'])['_front_desk_delivery']['id'])
                public = await store.get_send_receipt(target, request)
                assert '_front_desk_delivery' not in (public.get('meta') or {})
            assert delivery_ids[0] == delivery_ids[1]
            assert provider.pastes==[]
            # The existing 60-second identity window still admits a new send.
            await store.submit(lambda conn: (conn.execute('UPDATE v2_send_receipts SET created_at=?',
                ('2000-01-01T00:00:00Z',)),conn.commit()))
            await comms.send({**common,'request_id':'r3'})
            assert len(await composite.front_desk_digest._rows(target))==2
            assert provider.pastes==[]
    asyncio.run(run())


def _production_dispatcher(comms):
    """Execute main's exact closure with only its transport dependency replaced."""
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).parents[1] / 'main.py').read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                and n.name == '_dispatch_assistant_route')
    from send_metadata import voice_context_from_route, voice_context_dispatch_block
    from voice_answers import dispatch_block
    namespace = {'comms': comms, 'store': comms.store, 'json': json, 'primary_stream': 'fixture-host:assistant',
                 'voice_context_from_route': voice_context_from_route,
                 'voice_context_dispatch_block': voice_context_dispatch_block,
                 'voice_answers_dispatch_block': dispatch_block}
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'main.py', 'exec'), namespace)
    return namespace[node.name]


def test_canonical_composite_dispatch_reaches_front_desk_end_to_end(tmp_path, monkeypatch):
    _canonical_composite_dispatch(tmp_path, monkeypatch, "off")


def test_canonical_composite_dispatch_carries_held_items(tmp_path, monkeypatch):
    _canonical_composite_dispatch(tmp_path, monkeypatch, "on")


def test_dispatch_carried_digest_settles_from_its_trigger(tmp_path, monkeypatch):
    _canonical_composite_dispatch(tmp_path, monkeypatch, "on", settle=True)


def test_dispatch_carried_digest_settles_after_its_seat_closes(tmp_path, monkeypatch):
    _canonical_composite_dispatch(tmp_path, monkeypatch, "on", settle="closed")


def _canonical_composite_dispatch(tmp_path, monkeypatch, mode, settle=False):
    from notification_answer_fixture import fixture
    from server import Server
    from main import assemble_server
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", mode)
    async def run():
        async with fixture(tmp_path, host='fixture-host') as (_notify, _queue, comms, provider, sessions, store):
            target = 'fixture-host:v2-test'
            generation = sessions.get(target)['session_generation']
            await store.update_session('fixture-host', 'v2-test', pane_pid='4242')
            composite = AssistantComposite(store, config=AssistantCompositeConfig(
                enabled=True, name='assistant', stream_id='fixture-host:assistant',
                direct_primary_stream_id=target, direct_primary_generation=generation),
                dispatch=_production_dispatcher(comms))
            comms.front_desk_digest = composite.front_desk_digest
            comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            server = assemble_server(store=store, sessions=sessions, comms=comms, local_host='fixture-host')
            server.assistant_composite = composite
            await composite.ensure_projection()
            from codex_rollout_norm import normalize_codex_rollout_record
            from v2_runtime import iso_now
            async def ingest(role, text, identity):
                event = normalize_codex_rollout_record({
                    'type':'response_item', 'timestamp':iso_now(),
                    'payload':{'type':'message', 'id':identity, 'role':role,
                        'phase':'final_answer' if role == 'assistant' else 'commentary',
                        'content':[{'type':'output_text' if role == 'assistant' else 'input_text',
                                    'text':text}]}},
                    host='fixture-host', session_name='v2-test', session_id='dispatch-transcript')[0]
                inserted = await store.append_session_events_lifecycle_cas([
                    {'stream_id':target, 'event':event, 'identity':identity,
                     'lifecycle':await store.fetch_open_session_lifecycle(target, pane_pid='4242')}], limit=100)
                assert inserted and isinstance(inserted[0], int)
                return inserted[0]
            # The provider counterpart emits the real normalized USER shape so
            # the mirror can correlate the eventual final to this dispatch.
            async def user(text):
                if settle:
                    # Production intake projects the attached input to its trigger.
                    from ingest import append_ingested_event

                    async def discard(_frame):
                        pass
                    event, = normalize_codex_rollout_record({
                        'type':'response_item', 'timestamp':iso_now(),
                        'payload':{'type':'message', 'id':'dispatch-user', 'role':'user',
                                   'content':[{'type':'input_text', 'text':text}]}},
                        host='fixture-host', session_name='v2-test', session_id='dispatch-transcript')
                    await append_ingested_event(store, discard, event, recent_limit=100)
                    return
                await ingest('user', text, 'dispatch-user')
            provider.user = user
            try:
                if mode == "on":
                    comms.ingest = SimpleNamespace(local_host='fixture-host',
                        generation_of=lambda row: row['session_generation'], hint=lambda *_: False)
                    original_paste = provider.paste

                    async def paste(name, text, *, on_enter=None):
                        if on_enter is not None:
                            on_enter(time.monotonic())
                        await original_paste(name, text)

                    provider.paste = paste
                    await comms.tell({'stream_id': target, 'message': 'receipt: candidate ready',
                                      'tell_id': 'held-member'})
                    await composite.front_desk_digest.tick()
                    batch_id, = composite.front_desk_digest.offers
                await server._on_send({'stream_id':'fixture-host:assistant', 'text':'Original operator question',
                    'msg_id':'logical-direct', 'request_id':'transport-direct',
                    '_auth_context':{'operator_authenticated':True, 'operator_principal':'operator:fixture'}})
                for _ in range(100):
                    route = await store.get_assistant_composite_route(
                        stream_id='fixture-host:assistant', input_identity='logical-direct')
                    if route and route['dispatch_id'] and route['delivery_state'] not in {'pending', 'intent', 'queued'}:
                        break
                    await asyncio.sleep(.01)
                envelope = json.loads(route['route_json'])['direct_envelope']
                assert len(provider.pastes) == 1
                submission = provider.pastes[0]
                if mode == "on":
                    assert submission.startswith(envelope['wire_body'])
                    assert 'receipt: candidate ready' in submission
                    tail = await store.fetch_session_event_tail(target, limit=50)
                    source = next(event for event in tail if event['kind'] == 'USER')
                    assert source['raw']['input_provenance']['kind'] == 'operator'
                    if settle:
                        # Ingest keeps only the trigger, not the held tail; the
                        # dispatch's native USER event is still the proof.
                        assert source['text'] == envelope['wire_body'] != submission
                        if settle == 'closed':
                            def close(conn):
                                with conn:
                                    conn.execute("UPDATE sessions SET status='closed' "
                                                 "WHERE host='fixture-host' AND session_name='v2-test'")
                            await store.submit(close)
                        proofs = []
                        real = FrontDeskDigest._recipient_proof
                        monkeypatch.setattr(FrontDeskDigest, '_recipient_proof', staticmethod(
                            lambda conn, attempt: proofs.append(attempt) or real(conn, attempt)))
                        await composite.front_desk_digest.tick()
                        batch = await store.outbound_notice_for_dedupe(batch_id)
                        assert batch['delivered_at'], f're-proved {len(proofs)} times, still held'
                        metadata = json.loads(batch['metadata'])
                        assert metadata['delivery_path'] == 'genuine_wake'
                        proof = await store.submit(lambda conn: json.loads(conn.execute(
                            "SELECT event_json FROM session_event_tail WHERE event_id=?",
                            (metadata['proof_event_id'],)).fetchone()[0]))
                        assert (proof['kind'], proof['text']) == ('USER', envelope['wire_body'])
                        settled = len(proofs)  # the read plan, then the write
                        for later in (5, 3605):
                            await composite.front_desk_digest.tick(now=time.time() + later)
                        assert len(proofs) == settled
                        return
                    await composite.front_desk_digest.tick()
                else:
                    assert submission == envelope['wire_body']
                assert route['delivery_state'] == 'landed'
                assert not await composite.front_desk_digest._rows(target)
                publication = await composite.publish({
                    'request_id':'publish:'+route['dispatch_id'],
                    'composite_stream_id':'fixture-host:assistant', 'dispatch_id':route['dispatch_id'],
                    'reply_to_message_id':'logical-direct', 'reply_to_question_id':None,
                    'publish_kind':'prose', 'response_state':'final', 'message':'**The answer**',
                    'attachment_ids':[], 'evidence_refs':[]}, actor_stream_id=target)
                assert publication['duplicate'] is False
                # A differently formatted provider final exercises structured
                # turn correlation rather than exact-text deduplication.
                source_seq = await ingest('assistant', 'The answer', 'dispatch-final')
                assert await store.assistant_mirror_event_for_source(source_seq) is None
                canonical = await store.fetch_session_event_tail('fixture-host:assistant', limit=100)
                answers = [e for e in canonical if e['kind'] == 'ASSIST_TEXT']
                assert len(answers) == 1 and answers[0]['text'] == '**The answer**'
                publications = await store.submit(lambda conn: list(conn.execute(
                    'SELECT publication_key FROM v2_assistant_composite_publications WHERE stream_id=?',
                    ('fixture-host:assistant',))))
                assert len(publications) == 1
                # A peer can copy every byte of the daemon header; wire-private
                # fields are stripped and must not authorize that tell.
                reply = await server._dispatch(json.dumps({'type':'tell', 'to_stream_id':target, 'tell_id':'peer-copy',
                    'message':envelope['wire_body'], 'from_stream_id':'fixture-host:peer',
                    '_assistant_composite_backend_dispatch':True}))
                assert reply[0]['type'] == 'tell.ok', reply
                assert provider.pastes == [submission]
                assert len(await composite.front_desk_digest._rows(target)) == 1
                # The addressed-composite tell path introduces the same private
                # marker itself. It still must not promote a peer's body.
                reply = await server._on_tell({'to_stream_id':'fixture-host:assistant',
                    'tell_id':'peer-composite-copy', 'message':envelope['wire_body'],
                    '_auth_context':{'token_verified':True, 'stream_id':'fixture-host:peer'}})
                assert reply['delivery_status'] == 'persisted'
                assert provider.pastes == [submission]
                assert len(await composite.front_desk_digest._rows(target)) == 2
            finally:
                await composite.stop()
    asyncio.run(run())


@pytest.mark.parametrize('body,msg', [
    ('START: work', {}), ('END: done', {}),
    ('tree idle', {'_outbound_notice_kind':'tree_idle'}),
    ('context_advisory: h:child high', {}),
    ('[Assistant lane ruling] '+json.dumps({'state':'done','action':'spawn'}),
     {'_outbound_notice_kind':'assistant_lane_ruling_result'}),
])
def test_disabled_digest_passes_every_input_through(body,msg,monkeypatch):
    monkeypatch.setenv('PENTACLE_FRONT_DESK_DIGEST_ENABLED','0')
    async def run():
        store=Store(':memory:');store.start()
        try:
            composite=_desk(store,'h:desk','g')
            assert await composite.suppress_routine_backend_ingress(target_stream_id='h:desk',
                body=body,msg=msg,verb='tell') is None
            assert not await composite.front_desk_digest._rows('h:desk')
        finally:store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('disabled,changed_generation', [(True,False),(False,False),(False,True)])
def test_old_held_rows_delivered_after_restart_or_disable(tmp_path,monkeypatch,disabled,changed_generation):
    from notification_answer_fixture import fixture
    from message_envelopes import match_message_envelope
    async def run():
        async with fixture(tmp_path,host='fixture-host') as (_notify,queue,comms,provider,sessions,store):
            target='fixture-host:v2-test'
            generation=sessions.get(target)['session_generation']
            composite=_desk(store,target,generation)
            comms.assistant_ingress_policy=composite.suppress_routine_backend_ingress
            comms.front_desk_digest=queue.front_desk_digest=composite.front_desk_digest
            await comms.tell({'stream_id':target,'message':'receipt: old held item','tell_id':'old-held'})
            if changed_generation:
                await store.submit(lambda conn: (conn.execute(
                    'UPDATE v2_outbound_notices SET metadata=? WHERE kind=?',
                    (json.dumps({'root_generation':'prior-generation'}),HELD_KIND)),conn.commit()))
            store.stop();store.start()
            # Reconstruct the feature object, as daemon startup does.
            composite=_desk(store,target,generation)
            comms.assistant_ingress_policy=composite.suppress_routine_backend_ingress
            comms.front_desk_digest=queue.front_desk_digest=composite.front_desk_digest
            if disabled:
                monkeypatch.setenv('PENTACLE_FRONT_DESK_DIGEST_ENABLED','false')
            else:
                monkeypatch.setenv('PENTACLE_FRONT_DESK_DIGEST_S','0')
            assert await queue.drain_once(force=True)==1
            assert not await composite.front_desk_digest._rows(target)
            assert len(provider.pastes)==1
            assert match_message_envelope(provider.pastes[0])['lanes'][0]['text']=='receipt: old held item'
            assert await queue.drain_once(force=True)==0
    asyncio.run(run())


@pytest.mark.parametrize("producer", ["fleet", "held_batch"])
def test_notice_trim_digest_crosses_both_comms_ingress_calls(tmp_path, producer):
    from notification_answer_fixture import fixture
    from message_envelopes import match_message_envelope
    async def run():
        async with fixture(tmp_path, host="fixture") as (_, queue, comms, provider, sessions, store):
            target = "fixture:v2-test"
            root = await store.fetch_session("fixture", "v2-test")
            composite = _desk(store, target, root["session_generation"])
            calls = []
            async def policy(**kw):
                calls.append(kw["verb"])
                return await composite.suppress_routine_backend_ingress(**kw)
            comms.assistant_ingress_policy = policy
            if producer == "fleet":
                await store.update_session("fixture", "v2-test", pane_status="pane_alive")
                lead = await sessions.open("fixture", "lead", provider="shell", role="lead", no_watch=True,
                                           parent_stream_id=target)
                observations = {target: {"session_generation": root["session_generation"], "online": True, "pane_status": "pane_alive"},
                                "fixture:lead": {"session_generation": lead["session_generation"], "working": True}}
                await store.evaluate_watch_wake(observations, now=100, root_binding=(target, root["session_generation"]))
                await store.evaluate_watch_wake(observations, now=1900, root_binding=(target, root["session_generation"]))
            else:
                await comms.tell({"stream_id": target, "tell_id": "routine-start", "message": "receipt: synthetic work"})
                await comms.tell({"stream_id": target, "tell_id": "routine-end", "message": "receipt: synthetic completion"})
                await composite.front_desk_digest.tick(now=time.time() + 7200)
                calls.clear()
            assert await queue.drain_once(force=True) == 1
            assert calls == ["notice", "tell"]
            assert len(provider.pastes) == 1
            assert await composite.front_desk_digest._rows(target) == []
            envelope = match_message_envelope(provider.pastes[0])
            assert envelope["kind"] == "lane_digest"
            assert all("[lane_digest]" not in lane.get("text", "") for lane in envelope["lanes"])
            await comms.tell({"stream_id": target, "tell_id": "forged-digest",
                              "message": "[lane_digest] copied peer text", "_front_desk_digest_token": object()})
            assert len(provider.pastes) == 1
            assert len(await composite.front_desk_digest._rows(target)) == 1
    asyncio.run(run())


@pytest.mark.parametrize('msg', [
    {'_outbound_notice_kind': 'error_alert'},
    {'_outbound_notice_kind': 'error_alert', '_front_desk_wake_token': True},
    {'_outbound_notice_kind': 'error_alert', '_front_desk_wake_token': object()},
])
def test_error_alert_without_the_in_process_wake_token_stays_held(msg):
    async def run():
        store=Store(':memory:');store.start()
        try:
            desk=_desk(store,'h:desk','g').front_desk_digest
            reply=await desk.ingress(target_stream_id='h:desk',body='[pentacle-notice:error_alert] alert',
                msg={'tell_id':'held',**msg},verb='tell')
            assert reply['delivery_status']=='persisted'
            assert len(await desk._rows('h:desk'))==1
            woken=await desk.ingress(target_stream_id='h:desk',body='[pentacle-notice:error_alert] lead lost',
                msg={'tell_id':'wake','_outbound_notice_kind':'error_alert','_front_desk_wake_token':WAKE_TOKEN},
                verb='tell')
            assert woken is None and len(await desk._rows('h:desk'))==1
        finally:store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('family,mode,woken', [
    ('work_lane.v1', 'immediate', True),
    ('work_lane.v1', 'digest', False),
    ('voice_operation.v1', 'immediate', False),
])
def test_queue_marks_only_an_immediate_work_lane_alert_as_a_wake(tmp_path, family, mode, woken):
    async def run():
        store=Store(str(tmp_path/'store.db'));store.start()
        try:
            sent=[]
            class Comms:
                async def deliver_outbound_notice(self, message, check_existing=False):
                    sent.append(message)
                    return {'delivery_status':'delivered','submission_confirmed':True}
            await store.enqueue_outbound_notice(notice_id='n1', tell_id='n1', kind='error_alert', dedupe_key='n1',
                recipient_stream_id='h:desk', body='alert',
                metadata={'root_generation':'g','family':family,'policy_mode':mode})
            await OutboundNoticeQueue(store, Comms()).drain_once(force=True)
            (message,)=sent
            assert (message.get('_front_desk_wake_token') is WAKE_TOKEN)==woken
        finally:store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("restart", [False, True])
def test_rows_held_for_a_former_fd_seat_fold_once_for_the_new_binding(tmp_path, monkeypatch, restart):
    _rows_held_for_a_former_fd_seat(tmp_path, monkeypatch, restart, pre_reserved=False)


@pytest.mark.parametrize("restart", [False, True])
def test_reserved_batch_keeps_its_id_for_the_replacement_binding(tmp_path, monkeypatch, restart):
    _rows_held_for_a_former_fd_seat(tmp_path, monkeypatch, restart, pre_reserved=True)


def _rows_held_for_a_former_fd_seat(tmp_path, monkeypatch, restart, pre_reserved):
    """Hold before rebind A -> B, deadline after the swap: B gets one digest with every member."""
    from notification_answer_fixture import fixture
    from message_envelopes import match_message_envelope
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on" if pre_reserved else "off")
    async def run():
        async with fixture(tmp_path, host='fixture-host') as (_notify, queue, comms, provider, sessions, store):
            new = 'fixture-host:v2-test'
            old = (await store.open_session('fixture-host', 'old-desk', provider='codex', pane_status='pane_alive'))
            old_id, old_gen = 'fixture-host:old-desk', old['session_generation']
            await store.update_session('fixture-host', 'v2-test', pane_status='pane_alive')
            composite = _desk(store, old_id, old_gen)
            comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            for i in range(2):
                held = await comms.tell({'stream_id': old_id, 'message': f'receipt: held item {i}', 'tell_id': f'held-{i}'})
                assert held['delivery_status'] == 'persisted'
            if pre_reserved:
                await composite.front_desk_digest.tick()
                batch_id = next(iter(composite.front_desk_digest.offers))
            store.lifecycle_front_desk = {'name': 'assistant', 'env_binding': {'stream_id': old_id, 'generation': old_gen}}
            await store.recover_assistant_binding(name='assistant', target_stream_id=new,
                target_generation=sessions.get(new)['session_generation'])
            if restart:
                store.stop(); store.start()
            composite = _desk(store, new, sessions.get(new)['session_generation'])
            comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            comms.front_desk_digest = queue.front_desk_digest = composite.front_desk_digest
            if pre_reserved:
                await composite.front_desk_digest.tick(now=time.time() + 3605)
            else:
                monkeypatch.setenv('PENTACLE_FRONT_DESK_DIGEST_S', '0')
            assert await queue.drain_once(force=True) == 1
            assert len(provider.pastes) == 1
            lanes = match_message_envelope(provider.pastes[0])['lanes']
            assert [lane['text'] for lane in lanes] == ['receipt: held item 0', 'receipt: held item 1']
            if pre_reserved:
                assert (await store.outbound_notice_for_dedupe(batch_id))['recipient_stream_id'] == new
            assert not await composite.front_desk_digest._rows(old_id)
            assert await queue.drain_once(force=True) == 0 and len(provider.pastes) == 1
    asyncio.run(run())


@pytest.mark.parametrize('body', [
    'GATE6211740c', 'gate6211740c', 'BLOCKERmissing decision',
    'blocker: missing decision', 'START: working', 'startwork',
    'END: done', 'endwork',
])
def test_ordinary_tell_prefix_bypasses_hold_at_production_ingress(tmp_path, body):
    """Recorded GATE body plus synthetic prefix controls, each with a fresh identity."""
    async def run():
        store = Store(str(tmp_path / 'store.db')); store.start()
        try:
            h = await _context_harness(store, parent=False)
            target = f'{HOST}:child'
            composite = _desk(store, target, h.sessions.get(target)['session_generation'])
            h.comms.assistant_ingress_policy = composite.suppress_routine_backend_ingress
            h.comms.front_desk_digest = composite.front_desk_digest
            await h.comms.tell({'stream_id': target, 'message': body, 'tell_id': 'fresh-prefix'})
            assert h.tmux.pasted == [body]
            assert await composite.front_desk_digest._rows(target) == []
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('body,wakes', [
    ('GATE6211740c', False), ('BLOCKERmissing', False),
    ('START: working', False), ('END: done', False),
    ('BLOCKER: existing baseline', True), ('GATE: existing baseline', True),
])
def test_typed_error_alert_prefix_classification_is_unchanged(body, wakes):
    async def run():
        store = Store(':memory:'); store.start()
        try:
            desk = _desk(store, 'h:desk', 'g').front_desk_digest
            reply = await desk.ingress(target_stream_id='h:desk', body=body,
                msg={'tell_id': 'fresh-alert', '_outbound_notice_kind': 'error_alert'}, verb='tell')
            assert (reply is None) is wakes
            assert len(await desk._rows('h:desk')) == (0 if wakes else 1)
        finally:
            store.stop()
    asyncio.run(run())


def test_retained_prefix_hold_is_not_promoted_on_retry():
    """A pre-upgrade hold keeps its durable identity despite the relaxed prefix rule."""
    async def run():
        store = Store(':memory:'); store.start()
        try:
            desk = _desk(store, 'h:desk', 'g').front_desk_digest
            body = 'START: retained before upgrade'
            nid = desk._held_id('h:desk', 'tell', 'old-start')
            await store.enqueue_outbound_notice(notice_id=nid, tell_id=nid,
                kind=HELD_KIND, dedupe_key=nid, recipient_stream_id='h:desk',
                body=body, metadata={'root_generation': 'g'})
            reply = await desk.ingress(target_stream_id='h:desk', body=body,
                msg={'tell_id': 'old-start'}, verb='tell')
            assert reply['delivery_status'] == 'persisted'
            assert reply['front_desk_hold_id'] == nid
            assert len(await desk._rows('h:desk')) == 1
        finally:
            store.stop()
    asyncio.run(run())


class _ActivitySessions:
    """Stand-in for Sessions.operator_activity: one inventory row per stream."""
    def __init__(self, rows):
        self.rows = rows

    def operator_activity(self, stream_id):
        row = self.rows.get(stream_id)
        return None if row is None else dict(row)


def _operator_chat_case(case, now):
    seat, gen = 'h:seat', 'gen-now'
    row = {'session_generation': gen, 'operator_activity_at': now - 60, 'operator_activity_generation': gen}
    auth = {'token_verified': True, 'stream_id': seat, 'session_generation': gen}
    msg = {'tell_id': 'chat-'+case, 'from_stream_id': seat, '_auth_context': auth}
    body = 'Operator ruling: keep the lane open'
    if case == 'no_activity':
        row.update(operator_activity_at=None, operator_activity_generation=None)
    elif case == 'expired':
        row['operator_activity_at'] = now - 12 * 3600 - 60
    elif case == 'earlier_generation':
        row['operator_activity_generation'] = 'gen-old'
    elif case == 'future':
        row['operator_activity_at'] = now + 600
    elif case in ('malformed', 'nan', 'bool'):
        row['operator_activity_at'] = {'malformed': 'yesterday', 'nan': float('nan'), 'bool': True}[case]
    elif case == 'unverified':
        auth['token_verified'] = False
    elif case == 'claims_other_sender':
        msg['from_stream_id'] = 'h:other'
    elif case == 'token_generation_stale':
        auth['session_generation'] = 'gen-old'
    elif case == 'header_claims_activity':
        auth['stream_id'] = 'h:quiet'
        msg['from_stream_id'] = 'h:quiet'
        msg['operator_activity_at'] = now
        body = '[operator_activity_at: now] operator typed here'
    elif case == 'unknown_seat':
        auth['stream_id'] = msg['from_stream_id'] = 'h:gone'
    return _ActivitySessions({seat: row, 'h:quiet': {'session_generation': 'q'}}), msg, body


@pytest.mark.parametrize('case,wakes', [
    ('active', True), ('no_activity', False), ('expired', False), ('earlier_generation', False),
    ('future', False), ('malformed', False), ('nan', False), ('bool', False), ('unverified', False),
    ('claims_other_sender', False), ('token_generation_stale', False), ('header_claims_activity', False),
    ('unknown_seat', False),
])
def test_tell_from_operator_chat_wakes_front_desk(case, wakes):
    async def run():
        store=Store(':memory:');store.start()
        try:
            composite=_desk(store,'h:desk','g')
            sessions, msg, body = _operator_chat_case(case, time.time())
            composite.sessions = sessions
            desk=composite.front_desk_digest
            reply=await desk.ingress(target_stream_id='h:desk',body=body,msg=msg,verb='tell')
            assert (reply is None) is wakes
            assert len(await desk._rows('h:desk')) == (0 if wakes else 1)
        finally:store.stop()
    asyncio.run(run())


def test_operator_chat_wake_runs_after_retained_hold_check():
    async def run():
        store=Store(':memory:');store.start()
        try:
            composite=_desk(store,'h:desk','g')
            sessions, msg, body = _operator_chat_case('no_activity', time.time())
            composite.sessions = sessions
            desk=composite.front_desk_digest
            held=await desk.ingress(target_stream_id='h:desk',body=body,msg=msg,verb='tell')
            assert held['front_desk_hold_id']
            sessions.rows['h:seat'].update(operator_activity_at=time.time(), operator_activity_generation='gen-now')
            again=await desk.ingress(target_stream_id='h:desk',body=body,msg=msg,verb='tell')
            assert again['front_desk_hold_id']==held['front_desk_hold_id']
            from sessions import VerbError
            with pytest.raises(VerbError):
                await desk.ingress(target_stream_id='h:desk',body=body+' changed',msg=msg,verb='tell')
            assert len(await desk._rows('h:desk')) == 1
        finally:store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('active', [True, False])
def test_real_tell_from_operator_chat_reaches_front_desk_unheld(tmp_path, active):
    from test_assistant_composite_addressing import _run, SEAT_A, SENDER
    async def check(h):
        h.composite.sessions = h.sessions
        if active:
            h.sessions.apply_live(SENDER, operator_activity_at=time.time() - 5,
                                  operator_activity_generation=h.gen[SENDER])
        reply=await h.tell(tell_id='operator-chat-tell', text='Operator ruling 2026-11-15: proceed')
        assert reply['type']=='tell.ok'
        assert (h.inputs_at(SEAT_A), len(await h.holds())) == ((1, 0) if active else (0, 1))
    _run(tmp_path,check,digest=True)


@pytest.mark.parametrize("upgrade", [False, True], ids=["fresh", "upgrade"])
def test_default_next_wake_offers_pending_once(tmp_path, monkeypatch, upgrade):
    async def run():
        key = "PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE"
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv("PENTACLE_FRONT_DESK_DIGEST_ENABLED", raising=False)
        store = Store(str(tmp_path / "store.db"))
        store.start()
        try:
            if upgrade:
                monkeypatch.setenv(key, "off")
            desk = _desk(store, "h:desk", "g").front_desk_digest
            await desk.ingress(target_stream_id="h:desk", body="receipt: retained",
                               msg={"tell_id": "retained"}, verb="tell")
            if upgrade:
                await desk.tick()
                assert not desk.offers
                store.stop()
                store.start()
                monkeypatch.delenv(key)
                desk = _desk(store, "h:desk", "g").front_desk_digest
            await desk.tick()
            offer, = desk.offers.values()
            assert "receipt: retained" in offer["body"]
            await desk.tick()
            assert list(desk.offers.values()) == [offer]
            await desk.tick(now=offer["deadline"])
            assert not desk.offers
            assert len(await store.list_outbound_notice_ids(force=True)) == 1
        finally:
            store.stop()

    asyncio.run(run())
