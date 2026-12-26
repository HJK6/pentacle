"""A fresh operator combines two empty Plus chats and replies on the resumed lead."""
from contextlib import AsyncExitStack, asynccontextmanager
import json

import pytest

from _shared.operator_auth import OperatorCredentialRegistry
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from claude_jsonl_norm import normalize_claude_jsonl_record
from main import assemble_server
from test_advisor_rule_forward import RuleHarness, operator
from test_thread_lead_resume import resume
from test_thread_plus_manual import Pane, die, show
from test_thread_spawn import HOST, SPAWN, SpawnCtl, _native_machine, choice
from thread_filing import ThreadLedgerFiling
import thread_tags as tags
from v2_runtime import primary_assistant_name


@asynccontextmanager
async def service(tmp_path, pane, machine, envelope):
    # Reuse only the disk-backed store, sessions and fake input transport.
    # The usual harness.start() would open seats and bind a primary assistant.
    async with AsyncExitStack() as cleanup:
        h = RuleHarness(tmp_path)
        cleanup.callback(h.store.stop)
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=machine)
        server = h.server = assemble_server(store=h.store, sessions=h.sessions, comms=h.comms,
                                            spawnctl=ctl, local_host=HOST, host="127.0.0.1", port=0)
        ledger = server.thread_ledger
        cleanup.push_async_callback(ledger.shadow.stop)
        cleanup.push_async_callback(ctl.drain_background_spawns)
        cleanup.push_async_callback(server.close)
        server.assistant_composites = {
            name: AssistantComposite(h.store, config=config, sessions=h.sessions)
            for name, config in AssistantCompositeConfig.all_from_env({}).items()
        }
        primary = server.assistant_composite = server.assistant_composites[primary_assistant_name({})]
        primary.thread_ledger = ledger
        assert not primary.enabled and not primary.config.stream_id
        await ledger.initialize()
        assert ledger.available, ledger.init_error
        await h.sessions.refresh()
        server.operator_credential_registry = OperatorCredentialRegistry(tmp_path / "operators.json")
        await server.bind()
        async with operator(h, envelope) as client:
            yield h, client, ThreadLedgerFiling(ledger)
        for key in (tags.KINDS, tags.APPEND_V2, tags.FILING):
            assert await h.store.get(key) is None, key
        assert await h.store.fetch_session(HOST, "assistant") is None


async def overview(client):
    return await client.rpc("thread_ledger.thread.list", overview=True, include_context=True,
                            view="open_attention")


async def named_chat(client, key, title):
    result = await client.rpc(SPAWN, request_id=key, **choice())
    assert result.get("type") == SPAWN + ".ok", result
    tid = result["thread_id"]
    renamed = await client.rpc("thread_ledger.thread.rename", thread_id=tid, title=title)
    assert renamed.get("title") == title and renamed["thread_id"] == tid, renamed
    assert renamed["stream_id"] == f"{HOST}:assistant"
    return tid, result["chat"]


async def exchange(h, client, filing, tid, chat, native, monkeypatch):
    sid, generation = chat["stream_id"], chat["generation"]
    host, name = sid.split(":", 1)
    question, answer = "Which thread survived?", "The second thread."
    paste = h.tmux.paste

    async def record(role, text):
        # Use the actual resumed session ID in both sides of the synthetic transcript.
        message = {"role": role, "content": [{"type": "text", "text": text}]}
        if role == "assistant":
            message["stop_reason"] = "end_turn"
        event, = normalize_claude_jsonl_record({
            "type": role, "sessionId": native, "uuid": role, "timestamp": tags.timestamp(), "message": message,
        }, host=host, session_name=name)
        event = await h.store.stamp_event_with_send_receipt(event)
        return await h.store.append_session_event(sid, event, identity=role, limit=100)

    async def submit(target, text, **options):
        await paste(target, text, **options)
        assert (target, text) == (name, question)
        await record("user", text)

    monkeypatch.setattr(h.tmux, "paste", submit)
    sent = await client.rpc("send", to_stream_id=sid, request_id="reply", optimistic_id="reply",
                            expected_chat=dict(thread_id=tid, generation=generation), text=question)
    assert sent.get("submission_confirmed") and sent["delivery"] == "landed", sent
    assert h.tmux.inputs == [(name, question)]
    claim = await h.store.read_history(lambda c: tags.receipt_rows(c, "reply", sid).fetchone())
    binding = json.loads(claim["meta_json"])["_registered_chat"]
    assert claim["actor_trusted"] and claim["receipt_id"] == sent["receipt_id"]
    assert (binding["thread_id"], binding["stream_id"], binding["generation"]) == (tid, sid, generation)
    assert binding["parent"] == f"{HOST}:assistant"
    final = await record("assistant", answer)
    assert final
    for _ in range(2):  # A second filing pass must leave one exchange.
        await filing.tick()
    assert h.tmux.inputs == [(name, question)]
    history = await client.rpc("request_stream_events", stream_id=sid)
    assert history.get("session_generation") == generation, history
    assert [(e["kind"], e["text"]) for e in history["events"] if e["kind"] in {"USER", "ASSIST_TEXT"}] == [
        ("USER", question), ("ASSIST_TEXT", answer)]
    page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
    direct = [r for r in page["entries"] if r["subject_kind"].startswith("direct_")]
    assert not any(r["source_missing"] for r in direct)
    assert sorted((r["subject_kind"], r["subject_stream"], r["subject_id"], r["opening_words"]) for r in direct) == [
        ("direct_message", sid, "reply", question), ("direct_reply", sid, str(final), answer)]


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_submission_clock")
async def test_fresh_plus_merge_restart_and_reply_without_assistant(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("PENTACLE_MEMORY_ROOT", raising=False)
    monkeypatch.delenv("PENTACLE_DESK_STAMP_CONFIG", raising=False)
    _, envelope = OperatorCredentialRegistry(tmp_path / "operators.json").issue("pentacle")
    pane, machine = Pane(), _native_machine(tmp_path)
    async with service(tmp_path, pane, machine, envelope) as (h, client, _):
        empty = await overview(client)
        assert empty.get("chat_spawn") is True, f"Fresh install missing Threads + picker (chat_spawn) — {empty}"
        assert empty["threads"] == [] and not await h.store.list_sessions(status=None)
        assert pane.created == 0
        source, first = await named_chat(client, "plus-a", "Trip notes")
        survivor, original = await named_chat(client, "plus-b", "Trip plan")
        sid = original["stream_id"]
        assert source != survivor and first["stream_id"] != sid
        listed = await overview(client)
        assert sorted((r["title"], r["thread_id"]) for r in listed["threads"]) == [
            ("Trip notes", source), ("Trip plan", survivor)]

        pair = dict(thread_id=source, survivor_id=survivor)
        plan = await client.rpc("thread_ledger.thread.merge.preview", **pair)
        assert plan.get("released_lead") == first, plan
        merged = await client.rpc("thread_ledger.thread.merge", **pair, request_id="combine", reason="Same trip",
                                  expected_revision=plan["expected_revision"],
                                  expected_survivor_revision=plan["expected_survivor_revision"])
        assert merged.get("merged_into") == survivor and not merged["lead"], merged
        assert (await show(client, survivor))["chat"] == original
        assert pane.created == 2 and not h.tmux.inputs
        await die(h, pane, original)
        prior = await h.store.fetch_session(*sid.split(":"))
        native = prior["claude_session_id"]
        assert native and prior["status"] == "closed" and prior["session_generation"] == original["generation"]

    # A new listener, credential registry, inventory, ledger and store reopen the same files.
    async with service(tmp_path, pane, machine, envelope) as (h, client, filing):
        row, = (await overview(client))["threads"]
        assert (row["title"], row["thread_id"]) == ("Trip plan", survivor)
        assert (await show(client, source))["canonical_thread_id"] == survivor
        closed = await show(client, survivor)
        assert closed.get("lead") == original and not closed["lead_qualifies"] and not closed.get("chat"), closed
        await resume(client, machine, sid, native)
        current = await h.store.fetch_session(*sid.split(":"))
        assert current["status"] == "open" and current["claude_session_id"] == native
        assert current["session_generation"] != original["generation"]
        await filing.tick()
        shown = await show(client, survivor)
        live = dict(stream_id=sid, generation=current["session_generation"])
        assert shown["lead_qualifies"] and shown["lead"] == shown["chat"] == live, shown
        assert pane.created == 3 and not h.tmux.inputs
        await exchange(h, client, filing, survivor, live, native, monkeypatch)
