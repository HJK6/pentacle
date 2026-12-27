"""Delegation, replies and returns through the production strict dispatch and ledger."""
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from assistant_lane_rulings import AssistantLaneRulings
from test_assistant_owed import ASSISTANT, ROOT, auth, reply
from test_thread_brief import OPERATOR
from test_thread_leads import NEXT, binding, close, seat
from test_thread_publish_tags import prepare_ledger, require_tags, run
from test_thread_registry import BASE, command, configure, opened, tag, timeline

MODE = "thread.lead.publish.mode"
DELIVERY = "thread.delivery.lead.mode"
ENFORCE = "thread.first_reply_enforcement"


async def setting(h, name, value):
    await h.ledger.request("setting.set", dict(name=name, value=value), OPERATOR)


async def prepare(h, *, commit=True):
    await configure(h)
    await require_tags(h)
    await setting(h, ENFORCE, "on")
    await setting(h, DELIVERY, "on")
    await setting(h, MODE, "reply")
    h.thread = await opened(h, "Inbox")
    h.lead = await seat(h)
    await command(h, "lead.set", h.thread, stream=h.lead["stream_id"])
    h.service = AssistantLaneRulings(SimpleNamespace(store=h.store, assistant_composite=h.composite, broadcast=None))
    h.route_a = await h.route("a")
    h.dispatch = h.route_a["dispatch_id"]
    h.request = dict(dispatch_id=h.dispatch, request_id="classify:" + h.dispatch, _auth_context=auth(h),
                     inputs={"a": {"tags": ["thread:" + h.thread]}})
    h.landed = datetime.fromisoformat(json.loads(h.route_a["route_json"])["timings"]["landed_at"]).timestamp()
    if commit:
        return await classify(h)


async def classify(h, **kwargs):
    return await h.composite.classify(h.request | kwargs, actor_stream_id=ROOT)


async def pending(h):
    return await h.composite.pending_replies(dict(dispatch_id=h.dispatch, _auth_context=auth(h)), actor_stream_id=ROOT)


async def notices(h, kind):
    return await h.store.submit(lambda c: [dict(row) for row in c.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind=?", (kind,))])


async def tick(h, age=1):
    with patch("assistant_lane_rulings.time.time", return_value=h.landed + age):
        await h.service.tick(periodic=True)


async def answer(h, state="final", text="Here is my answer.", identity="a", caller=None):
    return await h.ledger.request("thread.reply", dict(message_id=identity, state=state, message=text), caller or h.lead)


def test_classification_delegates_and_replays_without_an_assistant_turn(tmp_path):
    async def body(h):
        result = await prepare(h)
        assert result["status"] == "committed" and result["receipt"]["members"] == ["a"]
        assert result["pass"]["members"] == [] and result["pass"]["classification"] == {}
        assert result["pass"]["reply_sets"] == []
        assert result["delegated"] == [dict(message_id="a", thread_id=h.thread, lead=binding(h.lead))]
        replay = await classify(h)
        assert replay["status"] == "replayed" and replay["pass"] == result["pass"]
        assert replay["delegated"] == result["delegated"]
        view = await pending(h)
        assert view["pending_inputs"] == [] and view["unfinished_pass"] is None and "classify_command" not in view
        await h.dispatch_user(h.route_a, "received")
        await h.ingest("ASSIST_TEXT", "done", "turn-end", final=True)
        assert not await notices(h, "dispatch_no_reply") and not await h.answers()
        await tick(h, 300)
        assert "delegated" not in await classify(h)
    run(tmp_path, body)


def test_later_input_does_not_batch_or_classify_a_delegation(tmp_path):
    async def body(h):
        await prepare(h)
        b = await h.route("b")
        assert not b["batched_into_dispatch_id"]
        req = dict(dispatch_id=b["dispatch_id"], request_id="classify:" + b["dispatch_id"])
        inputs = {"b": {"tags": ["issue"]}}
        stale = await classify(h, **req, inputs=inputs | h.request["inputs"])
        assert stale["status"] == "coverage_mismatch" and stale["stale"] == ["a"]
        assert (await classify(h, **req, inputs=inputs))["status"] == "committed"
        assert len(await notices(h, "thread_delivery")) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("first", ["lead", "assistant", "return"])
def test_publication_order(tmp_path, first):
    async def body(h):
        await prepare(h)
        if first == "return":
            await tick(h, 300)
            with pytest.raises(ValueError, match="thread_reply_returned"):
                await answer(h)
            assert not await h.publications(h.dispatch)
            return
        if first == "lead":
            await answer(h)
        with pytest.raises(ValueError, match="thread_lead_holds_reply"):
            await h.composite.publish(reply(h, h.route_a, owes="none"), actor_stream_id=ROOT)
        if first == "assistant":
            await answer(h)
        await tick(h, 301)
        assert not await notices(h, "thread_lead_return")
        assert len(await h.publications(h.dispatch)) == 1
    run(tmp_path, body)


def test_copy_and_silent_return(tmp_path):
    async def body(h):
        await prepare(h)
        copy, = await notices(h, "thread_delivery")
        assert "You answer this message. Acknowledge or answer within 60 seconds of receiving it." in copy["body"]
        for flag in ("--ack", "--final"):
            assert "agent-orch thread-ledger thread reply a " + flag in copy["body"]
        await tick(h, 299)
        assert not await notices(h, "thread_lead_return")
        await tick(h, 300)
        notice, = await notices(h, "thread_lead_return")
        assert notice["notice_id"] == "thread_lead_return:" + h.dispatch and "lead_silent" in notice["body"]
        assert "pending-replies" in notice["body"]
        view = await pending(h)
        assert view["pending_inputs"] == ["a"] and "classify:" + h.dispatch + ":returned" in view["classify_command"]
    run(tmp_path, body)


async def decision(h):
    return await h.store.submit(lambda c: dict(c.execute(
        "SELECT * FROM v2_thread_lead_deliveries WHERE stream_id=? AND message_id='a'", (ASSISTANT,)).fetchone()))


async def assistant(h, *, ack=False, route=None, **args):
    msg = reply(h, route or h.route_a)
    if ack:
        msg.update(request_id=msg["request_id"] + ":ack", publish_kind="status", response_state="acknowledged")
    else:
        msg.update(owes="none")
    return await h.composite.publish(msg | args, actor_stream_id=ROOT)


async def strict(h, enabled):
    await h.store.put("assistant.strict_publication.enabled", "on" if enabled else "off")


async def remove_thread(h):
    await h.ledger.request("tag.remove", {"subject": "operator_message:a", "tag": "thread:" + h.thread,
                                          "none_reason": "Wrong thread"}, OPERATOR)


async def mutate(h, change):
    if change == "kind_off":
        await configure(h, BASE)
    elif change in {"mode_off", "off"}:
        await setting(h, MODE, "post" if change == "mode_off" else "off")
    elif change == "strict_off":
        await strict(h, False)
    elif change == "retagged":
        await remove_thread(h)
    elif change == "other":
        h.other_thread = await opened(h, "New")
        await tag(h, "a", h.other_thread)
        await tag(h, "a", h.thread, "remove")
    elif change == "replace":
        h.next = await seat(h, NEXT)
        await command(h, "lead.set", h.thread, stream=NEXT)
    elif change == "close":
        await close(h, h.lead)
    elif change == "failed":
        await h.composite.target_closed(ROOT, h.generation)
    elif change == "return":
        await tick(h, 300)
    elif change == "conflict":
        await answer(h, "acknowledged", "Earlier reply")
    elif change:
        await command(h, change, h.thread)


@pytest.mark.parametrize("ack", [False, True])
@pytest.mark.parametrize("change,reason", [
    ("kind_off", "kind_off"), ("mode_off", "mode_off"), ("off", "mode_off"), ("strict_off", "strict_off"),
    ("retagged", "retagged"), ("other", "retagged"), ("park", "thread_not_open"),
    ("finish", "thread_not_open"), ("lead.clear", "no_lead"), ("close", "no_lead"),
])
def test_return_reasons_with_and_without_acknowledgement(tmp_path, change, reason, ack):
    async def body(h):
        await prepare(h)
        original, = await notices(h, "thread_delivery")
        assert original["notice_id"].startswith("thread-lead:")
        if ack:
            await answer(h, "acknowledged")
            await tick(h, 500)
            assert not await notices(h, "thread_lead_return")
        await mutate(h, change)
        if change == "mode_off":
            await command(h, "lead.clear", h.thread)
        if change in {"retagged", "other"}:
            with pytest.raises(ValueError, match="thread_reply_retagged"):
                await answer(h)
        with pytest.raises(ValueError, match="thread_lead_holds_reply"):
            await assistant(h)
        await tick(h, 600 if change == "park" else 2)
        await tick(h, 601)
        notice, = await notices(h, "thread_lead_return")
        assert reason in notice["body"] and ("Lead acknowledged: yes" in notice["body"]) == ack
        assert ("pending-replies" in notice["body"]) != ack
        assert ("--response-state final" in notice["body"]) == ack
        assert "--response-state acknowledged" not in notice["body"]
        returned, = await h.store.submit(lambda c: list(c.execute("SELECT * FROM v2_thread_lead_returns")))
        assert (returned["reason"], bool(returned["acknowledged"])) == (reason, ack)
        view = await pending(h)
        if ack:
            assert view["pending_inputs"] == [] and not view["finals_open_passes"]
            if change == "kind_off":
                with pytest.raises(ValueError, match="assistant_publish_tags_invalid"):
                    await assistant(h, tags=["thread:" + h.thread])
            await assistant(h, tags=["issue"])
        else:
            assert view["pending_inputs"] == ["a"]
            key = view["classify_command"].split("--request-id ")[1].split()[0]
            if change == "kind_off":
                with pytest.raises(ValueError, match="assistant_classify_tags_invalid"):
                    await classify(h, request_id=key)
                choice = {"tags": ["none"], "none_reason": "No eligible place"}
            else:
                choice = {"tags": ["issue"]}
            result = await classify(h, request_id=key, inputs={"a": choice})
            assert result["status"] == "committed" and "delegated" not in result
            await assistant(h, reply_set=result["pass"]["reply_sets"][0]["digest"])
        notice, = await notices(h, "thread_lead_return")
        assert notice["terminal_reason"] == "reply_received" and notice["delivered_at"] is None
        ids = [row["notice_id"] for row in await notices(h, "thread_delivery")]
        assert ids.count(original["notice_id"]) == 1
        if change in {"mode_off", "other", "lead.clear", "close"}:
            missing = h.other_thread if change == "other" else h.thread
            alert, = [key for key in ids if key != original["notice_id"]]
            assert alert.startswith(f"thread-help:assignment:{missing}:")
        else:
            assert ids == [original["notice_id"]]
    run(tmp_path, body)


@pytest.mark.parametrize("change,code", [
    ("kind_off", "thread_disabled"), ("mode_off", "thread_lead_publish_off"), ("off", "thread_lead_publish_off"),
    ("strict_off", "thread_lead_publish_off"), ("replace", "thread_lead_unverified"),
    ("lead.clear", "thread_lead_unverified"), ("close", "thread_lead_unverified"),
    ("park", "thread_lead_unverified"), ("return", "thread_reply_returned: lead_silent"),
    ("failed", "thread_reply_route_failed"), ("retagged", "thread_reply_retagged"),
    ("conflict", "thread_reply_conflict"), (None, None),
])
def test_reply_rechecks_at_begin(tmp_path, monkeypatch, change, code):
    async def body(h):
        await prepare(h)
        write = h.ledger.write

        async def race(operation):
            monkeypatch.setattr(h.ledger, "write", write)
            await mutate(h, change)
            h.before = await h.publications(h.dispatch)
            return await write(operation)
        monkeypatch.setattr(h.ledger, "write", race)
        if not code:
            assert not (await answer(h))["duplicate"]
            return
        with pytest.raises(ValueError, match=code):
            await answer(h, "acknowledged")
        assert await h.publications(h.dispatch) == h.before
        if change in ("mode_off", "strict_off"):
            if change == "strict_off":
                await strict(h, True)
                monkeypatch.setattr(h.ledger, "write", race)
            with pytest.raises(ValueError, match=code):
                await answer(h)
            with pytest.raises(ValueError, match="thread_lead_holds_reply"):
                await assistant(h)
            await setting(h, MODE, "reply")
            await strict(h, True)
            assert not (await answer(h))["duplicate"]
            await tick(h)
            assert not await notices(h, "thread_lead_return")
        if change == "failed":
            await tick(h, 301)
            assert not await notices(h, "thread_lead_return")
            assert not (await command(h, "show", h.thread))["held"]
    run(tmp_path, body)


def test_acknowledged_return_assistant_only_owes_final(tmp_path):
    async def body(h):
        await prepare(h)
        await answer(h, "acknowledged")
        await setting(h, MODE, "post")
        await tick(h)
        await setting(h, MODE, "reply")
        await mutate(h, "replace")
        with pytest.raises(ValueError, match="thread_reply_returned: mode_off"):
            await answer(h, caller=h.next)
        with pytest.raises(ValueError, match="assistant_publication_idempotency_conflict"):
            await assistant(h, ack=True)
        with pytest.raises(ValueError, match="assistant_publish_reply_uncovered"):
            await assistant(h, ack=True, request_id="fresh")
        with pytest.raises(ValueError, match="assistant_publish_tags_required"):
            await assistant(h)
        shown = await command(h, "show", h.thread)
        returned, = shown["returned"]
        assert not shown["held"] and returned["acknowledged"] and returned["reason"] == "mode_off"
        await assistant(h, tags=["idea"])
        with pytest.raises(ValueError, match="assistant_publication_idempotency_conflict"):
            await assistant(h, ack=True, request_id="publish:" + h.dispatch)
        assert len(await h.publications(h.dispatch)) == 2
        assert not (await command(h, "show", h.thread))["returned"]
        episodes = (await h.ledger.request("tags", {"subject": "operator_message:a"}, OPERATOR))["episodes"]
        assert len(episodes) == 1 and episodes[0]["target_id"] == h.thread
    run(tmp_path, body)


def test_tag_and_notification_rollbacks(tmp_path, monkeypatch):
    import thread_lead_publish
    import thread_leads
    import thread_reply_duty
    import thread_tags
    from unittest.mock import AsyncMock

    async def body(h):
        await prepare(h)
        h.composite.broadcast = AsyncMock()
        h.composite.reply_push = AsyncMock()
        before = await timeline(h, h.thread)
        check = thread_leads.lead_may_read
        record = thread_lead_publish._record_publication_conn

        def checking(conn, *args):
            assert conn.in_transaction
            h.writer = conn
            return check(conn, *args)

        def recording(conn, **args):
            assert conn is h.writer and conn.in_transaction
            return record(conn, **args)

        def fail(conn, *args, **kwargs):
            assert conn is h.writer and conn.in_transaction
            assert conn.execute("SELECT COUNT(*) FROM v2_assistant_composite_publications").fetchone()[0] == 1
            raise RuntimeError("tag filing failed")
        with monkeypatch.context() as scoped:
            scoped.setattr(thread_leads, "lead_may_read", checking)
            scoped.setattr(thread_lead_publish, "_record_publication_conn", recording)
            scoped.setattr(thread_tags, "add_tags", fail)
            with pytest.raises(RuntimeError, match="tag filing failed"):
                await answer(h)
        assert await timeline(h, h.thread) == before and not await h.publications(h.dispatch)
        assert not await h.answers()
        h.composite.broadcast.assert_not_awaited()
        h.composite.reply_push.assert_not_awaited()
        with patch.object(thread_reply_duty, "_notify", side_effect=RuntimeError("queue failure")) as notify:
            await tick(h, 300)
            notify.assert_called_once()
        assert not await notices(h, "thread_lead_return")
        route = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity="a")
        assert json.loads(route["route_json"])["turn_reply"] == "held"
        assert (await command(h, "show", h.thread))["held"]
        await tick(h, 301)
        assert len(await notices(h, "thread_lead_return")) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("ack", [False, True])
def test_return_rechecks_after_selection(tmp_path, monkeypatch, ack):
    async def body(h):
        await prepare(h)
        if not ack:
            await setting(h, MODE, "post")
        write = h.ledger.write

        async def before_return(operation):
            monkeypatch.setattr(h.ledger, "write", write)
            await setting(h, MODE, "reply")
            await answer(h, "acknowledged" if ack else "final")
            return await write(operation)

        monkeypatch.setattr(h.ledger, "write", before_return)
        await tick(h, 300 if ack else 1)
        assert len(await h.publications(h.dispatch)) == 1
        assert not await notices(h, "thread_lead_return")
    run(tmp_path, body)


def test_mixed_pass_leads_answer_independently(tmp_path):
    async def body(h):
        await prepare(h, commit=False)
        other = await opened(h, "Two")
        another = await seat(h, NEXT)
        await command(h, "lead.set", other, stream=NEXT)
        await h.route("b")
        await h.route("c")
        plain = await h.route("plain")
        inputs = h.request["inputs"] | {"b": {"tags": ["thread:" + h.thread]}, "c": {"tags": ["thread:" + other]},
                                       "plain": {"tags": ["none"], "none_reason": "No suitable target"}}
        result = await classify(h, inputs=inputs)
        assert result["pass"]["members"] == ["plain"] and len(result["delegated"]) == 3
        await answer(h, "acknowledged")
        for reader in [h.lead, OPERATOR]:
            shown = await command(h, "show", h.thread, caller=reader)
            a, b = shown["held"]
            assert a["message_id"] == "a" and a["acknowledged"] and "return_at" not in a
            assert b["message_id"] == "b" and not b["acknowledged"] and b["return_at"]
            assert shown["delivery"]["copy"]["state"] == "queued"
            assert all(item[k] in shown["text"] for item in (a, b)
                       for k in ("instruction", "ack_command", "final_command"))
        group, = result["pass"]["reply_sets"]
        assert group["members"] == ["plain"]
        with pytest.raises(ValueError, match="thread_lead_holds_reply"):
            await assistant(h, route=plain, reply_set=group["digest"], reply_subset=["plain", "a"])
        with pytest.raises(ValueError, match="thread_lead_unverified"):
            await answer(h, caller=another)
        with pytest.raises(ValueError, match="assistant_classify_correction_member_unknown"):
            await classify(h, correct=True, expected_revision=1)
        await answer(h, identity="b")
        await answer(h, identity="c", caller=another)
        await answer(h)
        assert (await pending(h))["unfinished_pass"]["remaining"] == ["plain"]
        await assistant(h, route=plain, reply_set=group["digest"])
        assert (await pending(h))["unfinished_pass"] is None
    run(tmp_path, body)


async def traced_turn(h, identity):
    """Capture the writer transaction without patching the turn or ledger."""
    statements = []
    await h.store.submit(lambda c: c.set_trace_callback(statements.append))
    try:
        await h.ingest("ASSIST_TEXT", "done", identity, final=True)
    finally:
        await h.store.submit(lambda c: c.set_trace_callback(None))
    index = next(i for i, sql in enumerate(statements) if "INSERT OR IGNORE INTO session_event_tail" in sql)
    begin = max(i for i in range(index) if statements[i].startswith("BEGIN"))
    transaction = statements[begin:statements.index("COMMIT", index)]
    assert not any("v2_thread_lead_" in sql for sql in transaction)
    return transaction


@pytest.mark.parametrize("strict_on", [False, True])
def test_turn_end_passes_over_delegated_input(tmp_path, strict_on):
    async def body(h):
        await prepare(h)
        plain = await h.route("plain")
        await strict(h, strict_on)
        await h.dispatch_user(plain, "plain-turn")
        await h.dispatch_user(h.route_a, "delegated-turn")
        transaction = await traced_turn(h, "end")
        assert not any("UPDATE v2_outbound_notices" in sql for sql in transaction)
        assert not await h.publications(h.dispatch)
        if strict_on:
            notice, = await notices(h, "dispatch_no_reply")
            assert notice["notice_id"] == "dispatch_no_reply:" + plain["dispatch_id"]
        else:
            publication, = await h.publications(plain["dispatch_id"])
            assert publication["publication_key"] == "turnfinal:" + plain["dispatch_id"]
            await tick(h)
            notice, = await notices(h, "thread_lead_return")
            assert "strict_off" in notice["body"]
    run(tmp_path, body)


def test_stored_hold_survives_unavailability_and_heartbeat_skips_it(tmp_path):
    from desk_heartbeat import DeskHeartbeat

    async def body(h):
        await prepare(h)
        beat = DeskHeartbeat(h.service.server)
        desk = await h.store.fetch_session(*ROOT.split(":"))
        desk["stream_id"] = ROOT
        assert not await h.store.submit(lambda c: beat.pending_dispatch(c, desk))
        with patch("thread_tags.initialize", side_effect=RuntimeError("unavailable")):
            await prepare_ledger(h)
        assert not h.ledger.available
        await tick(h, 301)
        with pytest.raises(ValueError, match="thread_ledger_unavailable"):
            await answer(h)
        with pytest.raises(ValueError, match="thread_lead_holds_reply"):
            await assistant(h)
        assert not await notices(h, "thread_lead_return")
        await prepare_ledger(h)
        await tick(h, 302)
        assert (await h.store.submit(lambda c: beat.pending_dispatch(c, desk)))["id"] == h.dispatch
        assert len(await notices(h, "thread_lead_return")) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("ack", [True, False])
def test_grouped_publish_cannot_sneak_in_a_held_member(tmp_path, ack):
    async def body(h):
        await prepare(h)
        if ack:
            await answer(h, "acknowledged")
        await setting(h, ENFORCE, "off")
        ordinary = await h.route("b")
        assert not ordinary["batched_into_dispatch_id"]
        second = await h.route("c")
        with pytest.raises(ValueError, match="thread_lead_holds_reply"):
            await assistant(h, ack=ack, route=ordinary, tags=["issue"], reply_to_message_ids=["b", "a"])
        assert not await h.publications(ordinary["dispatch_id"])
        await assistant(h, ack=ack, route=ordinary, tags=["issue"], reply_to_message_ids=["b", "c"])
        assert len(await h.publications(second["dispatch_id"])) == 1
        await answer(h)
        for state in (True, False):
            with pytest.raises(ValueError, match="thread_lead_holds_reply"):
                await assistant(h, ack=state)
    run(tmp_path, body)


def test_switch_and_retry_across_replacement(tmp_path):
    from test_assistant_owed import note

    async def body(h):
        await prepare(h)
        await command(h, "post", h.thread, caller=h.lead, key="milestone", message="Progress")
        await answer(h, "acknowledged")
        await mutate(h, "replace")
        with pytest.raises(ValueError, match="thread_lead_unverified"):
            await answer(h, "acknowledged")
        with pytest.raises(ValueError, match="thread_reply_conflict"):
            await answer(h, "acknowledged", caller=h.next)
        await answer(h, caller=h.next)
        assert not (await command(h, "show", h.thread))["held"]
        await close(h, h.next)
        reopened = await seat(h, NEXT)
        with pytest.raises(ValueError, match="thread_lead_unverified"):
            await answer(h, caller=reopened)
        await command(h, "lead.set", h.thread, stream=NEXT)
        with pytest.raises(ValueError, match="thread_reply_conflict"):
            await answer(h, caller=reopened)
        await h.composite.publish(note(h, "note", ref="message:a", tags=["issue"]) |
                                  {"message": "Here is my answer."}, actor_stream_id=ROOT)
        assert len(await h.publications(h.dispatch)) == 2
    run(tmp_path, body)


def test_no_ack_after_final_and_queued_copy_show(tmp_path):
    async def body(h):
        await prepare(h)
        shown = await command(h, "show", h.thread, caller=h.lead)
        assert shown["delivery"]["duty"] == "lead" and shown["delivery"]["copy"]["state"] == "queued"
        held, = shown["held"]
        assert (await command(h, "show", h.thread))["held"][0]["message_id"] == held["message_id"]
        assert set(held) == {"message_id", "age_s", "acknowledged", "instruction", "return_at",
                             "ack_command", "final_command"}
        assert held["message_id"] == "a" and held["age_s"] >= 0 and not held["acknowledged"]
        assert "within 60 seconds of receiving it" in held["instruction"]
        assert datetime.fromisoformat(held["return_at"]).timestamp() == h.landed + 300
        assert all(held[k] in shown["text"] for k in ("instruction", "ack_command", "final_command", "return_at"))
        await answer(h)
        with pytest.raises(ValueError, match="thread_reply_already_answered"):
            await answer(h, "acknowledged")
        assert not (await command(h, "show", h.thread))["held"]
    run(tmp_path, body)


@pytest.mark.parametrize("case,reason", [
    ("post", "mode"), ("off", "mode"), ("deferred", "not_classified"), ("tag", "not_classified"),
    ("publish", "not_classified"), ("unenforced", "not_enforced"), ("permissive", "not_enforced"),
    ("noticed", "already_handled"), ("status", "already_handled"), ("late", "late"),
    ("unknown_time", "late"), ("just_in_time", None),
])
def test_admission_requires_all_five_conditions(tmp_path, monkeypatch, case, reason):
    monkeypatch.delenv("PENTACLE_ASSISTANT_COMPOSITE_TITLE", raising=False)
    from store_routing import _record_publication_conn

    async def body(h):
        await prepare(h, commit=False)
        if case in ("post", "off"):
            await setting(h, MODE, case)
        elif case == "deferred":
            h.ledger.available = False
        elif case == "tag":
            await tag(h, "a", h.thread)
        elif case == "publish":
            await setting(h, ENFORCE, "off")
            await assistant(h, ack=True, tags=["thread:" + h.thread])
        elif case == "unenforced":
            await setting(h, ENFORCE, "off")
        elif case == "permissive":
            await strict(h, False)
        elif case == "noticed":
            await h.dispatch_user(h.route_a, "received")
            await h.ingest("ASSIST_TEXT", "done", "turn-end", final=True)
            assert await notices(h, "dispatch_no_reply")
        elif case == "status":
            def status(c):
                with c:
                    _record_publication_conn(c, stream_id=ASSISTANT, publication_key="status", dispatch_id=h.dispatch,
                        reply_to_message_id="a", reply_to_question_id=None, publish_kind="status",
                        attachment_ids=[], evidence_refs=[], canonical_payload={"publish_kind": "status"},
                        event={"stream_id": ASSISTANT, "kind": "ASSIST_TEXT", "text": "Working"})
            await h.store.submit(status)
        elif case == "unknown_time":
            def corrupt(c):
                with c:
                    c.execute("""UPDATE v2_assistant_composite_routes SET route_json=json_set(
                        route_json,'$.timings.landed_at','unreadable') WHERE dispatch_id=?""", (h.dispatch,))
            await h.store.submit(corrupt)
        if case != "publish":
            age = {"just_in_time": 119, "late": 120}.get(case, 2)
            with patch("thread_reply_duty.time.time", return_value=h.landed + age):
                result = await classify(h)
            assert result["status"] == "committed"
            assert result["pass"]["members"] == (["a"] if reason else [])
        if case == "deferred":
            h.ledger.available = True
            await h.ledger.reconcile_deferred_tag_filing(stream_id=ASSISTANT)
        row = await decision(h)
        show = await command(h, "show", h.thread)
        assert row["duty"] == show["delivery"]["duty"] == ("assistant" if reason else "lead")
        assert row["duty_reason"] == reason
        copy, = await notices(h, "thread_delivery")
        assert ("The assistant answers this message." in copy["body"]) == bool(reason)
        if not reason:
            return
        assert show["delivery"]["duty_reason"] == reason
        await setting(h, MODE, "reply")
        await strict(h, True)
        with pytest.raises(ValueError, match="thread_reply_not_delegated"):
            await answer(h)
        if case == "publish":
            await assistant(h, tags=["issue"])
        else:
            await assistant(h, reply_set=result["pass"]["reply_sets"][0]["digest"])
        assert len(await notices(h, "thread_delivery")) == 1
    run(tmp_path, body)


def test_return_during_another_pass_queues_later_arrivals(tmp_path):
    async def body(h):
        await prepare(h, commit=False)
        await h.route("b")
        inputs = h.request["inputs"] | {"b": h.request["inputs"]["a"]}
        assert len((await classify(h, inputs=inputs))["delegated"]) == 2
        newer = await h.route("c")
        third = await classify(h, inputs={"c": {"tags": ["issue"]}}, request_id="third",
                               dispatch_id=newer["dispatch_id"])
        await setting(h, MODE, "off")
        await tick(h)
        assert (await pending(h))["later_arrivals"] == ["a", "b"]
        await setting(h, MODE, "reply")
        await mutate(h, "replace")
        with pytest.raises(ValueError, match="thread_reply_returned: mode_off"):
            await answer(h, caller=h.next)
        await tick(h, 400)
        shown = await command(h, "show", h.thread, caller=h.next)
        assert not shown["held"] and [i["message_id"] for i in shown["returned"]] == ["a", "b"]
        assert all(i["reason"] == "mode_off" and i["returned_at"] and not i["acknowledged"]
                   for i in shown["returned"])
        assert (await classify(h, inputs=inputs, request_id="retry"))["status"] == "superseded"
        await assistant(h, route=newer, reply_set=third["pass"]["reply_sets"][0]["digest"])
        key = (await pending(h))["classify_command"].split("--request-id ")[1].split()[0]
        result = await classify(h, request_id=key, inputs=inputs)
        group, = result["pass"]["reply_sets"]
        assert group["members"] == ["a", "b"]
        await assistant(h, reply_set=group["digest"])
        returns = await notices(h, "thread_lead_return")
        assert len(returns) == 2 and all(r["terminal_reason"] == "reply_received" for r in returns)
        assert not (await command(h, "show", h.thread))["returned"]
    run(tmp_path, body)


@pytest.mark.parametrize("order", ["ack_first", "turn_first", "strict_off"])
def test_turn_end_during_delegation(tmp_path, order):
    async def body(h):
        await prepare(h)
        if order == "ack_first":
            await answer(h, "acknowledged")
        if order == "strict_off":
            await strict(h, False)
        await h.dispatch_user(h.route_a, "turn")
        await h.ingest("ASSIST_TEXT", "done", "end", final=True)
        assert not await notices(h, "dispatch_no_reply")
        if order == "turn_first":
            await answer(h, "acknowledged")
        if order == "strict_off":
            assert not await h.publications(h.dispatch)
            for state in ("acknowledged", "final"):
                with pytest.raises(ValueError, match="thread_lead_publish_off"):
                    await answer(h, state)
            await tick(h)
            notice, = await notices(h, "thread_lead_return")
            assert "strict_off" in notice["body"] and not notice["terminal_at"]
            await h.dispatch_user(h.route_a, "again")
            await h.ingest("ASSIST_TEXT", "answer", "end2", final=True)
            publication, = await h.publications(h.dispatch)
            assert publication["publication_key"] == "turnfinal:" + h.dispatch
            notice, = await notices(h, "thread_lead_return")
            assert json.loads(publication["canonical_payload_json"])["response_state"] == "acknowledged"
            assert not notice["terminal_at"]
        else:
            assert len(await h.publications(h.dispatch)) == 1
            await tick(h, 300)
            assert not await notices(h, "thread_lead_return")
    run(tmp_path, body)


@pytest.mark.parametrize("configured,expected", [("  Compass  ", "Compass"), (None, "The assistant"), (" ", "The assistant")])
@pytest.mark.parametrize("delegated", [False, True])
def test_copy_names_the_configured_assistant(tmp_path, monkeypatch, configured, expected, delegated):
    if configured is None:
        monkeypatch.delenv("PENTACLE_ASSISTANT_COMPOSITE_TITLE", raising=False)
    else:
        monkeypatch.setenv("PENTACLE_ASSISTANT_COMPOSITE_TITLE", configured)

    async def body(h):
        await prepare(h, commit=False)
        if not delegated:
            await setting(h, MODE, "post")
        await classify(h)
        copy, = await notices(h, "thread_delivery")
        show = await command(h, "show", h.thread)
        if delegated:
            deadline = show["held"][0]["return_at"]
            assert all(f"{expected} takes over at {deadline}" in text for text in (show["text"], copy["body"]))
        else:
            assert show["delivery"]["duty"] == "assistant"
            assert f"{expected} answers this message." in copy["body"]
    run(tmp_path, body)


@pytest.mark.parametrize("prior", ["pending", "delivered", "ended"])
def test_only_custody_writes_control_turn_disposition(tmp_path, prior):
    async def refresh(h, route, payload):
        current = await h.store.update_assistant_composite_route(
            route["route_id"], routing_state="resolved", route_payload=payload)
        return json.loads(current["route_json"])

    async def body(h):
        await prepare(h, commit=False)
        other = await h.route("other")
        inputs = h.request["inputs"] | {"other": h.request["inputs"]["a"]}
        assert len((await classify(h, inputs=inputs))["delegated"]) == 2
        plain = await h.route("plain")
        forged = dict(json.loads(plain["route_json"]), turn_reply="held")
        assert "turn_reply" not in await refresh(h, plain, forged)
        stale = await refresh(h, h.route_a, dict(json.loads(h.route_a["route_json"]), turn_reply="returned"))
        assert stale["turn_reply"] == "held"
        await setting(h, MODE, "off")
        await tick(h)
        target = "thread_lead_return:" + h.dispatch
        sibling = "thread_lead_return:" + other["dispatch_id"]

        def prior_state(conn):
            with conn:
                if prior == "delivered":
                    conn.execute("UPDATE v2_outbound_notices SET delivered_at=created_at WHERE notice_id=?", (target,))
                elif prior == "ended":
                    conn.execute("UPDATE v2_outbound_notices SET terminal_at=created_at,terminal_reason='expired' "
                                 "WHERE notice_id=?", (target,))

        await h.store.submit(prior_state)
        before = {n["notice_id"]: n for n in await notices(h, "thread_lead_return")}
        assert set(before) == {target, sibling}
        assert (await refresh(h, h.route_a, stale))["turn_reply"] == "returned"
        await h.dispatch_user(h.route_a, "after-return")
        await traced_turn(h, "strict-end")
        assert not await notices(h, "dispatch_no_reply")
        await strict(h, False)
        await h.dispatch_user(h.route_a, "direct")
        transaction = await traced_turn(h, "direct-end")
        assert any("INSERT INTO v2_assistant_composite_publications" in sql for sql in transaction)
        # A mirrored turn is only an acknowledgment. Preserve both identities
        # and every delivery disposition until an explicit final.
        after = {n["notice_id"]: n for n in await notices(h, "thread_lead_return")}
        assert after == before
    run(tmp_path, body)
