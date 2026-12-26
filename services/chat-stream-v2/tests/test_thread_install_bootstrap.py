"""An assistant installed later must not adopt a different parent's threads."""

from dataclasses import replace

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from store import Store
import test_send_semantics
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_thread_direct import install_transcript, native_event
from test_thread_install_journey import named_chat, overview
from test_thread_overlap import restart
from test_thread_plus_manual import Pane, show
from test_thread_spawn import HOST, SpawnCtl, _native_machine
from test_thread_start import clients


@pytest.mark.parametrize("matching", [True, False])
@pytest.mark.usefixtures("virtual_submission_clock")
def test_bootstrap_after_local_use(tmp_path, monkeypatch, matching):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "bootstrap.db")))

    async def journey(h):
        def use(config):
            primary = AssistantComposite(h.store, config=config, sessions=h.sessions)
            h.server.assistant_composite = primary
            h.server.assistant_composites = {config.name: primary}
            return primary

        use(AssistantCompositeConfig.from_env({}))
        ledger = h.server.thread_ledger
        await ledger.initialize()
        pane = Pane()
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane,
                                                          machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as ((_, desktop), _), operator(h, desktop) as client:
            tid, chat = await named_chat(client, "local-chat", "Before setup")
            parent = (HOST if matching else "different") + ":assistant"
            primary = use(replace(h.composite.env_config, stream_id=parent))
            ledger, filing = await restart(h, ledger)
            primary.thread_ledger = ledger
            await primary.load_binding()
            h.server.handlers.update(ledger.wire_handlers())
            assert ledger.available and ledger.composite_stream == parent
            assert await h.store.read_feature(lambda c: c.execute(
                "SELECT stream_id FROM v2_threads WHERE thread_id=?", (tid,)).fetchone()[0]) == HOST + ":assistant"
            assert not await h.store.read_feature(lambda c: c.execute(
                "SELECT 1 FROM v2_assistant_composite_routes LIMIT 1").fetchone())
            assert not h.tmux.inputs
            listed = await overview(client)
            if not matching:
                assert listed["threads"] == []
                assert (await show(client, tid)).get("error_code") == "thread_not_found"
                return
            assert [item["thread_id"] for item in listed["threads"]] == [tid]
            assert (await show(client, tid))["chat"] == chat
            install_transcript(h, monkeypatch)
            stream = chat["stream_id"]
            sent = await client.rpc("send", to_stream_id=stream, request_id="after-setup",
                                    optimistic_id="after-setup", text="First question",
                                    expected_chat=dict(thread_id=tid, generation=chat["generation"]))
            assert sent.get("submission_confirmed"), sent
            await native_event(h, stream, "First answer", "assistant", "final")
            await filing.tick()
            page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
            assert h.inputs_at(stream) == 1
            assert sorted(r["subject_kind"] for r in page["entries"] if r["subject_kind"].startswith("direct_")) == [
                "direct_message", "direct_reply"]

    _run(tmp_path, journey)
