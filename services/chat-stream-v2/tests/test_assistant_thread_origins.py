"""Thread direction on an authorized, disposable primary assistant history."""
import json
import hashlib
import sqlite3
from unittest.mock import AsyncMock

import pytest

import assistant_thread_origins as origins
import server
from test_advisor_rule_forward import closed_as_revoked, operator, input_row
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_assistant_home_protection import seat
from test_thread_direct import prepare
from test_thread_record import opened, rpc
from test_thread_standalone_post import legacy_post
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
                    refused = await front_desk(
                        "assistant.classify", request_id="ordinary-about", dispatch_id=classified["dispatch_id"],
                        inputs={"classified": {"tags": ["thread:" + first], "about_thread_ids": [first]},
                                "unfiled": {"tags": ["general_question"]}})
                    assert refused.get("error_code") == "assistant_about_source_unavailable", refused
                    classification = await front_desk(
                        "assistant.classify", request_id="classify:" + classified["dispatch_id"],
                        dispatch_id=classified["dispatch_id"],
                        inputs={"classified": {"tags": ["thread:" + first]},
                                "unfiled": {"tags": ["general_question"]}})
                    assert classification.get("status") == "committed", classification
                lead = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
                publication = await legacy_post(h, first, lead, "first", "Lead update", live=True)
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
                            pub: {"direction": "from", "thread_id": first, "title": "First"}}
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
                    ordinary = await history(scoped, include_thread_origins=True)
                    assert direction(ordinary) == {}
                    assert all("thread" not in event.get("raw", {}) for event in ordinary)
                    # The stored publication has legacy raw.thread provenance and
                    # a scoped reader must never receive its origin on a live frame.
                    publication_event = next(event for event in tagged if event["message_id"] == pub)
                    contaminated = {**publication_event, "raw": {**publication_event["raw"],
                        "thread": {"id": first, "title": "Private origin title"}}}
                    await h.server.broadcast({"type": "chat.event", "event": contaminated})
                    import asyncio
                    async with asyncio.timeout(3):
                        while True:
                            frame = await scoped.recv()
                            if frame.get("type") == "chat.event" and frame["event"].get("message_id") == pub:
                                break
                    assert frame["event"]["text"] == publication_event["text"]
                    assert "thread_origin" not in frame["event"]["raw"] and "thread" not in frame["event"]["raw"]
                async with seat(h, SEAT_B) as unauthorized:
                    before = await unauthorized("request_stream_events", stream_id=COMPOSITE_CHAT)
                    after = await unauthorized("request_stream_events", stream_id=COMPOSITE_CHAT,
                                               include_thread_origins=True)
                    assert before["type"] == after["type"] in {"request_stream_events.ok", "request_stream_events.error"}
                    assert before.get("error_code") == after.get("error_code")
                    assert origins.strip_origins(after.get("events", [])) == before.get("events", [])
                    assert direction(after.get("events", [])) == {}
                    inspected = await unauthorized("inspect_stream", stream_id=COMPOSITE_CHAT, event_tail=20)
                    assert inspected["type"] == "inspect_stream.ok", inspected
                    assert any(event.get("message_id") == pub for event in inspected["recent_events"])
                    assert all("thread" not in event.get("raw", {}) and "thread_origin" not in event.get("raw", {})
                               for event in inspected["recent_events"])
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

                # A second destination can withdraw a formerly unique parent link.
                h.composite.broadcast.reset_mock()
                await rpc(h, "tag.add", **subject, tag="thread:" + other)
                h.composite.broadcast.assert_any_await(
                    {"type": "assistant.thread_origins.changed", "stream_id": COMPOSITE_CHAT,
                     "affected_seqs": [classified["event_id"]]})
                assert direction(await history(client, include_thread_origins=True)) == {
                    "classified": {"direction": "for", "thread_ids": [first, other]},
                    pub: expected[pub]}
                def private_other(conn, private):
                    with conn:
                        if private:
                            conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                                         (other, "private-multi", "operator:foreign", "fixture", "{}"))
                        else:
                            conn.execute("DELETE FROM v2_thread_direct_starts WHERE thread_id=?", (other,))
                await h.store.submit(lambda conn: private_other(conn, True))
                assert direction(await history(client, include_thread_origins=True)) == {
                    "classified": {"direction": "for", "thread_ids": [first]}, pub: expected[pub]}
                await h.store.submit(lambda conn: private_other(conn, False))
                await rpc(h, "tag.remove", **subject, tag="thread:" + first)
                expected["classified"]["thread_id"] = other
                await rpc(h, "tag.remove", **subject, tag="thread:" + other, none_reason="No thread selected")
                assert direction(await history(client, include_thread_origins=True)) == {pub: expected[pub]}
                await rpc(h, "tag.add", **subject, tag="thread:" + other)
                await rpc(h, "thread.rename", thread_id=first, title="Renamed")
                expected[pub]["title"] = "Renamed"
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
                assert direction(revoked) == {}
                assert len(revoked) == len(base)

                await h.store.put("thread.close.check", "off")  # Merge with classification still pending.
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


def test_explicit_home_associations_and_correction(tmp_path, monkeypatch):
    from test_thread_cutover import cutoff
    from test_thread_record import enable
    import thread_tags

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await rpc(h, "setting.set", name="thread.first_reply_enforcement", value="on")
        await rpc(h, "setting.set", name=thread_tags.HOME_ROUTE, value="off")  # Label-only history.
        first = await opened(h, "First")
        second = await opened(h, "Second")

        async def deliver(route):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as client:
                saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="home-labelled",
                                         message="  What   comes next? ", thread_home_v2=True,
                                         protected_home_v1=True)
                assert saved.get("receipt_id"), saved
                await h.composite._run_worker()
                route = await input_row(h, "home-labelled")
                home = json.loads(route["route_json"])["home_thread_id"]
                dispatch = route["dispatch_id"]
                assert direction(await history(client, include_thread_origins=True)) == {}
                classify = dict(composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                                request_id="first-label", inputs={"home-labelled": {
                                    "tags": ["thread:" + home], "about_thread_ids": [first]}})
                async with seat(h, SEAT_A) as desk:
                    accepted = await desk("assistant.classify", **classify)
                    assert accepted.get("status") == "committed", accepted
                    assert direction(await history(client, include_thread_origins=True)) == {
                        "home-labelled": {"direction": "for", "thread_ids": [first], "thread_id": first}}
                    answer = dict(request_id="publish:" + dispatch, composite_stream_id=COMPOSITE_CHAT,
                                  dispatch_id=dispatch, reply_to_message_id="home-labelled",
                                  publish_kind="prose", response_state="final", message="Answer", owes="none",
                                  about_thread_id=first)
                    published = await desk("assistant.publish", **answer)
                    assert published.get("event_id"), published
                    key = "publication:" + published["publication_key"]
                    expected = {"direction": "from", "thread_id": first, "title": "First", "parent": {
                        "stream_id": COMPOSITE_CHAT, "message_id": "home-labelled",
                        "daemon_seq": route["event_id"], "preview": "What comes next?"}}
                    assert direction(await history(client, include_thread_origins=True))[key] == expected
                    plain = await history(client)
                    assert direction(plain) == {}
                    assert all("about_thread_id" not in (event.get("raw") or {}) for event in plain)
                    read = await desk("assistant.pending-replies", composite_stream_id=COMPOSITE_CHAT,
                                      about_id="home-labelled")
                    assert read["revision"] == 1 and read["about_thread_ids"] == [first], read
                    correction = dict(composite_stream_id=COMPOSITE_CHAT, request_id="replace-label",
                                      correct_about=True, expected_revision=1,
                                      inputs={"home-labelled": {"about_thread_ids": [second, first]}})
                    updated = await desk("assistant.classify", **correction)
                    assert updated["revision"] == 2, updated
                    assert direction(await history(client, include_thread_origins=True)) == {
                        "home-labelled": {"direction": "for", "thread_ids": [second, first]},
                        key: {"direction": "from", "thread_id": first, "title": "First"}}
                    assert (await desk("assistant.classify", **correction))["revision"] == 2
                    assert (await desk("assistant.classify", **classify))["status"] == "replayed"
                    assert direction(await history(client, include_thread_origins=True))["home-labelled"] == {
                        "direction": "for", "thread_ids": [second, first]}
                    assert (await desk("assistant.classify", **dict(correction, request_id="stale"))).get("error_code")
                    clear = dict(correction, request_id="clear", expected_revision=1,
                                 inputs={key: {"about_thread_ids": []}})
                    assert (await desk("assistant.classify", **clear))["revision"] == 2
                    assert key not in direction(await history(client, include_thread_origins=True))
                    assert (await desk("assistant.publish", **answer))["duplicate"]
                    assert key not in direction(await history(client, include_thread_origins=True))
                    original = h.store.read_feature
                    reads = []
                    async def count_point(fn, **kwargs):
                        if fn.__name__ == "load":
                            reads.append(True)
                        return await original(fn, **kwargs)
                    with monkeypatch.context() as patch:
                        patch.setattr(h.store, "read_feature", count_point)
                        read = await desk("assistant.pending-replies", composite_stream_id=COMPOSITE_CHAT, about_id=key)
                    assert len(reads) == 1
                    assert read["revision"] == 2 and read["about_thread_ids"] == [], read

    _run(tmp_path, journey, front_desk=True)


async def about_cli(h, stream, command, *args, error=None):
    import asyncio
    import os
    import sys
    from test_thread_post_wire import grant

    if not hasattr(h, "about_tokens"):
        h.about_tokens = {}
    if stream not in h.about_tokens:
        h.about_tokens[stream] = await grant(h, (stream, h.gen[stream]))
    token = h.about_tokens[stream]
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": stream,
           "AGENT_ORCH_STREAM_TOKEN": token, "AGENT_ORCH_TOKEN": "",
           "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{h.server.port}", "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", "assistant", command,
        "--composite-stream-id", COMPOSITE_CHAT, *args, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 20)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == (1 if error else 0), (out, err)
    result = json.loads(out)
    assert result.get("error_code") == error, result
    return result


def association_unrelated_state(conn):
    tables = ("v2_thread_tags", "v2_assistant_classification_passes", "v2_assistant_composite_routes",
              "v2_assistant_composite_publications", "v2_send_receipts", "v2_assistant_owed",
              "v2_assistant_home_threads", "v2_assistant_home_occurrences", "v2_thread_lead_deliveries",
              "v2_thread_work_tags", "session_event_tail")
    return {name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY rowid")]
            for name in tables}


def test_home_association_cli_migration_rotation_and_exact_retry(tmp_path, monkeypatch, record_property):
    from store import Store
    from store_routing import initialize_about_links
    from test_thread_cutover import cutoff
    from test_thread_overlap import restart
    from test_thread_record import enable
    import test_send_semantics
    import thread_tags

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "about.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await rpc(h, "setting.set", name="thread.first_reply_enforcement", value="on")
        await rpc(h, "setting.set", name=thread_tags.HOME_ROUTE, value="off")  # Label-only history.
        first = await opened(h, "First")
        second = await opened(h, "Second")
        third = await opened(h, "Private")
        def private(conn):
            with conn:
                conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                             (third, "private-about", "operator:foreign", "fixture", "{}"))
        await h.store.submit(private)

        async def deliver(route):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        h.composite.broadcast = h.server.broadcast
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as client:
                async def save(key, body):
                    receipt = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=key, message=body,
                                               thread_home_v2=True, protected_home_v1=True)
                    assert receipt.get("receipt_id"), receipt
                    await h.composite._run_worker()
                    return await input_row(h, key)

                def classify_args(route, key, ids=None):
                    home = json.loads(route["route_json"])["home_thread_id"]
                    fields = {"tags": ["thread:" + home]}
                    if ids is not None:
                        fields["about_thread_ids"] = ids
                    return ("--dispatch-id", route["dispatch_id"], "--request-id", key,
                            "--inputs-json", json.dumps({route["input_identity"]: fields}))

                def publish_args(route, about=None):
                    flags = ("--about-thread-id", about) if about else ()
                    return ("--dispatch-id", route["dispatch_id"], "--request-id", "publish:" + route["dispatch_id"],
                            "--reply-to-message-id", route["input_identity"], "--publish-kind", "prose",
                            "--response-state", "final", "--message", "Answer", "--owes", "none", *flags)

                def correct_args(key, message, revision, ids):
                    return ("--correct-about", "--request-id", key, "--expected-revision", str(revision),
                            "--inputs-json", json.dumps({message: {"about_thread_ids": ids}}))

                old = await save("prelaunch", "Earlier Home input")
                await about_cli(h, SEAT_A, "classify", *classify_args(old, "old-pass"))
                old_answer = await about_cli(h, SEAT_A, "publish", *publish_args(old))
                # Exercise first migration over a pre-existing Home history.
                def migrate(conn):
                    with conn:
                        for table in ("v2_assistant_thread_links", "v2_assistant_thread_link_updates", "v2_assistant_thread_link_start"):
                            conn.execute("DROP TABLE " + table)
                        initialize_about_links(conn)
                    return conn.execute("SELECT event_id FROM v2_assistant_thread_link_start").fetchone()[0]
                activation = await h.store.submit(migrate)
                assert activation >= old_answer["event_id"]
                for old_id in ("prelaunch", "publication:" + old_answer["publication_key"]):
                    await about_cli(h, SEAT_A, "classify", *correct_args("old-" + old_id, old_id, 0, [first]),
                                    error="assistant_about_source_unavailable")
                    await about_cli(h, SEAT_A, "pending-replies", "--about-message-id", old_id,
                                    error="assistant_about_source_unavailable")
                assert direction(await history(client, include_thread_origins=True)) == {}

                body = "  Exact   parent  " + "🎵" * 180
                row = await save("new-home", body)
                home = json.loads(row["route_json"])["home_thread_id"]
                before = await h.store.submit(association_unrelated_state)
                for target in (third, home, "thr-" + "f" * 32):
                    await about_cli(h, SEAT_A, "classify", *classify_args(row, "invalid-target", [target]),
                                    error="assistant_about_target_unavailable")
                await about_cli(h, SEAT_A, "classify", *classify_args(row, "duplicate-label", [first, first]),
                                error="assistant_about_invalid")
                await about_cli(h, SEAT_B, "classify", *classify_args(row, "foreign-desk", [first]),
                                error="assistant_about_unauthorized")
                assert await h.store.submit(association_unrelated_state) == before
                classify = classify_args(row, "new-pass", [first])
                _, scoped_token = h.server.operator_credential_registry.issue("pentacle-mobile", scope={"stream": COMPOSITE_CHAT})
                async with operator(h, scoped_token) as scoped:
                    first_notice = len(client.received)
                    committed = await about_cli(h, SEAT_A, "classify", *classify)
                    assert committed["status"] == "committed"
                    assert committed["receipt"]["classification"] == {"new-home": {"tags": ["thread:" + home]}}
                    assert direction(await history(scoped, include_thread_origins=True)) == {}
                    assert not any(json.loads(frame).get("type") == "assistant.thread_origins.changed" for frame in scoped.received)
                assert direction(await history(client, include_thread_origins=True))["new-home"]["thread_id"] == first
                changed = {"type": "assistant.thread_origins.changed", "stream_id": COMPOSITE_CHAT}
                def notices(start):
                    return [frame for frame in map(json.loads, client.received[start:]) if frame.get("type") == changed["type"]]

                notice, = notices(first_notice)
                assert notice in (changed, {**changed, "refresh_only": True})
                # The client regression consumes the actual first filing, on its own synthetic stream.
                record_property("first_filing", json.dumps({k: v for k, v in notice.items() if k != "stream_id"}))
                assert notice == {**changed, "refresh_only": True}
                replay_start = len(client.received)
                again = await about_cli(h, SEAT_A, "classify", *classify)
                assert again["status"] == "replayed" and again["receipt"] == committed["receipt"]
                await history(client, include_thread_origins=True)
                assert notices(replay_start) == [notice]
                await about_cli(h, SEAT_A, "classify", *classify_args(row, "new-pass", [second]),
                                error="assistant_classify_conflict")

                before = await h.store.submit(association_unrelated_state)
                await about_cli(h, SEAT_A, "publish", *publish_args(row, third), error="assistant_about_target_unavailable")
                assert await h.store.submit(association_unrelated_state) == before
                answer = publish_args(row, first)
                start = len(client.received)
                published = await about_cli(h, SEAT_A, "publish", *answer)
                key = "publication:" + published["publication_key"]
                result = await history(client, include_thread_origins=True, limit=1)
                assert len(result) == 1 and result[0]["message_id"] == key
                assert notices(start) == [{**changed, "refresh_only": True, "publication_seq": result[0]["daemon_seq"]}]
                live, = [frame for frame in map(json.loads, client.received[start:])
                         if frame.get("type") == "chat.event" and frame["event"]["message_id"] == key]
                assert live["thread_origins_v1"] is True
                assert direction([live["event"]]) == direction(result)
                assert direction(result)[key] == {"direction": "from", "thread_id": first, "title": "First",
                    "parent": {"stream_id": COMPOSITE_CHAT, "message_id": "new-home", "daemon_seq": row["event_id"],
                               "preview": " ".join(body.split())[:159] + "…"}}
                assert (await about_cli(h, SEAT_A, "pending-replies", "--about-message-id", key))["revision"] == 1

                # Withdraw the parent route in the fixture: answer remains independently labelled.
                def lost_parent(conn, state):
                    with conn:
                        conn.execute("UPDATE v2_assistant_composite_routes SET delivery_state=? WHERE stream_id=? AND input_identity='new-home'",
                                     (state, COMPOSITE_CHAT))
                await h.store.submit(lambda conn: lost_parent(conn, "failed"))
                assert direction(await history(client, include_thread_origins=True)) == {
                    key: {"direction": "from", "thread_id": first, "title": "First"}}
                await h.store.submit(lambda conn: lost_parent(conn, "landed"))

                before = await h.store.submit(association_unrelated_state)
                clear = correct_args("clear-answer", key, 1, [])
                start = len(client.received)
                assert (await about_cli(h, SEAT_A, "classify", *clear))["revision"] == 2
                assert key not in direction(await history(client, include_thread_origins=True))
                assert {**changed, "affected_seqs": [result[0]["daemon_seq"]]} in notices(start)
                retry_start = len(client.received)
                assert (await about_cli(h, SEAT_A, "publish", *answer))["duplicate"]
                assert key not in direction(await history(client, include_thread_origins=True))
                assert notices(retry_start) == [notice]
                assert await h.store.submit(association_unrelated_state) == before

                await h.move_to_b()
                replace = correct_args("replace-input", "new-home", 1, [second, first])
                await about_cli(h, SEAT_A, "classify", *replace, error="assistant_about_unauthorized")
                await about_cli(h, SEAT_A, "pending-replies", "--about-message-id", "new-home", error="assistant_about_unauthorized")
                before = await h.store.submit(association_unrelated_state)
                changed = await about_cli(h, SEAT_B, "classify", *replace)
                assert changed["revision"] == 2
                assert (await about_cli(h, SEAT_B, "classify", *replace)) == changed
                await about_cli(h, SEAT_B, "classify", *correct_args("replace-input", "new-home", 1, [first]),
                                error="assistant_about_conflict")
                await about_cli(h, SEAT_B, "classify", *correct_args("stale-input", "new-home", 1, []),
                                error="assistant_about_revision_conflict")
                assert await h.store.submit(association_unrelated_state) == before
                assert direction(await history(client, include_thread_origins=True)) == {
                    "new-home": {"direction": "for", "thread_ids": [second, first]}}
                wire = [json.loads(frame) for frame in client.received if json.loads(frame).get("type") in {
                    "request_stream_events.ok", "request_stream_events.chunk", "assistant.thread_origins.changed"}]
                (tmp_path / "actual-origin-wire.json").write_text(json.dumps(wire, ensure_ascii=False, indent=2) + "\n")

            h.composite.thread_ledger, _ = await restart(h, h.ledger)
            h.server.handlers.update(h.ledger.wire_handlers())
            async with operator(h, devices[1][1]) as phone:
                assert (await about_cli(h, SEAT_B, "pending-replies", "--about-message-id", "new-home"))["about_thread_ids"] == [second, first]
                assert (await about_cli(h, SEAT_B, "pending-replies", "--about-message-id", key))["about_thread_ids"] == []
                assert await h.store.submit(lambda conn: conn.execute("SELECT event_id FROM v2_assistant_thread_link_start").fetchone()[0]) == activation
                assert direction(await history(phone, include_thread_origins=True)) == {
                    "new-home": {"direction": "for", "thread_ids": [second, first]}}
                assert not direction(await history(phone))

    _run(tmp_path, journey, front_desk=True)


def test_home_multi_parent_keeps_independent_answer_label(tmp_path, monkeypatch):
    from test_thread_cutover import cutoff
    from test_thread_record import enable
    import thread_tags

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await rpc(h, "setting.set", name="thread.first_reply_enforcement", value="on")
        await rpc(h, "setting.set", name=thread_tags.HOME_ROUTE, value="off")  # Label-only history.
        first = await opened(h, "First")
        second = await opened(h, "Second")

        async def deliver(route):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        h.composite.broadcast = h.server.broadcast
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as client:
                for key in ("parent-a", "parent-b"):
                    saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=key,
                                             message="Same body", thread_home_v2=True, protected_home_v1=True)
                    assert saved.get("receipt_id"), saved
                await h.composite._run_worker()
                route = await input_row(h, "parent-a")
                home = json.loads(route["route_json"])["home_thread_id"]
                dispatch = route["dispatch_id"]
                tags = ["thread:" + home, "idea"]
                inputs = {"parent-a": {"tags": tags, "about_thread_ids": [first]},
                          "parent-b": {"tags": tags, "about_thread_ids": [first]}}
                async with seat(h, SEAT_A) as desk:
                    classified = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT,
                                            dispatch_id=dispatch, request_id="combined", inputs=inputs)
                    assert classified.get("status") == "committed", classified
                    assert classified["receipt"]["classification"] == {key: {"tags": sorted(tags)} for key in inputs}
                    old_correction = await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT,
                                                dispatch_id=dispatch, request_id="combined", correct=True, expected_revision=1,
                                                inputs={"parent-a": {"tags": tags, "about_thread_ids": [first]}})
                    assert old_correction.get("error_code") == "assistant_classify_tags_invalid", old_correction
                    both_parents = {key: {"direction": "for", "thread_ids": [first], "thread_id": first}
                                    for key in ("parent-a", "parent-b")}
                    assert direction(await history(client, include_thread_origins=True)) == both_parents
                    answer = dict(request_id="publish:" + dispatch, composite_stream_id=COMPOSITE_CHAT,
                                  dispatch_id=dispatch, reply_to_message_id="parent-a",
                                  reply_to_message_ids=["parent-a", "parent-b"], publish_kind="prose",
                                  response_state="final", message="Combined", owes="none", about_thread_id=first)
                    published = await desk("assistant.publish", **answer)
                    assert published.get("event_id"), published
                    key = "publication:" + published["publication_key"]
                    answer_origin = {"direction": "from", "thread_id": first, "title": "First"}
                    # Both exact parents have the matching sole destination.
                    # The absence of a quote must come from the multiple-parent proof.
                    assert direction(await history(client, include_thread_origins=True)) == {**both_parents, key: answer_origin}

                    saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="plain-home",
                                             message="Unlabelled Home", thread_home_v2=True, protected_home_v1=True)
                    assert saved.get("receipt_id"), saved
                    await h.composite._run_worker()
                    plain = await input_row(h, "plain-home")
                    assert (await desk("assistant.classify", composite_stream_id=COMPOSITE_CHAT,
                        dispatch_id=plain["dispatch_id"], request_id="plain-pass", inputs={"plain-home": {"tags": tags}}))["status"] == "committed"
                    plain_answer = dict(answer, request_id="publish:" + plain["dispatch_id"],
                                        dispatch_id=plain["dispatch_id"], reply_to_message_id="plain-home")
                    plain_answer.pop("reply_to_message_ids")
                    plain_answer.pop("about_thread_id")
                    assert (await desk("assistant.publish", **plain_answer)).get("event_id")
                    read = await desk("assistant.pending-replies", composite_stream_id=COMPOSITE_CHAT, about_id="plain-home")
                    assert read["revision"] == 0 and read["about_thread_ids"] == [], read
                    correction = dict(composite_stream_id=COMPOSITE_CHAT, request_id="post-final-unlinked",
                                      correct_about=True, expected_revision=0,
                                      inputs={"plain-home": {"about_thread_ids": [first]}})
                    added = await desk("assistant.classify", **correction)
                    assert added["revision"] == 1
                    multi = dict(correction, request_id="multi-parent-a", expected_revision=1,
                                 inputs={"parent-a": {"about_thread_ids": [second, first]}})
                    assert (await desk("assistant.classify", **multi))["revision"] == 2
                    assert direction(await history(client, include_thread_origins=True)) == {
                        "parent-a": {"direction": "for", "thread_ids": [second, first]},
                        "parent-b": both_parents["parent-b"], "plain-home": both_parents["parent-b"],
                        key: answer_origin,
                        "publication:" + plain_answer["request_id"]: {
                            **answer_origin, "parent": {"stream_id": COMPOSITE_CHAT, "message_id": "plain-home",
                                                       "daemon_seq": plain["event_id"], "preview": "Unlabelled Home"}}}
                    # Replacing inheritance with the same explicit destination
                    # leaves the answer and its quote untouched.
                    post = "publication:" + plain_answer["request_id"]
                    start = len(client.received)
                    same = dict(correction, request_id="same-destination", expected_revision=0,
                                inputs={post: {"about_thread_ids": [first]}})
                    assert (await desk("assistant.classify", **same))["revision"] == 1
                    assert direction(await history(client, include_thread_origins=True))[post]["thread_id"] == first
                    assert [f for f in map(json.loads, client.received[start:])
                            if f["type"] == "assistant.thread_origins.changed"] == [
                        {"type": "assistant.thread_origins.changed", "stream_id": COMPOSITE_CHAT, "refresh_only": True}]

                    # Revoke one destination between candidate and confirm reads.
                    original = h.store.read_feature
                    revoked = False
                    async def change(fn, **kwargs):
                        nonlocal revoked
                        result = await original(fn, **kwargs)
                        if not revoked and isinstance(result, list) and direction(result):
                            revoked = True
                            def private(conn):
                                with conn:
                                    conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                                                 (first, "revoke-about", "operator:foreign", "fixture", "{}"))
                            await h.store.submit(private)
                        return result
                    with monkeypatch.context() as patch:
                        patch.setattr(h.store, "read_feature", change)
                        assert direction(await history(client, include_thread_origins=True)) == {}
                    assert revoked
                    # The still-visible member of the original multi-label has no legacy scalar or quote.
                    assert direction(await history(client, include_thread_origins=True)) == {
                        "parent-a": {"direction": "for", "thread_ids": [second]}}

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("timing", ["encode", "before_send", "between_chunks"])
def test_home_origin_revocation_at_encoded_frame_delivery(tmp_path, monkeypatch, timing):
    from contextlib import contextmanager
    from test_thread_cutover import cutoff
    from test_thread_record import enable
    import thread_tags

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await rpc(h, "setting.set", name="thread.first_reply_enforcement", value="on")
        await rpc(h, "setting.set", name=thread_tags.HOME_ROUTE, value="off")  # Label-only history.
        dest = await opened(h, "Destination")

        async def deliver(route):
            return {"delivery": "landed"}

        h.composite.dispatch = deliver
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as ((credential, envelope), _):
            async with operator(h, envelope) as client:
                saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="parent",
                                         message="Exact quoted parent " + "🎵" * 70,
                                         thread_home_v2=True, protected_home_v1=True)
                assert saved.get("receipt_id"), saved
                await h.composite._run_worker()
                route = await input_row(h, "parent")
                home = json.loads(route["route_json"])["home_thread_id"]
                dispatch = route["dispatch_id"]
                async with seat(h, SEAT_A) as desk:
                    classified = await desk("assistant.classify", dispatch_id=dispatch, request_id="pass",
                        inputs={"parent": {"tags": ["thread:" + home], "about_thread_ids": [dest]}})
                    assert classified.get("status") == "committed", classified
                    answer = await desk("assistant.publish", composite_stream_id=COMPOSITE_CHAT,
                        dispatch_id=dispatch, request_id="publish:" + dispatch, reply_to_message_id="parent",
                        publish_kind="prose", response_state="final", message="Answer " + "z" * 250,
                        owes="none", about_thread_id=dest)
                    assert answer.get("event_id"), answer
                annotated = await history(client, include_thread_origins=True)
                base = await history(client)
                assert len(annotated) == 2 and len(direction(annotated)) == 2
                assert "parent" in direction(annotated)["publication:" + answer["publication_key"]]
                revoked = []
                if timing == "encode":
                    original = server._assemble_event_frames
                    def during_encode(events, **kwargs):
                        if direction(events) and not revoked:
                            h.server.operator_credential_registry.revoke(credential)
                            revoked.append(True)
                        return original(events, **kwargs)
                    monkeypatch.setattr(server, "_assemble_event_frames", during_encode)
                    assert (await history(client, include_thread_origins=True)) == base
                elif timing == "before_send":
                    original = h.server._stream_request_stream_events
                    async def after_yield(**kwargs):
                        async for frame in original(**kwargs):
                            if frame.origin_guard is not None and not revoked:
                                h.server.operator_credential_registry.revoke(credential)
                                revoked.append(True)
                            yield frame
                    monkeypatch.setattr(h.server, "_stream_request_stream_events", after_yield)
                    assert (await history(client, include_thread_origins=True)) == base
                else:
                    prefix, suffix = server._event_frame_parts(frame_type="request_stream_events.chunk",
                        request_id="thread-origin-page-9999", stream_id=COMPOSITE_CHAT, complete=False,
                        session_generation="fixture generation")
                    budget = len(prefix) + len(suffix) + max(len(server._json_bytes(event)) for event in annotated) + 100
                    monkeypatch.setattr(server, "STREAM_EVENTS_FRAME_BUDGET_BYTES", budget)
                    original = h.server._diag_send
                    @contextmanager
                    def after_chunk(socket, payload, kind):
                        with original(socket, payload, kind):
                            yield
                        wire = json.loads(payload)
                        if wire.get("type") == "request_stream_events.chunk" and direction(wire["events"]) and not revoked:
                            h.server.operator_credential_registry.revoke(credential)
                            revoked.append(True)
                    monkeypatch.setattr(h.server, "_diag_send", after_chunk)
                    received = await history(client, include_thread_origins=True)
                    assert origins.strip_origins(received) == base
                    assert direction(received) == {"publication:" + answer["publication_key"]:
                                                  direction(annotated)["publication:" + answer["publication_key"]]}
                assert revoked
                assert await history(client, include_thread_origins=True) == base

    _run(tmp_path, journey, front_desk=True)


def test_live_origin_invalidation_rechecks_registration_at_send(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.chdir(tmp_path)
    async def journey(h):
        await prepare(h)
        async with clients(h, tmp_path) as ((credential, envelope), _):
            async with operator(h, envelope) as client:
                ws = next(socket for socket, trust in h.server._connection_trust.items()
                          if trust.credential_id == credential)
                lock = h.server._client_send_locks[ws]
                async with lock:
                    await h.server.broadcast({"type": "assistant.thread_origins.changed", "stream_id": COMPOSITE_CHAT})
                    h.server.operator_credential_registry.revoke(credential)
                await h.server.broadcast({"type": "chat.event", "event": {
                    "stream_id": COMPOSITE_CHAT, "message_id": "sentinel", "kind": "ASSIST_TEXT", "text": "Ordinary event"}})
                # Neither the waiting update nor a later one reaches it.
                assert await closed_as_revoked(client) == []

    _run(tmp_path, journey, front_desk=True)
