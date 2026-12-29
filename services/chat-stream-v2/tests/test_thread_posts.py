"""Thread-local lead posts share a publication key space with the front desk."""

import json
from unittest.mock import AsyncMock

import pytest

from main import assemble_sessions
from test_assistant_owed import ASSISTANT, ROOT, UNFILED, note, reply
from test_lifecycle_authority import IdleTmux
from test_thread_leads import NEXT, OTHER, close, seat
from test_thread_post_wire import mode, snapshot
from test_thread_publish_tags import run
from test_thread_registry import command, configure, opened, timeline
from test_thread_standalone_post import legacy_post


async def prepare(h):
    await configure(h)
    await mode(h, "post")
    h.thread = await opened(h, "Original")
    h.lead = await seat(h)
    await command(h, "lead.set", h.thread, stream=OTHER)


async def post(h, key="same", text="A milestone", *, status=False):
    return await command(h, "post", h.thread, caller=h.lead, key=key, message=text, status=status)


async def proactive(h, key, text):
    message = note(h, key, ref="message:source", **UNFILED) | {"message": text}
    return await h.composite.publish(message, actor_stream_id=ROOT)


@pytest.mark.parametrize("setting", ["post", "off"])
def test_strict_publication_ignores_both_lead_kinds_even_after_rollback(tmp_path, setting):
    async def body(h):
        await prepare(h)
        await h.route("source")
        assert (await h.store.strict_publication_state(ASSISTANT))["enabled"]
        await legacy_post(h, h.thread, h.lead, "one", "A milestone")
        await legacy_post(h, h.thread, h.lead, "two", "A milestone", status=True)
        assert [r["publish_kind"] for r in await h.publications("")] == ["prose", "status"]
        assert [e["text"] for e in await h.answers()] == ["A milestone"] * 2
        await mode(h, setting)
        result = await proactive(h, "fresh", "A milestone")
        assert result["duplicate"] is False
        assert [r["publication_key"] for r in await h.publications("")] == [
            f"thread-post:{h.thread}:one", f"thread-post:{h.thread}:two", "fresh"]
        assert len(await h.answers()) == 3
    run(tmp_path, body)


@pytest.mark.parametrize("setting", ["off", "post"])
def test_strict_publication_still_compares_desk_text_under_lead_key(tmp_path, setting):
    async def body(h):
        await prepare(h)
        await mode(h, setting)
        await h.route("source")
        assert (await h.store.strict_publication_state(ASSISTANT))["enabled"]
        assert not await h.answers()
        first = await proactive(h, f"thread-post:{h.thread}:first", "A **milestone**")
        assert not first["duplicate"]
        with pytest.raises(ValueError, match=f"^assistant_publish_duplicate_text:{first['event_id']}$"):
            await proactive(h, "fresh", "a   MILESTONE")
        assert len(await h.publications("")) == len(await h.answers()) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("setting", ["post", "off"])
def test_desk_publications_keep_their_original_shapes(tmp_path, setting):
    async def body(h):
        await mode(h, setting)
        route = await h.route("source")
        dispatch = route["dispatch_id"]
        for request, key, selected, identity, state in [
            (note(h, "notice", ref="message:source", **UNFILED), "notice", "", None,
             {"note_type": "result", "ref": "message:source"}),
            (reply(h, route, **UNFILED), "publish:" + dispatch, dispatch, "source", {"response_state": "final"}),
        ]:
            result = await h.composite.publish(request, actor_stream_id=ROOT)
            assert not result["duplicate"] and result["publication_key"] == key
            row, = await h.publications(selected)
            assert row["event_id"] == result["event_id"] and row["reply_to_message_id"] == identity
            assert json.loads(row["canonical_payload_json"]) == {
                "composite_stream_id": ASSISTANT, "publish_kind": "prose", "dispatch_id": selected,
                "message": request["message"], "reply_to_message_id": identity, "reply_to_question_id": None,
                "attachment_ids": [], "evidence_refs": [], **state}
            event, = [e for e in await h.answers() if e["message_id"] == "publication:" + key]
            assert event["text"] == request["message"] and event["reply_to_message_id"] == identity
            assert event["raw"]["actor_stream_id"] == ROOT and "thread" not in event["raw"]
            assert event["raw"]["dispatch_id"] == selected
            assert all(event["raw"][field] == value for field, value in state.items())
            assert (await h.composite.publish(request, actor_stream_id=ROOT))["duplicate"]
    run(tmp_path, body)


def test_retry_keeps_original_event_and_newer_preview_and_rechecks_authority(tmp_path):
    async def body(h):
        await prepare(h)
        await h.route("source")
        sessions = h.composite.sessions = assemble_sessions(h.store, tmux=IdleTmux(), local_host="fixture-root")
        await sessions.refresh()
        h.composite.broadcast = h.broadcast
        h.composite.reply_push = AsyncMock()
        first = await post(h)
        assert not [f for f in h.frames if f["type"] == "chat.event"]
        original = await h.store.submit(lambda c: json.loads(c.execute(
            "SELECT event_json FROM session_event_tail WHERE event_id=?", (first["event_id"],)).fetchone()[0]))
        assert original["stream_id"] == "thread:" + h.thread
        assert original["raw"]["thread"]["title"] == "Original"
        await command(h, "rename", h.thread, title="New title")
        await proactive(h, "new", "A later note")
        assert sessions.get(ASSISTANT)["last_text"] == "A later note"
        before = await h.store.submit(snapshot)
        h.frames.clear()
        assert await post(h) == first | {"duplicate": True}
        assert not [f for f in h.frames if f["type"] == "chat.event"]
        assert sessions.get(ASSISTANT)["last_text"] == "A later note"
        assert await h.store.submit(snapshot) == before
        h.frames.clear()

        async def refused(error="thread_post_conflict", **changes):
            before = await h.store.submit(snapshot)
            with pytest.raises(ValueError, match=f"^{error}$"):
                await post(h, **changes)
            assert await h.store.submit(snapshot) == before
            assert not h.frames

        await refused(text="Edit")
        await refused(status=True)
        first_seat = h.lead
        await command(h, "lead.clear", h.thread)
        assert h.frames == [{"type": "assistant.thread_origins.changed", "stream_id": ASSISTANT, "refresh_only": True}]
        h.frames.clear()
        await refused("thread_lead_unverified")
        h.lead = await seat(h, NEXT)
        await command(h, "lead.set", h.thread, stream=NEXT)
        await refused()
        await close(h, first_seat)
        h.lead = await seat(h)
        assert h.lead["session_generation"] != first_seat["session_generation"]
        await command(h, "lead.set", h.thread, stream=OTHER)
        await refused()
        h.composite.reply_push.assert_not_awaited()
    run(tmp_path, body)


def test_key_scoped_to_thread_and_conflicts_both_ways(tmp_path):
    async def body(h):
        await prepare(h)
        await h.route("source")
        first = h.thread
        initial = await post(h)
        original = await timeline(h, first, kind="publication")
        await command(h, "lead.clear", first)
        h.thread = await opened(h, "Second")
        await command(h, "lead.set", h.thread, stream=OTHER)
        second = await post(h)
        assert not second["duplicate"] and second["event_id"] != initial["event_id"]
        assert second["publication_key"] == f"thread-post:{h.thread}:same"
        assert await timeline(h, first, kind="publication") == original
        before = await h.store.submit(snapshot)
        with pytest.raises(ValueError, match="^assistant_publish_conflict$"):
            await proactive(h, second["publication_key"], "Different")
        assert await h.store.submit(snapshot) == before
        await proactive(h, f"thread-post:{h.thread}:owned", "Desk")
        before = await h.store.submit(snapshot)
        with pytest.raises(ValueError, match="^thread_post_conflict$"):
            await post(h, "owned")
        assert await h.store.submit(snapshot) == before
    run(tmp_path, body)
