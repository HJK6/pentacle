"""A Plus thread follows its agent title, and its lead learns once how to name and file it."""
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from sessions import VerbError
from spawnctl import SpawnCtl
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_send_semantics import HOST
from test_spawn_idempotency_key_honoring import _TokenTmux, _native_machine
from test_thread_direct import close_lead, install_transcript, native_event, prepare
from test_thread_record import enable, rpc
from test_thread_spawn import SPAWN, choice
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
TITLE = "Pentacle sprint retrospective"


class NativePane(_TokenTmux):
    commands = []

    async def capture(self, name):
        return "❯\n⏵⏵ bypass permissions"

    async def new_session(self, name, command, cwd=None, env=None):
        NativePane.commands.append(command)
        return await super().new_session(name, command, cwd=cwd, env=env)


def lanes(stream):
    def insert(conn):
        with conn:
            for lane, owner, title, state in (("wl-plus", stream, "Plus lane", "active"),
                                              ("wl-done", stream, "Done lane", "done"),
                                              ("wl-foreign", "foreign:assistant", "Foreign", "active")):
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES (?,?,'execution',?,?,'2026-01-01','2026-01-01')""", (lane, owner, title, state))
    return insert


@asynccontextmanager
async def plus_chat(h, tmp_path, monkeypatch, *, titled_before_bind=False):
    _, filing = await prepare(h)
    monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=NativePane(),
                                                       machine=_native_machine(tmp_path)))
    await enable(h)
    # The exact-lead home-lane path runs with append v2 on and evolution writes off.
    await rpc(h, "setting.set", name="thread.append.v2.enabled", value="on")
    await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
    await h.store.submit(lanes(h.ledger.composite_stream))
    if titled_before_bind:
        # The agent titles itself after the ready snapshot and before the thread exists.
        original = h.server._on_await_spawn

        async def titled(msg):
            result = await original(msg)
            if result.get("state") == "ready":
                await h.server._on_rename({"stream_id": result["stream_id"], "display_name": TITLE})
            return result

        monkeypatch.setattr(h.server, "_on_await_spawn", titled)
    async with clients(h, tmp_path) as (_, (_, phone)):
        async with operator(h, phone) as client:
            started = await client.rpc(SPAWN, request_id="plus-title-lane", **choice())
            assert started.get("type") == SPAWN + ".ok", started
            yield client, filing, started["thread_id"], started["chat"]


async def title_of(client, identity):
    return (await client.rpc("thread_ledger.thread.show", thread_id=identity))["title"]


async def status_switch(h, value):
    await rpc(h, "setting.set", name="thread.status.enforcement.enabled", value=value)


def lead_auth(binding):
    return {"token_verified": True, "stream_id": binding["stream_id"], "session_generation": binding["generation"]}


async def notices(h, binding):
    return await h.store.submit(lambda conn: {row["notice_id"]: dict(row) for row in conn.execute(
        """SELECT * FROM v2_outbound_notices WHERE recipient_stream_id=?
           AND kind IN ('thread_plus_title','thread_lane')""", (binding["stream_id"],))})


def job_for(h, binding):
    """The real nudge pass over the real lead row, with an idle capture of its current generation."""
    from ledger import NudgeConfig, NudgeJob
    from outbound_notices import OutboundNoticeQueue

    queue = OutboundNoticeQueue(h.store, h.server.comms)
    queue.thread_ledger = h.ledger
    comms = type("OrdinaryNudges", (), {"tell": AsyncMock(return_value={})})()
    job = NudgeJob(h.server.sessions, comms, h.store, NudgeConfig(compact_enabled=False), outbound=queue)
    generation, stamp = binding["generation"], time.time() - 1

    def row(sid):
        live = h.server.sessions.get(sid)
        return live and {**live, "working": False, "local_mirror": True, "mirror_generation": generation,
                         "capture_liveness": "idle", "operator_activity_at": stamp,
                         "operator_activity_generation": generation, "genuine_activity_at": stamp}

    job.sessions = type("IdleLead", (), {"get": lambda self, sid: row(sid),
                                         "list_open": lambda self: [row(binding["stream_id"])]})()
    return job, queue, comms


@pytest.mark.parametrize("order", ["after-binding", "before-binding"])
def test_thread_follows_agent_title_until_someone_names_it(tmp_path, monkeypatch, order):
    import thread_chat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch, titled_before_bind=order == "before-binding") as (
                client, _, identity, binding):
            sid = binding["stream_id"]
            if order == "after-binding":
                assert await title_of(client, identity) == f"New chat · {HOST}"
                # A title above the word limit names neither the chat nor its thread.
                with pytest.raises(VerbError, match="at most 5"):
                    await h.server._on_rename({"stream_id": sid, "display_name": "Notes of the last Pentacle sprint"})
                assert await title_of(client, identity) == f"New chat · {HOST}"
                await h.server._on_rename({"stream_id": sid, "display_name": TITLE})
            assert await title_of(client, identity) == TITLE
            # The copy happens once. A later agent title, or a repeated copy, leaves the name.
            await h.server._on_rename({"stream_id": sid, "display_name": "Sprint retro notes"})
            assert await h.store.submit(lambda conn: thread_chat.follow_title(
                conn, h.ledger, sid, binding["generation"])) is None
            assert await title_of(client, identity) == TITLE
            await client.rpc("thread_ledger.thread.rename", thread_id=identity, title="Operator name")
            await h.server._on_rename({"stream_id": sid, "display_name": "Agent overwrite"})
            assert await title_of(client, identity) == "Operator name"
            # Nothing reached the pane: the first operator turn is still the first input.
            assert h.inputs_at(sid) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("manual", [False, True])
def test_provisional_first_message_name_upgrades_once_to_the_agent_title(tmp_path, monkeypatch, manual):
    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, _, identity, binding):
            sid = binding["stream_id"]
            install_transcript(h, monkeypatch)
            sent = await client.rpc("send", to_stream_id=sid, request_id="first-real-input",
                                    optimistic_id="first-real-input", text="Plan the sprint retrospective")
            assert sent.get("submission_confirmed"), sent
            # The daemon's first-turn session title names the thread provisionally.
            assert await title_of(client, identity) == "Plan the sprint retrospective"
            if manual:
                await client.rpc("thread_ledger.thread.rename", thread_id=identity, title="Operator name")
            await h.server._on_rename({"stream_id": sid, "display_name": TITLE})
            chosen = "Operator name" if manual else TITLE
            assert await title_of(client, identity) == chosen
            # The single upgrade is spent. Further agent titles never rename the thread.
            await h.server._on_rename({"stream_id": sid, "display_name": "Another retitle"})
            assert await title_of(client, identity) == chosen

    _run(tmp_path, journey, front_desk=True)


def test_lead_titling_itself_learns_its_thread_and_files_it_without_pane_input(tmp_path, monkeypatch):
    import launch
    from sessions import VerbError
    from test_thread_leads import seat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, lead = binding["stream_id"], lead_auth(binding)
            # The Plus launch carries the private, conditional filing instruction.
            assert any(launch.VISIBLE_SESSION_METADATA_INSTRUCTION in command for command in NativePane.commands)
            titled = await h.server._on_rename({"stream_id": sid, "display_name": TITLE, "_auth_context": lead})
            assert titled["thread"] == {"thread_id": identity, "filing_sequence": 0}
            # No grant for an unverified caller, nor for another seat titling itself.
            assert "thread" not in await h.server._on_rename({"stream_id": sid, "display_name": TITLE})
            other = await seat(h)
            await h.sessions.refresh()
            assert "thread" not in await h.server._on_rename(
                {"stream_id": other["stream_id"], "display_name": "Other", "_auth_context": other})
            shown = await rpc(h, "thread.show", lead, thread_id=identity, include_context=True)
            assert shown["filing"]["sequence"] == 0
            # Only open first-class lanes on this desk, by id and name.
            assert shown["lane_choices"] == [{"lane_id": "wl-plus", "title": "Plus lane"}]
            assert "lane wl-plus Plus lane" in shown["text"]
            with pytest.raises(VerbError):
                await rpc(h, "thread.show", other, thread_id=identity, include_context=True)
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await rpc(h, "thread.list", lead)
            filed = await rpc(h, "thread.file", lead, thread_id=identity, filing_mode="home_lane_v1",
                              home_lane="wl-plus", expected_filing=titled["thread"]["filing_sequence"])
            assert filed["home_lane"] == "wl-plus"
            assert "lane_choices" not in await rpc(h, "thread.show", lead, thread_id=identity, include_context=True)
            assert "thread" not in await h.server._on_rename({"stream_id": sid, "display_name": TITLE, "_auth_context": lead})
            # The first operator turn is still the first and only pane input.
            assert h.inputs_at(sid) == 0
            install_transcript(h, monkeypatch)
            sent = await client.rpc("send", to_stream_id=sid, request_id="first-real-input",
                                    optimistic_id="first-real-input", text="First user input")
            assert sent.get("submission_confirmed"), sent
            await native_event(h, sid, "First response", "assistant", "first-final")
            await filing.tick()
            assert h.inputs_at(sid) == 1 and h.tmux.inputs[0][1] == "First user input"
            page = await client.rpc("thread_ledger.timeline", thread=identity, full=True)
            direct = [row for row in page["entries"] if row["subject_kind"].startswith("direct_")]
            assert sorted(row["subject_kind"] for row in direct) == ["direct_message", "direct_reply"], page

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("status", ["default", "off"])
def test_title_and_lane_reminders_come_once_after_the_usual_grace(tmp_path, monkeypatch, status):
    """Beside them the lead hears of its status card only when the reminders of its thread are switched off."""
    async def journey(h):
        # Without the first-turn provisional session title, the thread keeps its placeholder.
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid = binding["stream_id"]
            job, _, ordinary = job_for(h, binding)
            install_transcript(h, monkeypatch)
            if status == "off":
                await status_switch(h, "off")

            async def turns(*names):
                for name in names:
                    sent = await client.rpc("send", to_stream_id=sid, request_id="input-" + name,
                                            optimistic_id="input-" + name, text="Operator " + name)
                    assert sent.get("submission_confirmed"), sent
                    await native_event(h, sid, "Answer " + name, "assistant", "answer-" + name)
                    await filing.tick()

            await turns("one")
            await job.run_pass()
            # One operator turn is inside the usual grace: no reminder yet.
            assert await notices(h, binding) == {}
            await turns("two")
            await job.run_pass()
            await job.run_pass()
            await job.run_pass()
            rows = await notices(h, binding)
            title, lane = f"plus-title-{identity}:{binding['generation']}", f"plus-lane-{identity}:{binding['generation']}"
            assert set(rows) == {title, lane}
            assert rows[title]["kind"] == "thread_plus_title" and rows[lane]["kind"] == "thread_lane"
            assert all(rows[key]["delivered_at"] for key in (title, lane))
            # The ordinary title nudge never duplicated the unresolved Plus title, alone or combined.
            from ledger import NUDGE_TITLE_TEXT
            ordinary.tell.assert_not_awaited()
            cards = await h.store.submit(lambda conn: [row[0] for row in conn.execute(
                "SELECT body FROM v2_outbound_notices WHERE recipient_stream_id=? AND kind LIKE 'status_card%'", (sid,))])
            assert not any(NUDGE_TITLE_TEXT in body for body in cards)
            assert bool(cards) == (status == "off")
            # A restarted daemon reads the durable notices and sends nothing new.
            fresh, _, again = job_for(h, binding)
            await fresh.run_pass()
            assert set(await notices(h, binding)) == {title, lane}
            again.tell.assert_not_awaited()
            assert await title_of(client, identity) == f"New chat · {HOST}"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("status", ["default", "off"])
def test_a_plus_lead_is_reminded_of_the_status_of_its_thread(tmp_path, monkeypatch, status):
    """What stands in for the card: one reminder after the turn that left a message without a saved status."""
    import json

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid = binding["stream_id"]
            _, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            if status == "off":
                await status_switch(h, "off")
            h.sessions.apply_live(sid, working=True)
            sent = await client.rpc("send", to_stream_id=sid, request_id="plan", optimistic_id="plan", text="Plan the sprint")
            assert sent.get("submission_confirmed"), sent
            await filing.tick()
            await native_event(h, sid, "Here is the plan", "assistant", "answer")
            h.sessions.apply_live(sid, working=False)
            if turn := getattr(h.server, "_thread_status_turns", {}).get(sid):
                await turn
            rows = await h.store.submit(lambda conn: [dict(row) for row in conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE recipient_stream_id=? AND kind='thread_status_reminder'", (sid,))])
            assert len(rows) == (status != "off")
            for row in rows:
                assert [item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]] == ["plan"]
                await queue.deliver_now(row["notice_id"])
                assert h.inputs_at(sid) == 2

    _run(tmp_path, journey, front_desk=True)


def test_provisional_name_still_gets_one_title_and_one_lane_reminder(tmp_path, monkeypatch):
    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, _, ordinary = job_for(h, binding)
            install_transcript(h, monkeypatch)
            for name in ("one", "two"):
                sent = await client.rpc("send", to_stream_id=sid, request_id="input-" + name,
                                        optimistic_id="input-" + name, text="Plan the sprint retrospective " + name)
                assert sent.get("submission_confirmed"), sent
                await native_event(h, sid, "Answer " + name, "assistant", "answer-" + name)
                await filing.tick()
            # The daemon's first-turn summary is only a provisional name. The agent never titled.
            assert await title_of(client, identity) == "Plan the sprint retrospective one"
            for _ in range(4):
                await job.run_pass()
            title, lane = f"plus-title-{identity}:{generation}", f"plus-lane-{identity}:{generation}"
            rows = await notices(h, binding)
            assert set(rows) == {title, lane} and all(rows[key]["delivered_at"] for key in rows)
            # The reminder never promoted the summary to a chosen name. The agent's title still upgrades it once.
            assert await title_of(client, identity) == "Plan the sprint retrospective one"
            ordinary.tell.assert_not_awaited()
            await h.server._on_rename({"stream_id": sid, "display_name": TITLE})
            assert await title_of(client, identity) == TITLE
            await job.run_pass()
            assert set(await notices(h, binding)) == {title, lane}

    _run(tmp_path, journey, front_desk=True)


def test_lane_choices_are_only_for_a_proved_plus_lead(tmp_path):
    from test_thread_lane_filing import home_only_setup
    from test_thread_publish_tags import run

    async def body(h):
        _, identity, lead = await home_only_setup(h)
        # An ordinary unfiled thread's lead keeps its filing authority without the Plus hint.
        shown = await rpc(h, "thread.show", lead, thread_id=identity, include_context=True)
        assert shown["filing"]["sequence"] == 0 and "lane_choices" not in shown
        filed = await rpc(h, "thread.file", lead, thread_id=identity, filing_mode="home_lane_v1",
                          home_lane=None, expected_filing=0)
        assert filed["home_lane"] is None
        # Its empty clear stays an ordinary no-op: no filing and no recorded decline.
        import thread_organization as organization
        assert filed["sequence"] == 0
        assert await h.store.submit(lambda conn: organization._declined(conn, identity)) is False

    run(tmp_path, body)


@pytest.mark.parametrize("provisional", [False, True])
def test_queued_title_prompt_after_provisional_name_until_a_rename(tmp_path, monkeypatch, provisional):
    import thread_chat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, _, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            _, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            sent = await client.rpc("send", to_stream_id=sid, request_id="first-real-input",
                                    optimistic_id="first-real-input", text="Plan the sprint retrospective")
            assert sent.get("submission_confirmed"), sent
            if not provisional:
                await client.rpc("thread_ledger.thread.rename", thread_id=identity, title="Operator name")
            notice = "title-check-" + identity
            await queue.enqueue(kind=thread_chat.PLUS_TITLE, dedupe_key=notice, tell_id=notice, recipient_stream_id=sid,
                                body="title?", metadata={"recipient_generation": generation, "thread_id": identity})
            # A provisional name is still missing a title. An explicit rename resolves it.
            assert await queue.deliver_now(notice) == provisional
            assert bool((await notices(h, binding))[notice]["terminal_at"]) != provisional

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["filed", "cleared", "named", "closed"])
def test_queued_prompts_recheck_at_delivery(tmp_path, monkeypatch, change):
    import thread_chat
    import thread_organization as organization

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, _, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            _, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            lane, title = "lane-check-" + identity, "title-check-" + identity

            def queue_lane(conn):
                with conn:
                    return organization.queue_lane_notice(conn, h.ledger, identity, lane, "lane?", source="plus")

            assert await h.store.submit(queue_lane) == binding
            assert await h.store.submit(queue_lane) is None  # once only

            def unknown(conn):
                with conn:
                    return organization.queue_lane_notice(conn, h.ledger, identity, "x-" + lane, "lane?", source="other")

            assert await h.store.submit(unknown) is None  # an unknown producer fails closed
            await queue.enqueue(kind=thread_chat.PLUS_TITLE, dedupe_key=title, tell_id=title, recipient_stream_id=sid,
                                body="title?", metadata={"recipient_generation": generation, "thread_id": identity})
            lead = lead_auth(binding)
            if change in {"filed", "cleared"}:
                filed = await rpc(h, "thread.file", lead, thread_id=identity, filing_mode="home_lane_v1",
                                  home_lane="wl-plus", expected_filing=0)
                if change == "cleared":
                    await rpc(h, "thread.file", lead, thread_id=identity, filing_mode="home_lane_v1",
                              home_lane=None, expected_filing=filed["sequence"])
            if change == "named":
                await client.rpc("thread_ledger.thread.rename", thread_id=identity, title="Operator name")
            if change == "closed":
                await close_lead(h, binding)

            def counted(conn):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET attempts=2 WHERE notice_id IN (?,?)", (lane, title))

            # A counted earlier attempt without a delivery receipt is still rechecked.
            await h.store.submit(counted)
            # Each prompt delivers only while its own step is still missing for this lead.
            assert await queue.deliver_now(lane) == (change == "named")
            assert await queue.deliver_now(title) == (change in {"filed", "cleared"})
            rows = await notices(h, binding)
            assert bool(rows[lane]["terminal_at"]) == (change != "named")
            assert bool(rows[title]["terminal_at"]) == (change in {"named", "closed"})
            assert h.inputs_at(sid) == (0 if change == "closed" else 1)
            # An explicit clear is a choice: no new lane prompt can be queued.
            assert (await h.store.submit(lambda conn: organization.unfiled_lead(conn, h.ledger, identity)) is None) == (
                change != "named")

    _run(tmp_path, journey, front_desk=True)


def test_prompt_commands_parse_as_the_exact_lead_cli():
    import re
    import shlex

    from agent_orch import cli
    import launch
    import thread_chat

    identity = "thr-" + "a" * 32
    texts = (thread_chat.title_text(identity), thread_chat.lane_text(identity))
    assert texts[1].endswith("\n" + launch.PRIVATE_WORK_INSTRUCTION)
    commands = {line.removeprefix("agent-orch ") for text in texts for line in text.splitlines()
                if line.startswith("agent-orch ")}
    # The launch instruction's commands, with the values agent-orch title prints.
    instruction = launch.VISIBLE_SESSION_METADATA_INSTRUCTION
    commands |= {command.removeprefix("agent-orch ").replace("<thread_id>", identity).replace(
        "<filing_sequence>", "0").replace("<lane_id>", "LANE_ID") for command in re.findall(r"`(agent-orch [^`]+)`", instruction)
        if "thread-ledger" in command}
    parsed = {}
    for command in commands:
        args = cli.build_parser().parse_args(shlex.split(command.replace("<succinct durable goal>", "Goal")))
        parsed[getattr(args, "ledger_action", None) or command.split()[0]] = args
    assert set(parsed) == {"title", "thread.show", "thread.file"}
    assert parsed["thread.show"].include_context and parsed["thread.show"].json
    assert parsed["thread.file"].filing_mode == "home_lane_v1" and parsed["thread.file"].expected_filing == 0
    assert parsed["thread.file"].thread_id == parsed["thread.show"].thread_id == identity


async def two_turns(h, client, filing, sid, first=TITLE):
    for i, text in enumerate((first, "Get started")):
        key = f"op-message-{i}"
        sent = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key, text=text)
        assert sent.get("submission_confirmed"), sent
        await native_event(h, sid, f"Answer {i}", "assistant", "answer-" + key)
        await filing.tick()


@pytest.mark.parametrize("via", ["seat", "thread"])
def test_choosing_the_provisional_text_names_the_thread(tmp_path, monkeypatch, via):
    import thread_chat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid)
            missing = lambda: h.store.read_feature(lambda conn: thread_chat.title_missing(conn, identity))
            assert await title_of(client, identity) == TITLE and await missing()
            # A replayed follow, as after a bind, is not a choice.
            await thread_chat.follow(h.ledger, sid)
            assert await missing()
            notice = "title-check-" + identity
            await queue.enqueue(kind=thread_chat.PLUS_TITLE, dedupe_key=notice, tell_id=notice, recipient_stream_id=sid,
                                body="title?", metadata={"recipient_generation": generation, "thread_id": identity})
            if via == "seat":
                await h.server._on_rename({"stream_id": sid, "display_name": TITLE, "_auth_context": lead_auth(binding)})
            else:
                # The same-text manual rename is a no-op event but still a choice.
                await client.rpc("thread_ledger.thread.rename", thread_id=identity, title=TITLE)
            assert not await missing()
            # The queued prompt is stale, no new one comes, and a later title keeps the chosen name.
            assert await queue.deliver_now(notice) is False
            await job.run_pass()
            await job.run_pass()
            assert [row["kind"] for row in (await notices(h, binding)).values() if row["delivered_at"]] == ["thread_lane"]
            await h.server._on_rename({"stream_id": sid, "display_name": "Unrelated retitle"})
            assert await title_of(client, identity) == TITLE

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("tracked", [True, False])
def test_first_message_title_stays_provisional_after_a_missed_follow(tmp_path, monkeypatch, tracked):
    import hashlib
    import thread_chat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid = binding["stream_id"]
            job, _, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            if not tracked:
                # A thread from a daemon that predates origin tracking.
                await h.store.submit(lambda conn: (conn.execute(
                    "DELETE FROM v2_thread_title_origins WHERE thread_id=?", (identity,)), conn.commit()))
            # Only the bootstrap's own follow is lost, as in a crash right after the session title.
            monkeypatch.setattr(h.server, "_follow_thread_title", AsyncMock())
            await two_turns(h, client, filing, sid)
            assert await title_of(client, identity) == f"New chat · {HOST}"
            # The nudge pass's repair copies the recorded origin only provisionally.
            await job.run_pass()
            assert await title_of(client, identity) == TITLE
            assert await h.store.read_feature(lambda conn: thread_chat.title_missing(conn, identity))
            origins = await h.store.read_feature(lambda conn: [tuple(row) for row in conn.execute(
                "SELECT stream_id,generation,digest FROM v2_thread_title_origins")])
            # Only a digest, bound to the exact Plus binding, never the raw first message.
            assert origins == ([(sid, binding["generation"], hashlib.sha256(TITLE.encode()).hexdigest())]
                               if tracked else [])
            if tracked:
                await h.server.sessions.rename(*sid.split(":", 1), "Actual chosen goal")
                await thread_chat.follow(h.ledger, sid)
            else:
                # Untracked text is never promoted on its own. An explicit title still names the thread.
                await h.server.sessions.rename(*sid.split(":", 1), "Another copy")
                await thread_chat.follow(h.ledger, sid)
                assert await h.store.read_feature(lambda conn: thread_chat.title_missing(conn, identity))
                monkeypatch.setattr(h.server, "_follow_thread_title", type(h.server)._follow_thread_title.__get__(h.server))
                await h.server._on_rename({"stream_id": sid, "display_name": "Actual chosen goal"})
            assert await title_of(client, identity) == "Actual chosen goal"
            assert not await h.store.read_feature(lambda conn: thread_chat.title_missing(conn, identity))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("earlier", ["title_nudge", "title_nudge_delivered", "combined", "cooldown"])
def test_one_title_reminder_per_generation_across_kinds(tmp_path, monkeypatch, earlier):
    from ledger import NUDGE_KIND_TITLE, NUDGE_TITLE_TEXT

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            if earlier.startswith("title_nudge"):
                await queue.enqueue(kind="title_nudge", dedupe_key="legacy-title", tell_id="legacy-title",
                                    recipient_stream_id=sid, body=NUDGE_TITLE_TEXT,
                                    metadata={"recipient_generation": generation})
                if earlier == "title_nudge_delivered":
                    assert await queue.deliver_now("legacy-title")
            elif earlier == "combined":
                # Legacy combined cards carry no generation.
                await queue.enqueue(kind="status_card_combined", dedupe_key="legacy-card", tell_id="legacy-card",
                                    recipient_stream_id=sid, body=NUDGE_TITLE_TEXT, metadata={"producer": "nudge_job"})
            else:
                await h.store.record_nudge(sid, NUDGE_KIND_TITLE, time.time() - 1, "")
            await job.run_pass()
            await job.run_pass()
            assert {row["kind"] for row in (await notices(h, binding)).values()} == {"thread_lane"}

    _run(tmp_path, journey, front_desk=True)


def test_plus_title_reminder_retires_a_later_ordinary_one_and_starts_the_cooldown(tmp_path, monkeypatch):
    from ledger import NUDGE_KIND_TITLE, NUDGE_TITLE_TEXT

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            started = time.time()
            await job.run_pass()
            title = f"plus-title-{identity}:{generation}"
            assert (await notices(h, binding))[title]["delivered_at"]
            state = (await h.store.nudge_states())[(sid, NUDGE_KIND_TITLE)]
            assert state["last_nudged_at"] >= started
            inputs = h.inputs_at(sid)
            await queue.enqueue(kind="title_nudge", dedupe_key="late-title", tell_id="late-title",
                                recipient_stream_id=sid, body=NUDGE_TITLE_TEXT,
                                metadata={"recipient_generation": generation})
            assert await queue.deliver_now("late-title") is False
            row = await h.store.outbound_notice_for_dedupe("late-title")
            assert row["terminal_reason"].startswith("title_nudge_stale") and h.inputs_at(sid) == inputs

    _run(tmp_path, journey, front_desk=True)


def test_private_prompts_never_return_a_delivery_outcome():
    import store_routing

    assert store_routing.PRIVATE_PROMPT_KINDS >= {"thread_plus_title", "thread_lane"}
    for kind in ("thread_plus_title", "thread_lane"):
        assert not any(store_routing.adverse_terminal(kind, reason, None)
                       for reason in store_routing.ADVERSE_TERMINAL_REASONS)
        assert not any(store_routing.adverse_terminal(kind, "x", code)
                       for code in store_routing.ADVERSE_TRANSPORT_CODES)
    assert store_routing.adverse_terminal("title_nudge", "unproved_after_deadline: x", None)


@pytest.mark.parametrize("kind", ["thread_plus_title", "thread_lane"])
@pytest.mark.parametrize("loss", ["expiry", "generation"])
def test_unproved_private_prompt_keeps_its_reason_without_an_outcome(tmp_path, monkeypatch, kind, loss):
    import thread_chat
    import thread_organization as organization
    from test_outbound_notices import _DelayedUserProof

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, _, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            _, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            notice = f"{kind}-check-{identity}"
            if kind == thread_chat.PLUS_TITLE:
                await queue.enqueue(kind=kind, dedupe_key=notice, tell_id=notice, recipient_stream_id=sid,
                                    body=thread_chat.title_text(identity),
                                    metadata={"recipient_generation": generation, "thread_id": identity})
            else:
                def queue_lane(conn):
                    with conn:
                        return organization.queue_lane_notice(conn, h.ledger, identity, notice,
                                                              thread_chat.lane_text(identity), source="plus")

                assert await h.store.submit(queue_lane) == binding
            proof = _DelayedUserProof()
            h.server.comms.submission_proof = proof
            await queue.deliver_now(notice)
            if loss == "generation":
                await close_lead(h, binding)
            queue._past_settle_deadline = lambda row: True
            await queue.deliver_now(notice)
            row = (await notices(h, binding))[notice]
            assert row["terminal_reason"] and not row["delivered_at"]
            outcome = await h.store.outbound_notice_for_dedupe("outcome:" + notice)
            assert outcome is None
            assert h.inputs_at(sid) == 1

    _run(tmp_path, journey, front_desk=True)


def test_lead_clearing_a_never_filed_lane_answers_the_lane_reminder(tmp_path, monkeypatch):
    import thread_organization as organization

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            lane = f"plus-lane-{identity}:{generation}"

            def queue_lane(conn):
                with conn:
                    return organization.queue_lane_notice(conn, h.ledger, identity, lane, "lane?", source="plus")

            assert await h.store.submit(queue_lane) == binding
            cleared = await rpc(h, "thread.file", lead_auth(binding), thread_id=identity, filing_mode="home_lane_v1",
                                home_lane=None, expected_filing=0)
            # The filing itself is unchanged: still sequence 0, no lane.
            assert cleared["sequence"] == 0 and cleared["home_lane"] is None
            assert await h.store.read_feature(lambda conn: organization.unfiled_lead(conn, h.ledger, identity)) is None
            # The queued prompt is stale, and a restarted pass queues none.
            assert await queue.deliver_now(lane) is False
            await two_turns(h, client, filing, sid)
            fresh, _, _ = job_for(h, binding)
            await fresh.run_pass()
            await fresh.run_pass()
            rows = await notices(h, binding)
            assert rows[lane]["terminal_at"] and not any(
                row["delivered_at"] for row in rows.values() if row["kind"] == "thread_lane")
            # Filing a lane later still works from the same sequence.
            filed = await rpc(h, "thread.file", lead_auth(binding), thread_id=identity, filing_mode="home_lane_v1",
                              home_lane="wl-plus", expected_filing=0)
            assert filed["home_lane"] == "wl-plus"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("status", ["default", "off"])
def test_queued_combined_card_beside_a_plus_title_keeps_only_the_card(tmp_path, monkeypatch, status):
    """With the reminders of its thread the lead needs no card either."""
    from ledger import NUDGE_CARD_TEXT, NUDGE_TITLE_TEXT

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            await job.run_pass()
            assert (await notices(h, binding))[f"plus-title-{identity}:{generation}"]["delivered_at"]
            inputs = h.inputs_at(sid)
            if status == "off":
                await status_switch(h, "off")
            # A legacy combined card queued before the upgrade.
            await queue.enqueue(kind="status_card_combined", dedupe_key="legacy-card", tell_id="legacy-card",
                                recipient_stream_id=sid, body="\n".join((NUDGE_TITLE_TEXT, NUDGE_CARD_TEXT)),
                                metadata={"producer": "nudge_job"})
            assert await queue.deliver_now("legacy-card") is False
            ended = (await h.store.outbound_notice_for_dedupe("legacy-card"))["terminal_reason"]
            assert ended.startswith("title_nudge_stale" if status == "off" else "thread_status_card_exempt")
            card = await h.store.outbound_notice_for_dedupe("legacy-card:card")
            if status != "off":
                assert card is None and h.inputs_at(sid) == inputs
                return
            assert card["kind"] == "status_card" and NUDGE_TITLE_TEXT not in card["body"]
            assert NUDGE_CARD_TEXT in card["body"] and h.inputs_at(sid) == inputs

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("proof", ["delivered", "unproved"])
def test_delivered_direct_title_tell_counts_for_its_generation_only(tmp_path, monkeypatch, proof):
    import json
    from ledger import NUDGE_KIND_TITLE, NUDGE_TITLE_TEXT

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, _, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            tell_id = f"nudge:{NUDGE_KIND_TITLE}:{sid}:1"
            if proof == "delivered":
                # The ordinary direct title tell, with its retained delivery proof.
                await h.server.comms.tell({"tell_id": tell_id, "stream_id": sid, "message": NUDGE_TITLE_TEXT})
            else:
                envelope = {"reply": {"tell_id": tell_id, "delivery_status": "proof_unavailable"},
                            "delivery": {"tell_id": tell_id, "delivery_status": "proof_unavailable", "to_stream_id": sid,
                                         "submission_confirmed": False, "proof_generation": generation}}
                await h.store.submit(lambda conn: (conn.execute(
                    "INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES (?,?,?)",
                    (tell_id, json.dumps(envelope), time.time())), conn.commit()))
                # Delivered proof for adjacent stream names is never this stream's.
                for other in (f"nudge:{NUDGE_KIND_TITLE}:{sid}x:1", f"nudge:{NUDGE_KIND_TITLE}:{sid[:-1]}:1"):
                    adjacent = {"delivery": {"tell_id": other, "delivery_status": "delivered",
                                             "submission_confirmed": True, "proof_generation": generation}}
                    await h.store.submit(lambda conn: (conn.execute(
                        "INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES (?,?,?)",
                        (other, json.dumps(adjacent), time.time())), conn.commit()))
            # The shared cooldown has long elapsed.
            await h.store.record_nudge(sid, NUDGE_KIND_TITLE, time.time() - job.config.cooldown_s - 60, "")
            await job.run_pass()
            await job.run_pass()
            kinds = {row["kind"] for row in (await notices(h, binding)).values() if row["delivered_at"]}
            assert ("thread_plus_title" in kinds) == (proof == "unproved")
            # The proof belongs to this generation only.
            row = job.sessions.get(sid)
            assert await job._title_reminded({**row, "session_generation": "next"}, set(), direct=True) is False

    _run(tmp_path, journey, front_desk=True)


def test_failing_title_origin_keeps_the_first_status_card(tmp_path, monkeypatch):
    import thread_chat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, _, identity, binding):
            sid = binding["stream_id"]
            install_transcript(h, monkeypatch)

            def broken(*args):
                raise RuntimeError("origin store unavailable")

            monkeypatch.setattr(thread_chat, "record_origin", broken)
            sent = await client.rpc("send", to_stream_id=sid, request_id="first-real-input",
                                    optimistic_id="first-real-input", text="Plan the sprint retrospective")
            assert sent.get("submission_confirmed"), sent
            session = h.server.sessions.get(sid)
            # The card still lands. Without its origin the title waits for the agent.
            assert session["status_card"]["goal"] == "Plan the sprint retrospective"
            assert not str(session.get("title") or "").strip()
            assert await title_of(client, identity) == f"New chat · {HOST}"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("source", ["agent", "manual"])
@pytest.mark.parametrize("order", ["chosen-before-fill", "chosen-after-fill"])
def test_a_chosen_title_wins_any_interleaving_with_the_first_message_title(tmp_path, monkeypatch, order, source):
    import asyncio
    import thread_chat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as (client, _, identity, binding):
            sid = binding["stream_id"]
            install_transcript(h, monkeypatch)
            write, follow = h.ledger.write, h.server._follow_thread_title
            paused, resume = asyncio.Event(), asyncio.Event()

            async def pause_origin(fn, *args, **kwargs):
                result = await write(fn, *args, **kwargs)
                if order == "chosen-before-fill" and "record_origin" in fn.__code__.co_names:
                    # The origin committed. The chosen title lands before the bootstrap fills.
                    paused.set()
                    await asyncio.wait_for(resume.wait(), 5)
                return result

            async def pause_follow(*args, **kwargs):
                if kwargs.get("explicit"):
                    if order == "chosen-before-fill":
                        # The chosen rename committed. Its follow waits for the whole bootstrap.
                        resume.set()
                        await asyncio.wait_for(released.wait(), 5)
                elif order == "chosen-after-fill":
                    # The bootstrap filled the empty title. Its follow waits for the chosen title.
                    paused.set()
                    await asyncio.wait_for(resume.wait(), 5)
                return await follow(*args, **kwargs)

            released = asyncio.Event()
            monkeypatch.setattr(h.ledger, "write", pause_origin)
            monkeypatch.setattr(h.server, "_follow_thread_title", pause_follow)
            first = asyncio.create_task(client.rpc("send", to_stream_id=sid, request_id="first-turn",
                                                   optimistic_id="first-turn", text="Please investigate the spreadsheet"))
            await asyncio.wait_for(paused.wait(), 5)
            rename = {"stream_id": sid, "display_name": TITLE}
            rename.update({"source": "manual"} if source == "manual" else {"_auth_context": lead_auth(binding)})
            naming = asyncio.create_task(h.server._on_rename(rename))
            if order == "chosen-after-fill":
                await naming
                resume.set()
            sent = await first
            released.set()
            await naming
            assert sent.get("submission_confirmed"), sent
            assert h.sessions.get(sid)["title"] == TITLE
            assert await title_of(client, identity) == TITLE
            assert not await h.store.read_feature(lambda conn: thread_chat.title_missing(conn, identity))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["title_nudge", "status_card_combined"])
def test_unreserved_retry_beside_a_plus_title_is_rechecked(tmp_path, monkeypatch, kind):
    from ledger import NUDGE_CARD_TEXT, NUDGE_TITLE_TEXT

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            await job.run_pass()
            assert (await notices(h, binding))[f"plus-title-{identity}:{generation}"]["delivered_at"]
            await status_switch(h, "off")  # Otherwise no lead gets a card.
            inputs = h.inputs_at(sid)
            body, meta = ((NUDGE_TITLE_TEXT, {"recipient_generation": generation}) if kind == "title_nudge"
                          else ("\n".join((NUDGE_TITLE_TEXT, NUDGE_CARD_TEXT)), {"producer": "nudge_job"}))
            await queue.enqueue(kind=kind, dedupe_key="late", tell_id="late", recipient_stream_id=sid,
                                body=body, metadata=meta)
            # One counted attempt failed before input: no possible-input receipt exists.
            assert await h.store.claim_outbound_notice("late", owner=queue.owner, lease_s=15)
            await h.store.fail_outbound_notice("late", owner=queue.owner, error="prior pre-input failure",
                                               next_attempt_at=time.time() - 1, next_action="retry")
            assert not await h.store.get_tell_delivery("late")
            assert await queue.deliver_now("late") is False
            assert h.inputs_at(sid) == inputs and not await h.store.get_tell_delivery("late")
            row = await h.store.outbound_notice_for_dedupe("late")
            assert row["terminal_reason"].startswith("title_nudge_stale")
            if kind == "status_card_combined":
                # The card itself stays eligible, alone.
                card = await h.store.outbound_notice_for_dedupe("late:card")
                assert card and NUDGE_TITLE_TEXT not in card["body"]

    _run(tmp_path, journey, front_desk=True)


def test_no_ordinary_title_after_the_plus_reminder_even_once_named_manually(tmp_path, monkeypatch):
    from ledger import NUDGE_KIND_TITLE

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid = binding["stream_id"]
            job, _, ordinary = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            await job.run_pass()
            assert any(row["kind"] == "thread_plus_title" and row["delivered_at"]
                       for row in (await notices(h, binding)).values())
            # The thread is named but the seat stays untitled, and the cooldown has elapsed.
            await client.rpc("thread_ledger.thread.rename", thread_id=identity, title="Manual thread name")
            await h.store.record_nudge(sid, NUDGE_KIND_TITLE, time.time() - job.config.cooldown_s - 10, "")
            await job.run_pass()
            assert not any(NUDGE_KIND_TITLE in str(call) for call in ordinary.tell.await_args_list)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("plus", ["pasted-unproved", "unreserved-failure"])
def test_a_possibly_pasted_plus_title_still_counts_after_it_settles(tmp_path, monkeypatch, plus):
    import thread_chat
    from ledger import NUDGE_TITLE_TEXT
    from test_outbound_notices import _DelayedUserProof

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, queue, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            notice = f"plus-title-{identity}:{generation}"
            await queue.enqueue(kind=thread_chat.PLUS_TITLE, dedupe_key=notice, tell_id=notice, recipient_stream_id=sid,
                                body=thread_chat.title_text(identity),
                                metadata={"recipient_generation": generation, "thread_id": identity})
            if plus == "pasted-unproved":
                original = h.server.comms.submission_proof
                h.server.comms.submission_proof = _DelayedUserProof()
                await queue.deliver_now(notice)
                queue._past_settle_deadline = lambda row: True
                await queue.deliver_now(notice)
                h.server.comms.submission_proof = original
                del queue._past_settle_deadline
            else:
                assert await h.store.claim_outbound_notice(notice, owner=queue.owner, lease_s=15)
                await h.store.submit(lambda conn: (conn.execute(
                    "UPDATE v2_outbound_notices SET terminal_at='2026-12-23T00:00:00Z',terminal_reason='x',"
                    "lease_owner=NULL WHERE notice_id=?", (notice,)), conn.commit()))
            row = await h.store.outbound_notice_for_dedupe(notice)
            assert row["terminal_at"] and not row["delivered_at"]
            assert bool(await h.store.get_tell_delivery(notice)) == (plus == "pasted-unproved")
            inputs = h.inputs_at(sid)
            await queue.enqueue(kind="title_nudge", dedupe_key="legacy", tell_id="legacy", recipient_stream_id=sid,
                                body=NUDGE_TITLE_TEXT, metadata={"recipient_generation": generation})
            # A possible paste counts for its generation. A failure before input leaves the title eligible.
            assert await queue.deliver_now("legacy") == (plus == "unreserved-failure")
            assert h.inputs_at(sid) == inputs + (plus == "unreserved-failure")

    _run(tmp_path, journey, front_desk=True)


def test_startup_queue_without_the_nudge_job_never_pastes_a_covered_title(tmp_path, monkeypatch):
    from ledger import NUDGE_TITLE_TEXT
    from outbound_notices import OutboundNoticeQueue

    async def journey(h):
        monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
        async with plus_chat(h, tmp_path, monkeypatch) as (client, filing, identity, binding):
            sid, generation = binding["stream_id"], binding["generation"]
            job, _, _ = job_for(h, binding)
            install_transcript(h, monkeypatch)
            await two_turns(h, client, filing, sid, first="Operator one")
            await job.run_pass()
            inputs = h.inputs_at(sid)
            # As at daemon startup: persisted notices, no registered nudge guards.
            startup = OutboundNoticeQueue(h.store, h.server.comms)
            startup.thread_ledger = h.ledger
            await startup.enqueue(kind="title_nudge", dedupe_key="persisted", tell_id="persisted",
                                  recipient_stream_id=sid, body=NUDGE_TITLE_TEXT,
                                  metadata={"recipient_generation": generation})
            assert await h.store.claim_outbound_notice("persisted", owner=startup.owner, lease_s=15)
            await h.store.fail_outbound_notice("persisted", owner=startup.owner, error="prior pre-input failure",
                                               next_attempt_at=time.time() - 1, next_action="retry")
            assert await startup.deliver_now("persisted") is False
            assert (await h.store.outbound_notice_for_dedupe("persisted"))["last_error"] == "title_nudge_waiting"
            # Even when the rebuilt guard lets it through, the fence committed with the reservation refuses it.
            import ledger

            async def allow(self, notice):
                return None

            monkeypatch.setattr(ledger.NudgeJob, "_title_notice_guard", allow)
            await h.store.submit(lambda conn: (conn.execute(
                "UPDATE v2_outbound_notices SET next_attempt_at=0 WHERE notice_id='persisted'"), conn.commit()))
            assert await startup.deliver_now("persisted") is False
            assert (await h.store.outbound_notice_for_dedupe("persisted"))["terminal_reason"].startswith("title_nudge_stale")
            assert h.inputs_at(sid) == inputs and not await h.store.get_tell_delivery("persisted")

    _run(tmp_path, journey, front_desk=True)


@asynccontextmanager
async def unanswered_turn(h, tmp_path, monkeypatch, kind):
    from test_shared_answering import plus_chat as native_chat
    from test_thread_status_enforcement import enable as enable_status

    monkeypatch.setattr(h.server, "_bootstrap_visible_session_metadata", AsyncMock())
    async with native_chat(h, tmp_path, monkeypatch) as c:
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        if kind == "thread_status_reminder":
            await enable_status(h)
        if kind == "thread_lane":
            await h.server._on_rename({"stream_id": c.sid, "display_name": "Orchard sketches"})
        assert (await c.send("first"))["submission_confirmed"]
        first = await c.final("first-final")
        await c.filing.tick()
        assert await c.links() == {"first": first}
        assert (await c.send("second"))["submission_confirmed"]
        await c.filing.tick()
        assert await c.states() == {"first": "filed", "second": "waiting"}
        assert await c.blocked()
        yield c, first


async def deliver_in_turn(h, c, first, kind):
    from ledger import NUDGE_TITLE_TEXT
    from test_thread_status_enforcement import notice_rows
    from thread_status_reminders import explicit_final

    job, queue, _ = job_for(h, c.chat)
    generation = c.chat["generation"]
    if kind in {"thread_plus_title", "thread_lane"}:
        # The card has its own reminder. Keep this pass to the title or lane alone.
        job.config.engaged_window_s = 0
        await job.run_pass()
        row, = (await notices(h, c.chat)).values()
        assert row["kind"] == kind and row["delivered_at"], row
    else:
        if kind == "thread_status_reminder":
            # Check coverage for the first answer with the second input already present.
            await c.ledger.write(lambda conn: explicit_final(
                conn, c.ledger, c.tid, c.sid, generation, ("direct_message", c.sid, "first"), first))
            row, = await notice_rows(h)
        elif kind == "title_nudge":
            row = await queue.enqueue(kind=kind, dedupe_key="ordinary-title", tell_id="ordinary-title",
                                      recipient_stream_id=c.sid, body=NUDGE_TITLE_TEXT,
                                      metadata={"recipient_generation": generation})
        else:
            assert kind == "thread_delivery"
            row = await queue.enqueue(kind=kind, dedupe_key="orchard-copy", tell_id="orchard-copy",
                                      recipient_stream_id=c.sid, body="Draw the pear trees as well.",
                                      metadata={"root_generation": generation})
        assert await queue.deliver_now(row["notice_id"]), row
    assert h.inputs_at(c.sid) == 3
    delivery = (await h.store.get_tell_delivery(row["tell_id"]))["delivery"]
    assert delivery["text"] == row["body"] == h.tmux.inputs[-1][1]
    assert delivery["notification_answer_generation"] == generation and "proof_generation" not in delivery
    assert delivery["proof_state"] == "proven" and delivery["proof_event_id"] > first
    return row


@pytest.mark.parametrize("case", ["thread_plus_title", "thread_lane", "title_nudge",
                                  "thread_status_reminder", "another-message"])
def test_reminder_during_answer_allows_finish(tmp_path, monkeypatch, case):
    from test_shared_answering import file_store

    file_store(tmp_path, monkeypatch)

    async def journey(h):
        kind = "thread_plus_title" if case == "another-message" else case
        async with unanswered_turn(h, tmp_path, monkeypatch, kind) as (c, first):
            await deliver_in_turn(h, c, first, kind)
            keys = ["second"]
            if case == "another-message":
                assert (await c.send("third"))["submission_confirmed"]
                keys.append("third")
            final = await c.final("orchard-final")
            for _ in range(2):
                await c.filing.tick()
            assert await c.states() == {"first": "filed", **dict.fromkeys(keys, "filed")}
            assert await c.links() == {"first": first, **dict.fromkeys(keys, final)}
            assert not await c.blocked()
            assert (await rpc(h, "thread.finish", thread_id=c.tid))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["unstamped", "pasted", "repeated", "older", "duplicate", "thread_delivery"])
def test_unproved_reminder_or_operator_words_keep_turn_open(tmp_path, monkeypatch, case):
    from outbound_notices import ensure_notice_marker
    from test_shared_answering import file_store
    from thread_chat import title_text

    file_store(tmp_path, monkeypatch)

    async def journey(h):
        kind = "thread_delivery" if case == "thread_delivery" else "thread_plus_title"
        async with unanswered_turn(h, tmp_path, monkeypatch, kind) as (c, first):
            if case == "pasted":
                key = f"plus-title-{c.tid}:{c.chat['generation']}"
                assert await h.store.get_tell_delivery(key) is None
                assert await c.ingest(ensure_notice_marker(key, title_text(c.tid)), "pasted-title")
            else:
                row = await deliver_in_turn(h, c, first, kind)
                if case == "unstamped":
                    assert await c.ingest("Include the stone wall.", "unclaimed")
                elif case == "repeated":
                    assert await c.ingest(row["body"], "pasted-again")
                elif case == "older":
                    def change_generation(conn):
                        with conn:
                            assert conn.execute("""UPDATE v2_tell_deliveries SET reply=json_set(
                                reply,'$.delivery.notification_answer_generation','prior-seat')
                                WHERE tell_id=?""", (row["tell_id"],)).rowcount == 1
                    await h.store.submit(change_generation)
                elif case == "duplicate":
                    other = await h.store.get_tell_delivery(row["tell_id"])
                    other["delivery"]["tell_id"] = other["reply"]["tell_id"] = "second-record"
                    await h.store.put_tell_delivery("second-record", other)
            await c.final("orchard-final")
            for _ in range(2):
                await c.filing.tick()
            assert await c.states() == {"first": "filed", "second": "waiting"}
            assert await c.links() == {"first": first}
            assert await c.blocked()

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["thread_lane", "thread_plus_title"])
def test_a_late_private_notice_still_hides_its_answer(tmp_path, monkeypatch, kind):
    import comms
    import test_thread_direct
    from test_shared_answering import file_store

    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with unanswered_turn(h, tmp_path, monkeypatch, kind) as (c, first):
            assert await c.final("second-final")
            await c.filing.tick()
            job, queue, _ = job_for(h, c.chat)
            job.config.engaged_window_s = 0
            with monkeypatch.context() as late:
                late.setattr(test_thread_direct, "native_event", AsyncMock())
                late.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
                await job.run_pass()
            await native_event(h, c.sid, h.tmux.inputs[-1][1], "user", "late-echo")
            await native_event(h, c.sid, "Nothing new.", "assistant", "private-answer")
            await c.filing.tick()
            await queue.drain_once(force=True)
            notice, = (await notices(h, c.chat)).values()
            assert notice["delivered_at"]
            await c.filing.tick()
            assert not await h.store.submit(lambda conn: conn.execute(
                "SELECT 1 FROM v2_thread_turns WHERE opening_words='Nothing new.'").fetchone())

    _run(tmp_path, journey, front_desk=True)
