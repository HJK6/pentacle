"""S4. Replacement is one durable change, even with a competing answer or a crash."""
from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from contextlib import asynccontextmanager

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from main import assemble_server, assemble_sessions
from notification_answer_fixture import fixture
from notify import Notify
from store import Store
from test_plan_question_answers import (
    ANSWER, ASK, FLAG, OP, PRODUCER, RESOLVE, STALE, answer, committed, disk_rows,
    evidence, identity, issue, live_request, open_plan, pair, plans, reduced, refused,
    request, send, status,
)
from test_question_contract_d3 import _actions
from test_typed_question_cards import _deliver

CONFLICT = "plan_supersede_conflict"


def replacement(env, plans, old):
    return live_request(env, plans, which="replacement", supersedes=old["question_id"])


async def only_open(notify, current, card):
    """Check reconnect, ordinary list and targeted list against the same persisted pair."""
    qid, nid = identity(current)
    snapshot = await notify.snapshot_notifications(auth=OP)
    reduced(snapshot)
    [notice] = snapshot
    assert notice["state"] == "open" and notice["notification_id"] == nid
    assert notice["question"]["question_id"] == qid
    assert notice["question"]["card"] == card
    for filters in ({"states": ["open"]}, {"notification_ids": [nid]}):
        listed = await send(notify, {"type": "notification.list", "_auth_context": OP, **filters})
        assert listed["notifications"] == snapshot
    [listed] = (await send(notify, {"type": "prompt.list", "open": True, "_auth_context": OP}))["questions"]
    assert identity(listed) == (qid, nid)
    assert listed["envelope"]["card"] == card


async def assert_replacement(notify, old, new, plans):
    assert old["question_id"] != new["question_id"]
    assert old["notification_id"] != new["notification_id"]
    prior, retired = await pair(notify, old)
    current, fresh = await pair(notify, new)
    assert prior["state"] != "open" and retired["state"] != "open"
    assert retired["resolution"]["reason"] == "plan_superseded"
    assert prior["answer"] is None and prior["envelope"]["answer"] is None
    assert prior["envelope"]["card"] == plans["fresh_status_card"]
    assert not retired["resolution"].get("v2_answer_delivery")
    assert current["state"] == fresh["state"] == "open"
    assert current["answer"] is None and current["envelope"]["answer"] is None
    assert current["snoozed_until"] is None and not current.get("draft")
    assert not current["envelope"].get("draft") and fresh["resolution"] is None
    for key in ("producer_stream_id", "producer_session_generation", "origin_thread_id"):
        assert prior.get(key) == current.get(key)
    assert current["envelope"]["card"] == plans["replacement"]["envelope"]["card"]
    rows = disk_rows(notify)
    assert len(rows["agent_questions"]) == len(rows["notifications"]) == 2
    closed = await status(notify, old)
    reduced(closed)
    assert identity(closed["question"]) == identity(old)
    assert closed["question"]["state"] == prior["state"]
    await open_plan(notify, new, plans["examples"]["changed"])
    await only_open(notify, new, plans["replacement_list_card"])


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["answer", "replace"])
@pytest.mark.parametrize("route", [ANSWER, RESOLVE])
async def test_both_orders_after_both_requests_reach_the_store(tmp_path, monkeypatch, plans, first, route):
    # Independent handlers, locks, SQLite connections and queues. Both requests
    # must finish their handler prechecks before either store operation can win.
    async with fixture(tmp_path, host="fixture") as env, fixture(
            tmp_path, host="fixture", reuse_session=True) as peer:
        asking, answering = env[0], peer[0]
        old = await issue(asking, live_request(env, plans))
        rev = plans["examples"]["all"]["revision"]
        answer_frame = answer(old, route=route, revision=rev, selections=["approve"])
        replace_frame = replacement(env, plans, old)
        barrier = asyncio.Barrier(2)
        complete = asyncio.Event()
        reached, finished = [], []

        def gate(notify, side, patch):
            original = notify._db.call

            async def intercepted(method, *args, **kwargs):
                # Block immediately before each mutation on its own worker.
                mutating = (method == "resolve_notification" if side == "answer" else
                            method.startswith(("create_", "replace_", "supersede_")))
                if mutating and side not in reached:
                    reached.append(side)
                    await barrier.wait()
                    if side != first:
                        await complete.wait()
                return await original(method, *args, **kwargs)

            patch.setattr(notify._db, "call", intercepted)

        async def race(side, notify, frame):
            try:
                return await send(notify, frame)
            finally:
                finished.append(side)
                if side == first:
                    complete.set()

        with monkeypatch.context() as patch:
            gate(answering, "answer", patch)
            gate(asking, "replace", patch)
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                a = group.create_task(race("answer", answering, answer_frame))
                b = group.create_task(race("replace", asking, replace_frame))
        assert sorted(reached) == ["answer", "replace"] and finished[0] == first
        answered, replaced = a.result(), b.result()
        if first == "answer":
            assert answered["type"] == route + ".ok", answered
            assert replaced["error_code"] == CONFLICT, replaced
            saved, resolution = await committed(asking, old, rev)
            assert saved["selections"] == ["approve"]
            assert resolution["v2_answer_delivery"]["notification_id"] == old["notification_id"]
            rows = await evidence(asking)
            assert len(rows["agent_questions"]) == len(rows["notifications"]) == 1
            assert len(rows["v2_outbound_notices"]) == 1
            assert await asking._db.call("get_agent_question", plans["replacement"]["question_id"]) is None
            await refused(asking, replace_frame, CONFLICT)
            retry = await send(answering, answer_frame)
            field = "question" if route == ANSWER else "notification"
            assert retry[field] == answered[field]
            assert retry["already_answered" if route == ANSWER else "replayed"]
            assert await evidence(asking) == rows
            assert "answer=approve" in await _deliver(peer, old["notification_id"])
            assert await env[1].drain_once(force=True) == 0
        else:
            assert replaced["type"] == ASK + ".ok", replaced
            assert answered["error_code"] == STALE, answered
            new = replaced["question"]
            assert identity(new) == (plans["replacement"]["question_id"],
                                     replaced["notification"]["notification_id"])
            await assert_replacement(asking, old, new, plans)
            assert not (await evidence(asking))["v2_outbound_notices"]
            await refused(answering, answer_frame, STALE)
            await refused(answering, answer(old, route=route, selections=["approve"]), STALE)
            await refused(answering, dict(answer_frame, plan_revision=plans["examples"]["changed"]["revision"]),
                          STALE)
            await refused(answering, answer(new, route=route, revision=rev, selections=["approve"]), STALE)
            await assert_replacement(answering, old, new, plans)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["card", "title", "body", "options"])
async def test_new_identity_required_for_each_material_change_and_immutable_on_retry(tmp_path, plans, field):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        old_ask = live_request(env, plans)
        old = await issue(notify, old_ask)
        changed = {"card": plans["replacement"]["envelope"]["card"],
                   "title": "Approve the edited proof?", "body": "Review the new print run.",
                   "options": [{"label": "Accept", "value": "accept"}, {"label": "Reject", "value": "reject"}]}
        delta = {field: changed[field]}
        await refused(notify, live_request(env, plans, **delta), "prompt_question_replay_conflict")
        frame = live_request(env, plans, qid="q-revised", supersedes=old["question_id"], **delta)
        frames = []

        async def capture(event):
            frames.append(event)

        notify._broadcast = capture
        new = await issue(notify, frame)
        assert identity(new) != identity(old) and new["notification_id"] != old["notification_id"]
        assert new["envelope"][field] == (plans["replacement_list_card"] if field == "card" else delta[field])
        old_row, retired = await pair(notify, old)
        assert old_row["state"] != "open" and retired["resolution"]["reason"] == "plan_superseded"
        assert old_row["answer"] is None
        assert old_row["envelope"][field] == old_ask["envelope"][field]
        stored = await evidence(notify)
        assert len(stored["notifications"]) == len(stored["agent_questions"]) == 2
        replay = await issue(notify, dict(frame, request_id="reconnect"))
        assert replay == new and await evidence(notify) == stored
        emitted = [f["notification"]["notification_id"] for f in frames
                   if f["type"] == "notification" and f["notification"]["state"] == "open"]
        assert emitted == [new["notification_id"]]
        reduced(frames)
        conflicting = copy.deepcopy(frame)
        conflicting["envelope"][field] = old_ask["envelope"][field]
        conflicting["actions"] = _actions(new["question_id"], conflicting["envelope"]["options"])
        await refused(notify, conflicting, "prompt_question_replay_conflict")
        unrelated = dict(frame, supersedes_question_id="q-different-predecessor")
        denied = await send(notify, unrelated)
        assert denied["type"] == "prompt.error" and denied["error_code"], denied
        assert await evidence(notify) == stored
        # An old offline draft stays stale even when the revision did not change.
        await refused(notify, answer(old, revision=plans["examples"]["all"]["revision"],
                                     text="Only after review."), STALE)
        await open_plan(notify, new, frame["envelope"]["card"]["plan"])


class InterruptedPublication(Exception):
    """Stop after the first committed change, before Notify can deliver anything."""


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["before_commit", "after_commit"])
async def test_reopen_at_first_commit_boundary(tmp_path, monkeypatch, plans, cut):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        old = await issue(notify, live_request(env, plans))
        frame = replacement(env, plans, old)
        before = await evidence(notify)
        initial = disk_rows(notify)
        attempts = []
        broadcasts = []

        async def capture(event):
            broadcasts.append(event)

        notify._broadcast = capture
        db = notify._db
        if cut == "before_commit":
            # Deny SQLite's actual COMMIT only after the write has started.
            # Rollback and all reads remain available, including during close.
            conn = db._store._conn
            touched = set()

            def authorize(op, name, column, database, trigger):
                if op in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE) and name in initial:
                    touched.add((op, name))
                if op == sqlite3.SQLITE_TRANSACTION and name == "COMMIT" and touched:
                    attempts.append(set(touched))
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            await db._run(conn.set_authorizer, authorize)
            try:
                try:
                    result = await send(notify, frame)
                except sqlite3.DatabaseError as exc:
                    assert exc.sqlite_errorcode == sqlite3.SQLITE_AUTH
                else:
                    assert result["type"] == "prompt.error" and result["error_code"]
            finally:
                await db._run(conn.set_authorizer, None)
            assert attempts == [{(op, table) for op in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE)
                                 for table in ("agent_questions", "notifications")}]
            assert await evidence(notify) == before
        else:
            # Observe the durable boundary with a second SQLite connection.
            # Split commits expose a retired old pair or an orphan here.
            original = db.call
            conn = db._store._conn
            boundaries = []

            def trace(statement):
                # Retain no SQL values. A store call can itself contain several commits.
                verb = statement.strip().rstrip(";").partition(" ")[0].upper()
                if verb in {"BEGIN", "COMMIT", "ROLLBACK", "END"}:
                    boundaries.append(verb)

            async def cut_after_write(method, *args, **kwargs):
                value = await original(method, *args, **kwargs)
                if disk_rows(notify) != initial:
                    attempts.append(method)
                    raise InterruptedPublication
                return value

            with monkeypatch.context() as patch:
                patch.setattr(db, "call", cut_after_write)
                await db._run(conn.set_trace_callback, trace)
                try:
                    with pytest.raises(InterruptedPublication):
                        await send(notify, frame)
                finally:
                    await db._run(conn.set_trace_callback, None)
            assert len(attempts) == 1
            assert boundaries in (["BEGIN", "COMMIT"], ["BEGIN", "END"])
        assert broadcasts == []

    async with fixture(tmp_path, host="fixture", reuse_session=True) as reopened:
        notify = reopened[0]
        if cut == "before_commit":
            assert await evidence(notify) == before
            assert await notify._db.call("get_agent_question", plans["replacement"]["question_id"]) is None
            await open_plan(notify, old, plans["examples"]["all"])
            await only_open(notify, old, plans["list_card"])
            new = await issue(notify, frame)
        else:
            new = await notify._db.call("get_agent_question", plans["replacement"]["question_id"])
            assert new is not None
        await assert_replacement(notify, old, new, plans)
        observed = await evidence(notify)
        replay = await issue(notify, frame)
        assert identity(replay) == identity(new)
        assert await evidence(notify) == observed
        await notify.recover_once()
        await only_open(notify, new, plans["replacement_list_card"])
        rows = disk_rows(notify)
        assert len(rows["notifications"]) == len(rows["agent_questions"]) == 2
        assert not (await evidence(notify))["v2_outbound_notices"]
        revision = plans["examples"]["changed"]["revision"]
        result = await send(notify, answer(new, revision=revision, selections=["revise"]))
        assert result["type"] == ANSWER + ".ok"
        await committed(notify, new, revision)
        assert "answer=revise" in await _deliver(reopened, new["notification_id"])


@pytest.mark.asyncio
async def test_outdated_actor_cannot_use_a_current_issuers_stream_name(tmp_path, plans):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        old = await issue(notify, live_request(env, plans))
        stale = replacement(env, plans, old)
        stale["_auth_context"]["session_generation"] = "g-previous"
        await refused(notify, stale, "stream_ownership_unverified")
        await only_open(notify, old, plans["list_card"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["producer", "old_generation", "audience", "unknown", "same_id"])
async def test_replacement_requires_the_original_current_author_and_audience(tmp_path, plans, mismatch):
    from test_question_contract_d3 import _FakeSessions

    other = "fixture:v2-other"
    sessions = _FakeSessions({name: {"status": "open", "visibility": "visible", "session_generation": "g1"}
                              for name in (PRODUCER, other)})
    notify = Notify(str(tmp_path / "notifications.db"), sessions=sessions)
    await notify.start()
    try:
        old = await issue(notify, request(plans, generation="g1"))
        if mismatch == "old_generation":
            # The issuer name was reused. The new actor is current, the old card is unchanged.
            sessions._rows[PRODUCER]["session_generation"] = "g2"
        proposed = request(plans, which="replacement", producer=other if mismatch == "producer" else PRODUCER,
                           generation="g2" if mismatch == "old_generation" else "g1",
                           qid=old["question_id"] if mismatch == "same_id" else None,
                           supersedes="q-not-found" if mismatch == "unknown" else old["question_id"])
        if mismatch == "audience":
            # A composite proxy is answered in Bart's chat, unlike the original seat.
            proposed["_auth_context"]["assistant_composite_question_proxy"] = True
            proposed["envelope"]["_assistant_composite_question_proxy"] = True
        before = disk_rows(notify)
        rejected = await send(notify, proposed)
        assert rejected["type"] == "prompt.error" and rejected["error_code"], rejected
        assert disk_rows(notify) == before
        assert (await pair(notify, old))[0]["state"] == "open"
    finally:
        await notify.stop()


@pytest.mark.usefixtures("virtual_submission_clock")
def test_thread_bound_replacement_cannot_change_origin(tmp_path, monkeypatch, plans):
    from test_assistant_composite_addressing import SENDER, _run
    from test_thread_assets import setup
    from test_thread_registry import command, opened

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (origin, notify, _):
            owner = {"producer": SENDER, "generation": h.gen[SENDER]}
            first = request(plans, **owner)
            old = await issue(notify, dict(first, thread_id=origin))
            new = request(plans, which="replacement", supersedes=old["question_id"], **owner)
            current = await issue(notify, dict(new, thread_id=origin))
            assert current["origin_thread_id"] == origin
            await assert_replacement(notify, old, current, plans)
            # The same asker now leads another thread, where it may ask, but not move this question.
            await command(h, "lead.clear", origin)
            other = await opened(h, "Second review")
            await command(h, "lead.set", other, stream=SENDER)
            moved = request(plans, qid="q-moved", supersedes=current["question_id"], **owner)
            before = await evidence(notify)
            denied = await send(notify, dict(moved, thread_id=other))
            assert denied["type"] == "prompt.error" and denied["error_code"] == "question_unauthorized", denied
            assert await evidence(notify) == before
            assert (await open_plan(notify, current, plans["examples"]["changed"]))["origin_thread_id"] == origin

    _run(tmp_path, journey, front_desk=True)


@asynccontextmanager
async def ruling_service(tmp_path):
    """Use the same direct-primary and authority wiring as test_assistant_question_card_gate."""
    store = Store(str(tmp_path / "sessions.db"))
    store.start()
    server = notify = composite = None
    try:
        primary = await store.open_session("fixture", "primary", provider="codex", visibility="hidden")
        advisor = await store.open_session("fixture", "advisor", provider="codex", pane_status="pane_alive")
        generation = primary["session_generation"]
        config = AssistantCompositeConfig.from_env({
            "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
            "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture:assistant",
            "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": "fixture:primary",
            "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": generation,
            "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": "fixture:advisor",
        })
        composite = AssistantComposite(store, config=config)
        await composite.ensure_projection()
        sessions = assemble_sessions(store, local_host="fixture")
        await sessions.refresh()
        server = assemble_server(store=store, sessions=sessions, local_host="fixture")
        server.assistant_composite = composite
        notify = Notify(str(tmp_path / "notifications.db"), sessions=sessions, notice_store=store,
                        assistant_binding=composite.binding, assistant_stream_id=config.stream_id,
                        lane_rulings=server.lane_rulings)
        server.notify = notify
        await notify.start()

        async def approve(held):
            rid = held["ruling_request_id"]
            decision = await server._on_assistant_ruling({
                "request_id": "approve-" + rid, "ruling_request_id": rid, "ruling": "approve",
                "_auth_context": {"stream_id": "fixture:advisor", "token_verified": True,
                                  "session_generation": advisor["session_generation"]},
            })
            reduced(decision)
            row = await server.lane_rulings._fetch(rid)
            assert row["state"] == decision["state"]
            return row

        yield notify, {"producer": "fixture:primary", "generation": generation}, approve
    finally:
        if server is not None:
            await server.lane_rulings.stop()
        if notify is not None:
            await notify.stop()
        if composite is not None:
            await composite.stop()
        store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("intervening", ["answer", "disable", "none"])
async def test_held_replacement_rechecks_at_release(tmp_path, plans, monkeypatch, intervening):
    async with ruling_service(tmp_path) as (notify, owner, approve):
        original = request(plans, **owner)
        first = await send(notify, original)
        assert first["type"] == "prompt.ask.held" and first["ruling_state"] == "pending", first
        assert (await approve(first))["state"] == "done"
        old = await issue(notify, original)
        new_ask = request(plans, which="replacement", supersedes=old["question_id"], **owner)
        qid = new_ask["envelope"]["question_id"]
        before = disk_rows(notify)
        held = await send(notify, new_ask)
        assert held["type"] == "prompt.ask.held" and held["ruling_state"] == "pending", held
        assert (await send(notify, new_ask))["ruling_request_id"] == held["ruling_request_id"]
        pending = await status(notify, {"question_id": qid}, new_ask["_auth_context"])
        assert pending["state"] == "held" and pending["ruling_request_id"] == held["ruling_request_id"]
        reduced(pending)
        assert "question" not in pending and "notification" not in pending
        ruling = await notify._lane_rulings._fetch(held["ruling_request_id"])
        frozen = json.loads(ruling["intent_json"])
        assert frozen["envelope"]["card"] == new_ask["envelope"]["card"]
        reduced(json.loads(frozen["_ruling_packet"].split("\n", 1)[1]))
        assert await notify._db.call("get_agent_question", qid) is None
        assert disk_rows(notify) == before
        await open_plan(notify, old, plans["examples"]["all"])
        await only_open(notify, old, plans["list_card"])
        # Changing the predecessor under a held ID changes the frozen intent.
        changed = await send(notify, dict(new_ask, supersedes_question_id="q-elsewhere"))
        assert changed["error_code"] == "assistant_ruling_intent_changed", changed
        assert disk_rows(notify) == before

        if intervening == "answer":
            rev = plans["examples"]["all"]["revision"]
            result = await send(notify, answer(old, revision=rev, selections=["approve"]))
            assert result["type"] == ANSWER + ".ok", result
            await committed(notify, old, rev)
        elif intervening == "disable":
            monkeypatch.setenv(FLAG, "0")
        at_release = disk_rows(notify)
        publish, askers = notify._prompt_publish, []

        async def released(*args, **kwargs):
            askers.append(kwargs.get("released_for"))
            return await publish(*args, **kwargs)

        monkeypatch.setattr(notify, "_prompt_publish", released)
        row = await approve(held)
        assert askers and askers[0]["stream_id"] == owner["producer"] and askers[0]["token_verified"]
        outcome = json.loads(row["outcome_json"])
        reduced(outcome)
        if intervening == "none":
            assert row["state"] == "done" and outcome["type"] == ASK + ".ok"
            new = await issue(notify, new_ask)
            assert identity(new) == identity(outcome["question"])
            await assert_replacement(notify, old, new, plans)
        else:
            assert row["state"] == "release_blocked"
            assert outcome["error_code"] == (CONFLICT if intervening == "answer" else "plan_disabled")
            assert disk_rows(notify) == at_release
            assert await notify._db.call("get_agent_question", qid) is None
            if intervening == "answer":
                await committed(notify, old, rev)
            else:
                await open_plan(notify, old, plans["examples"]["all"])
                await only_open(notify, old, plans["list_card"])


@pytest.mark.usefixtures("virtual_submission_clock")
def test_a_held_thread_plan_needs_its_place_in_the_thread_at_release(tmp_path, monkeypatch, plans):
    import test_send_semantics
    import thread_tags
    from test_assistant_composite_addressing import SENDER, _run
    from test_thread_assets import setup
    from test_thread_record import rpc

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "routes.db")))

    async def journey(h):
        async with setup(h, tmp_path, monkeypatch) as (thread_id, notify, _):
            ask = dict(request(plans, producer=SENDER, generation=h.gen[SENDER]), thread_id=thread_id)
            old = await issue(notify, ask)
            following = dict(request(plans, producer=SENDER, generation=h.gen[SENDER], which="replacement",
                                     supersedes=old["question_id"]), thread_id=thread_id)
            frozen = {}

            class Held:
                async def question_row(self, *_):
                    return None

                async def request_question(self, intent, auth, *, spec_omitted):
                    frozen.update(copy.deepcopy(intent))
                    return {"type": "prompt.ask.held"}

            monkeypatch.setattr(notify, "_lane_rulings", Held())
            assert (await send(notify, following))["type"] == "prompt.ask.held"
            monkeypatch.setattr(notify, "_lane_rulings", None)
            assert (await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="off"))["value"] == "off"
            before = disk_rows(notify)
            refused = await notify._prompt_publish(copy.deepcopy(frozen), "release", released_for=following["_auth_context"])
            assert refused["type"] == "prompt.error" and refused["error_code"] == "thread_assets_disabled", refused
            assert disk_rows(notify) == before
            await only_open(notify, old, plans["list_card"])
            assert (await rpc(h, "setting.set", name=thread_tags.ASSET_WRITES, value="on"))["value"] == "on"
            released = await notify._prompt_publish(copy.deepcopy(frozen), "release", released_for=following["_auth_context"])
            assert released["type"] == ASK + ".ok", released

    _run(tmp_path, journey)
