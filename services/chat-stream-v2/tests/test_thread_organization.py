"""Thread filing and cleanup use the ledger and the existing source records."""
import pytest

from test_assistant_owed import ASSISTANT, ROOT, auth, owed, reply
from test_thread_brief import GOAL, LANE, OPERATOR, seed_brief
from test_thread_filing import run_with_questions, seed_question
from test_thread_publish_tags import run
from test_thread_registry import command, configure, opened, tag, timeline

SECOND = "wl-secondary"


def lanes(conn):
    seed_brief(conn)
    from _shared.lane_hues import LANE_HUE_KEYS
    with conn:
        conn.execute("UPDATE v2_assistant_composite_lanes SET hue=? WHERE lane_id=?", (LANE_HUE_KEYS[2], LANE))
        conn.execute("""INSERT INTO v2_assistant_composite_lanes
            (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
            VALUES (?,?,'execution','Secondary','active','2026-01-01','2026-01-01')""", (SECOND, ASSISTANT))


@pytest.mark.retired_evolution_path
def test_lane_filing_replay_override_and_history(tmp_path):
    async def body(h):
        await configure(h)
        await h.store.submit(lanes)
        tid = await opened(h, "Composer")
        initial = await command(h, "show", tid, include_context=True)
        assert initial["filing"]["home_lane"] is None
        assert initial["filing"]["color_key"] == "gray"
        args = dict(home_lane=LANE, linked_lanes=[SECOND], goal=GOAL, expected_filing=0)
        filed = await command(h, "file", tid, caller=auth(h), **args)
        from _shared.lane_hues import LANE_HUE_KEYS
        assert filed["color_key"] == LANE_HUE_KEYS[2] and filed["mark"] == tid
        assert filed["linked_lanes"] == [SECOND] and filed["goal"] == GOAL
        overview = await command(h, "list", include_context=True, overview=True)
        assert overview["threads"][0]["filing"] == {key: filed[key] for key in initial["filing"]}
        assert await command(h, "file", tid, caller=auth(h), **args) == filed
        with pytest.raises(ValueError, match="thread_filing_stale"):
            await command(h, "file", tid, home_lane=SECOND, expected_filing=0)
        with pytest.raises(ValueError, match="thread_filing_invalid"):
            await command(h, "file", tid, **(args | {"home_lane": "wl-absent"}))
        changed = await command(h, "file", tid, home_lane=SECOND, expected_filing=filed["sequence"])
        with pytest.raises(ValueError, match="thread_filing_locked"):
            await command(h, "file", tid, caller=auth(h), **(args | {"expected_filing": changed["sequence"]}))
        await h.ledger.request("rebuild", {}, OPERATOR)
        shown = await command(h, "show", tid, include_context=True)
        assert shown["filing"] == changed and shown["lead"] == initial["lead"]
        assert len((await command(h, "list"))["threads"]) == 1
        assert len(await timeline(h, tid)) == 3
    run(tmp_path, body)


def test_cleanup_read_only_and_resolved_duplicate_disappears(tmp_path):
    async def body(h):
        await configure(h)
        first = await opened(h, "Composer  melody")
        second = await opened(h, "composer melody")
        await opened(h, "Other")
        def changes(c):
            return c.total_changes
        before = await h.store.submit(changes)
        result = await command(h, "review")
        assert result == await command(h, "review")
        assert await h.store.submit(changes) == before
        assert result["duplicates"] == [sorted([first, second])]
        shown = await command(h, "show", second)
        await command(h, "finish", second, request_id="done", expected_revision=shown["revision"],
                      reason="Resolved", evidence="Delivered")
        assert (await command(h, "review"))["duplicates"] == []
    run(tmp_path, body)


def test_overview_groups_visible_activity_in_target_and_question_order(tmp_path):
    import thread_organization

    async def body(h, db):
        await configure(h)
        first = await opened(h, "First")
        second = await opened(h, "Second")
        seed_question(db, "q-open")
        seed_question(db, "q-closed", state="answered")

        def check(conn):
            def entry(kind, stream, key, day, *targets, retired=None):
                stamp = f"2099-01-{day:02d}"
                conn.execute("""INSERT INTO v2_thread_entries
                    (subject_kind,subject_stream,subject_id,entry_kind,happened_at,author,
                     opening_words,detail,pointer_json,written_at)
                    VALUES(?,?,?,?,?,'fixture','','','{}',?)""", (kind, stream, key, kind, stamp, stamp))
                conn.executemany("""INSERT INTO v2_thread_tags
                    (subject_kind,subject_stream,subject_id,target_kind,target_id,origin,set_by,set_at,retired_at)
                    VALUES(?,?,?,'thread',?,'event','fixture',?,?)""",
                    [(kind, stream, key, target, stamp, retired) for target in targets])

            with conn:
                entry("question", "a", "q-open", 4, first)
                entry("question", "b", "q-open", 2, first)
                entry("question", "a", "q-closed", 5, second, first)
                entry("publication", "", "new", 3, first)
                entry("operator_message", "a", "old", 1, first)
                entry("publication", "", "retired", 8, first, retired="2099-01-09")
                entry("question", "", "retired", 8, second, retired="2099-01-09")
                entry("thread_event", "", "ignored", 9, first)

            groups = []

            class Capture:
                def execute(self, sql, args=()):
                    cursor = conn.execute(sql, args)
                    if "v2_thread_entries" in sql:
                        rows = cursor.fetchall()
                        groups.append([tuple(row) for row in rows])
                        return rows
                    return cursor

            result = thread_organization.overview(
                Capture(), ASSISTANT, None, OPERATOR["operator_principal"], h.ledger.questions_path)
            activity, = groups
            # The opening events precede the tag groups. Multiple streams can share a question.
            assert len(activity) == 6
            assert activity[2:] == sorted([
                (first, "2099-01-03", None),
                (first, "2099-01-05", "q-closed"),
                (first, "2099-01-04", "q-open"),
                (second, "2099-01-05", "q-closed"),
            ], key=lambda row: (row[0], row[2] or ""))
            assert [(r["thread_id"], r["last_visible_at"], r["waiting"]) for r in result["threads"]] == [
                (second, "2099-01-05", False), (first, "2099-01-05", True)]

        await h.store.submit(check)
    run_with_questions(tmp_path, body)


def test_question_links_survive_rebuild_and_waiting_is_not_unread(tmp_path):
    async def body(h, db):
        await configure(h)
        tid = await opened(h, "Clarification")
        await h.route("message-one")
        await tag(h, "message-one", tid)
        seed_question(db, "q-prior", producer=ROOT, state="answered", answer={"text": "Approved"})
        await h.ledger.request("tag.add", {"subject": "question:q-prior", "tag": "thread:" + tid}, OPERATOR)
        seed_question(db, "q-example", producer=ROOT)
        context = {"input_id": "message-one", "prior_question_id": "q-prior"}
        with pytest.raises(ValueError, match="thread_question_context_invalid"):
            await h.ledger.request("tag.add", {"subject": "question:q-example", "tag": "thread:" + tid,
                                               "context": {"input_id": "unrelated"}}, OPERATOR)
        await h.ledger.request("tag.add", {"subject": "question:q-example", "context": context,
                                         "tag": "thread:" + tid}, OPERATOR)
        show = await command(h, "show", tid, include_context=True)
        assert show["waiting_for_operator"] == ["q-example"]
        assert (await command(h, "list", include_context=True, overview=True))["threads"][0]["waiting"]
        assert "unread" not in show
        from test_thread_filing import set_stored_answer
        set_stored_answer(db, "q-example", {"text": "Proceed"})
        await h.ledger.request("rebuild", {}, OPERATOR)
        after = await command(h, "show", tid, include_context=True)
        assert after["waiting_for_operator"] == []
        assert not (await command(h, "list", include_context=True, overview=True))["threads"][0]["waiting"]
        assert after["question_context"] == {"q-example": context}
        assert any(r["subject_id"] == "q-example" for r in await timeline(h, tid))
    run_with_questions(tmp_path, body)


def test_review_requires_final_reply_and_no_outstanding_promise(tmp_path):
    async def body(h):
        await configure(h)
        tid = await opened(h, "Result")
        route = await h.route("request-a")
        await tag(h, "request-a", tid)
        assert not (await command(h, "review"))["settled"]
        await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        assert (await command(h, "review"))["settled"] == [{"thread_id": tid, "answered": ["request-a"]}]
        oid = (await owed(h, "open", label="Follow up", message_id="request-a"))["item"]["owed_id"]
        assert not (await command(h, "review"))["settled"]

        def mature(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_owed SET due_at='2001-01-01T00:00:00Z'")
        await h.store.submit(mature)
        result = await command(h, "review")
        assert not result["settled"]
        assert result["overdue"] == [{"thread_id": tid, "owed_id": oid, "due_at": "2001-01-01T00:00:00Z"}]
    run(tmp_path, body)


def test_desk_initial_filing_on_v2_without_evolution(tmp_path):
    from sessions import VerbError
    from test_thread_leads import seat
    from test_thread_record import rpc

    async def body(h):
        await configure(h)
        await rpc(h, "setting.set", name="thread.append.v2.enabled", value="off")
        await h.store.submit(lanes)
        desk = auth(h)
        tid = (await command(h, "open", caller=desk, title="Release"))["thread_id"]
        lead = await seat(h)
        await command(h, "lead.set", tid, caller=desk, stream=lead["stream_id"])
        before = await command(h, "show", tid, include_context=True)
        assert before["lead_qualifies"] and before["filing"]["home_lane"] is None
        request = dict(thread_id=tid, home_lane=LANE, expected_filing=0)
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await rpc(h, "thread.file", desk, **request)
        await rpc(h, "setting.set", name="thread.append.v2.enabled", value="on")
        await rpc(h, "setting.set", name="thread.legacy.cutoff", value="on")
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", lead, **request)
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await rpc(h, "thread.file", OPERATOR, **request)
        for change in (dict(home_lane=None), dict(linked_lanes=[SECOND]), dict(goal=GOAL),
                       dict(expected_filing=False), dict(expected_filing=None)):
            with pytest.raises(VerbError, match="thread_evolution_disabled"):
                await rpc(h, "thread.file", desk, **(request | change))
        with pytest.raises(VerbError, match="thread_filing_invalid"):
            await rpc(h, "thread.file", desk, **(request | dict(home_lane="wl-missing")))
        filed = await rpc(h, "thread.file", desk, **request)
        assert filed["home_lane"] == LANE and not filed["operator_override"]
        assert filed["sequence"] > 0
        assert await rpc(h, "thread.file", desk, **request) == filed
        with pytest.raises(VerbError, match="thread_filing_stale"):
            await rpc(h, "thread.file", desk, **(request | dict(home_lane=SECOND)))
        shown = await command(h, "show", tid, include_context=True)
        item, = (await command(h, "list", include_context=True, overview=True))["threads"]
        assert shown["filing"] == item["filing"]
        assert item["filing"]["home_lane"] == LANE and shown["lead"] == before["lead"]
        for change in (dict(home_lane=SECOND), dict(home_lane=None), dict(linked_lanes=[SECOND]),
                       dict(goal=GOAL)):
            with pytest.raises(VerbError, match="thread_evolution_disabled"):
                await rpc(h, "thread.file", desk, **(request | dict(expected_filing=filed["sequence"]) | change))
        assert (await command(h, "show", tid, include_context=True))["filing"] == shown["filing"]
        for setting in ("thread.evolution.writes", "thread.lane.ownership"):
            assert (await rpc(h, "setting.get", name=setting))["value"] == "off"
    run(tmp_path, body)


def test_desk_initial_filing_requires_open_ordinary_sources(tmp_path):
    from sessions import VerbError
    from test_thread_record import rpc

    async def body(h):
        await configure(h)
        await h.store.submit(lanes)
        desk = auth(h)
        home, direct, parked, standing = [
            (await command(h, "open", caller=desk, title=title))["thread_id"]
            for title in ("Home", "Direct", "Parked", "Standing")
        ]
        unverified = await opened(h, "Without an origin")
        await command(h, "park", parked)

        def protect(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical)
                    VALUES (?,?,1)""", (ASSISTANT, home))
                conn.execute("""INSERT INTO v2_thread_direct_starts
                    (thread_id,request_id,operator,intent_digest,launch_json)
                    VALUES (?,'start','operator:private','digest','{}')""", (direct,))

        await h.store.submit(protect)
        h.ledger.public_append_standing_checker = lambda conn, identity: identity == standing
        await rpc(h, "setting.set", name="thread.append.v2.enabled", value="on")
        for tid, error in ((home, "thread_not_found"), (direct, "thread_public_append_unauthorized"),
                           (parked, "thread_not_open"), (standing, "thread_public_append_unauthorized"),
                           (unverified, "thread_public_append_unauthorized"), ([], "thread_id_invalid")):
            with pytest.raises(VerbError, match=error):
                await rpc(h, "thread.file", desk, thread_id=tid, home_lane=LANE, expected_filing=0)
        assert not await h.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_thread_events WHERE operation='filed'").fetchone())
    run(tmp_path, body)


@pytest.mark.retired_evolution_path
def test_initial_filing_retry_cannot_acknowledge_a_later_revision(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_thread_record import rpc
    import thread_registry

    async def body(h):
        await configure(h)
        await h.store.submit(lanes)
        desk = auth(h)
        tid = (await command(h, "open", caller=desk, title="Release"))["thread_id"]
        await rpc(h, "setting.set", name="thread.append.v2.enabled", value="on")
        initial = dict(thread_id=tid, home_lane=LANE, expected_filing=0)
        filed = await rpc(h, "thread.file", desk, **initial)
        moved = await rpc(h, "thread.file", desk, thread_id=tid, home_lane=SECOND,
                          expected_filing=filed["sequence"])

        def history(conn):
            return [row[0] for row in conn.execute("""SELECT sequence FROM v2_thread_events
                WHERE thread_id=? AND operation='filed' ORDER BY sequence""", (tid,))]

        sequences = [filed["sequence"], moved["sequence"]]
        assert await h.store.submit(history) == sequences
        retry = initial | dict(home_lane=SECOND)
        assert await rpc(h, "thread.file", desk, **retry) == moved
        monkeypatch.setattr(thread_registry, "evolution_writes", lambda: False)
        with pytest.raises(VerbError, match="thread_filing_stale"):
            await rpc(h, "thread.file", desk, **retry)
        assert await h.store.submit(history) == sequences
        shown = await command(h, "show", tid, include_context=True)
        assert shown["filing"]["sequence"] == moved["sequence"] and shown["filing"]["home_lane"] == SECOND
    run(tmp_path, body)


@pytest.mark.parametrize("already_filed", [False, True])
def test_desk_registers_only_requested_live_chat_on_initial_filing(tmp_path, already_filed):
    from test_thread_leads import seat, binding, close
    from test_thread_record import rpc, enable

    async def body(h):
        await configure(h)
        await enable(h)
        await h.store.submit(lanes)
        desk, agent = auth(h), await seat(h)
        tid = (await command(h, "open", caller=desk, title="Existing Chat"))["thread_id"]
        await command(h, "lead.set", tid, stream=agent["stream_id"])
        request = dict(thread_id=tid, home_lane=LANE, expected_filing=0)
        if already_filed:
            prior = await rpc(h, "thread.file", desk, **request)
        before = await command(h, "show", tid, include_context=True)
        assert "chat" not in before and before["lead"] == binding(agent)
        request["register_chat"] = binding(agent)
        result = await rpc(h, "thread.file", desk, **request)
        shown = await command(h, "show", tid, include_context=True)
        assert shown.get("chat") == shown["lead"] == binding(agent)
        assert shown["filing"]["sequence"] == result["sequence"]
        if already_filed:
            assert result["sequence"] == prior["sequence"]
        assert (await rpc(h, "thread.file", desk, **request)) == result
        assert await h.store.submit(lambda conn: conn.execute(
            "SELECT count(*) FROM v2_thread_chats WHERE thread_id=?", (tid,)).fetchone()[0]) == 1
        assert "chat" not in await command(h, "show", tid, caller=agent, include_context=True)
        await close(h, agent)
        assert "chat" not in await command(h, "show", tid, include_context=True)

    run(tmp_path, body)


@pytest.mark.parametrize("filed", [False, True])
def test_desk_setting_a_lead_registers_its_visible_chat(tmp_path, filed):
    from test_thread_leads import NEXT, seat, binding
    from test_thread_record import rpc, enable

    async def body(h):
        await configure(h)
        await enable(h)
        await h.store.submit(lanes)
        desk, agent = auth(h), await seat(h)
        tid = (await command(h, "open", caller=desk, title="A subject"))["thread_id"]
        if filed:
            await rpc(h, "thread.file", desk, thread_id=tid, home_lane=LANE, expected_filing=0)

        async def chat():
            return (await command(h, "show", tid, include_context=True)).get("chat")

        def hide(conn, value):
            with conn:
                conn.execute("UPDATE sessions SET visibility=? WHERE host=? AND session_name=?",
                             (value, *agent["stream_id"].split(":")))

        await h.store.submit(lambda conn: hide(conn, "hidden"))
        shown = await command(h, "lead.set", tid, caller=desk, stream=agent["stream_id"])
        assert shown["lead"] == binding(agent) and await chat() is None
        await h.store.submit(lambda conn: hide(conn, "default"))
        # The same step again gives the now visible lead its Chat, once.
        for _ in range(2):
            await command(h, "lead.set", tid, caller=desk, stream=agent["stream_id"])
        assert await chat() == binding(agent)

        second = await seat(h, NEXT)
        await h.store.submit(lambda conn: waiting(conn, tid, agent["stream_id"], True))
        await command(h, "lead.set", tid, caller=desk, stream=NEXT)
        assert await chat() == binding(second)  # In the same step, also with a message still waiting.
        await h.store.submit(lambda conn: waiting(conn, tid, agent["stream_id"], False))
        former = await h.store.submit(lambda conn: conn.execute(
            "SELECT generation FROM v2_thread_former_chats WHERE thread_id=? AND stream_id=?",
            (tid, agent["stream_id"])).fetchall())
        assert [row[0] for row in former] == [agent["session_generation"]]
        # The first lead can return. An operator's own assignment registers nothing.
        await command(h, "lead.set", tid, caller=desk, stream=agent["stream_id"])
        assert await chat() == binding(agent)
        await command(h, "lead.clear", tid, caller=desk)
        await command(h, "lead.set", tid, stream=NEXT)
        assert await chat() is None

    run(tmp_path, body)


def waiting(conn, thread, stream, present):
    """One filed direct message of the Chat that has no reply yet."""
    import thread_tags as tags
    subject = ("direct_message", stream, "waiting-input")
    with conn:
        if not present:
            conn.execute("DELETE FROM v2_thread_filing_state WHERE source='reply' AND subject_id='waiting-input'")
            return
        entry = tags.Entry(subject, "direct_message", tags.timestamp(), "operator", "Still open", {})
        tags.ensure_entry(conn, entry)
        tags.add_tags(conn, entry, [("thread", thread)], origin="default")
        conn.execute("""INSERT INTO v2_thread_filing_state(source,subject_stream,subject_id,happened_at,reply_state)
            VALUES ('reply',?,'waiting-input',?,'waiting')""", (stream, tags.timestamp()))


def test_desk_chat_registration_refuses_mismatch_and_rolls_back_lane(tmp_path):
    from sessions import VerbError
    from test_thread_leads import seat, binding
    from test_thread_record import rpc, enable

    async def body(h):
        await configure(h)
        await enable(h)
        await h.store.submit(lanes)
        desk, agent = auth(h), await seat(h)
        tid = (await command(h, "open", caller=desk, title="Not registered"))["thread_id"]
        await command(h, "lead.set", tid, stream=agent["stream_id"])
        request = dict(thread_id=tid, home_lane=LANE, expected_filing=0)
        for invalid in (None, True, {}, binding(agent) | {"generation": "stale"},
                        binding(agent) | {"stream_id": ROOT}):
            with pytest.raises(VerbError, match="thread_chat_unavailable"):
                await rpc(h, "thread.file", desk, register_chat=invalid, **request)
        with pytest.raises(VerbError, match="thread_filing_invalid"):
            await rpc(h, "thread.file", desk, register_chat=binding(agent),
                      **(request | {"home_lane": "wl-missing"}))
        with pytest.raises(VerbError, match="thread_evolution_disabled"):
            await rpc(h, "thread.file", OPERATOR, register_chat=binding(agent), **request)
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await rpc(h, "thread.file", agent, register_chat=binding(agent), **request)

        def hide(conn):
            with conn:
                conn.execute("UPDATE sessions SET visibility='hidden' WHERE host=? AND session_name=?",
                             agent["stream_id"].split(":"))

        await h.store.submit(hide)
        with pytest.raises(VerbError, match="thread_chat_unavailable"):
            await rpc(h, "thread.file", desk, register_chat=binding(agent), **request)
        shown = await command(h, "show", tid, include_context=True)
        assert "chat" not in shown and shown["filing"]["sequence"] == 0
        assert not await h.store.submit(lambda conn: conn.execute("SELECT 1 FROM v2_thread_chats").fetchone())

    run(tmp_path, body)


def test_recent_counts_only_visible_messages_in_the_registered_chat(tmp_path):
    from datetime import timedelta
    from types import SimpleNamespace

    from main import assemble_sessions
    import thread_tags as tags
    from test_thread_leads import seat, binding, close
    from test_thread_record import rpc, enable

    async def body(h):
        await configure(h)
        await enable(h)
        await h.store.submit(lanes)
        desk, agent = auth(h), await seat(h)
        sid = agent["stream_id"]
        tid = (await command(h, "open", caller=desk, title="Existing Chat"))["thread_id"]
        await command(h, "lead.set", tid, stream=sid)
        sessions = assemble_sessions(h.store, local_host="fixture-root")
        await sessions.refresh()
        h.ledger.server = SimpleNamespace(sessions=sessions)

        async def recent(caller=OPERATOR, **extra):
            result = await command(h, "list", caller=caller, include_context=True, overview=True, **extra)
            return next(row for row in result["threads"] if row["thread_id"] == tid)

        before = await recent()
        later = tags.instant(before["last_visible_at"]) + timedelta(hours=1)
        event = dict(stream_id=sid, timestamp=later.isoformat(), kind="ASSIST_TEXT", text="Visible reply")
        sessions.apply_genuine_activity_event(sid, event, expected_generation=agent["session_generation"])
        assert await recent() == before  # A lead alone is not a Chat.
        await sessions.refresh()
        await rpc(h, "thread.file", desk, thread_id=tid, home_lane=LANE, expected_filing=0,
                  register_chat=binding(agent))
        ledger = await recent(desk)
        older = dict(event, timestamp=before["last_visible_at"])
        sessions.apply_genuine_activity_event(sid, older, expected_generation=agent["session_generation"])
        assert await recent() == ledger  # A later filing keeps priority.
        await h.store.append_session_event(sid, event, identity="reply", limit=500)
        sessions.apply_genuine_activity_event(sid, event, expected_generation=agent["session_generation"])
        expected = dict(ledger, last_visible_at=tags.timestamp(later))
        assert await recent(view="open_attention") == expected
        for kind, raw in [("TOOL_USE", {}), ("ASSIST_TEXT", {"is_sidechain": True})]:
            sessions.apply_genuine_activity_event(sid, dict(event, kind=kind, raw=raw,
                timestamp=tags.timestamp(later + timedelta(minutes=1))))
        assert await recent() == expected
        await sessions.refresh()
        assert await recent() == expected
        await h.store.update_session(*sid.split(":"), visibility="hidden")
        assert await recent() == ledger
        await h.store.update_session(*sid.split(":"), visibility="default")
        assert await recent() == expected
        await close(h, agent)
        assert ledger.pop("qualified_lead") == binding(agent)  # A closed seat no longer leads.
        assert await recent() == ledger  # The cached inventory still has the old generation.
        await seat(h)
        assert await recent() == ledger

    run(tmp_path, body)
