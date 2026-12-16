"""Episode invariants, source scoping and current-generation authorization."""

import sqlite3
from types import SimpleNamespace

import pytest

from test_assistant_owed import ROOT, auth
from test_thread_publish_tags import run
from test_thread_brief import GOAL, LANE, MEMBER, OPERATOR, seed_brief
from test_thread_filing import add_event, insert_receipt

OTHER = "fixture-root:other"
ADVISOR = "fixture-root:advisor"


def test_upgrade_adds_nullable_reason_and_keeps_existing_tags():
    from assistant_lane_rulings import RULING_AUDIT_DDL
    from store_routing import ASSISTANT_COMPOSITE_ROUTES_DDL
    import thread_tags

    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        # The daemon's store creates both source tables before the ledger initializes.
        conn.execute(ASSISTANT_COMPOSITE_ROUTES_DDL)
        conn.execute(RULING_AUDIT_DDL)
        conn.execute("""
            CREATE TABLE v2_thread_tags (
                id INTEGER PRIMARY KEY, subject_kind TEXT NOT NULL, subject_stream TEXT NOT NULL,
                subject_id TEXT NOT NULL, target_kind TEXT NOT NULL, target_id TEXT NOT NULL,
                origin TEXT NOT NULL, set_by TEXT NOT NULL, set_generation TEXT, set_at TEXT NOT NULL,
                retired_by TEXT, retired_generation TEXT, retired_at TEXT
            )
        """)
        conn.execute("""
            INSERT INTO v2_thread_tags
                (id,subject_kind,subject_stream,subject_id,target_kind,target_id,origin,set_by,set_at)
                VALUES (17,'direct_message','fixture-root:other','input','none','','default','daemon',
                        '2026-01-02T00:00:00Z')
        """)
        previous = dict(conn.execute("SELECT * FROM v2_thread_tags").fetchone())
        for _ in range(2):
            thread_tags.initialize(conn)
            assert thread_tags.episodes(conn, ("direct_message", OTHER, "input")) == [
                previous | {"none_reason": None}
            ]


def test_direct_seat_corrects_new_tags_and_flags_only_its_own_subjects(tmp_path):
    async def body(h):
        other = await h.store.open_session("fixture-root", "other", provider="codex", pane_pid="4243")
        caller = {"token_verified": True, "stream_id": OTHER, "session_generation": other["session_generation"]}

        def seed(conn):
            with conn:
                insert_receipt(conn, 1, request="owned")
                insert_receipt(conn, 2, request="foreign")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id=? WHERE rowid=1", (OTHER,))
                return add_event(conn, "ASSIST_TEXT", "2026-01-02T00:00:01Z", stream=OTHER,
                                 transport="codex-rollout", phase="final_answer")

        event_id = await h.store.submit(seed)
        ledger = h.ledger
        await ledger.request("setting.set", {"name": "thread.tags.kinds",
                             "value": "goal,lane,management,idea,issue,custom"}, OPERATOR)
        args = {"subject": "direct_message:owned"}
        for tag in ("management", "idea", "issue"):
            added = (await ledger.request("tag.add", args | {"tag": tag}, caller))["episode"]
            assert (added["target_kind"], added["target_id"], added["set_by"]) == (tag, "", OTHER)
        reply = {"subject": f"direct_reply:{event_id}"}
        assert (await ledger.request("tag.add", reply | {"tag": "issue"}, caller))["episode"]["target_id"] == ""
        assert (await ledger.request("tag.remove", args | {"tag": "idea"}, caller))["episode"]["retired_by"] == OTHER

        flag = args | {"tag": "none", "none_reason": "Where do incoming requests go?"}
        first = (await ledger.request("tag.add", flag, caller))["episode"]
        assert first["none_reason"] == flag["none_reason"]
        assert (await ledger.request("tag.add", flag, caller))["episode"] == first
        assert (await ledger.request("tag.add", args | {"tag": "none"}, caller))["episode"] == first
        second = (await ledger.request("tag.add", flag | {"none_reason": "An intake lane is missing"}, caller))["episode"]
        assert second["id"] != first["id"] and second["none_reason"] == "An intake lane is missing"
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await ledger.request("tag.add", flag | {"subject": "direct_message:foreign", "stream": ROOT}, caller)
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await ledger.request("tag.add", flag | {"tag": "issue"}, caller)
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await ledger.request("tag.remove", args | {"tag": "idea", "none_reason": "Ignored?"}, caller)
        await ledger.request("tag.add", args | {"tag": "lane:wl-example"}, caller)
        last = (await ledger.request("tag.remove", args | {"tag": "lane:wl-example"}, caller))["episode"]
        assert last["target_kind"] == "none" and last["none_reason"] is None
        history = (await ledger.request("tags", args, caller))["episodes"]
        retired_flags = [row for row in history if row["none_reason"]]
        assert [row["id"] for row in retired_flags] == [first["id"], second["id"]]
        assert all(row["retired_by"] == OTHER for row in retired_flags)
        assert not await h.store.submit(lambda conn: conn.execute(
            "SELECT 1 FROM v2_thread_tags WHERE subject_id='foreign'").fetchone())

    run(tmp_path, body)


def test_last_tag_removal_requires_reason_under_required(tmp_path):
    """Removing the last live tag collapses the subject to none, so under
    required tagging it carries a none decision and needs a nonblank reason
    (Validation case 8). The refusal is atomic; a reason on a non-collapsing
    removal has nowhere to land and is rejected."""
    async def body(h):
        await h.route("owned")
        caller = auth(h)
        ledger = h.ledger
        await ledger.request("setting.set", {"name": "thread.tags.kinds", "value": "goal,lane,issue"}, OPERATOR)
        await ledger.request("setting.set", {"name": "thread.tags.required", "value": "on"}, OPERATOR)
        args = {"subject": "operator_message:owned"}
        await ledger.request("tag.add", args | {"tag": "goal:" + GOAL}, caller)
        await ledger.request("tag.add", args | {"tag": "issue"}, caller)

        # A non-collapsing removal (two live tags) rejects a stray reason.
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await ledger.request("tag.remove", args | {"tag": "issue", "none_reason": "nope"}, caller)
        await ledger.request("tag.remove", args | {"tag": "issue"}, caller)

        # Removing the last tag with no reason is refused atomically.
        with pytest.raises(ValueError, match="thread_tag_none_reason_required"):
            await ledger.request("tag.remove", args | {"tag": "goal:" + GOAL}, caller)
        live = (await ledger.request("tags", args, caller))["episodes"]
        assert [(r["target_kind"], r["target_id"]) for r in live if r["retired_at"] is None] == [("goal", GOAL)]

        # With a reason it collapses to none carrying that reason.
        collapsed = (await ledger.request(
            "tag.remove", args | {"tag": "goal:" + GOAL, "none_reason": "No home lane yet"}, caller))["episode"]
        assert collapsed["target_kind"] == "none" and collapsed["none_reason"] == "No home lane yet"

    run(tmp_path, body)


def test_missing_place_audit_counts_active_flags_at_flag_time(tmp_path, monkeypatch):
    import thread_tags

    async def body(h):
        def seed(conn):
            with conn:
                for n in range(1, 57):
                    insert_receipt(conn, n)

        await h.store.submit(seed)
        ledger = h.ledger
        boundary = "2026-08-01T13:00:00.000000Z"
        later = "2026-08-01T14:00:00.000000Z"
        source_timestamp = thread_tags.timestamp
        for n in range(1, 57):
            flagged_at = {1: "2026-08-01T12:00:00.000000Z", 56: later}.get(n, boundary)
            def timestamp(value=None):
                return flagged_at if value is None else source_timestamp(value)
            monkeypatch.setattr(thread_tags, "timestamp", timestamp)
            args = {"tag": "none", "subject": f"direct_message:request-{n}"}
            if n != 2:
                args["none_reason"] = f"Missing place {n}"
            await ledger.request("tag.add", args, OPERATOR)

        await ledger.request("tag.add", {"subject": "direct_message:request-3", "tag": "lane:wl-example"},
                             OPERATOR)
        audit = await ledger.request("audit", {"since": boundary}, OPERATOR)
        flags = audit["categories"]["missing_place"]
        assert flags["total"] == 53 and flags["by_kind"] == {"direct_message": 53}
        assert len(flags["examples"]) == 50
        assert flags["examples"][0]["set_at"] == later
        assert flags["examples"][0]["subject_id"] == "request-56"
        assert all(row["set_at"] == boundary for row in flags["examples"][1:])
        assert all(row["none_reason"].startswith("Missing place") for row in flags["examples"])
        assert {r["subject_id"] for r in flags["examples"]}.isdisjoint(
            {"request-1", "request-2", "request-3"})
        assert "missing_place 53 (direct_message 53)" in audit["text"]
        assert f"{later} — {flags['examples'][0]['none_reason']}" in audit["text"]
        assert audit["categories"]["none"]["total"] == 0
        unbounded = (await ledger.request("audit", {}, OPERATOR))["categories"]
        assert unbounded["none"]["total"] == 55 and unbounded["missing_place"]["total"] == 54

    run(tmp_path, body)


def test_action_table_preserves_setter_and_retirement(tmp_path):
    async def body(h):
        import thread_tags as tags
        await h.route("input")
        ledger = h.ledger
        async def change(action, value, caller=None):
            subject = {"subject": "operator_message:input"}
            result = await ledger.request("tag." + action, subject | {"tag": value}, caller or auth(h))
            history = (await ledger.request("tags", subject, OPERATOR))["episodes"]
            live = {(row["target_kind"], row["target_id"]) for row in history if row["retired_at"] is None}
            assert not history or live and (tags.NONE not in live or live == {tags.NONE})
            return result["episode"]
        first_none = await change("add", "none")
        assert await change("add", "none") == first_none
        first = await change("add", "goal:" + GOAL)
        assert await change("add", "goal:" + GOAL) == first
        await change("add", "goal:epic_second")
        assert await change("remove", "lane:" + LANE) is None
        retired = await change("remove", "goal:" + GOAL, OPERATOR)
        assert retired["retired_by"] == OPERATOR["operator_principal"] and retired["retired_generation"] is None
        second = await change("add", "goal:" + GOAL)
        assert second["id"] != first["id"]
        await change("add", "none")
        await change("add", "lane:" + LANE)
        last_none = await change("remove", "lane:" + LANE)
        assert last_none["target_kind"] == "none"
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await change("remove", "none")
        result = await ledger.request("tags", {"subject": "operator_message:input"}, OPERATOR)
        episodes = result["episodes"]
        assert [row["id"] for row in episodes if row["retired_at"] is None] == [last_none["id"]]
        assert episodes[0]["set_by"] == episodes[0]["retired_by"] == ROOT
        for index, row in enumerate(episodes[:-1]):
            retirer = OPERATOR["operator_principal"] if index == 1 else ROOT
            assert (row["set_generation"], row["retired_by"], row["retired_generation"]) == (
                h.generation, retirer, None if index == 1 else h.generation)
            assert tags.instant(row["set_at"]) <= tags.instant(row["retired_at"])
        assert [(row["target_kind"], row["target_id"]) for row in episodes] == [
            tags.NONE, ("goal", GOAL), ("goal", "epic_second"), ("goal", GOAL),
            tags.NONE, ("lane", LANE), tags.NONE]
        await ledger.request("setting.set", {"name": tags.KINDS, "value": "goal,lane,project"}, OPERATOR)
        assert (await change("add", "project:project.related:123"))["target_kind"] == "project"
    run(tmp_path, body)


def test_ambiguous_direct_receipt_and_own_stream_authority(tmp_path):
    async def body(h):
        other = await h.store.open_session("fixture-root", "other", provider="codex", pane_pid="4243")
        advisor = await h.store.open_session("fixture-root", "advisor", provider="codex", pane_pid="4244")
        other_auth = {"token_verified": True, "stream_id": OTHER, "session_generation": other["session_generation"]}
        advisor_auth = {"token_verified": True, "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}
        server = SimpleNamespace(lane_rulings=SimpleNamespace(binding_conn=lambda _conn: {
            "state": "ready", "stream_id": ADVISOR, "generation": advisor_auth["session_generation"]}))
        ledger = h.ledger
        ledger.server = server
        def seed(conn):
            with conn:
                insert_receipt(conn, 1, request="shared")
                insert_receipt(conn, 2, request="shared")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id=? WHERE rowid=2", (OTHER,))
        await h.store.submit(seed)
        base = {"subject": "direct_message:shared"}
        for caller in (OPERATOR, auth(h), advisor_auth):
            with pytest.raises(ValueError, match="thread_subject_ambiguous"):
                await ledger.request("tags", base, caller)
        with pytest.raises(ValueError, match="thread_subject_ambiguous"):
            await ledger.request("tag.add", base | {"tag": "none"}, OPERATOR)
        assert (await ledger.request("tag.add", base | {"tag": "none"}, other_auth))["episode"]["subject_stream"] == OTHER
        assert (await ledger.request("tags", base, other_auth))["subject"][1] == OTHER
        await ledger.request("tag.add", base | {"stream": ROOT, "tag": "goal:" + GOAL}, OPERATOR)
        primary = (await ledger.request("tags", base | {"stream": ROOT}, OPERATOR))["episodes"]
        second = (await ledger.request("tags", base | {"stream": OTHER}, OPERATOR))["episodes"]
        assert primary[0]["target_kind"] == "goal" and primary[0]["target_id"] == GOAL
        assert second[0]["target_kind"] == "none" and second[0]["subject_stream"] == OTHER
        for action, args in (("tags", base | {"stream": ROOT}), ("timeline", {"stream": ROOT}),
                             ("audit", {}), ("setting.get", {"name": "thread.filing.enabled"})):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request(action, args, other_auth)
        derived = other_auth | {"operator_authenticated": True, "operator_principal": "agent:fixture"}
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await ledger.request("rebuild", {}, derived)
        for caller in (auth(h) | {"session_generation": "stale"},
                       advisor_auth | {"session_generation": "stale"},
                       other_auth | {"scoped_principal": True},
                       other_auth | {"dot_principal": True}):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request("timeline", {"stream": OTHER}, caller)
        assert (await ledger.request("timeline", {"stream": OTHER}, advisor_auth))["entries"]
        assert "none" in (await ledger.request("audit", {}, advisor_auth))["categories"]
        for action, args in (("setting.set", {"name": "thread.filing.enabled", "value": "on"}),
                             ("rebuild", {}), ("tag.remove", base | {"stream": OTHER, "tag": "goal:" + GOAL})):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await ledger.request(action, args, advisor_auth)
    run(tmp_path, body)


def test_spec_and_seat_resolvers(tmp_path):
    async def body(h):
        import thread_tags as tags
        await h.store.submit(seed_brief)
        def check(conn):
            with conn:
                conn.execute("UPDATE sessions SET assigned_spec_id=? WHERE host=? AND session_name=?",
                             (MEMBER, *ROOT.split(":")))
                assert tags.seat_targets(conn, ROOT, front_desk=None) == [("goal", GOAL), ("lane", LANE)]
                assert tags.seat_targets(conn, ROOT, front_desk=ROOT) == [tags.NONE]
                assert tags.spec_targets(conn, "spec_example__unknown") == [tags.NONE]
                conn.execute("""UPDATE v2_work_index_state SET state_json=json_set(state_json,?,NULL)""",
                             (f"$.goal_observations.{GOAL}.facts.lane_id",))
                assert tags.spec_targets(conn, MEMBER) == [("goal", GOAL)]
                conn.execute("UPDATE v2_work_item_observations SET record_json=json_remove(record_json,'$.last_good._epic') WHERE spec_id=?",
                             (MEMBER,))
                conn.execute("UPDATE v2_assistant_composite_lanes SET members_json=? WHERE lane_id=?",
                             ('["' + MEMBER + '"]', LANE))
                assert tags.spec_targets(conn, MEMBER) == [("lane", LANE)]
        await h.store.submit(check)
    run(tmp_path, body)


def test_every_ledger_command_follows_the_authority_table(tmp_path):
    async def body(h):
        other = await h.store.open_session(*OTHER.split(":"), provider="codex", pane_pid="4243")
        advisor = await h.store.open_session(*ADVISOR.split(":"), provider="codex", pane_pid="4244")
        other_auth = {"token_verified": True, "stream_id": OTHER, "session_generation": other["session_generation"]}
        advisor_auth = {"token_verified": True, "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}
        def seed(conn):
            seed_brief(conn)
            with conn:
                insert_receipt(conn, 1, request="own")
                conn.execute("UPDATE v2_send_receipts SET to_stream_id=?", (OTHER,))
        await h.store.submit(seed)
        server = SimpleNamespace(lane_rulings=SimpleNamespace(binding_conn=lambda _: {
            "state": "ready", "stream_id": ADVISOR, "generation": advisor_auth["session_generation"]}))
        ledger = h.ledger
        ledger.server = server
        subject = {"subject": "direct_message:own", "stream": OTHER}
        tag = subject | {"tag": "goal:" + GOAL}
        call_matrix = {
            "tag.add": (tag, True, False),
            "tag.remove": (tag, True, False),
            "tags": (subject, True, True),
            "timeline": ({"stream": OTHER}, True, True),
            "audit": ({}, False, True),
            "brief": ({"goal": GOAL}, False, True),
            "setting.get": ({"name": "thread.filing.enabled"}, False, True),
            "setting.set": ({"name": "thread.filing.enabled", "value": "off"}, False, False),
            "rebuild": ({}, False, False),
        }
        for command, (args, seat_allowed, advisor_allowed) in call_matrix.items():
            authorities = (
                (OPERATOR, True), (auth(h), True), (advisor_auth, advisor_allowed), (other_auth, seat_allowed),
                (other_auth | {"operator_authenticated": True, "operator_principal": "agent:fixture"}, seat_allowed),
                (auth(h) | {"session_generation": "stale"}, False),
                (advisor_auth | {"session_generation": "stale"}, False),
                (OPERATOR | {"scoped_principal": True}, False),
                (other_auth | {"dot_principal": True}, False),
            )
            for caller, allowed in authorities:
                if allowed:
                    assert "text" in await ledger.request(command, args, caller)
                else:
                    with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                        await ledger.request(command, args, caller)
    run(tmp_path, body)
