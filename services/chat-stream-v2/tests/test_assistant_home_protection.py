"""The primary assistant stays on its direct route across the writer switch."""
import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
import hashlib
import json
import threading

import pytest
from websockets.exceptions import ConnectionClosed

import test_send_semantics
from store import FeatureReadTimeout, Store, STREAM_TOKEN_HASH_VERSION
from smoke.test_connection_logging_socket import _connection
from store_routing import _open_direct_dispatches_conn
import thread_home
import thread_assets
import thread_tags
import thread_work
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_thread_cutover import cutoff
from test_thread_direct import close_lead, install_transcript, prepare
from test_thread_assets import services
from test_question_contract_d3 import _ask
from test_report_cards_real_assets import _body, _card
from smoke.test_report_contract import report as report_document
from test_thread_registry import OPERATOR
from test_thread_overlap import restart
from test_thread_record import enable, opened, rpc
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@asynccontextmanager
async def seat(h, stream):
    token = "fixture-" + stream
    await h.store.grant_stream_token(*stream.split(":", 1), hashlib.sha256(token.encode()).hexdigest(),
                                     STREAM_TOKEN_HASH_VERSION)
    async with _connection(h.server) as client:
        ready = await client.hello(client="agent-orch", subscribe={"snapshot": False, "mode": "rpc"},
                                   from_stream_id=stream, stream_token=token)
        assert ready[0]["type"] == "ready"
        yield client.rpc


@pytest.mark.parametrize("mobile_first", [False, True])
@pytest.mark.parametrize("enforce", ["on", "off"])
def test_protected_assistant_home(tmp_path, monkeypatch, mobile_first, enforce):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        activated = await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        assert activated.get("value") == "on", activated
        assert h.composite.project_session({})["capabilities"][thread_home.CAPABILITY]
        await rpc(h, "setting.set", name="thread.first_reply_enforcement", value=enforce)
        calls = []

        async def deliver(route):
            calls.append((route["route_target"], route["input_identity"]))
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        key = "home-input"
        frame = dict(stream_id=COMPOSITE_CHAT, msg_id=key, message="What is next?")
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[int(mobile_first)][1]) as writer:
                legacy = await writer.rpc("send", request_id="stale", **frame)
                assert legacy.get("error_code") == "thread_writer_upgrade_required", legacy
                frame["thread_home_v2"] = True
                saved = await writer.rpc("send", request_id="first", **frame, protected_home_v1=True)
                assert saved.get("receipt_id"), saved
                assert saved["assistant_composite"]["message_id"] == key
                assert saved["assistant_composite"][thread_home.CAPABILITY] is True
                retry = await writer.rpc("send", request_id="retry", **frame)
                assert retry["assistant_composite"]["duplicate"]
                assert retry["assistant_composite"]["event_id"] == saved["assistant_composite"]["event_id"]
                assert retry["receipt_id"] == saved["receipt_id"]
            await h.composite._run_worker()
            assert calls == [(SEAT_A, key)]
            route = await input_row(h, key)
            dispatch = route["dispatch_id"]
            identity = json.loads(route["route_json"])["home_thread_id"]
            assert identity

            async def pending():
                return await h.store.submit(lambda conn: [row["input_identity"]
                    for row in _open_direct_dispatches_conn(conn, COMPOSITE_CHAT)])

            answer = dict(request_id="publish:" + dispatch, composite_stream_id=COMPOSITE_CHAT,
                          dispatch_id=dispatch, reply_to_message_id=key, response_state="final",
                          publish_kind="prose", message="The next step is ready.", owes="none")
            async with seat(h, SEAT_B) as other:
                assert (await other("assistant.publish", **answer)).get("error_code")
            async with seat(h, SEAT_A) as desk:
                wrong = await desk("assistant.publish", **dict(answer, reply_to_message_id="first"))
                assert wrong.get("error_code") == "assistant_publish_reply_unverified", wrong
                post = dict(request_id="unrelated", composite_stream_id=COMPOSITE_CHAT,
                            publish_kind="prose", message="Separate update", tags=["thread:" + identity],
                            note_type="result", ref="message:" + key)
                note = await desk("assistant.publish", **post)
                assert note.get("event_id"), note
                retry_note = await desk("assistant.publish", **post)
                assert retry_note["duplicate"] and retry_note["event_id"] == note["event_id"]
                destination = await h.store.submit(lambda conn: conn.execute(
                    """SELECT json_extract(canonical_payload_json,'$.thread_id')
                    FROM v2_assistant_composite_publications WHERE event_id=?""", (note["event_id"],)).fetchone()[0])
                assert destination == identity
                assert await pending() == [key]
                if enforce == "on":
                    lookup = await desk("assistant.pending-replies", dispatch_id=dispatch)
                    assert lookup.get("pending_inputs") == [key], lookup
                    assert lookup["required_thread_tags"] == {key: "thread:" + identity}
                    decision = dict(dispatch_id=dispatch, request_id="classify:" + dispatch)
                    refused = await desk("assistant.classify", **decision, inputs={key: {"tags": ["idea"]}})
                    assert refused.get("error_code") == "assistant_classify_tags_invalid", refused
                    receipt = await desk("assistant.classify", **decision,
                                         inputs={key: {"tags": ["thread:" + identity, "idea"]}})
                    assert receipt.get("status") == "committed", receipt
                ack = dict(answer, request_id=answer["request_id"] + ":ack", publish_kind="status",
                           response_state="acknowledged", message="Checking")
                del ack["owes"]
                assert (await desk("assistant.publish", **ack)).get("event_id")
                assert await pending() == [key]
                await enable(h, "off")
                if mobile_first:
                    await cutoff(h, "off")
                unavailable_post = await desk("assistant.publish", **dict(post, request_id="proactive-during-rollback"))
                assert unavailable_post["error_code"] == (
                    "thread_writer_upgrade_required" if mobile_first else "thread_append_v2_disabled")
                misplaced = await desk("assistant.publish", **answer, tags=["idea"])
                assert misplaced.get("error_code") == "thread_writer_upgrade_required", misplaced
                final = await desk("assistant.publish", **answer)
                assert final.get("event_id"), final
                assert (await desk("assistant.publish", **answer))["duplicate"]
                assert not await pending()
            h.composite.thread_ledger, _ = await restart(h, h.ledger)
            h.server.handlers.update(h.ledger.wire_handlers())
            async with operator(h, devices[int(not mobile_first)][1]) as peer:
                history = await peer.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
                events = history["events"]
                original, = [e for e in events if e.get("message_id") == key]
                assert original["raw"]["assistant_activity"]["response_state"] == "answered"
                reply, = [e for e in events if e.get("reply_to_message_id") == key and e["publish_kind"] == "prose"]
                assert reply["text"] == answer["message"]
                update, = [e for e in events if e.get("message_id") == "publication:unrelated"]
                assert update["text"] == post["message"]
                assert not await pending()
                assert (await peer.rpc("send", **frame, request_id="first"))["receipt_id"] == saved["receipt_id"]
                assert calls == [(SEAT_A, key)]
                await cutoff(h)
                follow_up = dict(frame, message="And after that?", msg_id="another", request_id="next")
                assert (await peer.rpc("send", **follow_up))["error_code"] == "thread_append_v2_disabled"
                await enable(h)
                assert (await peer.rpc("send", **follow_up)).get("receipt_id")
                fresh = await input_row(h, "another")
                assert json.loads(fresh["route_json"])["home_thread_id"] == identity
                await h.composite._run_worker()
                assert await pending() == ["another"]
                switched = await rpc(h, "setting.set", name=thread_tags.SHARED_HOME_HISTORY, value="on")
                assert switched["value"] == "on"
                assert h.composite.project_session({})["capabilities"][thread_home.SHARED_HISTORY_CAPABILITY]
                shared = await peer.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
                verified_updates = {event["message_id"] for event in shared["events"]
                                    if event.get("raw", {}).get("assistant_home")}
                assert "publication:unrelated" in verified_updates
                assert "publication:" + answer["request_id"] in verified_updates
                ordinary = await peer.rpc("thread_ledger.thread.open", title=h.composite.config.title, request_id="ordinary")
                ordinary_id = ordinary["thread_id"]
                for options in ({}, {"overview": True, "include_context": True}):
                    groups = (await peer.rpc("thread_ledger.thread.list", **options))["threads"]
                    assert identity not in {group["thread_id"] for group in groups}
                    assert ordinary_id in {group["thread_id"] for group in groups}
                for action, args in (
                    ("thread.show", {"thread_id": identity, "include_context": True, "append_protocol": "composite_v2"}),
                    ("timeline", {"thread": identity, "full": True}),
                    ("thread.append.v2", {"thread_id": identity, "request_id": "ordinary-input", "input": "Example"}),
                    ("thread.rename", {"thread_id": identity, "title": "Renamed"}),
                    ("thread.merge", {"thread_id": ordinary_id, "survivor_id": identity}),
                ):
                    result = await peer.rpc("thread_ledger." + action, **args)
                    assert result.get("error_code") == "thread_not_found", (action, result)
                assert await pending() == ["another"]
                await rpc(h, "setting.set", name=thread_tags.SHARED_HOME_HISTORY, value="off")
                caps = h.composite.project_session({})["capabilities"]
                assert caps[thread_home.CAPABILITY] and thread_home.SHARED_HISTORY_CAPABILITY not in caps
                previous = await peer.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
                assert all(not event.get("raw", {}).get("assistant_home") for event in previous["events"])
                paused = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="off")
                assert paused["value"] == "paused"
                async with seat(h, SEAT_A) as desk:
                    frozen = await desk("assistant.publish", **dict(post, request_id="proactive-during-pause"))
                    assert frozen["error_code"] == thread_home.PAUSED
                    retained = await desk("assistant.publish", **post)
                    assert retained["event_id"] == note["event_id"] and retained["duplicate"]
                refused = await peer.rpc("send", **dict(frame, msg_id="paused-input", request_id="paused-input"))
                assert refused["error_code"] == thread_home.PAUSED
                assert (await peer.rpc("send", **frame, request_id="replay-while-paused"))["receipt_id"] == saved["receipt_id"]
                assert await pending() == ["another"]
                unreviewed = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on")
                assert unreviewed["error_code"] == thread_home.AMBIGUOUS
                paused_census = await peer.rpc("thread_ledger." + thread_home.CENSUS)
                restored = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on",
                                          home_revision=paused_census["revision"])
                assert restored["value"] == "on"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("check", ["publication", "undo", "pending_envelope", "settled_report", "unproved_specialist",
                                   "review_changed", "reviewed_pre_effect_rollback"])
def test_reviewed_mixed_source_keeps_original_anchor_and_ordinary_work(tmp_path, monkeypatch, check):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "mixed-home.db")))
    if check == "review_changed":
        monkeypatch.setenv("PENTACLE_REPORT_SCHEMA_2", "1")

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        ordinary = await opened(h, "Ordinary work")
        h.composite.dispatch = _landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        specialist = check in {"settled_report", "unproved_specialist", "review_changed"}
        if specialist:
            h.ledger.questions_path = str(tmp_path / "notifications.db")
        workers = services(h, tmp_path) if specialist else nullcontext((None, None))
        async with workers as (_, assets), clients(h, tmp_path) as devices, operator(h, devices[0][1]) as peer:
            saved = await peer.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="home-input",
                                   request_id="legacy-home", message="Example assistant question", thread_home_v2=True)
            route = await input_row(h, "home-input")
            legacy = json.loads(route["route_json"])["home_thread_id"]
            if check == "settled_report":
                # A report saved before filing remains an ordinary source even
                # after its review is settled and excluded from pending work.
                host, session = SEAT_B.split(":", 1)
                await assets._call("publish_asset", host=host, session_name=session, stream_id=SEAT_B,
                                   title="Settled ordinary report", asset_id="settled", content_type="report",
                                   body=_body(), origin_thread_id=legacy, author_generation=h.gen[SEAT_B])
                await assets._call("set_review_status", host=host, session_name=session, asset_id="settled",
                                   review_status="approved")
            appended = await peer.rpc("thread_ledger.thread.append.v2", thread_id=ordinary,
                                      request_id="ordinary-input", input="Example work item")
            assert appended.get("state") == "saved", appended
            await h.composite._run_worker()
            async with seat(h, SEAT_A) as desk:
                pair = {"thread_id": legacy, "survivor_id": ordinary}
                preview = await desk("thread_ledger.thread.merge.preview", **pair)
                merged = await desk("thread_ledger.thread.merge", **pair, request_id="merge-home",
                                    reason="Example overlap", expected_revision=preview["expected_revision"],
                                    expected_survivor_revision=preview["expected_survivor_revision"])
                assert merged.get("merged_into") == ordinary, merged
                if check == "pending_envelope":
                    def cross_envelope(conn):
                        with conn:
                            conn.execute("""UPDATE v2_assistant_composite_routes
                                SET route_json=json_set(route_json,'$.direct_envelope.batch_reply_to_message_ids',json(?))
                                WHERE stream_id=? AND input_identity=?""",
                                         (json.dumps(["home-input", "ordinary-input"]), COMPOSITE_CHAT, "home-input"))

                    await h.store.submit(cross_envelope)
                    refused = await desk("thread_ledger." + thread_home.CENSUS)
                    assert refused.get("error_code") == thread_home.AMBIGUOUS, refused
                    assert not h.ledger.protected_home
                    return
                if check == "unproved_specialist":
                    before = await desk("thread_ledger." + thread_home.CENSUS)
                    key = thread_work.report_work_id(SEAT_B, "missing-report", 1)

                    def orphaned_assignment(conn):
                        with conn:
                            conn.execute("INSERT INTO v2_thread_work_tags(work_id,origin,thread_id) VALUES (?,?,?)",
                                         (key, legacy, ordinary))

                    await h.store.submit(orphaned_assignment)
                    rejected = await desk("thread_ledger." + thread_home.CENSUS)
                    assert rejected.get("error_code") == thread_home.AMBIGUOUS, rejected
                    refused = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on",
                                             home_revision=before["revision"], home_thread_id="new")
                    assert refused.get("error_code") == thread_home.AMBIGUOUS, refused
                    assert not await h.store.read_feature(lambda conn: conn.execute(
                        "SELECT 1 FROM v2_assistant_home_threads LIMIT 1").fetchone())
                    assert not h.ledger.protected_home
                    return
                if check == "review_changed":
                    host, session = SEAT_B.split(":", 1)
                    record = await assets._call("publish_asset", host=host, session_name=session, stream_id=SEAT_B,
                                                title="Ordinary report", asset_id="draft-changes", content_type="report",
                                                body=json.dumps(report_document("pool")), origin_thread_id=legacy,
                                                author_generation=h.gen[SEAT_B])
                    before = await desk("thread_ledger." + thread_home.CENSUS)
                    await assets._call("review_write", record=record, actor="operator", question=None,
                                       msg={"type": "asset.section.accept", "section_id": "pool", "accepted": True,
                                            "expected_revision": record["revision"]})
                    after = await desk("thread_ledger." + thread_home.CENSUS)
                    assert after["revision"] != before["revision"], after
                    refused = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on",
                                             home_revision=before["revision"], home_thread_id="new")
                    assert refused.get("error_code") == thread_home.AMBIGUOUS, refused
                    return
                plan = await desk("thread_ledger." + thread_home.CENSUS)
                assert plan["eligible"] == []
                assert plan["mixed"] == [["operator_message", "home-input", legacy]]
                activation = dict(name=thread_tags.PROTECTED_HOME, value="on", home_thread_id="new")
                refused = await peer.rpc("thread_ledger.setting.set", **activation)
                assert refused["error_code"] == thread_home.AMBIGUOUS
                assert not h.ledger.protected_home
                await peer.rpc("thread_ledger.thread.rename", thread_id=ordinary, title="Ordinary work revised")
                stale = await peer.rpc("thread_ledger.setting.set", **activation, home_revision=plan["revision"])
                assert stale["error_code"] == thread_home.AMBIGUOUS
                current = await desk("thread_ledger." + thread_home.CENSUS)
                enabled = await peer.rpc("thread_ledger.setting.set", **activation, home_revision=current["revision"])
                assert enabled.get("value") == "on", enabled
                if check == "reviewed_pre_effect_rollback":
                    owner = await h.store.read_feature(lambda c: thread_home._owner(c, COMPOSITE_CHAT))
                    intervening = await peer.rpc("thread_ledger.thread.open", title="Independent after preparation",
                                                 request_id="between-prepare-and-rollback")
                    rolled = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="off")
                    assert rolled.get("value") == "off", rolled
                    assert not await h.store.read_feature(lambda c: thread_home._binding(c, COMPOSITE_CHAT))
                    assert not await h.store.read_feature(lambda c: c.execute(
                        "SELECT 1 FROM v2_threads WHERE thread_id=?", (owner,)).fetchone())
                    assert await h.store.read_feature(lambda c: thread_home.original_receipt(c, COMPOSITE_CHAT, "home-input")) == saved["receipt_id"]
                    kept = await peer.rpc("thread_ledger.thread.show", thread_id=intervening["thread_id"])
                    assert kept["title"] == intervening["title"]
                    original = await peer.rpc("thread_ledger.timeline", thread=ordinary, full=True)
                    assert {"home-input", "ordinary-input"} <= {row["subject_id"] for row in original["entries"]}
                    return
                if check == "publication":
                    h.composite.thread_ledger, _ = await restart(h, h.ledger)
                    h.server.handlers.update(h.ledger.wire_handlers())
                    retried = await peer.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="home-input",
                                             request_id="rotated-legacy-home", message="Example assistant question",
                                             thread_home_v2=True)
                    assert retried.get("receipt_id") == saved["receipt_id"], retried
                    assert retried["assistant_composite"]["event_id"] == saved["assistant_composite"]["event_id"]
                    assert retried["assistant_composite"]["duplicate"]
                    assert json.loads((await input_row(h, "home-input"))["route_json"])["home_thread_id"] == legacy

                resolved = await peer.rpc("thread_ledger." + thread_home.RESOLVE,
                                          thread_id=legacy, message_id="home-input")
                assert resolved["thread_id"] not in {ordinary, legacy}
                assert resolved["daemon_seq"] == saved["assistant_composite"]["event_id"]
                assert (await peer.rpc("thread_ledger." + thread_home.RESOLVE, thread_id=ordinary))["error_code"] == "thread_not_found"
                assert (await desk("thread_ledger." + thread_home.RESOLVE, thread_id=legacy,
                                   message_id="home-input"))["error_code"] == "thread_not_found"
                page = await peer.rpc("thread_ledger.timeline", thread=ordinary, full=True)
                subjects = {item["subject_id"] for item in page["entries"]}
                assert "ordinary-input" in subjects and "home-input" not in subjects

                fresh = await peer.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="fresh-home",
                                       request_id="new-home-transport", message="Example fresh request", thread_home_v2=True)
                assert fresh.get("receipt_id"), fresh
                await h.composite._run_worker()
                new_route = await input_row(h, "fresh-home")
                new_payload = json.loads(new_route["route_json"])
                assert new_payload["home_thread_id"] == resolved["thread_id"]
                assert "home-input" not in new_payload["direct_envelope"].get("batch_reply_to_message_ids", [])
                crossed = await desk("assistant.publish", request_id="crossed-destinations",
                                     composite_stream_id=COMPOSITE_CHAT, dispatch_id=new_route["dispatch_id"],
                                     reply_to_message_ids=["home-input", "fresh-home"], publish_kind="prose",
                                     response_state="final", message="Example combined answer", owes="none")
                assert crossed.get("error_code"), crossed
                assert not (await input_row(h, "home-input"))["answered_by_event_id"]
                assert not (await input_row(h, "fresh-home"))["answered_by_event_id"]

                route = await input_row(h, "home-input")
                answer = await desk("assistant.publish", request_id="publish:" + route["dispatch_id"],
                                    composite_stream_id=COMPOSITE_CHAT, dispatch_id=route["dispatch_id"],
                                    reply_to_message_id="home-input", publish_kind="prose",
                                    response_state="final", message="Example answer", owes="none")
                assert answer.get("event_id"), answer
                found = await h.store.submit(lambda conn: conn.execute(
                    "SELECT canonical_payload_json FROM v2_assistant_composite_publications WHERE event_id=?",
                    (answer["event_id"],)).fetchone()[0])
                assert json.loads(found)["thread_id"] == legacy

                if check == "publication":
                    def reviewed_owner(conn):
                        owner = conn.execute("""SELECT o.census_revision,e.actor,e.actor_generation
                            FROM v2_assistant_home_reviewed_opens o JOIN v2_thread_events e
                              ON e.sequence=o.opening_sequence AND e.thread_id=o.thread_id
                            WHERE o.thread_id=?""", (resolved["thread_id"],)).fetchone()
                        return tuple(owner), thread_home.handler(conn, h.ledger, COMPOSITE_CHAT, resolved["thread_id"])

                    opening, handler = await h.store.submit(reviewed_owner)
                    assert opening == (current["revision"], "operator:" + devices[0][0], None)
                    assert handler == {"stream_id": SEAT_A, "generation": h.gen[SEAT_A]}
                    fresh_answer = dict(request_id="publish:" + new_route["dispatch_id"],
                                        composite_stream_id=COMPOSITE_CHAT, dispatch_id=new_route["dispatch_id"],
                                        reply_to_message_id="fresh-home", publish_kind="prose",
                                        response_state="final", message="Example fresh answer", owes="none")
                    update = dict(request_id="reviewed-owner-proactive", composite_stream_id=COMPOSITE_CHAT,
                                  publish_kind="prose", message="Example proactive update",
                                  note_type="result", ref="message:fresh-home", tags=["thread:" + resolved["thread_id"]])
                    notice = await desk("assistant.publish", **update)
                    assert notice.get("event_id"), notice
                    repeated = await desk("assistant.publish", **update)
                    assert repeated["duplicate"] and repeated["event_id"] == notice["event_id"]
                    assert not (await input_row(h, "fresh-home"))["answered_by_event_id"]
                    delivered = await desk("assistant.publish", **fresh_answer)
                    assert delivered.get("event_id"), delivered
                    destinations = await h.store.submit(lambda conn: [row[0] for row in conn.execute(
                        "SELECT json_extract(canonical_payload_json,'$.thread_id') "
                        "FROM v2_assistant_composite_publications WHERE event_id IN (?,?)",
                        (notice["event_id"], delivered["event_id"]))])
                    assert destinations == [resolved["thread_id"], resolved["thread_id"]]
                    paused = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="off")
                    assert paused.get("value") == "paused", paused
                    assert await h.store.read_feature(lambda c: thread_home._owner(c, COMPOSITE_CHAT)) == resolved["thread_id"]

                undone = await desk("thread_ledger.thread.merge.undo.preview", **pair)
                result = await desk("thread_ledger.thread.merge.undo", **pair, request_id="undo-merge",
                                    reason="Preserve distinct work", expected_revision=undone["expected_revision"],
                                    expected_survivor_revision=undone["expected_survivor_revision"],
                                    work_tags=undone["work_tags"])
                assert result.get("thread_id") == legacy, result
                threads = await peer.rpc("thread_ledger.thread.list")
                ids = {item["thread_id"] for item in threads["threads"]}
                assert ordinary in ids
                source = await peer.rpc("thread_ledger.timeline", thread=legacy, full=True)
                if check == "settled_report":
                    assert legacy in ids
                    assert all(item["subject_id"] != "home-input" for item in source["entries"])
                    plan = await desk("thread_ledger." + thread_home.CENSUS)
                    [report] = [item for item in plan["specialist_records"] if item[0] == "asset"]
                    assert report[2:6] == [legacy, legacy, 0, "ordinary"]
                else:
                    assert legacy not in ids
                    assert source["error_code"] == "thread_not_found"

    _run(tmp_path, journey, front_desk=True)


async def _landed(_route):
    return {"delivery": "landed"}


def test_home_opening_rolls_back_and_concurrent_first_sends_share_owner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "race-home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        h.composite.dispatch = _landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as web, operator(h, devices[1][1]) as phone:
                settings = {"name": thread_tags.PROTECTED_HOME}
                before = await web.rpc("thread_ledger.setting.set", **settings, value="on")
                assert before["value"] == "on"
                unrelated = await web.rpc("thread_ledger.thread.open", title="Ordinary thread", request_id="ordinary-conflict")
                rolled_back = await web.rpc("thread_ledger.setting.set", **settings, value="off")
                assert rolled_back["value"] == "off"
                assert (await web.rpc("thread_ledger.thread.show", thread_id=unrelated["thread_id"]))["title"] == "Ordinary thread"
                await web.rpc("thread_ledger.setting.set", **settings, value="on")
                admit = thread_home.admit

                def failed_open(*args):
                    admit(*args)
                    raise ValueError("fixture_interrupted_before_receipt")

                common = {"stream_id": COMPOSITE_CHAT, "thread_home_v2": True, "protected_home_v1": True}
                conflict = await web.rpc("send", **common, msg_id="ordinary-conflict", request_id="refused-collision",
                                         message="Do not reuse an ordinary opening")
                assert conflict["error_code"] == "thread_request_conflict"
                with monkeypatch.context() as fault:
                    fault.setattr(thread_home, "admit", failed_open)
                    failed = await web.rpc("send", **common, msg_id="interrupted", request_id="interrupted",
                                           message="Interrupted example")
                assert failed["error_code"] == "fixture_interrupted_before_receipt"
                assert await h.store.submit(lambda conn: conn.execute(
                    "SELECT count(*) FROM v2_assistant_home_threads").fetchone()[0]) == 0
                results = await asyncio.gather(
                    web.rpc("send", **common, msg_id="web-first", request_id="web-transport", message="Web example"),
                    phone.rpc("send", **common, msg_id="phone-first", request_id="phone-transport", message="Phone example"),
                )
                assert all(result.get("receipt_id") for result in results)
                assert results[0]["receipt_id"] != results[1]["receipt_id"]
                routes = [await input_row(h, input_id) for input_id in ("web-first", "phone-first")]
                owners = {json.loads(route["route_json"])["home_thread_id"] for route in routes}
                assert len(owners) == 1
                total = await h.store.submit(lambda conn: conn.execute("SELECT count(*) FROM v2_threads").fetchone()[0])
                assert total == 2

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("interruption", ["before_specialist", "after_specialist", "census", "binding"])
def test_home_question_delivery_survives_desk_vacancy_and_retry(tmp_path, monkeypatch, interruption):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home-questions.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="on")
        calls = []

        async def deliver(route):
            calls.append((route["route_target"], route["input_identity"]))
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        h.composite.home_question_state = h.server._assistant_home_question_state
        h.composite.home_question_recover = h.server._recover_assistant_home_question
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with services(h, tmp_path) as (notify, assets), clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as web, operator(h, devices[1][1]) as phone:
                frame = {"stream_id": COMPOSITE_CHAT, "thread_home_v2": True}
                saved = await web.rpc("send", **frame, msg_id="opening", message="Example request")
                assert saved.get("receipt_id")
                identity = json.loads((await input_row(h, "opening"))["route_json"])["home_thread_id"]
                await h.composite._run_worker()
                auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
                if interruption == "binding":
                    admit = thread_assets.admit
                    admitted = asyncio.Event()
                    release = asyncio.Event()

                    async def at_specialist_commit(*args, **kwargs):
                        result = await admit(*args, **kwargs)
                        admitted.set()
                        await release.wait()
                        return result

                    monkeypatch.setattr(thread_assets, "admit", at_specialist_commit)
                    ask = {**_ask("binding-fence-question", producer=SEAT_A),
                           "thread_id": identity, "_auth_context": auth}
                    publishing = asyncio.create_task(notify.prompt(ask))
                    try:
                        await asyncio.wait_for(admitted.wait(), 2)
                        assert h.store._front_desk_fence_owner is publishing
                        rebinding = asyncio.create_task(h.move_to_b())
                        release.set()
                        created, _ = await asyncio.gather(publishing, rebinding)
                        assert created["type"] == "prompt.ask.ok", created
                        question = await notify.prompt({"type": "prompt.status", "question_id": "binding-fence-question",
                                                        "_auth_context": OPERATOR})
                        assert question["question"]["author"]["stream_id"] == SEAT_A
                        assert question["question"]["handler"]["stream_id"] == SEAT_B
                        assert (await notify.prompt({**ask, "envelope": {**ask["envelope"],
                                                                       "question_id": "unverified-replay"}}))["error_code"]
                    finally:
                        release.set()
                        await publishing
                    return
                standalone = await notify.prompt({**_ask("home-thread-question", producer=SEAT_A),
                                                  "thread_id": identity, "_auth_context": auth})
                assert standalone["type"] == "prompt.ask.ok", standalone
                report = await assets.asset({"type": "asset.publish", "stream_id": SEAT_A, "asset_id": "home-report",
                                             "title": "Example report", "content_type": "report", "body": _body(),
                                             "thread_id": identity, "_auth_context": auth})
                assert report["type"] == "asset.publish.ok", report
                card = _ask("home-composite-question", producer=SEAT_A)
                composite = await h.server._assistant_question_operation("question.open", {
                    "composite_stream_id": COMPOSITE_CHAT, "request_id": "open-composite-question",
                    "_auth_context": auth,
                    "payload": {"thread_id": identity, "envelope": card["envelope"], "actions": card["actions"]},
                })
                assert composite["type"] == "prompt.ask.ok", composite
                assert composite["notification"]["question"]["assistant_home"]

                if interruption == "census":
                    paused = await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="off")
                    assert paused["value"] == "paused"
                    initial = await web.rpc("thread_ledger." + thread_home.CENSUS)
                    changed = await notify.prompt({"type": "prompt.answer", "question_id": "home-thread-question",
                                                   "selections": ["yes"], "_auth_context": OPERATOR})
                    assert changed["type"] == "prompt.answer.ok", changed
                    stale = await web.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on",
                                          home_revision=initial["revision"])
                    assert stale.get("error_code") == thread_home.AMBIGUOUS, stale
                    current = await web.rpc("thread_ledger." + thread_home.CENSUS)
                    assert current["revision"] != initial["revision"]
                    resumed = await web.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on",
                                            home_revision=current["revision"])
                    assert resumed.get("value") == "on", resumed
                    return

                await close_lead(h, auth | {"generation": h.gen[SEAT_A]})
                status = await notify.prompt({"type": "prompt.status", "question_id": "home-thread-question",
                                              "_auth_context": OPERATOR})
                assert status["question"]["handler"] is None
                assert status["question"]["state"] == "open"
                answer = await notify.prompt({"type": "prompt.answer", "question_id": "home-thread-question",
                                              "selections": ["yes"], "_auth_context": OPERATOR})
                assert answer["type"] == "prompt.answer.ok", answer
                assert await h.queue.drain_once(force=True) == 0

                await h.move_to_b()
                result = await assets.asset({"type": "asset.get", "stream_id": SEAT_A, "asset_id": "home-report",
                                             "_auth_context": OPERATOR})
                assert result["asset"]["author"] == {"stream_id": SEAT_A, "generation": h.gen[SEAT_A]}
                assert result["asset"]["handler"] == {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
                await notify.recover_once()
                assert await h.queue.drain_once(force=True) == 1

                async def lose_confirmation(*args):
                    if interruption == "after_specialist":
                        answer = await h.server._assistant_question_answer(*args)
                        assert answer["ok"], answer
                    return {"ok": False}

                response = dict(frame, msg_id="answer-card", message="Example response", reply_to_question_id="home-composite-question")
                h.composite.question_answer = lose_confirmation
                first = await phone.rpc("send", **response, request_id="send-answer")
                assert first.get("receipt_id"), first
                assert calls == [(SEAT_A, "opening")]
                if interruption == "before_specialist":
                    competing = await web.rpc("send", **dict(response, msg_id="different-answer", message="Another reply"),
                                              request_id="competing-answer")
                    assert competing.get("error_code") == "assistant_home_question_answer_pending", competing
                    assert await input_row(h, "different-answer") is None
                h.composite.question_answer = h.server._assistant_question_answer
                await h.composite.recover()
                await h.composite._run_worker()
                assert calls == [(SEAT_A, "opening"), (SEAT_B, "answer-card")]
                replay = await phone.rpc("send", **response, request_id="retry-answer")
                assert replay["receipt_id"] == first["receipt_id"]
                await h.composite._run_worker()
                assert calls == [(SEAT_A, "opening"), (SEAT_B, "answer-card")]
                assert await h.queue.drain_once(force=True) == 0
                assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("revocation", ["page", "heartbeat"])
def test_old_home_link_keeps_its_assistant_anchor_and_distinct_history_cursor(tmp_path, monkeypatch, revocation):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "earlier-home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        h.composite.dispatch = _landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as peer:
            common = {"stream_id": COMPOSITE_CHAT, "thread_home_v2": True}
            original = await peer.rpc("send", **common, msg_id="earlier", message="Earlier exchange")
            await h.composite._run_worker()
            route = await input_row(h, "earlier")
            alias = json.loads(route["route_json"])["home_thread_id"]
            async with seat(h, SEAT_A) as desk:
                final = await desk("assistant.publish", request_id="publish:" + route["dispatch_id"],
                                   composite_stream_id=COMPOSITE_CHAT, dispatch_id=route["dispatch_id"],
                                   reply_to_message_id="earlier", publish_kind="prose",
                                   response_state="final", message="Earlier reply", owes="none")
                assert final.get("event_id"), final
            current = await peer.rpc("thread_ledger.thread.show", thread_id=alias)
            finished = await peer.rpc("thread_ledger.thread.finish", thread_id=alias,
                                      expected_revision=current["revision"], reason="Example exchange complete",
                                      evidence="publication:publish:" + route["dispatch_id"])
            assert finished.get("state") == "finished", finished
            assert (await peer.rpc("send", **common, msg_id="latest", message="Current exchange"))["receipt_id"]
            latest = await input_row(h, "latest")
            owner = json.loads(latest["route_json"])["home_thread_id"]
            assert owner != alias
            enabled = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on")
            assert enabled["value"] == "on"
            unavailable = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias)
            assert unavailable["error_code"] == "thread_not_found"
            await rpc(h, "setting.set", name=thread_tags.SHARED_HOME_HISTORY, value="on")
            anchored = await peer.rpc("thread_ledger." + thread_home.RESOLVE, thread_id=alias)
            assert (anchored["thread_id"], anchored["message_id"], anchored["daemon_seq"]) == (
                owner, "earlier", original["assistant_composite"]["event_id"])
            assert anchored["earlier_history"] is True
            first = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, limit=1)
            second = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, limit=1, after_key=first["next_key"])
            assert first["entries"] and second["entries"] and first["next_key"] != second["next_key"]
            assert identify(first) != identify(second)
            ledger_anchor = anchored.get("ledger_anchor")
            assert ledger_anchor and ledger_anchor[1:] == ["earlier", "operator_message", COMPOSITE_CHAT], anchored
            assert first["next_key"] != ledger_anchor
            seek = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, anchor_key=ledger_anchor, limit=1)
            assert identify(seek) == ("operator_message", COMPOSITE_CHAT, "earlier")
            assert seek["next_key"] == ledger_anchor
            forged = [ledger_anchor[0], "latest", *ledger_anchor[2:]]
            wrong_source = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, anchor_key=forged, limit=1)
            assert wrong_source["error_code"] == "thread_not_found"
            page = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias)
            event = next(row for row in page["entries"] if row["subject_kind"] == "thread_event")
            ledger_only = [event[name] for name in ("happened_at", "subject_id", "subject_kind", "subject_stream")]
            linked = await peer.rpc("thread_ledger." + thread_home.RESOLVE, thread_id=alias, ledger_anchor=ledger_only)
            assert linked.get("ledger_anchor") == ledger_only and not linked.get("message_id"), linked
            fetched = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, anchor_key=ledger_only, limit=1)
            assert identify(fetched) == (event["subject_kind"], event["subject_stream"], event["subject_id"])
            assert (first["source_thread_id"], first["stream_id"]) == (alias, COMPOSITE_CHAT)
            assert (await peer.rpc("thread_ledger.timeline", thread=alias))["error_code"] == "thread_not_found"
            no_other_scope = await peer.rpc("thread_ledger." + thread_home.RESOLVE, thread_id=alias, message_id="latest")
            assert no_other_scope["error_code"] == "thread_not_found"
            stream = await peer.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
            assert [event["message_id"] for event in stream["events"] if event.get("message_id") == "earlier"] == ["earlier"]
            if revocation == "heartbeat":
                assert (await peer.rpc("ping"))["type"] == "pong"
            h.server.operator_credential_registry.revoke(devices[0][0])
            if revocation == "heartbeat":
                with pytest.raises(ConnectionClosed) as closed:
                    await peer.rpc("ping")
                assert closed.value.rcvd.code == 1008
            else:
                denied = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, after_key=first["next_key"])
                assert denied.get("error_code") and "entries" not in denied and "next_key" not in denied
            async with operator(h, devices[1][1]) as current:
                preserved = await current.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, limit=1,
                                              after_key=first["next_key"])
                assert identify(preserved) == identify(second)

    def identify(page):
        row, = page["entries"]
        return row["subject_kind"], row["subject_stream"], row["subject_id"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("mode", ["active", "paused", "concurrent", "competing_reply"])
def test_home_report_submit_keeps_one_original_question_action(tmp_path, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PENTACLE_REPORT_SCHEMA_2", "1")
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home-report.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="on")
        calls = []

        async def deliver(route):
            calls.append((route["route_target"], route["input_identity"]))
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with services(h, tmp_path) as (notify, assets), clients(h, tmp_path) as devices:
            h.server.handlers.update(assets.wire_handlers())
            async with operator(h, devices[0][1]) as web, operator(h, devices[1][1]) as phone:
                saved = await web.rpc("send", stream_id=COMPOSITE_CHAT, thread_home_v2=True,
                                      msg_id="opening", message="Example request")
                assert saved.get("receipt_id"), saved
                origin = json.loads((await input_row(h, "opening"))["route_json"])["home_thread_id"]
                await h.composite._run_worker()
                auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
                published = await assets.asset({"type": "asset.publish", "stream_id": SEAT_A,
                                                "asset_id": "home-review", "title": "Example review",
                                                "content_type": "report", "body": json.dumps(report_document("pool")),
                                                "thread_id": origin, "_auth_context": auth})
                assert published["type"] == "asset.publish.ok", published
                card = _card(SEAT_A, 1, asset_id="home-review")
                question_id = "home-review-card"
                question = _ask(question_id, producer=SEAT_A, options=card["options"])
                question["envelope"]["card"] = card["card"]
                offered = await h.server._assistant_question_operation("question.open", {
                    "composite_stream_id": COMPOSITE_CHAT, "request_id": "open-review-card", "_auth_context": auth,
                    "payload": {"thread_id": origin, "envelope": question["envelope"], "actions": question["actions"]},
                })
                assert offered["type"] == "prompt.ask.ok", offered
                if mode != "concurrent":
                    await h.move_to_b()
                target = {"stream_id": SEAT_A, "asset_id": "home-review", "expected_revision": 1}
                accepted = await web.rpc("asset.section.accept", **target, section_id="pool", accepted=True)
                assert accepted["type"] == "asset.section.accept.ok", accepted
                if mode == "competing_reply":
                    async def interrupt_answer(*args):
                        return {"ok": False}

                    h.composite.home_question_state = h.server._assistant_home_question_state
                    h.composite.question_answer = interrupt_answer
                    earlier = await web.rpc("send", stream_id=COMPOSITE_CHAT, thread_home_v2=True,
                                            msg_id="original-report-question-reply", reply_to_question_id=question_id,
                                            message="Example original report reply")
                    assert earlier.get("receipt_id"), earlier
                if mode == "paused":
                    paused = await web.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="off")
                    assert paused["value"] == "paused"
                submission = dict(target, question_id=question_id, submit_id="home-review-receipt")
                if mode == "concurrent":
                    submitting = asyncio.Event()
                    recovering = asyncio.Event()
                    publish_owner = asyncio.Event()
                    rebind_started = asyncio.Event()
                    release = asyncio.Event()
                    original_intake = h.composite.accept_input
                    original_fence = thread_assets.admission_fence
                    delivery_lock_at_intake = []

                    async def defer_review_delivery(*args, **kwargs):
                        delivery_lock_at_intake.append(assets._delivery_lock.locked())
                        submitting.set()
                        if len(delivery_lock_at_intake) == 2:
                            recovering.set()
                        await release.wait()
                        return await original_intake(*args, **kwargs)

                    @asynccontextmanager
                    async def observe_publish(ledger):
                        async with original_fence(ledger):
                            publish_owner.set()
                            yield

                    async def replace_desk():
                        async with h.composite._binding_lock:
                            rebind_started.set()
                            await h.move_to_b()

                    with monkeypatch.context() as patch:
                        patch.setattr(h.composite, "accept_input", defer_review_delivery)
                        patch.setattr(thread_assets, "admission_fence", observe_publish)
                        submit_task = asyncio.create_task(phone.rpc("asset.review.submit", **submission))
                        owned = [submit_task]
                        try:
                            await asyncio.wait_for(submitting.wait(), timeout=5)
                            assert delivery_lock_at_intake == [False]
                            recovery_task = asyncio.create_task(assets.recover_submits(bound_only=True))
                            owned.append(recovery_task)
                            await asyncio.wait_for(recovering.wait(), timeout=5)
                            assert delivery_lock_at_intake == [False, False]
                            publish_task = asyncio.create_task(assets.asset({"type": "asset.publish", "stream_id": SEAT_A,
                                "asset_id": "concurrent-review", "title": "Independent report", "content_type": "report",
                                "body": json.dumps(report_document("pool")), "thread_id": origin, "_auth_context": auth}))
                            owned.append(publish_task)
                            await asyncio.wait_for(publish_owner.wait(), timeout=5)
                            rebind_task = asyncio.create_task(replace_desk())
                            owned.append(rebind_task)
                            await asyncio.wait_for(rebind_started.wait(), timeout=5)
                            release.set()
                            _, pending = await asyncio.wait(owned, timeout=2)
                            assert not pending, "Submit, report publish and desk rebind did not settle"
                            submitted = submit_task.result()
                            recovery_task.result()
                            assert publish_task.result()["type"] == "asset.publish.ok"
                        finally:
                            release.set()
                            for task in owned:
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(*owned, return_exceptions=True)
                else:
                    submitted = await phone.rpc("asset.review.submit", **submission)
                assert submitted["type"] == "asset.review.submit.ok", submitted
                assert submitted["outcome"] == "accept"
                assert submitted["delivery_status"] == "pending"
                if mode == "competing_reply":
                    h.composite.question_answer = h.server._assistant_question_answer
                    h.composite.home_question_recover = h.server._recover_assistant_home_question
                    await assets.recover_submits(bound_only=True)
                    await h.composite._run_worker()
                    await assets.recover_submits(bound_only=True)
                    answer = await notify.prompt({"type": "prompt.status", "question_id": question_id,
                                                  "_auth_context": OPERATOR})
                    assert answer["question"]["state"] == "answered"
                    assert answer["question"]["answer"]["source"]["message_id"] == "original-report-question-reply"
                    replay = await phone.rpc("send", stream_id=COMPOSITE_CHAT, thread_home_v2=True,
                                             msg_id="original-report-question-reply", reply_to_question_id=question_id,
                                             message="Example original report reply")
                    assert replay.get("receipt_id") == earlier["receipt_id"], replay
                    retried = await web.rpc("asset.review.submit", **submission)
                    assert retried["submit_id"] == submitted["submit_id"]
                    assert retried["delivery_status"] == "superseded"
                    await h.composite._run_worker()
                    assert calls == [(SEAT_A, "opening"), (SEAT_B, "original-report-question-reply")]
                    assert await h.queue.drain_once(force=True) == 0
                    return
                if mode == "paused":
                    await h.composite._run_worker()
                    assert calls == [(SEAT_A, "opening")]
                    census = await web.rpc("thread_ledger." + thread_home.CENSUS)
                    resumed = await web.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on",
                                            home_revision=census["revision"])
                    assert resumed.get("value") == "on", resumed
                    await assets.recover_submits(bound_only=True)
                await h.composite._run_worker()
                await assets.recover_submits(bound_only=True)
                retried = await web.rpc("asset.review.submit", **submission)
                assert retried["submit_id"] == submitted["submit_id"]
                assert retried["delivery_status"] == "delivered"
                answer = await notify.prompt({"type": "prompt.status", "question_id": question_id, "_auth_context": OPERATOR})
                assert answer["question"]["state"] == "answered"
                source = answer["question"]["answer"]["source"]
                assert source["report_submit_id"] == submitted["submit_id"]
                assert calls == [(SEAT_A, "opening"), (SEAT_B, source["message_id"])]
                assert await h.queue.drain_once(force=True) == 0

    _run(tmp_path, journey, front_desk=True)


def test_pending_answer_lookup_preserves_route_wake_with_stalled_reader(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "wake.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        assert (await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on"))["value"] == "on"
        h.composite.home_question_recover = h.server._recover_assistant_home_question
        delivered = []

        async def dispatch(route):
            delivered.append((route["route_target"], route["input_identity"]))
            return {"delivery": "landed"}

        h.composite.dispatch = dispatch
        reader_held = threading.Event()
        reader_release = threading.Event()
        lookup_started = asyncio.Event()
        lookup_release = asyncio.Event()
        pending = h.store.pending_assistant_home_answers

        async def observe_lookup(stream_id):
            lookup_started.set()
            await lookup_release.wait()
            try:
                return await pending(stream_id)
            finally:
                reader_release.set()

        def hold_reader(_conn):
            reader_held.set()
            if not reader_release.wait(10):
                raise AssertionError("fixture did not release its feature reader")

        monkeypatch.setattr(h.store, "pending_assistant_home_answers", observe_lookup)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as peer:
            with monkeypatch.context() as patch:
                patch.setattr(h.composite, "_wake_worker", lambda: None)
                receipt = await peer.rpc("send", stream_id=COMPOSITE_CHAT, thread_home_v2=True,
                                         msg_id="reader-wake", message="Example queued message")
                assert receipt.get("receipt_id"), receipt
            assert (await input_row(h, "reader-wake"))["routing_state"] == "queued"
            blocker = asyncio.create_task(h.store.read_feature(hold_reader))
            try:
                assert await asyncio.to_thread(reader_held.wait, 2)
                h.composite.wake_route_worker()
                worker = h.composite._worker
                await asyncio.wait_for(lookup_started.wait(), 2)
                h.composite.wake_route_worker()
                assert h.composite._worker_rewake is True
                lookup_release.set()
                outcome = await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 7)
            finally:
                lookup_release.set()
                reader_release.set()
                with suppress(FeatureReadTimeout):
                    await blocker
            assert await h.store.read_feature(lambda conn: conn.execute("SELECT 1").fetchone()[0]) == 1
            row = await input_row(h, "reader-wake")
            assert delivered == [(SEAT_A, "reader-wake")], (outcome, row["routing_state"])
            assert outcome == [None]
            assert h.composite._worker is worker

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("commits", [False, True])
def test_interrupted_specialist_reservation_reconciles_original_effect(tmp_path, monkeypatch, commits):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "reservation.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="on")
        async with services(h, tmp_path) as (notify, _), clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as peer:
                saved = await peer.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="previous-home-input",
                                       thread_home_v2=True, message="Example earlier input")
                assert saved.get("receipt_id"), saved
                row = await input_row(h, "previous-home-input")
                identity = json.loads(row["route_json"])["home_thread_id"]
                setting = {"name": thread_tags.PROTECTED_HOME}
                assert (await peer.rpc("thread_ledger.setting.set", **setting, value="on"))["value"] == "on"
                call = notify._db.call

                async def interrupt(method, *args, **kwargs):
                    if method == "create_agent_question":
                        if commits:
                            await call(method, *args, **kwargs)
                        raise InterruptedError("fixture lost specialist outcome")
                    return await call(method, *args, **kwargs)

                auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
                ask = {**_ask("reserved-question", producer=SEAT_A), "thread_id": identity, "_auth_context": auth}
                with monkeypatch.context() as patch:
                    patch.setattr(notify._db, "call", interrupt)
                    try:
                        attempt = await notify.prompt(ask)
                        assert attempt.get("type") != "prompt.ask.ok"
                    except InterruptedError:
                        pass
                before = await call("get_agent_question", "reserved-question")
                assert bool(before) == commits
                stopped = await peer.rpc("thread_ledger.setting.set", **setting, value="off")
                assert stopped.get("value") == ("paused" if commits else "off"), stopped
                evidence = await h.store.submit(lambda conn: conn.execute("""
                    SELECT committed FROM v2_assistant_home_specialist_writes
                    WHERE kind='question' AND item_id='reserved-question'""").fetchone())
                if commits:
                    assert evidence is not None and evidence["committed"] == 1
                    # The earlier direct dispatch is part of the census revision.
                    await asyncio.wait_for(h.composite._worker, 5)
                    census = await peer.rpc("thread_ledger." + thread_home.CENSUS)
                    resumed = await peer.rpc("thread_ledger.setting.set", **setting, value="on", home_revision=census["revision"])
                    assert resumed.get("value") == "on", resumed
                    replay = await notify.prompt(ask)
                    assert replay["question"]["notification_id"] == before["notification_id"]
                else:
                    assert evidence is None

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["question", "report", "composite"])
def test_desk_item_uses_existing_home_only(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "item-home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        install_transcript(h, monkeypatch)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="on")
        h.composite.dispatch = _landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        async with services(h, tmp_path) as (notify, assets), clients(h, tmp_path) as devices:
            async def submit(key, **destination):
                if kind == "report":
                    return await assets.asset(dict(type="asset.publish", stream_id=SEAT_A, asset_id=key,
                        title="Review", content_type="report", body=_body(), _auth_context=auth, **destination))
                card = _ask(key, producer=SEAT_A)
                if kind == "question":
                    return await notify.prompt(dict(card, _auth_context=auth, **destination))
                return await h.server._assistant_question_operation("question.open", {
                    "composite_stream_id": COMPOSITE_CHAT, "request_id": key, "_auth_context": auth,
                    "payload": dict(envelope=card["envelope"], actions=card["actions"], **destination),
                })

            before = await h.ledger.request("thread.list", {}, OPERATOR)
            assert (await submit("missing"))["type"].endswith(".error")
            assert (await h.ledger.request("thread.list", {}, OPERATOR))["threads"] == before["threads"]
            async with operator(h, devices[0][1]) as web:
                saved = await web.rpc("send", stream_id=COMPOSITE_CHAT, thread_home_v2=True,
                                       msg_id="home-first", message="Example request")
                assert saved.get("receipt_id")
            home = json.loads((await input_row(h, "home-first"))["route_json"])["home_thread_id"]
            other = await opened(h, "Other work")
            def threads(conn):
                return {row[0] for row in conn.execute("SELECT thread_id FROM v2_threads")}
            assert await h.ledger.write(threads) == {home, other}
            for wrong in (other, "new"):
                denied = await submit("wrong", thread_id=wrong)
                assert denied["type"].endswith(".error"), denied
            assert await notify._db.call("get_agent_question", "wrong") is None
            assert not await assets.report_row(SEAT_A, "wrong")
            saved = await submit("item")
            assert saved["type"].endswith(".ok"), saved
            record = "asset" if kind == "report" else "question"
            assert saved[record]["origin_thread_id"] == home
            retry = await submit("item", thread_id=home)
            assert retry[record]["origin_thread_id"] == home
            if kind == "report":
                assert saved[record]["revision"] == retry[record]["revision"] == 1
            else:
                assert saved[record]["notification_id"] == retry[record]["notification_id"]
            assert await h.ledger.write(threads) == {home, other}
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["ruled", "inflight", "goal", "report", "stale"])
def test_desk_home_canonical_replay(tmp_path, monkeypatch, case):
    from test_thread_assets import enable as enable_assets, protected_home
    from work_goal_tracking import QUESTION_PREFIX

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "home-replay.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await enable_assets(h, "on")
        async with services(h, tmp_path) as (notify, assets):
            home = await protected_home(h, tmp_path, monkeypatch)
            auth = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            notify._assistant_binding = h.composite.binding
            ask = dict(_ask("home-card", producer=SEAT_A), _auth_context=auth)
            if case == "report":
                report = dict(type="asset.publish", stream_id=SEAT_A, title="Findings",
                              body=_body(), _auth_context=auth)
                missing = await assets.asset(dict(report, content_type="report"))
                assert missing["type"] == "asset.error" and missing["message"] == "thread_asset_id_required"
                for spelling in ("content_type", "type_hint"):
                    saved = await assets.asset(dict(report, asset_id="stable", **{spelling: "report"}))
                    assert saved["type"] == "asset.publish.ok", saved
                    assert saved["asset"]["origin_thread_id"] == home
                    assert saved["asset"]["revision"] == 1
                return
            if case == "goal":
                key = f"{QUESTION_PREFIX}g_{'a' * 24}:{'b' * 32}"
                ids = set()
                for value in (key, f" {key} "):
                    saved = await notify.prompt(dict(ask, envelope=dict(ask["envelope"], dedup_key=value)))
                    assert saved["type"] == "prompt.ask.ok", saved
                    assert not saved["question"].get("origin_thread_id")
                    ids.add(saved["question"]["notification_id"])
                assert len(ids) == 1
                return

            notify._lane_rulings = h.server.lane_rulings
            destinations = ({}, {"thread_id": home})
            held = []
            if case == "inflight":
                publish = notify._prompt_publish

                async def during_publish(*args, **kwargs):
                    for dest in destinations:
                        # The outer prompt already holds the host-transfer lock.
                        held.append(await asyncio.wait_for(notify._prompt_locked(dict(ask, **dest)), timeout=3))
                    return await publish(*args, **kwargs)

                monkeypatch.setattr(notify, "_prompt_publish", during_publish)
            saved = await notify.prompt(ask)
            assert saved["type"] == "prompt.ask.ok", saved
            assert saved["question"]["origin_thread_id"] == home
            async def ruling():
                return await notify._lane_rulings.question_row(SEAT_A, h.gen[SEAT_A], "home-card")

            row = await ruling()
            assert row["state"] == "done"
            if case == "inflight":
                assert len(held) == 2
                assert all(reply["type"] == "prompt.ask.held" and reply.get("publishing") for reply in held), held
            assert (await notify.prompt(dict(ask, thread_id="new")))["type"] == "prompt.error"
            changed = dict(ask, envelope=dict(ask["envelope"], title="Changed"), thread_id=home)
            assert (await notify.prompt(changed))["type"] == "prompt.error"
            if case == "stale":
                await h.move_to_b()
            for dest in destinations:
                retry = await notify.prompt(dict(ask, **dest))
                if case == "stale":
                    assert retry["type"] == "prompt.error", retry
                else:
                    assert retry["type"] == "prompt.ask.ok", retry
                    assert retry["question"]["notification_id"] == saved["question"]["notification_id"]
            assert (await ruling())["intent_digest"] == row["intent_digest"]

    _run(tmp_path, journey, front_desk=True)


def test_home_publication_lookup_reads_only_the_named_publications(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def body(h):
        await prepare(h)
        home, plain = await opened(h, "Home"), await opened(h, "Ordinary")
        event_ids = {}

        def publish(conn, key, thread, *, stream=COMPOSITE_CHAT, merged=None):
            event_ids[key] = 1000 + len(event_ids)
            conn.execute("""INSERT INTO v2_assistant_composite_publications
                (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,event_id,created_at,merged_into_event_id)
                VALUES (?,?,'digest',?,'dispatch',?,'2026-01-01',?)""",
                         (key, stream, json.dumps({"thread_id": thread}), event_ids[key], merged))

        def seed(conn):
            with conn:
                conn.execute("INSERT INTO v2_assistant_home_threads VALUES (?,?,0,0)", (COMPOSITE_CHAT, home))
                publish(conn, "home", home)
                publish(conn, "ordinary", plain)
                publish(conn, "occurrence", plain)
                publish(conn, "merged", home, merged=1)
                publish(conn, "foreign", home, stream=SEAT_A)
                for stream, key in ((COMPOSITE_CHAT, "occurrence"), (COMPOSITE_CHAT, "unknown"), (SEAT_A, "ordinary")):
                    conn.execute("INSERT INTO v2_assistant_home_occurrences VALUES ('publication',?,?,?)", (stream, key, plain))
        await h.store.submit(seed)

        def look(conn, *keys, stream=COMPOSITE_CHAT):
            return thread_home.history_publications(conn, stream, ["publication:" + key for key in keys])

        def found(*keys):
            return {"publication:" + key: event_ids[key] for key in keys}

        def results(conn):
            for key in ("home", "occurrence"):
                assert look(conn, key) == found(key)
            for key in ("ordinary", "merged", "foreign", "unknown"):
                assert look(conn, key) == {}, key
            assert look(conn, "home", "home", "unknown", "occurrence", "merged") == found("home", "occurrence")
            assert look(conn) == {} == thread_home.history_publications(conn, COMPOSITE_CHAT, ["home"])
            assert look(conn, "home", stream=SEAT_A) == {} == look(conn, "home", stream="missing:stream")

        def steps(conn):
            count = 0

            def step():
                nonlocal count
                count += 1
            conn.set_progress_handler(step, 1)
            try:
                assert look(conn, "home") == found("home")
            finally:
                conn.set_progress_handler(None, 0)
            return count
        await h.store.submit(results)
        few = await h.store.submit(steps)

        def grow(conn):
            with conn:
                for index in range(2000):
                    publish(conn, f"more-{index}", plain)
        await h.store.submit(grow)
        await h.store.submit(results)
        assert await h.store.submit(steps) <= few + 10

    _run(tmp_path, body, front_desk=True)
