"""Publication tags use the existing atomic publication path."""
import json

import pytest

from test_assistant_owed import ASSISTANT, ROOT, note, reply, run


async def require_tags(h):
    def set_required(conn):
        with conn:
            conn.execute("INSERT OR REPLACE INTO kv VALUES ('thread.tags.required','on')")
    await h.store.submit(set_required)


@pytest.mark.parametrize("form", ["final", "prose", "status", "proactive_ack"])
def test_tags_required_is_atomic(tmp_path, form):
    async def body(h):
        await require_tags(h)
        if form == "final":
            route = await h.route("input")
            msg = reply(h, route, owes="follow up", owes_due="+1h")
        else:
            await h.route("input")
            msg = note(h, "note-key", ref="message:input")
            if form != "prose":
                msg["publish_kind"] = "status"
            if form == "proactive_ack":
                msg["response_state"] = "acknowledged"
        before = await h.answers()
        with pytest.raises(ValueError, match="^assistant_publish_tags_required"):
            await h.composite.publish(msg, actor_stream_id=ROOT)
        assert await h.answers() == before
        def counts(conn):
            tables = ("v2_assistant_composite_publications", "v2_assistant_owed",
                      "v2_thread_tags", "v2_thread_entries")
            return [conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables]
        assert await h.store.submit(counts) == [0, 0, 0, 0]
    run(tmp_path, body)


def test_tags_are_outside_the_canonical_payload_and_replay(tmp_path):
    async def body(h):
        route = await h.route("input")
        msg = reply(h, route, tags=["goal:epic_example", "lane:wl-example", "goal:epic_example"])
        first = await h.composite.publish(msg, actor_stream_id=ROOT)
        assert set(first["tags"]) == {"goal:epic_example", "lane:wl-example"}
        stored = (await h.publications(route["dispatch_id"]))[0]
        assert "tags" not in json.loads(stored["canonical_payload_json"])
        await require_tags(h)
        replay = await h.composite.publish(reply(h, route, tags=["invalid"]), actor_stream_id=ROOT)
        assert replay["duplicate"]
        assert replay["tags"] == first["tags"]
    run(tmp_path, body)


def test_only_canonical_ack_gets_daemon_none(tmp_path):
    async def body(h):
        await require_tags(h)
        route = await h.route("input")
        msg = reply(h, route)
        msg.update(request_id=msg["request_id"] + ":ack", publish_kind="status",
                   response_state="acknowledged")
        result = await h.composite.publish(msg, actor_stream_id=ROOT)
        assert result["tags"] == ["none"]
        rows = await h.store.submit(lambda conn: conn.execute(
            "SELECT subject_kind, subject_stream, origin, set_by FROM v2_thread_tags"
        ).fetchall())
        assert list(map(tuple, rows)) == [("publication", ASSISTANT, "default", "daemon")]
    run(tmp_path, body)


@pytest.mark.parametrize("invalid", [["none", "goal:epic_example"], ["project:example"], ["goal:bad"], [], None])
def test_invalid_tags_leave_no_publication(tmp_path, invalid):
    async def body(h):
        route = await h.route("input")
        with pytest.raises(ValueError, match="^assistant_publish_tags_invalid"):
            await h.composite.publish(reply(h, route, tags=invalid), actor_stream_id=ROOT)
        assert await h.publications(route["dispatch_id"]) == []
        assert not await h.answers()
    run(tmp_path, body)


def test_replay_returns_corrected_resolution_and_preserves_original_conflict(tmp_path):
    async def body(h):
        from test_thread_brief import GOAL, OPERATOR, seed_brief
        from thread_ledger import Ledger
        await h.store.submit(seed_brief)
        route = await h.route("input")
        missing = "goal:epic_missing"
        result = await h.composite.publish(reply(h, route, tags=[missing]), actor_stream_id=ROOT)
        assert result["tags_unresolved"] == [missing]
        ledger = Ledger(h.store, h.composite)
        subject = "publication:publish:" + route["dispatch_id"]
        await ledger.request("tag.add", {"subject": subject, "tag": "goal:" + GOAL}, OPERATOR)
        await ledger.request("tag.remove", {"subject": subject, "tag": missing}, OPERATOR)
        before = (await ledger.request("tags", {"subject": subject}, OPERATOR))["episodes"]
        await require_tags(h)
        result = await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        assert result["duplicate"] and result["tags"] == ["goal:" + GOAL] and result["tags_unresolved"] == []
        assert (await ledger.request("tags", {"subject": subject}, OPERATOR))["episodes"] == before
        conflict = reply(h, route)
        conflict["message"] = "Changed body"
        with pytest.raises(ValueError, match="assistant_publication_idempotency_conflict"):
            await h.composite.publish(conflict, actor_stream_id=ROOT)
        def unavailable(conn):
            with conn:
                conn.execute("UPDATE v2_work_index_state SET state_json=json_set(state_json,'$.available',0)")
        await h.store.submit(unavailable)
        result = await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        assert result["tags_unresolved"] is None
    run(tmp_path, body)


def test_none_only_reaches_previously_untagged_operator_message(tmp_path):
    async def body(h):
        from test_thread_brief import OPERATOR
        from thread_ledger import Ledger
        ledger = Ledger(h.store, h.composite)
        for key in ("unclassified", "corrected"):
            route = await h.route(key)
            if key == "corrected":
                await ledger.request("tag.add", {"subject": "operator_message:" + key,
                                                "tag": "goal:epic_example"}, OPERATOR)
            await h.composite.publish(reply(h, route, tags=["none"]), actor_stream_id=ROOT)
        for name, kind in (("unclassified", "none"), ("corrected", "goal")):
            rows = (await ledger.request("tags", {"subject": "operator_message:" + name}, OPERATOR))["episodes"]
            assert [row["target_kind"] for row in rows] == [kind]
    run(tmp_path, body)


@pytest.mark.parametrize("fail_after_member", [False, True])
def test_batch_union_and_rollback(tmp_path, monkeypatch, fail_after_member):
    from test_assistant_dispatch_turn_final import run as run_dispatch
    from test_thread_brief import OPERATOR
    from thread_ledger import Ledger
    import thread_tags as tags

    async def body(h):
        ledger = Ledger(h.store, h.composite)
        head, corrected, none, desk = [await h.route(k) for k in ("head", "corrected", "none", "desk")]
        h.composite.broadcast = h.broadcast
        await ledger.request("tag.add", {"subject": "operator_message:corrected", "tag": "goal:epic_prior"}, OPERATOR)
        await ledger.request("tag.add", {"subject": "operator_message:none", "tag": "none"}, OPERATOR)
        def mark_desk(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_routes SET route_json=json_set(route_json,'$.desk_dispatch',1) "
                             "WHERE route_id=?", (desk["route_id"],))
        await h.store.submit(mark_desk)
        msg = reply(h, head, tags=["goal:epic_example", "lane:wl-example"],
                    reply_to_message_ids=["head", "corrected", "none", "desk"], owes="follow up")
        if fail_after_member:
            native_add = tags.add_tags
            def inject(conn, entry, targets, **actor):
                native_add(conn, entry, targets, **actor)
                if entry.subject[2] == "corrected":
                    raise RuntimeError("injected after member tags")
            monkeypatch.setattr(tags, "add_tags", inject)
            before = list(h.frames)
            with pytest.raises(RuntimeError, match="injected after member tags"):
                await h.composite.publish(msg, actor_stream_id=ROOT)
            assert h.frames == before
            assert not await h.answers()
            def counts(conn):
                tables = ("v2_assistant_composite_publications", "v2_assistant_owed", "v2_thread_tags",
                          "v2_thread_entries")
                return [conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables]
            assert await h.store.submit(counts) == [0, 0, 2, 2]
            return
        result = await h.composite.publish(msg, actor_stream_id=ROOT)
        assert len(result["closed_dispatch_ids"]) == 3
        assert len(await h.answers()) == 1
        for identity, extra in (("head", set()), ("corrected", {"epic_prior"}), ("none", set()), ("desk", set())):
            rows = await h.store.submit(lambda conn: tags.episodes(conn, ("operator_message", ASSISTANT, identity)))
            live = {row["target_id"] for row in rows if row["retired_at"] is None}
            assert live == ({"epic_example", "wl-example"} | extra if identity != "desk" else set())
            if identity == "none":
                assert rows[0]["target_kind"] == "none" and rows[0]["retired_by"] == ROOT
        with pytest.raises(ValueError, match="thread_subject_not_found"):
            await ledger.request("tags", {"subject": "publication:publish:" + corrected["dispatch_id"]}, OPERATOR)
    run_dispatch(body, strict=False)


def test_untagged_replay_across_switch_and_goal_without_lane(tmp_path):
    async def body(h):
        from test_thread_brief import GOAL, OPERATOR, seed_brief
        from thread_ledger import Ledger
        await h.store.submit(seed_brief)
        def no_lane(conn):
            with conn:
                conn.execute("UPDATE v2_work_index_state SET state_json=json_set(state_json,?,NULL)",
                             (f"$.goal_observations.{GOAL}.facts.lane_id",))
        await h.store.submit(no_lane)
        legacy = await h.route("legacy")
        stored = await h.composite.publish(reply(h, legacy), actor_stream_id=ROOT)
        assert stored["tags"] == []
        await require_tags(h)
        assert (await h.composite.publish(reply(h, legacy), actor_stream_id=ROOT))["tags"] == []
        target = await h.route("target")
        msg = reply(h, target, tags=["goal:" + GOAL])
        msg["message"] = "The tagged result"
        assert (await h.composite.publish(msg, actor_stream_id=ROOT))["tags_unresolved"] == []
        assert len((await Ledger(h.store, h.composite).request("timeline", {"goal": GOAL}, OPERATOR))["entries"]) == 2
    run(tmp_path, body)
