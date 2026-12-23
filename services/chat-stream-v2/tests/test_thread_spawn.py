"""The phone picker starts an empty, immediately usable thread on a real operator socket."""
import pytest

from _shared.spawn_profiles import catalog
from spawnctl import SpawnCtl
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_send_semantics import HOST
from test_spawn_idempotency_key_honoring import _TokenTmux, _native_machine
from test_thread_direct import close_lead, install_transcript, native_event, prepare
from test_thread_record import enable
from test_thread_start import clients
from v2_runtime import iso_now

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
SPAWN = "thread_ledger.thread.spawn"


def choice():
    config = catalog()
    model, effort = config["profiles"]["desktop_manual"]["claude"]
    return dict(host=HOST, provider="claude", model=model, effort=effort,
                catalog_version=config["catalog_version"], resolution_source="profile_default")


def test_picker_waits_for_ready_binds_once_and_never_sends_input(tmp_path, monkeypatch):
    class NativePane(_TokenTmux):
        async def capture(self, name):
            return "❯\n⏵⏵ bypass permissions"

    async def journey(h):
        _, filing = await prepare(h)
        pane = NativePane()
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        async with clients(h, tmp_path) as (_, (_, phone)):
            async with operator(h, phone) as client:
                async def launch(**extra):
                    return await client.rpc(SPAWN, request_id="picker-1", **choice(), **extra)

                assert "error_code" in await launch()
                await enable(h)
                for bad in ({"input": "hello"}, {"command": "unexpected"}, {"thread_id": "other"},
                            {"objective": "unexpected"}, {"initial_prompt": "unexpected"}):
                    assert "error_code" in await launch(**bad)
                assert not pane.created
                # Delay the initial confirmation until await_spawn reads the real stored outcome.
                original = h.server._on_spawn

                async def queued(msg):
                    result = await original(msg)
                    return {"type": result["type"], "stream_id": result["stream_id"], "state": "queued"}

                with monkeypatch.context() as patch:
                    patch.setattr(h.server, "_on_spawn", queued)
                    first = await launch()
                assert first.get("type") == SPAWN + ".ok", first
                identity, binding = first["thread_id"], first["chat"]
                assert binding["generation"] and binding["stream_id"].startswith(HOST + ":")
                assert await launch() == first
                assert pane.created == 1 and not h.tmux.inputs
                overview = await client.rpc("thread_ledger.thread.list", overview=True, include_context=True)
                assert overview["chat_spawn"] is True
                assert [row["thread_id"] for row in overview["threads"]] == [identity]
                show = await client.rpc("thread_ledger.thread.show", thread_id=identity, include_context=True,
                                        append_protocol="composite_v2")
                assert show["chat"] == show["lead"] == binding and show["lead_qualifies"]
                assert not show.get("append_target")
                assert h.inputs_at(binding["stream_id"]) == 0
                install_transcript(h, monkeypatch)
                sent = await client.rpc("send", to_stream_id=binding["stream_id"], request_id="first-real-input",
                                        optimistic_id="first-real-input", text="First user input")
                assert sent.get("submission_confirmed"), sent
                assert h.inputs_at(binding["stream_id"]) == 1
                await native_event(h, binding["stream_id"], "First response", "assistant", "first-final")
                await filing.tick()
                page = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
                assert sorted(row["subject_kind"] for row in page["entries"]
                              if row["subject_kind"].startswith("direct_")) == ["direct_message", "direct_reply"], page
                # An additional native reply never entered the ledger. Rebuild the Chat
                # preview from its durable history, as on a cold daemon.
                await native_event(h, binding["stream_id"], "Further reply", "assistant", "next-final")
                await h.sessions.refresh()
                latest = (await h.store.fetch_session_event_tail(binding["stream_id"], limit=1))[0]
                recent = await client.rpc("thread_ledger.thread.list", overview=True, include_context=True,
                                          view="open_attention")
                assert recent["threads"][0]["last_visible_at"] == latest["timestamp"]
                assert "chat" not in recent["threads"][0]
                await close_lead(h, binding)
                stale = await client.rpc("thread_ledger.thread.show", thread_id=identity, include_context=True)
                assert "chat" not in stale
                assert not stale["lead_qualifies"]

    _run(tmp_path, journey, front_desk=True)


def test_picker_does_not_bind_starting_or_failed_agents(tmp_path, monkeypatch):
    async def journey(h):
        await prepare(h)
        await enable(h)
        calls = []

        async def launch(msg):
            calls.append(msg)
            return {"type": "spawn.ok", "stream_id": HOST + ":new", "state": "starting"}

        async def check(msg):
            assert msg["spawn_request_id"] == calls[0]["idempotency_key"]
            return {"type": "await_spawn.error", "state": "failed", "error_code": "launch_failed"}

        monkeypatch.setattr(h.server, "_on_spawn", launch)
        monkeypatch.setattr(h.server, "_on_await_spawn", check)
        async with clients(h, tmp_path) as (_, (_, phone)):
            async with operator(h, phone) as client:
                result = await client.rpc(SPAWN, request_id="picker-2", account="alternate", **choice())
                assert result.get("error_code") == "launch_failed", result
                assert len(calls) == 1 and calls[0]["account"] == "alternate"
                assert not ({"input", "text", "initial_prompt", "objective"} & set(calls[0]))
                assert not (await client.rpc("thread_ledger.thread.list"))["threads"]
                assert not h.tmux.inputs

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("timing", [
    "continuous", "detached", "before-registration", "during-gap", "after-return", "retry", "unconfirmed-close",
    "returned-lead",
])
def test_registered_existing_chat_on_both_clients_keeps_history_without_a_spawn(tmp_path, monkeypatch, timing):
    from test_assistant_composite_addressing import SEAT_A, SEAT_B
    from test_thread_answer import seat
    from test_thread_brief import LANE
    from test_thread_record import opened, rpc
    question, answer = "New input " * 30 + "END-INPUT", "New response " * 30 + "END-RESPONSE"

    async def journey(h):
        _, filing = await prepare(h)
        await enable(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")

        def place_lane(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (h.ledger.composite_stream, LANE))

        await h.store.submit(place_lane)
        desk = seat(h, SEAT_A)
        identity = await opened(h)
        binding = dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
        await native_event(h, SEAT_B, "Prior response", "assistant", "prior-final")
        prior = await h.store.fetch_session_event_tail(SEAT_B, limit=10)
        assert len(prior) == 1
        await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)

        async def register():
            await rpc(h, "thread.file", desk, thread_id=identity, home_lane=LANE,
                      expected_filing=0, register_chat=binding)

        if timing != "before-registration":
            await register()
        async with clients(h, tmp_path) as devices:
            for _, device in devices:
                async with operator(h, device) as client:
                    show = await client.rpc("thread_ledger.thread.show", thread_id=identity,
                                            include_context=True, append_protocol="composite_v2")
                    assert show["lead"] == binding
                    if timing == "before-registration":
                        assert "chat" not in show
                    else:
                        assert show["chat"] == binding
                        assert show["filing"]["home_lane"] == LANE
                    assert h.inputs_at(SEAT_B) == 0
                    assert await h.store.fetch_session_event_tail(SEAT_B, limit=10) == prior
                    page = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
                    assert not any(row["subject_kind"].startswith("direct_") for row in page["entries"])
            if timing in {"detached", "during-gap", "after-return"}:
                await rpc(h, "thread.lead.clear", desk, thread_id=identity)
            if timing == "after-return":
                await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)
            async with operator(h, devices[1][1]) as client:
                install_transcript(h, monkeypatch)
                sent = await client.rpc("send", to_stream_id=SEAT_B, request_id="registered-input",
                                        optimistic_id="registered-input", text=question)
                if timing in {"detached", "during-gap"}:
                    assert sent.get("error_code") == "thread_chat_stale" and h.inputs_at(SEAT_B) == 0
                    if timing == "during-gap":
                        await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)
                    await filing.tick()
                    assert not await h.store.get_send_receipt(SEAT_B, "registered-input")
                    return
                assert sent["submission_confirmed"] and h.inputs_at(SEAT_B) == 1
                await native_event(h, SEAT_B, answer, "assistant", "new-final")
                # Delay filing across a registration or reassignment of the very same generation.
                if timing in {"before-registration", "retry"}:
                    await register()
                original = await h.store.fetch_session_event_tail(SEAT_B, limit=10)
                await filing.tick()
                assert await h.store.fetch_session_event_tail(SEAT_B, limit=10) == original
                if timing == "returned-lead":
                    # A turn filed before the lead left stays. A send in the gap is refused.
                    await rpc(h, "thread.lead.clear", desk, thread_id=identity)
                    refused = await client.rpc("send", to_stream_id=SEAT_B, request_id="gap", optimistic_id="gap",
                                               text="gap" + question)
                    assert refused.get("error_code") == "thread_chat_stale"
                    await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)
                    assert (await client.rpc("send", to_stream_id=SEAT_B, request_id="later", optimistic_id="later",
                                             text="later" + question))["submission_confirmed"]
                    await native_event(h, SEAT_B, "later" + answer, "assistant", "later-final")
                    await filing.tick()
                if timing == "unconfirmed-close":
                    await close_lead(h, binding)
                else:
                    await h.store.mark_closed(*SEAT_B.split(":"), closed_at=iso_now(), pane_status="pane_dead",
                                              expected_generation=binding["generation"], close_kind="session_close",
                                              death_evidence="terminated")
                    await h.sessions.refresh()
                stale = await client.rpc("thread_ledger.thread.show", thread_id=identity, include_context=True)
                assert "chat" not in stale and not stale["lead_qualifies"]
                page = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
                assert sorted(row["subject_kind"] for row in page["entries"]
                              if row["subject_kind"].startswith("direct_")) == (
                                  ["direct_message", "direct_reply"]
                                  if timing in {"continuous", "after-return", "retry", "unconfirmed-close"} else
                                  ["direct_message"] * 2 + ["direct_reply"] * 2 if timing == "returned-lead" else [])
            for _, device in devices:
                async with operator(h, device) as client:
                    page = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
                    assert {r["text"] for r in page["entries"] if r.get("full_text")
                            and r["subject_kind"].startswith("direct_")} == (
                        {question, answer} if timing in {"continuous", "after-return", "retry"} else
                        {question, answer, "later" + question, "later" + answer} if timing == "returned-lead" else set())

    _run(tmp_path, journey, front_desk=True)
