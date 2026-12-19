"""First tags, original routing and queue evidence through the daemon's SQLite writer."""
import json

import pytest

from test_assistant_owed import ASSISTANT, ROOT, auth, reply
from test_thread_brief import OPERATOR
from test_thread_leads import NEXT, OTHER, close, seat
from test_thread_publish_tags import prepare_ledger, run
from test_thread_registry import BASE, UNKNOWN, command, configure, opened, tag, timeline

MODE = "thread.delivery.lead.mode"


async def mode(h, value):
    await h.ledger.request("setting.set", {"name": MODE, "value": value}, OPERATOR)


async def setup(h, value="on"):
    await configure(h)
    h.thread = await opened(h, "A")
    h.lead = await seat(h)
    await command(h, "lead.set", h.thread, stream=OTHER)
    await mode(h, value)


async def classify(h, route, targets, **kwargs):
    request = {"request_id": "classify-" + route["input_identity"], "dispatch_id": route["dispatch_id"],
               "_auth_context": auth(h), "inputs": {route["input_identity"]: {"tags": targets}}}
    return await h.composite.classify(request | kwargs, actor_stream_id=ROOT)


async def records(h):
    return await h.store.submit(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM v2_thread_lead_deliveries ORDER BY rowid")])


async def copies(h):
    return await h.store.submit(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind='thread_delivery' ORDER BY rowid")])


async def latest(h, thread=None):
    return (await command(h, "show", thread or h.thread))["delivery"]


def test_first_classification_is_insert_only(tmp_path):
    async def body(h):
        await setup(h)
        route = await h.route("first")
        targets = ["thread:" + h.thread]
        result = await classify(h, route, targets)
        assert result["status"] == "committed"
        decision, = await records(h)
        notice, = await copies(h)
        assert decision["notice_id"] == notice["notice_id"]
        assert decision["lead_stream_id"] == notice["recipient_stream_id"] == OTHER
        assert decision["lead_generation"] == h.lead["session_generation"]
        assert (await latest(h))["copy"]["state"] == "queued"
        await classify(h, route, targets)
        await tag(h, "first", h.thread)
        await h.ledger.request("rebuild", {}, OPERATOR)
        assert await records(h) == [decision]
        assert await copies(h) == [notice]
    run(tmp_path, body)


async def publish(h, route, targets=None, *, ack=False, **extra):
    msg = reply(h, route, **extra)
    if targets:
        msg["tags"] = targets
    if ack:
        msg.update(request_id=msg["request_id"] + ":ack", publish_kind="status", response_state="acknowledged")
    return await h.composite.publish(msg, actor_stream_id=ROOT)


async def recover(h):
    h.ledger.available = True
    return await h.ledger.reconcile_deferred_tag_filing(stream_id=ASSISTANT)


async def second(h):
    other = await opened(h, "B")
    await seat(h, NEXT)
    await command(h, "lead.set", other, stream=NEXT)
    return other


@pytest.mark.parametrize("initial", ["ab", "ba", "idea", "none", "a"])
@pytest.mark.parametrize("method", ["correct", "tag"])
def test_only_the_first_set_counts(tmp_path, initial, method):
    async def body(h):
        await setup(h)
        other = await second(h)
        route = await h.route("input")
        a, b = "thread:" + h.thread, "thread:" + other
        targets = {"a": [a], "ab": [a, b], "ba": [b, a], "idea": ["idea"], "none": ["none"]}
        args = {"inputs": {"input": {"tags": ["none"], "none_reason": "No work"}}} if initial == "none" else {}
        await classify(h, route, targets[initial], **args)
        before = await records(h), await copies(h)
        if initial == "a":
            assert [r["recipient_stream_id"] for r in before[1]] == [OTHER]
        else:
            assert before == ([], [])
        if method == "correct":
            await classify(h, route, [b if initial == "a" else a], correct=True, expected_revision=1)
        elif initial == "a":
            await tag(h, "input", other)
            await tag(h, "input", h.thread, "remove")
        elif initial in {"ab", "ba"}:
            await tag(h, "input", other, "remove")
        else:
            await tag(h, "input", h.thread)
        assert (await records(h), await copies(h)) == before
        for thread in (h.thread, other):
            items = await timeline(h, thread, kind="operator_message")
            assert bool(items) == (thread == (other if initial == "a" else h.thread))
    run(tmp_path, body)


@pytest.mark.parametrize("case,reason", [
    ("voice", "not_ordinary"), ("unknown", "thread_unregistered"), ("parked", "thread_not_open"),
    ("vacant", "no_lead"), ("closed", "lead_not_live"), ("stale", "lead_not_live"),
    ("final", "already_answered"), ("missing", "no_row"), ("ack", None),
])
def test_ordered_reasons_and_show(tmp_path, case, reason):
    async def body(h):
        await setup(h)
        route = await h.route("input")
        if case == "voice":
            def voice(c):
                with c:
                    c.execute("""UPDATE v2_assistant_composite_routes
                        SET route_json=json_set(route_json,'$.input_meta.voice.context_v1',1)""")
            await h.store.submit(voice)
        elif case == "unknown":
            h.thread = UNKNOWN
        elif case == "parked":
            await command(h, "park", h.thread)
        elif case == "vacant":
            await command(h, "lead.clear", h.thread)
        elif case in {"closed", "stale"}:
            await close(h, h.lead)
            if case == "stale":
                await seat(h)
        elif case in {"final", "ack"}:
            await publish(h, route, ack=case == "ack")
        elif case == "missing":
            def drop(c):
                with c:
                    c.execute("DELETE FROM v2_thread_subscriptions WHERE role='thread_lead'")
            await h.store.submit(drop)
            await prepare_ledger(h)
        await tag(h, "input", h.thread)
        shown = await latest(h)
        assert shown["reason"] == reason and shown["message_id"] == "input"
        if case == "vacant":
            await command(h, "lead.set", h.thread, stream=OTHER)
        assert len(await records(h)) == 1
        assert len(await copies(h)) == int(not reason)
    run(tmp_path, body)


def test_gate_transitions_and_tied_times_survive_restart(tmp_path, monkeypatch):
    import thread_tags
    async def body(h):
        await setup(h, "off")
        await h.route("off")
        await tag(h, "off", h.thread)
        await mode(h, "observe")
        await tag(h, "off", h.thread)
        assert not await records(h)
        stamp = thread_tags.timestamp()
        with monkeypatch.context() as patch:
            patch.setattr(thread_tags, "timestamp", lambda value=None: stamp)
            for key in ["z", "a"]:
                await h.route(key)
                await tag(h, key, h.thread)
                assert (await latest(h))["message_id"] == key
        await prepare_ledger(h)
        assert (await latest(h))["message_id"] == "a"
        await mode(h, "on")
        assert [(r["decided_at"], r["reason"]) for r in await records(h)] == [(stamp, "observe_only")] * 2
        assert not await copies(h)
        with pytest.raises(ValueError, match="thread_setting_invalid"):
            await mode(h, "invalid")
        listed = await h.ledger.request("subscription.list", {}, OPERATOR)
        row, = [r for r in listed["defaults"] if r["role"] == "thread_lead"]
        assert (row["selector"], row["kind"], row["detail"], row["timing"]) == (
            "any", "operator_message", "", "immediate")
    run(tmp_path, body)


def test_abort_after_queuing_rolls_back_entire_classification(tmp_path, monkeypatch):
    import thread_subscription
    async def body(h):
        await setup(h)
        route = await h.route("input")
        def snapshot(c):
            return [[tuple(r) for r in c.execute("SELECT * FROM " + table)] for table in (
                "v2_thread_tags", "v2_thread_entries", "v2_assistant_classification_passes",
                "v2_thread_lead_deliveries", "v2_outbound_notices")]
        before = await h.store.submit(snapshot)
        notify = thread_subscription.notify
        def fail(c, identity, *args, **kwargs):
            notify(c, identity, *args, **kwargs)
            assert c.execute("SELECT 1 FROM v2_outbound_notices WHERE notice_id=?", (identity,)).fetchone()
            raise RuntimeError("after enqueue")
        monkeypatch.setattr(thread_subscription, "notify", fail)
        with pytest.raises(RuntimeError, match="after enqueue"):
            await classify(h, route, ["thread:" + h.thread])
        assert await h.store.submit(snapshot) == before
    run(tmp_path, body)


def test_deferred_batch_uses_current_binding_and_per_member_finals(tmp_path):
    async def body(h):
        await setup(h, "observe")
        routes = [await h.route(key) for key in "abc"]
        targets = ["thread:" + h.thread]
        inputs = {key: {"tags": targets + [extra]} for key, extra in zip("abc", ["idea", "issue", "management"])}
        h.ledger.available = False
        saved = await classify(h, routes[0], targets, inputs=inputs)
        assert saved["deferred_filing"]
        await publish(h, routes[0])
        await publish(h, routes[1], ack=True)
        h.ledger.available = True
        current = await seat(h, NEXT)
        await command(h, "lead.set", h.thread, stream=NEXT)
        await mode(h, "on")
        assert not await records(h)
        await recover(h)
        before = await records(h), await copies(h)
        assert {r["message_id"]: r["reason"] for r in before[0]} == {"a": "already_answered", "b": None, "c": None}
        assert [(r["recipient_stream_id"], json.loads(r["metadata"])["root_generation"])
                for r in before[1]] == [(NEXT, current["session_generation"])] * 2
        assert not (await recover(h))["filed"]
        assert (await records(h), await copies(h)) == before
    run(tmp_path, body)


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("ack", [False, True])
def test_reply_projection_only_first_members(tmp_path, deferred, ack):
    async def body(h):
        await setup(h, "off" if deferred else "on")
        route = await h.route("one")
        for key in ["two", "existing"]:
            await h.route(key)
        await h.ledger.request("tag.add", {"subject": "operator_message:existing", "tag": "idea"}, OPERATOR)
        h.ledger.available = not deferred
        await publish(h, route, ["thread:" + h.thread], ack=ack, reply_to_message_ids=["one", "two", "existing"])
        if deferred:
            assert not await records(h)
            h.ledger.available = True
            await mode(h, "on")
            await recover(h)
        assert {r["message_id"]: r["reason"] for r in await records(h)} == dict.fromkeys(
            ["one", "two"], None if ack else "already_answered")
        assert len(await copies(h)) == (2 if ack else 0)
    run(tmp_path, body)


@pytest.mark.parametrize("case", ["kind_off", "mode_off", "multi", "ack_first", "final_first"])
def test_all_replies_in_one_recovery_form_one_set(tmp_path, case):
    async def body(h):
        await setup(h)
        other = await second(h)
        route = await h.route("one")
        a, b = "thread:" + h.thread, "thread:" + other
        h.ledger.available = False
        await publish(h, route, [a, b] if case == "multi" else [a], ack=True)
        if case in {"ack_first", "final_first"}:
            await publish(h, route, [b])
            if case == "final_first":
                def reverse(c):
                    with c:
                        c.execute("""UPDATE v2_assistant_deferred_tag_filing SET created_at='2001-01-01T00:00:00Z'
                            WHERE publication_key NOT LIKE '%:ack'""")
                await h.store.submit(reverse)
        h.ledger.available = True
        if case == "mode_off":
            await mode(h, "off")
        if case == "kind_off":
            await configure(h, BASE)
        await recover(h)
        await recover(h)
        await configure(h)
        await mode(h, "on")
        assert not await records(h) and not await copies(h)
        assert await timeline(h, h.thread, kind="operator_message")
        if case in {"ack_first", "final_first", "multi"}:
            assert await timeline(h, other, kind="operator_message")
    run(tmp_path, body)


@pytest.mark.parametrize("observe_before", [False, True])
def test_shadow_sees_only_the_original_dispatch(tmp_path, observe_before):
    from thread_delivery_shadow import DeliveryShadow, _observe
    import thread_subscription
    import thread_tags

    async def body(h):
        await setup(h)
        shadow = DeliveryShadow()
        await shadow.start(h.ledger)
        await h.ledger.request("setting.set", {"name": thread_tags.FILING, "value": "on"}, OPERATOR)
        route = await h.route("one")
        def seed(conn):
            with conn:
                thread_tags.ensure_entry(conn, thread_tags.operator_entry(route))
                conn.execute("UPDATE v2_assistant_composite_routes SET attachments_json=?",
                             (json.dumps([{"id": "private-file"}]),))
        await h.store.submit(seed)

        def observe(conn, *, missing=False):
            row = dict(conn.execute("SELECT rowid AS entry_position,* FROM v2_thread_entries "
                                    "WHERE subject_kind='operator_message'").fetchone())
            if missing:
                row["pointer_json"] = "{}"
            return _observe(conn, row, thread_subscription.rows(conn, defaults=True), h.composite, None)
        original = await h.store.submit(observe)
        assert [decision["path"] for decision in original["decisions"]] == ["operator_dispatch"]
        if observe_before:
            await shadow.tick(h.ledger)
        await tag(h, "one", h.thread)
        await shadow.tick(h.ledger)
        actual = await h.store.submit(lambda c: c.execute(
            "SELECT observation FROM v2_thread_delivery_shadow WHERE subject_kind='operator_message'").fetchone())
        assert actual[0] == json.dumps(original, sort_keys=True)
        assert original == await h.store.submit(observe)
        missing = await h.store.submit(lambda c: observe(c, missing=True))
        assert missing["reason"] == "address_unproved" and not missing["decisions"]
        copy, = await copies(h)
        assert "1 attachment" in copy["body"] and "private-file" not in copy["body"]
    run(tmp_path, body)


def test_deferred_classification_with_kind_disabled_and_later_edits(tmp_path):
    async def body(h):
        await setup(h)
        route = await h.route("no-copy")
        h.ledger.available = False
        await classify(h, route, ["thread:" + h.thread])
        h.ledger.available = True
        await configure(h, BASE)
        await recover(h)
        await configure(h)
        assert await timeline(h, h.thread, kind="operator_message")
        for label in ("goal:epic_example", "lane:wl-example"):
            args = {"subject": "operator_message:no-copy", "tag": label}
            await h.ledger.request("tag.add", args, OPERATOR)
            await h.ledger.request("tag.remove", args, OPERATOR)
        assert not await records(h) and not await copies(h)
    run(tmp_path, body)


@pytest.mark.parametrize("timing", ["record_only", "dropped", "next_wake"])
def test_unsupported_lead_timing_does_not_delegate_or_queue(tmp_path, timing):
    async def body(h):
        await setup(h)

        def change_rule(conn):
            with conn:
                conn.execute("UPDATE v2_thread_subscriptions SET timing=? WHERE role='thread_lead'", (timing,))

        await h.store.submit(change_rule)
        route = await h.route("first")
        await classify(h, route, ["thread:" + h.thread])
        decision, = await records(h)
        assert decision["reason"] == "unsupported_timing"
        assert decision["duty"] is None
        assert await copies(h) == []
        await publish(h, route, ["thread:" + h.thread])
    run(tmp_path, body)
