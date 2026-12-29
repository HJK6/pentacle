"""Publication tags use the existing atomic publication path."""
import json

import pytest

from test_assistant_owed import ASSISTANT, ROOT, note, reply, run as run_owed


async def prepare_ledger(h):
    from thread_ledger import ThreadLedger
    ledger = ThreadLedger(h.store, h.composite)
    await ledger.initialize()
    h.ledger = h.composite.thread_ledger = ledger


def run(tmp_path, body):
    async def setup(h):
        # This fixture exercises filing on publication before a separate classification.
        await h.store.put('thread.first_reply_enforcement', 'off')
        await prepare_ledger(h)
        await body(h)
    run_owed(tmp_path, setup)


async def require_tags(h):
    await h.ledger.request("setting.set", {"name": "thread.tags.required", "value": "on"},
                           {"operator_authenticated": True, "operator_principal": "operator:fixture"})


@pytest.mark.parametrize("targets", [
    ["management"], ["idea"], ["issue"], ["issue", "lane:wl-example"],
    ["goal:epic_example", "issue"], ["management:legacy"],
])
def test_configured_live_kinds_round_trip_through_route(tmp_path, targets):
    from test_thread_brief import OPERATOR

    async def body(h):
        await require_tags(h)
        route = await h.route("input")
        message = reply(h, route, tags=targets)
        publication = await h.composite.publish(message, actor_stream_id=ROOT)
        assert publication["tags"] == targets
        for subject, origin in (
            ("publication:" + publication["publication_key"], "publish"),
            ("operator_message:input", "reply"),
        ):
            episodes = (await h.ledger.request("tags", {"subject": subject}, OPERATOR))["episodes"]
            assert [(row["target_kind"], row["target_id"], row["origin"]) for row in episodes] == [
                (tag.split(":")[0], tag.partition(":")[2], origin) for tag in targets
            ]

    run(tmp_path, body)


def test_missing_place_stays_on_one_publication_episode(tmp_path):
    from test_thread_brief import OPERATOR

    async def body(h):
        await require_tags(h)
        route = await h.route("input")
        reason = "Where should access requests go?"
        published = await h.composite.publish(
            reply(h, route, tags=["none"], none_reason=" " + reason + " "), actor_stream_id=ROOT)
        assert published["tags"] == ["none"]
        publication = {"subject": "publication:" + published["publication_key"]}
        first, = (await h.ledger.request("tags", publication, OPERATOR))["episodes"]
        assert first["none_reason"] == reason
        inherited, = (await h.ledger.request("tags", {"subject": "operator_message:input"},
                                             OPERATOR))["episodes"]
        assert inherited["none_reason"] is None
        stored, = await h.publications(route["dispatch_id"])
        assert "none_reason" not in json.loads(stored["canonical_payload_json"])
        event = await h.store.submit(lambda c: c.execute(
            "SELECT event_json FROM session_event_tail WHERE event_id=?", (published["event_id"],)
        ).fetchone()[0])
        assert reason not in event and "none_reason" not in event
        replay = await h.composite.publish(reply(h, route, tags=["none"], none_reason="Replayed"),
                                           actor_stream_id=ROOT)
        assert replay["duplicate"] and replay["tags"] == ["none"]
        assert (await h.ledger.request("tags", publication, OPERATOR))["episodes"] == [first]
        audit = (await h.ledger.request("audit", {}, OPERATOR))["categories"]
        assert audit["none"]["total"] == 2
        assert audit["missing_place"]["total"] == 1
        await h.ledger.request("tag.add", publication | {"tag": "lane:wl-example"}, OPERATOR)
        corrected = (await h.ledger.request("tags", publication, OPERATOR))["episodes"]
        for old_reason in (None, ["invalid metadata"], "Different"):
            replay = await h.composite.publish(reply(h, route, tags=["none"], none_reason=old_reason),
                                               actor_stream_id=ROOT)
            assert replay["duplicate"] and replay["tags"] == ["lane:wl-example"]
        assert (await h.ledger.request("tags", publication, OPERATOR))["episodes"] == corrected

    run(tmp_path, body)


@pytest.mark.parametrize("tags,reason", [
    (["none"], None), (["none"], []), (["none"], "   "),
    (["none"], "one\u2028two"), (["none"], "line\n"), (["none"], "line\x00"),
    (["none"], "x" * 201), (["lane:wl-example"], "A missing place"), (None, "A missing place"),
])
def test_bad_missing_place_is_atomic(tmp_path, tags, reason):
    async def body(h):
        await require_tags(h)
        route = await h.route("input")
        fields = {"tags": tags} if tags is not None else {}
        with pytest.raises(ValueError, match="^assistant_publish_tags_invalid"):
            await h.composite.publish(reply(h, route, none_reason=reason, **fields), actor_stream_id=ROOT)
        assert not await h.publications(route["dispatch_id"])
        assert not await h.answers()

    run(tmp_path, body)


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


def test_acknowledgment_has_no_silent_none_default(tmp_path):
    async def body(h):
        await require_tags(h)
        route = await h.route("input")
        msg = reply(h, route)
        msg.update(request_id=msg["request_id"] + ":ack", publish_kind="status",
                   response_state="acknowledged")
        # No silent default: an unclassified acknowledgment is refused like any first reply.
        with pytest.raises(ValueError, match="^assistant_publish_tags_required"):
            await h.composite.publish(msg, actor_stream_id=ROOT)
        assert await h.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_thread_tags").fetchone()) is None
        # A none classification on an acknowledgment carries its own explicit reason.
        classified = dict(msg, tags=["none"], none_reason="No work lane applies")
        assert (await h.composite.publish(classified, actor_stream_id=ROOT))["tags"] == ["none"]
        rows = await h.store.submit(lambda conn: conn.execute(
            "SELECT origin, set_by, none_reason FROM v2_thread_tags "
            "WHERE subject_kind='publication' AND retired_at IS NULL").fetchall())
        assert list(map(tuple, rows)) == [("publish", ROOT, "No work lane applies")]
    run(tmp_path, body)


def test_none_classification_requires_a_reason(tmp_path):
    async def body(h):
        await require_tags(h)
        route = await h.route("input")
        # Missing reason is refused atomically, with no tag written.
        with pytest.raises(ValueError, match="assistant_publish_none_reason_required"):
            await h.composite.publish(reply(h, route, tags=["none"]), actor_stream_id=ROOT)
        assert await h.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_thread_tags").fetchone()) is None
        # A blank reason is an invalid reason.
        with pytest.raises(ValueError, match="assistant_publish_tags_invalid"):
            await h.composite.publish(reply(h, route, tags=["none"], none_reason="   "), actor_stream_id=ROOT)
        # A specific reason is accepted.
        assert (await h.composite.publish(
            reply(h, route, tags=["none"], none_reason="No work lane applies"),
            actor_stream_id=ROOT))["tags"] == ["none"]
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
        await h.store.submit(seed_brief)
        route = await h.route("input")
        missing = "goal:epic_missing"
        result = await h.composite.publish(reply(h, route, tags=[missing]), actor_stream_id=ROOT)
        assert result["tags_unresolved"] == [missing]
        ledger = h.ledger
        subject = "publication:publish:" + route["dispatch_id"]
        await ledger.request("tag.add", {"subject": subject, "tag": "goal:" + GOAL}, OPERATOR)
        await ledger.request("tag.remove", {"subject": subject, "tag": missing}, OPERATOR)
        before = (await ledger.request("tags", {"subject": subject}, OPERATOR))["episodes"]
        replay_before = await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        assert replay_before["duplicate"] and replay_before["tags"] == ["goal:" + GOAL]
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
        ledger = h.ledger
        for key in ("unclassified", "corrected"):
            route = await h.route(key)
            if key == "corrected":
                await ledger.request("tag.add", {"subject": "operator_message:" + key,
                                                "tag": "goal:epic_example"}, OPERATOR)
            await h.composite.publish(reply(h, route, tags=["none"], none_reason="No work lane applies"),
                                      actor_stream_id=ROOT)
        for name, kind in (("unclassified", "none"), ("corrected", "goal")):
            rows = (await ledger.request("tags", {"subject": "operator_message:" + name}, OPERATOR))["episodes"]
            assert [row["target_kind"] for row in rows] == [kind]
    run(tmp_path, body)


@pytest.mark.parametrize("fail_after_member", [False, True])
def test_batch_union_and_rollback(tmp_path, monkeypatch, fail_after_member):
    from test_assistant_dispatch_turn_final import run as run_dispatch
    from test_thread_brief import OPERATOR
    import thread_tags as tags

    async def body(h):
        await h.store.put(tags.ENFORCE, "off")
        await prepare_ledger(h)
        ledger = h.ledger
        head, corrected, none, desk = [await h.route(k) for k in ("head", "corrected", "none", "desk")]
        h.composite.broadcast = h.broadcast
        await ledger.request("tag.add", {"subject": "operator_message:corrected", "tag": "goal:epic_prior"}, OPERATOR)
        await ledger.request("tag.add", {"subject": "operator_message:none", "tag": "none",
                                         "none_reason": "No work lane applies"}, OPERATOR)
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


def test_replay_of_a_stored_untagged_publication_keeps_its_event(tmp_path, monkeypatch):
    import thread_tags as tags

    async def body(h):
        route = await h.route("legacy")
        # An earlier release accepted a reply without tags.
        with monkeypatch.context() as earlier:
            earlier.setattr(tags, "validate_publication_tags", lambda *args, **kwargs: (None, None))
            stored = await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        assert stored["tags"] == []
        await h.ledger.initialize()
        again = await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        assert again["duplicate"] and again["event_id"] == stored["event_id"] and again["tags"] == []
    run(tmp_path, body)


def test_goal_without_lane_files_a_tagged_publication(tmp_path):
    async def body(h):
        from test_thread_brief import GOAL, OPERATOR, seed_brief
        await h.store.submit(seed_brief)
        def no_lane(conn):
            with conn:
                conn.execute("UPDATE v2_work_index_state SET state_json=json_set(state_json,?,NULL)",
                             (f"$.goal_observations.{GOAL}.facts.lane_id",))
        await h.store.submit(no_lane)
        await require_tags(h)
        target = await h.route("target")
        msg = reply(h, target, tags=["goal:" + GOAL])
        msg["message"] = "The tagged result"
        assert (await h.composite.publish(msg, actor_stream_id=ROOT))["tags_unresolved"] == []
        assert len((await h.ledger.request("timeline", {"goal": GOAL}, OPERATOR))["entries"]) == 2
    run(tmp_path, body)


@pytest.mark.parametrize("targets", [["goal:epic_example"], ["lane:wl-example"], ["goal:epic_example", "lane:wl-example"],
                                   ["none"]])
def test_receipt_matches_live_episode_attribution(tmp_path, targets):
    async def body(h):
        from test_thread_brief import OPERATOR
        from thread_tags import instant, tag_text, timestamp
        await require_tags(h)
        route = await h.route("input")
        before = instant(timestamp())
        extra = {"none_reason": "No work lane applies"} if targets == ["none"] else {}
        published = await h.composite.publish(reply(h, route, tags=targets, **extra), actor_stream_id=ROOT)
        episodes = (await h.ledger.request(
            "tags", {"subject": "publication:" + published["publication_key"]}, OPERATOR))["episodes"]
        assert [tag_text((item["target_kind"], item["target_id"])) for item in episodes] == targets == published["tags"]
        assert all(item["origin"] == "publish" and item["set_by"] == ROOT and item["set_generation"] == h.generation
                   and before <= instant(item["set_at"]) <= instant(timestamp()) for item in episodes)
        # The work index fixture is unavailable for both the initial publish and replay.
        assert published["tags_unresolved"] is None
        replay = await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        assert replay["duplicate"] and replay["tags_unresolved"] is None
    run(tmp_path, body)
