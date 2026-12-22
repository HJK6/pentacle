"""Thread direction on an authorized, disposable primary assistant history."""
import json
import hashlib
import sqlite3
from unittest.mock import AsyncMock

import pytest

import assistant_thread_origins as origins
import server
from test_advisor_rule_forward import operator, input_row
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_assistant_home_protection import seat
from test_thread_direct import prepare
from test_thread_record import opened, rpc
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def history(client, **fields):
    request_id = "thread-origin-page-" + str(len(client.sent))
    await client.send({"type": "request_stream_events", "stream_id": COMPOSITE_CHAT,
                       "request_id": request_id, **fields})
    events = []
    while True:
        frame = await client.recv()
        if frame.get("request_id") != request_id:
            continue
        assert frame["type"] in {"request_stream_events.ok", "request_stream_events.chunk"}, frame
        events[0:0] = frame["events"]
        if frame["type"] == "request_stream_events.ok":
            return events


def direction(events):
    return {e["message_id"]: e["raw"]["thread_origin"] for e in events
            if "thread_origin" in (e.get("raw") or {})}


async def assert_ordinary_audience(h, client, phone, credential, first, other, published, expected):
    """A corrupt destination tag cannot disclose direct or protected membership."""
    def retag(conn, identity):
        conn.execute("UPDATE v2_thread_tags SET target_id=? WHERE target_kind='thread' "
                     "AND subject_kind='operator_message' AND subject_stream=? AND subject_id='classified' "
                     "AND retired_at IS NULL", (identity, COMPOSITE_CHAT))

    def private(conn):
        with conn:
            conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                         (other, "synthetic-private", "operator:" + credential, "fixture", "{}"))
            retag(conn, other)
    await h.store.submit(private)
    async with operator(h, phone) as secondary:
        redacted = await secondary.rpc("thread_ledger.thread.show", thread_id=other)
        assert redacted.get("title") == "Private thread", redacted
        assert "filing" not in redacted
        base = await history(secondary)
        tagged = await history(secondary, include_thread_origins=True)
        assert direction(tagged) == {published: expected[published]}
        assert origins.strip_origins(tagged) == base
    assert direction(await history(client, include_thread_origins=True)) == {published: expected[published]}

    # Scope the other registered device to a different stream; flags cannot grant
    # primary history on top of this ordinary authorization error.
    _, foreign_envelope = h.server.operator_credential_registry.issue(
        "pentacle-mobile", scope={"stream": SEAT_A})
    async with operator(h, foreign_envelope) as restricted:
        base = await restricted.rpc("request_stream_events", stream_id=COMPOSITE_CHAT)
        tagged = await restricted.rpc("request_stream_events", stream_id=COMPOSITE_CHAT,
                                      include_thread_origins=True)
        assert base.get("error_code") and tagged.get("error_code") == base["error_code"]
        assert "events" not in base and "events" not in tagged

    def protected(conn):
        with conn:
            conn.execute("DELETE FROM v2_thread_direct_starts WHERE thread_id=?", (other,))
            conn.execute("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical,used) "
                         "VALUES (?,?,0,0)", (COMPOSITE_CHAT, other))
    await h.store.submit(protected)
    assert direction(await history(client, include_thread_origins=True)) == {published: expected[published]}

    def restore(conn):
        with conn:
            conn.execute("DELETE FROM v2_assistant_home_threads WHERE thread_id=?", (other,))
            retag(conn, first)
    await h.store.submit(restore)
    assert direction(await history(client, include_thread_origins=True)) == expected


async def assert_optional_failure(h, client, publication, expected, monkeypatch):
    """Malformed and missing optional sources keep the original wire page usable."""
    def damage(conn):
        key = publication["publication_key"]
        prior = conn.execute("SELECT canonical_payload_json,payload_digest FROM v2_assistant_composite_publications "
                             "WHERE publication_key=?", (key,)).fetchone()
        # The digest matches the malformed stored JSON, so decoding is actually exercised.
        bad = "{"
        with conn:
            conn.execute("UPDATE v2_assistant_composite_publications SET canonical_payload_json=?,payload_digest=? "
                         "WHERE publication_key=?", (bad, hashlib.sha256(bad.encode()).hexdigest(), key))
        return tuple(prior)
    prior = await h.store.submit(damage)
    try:
        base = await history(client)
        tagged = await history(client, include_thread_origins=True)
        assert direction(tagged) == {"classified": expected["classified"]}
        assert origins.strip_origins(tagged) == base
    finally:
        def restore(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_publications SET canonical_payload_json=?,payload_digest=? "
                             "WHERE publication_key=?", (*prior, publication["publication_key"]))
        await h.store.submit(restore)

    def unavailable(*_):
        raise sqlite3.OperationalError("synthetic optional source unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(origins, "_annotate", unavailable)
        assert await history(client, include_thread_origins=True) == await history(client)


def test_operator_page_only_proven_directions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        h.composite.thread_ledger = h.ledger
        first = await opened(h, "First")
        other = await opened(h, "Second")
        await rpc(h, "setting.set", name="thread.lead.publish.mode", value="post")
        desk = {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
        await rpc(h, "thread.lead.set", desk, thread_id=first, stream=SEAT_B)

        async def deliver(route):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        h.composite.broadcast = AsyncMock()
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as ((credential, envelope), (phone_credential, phone)):
            async with operator(h, envelope) as client:
                for identity in ("classified", "unfiled"):
                    saved = await client.rpc("send", stream_id=COMPOSITE_CHAT,
                                             msg_id=identity, message="Equal synthetic words")
                    assert saved.get("receipt_id"), saved
                await h.composite._run_worker()
                classified = await input_row(h, "classified")
                assert classified["delivery_state"] == "landed"
                subject = dict(subject="operator_message:classified", stream=COMPOSITE_CHAT)
                async with seat(h, SEAT_A) as front_desk:
                    classification = await front_desk(
                        "assistant.classify", request_id="classify:" + classified["dispatch_id"],
                        dispatch_id=classified["dispatch_id"],
                        inputs={"classified": {"tags": ["thread:" + first]},
                                "unfiled": {"tags": ["general_question"]}})
                    assert classification.get("status") == "committed", classification
                async with seat(h, SEAT_B) as lead:
                    publication = await lead("thread_ledger.thread.post", thread_id=first,
                                             key="first", message="Lead update")
                    assert publication.get("event_id"), publication
                pub = "publication:" + publication["publication_key"]
                unfiled = await input_row(h, "unfiled")
                async with seat(h, SEAT_A) as front_desk:
                    plain = await front_desk("assistant.publish", request_id="publish:" + unfiled["dispatch_id"],
                                             composite_stream_id=COMPOSITE_CHAT,
                                             dispatch_id=unfiled["dispatch_id"], reply_to_message_id="unfiled",
                                             publish_kind="prose", response_state="final",
                                             message="Lead update", owes="none")
                    assert plain.get("event_id"), plain

                expected = {"classified": {"direction": "for", "thread_id": first},
                            pub: {"direction": "from", "thread_id": first}}
                base = await history(client)
                assert direction(base) == {}
                tagged = await history(client, include_thread_origins=True)
                assert direction(tagged) == expected
                assert len(tagged) == len(base)
                assert [{**e, "raw": {k: v for k, v in e["raw"].items() if k != "thread_origin"}}
                        for e in tagged] == base
                chunked = await history(client, include_thread_origins=True, chunk_limit=1)
                assert chunked == tagged
                assert await history(client, include_thread_origins=True,
                                     before_daemon_seq=chunked[-1]["daemon_seq"]) == tagged[:-1]
                assert direction(await history(client, include_thread_origins="true")) == {}
                assert direction(await history(client, include_thread_origins=True, limit=1)) == {}
                assert all(not direction([call.args[0]["event"]]) for call in h.composite.broadcast.await_args_list
                           if call.args[0].get("type") == "chat.event")

                _, scope = h.server.operator_credential_registry.issue(
                    "pentacle-mobile", scope={"stream": COMPOSITE_CHAT})
                async with operator(h, scope) as scoped:
                    assert direction(await history(scoped, include_thread_origins=True)) == {}
                async with seat(h, SEAT_B) as unauthorized:
                    before = await unauthorized("request_stream_events", stream_id=COMPOSITE_CHAT)
                    after = await unauthorized("request_stream_events", stream_id=COMPOSITE_CHAT,
                                               include_thread_origins=True)
                    assert before["type"] == after["type"] in {"request_stream_events.ok", "request_stream_events.error"}
                    assert before.get("error_code") == after.get("error_code")
                    assert origins.strip_origins(after.get("events", [])) == before.get("events", [])
                    assert direction(after.get("events", [])) == {}
                await assert_optional_failure(h, client, publication, expected, monkeypatch)
                await assert_ordinary_audience(h, client, phone, credential, first, other, pub, expected)

                # Altered packet identities and an invented field cannot establish a direction.
                def changed_events(conn):
                    source = next(e for e in base if e["message_id"] == "classified")
                    forged = {**source, "daemon_seq": source["daemon_seq"] + 1,
                              "raw": {**source["raw"], "thread_origin": expected["classified"]}}
                    other_stream = {**source, "stream_id": SEAT_A}
                    return origins._annotate(conn, COMPOSITE_CHAT,
                                             origins.strip_origins([forged, other_stream]))
                assert direction(await h.store.read_feature(changed_events)) == {}

                # Corrupt the optional source evidence in the disposable fixture.
                # The wire copy loses only the now-unproved label.
                def forge(conn):
                    row = conn.execute("SELECT event_json FROM session_event_tail WHERE event_id=?",
                                       (plain["event_id"],)).fetchone()
                    event = json.loads(row[0])
                    event["raw"]["thread_origin"] = expected[pub]
                    with conn:
                        conn.execute("UPDATE session_event_tail SET event_json=? WHERE event_id=?",
                                     (json.dumps(event), plain["event_id"]))
                await h.store.submit(forge)
                assert direction(await history(client)) == {}
                assert direction(await history(client, include_thread_origins=True)) == expected

                def change_route(conn, state):
                    with conn:
                        conn.execute("UPDATE v2_assistant_composite_routes SET delivery_state=? "
                                     "WHERE stream_id=? AND input_identity='classified'", (state, COMPOSITE_CHAT))
                await h.store.submit(lambda c: change_route(c, "failed"))
                assert direction(await history(client, include_thread_origins=True)) == {pub: expected[pub]}
                await h.store.submit(lambda c: change_route(c, "landed"))

                def change_writer(conn, value):
                    with conn:
                        conn.execute("UPDATE session_event_tail SET event_json=json_set(event_json,"
                                     "'$.raw.published_by.generation',?) WHERE event_id=?",
                                     (value, publication["event_id"]))
                await h.store.submit(lambda c: change_writer(c, "mismatched-generation"))
                assert direction(await history(client, include_thread_origins=True)) == {
                    "classified": expected["classified"]}
                await h.store.submit(lambda c: change_writer(c, h.gen[SEAT_B]))

                # When the extra field would exceed a frame's singleton budget,
                # preserve the full ordinary event. Use an actual wire-sized frame.
                target = next(e for e in base if e["message_id"] == pub)
                request_id = "budget"
                generation = (await h.store.fetch_session(*COMPOSITE_CHAT.split(":")))["session_generation"]
                header = server._event_frame_parts(frame_type="request_stream_events.chunk",
                                                   request_id=request_id, stream_id=COMPOSITE_CHAT,
                                                   complete=False, session_generation=generation)
                budget = sum(map(len, header)) + len(server._json_bytes(target))
                with monkeypatch.context() as patch:
                    patch.setattr(server, "STREAM_EVENTS_FRAME_BUDGET_BYTES", budget)
                    page = await client.rpc("request_stream_events", stream_id=COMPOSITE_CHAT,
                                            request_id=request_id, include_thread_origins=True,
                                            before_daemon_seq=target["daemon_seq"] + 1, limit=1)
                    assert page["events"] == [target]

                await rpc(h, "tag.add", **subject, tag="thread:" + other)
                assert direction(await history(client, include_thread_origins=True)) == {pub: expected[pub]}
                await rpc(h, "tag.remove", **subject, tag="thread:" + first)
                expected["classified"]["thread_id"] = other
                await rpc(h, "tag.remove", **subject, tag="thread:" + other, none_reason="No thread selected")
                assert direction(await history(client, include_thread_origins=True)) == {pub: expected[pub]}
                await rpc(h, "tag.add", **subject, tag="thread:" + other)
                await rpc(h, "thread.rename", thread_id=first, title="Renamed")
                await rpc(h, "thread.lead.clear", desk, thread_id=first)
                assert direction(await history(client, include_thread_origins=True)) == expected
                async with operator(h, phone) as reconnected:
                    assert direction(await history(reconnected, include_thread_origins=True)) == expected

                # Revoke between pages of one request. The first page was authorized;
                # a new optional read on the same connection must lose its proof.
                original_enrich = h.ledger.read_assistant_thread_origins
                count = 0
                async def revoke_after_page(*args, **kwargs):
                    nonlocal count
                    result = await original_enrich(*args, **kwargs)
                    count += 1
                    if count == 2:
                        h.server.operator_credential_registry.revoke(credential)
                    return result
                with monkeypatch.context() as patch:
                    patch.setattr(h.ledger, "read_assistant_thread_origins", revoke_after_page)
                    revoked = await history(client, include_thread_origins=True, chunk_limit=1)
                assert count >= 4
                assert direction(revoked) == {pub: expected[pub]}
                assert len(revoked) == len(base)

                # A former thread's ID must never be silently redirected to its survivor.
                first_show = await rpc(h, "thread.show", thread_id=first)
                other_show = await rpc(h, "thread.show", thread_id=other)
                await rpc(h, "thread.merge", thread_id=first, survivor_id=other,
                          expected_revision=first_show["revision"],
                          expected_survivor_revision=other_show["revision"],
                          request_id="merge-read-fixture", reason="Related fixture topics")
                async with operator(h, phone) as remaining:
                    assert direction(await history(remaining, include_thread_origins=True)) == {
                        "classified": expected["classified"]}
                    original_annotation = origins._annotate
                    def revoke_during_read(*args):
                        result = original_annotation(*args)
                        h.server.operator_credential_registry.revoke(phone_credential)
                        return result
                    before = await history(remaining)
                    with monkeypatch.context() as patch:
                        patch.setattr(origins, "_annotate", revoke_during_read)
                        after = await history(remaining, include_thread_origins=True)
                    assert after == before

    _run(tmp_path, journey, front_desk=True)
