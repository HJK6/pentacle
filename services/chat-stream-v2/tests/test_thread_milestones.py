"""Page-local milestone facts use the existing ledger and specialist stores."""
from contextlib import closing
from copy import deepcopy
import hashlib
from pathlib import Path
import json

import pytest

from _shared.notifications_store import NotificationStore
from _shared.work_goals import goal_id
import thread_tags as tags
from test_advisor_rule_forward import operator, seat
from test_assistant_composite_addressing import _run, SEAT_A, SENDER
from test_thread_direct import prepare
from test_thread_brief import GOAL, LANE, SIBLING
from test_thread_evolution import decide
from test_thread_registry import command, opened, OPERATOR
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
STAMP = "2026-12-01T00:00:00.000000Z"
REVISION = "a" * 64
DIRECT = {"actor_class": "direct_operator", "actor_verified": True, "actor_stream_id": None}


def design_card():
    return {"v": 1, "kind": "review", "design": {
        "project_id": "fixture", "design_id": "review", "revision_id": REVISION,
        "label": "Concept", "screens": [{"view_id": "overview", "title": "Overview",
            "blob": {"sha": "b" * 64, "mime": "image/png", "bytes": 4}, "w": 10, "h": 10}]}}


async def seed_design(h, db, thread, qid="q-review", *, origin=True, card=None, answer=None, producer=SENDER, options=None):
    envelope = {"question_id": qid, "dedup_key": qid, "title": "Review concept", "body": "Fixture question",
                "producer_stream_id": producer, "producer_session_generation": h.gen[SENDER],
                "response_mode": "single_choice", "options": options or [{"label": "Approve", "value": "approve"}],
                "allow_custom": True, "card": card if card is not None else design_card()}
    question = db.create_agent_question(envelope=envelope, origin_thread_id=(thread if origin is True else origin or None), now=STAMP)
    await h.ledger.request("tag.add", {"subject": "question:" + qid, "tag": "thread:" + thread}, OPERATOR)
    if answer is not None:
        db.answer_agent_question_for_notification(question["notification_id"], answer, now=STAMP)
        await h.ledger.request("tag.add", {"subject": "answer:" + qid, "tag": "thread:" + thread}, OPERATOR)
    return question


async def pages(client, thread, *, opted=True, limit=1, **extra):
    args = dict(thread=thread, full=True, limit=limit) | extra
    if opted:
        args["include_milestones"] = True
    result = []
    for _ in range(30):
        page = await client.rpc("thread_ledger.timeline", **args)
        assert page["type"] == "thread_ledger.timeline.ok", page
        result.append({k: page[k] for k in ("entries", "next_key", "text")})
        if page["next_key"] is None:
            return result
        args["after_key"] = page["next_key"]
    raise AssertionError("timeline did not end")


def annotations(pages):
    return {(row["subject_kind"], row["subject_id"]): row["milestone"]
            for page in pages for row in page["entries"] if "milestone" in row}


def strip_milestones(pages):
    plain = deepcopy(pages)
    for page in plain:
        for row in page["entries"]:
            row.pop("milestone", None)
    return plain


def test_design_question_and_answer_on_separate_pages(tmp_path, monkeypatch):
    async def body(h):
        await prepare(h)
        thread = await opened(h, "Review")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            await seed_design(h, db, thread, answer={**DIRECT, "selections": ["approve"]})
            def records(conn):
                return {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table)]
                        for table in ("v2_thread_entries", "v2_thread_tags", "v2_thread_events",
                                      "v2_thread_work_tags", "v2_assistant_composite_routes")}
            preimage = await h.store.submit(records)
            store_hash = hashlib.sha256(Path(h.ledger.questions_path).read_bytes()).hexdigest()
            opened_dbs = []
            real_open = tags.open_questions

            def observe(path):
                opened_dbs.append(path)
                return real_open(path)

            monkeypatch.setattr(tags, "open_questions", observe)
            async with clients(h, tmp_path) as devices:
                async with operator(h, devices[0][1]) as client:
                    old = await pages(client, thread, opted=False)
                    assert opened_dbs == []
                    enriched = await pages(client, thread)
                    assert strip_milestones(enriched) == old
                    assert len(opened_dbs) == 2
                    (tmp_path / "review-pages.json").write_text(json.dumps({"default": old, "opted_in": enriched},
                                                                           indent=2) + "\n")
                    assert annotations(enriched) == {
                        ("answer", "q-review"): {"kind": "design_result", "question_id": "q-review",
                                                  "revision_id": REVISION, "outcome": "approved"},
                        ("question", "q-review"): {"kind": "design_review", "question_id": "q-review",
                                                   "revision_id": REVISION}}
                    subjects = [(r["subject_kind"], r["subject_stream"], r["subject_id"])
                                for page in enriched for r in page["entries"]]
                    assert len(subjects) == len(set(subjects)) == 3
                    assert subjects.index(("answer", "", "q-review")) + 1 == subjects.index(
                        ("question", "", "q-review"))
                    assert not annotations(await pages(client, thread, full=False))
                    assert await pages(client, thread, opted=False, include_milestones=1) == old
                async with operator(h, devices[1][1]) as peer:
                    assert await pages(peer, thread) == enriched
                    first = await peer.rpc("thread_ledger.timeline", thread=thread, full=True,
                                           include_milestones=True, limit=1)
                    h.server.operator_credential_registry.revoke(devices[1][0])
                    denied = await peer.rpc("thread_ledger.timeline", thread=thread, full=True,
                                            include_milestones=True, after_key=first["next_key"])
                    if "error_code" in denied:
                        assert "unauthorized" in denied["error_code"] and "entries" not in denied
                    else:
                        # The pinned timeline may retain ordinary history after
                        # revocation. Its existing authorization belongs to
                        # the held ledger fix; enrichment must already fail closed.
                        base = await peer.rpc("thread_ledger.timeline", thread=thread, full=True,
                                              after_key=first["next_key"])
                        assert denied["entries"] == base["entries"] and denied["next_key"] == base["next_key"]
                        assert all("milestone" not in row for row in denied["entries"])
                scoped = h.server.operator_credential_registry.issue("pentacle", scope={"stream": "other:assistant"})[1]
                async with operator(h, scoped) as peer:
                    denied = await peer.rpc("thread_ledger.timeline", thread=thread, full=True, include_milestones=True)
                    assert "error_code" in denied and "entries" not in denied
                async with operator(h, devices[0][1]) as client:
                    assert await pages(client, thread) == enriched
                    previous = len(opened_dbs)
                    assert annotations(await pages(client, thread, limit=50)) == annotations(enriched)
                    assert len(opened_dbs) == previous + 1
            assert await h.store.submit(records) == preimage
            assert hashlib.sha256(Path(h.ledger.questions_path).read_bytes()).hexdigest() == store_hash
    _run(tmp_path, body, front_desk=True)


@pytest.mark.retired_evolution_path
def test_filing_occurrence_retains_its_own_goal(tmp_path, monkeypatch):
    async def body(h):
        await prepare(h)
        thread = await opened(h, "Goal links")

        def own_lane(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (h.ledger.composite_stream, LANE))
        await h.store.submit(own_lane)
        first = await command(h, "file", thread, home_lane=LANE, goal=GOAL, expected_filing=0)
        assert await command(h, "file", thread, home_lane=LANE, goal=GOAL, expected_filing=0) == first
        second = await command(h, "file", thread, home_lane=LANE, goal=SIBLING, expected_filing=first["sequence"])
        ids = [str(first["sequence"]), str(second["sequence"])]
        expected = {("thread_event", ids[0]): {"kind": "goal_linked", "goal_id": goal_id(GOAL)},
                    ("thread_event", ids[1]): {"kind": "goal_linked", "goal_id": goal_id(SIBLING)}}

        def inject(conn, sql, parameters):
            with conn:
                conn.execute(sql, parameters)
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as client:
                original = await pages(client, thread)
                assert annotations(original) == expected
                (tmp_path / "filing-pages.json").write_text(json.dumps({"filing_sequences": ids,
                    "opted_in": original, "default": await pages(client, thread, opted=False)}, indent=2) + "\n")
                # A goal tag on an opening is no proof of its creation.
                opened_id = next(row["subject_id"] for page in original for row in page["entries"]
                                 if row["detail"] == "opened")
                await h.store.submit(lambda c: inject(c, """INSERT INTO v2_thread_tags
                    (subject_kind,subject_stream,subject_id,target_kind,target_id,origin,set_by,set_at)
                    VALUES ('thread_event','',?,'goal',?,'thread.file','fixture',?)""", (opened_id, GOAL, STAMP)))
                assert annotations(await pages(client, thread)) == expected
                assert strip_milestones(original) == await pages(client, thread, opted=False)
                # A completed spec is an ordinary occurrence, even when explicitly
                # classified to the same goal and thread.
                def completion(conn):
                    with conn:
                        entry = tags.Entry(("spec_completion", "", "fixture-completion"), "spec_completion",
                                           STAMP, "fixture", "Work completed", {})
                        tags.add_tags(conn, entry, [("thread", thread), ("goal", GOAL)], origin="event")
                await h.store.submit(completion)
                with_completion = await pages(client, thread)
                assert annotations(with_completion) == expected
                assert strip_milestones(with_completion) == await pages(client, thread, opted=False)
                # The original event has the goal tag, but a later repair or
                # unrelated classification is insufficient evidence.
                await h.store.submit(lambda c: inject(c, """INSERT INTO v2_thread_tags
                    (subject_kind,subject_stream,subject_id,target_kind,target_id,origin,set_by,set_at)
                    VALUES ('thread_event','',?,'goal',?,'thread.file','fixture',?)""", (ids[0], SIBLING, STAMP)))
                assert annotations(await pages(client, thread)) == {("thread_event", ids[1]): expected[("thread_event", ids[1])]}
                await h.store.submit(lambda c: inject(c, """DELETE FROM v2_thread_tags WHERE subject_kind='thread_event'
                    AND subject_id=? AND target_kind='goal' AND target_id=?""", (ids[0], SIBLING)))
                await h.store.submit(lambda c: inject(c, """UPDATE v2_thread_tags SET origin='correction'
                    WHERE subject_kind='thread_event' AND subject_id=? AND target_kind='goal'""", (ids[0],)))
                assert annotations(await pages(client, thread)) == {("thread_event", ids[1]): expected[("thread_event", ids[1])]}
                await h.store.submit(lambda c: inject(c, """UPDATE v2_thread_tags SET origin='thread.file'
                    WHERE subject_kind='thread_event' AND subject_id=? AND target_kind='goal'""", (ids[0],)))
                assert annotations(await pages(client, thread)) == expected
                await h.store.submit(lambda c: inject(c, """UPDATE v2_thread_tags SET retired_at=?
                    WHERE subject_kind='thread_event' AND subject_id=? AND target_kind='goal'""", (STAMP, ids[0])))
                assert annotations(await pages(client, thread)) == {("thread_event", ids[1]): expected[("thread_event", ids[1])]}

                def stale(conn):
                    state = tags._state_conn(conn)
                    state["goal_observations"][SIBLING]["quality"] = "stale"
                    inject(conn, "UPDATE v2_work_index_state SET state_json=?", (json.dumps(state),))
                # Current lane membership must still agree with the occurrence.
                await h.store.submit(lambda c: inject(c, """UPDATE v2_assistant_composite_lanes
                    SET stream_id='other:assistant' WHERE lane_id=?""", (LANE,)))
                assert annotations(await pages(client, thread)) == {}
                await h.store.submit(own_lane)
                def move_goal(conn, lane):
                    with conn:
                        state = tags._state_conn(conn)
                        state["goal_observations"][SIBLING]["facts"]["lane_id"] = lane
                        conn.execute("UPDATE v2_work_index_state SET state_json=?", (json.dumps(state),))
                def second_lane(conn):
                    with conn:
                        conn.execute("""INSERT INTO v2_assistant_composite_lanes
                            (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                            VALUES ('wl-other',?,'execution','Other','active',?,?)""",
                                     (h.ledger.composite_stream, STAMP, STAMP))
                    move_goal(conn, "wl-other")
                await h.store.submit(second_lane)
                assert annotations(await pages(client, thread)) == {}
                await h.store.submit(lambda c: move_goal(c, LANE))
                assert annotations(await pages(client, thread)) == {("thread_event", ids[1]): expected[("thread_event", ids[1])]}
                await h.store.submit(stale)
                assert annotations(await pages(client, thread)) == {}
                assert strip_milestones(await pages(client, thread)) == strip_milestones(with_completion)
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize(("answer", "outcome"), [
    ({**DIRECT, "selections": ["approve"]}, "approved"),
    ({**DIRECT, "custom_text": "Please move the heading"}, "feedback"),
    ({**DIRECT, "custom_text": "approve"}, "feedback"),
    ({**DIRECT, "selections": ["approve"], "custom_text": "Change the heading"}, "answered"),
    ({**DIRECT, "selections": ["approve"], "actor_verified": False}, "answered"),
    ({"actor_class": "verified_agent_relay", "actor_verified": True, "actor_stream_id": SENDER,
      "selections": ["approve"]}, "answered"),
    ({**DIRECT, "selections": ["approve"], "choice": False}, "answered"),
])
def test_answer_provenance(tmp_path, monkeypatch, answer, outcome):
    async def body(h):
        await prepare(h)
        thread = await opened(h, "Review")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            q = await seed_design(h, db, thread, answer=answer)
            db.consume_answered_agent_question_for_notification(q["notification_id"], now=STAMP)
            async with clients(h, tmp_path) as devices:
                async with operator(h, devices[0][1]) as client:
                    got = annotations(await pages(client, thread))
                    assert got[("answer", "q-review")]["outcome"] == outcome
                    assert got[("question", "q-review")]["revision_id"] == REVISION
    _run(tmp_path, body, front_desk=True)


def test_invalid_unavailable_and_non_design_sources(tmp_path, monkeypatch):
    async def body(h):
        await prepare(h)
        thread, other = await opened(h, "Review"), await opened(h, "Other")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            await seed_design(h, db, thread, "legacy", origin=False, answer={**DIRECT, "selections": ["approve"]})
            card = design_card()
            card["design"]["revision_id"] = "bad-revision"
            await seed_design(h, db, thread, "invalid", card=card)
            await seed_design(h, db, thread, "ordinary", card={"v": 1, "kind": "approval"})
            await seed_design(h, db, thread, "report", card={"v": 1, "kind": "review", "subkind": "report",
                "report": {"stream_id": SENDER, "asset_id": "fixture", "revision": 1, "title": "Report"}},
                options=[{"label": key, "value": key} for key in ("accept", "reject", "feedback")])
            await seed_design(h, db, thread, "other-owner", origin=other)
            await seed_design(h, db, thread, "dismissed", answer={**DIRECT, "selections": ["approve"]})
            with db._conn:
                db._conn.execute("UPDATE agent_questions SET state='dismissed' WHERE question_id='dismissed'")
            await seed_design(h, db, thread, "missing")
            def missing(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_entries SET source_missing=1 WHERE subject_id='missing'")
            await h.store.submit(missing)
            await seed_design(h, db, thread, "wrong-pointer")
            def corrupt_pointer(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_entries SET pointer_json=? WHERE subject_id='wrong-pointer'",
                                 (json.dumps({"question_id": "valid"}),))
            await h.store.submit(corrupt_pointer)
            await seed_design(h, db, thread, "bad-envelope")
            with db._conn:
                db._conn.execute("UPDATE agent_questions SET envelope='not-json' WHERE question_id='bad-envelope'")
            await seed_design(h, db, thread, "valid")
            await seed_design(h, db, thread, "ambiguous")
            await h.ledger.request("tag.add", {"subject": "question:ambiguous", "tag": "thread:" + other}, OPERATOR)
            async with clients(h, tmp_path) as devices:
                async with operator(h, devices[0][1]) as client:
                    page = await pages(client, thread, limit=50)
                    assert annotations(page) == {
                        ("question", key): {"kind": "design_review", "question_id": key, "revision_id": REVISION}
                        for key in ("dismissed", "valid")}
                    assert strip_milestones(page) == await pages(client, thread, opted=False, limit=50)
                    h.ledger.questions_path = str(tmp_path / "absent.db")
                    assert await pages(client, thread, limit=50) == strip_milestones(page)
                    assert not (tmp_path / "absent.db").exists()
    _run(tmp_path, body, front_desk=True)


def test_current_owner_follows_merge_and_undo(tmp_path, monkeypatch):
    async def body(h):
        await prepare(h)
        first, second = await opened(h, "Source"), await opened(h, "Target")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            q = await seed_design(h, db, first, answer={**DIRECT, "selections": ["approve"]})
            db.consume_answered_agent_question_for_notification(q["notification_id"], now=STAMP)
            async def merge(action):
                target = await command(h, "show", second)
                return await decide(h, action, first, action, survivor_id=second,
                                    expected_survivor_revision=target["revision"])
            async with clients(h, tmp_path) as devices:
                async with operator(h, devices[0][1]) as client:
                    original = annotations(await pages(client, first))
                    assert len(original) == 2 and not annotations(await pages(client, second))
                    await merge("merge")
                    assert annotations(await pages(client, second)) == original
                    assert annotations(await pages(client, first)) == original
                    await merge("merge.undo")
                    assert annotations(await pages(client, first)) == original
                    assert not annotations(await pages(client, second))
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("boundary", [0, -1, 1])
def test_no_budget_preserves_base(tmp_path, monkeypatch, boundary):
    async def body(h):
        await prepare(h)
        expected = {"kind": "design_review", "question_id": "q-review", "revision_id": REVISION}
        cost = len(json.dumps({"milestone": expected}).encode())
        budget = 0 if boundary == 0 else cost if boundary == 1 else cost - 1
        thread = await opened(h, "Review")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            await seed_design(h, db, thread)
            async with clients(h, tmp_path) as devices:
                async with operator(h, devices[0][1]) as client:
                    import server
                    fields = dict(thread=thread, full=True, kind="question", limit=1, request_id="budget-proof")
                    base = await client.rpc("thread_ledger.timeline", **fields)
                    assert len(base["entries"]) == 1
                    with monkeypatch.context() as patch:
                        patch.setattr(server, "WS_MAX_SIZE", len(json.dumps(base).encode()) + budget)
                        enriched = await client.rpc("thread_ledger.timeline", **fields, include_milestones=True)
                    assert strip_milestones([enriched]) == [base]
                    assert annotations([enriched]) == ({("question", "q-review"): expected} if boundary == 1 else {})
    _run(tmp_path, body, front_desk=True)


@pytest.mark.retired_evolution_path
def test_private_sources_ordinary_target_and_home_ownership(tmp_path, monkeypatch):
    async def body(h):
        await prepare(h)
        ordinary, private, home = [await opened(h, title) for title in ("Ordinary", "Private", "Home")]
        def own_lane(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (h.ledger.composite_stream, LANE))
        await h.store.submit(own_lane)
        filed = await command(h, "file", private, home_lane=LANE, goal=GOAL, expected_filing=0)
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            await seed_design(h, db, ordinary, "private-producer")
            await seed_design(h, db, private, "private-target", producer="fixture:other")
            await seed_design(h, db, ordinary, "home-origin", origin=home, producer="fixture:other")
            await seed_design(h, db, ordinary, "valid", producer="fixture:other")
            async with clients(h, tmp_path) as devices:
                def privacy(conn):
                    with conn:
                        conn.execute("""INSERT INTO v2_thread_direct_starts
                            (thread_id,request_id,operator,intent_digest,launch_json) VALUES (?,?,?,?,?)""",
                                     (private, "fixture-private", "operator:" + devices[0][0], "digest", "{}"))
                        turn = conn.execute("""INSERT INTO v2_thread_direct_turns
                            (thread_id,request_id,input_digest) VALUES (?,?,?)""",
                                            (private, "private-turn", "digest")).lastrowid
                        conn.execute("""INSERT INTO v2_thread_direct_attempts
                            (turn_id,stream_id,send_key) VALUES (?,?,?)""", (turn, SENDER, "send-private"))
                        conn.execute("""INSERT INTO v2_assistant_home_threads
                            (stream_id,thread_id,canonical) VALUES (?,?,1)""", (h.ledger.composite_stream, home))
                await h.store.submit(privacy)
                for credential in devices:
                    async with operator(h, credential[1]) as client:
                        page = await pages(client, ordinary, limit=50)
                        assert annotations(page) == {("question", "valid"): {
                            "kind": "design_review", "question_id": "valid", "revision_id": REVISION}}
                        assert strip_milestones(page) == await pages(client, ordinary, opted=False, limit=50)
                        if credential == devices[1]:
                            assert all(row["subject_id"] != "private-producer" for row in page[0]["entries"])
                        else:
                            assert any(row["subject_id"] == "private-producer" for row in page[0]["entries"])
                        private_page = await pages(client, private, limit=50)
                        assert any(row["subject_id"] == str(filed["sequence"])
                                   for row in private_page[0]["entries"])
                        assert not annotations(private_page)
                        denied = await client.rpc("thread_ledger.timeline", thread=home, full=True, include_milestones=True)
                        assert denied.get("error_code") and "entries" not in denied
    _run(tmp_path, body, front_desk=True)


def test_revoked_during_optional_read_and_unregistered_reader(tmp_path, monkeypatch):
    async def body(h):
        await prepare(h)
        thread = await opened(h, "Review")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            await seed_design(h, db, thread)
            await command(h, "lead.set", thread, stream=SENDER)
            args = dict(thread=thread, full=True, include_milestones=True)
            legacy = await h.ledger.request("timeline", args, OPERATOR)
            assert not any("milestone" in row for row in legacy["entries"])
            async with clients(h, tmp_path) as devices:
                for stream in (SEAT_A, SENDER):
                    async with seat(h, stream) as rpc:
                        ordinary = await rpc("thread_ledger.timeline", **args)
                        assert ordinary["type"] == "thread_ledger.timeline.ok", ordinary
                        assert all("milestone" not in row for row in ordinary["entries"])
                async with operator(h, devices[0][1]) as client:
                    initial = await client.rpc("thread_ledger.timeline", **args)
                    assert any("milestone" in row for row in initial["entries"])
                    native_open = tags.open_questions
                    def revoke(path):
                        h.server.operator_credential_registry.revoke(devices[0][0])
                        return native_open(path)
                    monkeypatch.setattr(tags, "open_questions", revoke)
                    denied = await client.rpc("thread_ledger.timeline", **args)
                    assert denied["entries"] == legacy["entries"]
                    assert denied["next_key"] == legacy["next_key"]
    _run(tmp_path, body, front_desk=True)


def test_undo_reassigned_review_cannot_annotate_old_occurrence(tmp_path, monkeypatch):
    async def body(h):
        await prepare(h)
        source, target = await opened(h, "Source"), await opened(h, "Target")
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            await seed_design(h, db, source)
            async with clients(h, tmp_path) as devices:
                async with operator(h, devices[0][1]) as client:
                    assert len(annotations(await pages(client, source))) == 1
                    shown = await command(h, "show", target)
                    await decide(h, "merge", source, "merge", survivor_id=target,
                                 expected_survivor_revision=shown["revision"])
                    assert len(annotations(await pages(client, target))) == 1
                    preview = await command(h, "merge.undo.preview", source, survivor_id=target)
                    choices = [dict(item, thread_id=target) for item in preview["work_tags"]]
                    assert choices == [{"work_id": "question:q-review", "origin_thread_id": source, "thread_id": target}]
                    await command(h, "merge.undo", source, survivor_id=target, work_tags=choices, request_id="undo",
                                  reason="Keep review in receiving thread", expected_revision=preview["expected_revision"],
                                  expected_survivor_revision=preview["expected_survivor_revision"])
                    # Existing ledger membership remains occurrence-based.
                    # The question's live asset ownership has moved elsewhere.
                    old = await pages(client, source)
                    assert any(row["subject_id"] == "q-review" for page in old for row in page["entries"])
                    assert not annotations(old)
                    assert not annotations(await pages(client, target))
    _run(tmp_path, body, front_desk=True)


@pytest.mark.retired_evolution_path
def test_noncanonical_lane_cannot_prove_goal_link(tmp_path):
    from store_work_lanes import work_lane_rows_conn

    async def body(h):
        await prepare(h)
        thread = await opened(h, "Visible lane")
        def state(conn, value):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=?,work_state=? WHERE lane_id=?",
                             (h.ledger.composite_stream, value, LANE))
        await h.store.submit(lambda c: state(c, "active"))
        filing = await command(h, "file", thread, home_lane=LANE, goal=GOAL, expected_filing=0)
        expected = {("thread_event", str(filing["sequence"])): {"kind": "goal_linked", "goal_id": goal_id(GOAL)}}
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[0][1]) as client:
                assert annotations(await pages(client, thread)) == expected
                await h.store.submit(lambda c: state(c, "legacy_hold"))
                visible = await h.store.read_feature(
                    lambda c: [row["lane_id"] for row in work_lane_rows_conn(c, include_done=True)])
                assert LANE not in visible
                assert annotations(await pages(client, thread)) == {}
                await h.store.submit(lambda c: state(c, "done"))
                assert annotations(await pages(client, thread)) == expected
    _run(tmp_path, body, front_desk=True)
