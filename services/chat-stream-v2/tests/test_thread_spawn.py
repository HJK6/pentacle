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


def test_the_same_choice_starts_after_the_person_answered_claude(tmp_path, monkeypatch):
    class AskingPane(_TokenTmux):
        screen = "Quick safety check: Is this a project you trust?\n❯ 1. Yes, I trust this folder\n  2. No, exit"

        booting = 0

        async def capture(self, name):
            self.booting -= 1
            return "" if self.booting >= 0 else self.screen

    async def journey(h):
        await prepare(h)
        await enable(h)
        pane = AskingPane()
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as (_, (_, phone)):
            async with operator(h, phone) as client:
                refused = await client.rpc(SPAWN, request_id="picker-3", **choice())
                assert refused["error_code"] == "claude_folder_trust_required", refused
                assert "claude --dangerously-skip-permissions" in refused["error"]
                assert not (await client.rpc("thread_ledger.thread.list"))["threads"]
                pane.screen, pane.booting = "❯\n⏵⏵ bypass permissions", 4
                # The app keeps one request for one choice. Its record still holds the failure
                # while the next agent boots.
                started = await client.rpc(SPAWN, request_id="picker-3", **choice())
                assert started["type"] == SPAWN + ".ok", started
                assert await client.rpc(SPAWN, request_id="picker-3", **choice()) == started
                assert len((await client.rpc("thread_ledger.thread.list"))["threads"]) == 1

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
        await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)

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
                        {question, answer} if timing in {"continuous", "after-return", "retry", "unconfirmed-close"} else
                        {question, answer, "later" + question, "later" + answer} if timing == "returned-lead" else set())

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("host,case", [
    (host, case) for host in (HOST, "peer") for case in ("idle", "busy", "lost-reply")
] + [("peer", case) for case in ("retry", "reassigned", "paste-error", "copy-mode", "scope")])
def test_plus_chat_transport(tmp_path, monkeypatch, host, case):
    """Real operator sockets and Tmux transport, with executable ssh and tmux stand-ins."""
    import asyncio
    from websockets.exceptions import ConnectionClosed
    import test_send_semantics as sends
    from hosts import Hosts
    from machines import MachineConfig
    from test_assistant_composite_addressing import SEAT_A, SEAT_B
    from test_thread_answer import seat
    from test_thread_record import rpc
    from tmux_transport import Tmux

    monkeypatch.chdir(tmp_path)
    remote = host != HOST
    text = "Synthetic Plus delivery check"
    (tmp_path / "screen").write_text((sends._claude_queued if case == "busy" else sends._submitted)(text))

    def executable(name, script):
        path = tmp_path / name
        path.write_text("#!/bin/sh\nset -eu\n" + script)
        path.chmod(0o700)
        return str(path)

    ssh = executable("ssh", """
        for arg do :; done
        echo ssh >> calls
        case "$arg" in trap*) test ! -f refuse-stage || exit 1 ;; esac
        exec /bin/sh -c "$arg"
    """)
    tmux = executable("tmux", """
        echo "$1" >> calls
        case "$1" in
          capture-pane) if test -f entered; then cat screen; else echo '❯ '; fi ;;
          display-message) if test -f stuck; then echo '1 copy-mode %1'; else echo '0 %1'; fi ;;
          load-buffer) cp "$4" staged ;;
          paste-buffer) cp staged pasted; test ! -f refuse-paste ;;
          send-keys) test "$4" = Enter; touch entered ;;
        esac
    """)
    hosts = Hosts(HOST, {"peer": MachineConfig("peer", "fixture", tmux)}, tmux_bin=tmux, ssh_bin=ssh)
    hosts.breakers["peer"].online = True
    probes = []
    if case == "copy-mode":
        monkeypatch.setattr("comms.SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
        (tmp_path / "stuck").touch()
        (tmp_path / "screen").write_text("")
    if case == "scope":
        from sessions import VerbError
        from thread_public_transport import dispatch_barrier
        run = Tmux.run

        async def probe(awaitable):
            try:
                await awaitable
            except VerbError as exc:
                probes.append(exc.code)
            else:
                probes.append("allowed")

        async def inspect_guard(self, *args, **kwargs):
            result = await run(self, *args, **kwargs)
            if args[0] == "load-buffer":
                other = Tmux(tmux, ssh_bin=ssh, ssh_target="other")
                await probe(asyncio.create_task(self.capture("fixture")))
                await probe(other.capture("fixture"))
                await probe(self.capture("other"))
                await probe(other.stage_text(str(tmp_path / "other" / "body"), b"unrelated"))
                with dispatch_barrier(tmp_path / "fixture.db"):
                    await probe(self.capture("fixture"))
            return result

        monkeypatch.setattr(Tmux, "run", inspect_guard)

    async def journey(h):
        await prepare(h)
        await enable(h)

        async def spawn(msg):
            row = await h.sessions.open(msg["host"], "fixture", provider="claude", pane_status="pane_alive",
                                        role="lead", visibility="default")
            return dict(type="spawn.ok", state="ready", session=row, stream_id=row["stream_id"])

        monkeypatch.setattr(h.server, "_on_spawn", spawn)
        monkeypatch.setattr(h.comms, "hosts", hosts)
        async with clients(h, tmp_path) as (_, (_, phone)):
            async with operator(h, phone) as client:
                chat = await client.rpc(SPAWN, request_id="plus", **dict(choice(), host=host))
                assert "chat" in chat, chat
                sid = chat["chat"]["stream_id"]
                msg = dict(to_stream_id=sid, text=text, request_id="same-key", optimistic_id="same-key")
                if case in {"retry", "reassigned"}:
                    block = tmp_path / "refuse-stage"
                    block.touch()
                    refused = await client.rpc("send", **msg)
                    assert refused.get("delivery") == "not_landed", refused
                    assert refused["reason"] == "prompt_stage_failed" and refused["phase"] == "not_started"
                    assert not refused.get("do_not_resubmit")
                    assert (await h.store.get_send_receipt(sid, "same-key"))["delivery"] == "not_landed"
                    assert not (tmp_path / "pasted").exists()
                    block.unlink()
                    if case == "reassigned":
                        desk = seat(h, SEAT_A)
                        await rpc(h, "thread.lead.clear", desk, thread_id=chat["thread_id"])
                        await rpc(h, "thread.lead.set", desk, thread_id=chat["thread_id"], stream=SEAT_B)
                elif case == "lost-reply":
                    # The phone disconnects after load-buffer but before paste-buffer.
                    run = Tmux.run

                    async def disconnect(self, *args, **kwargs):
                        done = await run(self, *args, **kwargs)
                        if args[0] == "load-buffer":
                            await client.ws.close()
                        return done

                    monkeypatch.setattr(Tmux, "run", disconnect)
                    with pytest.raises(ConnectionClosed):
                        await client.rpc("send", **msg)
                else:
                    if case == "paste-error":
                        (tmp_path / "refuse-paste").touch()
                    result = await client.rpc("send", **msg)
                    if case != "copy-mode":
                        assert result.get("delivery") == ("committed_pending_proof" if case == "paste-error"
                                                           else "landed"), result
                    assert bool(result.get("provider_queued")) == (case == "busy")

            async with operator(h, phone) as reconnected:
                replay = await reconnected.rpc("send", **msg)
                if case == "reassigned":
                    assert replay.get("error_code") == "thread_chat_stale", replay
                    assert not (tmp_path / "pasted").exists()
                    return
                if case == "lost-reply":
                    assert replay.get("coalesced") and replay["do_not_resubmit"], replay
                    async with asyncio.timeout(5):
                        while (row := await h.store.get_send_receipt(sid, "same-key"))["delivery"] == "accepted":
                            await asyncio.sleep(0.02)
                    assert row["submission_confirmed"] and row["receipt_id"] == replay["receipt_id"]
                elif case == "copy-mode":
                    pastes = (tmp_path / "calls").read_text().splitlines().count("paste-buffer")
                    assert (pastes, result["receipt_id"] == replay["receipt_id"]) == (1, True)
                    assert result["reason"] == "pane_in_mode" and replay["coalesced"]
                    for reply in (result, replay):
                        assert reply["delivery"] == "committed_pending_proof" and reply["do_not_resubmit"]
                elif case == "retry":
                    assert replay.get("submission_confirmed") and not replay.get("coalesced"), replay
                else:
                    assert replay["receipt_id"] == result["receipt_id"] and replay["coalesced"]
                    if case == "paste-error":
                        assert result["do_not_resubmit"] and replay["do_not_resubmit"]
            assert (tmp_path / "calls").exists(), "no transport invocation"
            calls = (tmp_path / "calls").read_text().splitlines()
            assert ("ssh" in calls) == remote
            assert calls.count("paste-buffer") == 1
            assert calls.count("send-keys") == {"paste-error": 0, "copy-mode": 2}.get(case, 1)
            if case == "scope":
                assert probes == ["thread_chat_transport_mismatch"] * 4 + ["thread_public_append_remote_deferred"]
                assert not (tmp_path / "other" / "body").exists()
            assert (tmp_path / "pasted").read_text() == text

    _run(tmp_path, journey, front_desk=True)


def test_public_guard_still_refuses_remote_tmux(tmp_path):
    import asyncio
    from sessions import VerbError
    from thread_public_transport import dispatch_barrier
    from tmux_transport import Tmux

    with dispatch_barrier(tmp_path / "store.db"):
        with pytest.raises(VerbError) as error:
            asyncio.run(Tmux(ssh_target="fixture", ssh_bin="/usr/bin/false").capture("fixture"))
        assert error.value.code == "thread_public_append_remote_deferred"
