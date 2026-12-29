"""A provider setup record preceding the opening input is not a human turn."""
import pytest

from codex_rollout_norm import normalize_codex_rollout_record
from ingest import _identity_key

META = "internal_chat_message_metadata_passthrough"
HEADER = "# AGENTS.md instructions\n\n<INSTRUCTIONS>\nUse sample data.\n</INSTRUCTIONS>"
ENV = "<environment_context>\n  <cwd>/sample</cwd>\n</environment_context>"


def record(*items, ordinal=32):
    return {"type": "response_item", "ordinal": ordinal, "payload": {
        "type": "message", "role": "user",
        "content": [{"type": "input_text", "text": text} for text, _, _ in items],
        META: {"content_item_kinds": [kind for _, kind, _ in items],
               "content_item_metadata": [{"provenance": provenance} for _, _, provenance in items]},
    }}


def setup():
    return record((HEADER, "agents_md.instructions", {"type": "agents_md"}),
                  (ENV, "environments.environment_context", {"type": "harness", "hook": False}))


def normalize(item, stream="local:planner"):
    host, name = stream.split(":", 1)
    event, = normalize_codex_rollout_record(item, host=host, session_name=name, session_id="native-" + name)
    return event


@pytest.mark.parametrize("mode", ["ordinal", "id", "fallback"])
def test_setup_preserves_prior_user_identity(mode):
    item = setup()
    if mode == "id":
        item["payload"]["id"] = "startup"
    if mode == "fallback":
        del item["ordinal"]
    event = normalize(item)
    assert event["text"] == HEADER + "\n" + ENV
    assert event["raw"]["native_block_ordinals"] == [0, 1]
    assert event["kind"] == "SYSTEM" and event["raw"]["subtype"] == "synthetic-user"
    assert _identity_key(event) == _identity_key(dict(event, kind="USER"))


@pytest.mark.parametrize("case", ["typed", "unmarked", "unknown", "mixed", "extra", "missing", "hook",
                                   "mismatched", "bad_header", "wrong_type", "single", "numeric",
                                   "trailing_text", "typed_third", "no_context", "bad_context"])
def test_uncertain_or_typed_is_still_an_input(case):
    item = setup()
    payload = item["payload"]
    meta = payload[META]
    if case == "typed":
        meta["content_item_kinds"] = ["user.text", "user.text"]
        meta["content_item_metadata"] = [{"provenance": {"type": "user"}}] * 2
    elif case == "unmarked":
        del payload[META]
    elif case == "unknown":
        meta["content_item_metadata"][0]["provenance"]["type"] = "unknown"
    elif case == "mixed":
        meta["content_item_metadata"][1]["provenance"] = {"type": "user"}
    elif case == "extra":
        payload["content"].append({"type": "input_text", "text": "Start with this."})
    elif case == "missing":
        meta["content_item_metadata"].pop()
    elif case == "hook":
        meta["content_item_metadata"][1]["provenance"]["hook"] = True
    elif case == "numeric":
        meta["content_item_metadata"][1]["provenance"]["hook"] = 0
    elif case == "trailing_text":
        payload["content"][1]["text"] += "\nMy question"
    elif case == "typed_third":
        payload["content"].append({"type": "input_text", "text": "Real question"})
        meta["content_item_kinds"].append("user.text")
        meta["content_item_metadata"].append({"provenance": {"type": "user"}})
    elif case == "no_context":
        payload["content"].pop()
    elif case == "bad_context":
        payload["content"][1]["text"] = "Use the example"
    elif case == "mismatched":
        meta["content_item_kinds"][0] = "user.text"
    elif case == "bad_header":
        payload["content"][0]["text"] = "Please read this.\n" + HEADER
    elif case == "wrong_type":
        payload["content"][1]["type"] = "text"
    else:
        item = record((HEADER + "\n" + ENV, "user.text", {"type": "user"}))
    assert normalize(item)["kind"] == "USER"


def test_old_setup_forms_unchanged():
    for text in (ENV, HEADER.replace("instructions", "instructions for /sample")):
        item = record((text, "", {}))
        del item["payload"][META]
        assert normalize(item)["kind"] == "SYSTEM"


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("earlier", ["codex", "claude", "user", "tell", "lookalike"])
def test_planner_opening_still_requires_the_first_real_input(tmp_path, monkeypatch, earlier):
    import home_discussion as discussion
    import test_thread_direct
    import thread_filing
    import thread_tags as tags
    from test_home_handover import pump
    from test_home_idea_chat import CODEX, planner
    from test_thread_home_route import COMPOSITE_CHAT, classify, journey_of, query, rpc, say

    async def body(h, client):
        h.planner_provider = "claude" if earlier == "claude" else "codex"
        provider = "claude/claude-fable-5-2/high" if earlier == "claude" else CODEX
        await rpc(h, "setting.set", name=tags.PLANNER, value=provider)
        pane = planner(h, tmp_path, monkeypatch)
        native = test_thread_direct.native_event

        async def append(stream, item):
            event = normalize(dict(item, timestamp=tags.timestamp()), stream)
            event = await h.store.stamp_event_with_send_receipt(event)
            await h.store.append_session_event(stream, event, identity=_identity_key(event), limit=100)
            return event

        async def echo(h, stream, text, role, occurrence):
            if earlier == "claude":
                return await native(h, stream, text, role, occurrence)
            if earlier == "codex":
                item = setup()
            else:
                prior = {"user": "Do this first.", "tell": "[from fixture:v2-abc] [tell:t1]\nEarlier",
                         "lookalike": HEADER + "\n" + ENV}[earlier]
                item = record((prior, "user.text", {"type": "user"}))
            previous = await append(stream, item)
            assert not previous.get("receipt_id")
            if earlier == "tell":
                assert previous["kind"] == "TELL"
            await append(stream, record((text, "user.text", {"type": "user"}), ordinal=33))

        monkeypatch.setattr(test_thread_direct, "native_event", echo)
        row, own = await say(h, client, "new", text="Check library stock.")
        await classify(h, row, own, {"places": [{"new": "Library"}]})
        await pump(h)
        await pump(h)
        opening, = await query(h, "SELECT * FROM v2_home_discussions WHERE input_id='new'")
        target = opening["target"]
        assert pane.created == h.inputs_at(target) == 1

        def verify(conn):
            rows = tags.receipt_rows(conn, opening["send_key"], target).fetchall()
            event = thread_filing._proven_input(conn, rows, target, tags.archived_event_table(conn))
            assert event, "missing physical proof"
            return discussion._first(conn, opening, event=event["event_id"])

        allowed = earlier in {"codex", "claude"}
        assert await h.store.read_history(verify) is allowed
        assert bool(opening["receipt_id"]) is allowed
        if allowed:
            await native(h, target, "Counted.", "assistant", "reply")
            await thread_filing.ThreadLedgerFiling(h.ledger).tick()
            await pump(h)
            assert len(await query(h, """SELECT 1 FROM v2_assistant_composite_publications
                WHERE stream_id=? AND reply_to_message_id='new'""", COMPOSITE_CHAT)) == 1
    journey_of(tmp_path, monkeypatch, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_replay_never_rewrites_or_rebroadcasts_existing_setup(existing):
    from ingest import append_ingested_event
    from store import Store

    store = Store(":memory:")
    store.start()
    seen = []

    async def broadcast(frame):
        seen.append(frame)

    try:
        await store.open_session("local", "planner", provider="codex")
        event = normalize(setup())
        if existing:
            old = dict(event, kind="USER", raw={k: v for k, v in event["raw"].items() if k != "subtype"})
            await store.append_session_event("local:planner", old, identity=_identity_key(old), limit=50)
            before = await store.fetch_session_event_tail("local:planner", limit=50)
        else:
            assert await append_ingested_event(store, broadcast, event, recent_limit=50) is not None
            assert seen[0]["event"]["kind"] == "SYSTEM"
            seen.clear()
            before = await store.fetch_session_event_tail("local:planner", limit=50)
        assert await append_ingested_event(store, broadcast, event, recent_limit=50) is None
        assert not seen
        assert await store.fetch_session_event_tail("local:planner", limit=50) == before
        assert [e["kind"] for e in before] == ["USER" if existing else "SYSTEM"]
    finally:
        store.stop()
