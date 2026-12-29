"""The small label read, today's notice and the lead in the thread list, on a real socket."""
import json
import sqlite3
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest

import assistant_thread_origins as origins
import thread_labels as labels
import thread_tags as tags
from test_advisor_rule_forward import closed_as_revoked, input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_assistant_home_protection import seat
from test_assistant_thread_origins import direction, history
from test_thread_brief import OPERATOR
from test_thread_direct import prepare
from test_thread_cutover import cutoff
from test_thread_record import enable, opened, rpc
from test_thread_replies import DELIVERY, ENFORCE, MODE
from test_thread_standalone_post import legacy_post
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
CHANGED = "assistant.thread_origins.changed"
LANE, SECOND = "wl-label-first", "wl-label-second"


async def read(client, *rows, stream=COMPOSITE_CHAT):
    return await client.rpc("thread_ledger.labels.read", stream_id=stream, rows=list(rows))


def frames(client, start=0):
    return [frame for frame in map(json.loads, client.received[start:]) if frame.get("type") == CHANGED]


class Scene:
    """Two ordinary devices and one that may only read the stream itself."""
    sentinels = 0

    async def notices(self, change):
        """Frames of the notice that each connection receives for one change."""
        sockets = self.reader, self.other, self.scoped
        await self.settled()
        starts = [len(client.received) for client in sockets]
        result = await change()
        await self.settled()
        return result, [frames(client, start) for client, start in zip(sockets, starts)]

    async def settled(self, *clients):
        """Each connection has received everything that was sent to it before."""
        self.sentinels += 1
        mark = f"sentinel-{self.sentinels}"
        await self.h.server.broadcast({"type": "chat.event", "event": {
            "stream_id": COMPOSITE_CHAT, "message_id": mark, "kind": "ASSIST_TEXT", "text": "Ordinary event"}})
        for client in clients or (self.reader, self.other, self.scoped):
            while (await client.recv()).get("event", {}).get("message_id") != mark:
                pass

    async def sql(self, statement, parameters=()):
        def write(conn):
            with conn:
                conn.execute(statement, parameters)
        await self.h.store.submit(write)


@asynccontextmanager
async def scene(h, tmp_path, monkeypatch, *, prior_tag=False):
    await h.store.put("thread.close.check", "off")  # Label changes include merging unsaved inputs.
    await prepare(h)
    h.composite.thread_ledger = h.ledger
    s = Scene()
    s.h, s.desk = h, {"token_verified": True, "stream_id": SEAT_A, "session_generation": h.gen[SEAT_A]}
    s.first, s.second = await opened(h, "First"), await opened(h, "Second")
    for name, value in ((ENFORCE, "on"), (DELIVERY, "on"), (MODE, "reply")):
        await rpc(h, "setting.set", name=name, value=value)
    await rpc(h, "thread.lead.set", s.desk, thread_id=s.first, stream=SEAT_B)

    async def deliver(route):
        return {"delivery": "landed"}

    h.composite.dispatch = deliver
    h.composite.broadcast = h.server.broadcast
    monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
    async with clients(h, tmp_path) as ((s.credential, desktop), (s.phone_credential, phone)):
        async with operator(h, desktop) as s.reader, operator(h, phone) as s.other:
            for identity in ("one", "two", "unfiled"):
                assert (await s.reader.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=identity,
                                           message="Synthetic words of " + identity)).get("receipt_id")
            await h.composite._run_worker()
            route = await input_row(h, "one")
            if prior_tag:
                await rpc(h, "tag.add", subject="operator_message:one", stream=COMPOSITE_CHAT, tag="thread:" + s.second)
                assert direction(await history(s.reader, include_thread_origins=True))["one"]["thread_id"] == s.second
            s.filing_start = len(s.reader.received)
            async with seat(h, SEAT_A) as desk:
                filed = await desk("assistant.classify", request_id="classify:one", dispatch_id=route["dispatch_id"],
                                   inputs={"one": {"tags": ["thread:" + s.first]}, "two": {"tags": ["thread:" + s.second]},
                                           "unfiled": {"tags": ["general_question"]}})
                assert filed.get("status") == "committed", filed
            lead = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
            s.post = await legacy_post(h, s.first, lead, "post", "Lead update", live=True)
            assert s.post.get("event_id"), s.post
            s.one, s.two, s.unfiled = [(await input_row(h, key))["event_id"] for key in ("one", "two", "unfiled")]
            _, scope = h.server.operator_credential_registry.issue("pentacle-mobile", scope={"stream": COMPOSITE_CHAT})
            async with operator(h, scope) as s.scoped:
                yield s


def same(page, read, threads):
    """History repeats a question's only thread and a publication's current title."""
    if read["direction"] == "for":
        return read == {"direction": "for", "thread_ids": page.get("thread_ids") or [page["thread_id"]]}
    thread = threads[read["thread_id"]]
    color = {"color_key": thread["color_key"]} if thread["home_lane"] else {}
    return page == {**read, "title": thread["title"], **color}


def journey(tmp_path, monkeypatch, body):
    monkeypatch.chdir(tmp_path)

    async def run(h):
        async with scene(h, tmp_path, monkeypatch) as s:
            await body(s)
    _run(tmp_path, run, front_desk=True)


@pytest.mark.parametrize("prior_tag", [False, True], ids=["additive", "replacement"])
def test_first_classification_preserves_labels_unless_it_replaces_a_link(tmp_path, monkeypatch, prior_tag):
    monkeypatch.chdir(tmp_path)

    async def run(h):
        async with scene(h, tmp_path, monkeypatch, prior_tag=prior_tag) as s:
            assert direction(await history(s.reader, include_thread_origins=True))["one"]["thread_id"] == s.first
            expected = {"type": CHANGED, "stream_id": COMPOSITE_CHAT}
            if prior_tag:
                expected["affected_seqs"] = [s.one]
            else:
                expected["refresh_only"] = True
            assert frames(s.reader, s.filing_start) == [expected]
    _run(tmp_path, run, front_desk=True)


def test_read_gives_the_history_label_without_texts(tmp_path, monkeypatch):
    async def body(s):
        page = await history(s.reader, include_thread_origins=True)
        expected = direction(page)
        answer = await read(s.reader, s.one, s.two, s.unfiled, s.post["event_id"], 10 ** 9)
        assert answer["type"] == "thread_ledger.labels.read.ok", answer
        assert set(answer) == {"type", "request_id", "threads", "rows"}
        assert {row["message_id"]: row["thread_origin"] for row in answer["rows"].values()} == {
            "one": {"direction": "for", "thread_ids": [s.first]}, "two": {"direction": "for", "thread_ids": [s.second]},
            "publication:" + s.post["publication_key"]: {"direction": "from", "thread_id": s.first}}
        assert expected.keys() == {row["message_id"] for row in answer["rows"].values()}
        assert set(answer["rows"]) == {str(s.one), str(s.two), str(s.post["event_id"])}
        assert answer["threads"] == {
            s.first: {"title": "First", "home_lane": None, "color_key": "gray", "state": "open",
                      "merged_into": None, "can_reply": True},
            s.second: {"title": "Second", "home_lane": None, "color_key": "gray", "state": "open",
                       "merged_into": None, "can_reply": True}}
        assert "Synthetic words" not in json.dumps(answer) and "Lead update" not in json.dumps(answer)
    journey(tmp_path, monkeypatch, body)


async def answered(s):
    """The lead's saved answer to message one."""
    async with seat(s.h, SEAT_B) as lead:
        reply = await lead("thread_ledger.thread.reply", message_id="one", state="final",
                           message="Lead answer")
    assert reply.get("event_id"), reply
    return reply


async def answered_home(s):
    """A Home question about the first thread and the desk's saved answer, after its earlier turn is done."""
    async with seat(s.h, SEAT_A) as desk:
        async def answer(key, **fields):
            dispatch = (await input_row(s.h, key))["dispatch_id"]
            reply = await desk("assistant.publish", composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                               request_id="publish:" + dispatch, reply_to_message_id=key, publish_kind="prose",
                               response_state="final", message="Desk answer", owes="none", **fields)
            assert reply.get("event_id"), reply
        await answer("two")
        await answer("unfiled")
        await enable(s.h)
        await cutoff(s.h)
        await rpc(s.h, "setting.set", name=tags.PROTECTED_HOME, value="on")
        await rpc(s.h, "setting.set", name=tags.HOME_ROUTE, value="off")  # Desk-owned label.
        assert (await s.reader.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="home", message="Synthetic words of home",
                                   thread_home_v2=True, protected_home_v1=True)).get("receipt_id")
        await s.h.composite._run_worker()
        route = await input_row(s.h, "home")
        filed = await desk("assistant.classify", dispatch_id=route["dispatch_id"], request_id="classify:home", inputs={
            "home": {"tags": ["thread:" + json.loads(route["route_json"])["home_thread_id"]], "about_thread_ids": [s.first]}})
        assert filed.get("status") == "committed", filed
        await answer("home", about_thread_id=s.first)


def test_answer_parent_is_named_without_its_words(tmp_path, monkeypatch):
    async def body(s):
        reply = await answered(s)
        origin = next(value for key, value in direction(await history(s.reader, include_thread_origins=True)).items()
                      if key == "publication:" + reply["publication_key"])
        assert origin["parent"].pop("preview") == "Synthetic words of one"
        row = (await read(s.reader, reply["event_id"]))["rows"][str(reply["event_id"])]
        assert {**row["thread_origin"], "title": "First"} == origin
        assert origin["parent"] == {"stream_id": COMPOSITE_CHAT, "message_id": "one", "daemon_seq": s.one}
    journey(tmp_path, monkeypatch, body)


async def rename(s, identity, title):
    return await rpc(s.h, "thread.rename", thread_id=identity, title=title)


def test_live_publication_uses_the_same_proof_as_history_per_reader(tmp_path, monkeypatch):
    async def body(s):
        key = "publication:" + s.post["publication_key"]
        expected = direction(await history(s.reader, include_thread_origins=True))[key]
        assert expected == {"direction": "from", "thread_id": s.first, "title": "First"}
        await s.settled()

        def delivered(client):
            return [frame for frame in map(json.loads, client.received)
                    if frame.get("type") == "chat.event" and frame["event"].get("message_id") == key]

        # The stored event is not a source of display authority. Re-broadcast
        # through the ordinary fanout with an obsolete value and a scoped peer.
        plain = next(e for e in await history(s.reader) if e["message_id"] == key)
        assert "thread_origin" not in plain["raw"]
        contaminated = {**plain, "raw": {**plain["raw"], "thread_origin": {**expected, "title": "Unverified"}}}
        await s.h.server.broadcast({"type": "chat.event", "event": contaminated})
        await s.settled()
        assert delivered(s.scoped)
        assert all("thread_origin" not in frame["event"]["raw"] for frame in delivered(s.scoped))
        for client in (s.reader, s.other):
            posts = delivered(client)
            assert len(posts) == 2
            assert [frame["event"]["raw"].get("thread_origin") for frame in posts] == [expected, expected]
            assert all(frame.get("thread_origins_v1") is True for frame in posts)

        # A caller cannot transplant a real occurrence onto different content,
        # or use a marker to bypass projection. Live sends never page history.
        def no_page(*args):
            raise AssertionError("History sweep on live send")

        monkeypatch.setattr(s.h.ledger, "read_assistant_thread_origins", no_page)
        await s.h.server.broadcast({"type": "chat.event", "thread_origins_v1": True,
                                    "event": {**contaminated, "text": "Different text"}})
        await s.settled()
        for client in (s.reader, s.other, s.scoped):
            last = delivered(client)[-1]
            assert last["event"]["text"] == "Different text"
            assert "thread_origins_v1" not in last and "thread_origin" not in last["event"]["raw"]

        # A credential withdrawn while queued gets nothing more, and cannot share the other viewer's proof.
        before = len(delivered(s.reader))
        ws = next(w for w, trust in s.h.server._connection_trust.items() if trust.credential_id == s.credential)
        async with s.h.server._client_send_locks[ws]:
            await s.h.server.broadcast({"type": "chat.event", "event": contaminated})
            s.h.server.operator_credential_registry.revoke(s.credential)
        await s.settled(s.other, s.scoped)
        await closed_as_revoked(s.reader)
        assert len(delivered(s.reader)) == before
        assert delivered(s.other)[-1]["event"]["raw"]["thread_origin"] == expected
        assert "thread_origin" not in delivered(s.scoped)[-1]["event"]["raw"]
    journey(tmp_path, monkeypatch, body)


def test_timeout_is_not_a_thread_withdrawal(tmp_path, monkeypatch):
    async def body(s):
        key = "publication:" + s.post["publication_key"]
        expected = await history(s.reader)
        assert key in direction(await history(s.reader, include_thread_origins=True))

        def expired(*args):
            raise TimeoutError("Optional read deadline")

        with monkeypatch.context() as patch:
            patch.setattr(origins, "_annotate", expired)
            page = await history(s.reader, include_thread_origins=True)
            final = json.loads(s.reader.received[-1])
        assert page == expected
        assert final["type"] == "request_stream_events.ok"
        assert final.get("thread_origins_incomplete") is True
        assert key in direction(await history(s.reader, include_thread_origins=True))
    journey(tmp_path, monkeypatch, body)


def test_lead_post_title_only_on_authorized_history(tmp_path, monkeypatch):
    async def body(s):
        key = "publication:" + s.post["publication_key"]
        ordinary = await history(s.reader)
        assert any(event["message_id"] == key for event in ordinary)
        live = [frame["event"] for frame in map(json.loads, s.reader.received)
                if frame.get("type") == "chat.event" and frame["event"].get("message_id") == key]
        assert live
        scoped = await history(s.scoped, include_thread_origins=True)
        assert any(event["message_id"] == key for event in scoped)
        for event in ordinary + scoped:
            assert not {"thread", "thread_origin"}.intersection(event.get("raw") or {})
        page = direction(await history(s.reader, include_thread_origins=True))
        assert page["one"] == {"direction": "for", "thread_id": s.first}
        assert page[key] == {"direction": "from", "thread_id": s.first, "title": "First"}
        await rename(s, s.first, "Fresh title")
        older = await history(s.other, include_thread_origins=True, before_daemon_seq=s.post["event_id"] + 1,
                              chunk_limit=1)
        assert direction(older)[key] == {"direction": "from", "thread_id": s.first, "title": "Fresh title"}
    journey(tmp_path, monkeypatch, body)


def test_rename_during_history_recheck_returns_current_title(tmp_path, monkeypatch):
    async def body(s):
        key = "publication:" + s.post["publication_key"]
        original = s.h.store.read_feature
        renamed = False

        async def rename_after_first_read(compute, **fields):
            nonlocal renamed
            result = await original(compute, **fields)
            if not renamed and isinstance(result, list) and any(
                    isinstance(event, dict) and event.get("message_id") == key
                    and (event.get("raw") or {}).get("thread_origin") for event in result):
                renamed = True
                await rename(s, s.first, "Current title")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(s.h.store, "read_feature", rename_after_first_read)
            page = direction(await history(s.reader, include_thread_origins=True))
        assert renamed
        assert page.get(key) == {"direction": "from", "thread_id": s.first, "title": "Current title"}
    journey(tmp_path, monkeypatch, body)


async def move(s, action, key, **fields):
    first, second = [await rpc(s.h, "thread.show", thread_id=thread) for thread in (s.first, s.second)]
    merging = dict(survivor_id=s.second, expected_survivor_revision=second["revision"]) if "merge" in action else {}
    return await rpc(s.h, "thread." + action, thread_id=s.first, request_id=key, expected_revision=first["revision"],
                     reason="Synthetic reason", **merging, **fields)


async def lanes(s):
    for lane in (LANE, SECOND):
        await s.sql("""INSERT INTO v2_assistant_composite_lanes (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
            VALUES (?,?,'execution','Example lane','active','2026-01-01','2026-01-01')""", (lane, COMPOSITE_CHAT))
    await rpc(s.h, "setting.set", name="thread.append.v2.enabled", value="on")


async def file(s, lane, expected, **fields):
    return await rpc(s.h, "thread.file", s.desk, thread_id=s.first, home_lane=lane, expected_filing=expected, **fields)


@pytest.mark.parametrize("change", ["input", "publication", "merge"])
def test_one_known_change_never_retires_unrelated_rows(tmp_path, monkeypatch, change):
    async def body(s):
        h = s.h
        post = "publication:" + s.post["publication_key"]
        notice = {"type": CHANGED, "stream_id": COMPOSITE_CHAT}
        original = h.store.read_feature

        async def busy_reader(fn, **kwargs):
            if kwargs.get("deadline_s") == 0.25:
                raise TimeoutError("Secondary reader busy")
            return await original(fn, **kwargs)

        if change == "input":
            monkeypatch.setattr(h.store, "read_feature", busy_reader)
            _, received = await s.notices(lambda: rpc(
                h, "tag.remove", none_reason="Correction", subject="operator_message:one",
                stream=COMPOSITE_CHAT, tag="thread:" + s.first))
            notice["affected_seqs"] = [s.one]
        elif change == "publication":
            _, received = await s.notices(lambda: rpc(
                h, "tag.add", subject=post, stream=COMPOSITE_CHAT, tag="thread:" + s.second))
            notice["refresh_only"] = True
        else:
            await answered(s)
            await rpc(h, "thread.lead.clear", s.desk, thread_id=s.first)
            _, received = await s.notices(lambda: move(s, "merge", "merge"))
            notice["affected_thread_id"] = s.first
        page = direction(await history(s.reader, include_thread_origins=True))
        assert page["two"]["thread_id"] == s.second
        if change == "merge":
            assert post not in page
        else:
            assert page[post]["thread_id"] == s.first
        assert received == [[notice], [notice], []]
    journey(tmp_path, monkeypatch, body)


def test_labels_follow_every_change_and_list_changes_send_the_notice(tmp_path, monkeypatch):
    async def body(s):
        from _shared.lane_hues import LANE_HUE_KEYS
        h, post, reply = s.h, s.post["event_id"], (await answered(s))["event_id"]
        await lanes(s)
        private = "INSERT INTO v2_thread_direct_starts VALUES (?,'private','operator:foreign','fixture','{}')"
        subject = dict(subject="operator_message:one", stream=COMPOSITE_CHAT, tag="thread:" + s.first)

        def thread(answer):
            return answer["threads"][s.first]
        steps = [
            ("rename", 1, lambda: rename(s, s.first, "Renamed"), lambda a: thread(a)["title"] == "Renamed"),
            ("same title", 0, lambda: rename(s, s.first, "Renamed"), lambda a: thread(a)["title"] == "Renamed"),
            ("filed", 1, lambda: file(s, LANE, 0), lambda a: thread(a)["home_lane"] == LANE),
            ("filed again", 0, lambda: file(s, LANE, 0), lambda a: thread(a)["home_lane"] == LANE),
            ("colour", 0, lambda: s.sql("UPDATE v2_assistant_composite_lanes SET hue=? WHERE lane_id=?",
                                        (LANE_HUE_KEYS[2], LANE)), lambda a: thread(a)["color_key"] == LANE_HUE_KEYS[2]),
            ("lead cleared", 1, lambda: rpc(h, "thread.lead.clear", s.desk, thread_id=s.first), lambda a: thread(a)["can_reply"]),
            ("parked", 1, lambda: move(s, "park", "park", due_at="2099-01-01T00:00:00Z"), lambda a: thread(a)["state"] == "parked"),
            ("reopened", 1, lambda: move(s, "reopen", "reopen"), lambda a: thread(a)["state"] == "open"),
            ("merged", 1, lambda: move(s, "merge", "merge"), lambda a: a["rows"] == {} == a["threads"]),
            ("undone", 1, lambda: move(s, "merge.undo", "undo"), lambda a: thread(a)["merged_into"] is None),
            ("tag removed", 1, lambda: rpc(h, "tag.remove", none_reason="Synthetic reason", **subject), lambda a: str(s.one) not in a["rows"]),
            ("tag added", 1, lambda: rpc(h, "tag.add", **subject), lambda a: str(s.one) in a["rows"]),
            ("private", 0, lambda: s.sql(private, (s.first,)), lambda a: a["rows"] == {} == a["threads"]),
            ("public", 0, lambda: s.sql("DELETE FROM v2_thread_direct_starts WHERE thread_id=?", (s.first,)),
             lambda a: len(a["rows"]) == 3),
            ("protected", 0, lambda: s.sql("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical,used) "
                                           "VALUES (?,?,0,0)", (COMPOSITE_CHAT, s.first)), lambda a: a["rows"] == {} == a["threads"]),
            ("ordinary", 0, lambda: s.sql("DELETE FROM v2_assistant_home_threads WHERE thread_id=?", (s.first,)),
             lambda a: len(a["rows"]) == 3),
            ("proof lost", 0, lambda: s.sql("UPDATE v2_assistant_composite_routes SET delivery_state='failed' "
                                            "WHERE input_identity='one'"), lambda a: str(s.one) not in a["rows"]),
            ("proof back", 0, lambda: s.sql("UPDATE v2_assistant_composite_routes SET delivery_state='landed' "
                                            "WHERE input_identity='one'"), lambda a: str(s.one) in a["rows"]),
            ("finished", 1, lambda: move(s, "finish", "finish", evidence="Done"),
             lambda a: thread(a)["state"] == "finished" and not thread(a)["can_reply"]),
        ]
        for name, count, change, shows in steps:
            _, received = await s.notices(change)
            assert [len(sent) for sent in received] == [count, count, 0], name
            notice = {"type": CHANGED, "stream_id": COMPOSITE_CHAT}
            if name == "merged":
                notice["affected_thread_id"] = s.first
            if name in ("rename", "filed", "tag added", "undone", "lead cleared", "parked", "reopened", "finished"):
                notice["refresh_only"] = True
            if name == "tag removed":
                notice["affected_seqs"] = [s.one]
            assert received == [[notice] * count, [notice] * count, []], name
            answer = await read(s.reader, s.one, post, reply)
            assert shows(answer), (name, answer)
            page = direction(await history(s.reader, include_thread_origins=True))
            for origin in page.values():
                origin.get("parent", {}).pop("preview", None)
            assert set(page) - {"two"} == {row["message_id"] for row in answer["rows"].values()}, name
            assert all(same(page[row["message_id"]], row["thread_origin"], answer["threads"])
                       for row in answer["rows"].values()), name
    journey(tmp_path, monkeypatch, body)


def test_moving_a_filed_thread_to_another_lane_sends_the_notice(tmp_path, monkeypatch):
    async def body(s):
        await lanes(s)
        filed = await file(s, LANE, 0)
        for lane, count in ((SECOND, 1), (SECOND, 0), (None, 1)):
            filed, received = await s.notices(lambda: file(s, lane, filed["sequence"], filing_mode="home_lane_v1"))
            assert [len(sent) for sent in received] == [count, count, 0], lane
            assert all(frame.get("refresh_only") is True for device in received for frame in device)
            assert (await read(s.reader, s.one))["threads"][s.first]["home_lane"] == lane
    journey(tmp_path, monkeypatch, body)


def test_a_device_that_lost_its_right_gets_no_labels(tmp_path, monkeypatch):
    async def body(s):
        registry = s.h.server.operator_credential_registry
        compute = labels._labels

        def revoked_during_the_read(*args):
            result = compute(*args)
            registry.revoke(s.phone_credential)
            return result
        with monkeypatch.context() as patch:
            patch.setattr(labels, "_labels", revoked_during_the_read)
            refused = await read(s.other, s.one)
        assert refused["error_code"] == "thread_labels_unauthorized" and "rows" not in refused
        assert (await read(s.other, s.one))["error_code"] == "thread_labels_unauthorized"
        assert (await read(s.reader, s.one))["rows"]

        # A malformed proof concerns its row. An unavailable source must not look like rows without a label.
        for error, code in ((KeyError("synthetic"), None), (sqlite3.OperationalError("synthetic"), "thread_ledger_source_unavailable")):
            with monkeypatch.context() as patch:
                patch.setattr(origins, "_input", Mock(side_effect=error))
                answer = await read(s.reader, s.one, s.post["event_id"])
            assert answer.get("error_code") == code
            assert code or set(answer["rows"]) == {str(s.post["event_id"])}
    journey(tmp_path, monkeypatch, body)


def app_reply(show):
    """replyRoute in assistant_thread_labels.js and `writable` on the phone, without the session check."""
    if show["merged_into"] is not None or show["canonical_thread_id"] != show["thread_id"]:
        return False
    if "chat" in show:
        return show["state"] == "open" and show["lead_qualifies"] is True and show["chat"] == show["lead"]
    if show["append_protocol"] == "composite_v2":
        return show["state"] in ("open", "parked")
    return (show["state"] == "open" and show["append_protocol"] == "composite_v1"
            and show["lead_qualifies"] is True and bool(show["append_target"]))


async def replies(h, identities):
    """can_reply of each thread, equal to what the apps make of thread.show for the same reader."""
    result = []
    for identity in identities:
        show = await rpc(h, "thread.show", thread_id=identity, include_context=True, append_protocol="composite_v2")
        label = await h.store.read_feature(lambda conn: labels._thread(conn, h.ledger, COMPOSITE_CHAT, identity, OPERATOR))
        assert label["can_reply"] is app_reply(show), show
        assert (label["state"], label["title"], label["merged_into"]) == (show["state"], show["title"], show["merged_into"])
        assert (label["home_lane"], label["color_key"]) == (show["filing"]["home_lane"], show["filing"]["color_key"])
        result.append(label["can_reply"])
    return result


def test_can_reply_is_what_the_apps_read_from_the_thread(tmp_path, monkeypatch):
    async def body(s):
        h = s.h
        parked, waking, finished, merged = [await opened(h, title) for title in ("Parked", "Waking", "Finished", "Merged")]

        async def decide(identity, action, **fields):
            current = await rpc(h, "thread.show", thread_id=identity)
            return await rpc(h, "thread." + action, thread_id=identity, request_id=action + identity,
                             expected_revision=current["revision"], reason="Synthetic reason", **fields)
        await decide(parked, "park", due_at="2099-01-01T00:00:00Z")
        await decide(waking, "defer", due_at="2099-01-01T00:00:00Z")
        await decide(finished, "finish", evidence="Done")
        await decide(merged, "merge", survivor_id=s.second,
                     expected_survivor_revision=(await rpc(h, "thread.show", thread_id=s.second))["revision"])
        every = [s.first, s.second, parked, waking, finished, merged]
        seen = {}
        for cutoff in ("off", "on"):
            await rpc(h, "setting.set", name="thread.legacy.cutoff", value=cutoff)
            seen[cutoff] = await replies(h, every)
        assert seen["on"] == [True, True, True, True, False, False]
        await h.store.mark_closed(*SEAT_B.split(":"), closed_at=tags.timestamp(), pane_status="pane_dead",
                                  expected_generation=h.gen[SEAT_B])
        assert await replies(h, every) == seen["on"]
    journey(tmp_path, monkeypatch, body)


def test_can_reply_in_a_registered_chat_needs_its_live_lead(tmp_path, monkeypatch):
    from test_shared_answering import file_store, plus_chat
    from test_thread_plus_manual import die
    from test_thread_registry import command
    file_store(tmp_path, monkeypatch)

    async def body(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            h.ledger = c.ledger
            assert await replies(h, [c.tid]) == [True]
            await die(h, c.pane, c.chat)
            await replies(h, [c.tid])
            await command(h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)
            await replies(h, [c.tid])
    _run(tmp_path, body, front_desk=True)


def test_unreadable_rows_and_streams_say_nothing(tmp_path, monkeypatch):
    async def body(s):
        await s.sql("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                    (s.second, "private", "operator:foreign", "fixture", "{}"))
        foreign = await s.h.store.submit(lambda conn: conn.execute(
            "SELECT max(event_id) FROM session_event_tail WHERE stream_id<>?", (COMPOSITE_CHAT,)).fetchone()[0])
        rows = [s.two, s.unfiled, 10 ** 9, *([foreign] if foreign else [])]
        answer = await read(s.reader, *rows)
        assert answer["rows"] == {} == answer["threads"] and "next_row" not in answer
        for client, stream in ((s.reader, SEAT_A), (s.reader, "missing:stream"), (s.scoped, COMPOSITE_CHAT)):
            refused = await read(client, s.one, stream=stream)
            assert refused["type"] == "thread_ledger.labels.read.error" and "rows" not in refused, refused
        assert (await read(s.reader, s.one, stream=SEAT_A))["error_code"] == "thread_labels_unauthorized"
        async with seat(s.h, SEAT_B) as lead:
            refused = await lead("thread_ledger.labels.read", stream_id=COMPOSITE_CHAT, rows=[s.one])
            assert refused["error_code"] == "thread_labels_unauthorized"
        for rows in ([], [True], ["1"], [0], [s.one, s.one], list(range(1, 502)), None):
            refused = await s.reader.rpc("thread_ledger.labels.read", stream_id=COMPOSITE_CHAT, rows=rows)
            assert refused["error_code"] == "thread_labels_invalid", rows
    journey(tmp_path, monkeypatch, body)


def clone(conn, thread_ids, count):
    """Copy proven questions and their answers in turn, one ordinary and one Home, each to one of the threads."""
    import hashlib
    import uuid

    def one(table, column, value):
        return dict(conn.execute(f"SELECT * FROM {table} WHERE {column}=?", (value,)).fetchone())

    def copy(table, row, **changes):
        values = {**row, **changes}
        return conn.execute(f"INSERT INTO {table}({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                            tuple(values.values())).lastrowid

    def event(row, message, identity, text=None, **raw):
        old = one("session_event_tail", "event_id", row["event_id"])
        value = json.loads(old.pop("event_json"))
        del old["event_id"]
        value.update(message_id=message)
        if "reply_to_message_id" in raw:
            value["reply_to_message_id"] = raw["reply_to_message_id"]
        value["raw"].update(raw)
        return copy("session_event_tail", old, identity=identity, event_key=identity, event_json=json.dumps(value))
    sources = []
    for key in ("one", "home"):
        route = one("v2_assistant_composite_routes", "input_identity", key)
        sources.append((key, route, one("v2_send_receipts", "request_id", route["input_request_id"]),
                        one("v2_assistant_composite_publications", "reply_to_message_id", key),
                        dict(conn.execute("""SELECT * FROM v2_thread_tags WHERE subject_kind='operator_message'
                            AND subject_id=? AND target_kind='thread' ORDER BY rowid LIMIT 1""", (key,)).fetchone())))
    result = []
    for index in range(count // 2):
        source, route, receipt, publication, tag = sources[index % 2]
        thread, key, answer = thread_ids[index // 2 % len(thread_ids)], str(uuid.uuid4()), str(uuid.uuid4())
        request, message, home = "request-" + key, "publication:" + answer, source == "home"
        question = event(route, key, "assistant-input:" + key, input_identity=key, input_request_id=request)
        copy("v2_assistant_composite_routes", route, route_id="route-" + key, input_identity=key,
             dispatch_id="dispatch-" + key, input_request_id=request, event_id=question)
        copy("v2_send_receipts", receipt, receipt_id="receipt-" + key, request_id=request, optimistic_id=key)
        copy("v2_thread_tags", {name: value for name, value in tag.items() if name != "id"},
             subject_id=key, target_id=tag["target_id"] if home else thread)
        payload = json.loads(publication["canonical_payload_json"])
        payload.update(reply_to_message_id=key, **({} if home else {"thread_id": thread}))
        if payload.get("reply_to_message_ids"):
            payload["reply_to_message_ids"] = [key]
        canonical = json.dumps(payload)
        reply = event(publication, message, "assistant-publish:" + answer, reply_to_message_id=key,
                      **({} if home else {"thread": {"id": thread}}))
        copy("v2_assistant_composite_publications", publication, publication_key=answer, event_id=reply,
             reply_to_message_id=key, canonical_payload_json=canonical,
             payload_digest=hashlib.sha256(canonical.encode()).hexdigest())
        if home:
            for identity, sequence in ((key, question), (message, reply)):
                conn.execute("INSERT INTO v2_assistant_thread_links VALUES (?,?,?,?,1)",
                             (COMPOSITE_CHAT, identity, sequence, json.dumps([thread])))
        result += [question, reply]
    return result


async def many(s, threads, rows):
    """`rows` filed rows, half of them from Home, for `threads` threads with leads and lanes."""
    await answered(s)
    await answered_home(s)
    ids = [await opened(s.h, f"A thread title of a usual length for this list, number {n:03}") for n in range(threads)]

    def write(conn):
        with conn:
            return clone(conn, ids, rows)
    return ids, await s.h.store.submit(write)


def test_one_read_of_a_screen_is_small(tmp_path, monkeypatch):
    async def body(s):
        ids, rows = await many(s, 20, 120)
        answer = await read(s.reader, *rows)
        assert len(answer["rows"]) == 120 and set(answer["threads"]) == set(ids) and "next_row" not in answer
        assert all("parent" in answer["rows"][str(row)]["thread_origin"] for row in rows[1::2])
        size = len(s.reader.received[-1].encode())
        assert size <= 32 * 1024, size
        page = direction(await history(s.reader, include_thread_origins=True))
        for origin in page.values():
            origin.get("parent", {}).pop("preview", None)
        assert all(same(page[row["message_id"]], row["thread_origin"], answer["threads"])
                   for row in answer["rows"].values())
    journey(tmp_path, monkeypatch, body)


def test_cut_answer_covers_the_rows_before_next_row(tmp_path, monkeypatch):
    async def body(s):
        _, rows = await many(s, 20, 500 - 2)
        listed = [s.unfiled, *rows, 10 ** 9]
        whole, reads, rest = {}, 0, listed
        while rest:
            answer = await read(s.reader, *rest)
            size = len(s.reader.received[-1].encode())
            assert size <= 64 * 1024
            cut = rest.index(answer["next_row"]) if "next_row" in answer else len(rest)
            assert cut > 0 and set(answer["rows"]) <= {str(row) for row in rest[:cut]}
            # The one row without a label is missing before the cut, and only it.
            assert {str(row) for row in rest[:cut]} - set(answer["rows"]) <= {str(s.unfiled), str(10 ** 9)}
            assert set(answer["threads"]) == {key for row in answer["rows"].values() for key in (
                row["thread_origin"].get("thread_ids") or [row["thread_origin"]["thread_id"]])}
            whole.update(answer["rows"])
            rest, reads = rest[cut:], reads + 1
        assert set(whole) == {str(row) for row in rows} and reads == 2
    journey(tmp_path, monkeypatch, body)


def test_no_answer_is_longer_than_the_limit(tmp_path, monkeypatch):
    async def body(s):
        post, limit = s.post["event_id"], 64 * 1024

        async def titled(title, *rows, **fields):
            await rename(s, s.first, title)
            answer = await s.reader.rpc("thread_ledger.labels.read", stream_id=COMPOSITE_CHAT, rows=list(rows), **fields)
            return answer, len(s.reader.received[-1].encode())
        # The longest title that fits beside the longest `next_row`, and one letter more. Other rows change neither.
        name, pointer = "語" * 200, len(',"next_row":' + str(2**63 - 1))
        _, size = await titled("x", s.one, request_id=name)
        full = "x" * (limit - pointer - size + 1)
        alone, size = await titled(full, s.one, request_id=name)
        assert size == limit - pointer and set(alone["rows"]) == {str(s.one)} and alone["threads"][s.first]["title"] == full
        assert await titled(full, s.one, s.unfiled, request_id=name) == (alone, size)
        for others in ((), (s.unfiled,)):
            answer, size = await titled(full + "x", s.one, *others, request_id=name)
            assert answer.get("error_code") == "thread_labels_too_large" and not {"rows", "threads"} & answer.keys(), others
            assert size < 2000
        # A later row that is too long ends the answer, and the client goes on behind it.
        answer, size = await titled("語" * 22000, s.two, s.one, post)
        assert size <= limit and set(answer["rows"]) == {str(s.two)} and answer["next_row"] == s.one
        assert (await read(s.reader, s.unfiled, s.one))["next_row"] == s.one
        assert (await read(s.reader, s.one, s.two))["error_code"] == "thread_labels_too_large"
        assert set((await read(s.reader, s.two))["rows"]) == {str(s.two)}
        # Cuts at every place around the limit stay below it.
        for length in range(limit - 700, limit - 300, 7):
            answer, size = await titled("x" * length, s.two, s.one, post)
            assert size <= limit and set(answer["rows"]) >= {str(s.two)}, length
        for wrong in ("x" * 201, "x" * 70000, 7, ["x"], "two\nlines"):
            starts = len(s.reader.received)
            await s.reader.send({"type": "thread_ledger.labels.read", "request_id": wrong,
                                 "stream_id": COMPOSITE_CHAT, "rows": [s.one]})
            while not (frame := await s.reader.recv())["type"].startswith("thread_ledger.labels.read"):
                assert len(s.reader.received) > starts
            assert frame["error_code"] == "thread_labels_invalid" and "rows" not in frame, frame["error_code"]
    journey(tmp_path, monkeypatch, body)


def test_a_right_that_ends_before_the_send_takes_every_label_back(tmp_path, monkeypatch):
    async def body(s):
        server, send = s.h.server, s.h.server._send_direct
        revoked = []

        async def revoke_before_the_lock(websocket, frames, **fields):
            if fields.get("request_type") == "thread_ledger.labels.read" and not revoked:
                server.operator_credential_registry.revoke(s.phone_credential)
                revoked.append(True)
            return await send(websocket, frames, **fields)
        with monkeypatch.context() as patch:
            patch.setattr(server, "_send_direct", revoke_before_the_lock)
            refused = await read(s.other, s.one)
        assert revoked and refused == {"type": "thread_ledger.labels.read.error", "request_id": refused["request_id"],
                                       "error_code": "thread_labels_unauthorized", "error": "thread_labels_unauthorized"}
        assert (await read(s.reader, s.one))["rows"]
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("change", ["tag removed", "private", "merged", "refiled", "renamed", "parked"])
def test_a_label_that_changes_while_it_is_read_is_not_sent(tmp_path, monkeypatch, change):
    async def body(s):
        h, original, changed = s.h, s.h.store.read_feature, []
        subject = dict(subject="operator_message:one", stream=COMPOSITE_CHAT)
        await answered(s)
        changes = {
            "tag removed": lambda: rpc(h, "tag.remove", none_reason="Synthetic reason", tag="thread:" + s.first, **subject),
            "private": lambda: s.sql("INSERT INTO v2_thread_direct_starts VALUES (?,'private','operator:foreign','fixture','{}')",
                                     (s.first,)),
            "merged": lambda: move(s, "merge", "merge"),
            "refiled": lambda: rpc(h, "tag.add", tag="thread:" + s.second, **subject),
            "renamed": lambda: rename(s, s.first, "Renamed"),
            "parked": lambda: move(s, "park", "park", due_at="2099-01-01T00:00:00Z")}

        async def change_after_the_read(compute, **fields):
            result = await original(compute, **fields)
            if not changed and isinstance(result, dict) and s.first in result.get("threads", {}):
                changed.append(True)
                await changes[change]()
            return result
        with monkeypatch.context() as patch:
            patch.setattr(h.store, "read_feature", change_after_the_read)
            answer = await read(s.reader, s.one, s.two)
        assert changed
        if change in ("renamed", "parked"):  # The thread of each row is the same.
            assert set(answer["rows"]) == {str(s.one), str(s.two)}
        else:
            assert answer["error_code"] == "thread_ledger_source_unavailable" and not {"rows", "threads"} & answer.keys()
            assert "error_code" not in await read(s.reader, s.one, s.two)
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("mode", ["no composite", "other host", "shown"])
def test_labels_need_the_connection_that_history_needs(tmp_path, monkeypatch, mode):
    from smoke.test_connection_logging_socket import _connection

    async def body(s):
        subscribe = {"no composite": {}, "other host": {"assistant_composite_v1": True, "opened_by_host_ids": ["unrelated-host"]},
                     "shown": {"assistant_composite_v1": True}}[mode]
        async with _connection(s.h.server) as socket:
            ready = await socket.hello(envelope=s.h.server.operator_credential_registry.issue("pentacle")[1], subscribe=subscribe,
                                       capabilities={} if mode == "no composite" else {"assistant_composite_v1": True})
            flags = next(frame for frame in ready if frame["type"] == "snapshot")["capabilities"]
            page = await socket.rpc("request_stream_events", stream_id=COMPOSITE_CHAT, include_thread_origins=True)
            answer = await read(socket, s.one)
            listed = await socket.rpc("thread_ledger.thread.list")
        shown = mode == "shown"
        assert ("thread_labels_v1" in flags) is shown and listed["type"] == "thread_ledger.thread.list.ok"
        assert page.get("error_code") == answer.get("error_code") == (None if shown else "unknown_session")
        assert ("rows" in answer) is ("threads" in answer) is shown
    journey(tmp_path, monkeypatch, body)


def test_snapshot_names_the_read_only_to_a_device_that_may_use_it(tmp_path, monkeypatch):
    from smoke.test_connection_logging_socket import _connection

    async def body(s):
        async def flags(envelope):
            async with _connection(s.h.server) as socket:
                ready = await socket.hello(envelope=envelope, subscribe={"assistant_composite_v1": True},
                                           capabilities={"assistant_composite_v1": True})
                return next(frame for frame in ready if frame["type"] == "snapshot")["capabilities"]
        registry = s.h.server.operator_credential_registry
        assert (await flags(registry.issue("pentacle")[1]))["thread_labels_v1"] is True
        assert (await flags(registry.issue("pentacle-mobile")[1]))["thread_labels_v1"] is True
        assert "thread_labels_v1" not in await flags(
            registry.issue("pentacle-mobile", scope={"stream": COMPOSITE_CHAT})[1])
    journey(tmp_path, monkeypatch, body)


async def browse(client, **options):
    return await client.rpc("thread_ledger.thread.list", **{
        "overview": True, "include_context": True, "view": "open_attention", **options})


def test_list_updates_require_a_negotiated_reader_and_a_publisher(tmp_path, monkeypatch):
    from smoke.test_connection_logging_socket import _connection

    async def body(s):
        flag = "thread_list_changes_v1"
        for reader in (s.reader, s.other):
            assert (await browse(reader)).get(flag) is True
        assert flag not in await browse(s.scoped)
        for options in ({"overview": False}, {"include_context": False}, {"view": "other"}, {"state": "open"}):
            assert flag not in await browse(s.reader, **options)
        async with _connection(s.h.server) as plain:
            await plain.hello(envelope=s.h.server.operator_credential_registry.issue("pentacle")[1],
                              subscribe={"snapshot": False, "mode": "rpc"})
            result = await browse(plain)
            assert result.get("view") == "open_attention" and flag not in result
        for method in ("notify_thread_origins_changed", "broadcast"):
            with monkeypatch.context() as patch:
                patch.setattr(s.h.composite, method, None)
                result = await browse(s.reader)
                assert result.get("view") == "open_attention" and flag not in result
    journey(tmp_path, monkeypatch, body)


def test_list_notice_only_for_committed_changes(tmp_path, monkeypatch):
    from server import VerbError

    async def body(s):
        await answered(s)
        notice = {"type": CHANGED, "stream_id": COMPOSITE_CHAT, "refresh_only": True, "list_only": True}

        async def change(action, auth, **args):
            async def send():
                return await rpc(s.h, "thread." + action, auth, **args)

            result, sent = await s.notices(send)
            expected = dict(notice)
            if action != "open":
                expected.pop("list_only")
            assert sent == [[expected], [expected], []], action
            again, sent = await s.notices(send)
            assert again["thread_id"] == result["thread_id"]
            assert sent == [[], [], []], action
            return result["thread_id"]

        async def rows():
            return {row["thread_id"]: row for row in (await browse(s.other))["threads"]}

        new = await change("open", s.desk, request_id="one-open", title="List update")
        assert (await rows())[new]["title"] == "List update"
        await change("lead.clear", s.desk, thread_id=s.first)
        assert not (await rows())[s.first].get("lead")

        async def rolled_back():
            def fail(*args):
                raise ValueError("thread_revision_conflict")

            with monkeypatch.context() as patch, pytest.raises(VerbError):
                patch.setattr("thread_public_append.record_public_open", fail)
                await opened(s.h, "Rolled back")
        assert (await s.notices(rolled_back))[1] == [[], [], []]
        assert all(row["title"] != "Rolled back" for row in (await rows()).values())

        async def rejected():
            with pytest.raises(VerbError):
                await rpc(s.h, "thread.park", thread_id=new, expected_revision="stale", request_id="bad")
        assert (await s.notices(rejected))[1] == [[], [], []]
        transitions = [("park", {"due_at": "2099-01-01T00:00:00Z"}), ("reopen", {}), ("finish", {"evidence": "Done"})]
        for action, fields in transitions:
            current = await rpc(s.h, "thread.show", thread_id=new)
            await change(action, OPERATOR, thread_id=new, expected_revision=current["revision"],
                         request_id=action, reason="List change", **fields)
            assert (new in await rows()) == (action == "reopen")
    journey(tmp_path, monkeypatch, body)


def test_waiting_for_a_reply_is_not_a_finished_thread(tmp_path, monkeypatch):
    async def body(s):
        await answered(s)
        found = [(s.first, SEAT_B, "unfiled", [{"created_at": tags.timestamp()}])]
        monkeypatch.setattr("thread_native.unfiled_sends", lambda conn: iter(found))
        result, sent = await s.notices(lambda: rpc(s.h, "thread.finish", s.desk, thread_id=s.first))
        assert result["wait_code"] == "thread_pending_reply"
        assert sent == [[], [], []]
    journey(tmp_path, monkeypatch, body)


def test_list_updates_excluded_by_subscription_keep_the_short_interval(tmp_path, monkeypatch):
    from smoke.test_connection_logging_socket import _connection

    async def body(s):
        async with _connection(s.h.server) as excluded:
            await excluded.hello(envelope=s.h.server.operator_credential_registry.issue("pentacle")[1],
                                 subscribe={"snapshot": False, "mode": "rpc", "assistant_composite_v1": True,
                                            "exclude_event_types": [CHANGED]},
                                 capabilities={"assistant_composite_v1": True})
            reply = await browse(excluded)
            assert reply["view"] == "open_attention"
            assert (await browse(s.reader))["thread_list_changes_v1"] is True
            start = len(excluded.received)
            _, (reader, other, scoped) = await s.notices(lambda: opened(s.h, "New"))
            await s.settled(excluded)
            assert reader == other == [{"type": CHANGED, "stream_id": COMPOSITE_CHAT, "refresh_only": True, "list_only": True}]
            assert not scoped and not frames(excluded, start)
            assert "thread_list_changes_v1" not in reply
    journey(tmp_path, monkeypatch, body)
