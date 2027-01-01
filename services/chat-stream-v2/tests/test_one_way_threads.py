"""With the hand-over on, a thread starts with its lead, and only the lead speaks in it."""
import json

import pytest

import thread_review
import thread_tags
from sessions import VerbError
from test_home_handover import pump
from test_home_idea_chat import planner
from test_home_result import deliver, first, linked
from test_thread_home_route import (ALIAS, COMPOSITE_CHAT, SEAT_A, SEAT_B, classify, journey_of, lead_post, opened, pending, query,
                                    replace_desk, rpc, say, seat, switch)
from test_thread_direct import native_event
from test_thread_leads import seat as open_seat
from test_work_lanes import seed_pending_goal
from thread_filing import ThreadLedgerFiling

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
AGENT = "codex/gpt-6.3-astra/high"
LANE, OTHER = "wl-one-way", "wl-other"


def lanes(*names, state="active"):
    def write(conn):
        with conn:
            conn.executemany("""INSERT INTO v2_assistant_composite_lanes
                (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                VALUES (?,?,'execution',?,?,'2026-01-01','2026-01-01')""", [(n, COMPOSITE_CHAT, n, state) for n in names])
    return write


def report(conn, key, source):
    fields = {c["name"]: "x" if "TEXT" in c["type"].upper() else 1 for c in conn.execute("PRAGMA table_info(v2_reports)")
              if c["notnull"] and c["dflt_value"] is None and not c["pk"]}
    fields.update(report_id=key, from_stream_id=source, to_stream_id=SEAT_A)
    conn.execute(f"INSERT INTO v2_reports({','.join(fields)}) VALUES ({','.join('?' * len(fields))})", list(fields.values()))


async def note(h, thread, ref, kind="relay", request=None, **fields):
    async with seat(h, h.desk["stream_id"]) as desk:
        return await desk("assistant.publish", request_id=request or f"note-{kind}-{ref}-{thread}",
                          composite_stream_id=COMPOSITE_CHAT, publish_kind="prose", message=f"{kind} {ref} {thread}",
                          note_type=kind, ref=ref, tags=["thread:" + thread], **fields)


async def filed(h, thread):
    shown = await rpc(h, "thread.show", h.desk, thread_id=thread, include_context=True)
    return shown.get("lead"), shown["filing"]["home_lane"]


def test_the_desk_opens_a_thread_with_its_lead_in_one_step(tmp_path, monkeypatch):
    async def body(h, client):
        await h.store.submit(lanes(LANE, OTHER))
        await h.store.submit(lanes("wl-done", state="done"))
        before = await query(h, "SELECT count(*) AS n FROM v2_threads")
        with pytest.raises(VerbError, match="thread_open_lead_required.*places"):
            await rpc(h, "thread.open", h.desk, title="By hand")
        with pytest.raises(VerbError, match="thread_open_lead_required"):
            await rpc(h, "thread.open", h.desk, title="By hand", home_lane=LANE)
        lead = await open_seat(h, "fixture:named")
        for wrong in ({}, {"home_lane": "wl-unknown"}, {"home_lane": "wl-done"}):
            with pytest.raises(VerbError, match="thread_open_lane_required"):
                await rpc(h, "thread.open", h.desk, title="By hand", lead="fixture:named", **wrong)
        with pytest.raises(VerbError, match="thread_lead_seat_ineligible"):
            await rpc(h, "thread.open", h.desk, title="By hand", lead="fixture:missing", home_lane=LANE)
        assert await query(h, "SELECT count(*) AS n FROM v2_threads") == before
        for _ in range(2):
            made = await rpc(h, "thread.open", h.desk, title="By hand", request_id="once", lead="fixture:named",
                             home_lane=LANE)
        binding = {"stream_id": "fixture:named", "generation": lead["session_generation"]}
        assert await filed(h, made["thread_id"]) == (binding, LANE)
        # The lead has its Chat there, so it can receive messages.
        assert await query(h, "SELECT stream_id,generation FROM v2_thread_chats WHERE thread_id='" + made["thread_id"] + "'") == [binding]
        assert (await query(h, "SELECT count(*) AS n FROM v2_threads"))[0]["n"] == before[0]["n"] + 1
        # The operator's own thread needs nothing, and only the desk opens one for a lead.
        assert (await rpc(h, "thread.open", title="Mine"))["state"] == "open"
        for given in ({"lead": "fixture:named"}, {"home_lane": LANE}):
            with pytest.raises(VerbError, match="thread_open_desk_only"):
                await rpc(h, "thread.open", title="Mine", **given)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("ended", ["finish", "park"])
def test_the_desk_reopens_a_thread_only_with_an_agent(tmp_path, monkeypatch, ended):
    async def body(h, client):
        await h.store.submit(lanes(LANE, OTHER))
        await open_seat(h, "fixture:first")
        lead = await open_seat(h, "fixture:second")
        thread = (await rpc(h, "thread.open", h.desk, title="By hand", lead="fixture:first", home_lane=LANE))["thread_id"]
        await say(h, client, "asked")

        async def show():
            return await rpc(h, "thread.show", h.desk, thread_id=thread)

        async def change(action, key, **fields):
            """As the desk does it, with the operator's message that asks for it."""
            return await rpc(h, "thread." + action, h.desk, **dict(dict(
                thread_id=thread, request_id=key, reason="Asked for", ruling_message_id="asked",
                expected_revision=(await show())["revision"]), **fields))
        due = {"due_at": "2099-01-01T00:00:00Z"} if ended == "park" else {}
        await change(ended, "end", **due)
        closed = await show()
        for given in ({}, {"home_lane": OTHER}, {"home_lane": None}):
            with pytest.raises(VerbError, match="thread_reopen_lead_required.*--lead"):
                await change("reopen", "bare", **given)
        with pytest.raises(VerbError, match="thread_lead_seat_ineligible"):
            await change("reopen", "missing", lead="fixture:missing")
        # Nothing of a refused reopening stays.
        assert await show() == closed and closed["state"] != "open"
        again = dict(expected_revision=closed["revision"], lead="fixture:second")
        for _ in range(2):
            assert (await change("reopen", "again", **again))["state"] == "open"
        binding = {"stream_id": "fixture:second", "generation": lead["session_generation"]}
        assert await filed(h, thread) == (binding, LANE)
        assert binding in await query(h, f"SELECT stream_id,generation FROM v2_thread_chats WHERE thread_id='{thread}'")
        # A repeat after the next change is an answer about the past. It brings nobody back.
        await change(ended, "end again", **due)
        assert (await change("reopen", "again", **again))["state"] == closed["state"]
        assert (await change("reopen", "other lane", lead="fixture:first", home_lane=OTHER))["lead"]["stream_id"] == "fixture:first"
        assert (await filed(h, thread))[1] == OTHER
        await change(ended, "end once more", **due)
        # The word null takes the thread out of its lane, as it does for a new one.
        assert (await change("reopen", "no lane", lead="fixture:first", home_lane=None))["state"] == "open"
        assert (await filed(h, thread))[1] is None
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("known,closed", [([], []), ([], [OTHER]), ([LANE], [OTHER])])
def test_the_only_open_lane_needs_no_naming(tmp_path, monkeypatch, known, closed):
    async def body(h, client):
        await h.store.submit(lanes(*known))
        await h.store.submit(lanes(*closed, state="done"))
        await open_seat(h, "fixture:named")
        made = await rpc(h, "thread.open", h.desk, title="By hand", lead="fixture:named")
        assert (await filed(h, made["thread_id"]))[1] == (known or [None])[0]
        due = await h.store.read_feature(lambda c: thread_review.without_place(c, h.ledger, SEAT_A)[0], slow=True)
        # Without an open lane there is nothing to choose. The thread stays named until it gets one.
        assert ("no lane" in due.get(made["thread_id"], "")) == (not known)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("off", ["route", "home"])
def test_nothing_changes_without_the_hand_over(tmp_path, monkeypatch, off):
    async def body(h, client):
        made = (await rpc(h, "thread.open", h.desk, title="By hand"))["thread_id"] if off == "route" else None
        await deliver_off(h, client)
        if off == "home":
            def unprotected(conn):
                with conn:
                    conn.execute("DELETE FROM kv WHERE k=?", (thread_tags.PROTECTED_HOME,))
            await h.store.submit(unprotected)
            made = (await rpc(h, "thread.open", h.desk, title="By hand"))["thread_id"]
        assert (await filed(h, made)) == (None, None)
        if off == "route":
            assert (await note(h, h.thread, "message:one")).get("event_id")

    async def deliver_off(h, client):
        await say(h, client, "one")
    journey_of(tmp_path, monkeypatch, body, "off" if off == "route" else "on")


def test_only_the_lead_speaks_in_its_thread(tmp_path, monkeypatch):
    async def body(h, client):
        bare = await opened(h, "Nobody leads yet")
        await deliver(h, client, monkeypatch)
        for kind in ("relay", "result", "problem"):
            refused = await note(h, h.thread, "message:build", kind)
            assert refused.get("error_code") == "thread_lead_speaks", refused
        assert (await note(h, bare, "message:build", "problem")).get("event_id")
        link = {"project": "notes", "design": "panel"}
        import thread_lead_publish as publish

        def post(auth):
            def write(conn):
                with conn:
                    return publish.post(conn, COMPOSITE_CHAT, dict(thread_id=h.thread, key="design", message="See this",
                                        dashboard_link=link), auth, ledger=h.ledger, design=(link, []))
            return h.store.submit(write)
        with pytest.raises(ValueError, match="thread_lead_speaks"):
            await post(h.desk)
        assert (await post(h.lead))["event_id"]
    journey_of(tmp_path, monkeypatch, body)


def test_a_stored_design_post_and_a_gone_lead(tmp_path, monkeypatch):
    async def body(h, client):
        link = {"project": "notes", "design": "panel"}
        import thread_lead_publish as publish

        def post(conn):
            with conn:
                return publish.post(conn, COMPOSITE_CHAT, dict(thread_id=h.thread, key="design", message="See this",
                                    dashboard_link=link), h.desk, ledger=h.ledger, design=(link, []))
        await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
        stored = await h.store.submit(post)
        await deliver(h, client, monkeypatch)
        # An identical retry returns its receipt, also after a lead came.
        assert (await h.store.submit(post))["event_id"] == stored["event_id"]
        assert (await note(h, h.thread, "message:build", "problem", request="led")).get("error_code") == "thread_lead_speaks"
        monkeypatch.setattr("thread_leads.gone", lambda conn, lead: True)
        for kind in ("problem", "relay"):
            assert (await note(h, h.thread, "message:build", kind, request="gone-" + kind)).get("event_id")
    journey_of(tmp_path, monkeypatch, body)


def test_a_stored_link_is_repeated_after_a_lead_came(tmp_path, monkeypatch):
    async def body(h, client):
        await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
        _, own = await say(h, client, "early")
        about = dict(kind="problem", request="about", about_thread_id=h.thread)
        shown = await note(h, own, "message:early", **about)
        assert shown.get("event_id"), shown
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
        again = await note(h, own, "message:early", **about)
        assert again.get("duplicate") and again["event_id"] == shown["event_id"], again
        # A correction that names the same thread keeps it too.
        stored, = await query(h, f"SELECT publication_key FROM v2_assistant_composite_publications WHERE event_id={shown['event_id']}")
        async with seat(h, SEAT_A) as desk:
            kept = await desk("assistant.classify", correct_about=True, composite_stream_id=COMPOSITE_CHAT, request_id="same",
                              expected_revision=1, inputs={"publication:" + stored["publication_key"]: {"about_thread_ids": [h.thread]}})
        assert kept.get("status") == "corrected", kept
    journey_of(tmp_path, monkeypatch, body)


def test_no_progress_relay_about_a_led_thread_in_the_main_chat(tmp_path, monkeypatch):
    async def body(h, client):
        row, _ = await deliver(h, client, monkeypatch)
        own = json.loads(row["route_json"])["home_thread_id"]
        await open_seat(h, "fixture:worker")

        def reports(conn):
            with conn:
                for key, source in (("from-lead", SEAT_B), ("from-worker", "fixture:worker")):
                    report(conn, key, source)
        await h.store.submit(reports)
        # Real tells to the desk, stored as the service stores them.
        for key, sender in (("from-lead", h.lead), ("from-worker", h.peer(stream_id="fixture:worker"))):
            await h.tell(tell_id=key, to_stream_id=SEAT_A, from_stream_id=sender["stream_id"], _auth_context=sender)
        for kind, ref in (("relay", "message:build"), ("relay", "message:" + row["dispatch_id"]), ("started", "message:build"),
                          ("change", "message:build"), ("relay", "tell:from-lead"), ("change", "tell:from-lead"),
                          ("change", "report:from-lead")):
            refused = await note(h, own, ref, kind)
            assert refused.get("error_code") == "thread_lead_speaks", (kind, ref, refused)
        assert (await note(h, own, "tell:from-worker")).get("event_id")
        # The lead still owes its answer. A result note would stand in for it.
        for ref in ("message:build", "tell:from-lead", "report:from-lead"):
            assert (await note(h, own, ref, "result")).get("error_code") == "thread_lead_speaks"
        for ref in ("tell:from-worker", "report:from-worker"):
            assert (await note(h, own, ref, "result")).get("event_id")
        # A problem stays in Home. It neither answers the request nor appears in the lead's thread.
        before = (await rpc(h, "timeline", thread=h.thread, full=True))["entries"]
        assert (await note(h, own, "message:build", "problem")).get("event_id")
        # Neither a link nor a later tag shows it there.
        linked_note = await note(h, own, "message:build", "problem", request="about", about_thread_id=h.thread)
        assert linked_note.get("error_code") == "thread_lead_speaks", linked_note
        bare = await opened(h, "Nobody leads yet")
        assert (await note(h, bare, "message:build", "problem", request="bare")).get("event_id")
        with pytest.raises(VerbError, match="thread_lead_speaks"):
            await rpc(h, "tag.add", h.desk, tag="thread:" + h.thread, subject="publication:bare")
        # Nor does a corrected link. A link can still be removed.
        async def correct(subject, *ids, key):
            async with seat(h, SEAT_A) as desk:
                return await desk("assistant.classify", correct_about=True, composite_stream_id=COMPOSITE_CHAT, request_id=key,
                                  expected_revision=0, inputs={subject: {"about_thread_ids": list(ids)}})
        posted, = await query(h, "SELECT publication_key FROM v2_assistant_composite_publications WHERE event_id="
                                 "(SELECT min(event_id) FROM v2_assistant_composite_publications)")
        moved = await correct("publication:" + posted["publication_key"], h.thread, key="mirror")
        assert moved.get("error_code") == "thread_lead_speaks", moved
        assert (await correct("publication:" + posted["publication_key"], key="none")).get("status") == "corrected"
        assert (await rpc(h, "timeline", thread=h.thread, full=True))["entries"] == before
        assert (await pending(h, row))["home_parts"][0]["state"] == "landed" and not await linked(client)
        await first(h)
        assert await linked(client) == ["Started"]
        assert (await note(h, own, "message:build", "result", request="owed")).get("error_code") == "thread_lead_speaks"
        # Once the message is back with the desk, so is its voice.
        await rpc(h, "thread.take-back", h.desk, message_id="build", reason="lead_unreachable")
        await pump(h)
        assert (await pending(h, row))["home_parts"][0]["state"] == "result_returned"
        for kind in ("relay", "result"):
            assert (await note(h, own, "message:build", kind, request="back-" + kind)).get("event_id")
        # Its lead owes nothing now, so a result it reported can be noted.
        assert (await note(h, own, "tell:from-lead", "result", request="reported")).get("event_id")
    journey_of(tmp_path, monkeypatch, body)


async def lane_update(h):
    """The desk's update of a lane without a thread. The service stores it as its own."""
    await seed_pending_goal(h.store, "epic_one_way", await h.store.lane_id_for("stream:x", COMPOSITE_CHAT))
    lane = None
    for operation, payload in (
            ("adopt", {"adoption_key": "stream:x", "title": "Continuity", "icon": "cube", "owner_kind": "fd",
                       "visible_chat": {"stream_id": COMPOSITE_CHAT}, "work_state": "paused", "goals": ["epic_one_way"]}),
            ("update", {"kind": "milestone", "source_id": "src", "summary": "The lead finished"})):
        at = {"lane_id": lane["lane_id"], "expected_lane_version": lane["version"]} if lane else {}
        done = await h.composite.operation({
            "type": "assistant.operation", "request_id": operation, "composite_stream_id": COMPOSITE_CHAT,
            "operation": "work_lane." + operation, "_auth_context": h.desk, "payload": payload, **at}, actor_stream_id=SEAT_A)
        lane = done["lane"]
    stored, = await query(h, "SELECT publication_key FROM v2_assistant_composite_publications WHERE publish_kind='lane_update'")
    await ThreadLedgerFiling(h.ledger).tick()
    return stored["publication_key"]


@pytest.mark.parametrize("way", ["same_desk", "former_desk", "desk_led_before", "lane_update", "merged", "deferred"])
def test_no_later_tag_brings_the_desks_words_into_a_led_thread(tmp_path, monkeypatch, way):
    async def body(h, client):
        async def lifecycle(action, thread, **fields):
            now = await rpc(h, "thread.show", thread_id=thread)
            await rpc(h, action, thread_id=thread, request_id=action, reason="Same", expected_revision=now["revision"], **fields)

        bare, old, free = [await opened(h, title) for title in ("Nobody leads yet", "Old", "Also bare")]
        if way == "merged":
            survivor = await rpc(h, "thread.show", thread_id=h.thread)
            await lifecycle("thread.merge", old, survivor_id=h.thread, expected_survivor_revision=survivor["revision"])
        await deliver(h, client, monkeypatch)
        key = "words"
        assert (await note(h, bare, "message:build", "problem", request=key)).get("event_id")
        if way == "former_desk":
            await replace_desk(h)
        elif way == "desk_led_before":
            await open_seat(h, "fixture:later-desk")
            await rpc(h, "thread.lead.set", h.desk, thread_id=bare, stream="fixture:later-desk")
            await rpc(h, "thread.lead.clear", h.desk, thread_id=bare)
            await h.store.submit(lambda conn: (conn.execute(
                "UPDATE v2_thread_lead_events SET lead_stream_id=? WHERE lead_stream_id='fixture:later-desk'", (SEAT_A,)), conn.commit()))
        elif way == "lane_update":
            key = await lane_update(h)
        elif way == "deferred":
            await lifecycle("thread.defer", h.thread, due_at="2027-02-01T00:00:00Z")
        with pytest.raises(VerbError, match="thread_lead_speaks"):
            await rpc(h, "tag.add", h.desk, tag="thread:" + (old if way == "merged" else h.thread), subject="publication:" + key)
        # Any other thread still takes it.
        assert await rpc(h, "tag.add", h.desk, tag="thread:" + free, subject="publication:" + key)
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("order", ["never_led", "leads_later", "led_before"])
def test_a_former_desks_note_cannot_enter_a_led_thread(tmp_path, monkeypatch, order):
    async def body(h, client):
        bare, paper = await opened(h, "Bare"), await opened(h, "Paper")
        await deliver(h, client, monkeypatch)
        if order == "led_before":
            former = await open_seat(h, "fixture:former")
            await rpc(h, "thread.lead.set", h.desk, thread_id=paper, stream="fixture:former")
            await rpc(h, "thread.lead.clear", h.desk, thread_id=paper)
            generation = former["session_generation"]
            await h.store.recover_assistant_binding(name=ALIAS, target_stream_id="fixture:former",
                                                    target_generation=generation)
            await h.composite.load_binding()
            h.desk = h.peer(stream_id="fixture:former", session_generation=generation)
        assert (await note(h, bare, "message:build", "problem", request="n")).get("event_id")
        await replace_desk(h, close=False)
        if order == "leads_later":
            await rpc(h, "thread.lead.set", h.desk, thread_id=paper, stream=SEAT_A)
        with pytest.raises(VerbError, match="thread_lead_speaks"):
            await rpc(h, "tag.add", h.desk, tag="thread:" + h.thread, subject="publication:n")
    journey_of(tmp_path, monkeypatch, body)


def test_a_digest_respects_every_leads_voice(tmp_path, monkeypatch):
    async def body(h, client):
        import time
        from outbound_notices import OutboundNoticeQueue
        row, _ = await deliver(h, client, monkeypatch)
        own = json.loads(row["route_json"])["home_thread_id"]
        digest = h.composite.front_desk_digest
        digest.mode = "on"
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.front_desk_digest = digest

        async def collect(*senders):
            for sender in senders:
                await digest.ingress(target_stream_id=SEAT_A, body="Routine context from " + sender, verb="tell",
                                     msg={"tell_id": f"{len(senders)}-{sender}", "from_stream_id": sender})
            await digest.tick(now=time.time() + 7200)
            key, = await h.store.list_outbound_notice_ids(kinds={"lane_digest"}, force=True)
            assert await queue.deliver_now(key)
            return "tell:" + key

        await open_seat(h, "fixture:worker")
        ordinary = await collect("fixture:worker")
        assert (await note(h, own, ordinary)).get("event_id")
        mixed = await collect("fixture:worker", SEAT_B)
        for kind in ("relay", "started", "change", "result"):
            assert (await note(h, own, mixed, kind)).get("error_code") == "thread_lead_speaks", kind
        await rpc(h, "thread.take-back", h.desk, message_id="build", reason="lead_unreachable")
        await pump(h)
        assert (await note(h, own, mixed, "result", request="after")).get("event_id")
        assert (await note(h, own, mixed, "relay", request="still")).get("error_code") == "thread_lead_speaks"
    journey_of(tmp_path, monkeypatch, body)


def test_no_publication_can_be_tagged_into_another_led_thread(tmp_path, monkeypatch):
    async def body(h, client):
        await deliver(h, client, monkeypatch)
        other = await opened(h, "Paper")
        await open_seat(h, "fixture:other")
        await rpc(h, "thread.lead.set", h.desk, thread_id=other, stream="fixture:other")
        post = await lead_post(h)
        with pytest.raises(VerbError, match="thread_lead_speaks"):
            await rpc(h, "tag.add", h.desk, tag="thread:" + other, subject=post)
        assert not any("Navy is ready." in json.dumps(e) for e in (await rpc(h, "timeline", thread=other, full=True))["entries"])
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("agent", [AGENT, None])
def test_a_named_agent_uses_the_same_step(tmp_path, monkeypatch, agent):
    async def body(h, client):
        h.planner_provider = "codex"
        planner(h, tmp_path, monkeypatch)

        def setting(conn):
            with conn:
                thread_tags.set_setting(conn, thread_tags.PLANNER, "claude/claude-fable-5-2/high" if agent else AGENT)
        await h.store.submit(setting)
        row, own = await say(h, client, "new", text="Let Astra look at the panels")
        for wrong in ("astra", "codex/", 5, "", AGENT + "/ours"):
            await classify(h, row, own, {"places": [{"new": "Panels", "agent": wrong}]}, error="home_places_invalid")
        for wrong in ("codex/gpt-6.3-astra/ultra", "Codex/gpt-6.3-astra/high", "codex/nobody/high"):
            refused = await classify(h, row, own, {"places": [{"new": "Panels", "agent": wrong}]}, error="home_agent_unavailable")
            assert "agent-orch models" in refused["error"]
        assert not await query(h, "SELECT 1 FROM v2_home_discussions")
        await classify(h, row, own, {"places": [{"new": "Panels", **({"agent": agent} if agent else {})}]})
        await pump(h)
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id='new'")
        assert json.loads(item["selection_json"])["planner"] == AGENT and item["receipt_id"]
        lead, lane = await filed(h, item["thread_id"])
        assert lead == {"stream_id": item["target"], "generation": item["target_generation"]} and lane is None
    journey_of(tmp_path, monkeypatch, body)


async def opening(h, tmp_path, monkeypatch, client, *known):
    h.planner_provider = "codex"
    planner(h, tmp_path, monkeypatch)

    def setting(conn):
        with conn:
            thread_tags.set_setting(conn, thread_tags.PLANNER, AGENT)
    await h.store.submit(setting)
    await h.store.submit(lanes(*known))
    return await say(h, client, "new", text="Look at the panels")


async def opened_now(h):
    return (await query(h, "SELECT count(*) AS n FROM v2_threads"))[0]["n"]


@pytest.mark.parametrize("known", [(LANE,), (LANE, OTHER)])
def test_the_desk_can_explicitly_decline_the_lanes(tmp_path, monkeypatch, known):
    async def body(h, client):
        from message_envelopes import match_message_envelope

        await h.store.submit(lanes(*known))
        await open_seat(h, "fixture:named")
        for _ in range(2):
            made = await rpc(h, "thread.open", h.desk, title="Unrelated", request_id="once",
                             lead="fixture:named", home_lane=None)
        identity = made["thread_id"]
        assert (await filed(h, identity))[1] is None
        label = f"Unrelated ({identity}): no lane"
        assert label in (await rpc(h, "thread.due", h.desk))["text"]
        digest = h.composite.front_desk_digest
        digest.thread_ledger, digest.mode = h.ledger, "on"
        await digest.ingress(target_stream_id=SEAT_A, body="Routine context", msg={"tell_id": "due"}, verb="tell")
        await digest.tick()
        offer, = digest.offers.values()
        assert label in match_message_envelope(offer["body"])["due_threads"]
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("known", [(LANE,), (LANE, OTHER)])
def test_a_new_discussion_fits_none_of_the_lanes(tmp_path, monkeypatch, known):
    async def body(h, client):
        row, own = await opening(h, tmp_path, monkeypatch, client, *known)
        view = await pending(h, row)
        await classify(h, row, own, {"places": [{"new": "Panels", "lane": None}]})
        await pump(h)
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        assert (await filed(h, item["thread_id"]))[1] is None
        assert item["receipt_id"] and h.inputs_at(item["target"]) == 1
        assert '"lane":null' in view["classification_instructions"]
    journey_of(tmp_path, monkeypatch, body)


def test_a_new_discussion_opens_in_its_lane_or_stays_with_the_desk(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await opening(h, tmp_path, monkeypatch, client, LANE, OTHER)
        count, view = await opened_now(h), await pending(h, row)
        assert {lane["lane_id"] for lane in view["lanes"]} == {LANE, OTHER}
        assert '"lane":"ID"' in view["classification_instructions"]
        for wrong in ({}, {"lane": "wl-unknown"}):
            refused = await classify(h, row, own, {"places": [{"new": "Panels", **wrong}]}, error="thread_open_lane_required")
            assert "Nothing was opened or delivered" in refused["error"] and '"lane":null' in refused["error"], refused
            assert refused["lanes"] == view["lanes"] and refused["classification_template"] == {"new": {"places": None}}
        await classify(h, row, own, {"places": [{"new": "Panels", "lane": 5}]}, error="home_places_invalid")
        # Another message's mistake keeps this valid decision.
        other, _ = await say(h, client, "other", text="And the frames")
        good = {"places": [{"new": "Panels", "lane": LANE}]}
        view = await classify(h, other, own, {"places": "?"}, error="home_places_invalid", new=good)
        assert view["classification_template"]["new"] == good
        await pump(h)
        assert await opened_now(h) == count and not await query(h, "SELECT 1 FROM v2_home_discussions")
        assert (await pending(h, row))["pending_inputs"] == ["new", "other"]
        # The same request ID takes the corrected decision. The thread is born in its lane.
        await classify(h, row, own, good, other={"places": []})
        await pump(h)
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        assert (await filed(h, item["thread_id"]))[1] == LANE
        assert await opened_now(h) == count + 1 and h.inputs_at(item["target"]) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("stored", ["now", "before"])
@pytest.mark.parametrize("to", ["led", "new"])
def test_the_copy_for_the_lead_has_its_own_id(tmp_path, monkeypatch, to, stored):
    """A page takes two rows with one ID for the same message. The copy then took the message out of Home."""
    async def body(h, client):
        key, send = "build" if to == "led" else "new", h.comms.send

        async def earlier(msg, **kwargs):
            """Before this change the copy carried the ID of the message in Home."""
            old = str(msg.get("request_id")).startswith("home-")
            return await send({**msg, "optimistic_id": key} if old else msg, **kwargs)
        if stored == "before":
            monkeypatch.setattr(h.comms, "send", earlier)
        if to == "led":
            row, _ = await deliver(h, client, monkeypatch)
        else:
            row, own = await opening(h, tmp_path, monkeypatch, client, LANE)
            await classify(h, row, own, {"places": [{"new": "Panels", "lane": LANE}]})
            await pump(h)
        monkeypatch.setattr(h.comms, "send", send)
        await pump(h)
        part, = (await pending(h, row))["home_parts"]
        assert part["state"] == "landed", part
        copies = await query(h, "SELECT * FROM v2_send_receipts WHERE request_id=? ORDER BY rowid", part["request_id"])
        identity = part["request_id"] if stored == "now" else key
        assert copies[-1]["state"] == "landed" and {c["optimistic_id"] for c in copies} == {identity}
        # What a page receives for the lead's chat. Only the message in Home keeps the ID of the message.
        seen = [json.loads(r["event_json"]) for r in await query(
            h, "SELECT event_json FROM session_event_tail WHERE stream_id=?", copies[0]["to_stream_id"])]
        assert [e["optimistic_id"] for e in seen if e["kind"] == "USER" and e.get("optimistic_id")] == [identity]
        assert h.inputs_at(copies[0]["to_stream_id"]) == 1
    journey_of(tmp_path, monkeypatch, body)


def test_a_lane_that_closes_meanwhile_is_no_place(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await opening(h, tmp_path, monkeypatch, client, LANE, OTHER)
        await classify(h, row, own, {"places": [{"new": "Panels", "lane": LANE}]})

        def close(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET work_state='done' WHERE lane_id=?", (LANE,))
        await h.store.submit(close)
        await pump(h)
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        assert item["receipt_id"] and (await filed(h, item["thread_id"]))[1] is None
        # Once its first message is answered, the desk is told.
        await native_event(h, item["target"], "The panels are fine", "assistant", "answered")
        await ThreadLedgerFiling(h.ledger).tick()
        await pump(h)
        due = await h.store.read_feature(lambda c: thread_review.without_place(c, h.ledger, SEAT_A)[0], slow=True)
        assert "no lane" in due[item["thread_id"]]
    journey_of(tmp_path, monkeypatch, body)


def test_unprotected_home_asks_for_no_lane(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await opening(h, tmp_path, monkeypatch, client, LANE, OTHER)

        def paused(conn):
            with conn:
                conn.execute("UPDATE kv SET v='paused' WHERE k=?", (thread_tags.PROTECTED_HOME,))
        await h.store.submit(paused)
        view = await pending(h, row)
        assert "lanes" not in view and "lane" not in view["classification_instructions"]
        # A named lane still has to be one.
        await classify(h, row, own, {"places": [{"new": "Panels", "lane": "wl-unknown"}]}, error="thread_open_lane_required")
        await classify(h, row, own, {"places": [{"new": "Panels"}]})
        await pump(h)
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        assert item["receipt_id"] and (await filed(h, item["thread_id"]))[1] is None
    journey_of(tmp_path, monkeypatch, body)


def test_a_lane_the_message_already_has_is_kept(tmp_path, monkeypatch):
    async def body(h, client):
        row, own = await opening(h, tmp_path, monkeypatch, client, LANE, OTHER)

        def tag(conn):
            with conn:
                entry = thread_tags.operator_entry(conn.execute(
                    "SELECT * FROM v2_assistant_composite_routes WHERE input_identity='new'").fetchone())
                thread_tags.add_tags(conn, entry, [("lane", OTHER)], origin="default")
        await h.store.submit(tag)
        other, _ = await say(h, client, "other", text="And the frames")
        view = await classify(h, other, own, {"places": "?"}, error="home_places_invalid", new={"places": [{"new": "Panels"}]})
        assert view["classification_template"]["new"] == {"places": [{"new": "Panels"}]}
        await classify(h, row, own, {"places": [{"new": "Panels"}]}, other={"places": []})
        await pump(h)
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        assert (await filed(h, item["thread_id"]))[1] == OTHER
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("step", ["launch", "bind", "lane"])
def test_a_failed_opening_leaves_no_thread_and_delivers_once(tmp_path, monkeypatch, step):
    async def body(h, client):
        import thread_chat
        import thread_organization as organization
        row, own = await opening(h, tmp_path, monkeypatch, client, LANE, OTHER)
        count = await opened_now(h)

        async def launch(*args):
            raise VerbError("spawn_frozen", "New seats are on hold")

        def broken(*args, **kwargs):
            raise ValueError("thread_filing_stale")
        await classify(h, row, own, {"places": [{"new": "Panels", "lane": LANE}]})
        with monkeypatch.context() as scope:
            scope.setattr(*{"launch": (thread_chat, "launch", launch), "bind": (thread_chat, "bind_ready", broken),
                            "lane": (organization, "file_home_lane", broken)}[step])
            await pump(h)
            await pump(h)
        assert await opened_now(h) == count
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        assert item["thread_id"] is None and item["failure"]
        await pump(h)
        await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        part, = (await pending(h, row))["home_parts"]
        if step == "launch":
            # Nothing reached an agent, so the request is back with the desk.
            assert part["state"] == "returned" and await opened_now(h) == count
            assert part["reason"] == item["failure"] == "launch: spawn_frozen"
        else:
            assert part["state"] == "landed" and (await filed(h, item["thread_id"]))[1] == LANE
            assert await opened_now(h) == count + 1 and h.inputs_at(item["target"]) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("changed", ["none", "wording", "default"])
def test_private_wording_can_change_before_registration(tmp_path, monkeypatch, changed):
    import comms
    import home_handover
    import test_send_semantics
    import test_thread_direct
    from store import Store
    from test_thread_overlap import restart

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "opening.db")))

    async def body(h, client):
        row, own = await opening(h, tmp_path, monkeypatch, client, LANE)
        await classify(h, row, own, {"places": [{"new": "Panels", "lane": LANE}]})

        async def delayed(*unused):
            pass

        with monkeypatch.context() as scope:
            scope.setattr(test_thread_direct, "native_event", delayed)
            scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
            await pump(h)
        item, = await query(h, "SELECT * FROM v2_home_discussions")
        target = item["target"]
        assert target and not item["receipt_id"] and h.inputs_at(target) == 1
        _, wire = h.tmux.inputs[-1]

        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        previous = home_handover.context
        if changed == "default":
            setting = thread_tags.setting

            def new_default(conn, name, **options):
                return "claude/claude-opus-5-6/high" if name == thread_tags.PLANNER else setting(conn, name, **options)

            monkeypatch.setattr(thread_tags, "setting", new_default)
        if changed == "wording":
            monkeypatch.setattr(home_handover, "context", lambda *args: previous(*args) + " revised")
        await native_event(h, target, wire, "user", "late-echo")
        for _ in range(3):
            await pump(h)
        part, = (await pending(h, row))["home_parts"]
        assert part["state"] == "landed", part
        assert (await h.store.fetch_session(*target.split(":")))["visibility"] == "default"
        assert h.inputs_at(target) == 1
        events = await h.store.fetch_session_event_tail(target, limit=10)
        assert [e["text"] for e in events if e["kind"] == "USER"] == ["Look at the panels"]

    journey_of(tmp_path, monkeypatch, body)
