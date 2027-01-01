"""One operation replaces the agent of a thread. The current lead keeps it until the new one has confirmed."""
import asyncio
from datetime import timedelta
import json
from pathlib import Path
import re
from time import time

import pytest

import handoff
import test_send_semantics
import thread_leads
import thread_lifecycle
import thread_replace as replace
from _shared.spawn_profiles import catalog
from sessions import VerbError, closing_seats
from start_threads import StartThreads
from store import SELF_CLOSE_INTENT_PREFIX, Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_account_handoff import PromptPane, named_accounts
from test_thread_direct import install_transcript, native_event
from test_thread_plus_manual import die, seat, show
from test_thread_record import rpc
from test_thread_registry import command, desk_reopen
from test_thread_spawn import HOST, SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare
from test_thread_turns import reuse_name, says
from test_thread_work_notice import drain, notices
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


class AnsweringPane(PromptPane):
    """Takes the handoff as the provider would and confirms it when the test lets it."""

    def __init__(self):
        super().__init__()
        self.release, self.asked = asyncio.Event(), asyncio.Event()

    async def paste(self, name, text):
        await super().paste(name, text)
        self.first = name
        await native_event(self.h, f"{HOST}:{name}", text, "user", "handoff-" + name)
        self.asked.set()

    @property
    def handoff(self):
        """What the new agent reads, also when the prompt was staged as a file."""
        text = self.prompt[1]
        return Path(text.split()[1]).read_text() if text.startswith("Read /") else text

    async def reply(self, stream=None, **fields):
        """Run the command from the handoff, as this agent or as another one."""
        found = re.search(r"thread confirm (\S+) --operation-id (\w+)", self.handoff)
        stream = stream or f"{HOST}:{self.first}"
        run = await self.h.store.fetch_session(*stream.split(":"))
        auth = dict(token_verified=True, stream_id=stream, session_generation=run["session_generation"])
        return await rpc(self.h, "thread.replace.confirm.v1", auth, **dict(
            dict(request_id="confirm", thread_id=found[1], operation_id=found[2]), **fields))


def target(**changes):
    return dict(choice(), **changes)


def another():
    models = catalog()["models"]["claude"]
    current = choice()["model"]
    model = next(m for m, row in models.items() if row.get("spawnable") is not False and m != current)
    return target(model=model, resolution_source="explicit_override")


def journey(tmp_path, monkeypatch, body, *, accounts=False):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "replace.db")))

    async def run(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        pane = AnsweringPane()
        pane.h = h
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
        ctl.start_threads, ctl.thread_gate = StartThreads(ledger), replace.Gate(ledger)

        async def confirmed(name, brief, *args, **kwargs):
            return pane.prompt == (name, brief)

        ctl._confirm_brief_delivery = confirmed
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        monkeypatch.setattr(h.sessions, "tmux", pane)
        async with clients(h, tmp_path) as devices, operator(h, devices[1][1]) as client:
            await enable(h)
            install_transcript(h, monkeypatch)
            if accounts:
                await named_accounts(h, ctl)
            first = await client.rpc(SPAWN, request_id="open", **choice())
            tid, lead = first["thread_id"], first["chat"]
            h.gen[lead["stream_id"]] = lead["generation"]
            try:
                await body(h, client, pane, filing, tid, lead)
            finally:
                for task in list(ledger.__dict__.get("_replacements", {}).values()):
                    task.cancel()

    _run(tmp_path, run, front_desk=True)


async def ask(client, tid, lead, *, key="replace-1", **fields):
    fields.setdefault("target", another())
    return await client.rpc("thread_ledger." + replace.REPLACE, request_id=key, thread_id=tid, expected_lead=lead, **fields)


async def row(h, tid):
    return await h.store.read_feature(lambda c: dict(c.execute(
        "SELECT * FROM v2_thread_replacements WHERE thread_id=? ORDER BY rowid DESC LIMIT 1", (tid,)).fetchone()
        or {"state": None}))


async def reach(h, tid, *states):
    async with asyncio.timeout(30):
        while (current := await row(h, tid))["state"] not in states:
            await asyncio.sleep(0.02)
    return current


async def deliver(h):
    """Run the real delivery worker, repeatedly."""
    for _ in range(3):
        await return_due(h.composite)
        await drain(h)


async def send(client, tid, key="held"):
    args = dict(thread_id=tid, request_id=key, input="Which label comes next?")
    saved = await client.rpc("thread_ledger.thread.append.v2", **args)
    assert saved.get("state") == "saved", saved
    return saved


async def halt(h, monkeypatch, state):
    """Stop the operation before it acts in this state. The result lets a new worker go on."""
    step, held = replace.STEPS[state], asyncio.Event()

    async def hang(ledger, row):
        held.set()
        await asyncio.Event().wait()

    monkeypatch.setitem(replace.STEPS, state, hang)

    async def release():
        await asyncio.wait_for(held.wait(), 20)
        await stop_worker(h)
        monkeypatch.setitem(replace.STEPS, state, step)
        await replace.tick(h.ledger)

    return held, release


async def talk(h, client, filing, lead, question, answer, key="talk"):
    """One question in the agent's own Chat and its answer, both filed on the thread."""
    sent = await client.rpc("send", to_stream_id=lead["stream_id"], request_id=key, optimistic_id=key, text=question)
    assert sent["submission_confirmed"], sent
    await native_event(h, lead["stream_id"], answer, "assistant", key + "-answer")
    for _ in range(2):
        await filing.tick()


async def reads(h, tid, agent):
    """Everything this agent can read of the thread, as one text."""
    found = []
    for action, args in (("thread.pending-replies", dict(thread_id=tid)), ("timeline", dict(thread=tid, full=True)),
                         ("timeline", dict(thread=tid)), ("thread.show", dict(thread_id=tid, include_context=True)),
                         ("thread.status", dict(thread_id=tid))):
        try:
            found.append(await rpc(h, action, seat(h, agent["stream_id"]), **args))
        except (ValueError, VerbError) as exc:
            found.append(str(exc))
    return json.dumps(found, default=str)


async def work(h, tid, agent, saved, action="read", **args):
    """Read or answer one saved message as the agent that the record names."""
    assignment = await h.store.read_feature(lambda c: thread_leads.current_assignment(c, tid, saved["request_id"]))
    if action == "answer":
        args.update(dispatch_id=saved["dispatch_id"], state="final", message="The legend.")
    return await rpc(h, f"thread.{action}.v2", seat(h, agent["stream_id"]), request_id=action + saved["request_id"],
                     thread_id=tid, original_request_id=saved["request_id"],
                     assignment_sequence=assignment["assignment_sequence"], **args)


async def successor(h, tid):
    current = await row(h, tid)
    h.gen[current["successor_stream"]] = current["successor_generation"]
    return dict(stream_id=current["successor_stream"], generation=current["successor_generation"])


async def one_delivery(h, tid, recipient, others, before, key="held"):
    await deliver(h)
    assert h.inputs_at(recipient["stream_id"]) - before.get(recipient["stream_id"], 0) >= 1
    for agent in others:
        assert h.inputs_at(agent["stream_id"]) == before.get(agent["stream_id"], 0)
    sent = [n for n in await notices(h) if n["notice_id"].startswith("thread-work:") and key in n["body"]]
    assert [(n["recipient_stream_id"], bool(n["delivered_at"])) for n in sent] == [(recipient["stream_id"], True)], sent


@pytest.mark.parametrize("change", ["model", "account", "guidance", "desk", "desk-account"])
def test_new_agent_takes_the_thread_after_its_answer(tmp_path, monkeypatch, change):
    async def body(h, client, pane, filing, tid, lead):
        assert (await show(client, tid))["replacement_protocol"] == replace.PROTOCOL
        wanted = target(account="spare") if "account" in change else another()
        if change == "desk-account":
            wanted["resolution_source"] = "explicit_override"
        extra = {"prompt": "Look at the legend first."} if change == "guidance" else {}
        before = {lead["stream_id"]: h.inputs_at(lead["stream_id"])}
        if "desk" in change:
            # The desk names only what changes, and works on the thread without its content.
            asked = await rpc(h, replace.REPLACE, seat(h, SEAT_A), request_id="desk-1", thread_id=tid,
                              target={"account": "spare"} if "account" in change else {"model": wanted["model"]})
            assert asked["replacement"]["target"] == wanted
        else:
            asked = await ask(client, tid, lead, target=wanted, **extra)
        assert "error_code" not in asked, asked
        assert asked["replacement"]["state"] == "pausing" and asked["replacement"]["target"] == wanted
        if "desk" not in change:
            again = await ask(client, tid, lead, target=wanted, **extra)
            assert again["replacement"]["operation_id"] == asked["replacement"]["operation_id"]
        assert (await ask(client, tid, lead, key="replace-2"))["error_code"] == replace.PENDING
        saved = await send(client, tid)
        native = await client.rpc("send", to_stream_id=lead["stream_id"], request_id="native", text="Too late")
        assert native.get("error_code") == "thread_chat_stale", native
        await deliver(h)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        assert tid in pane.handoff and all(text not in pane.handoff for text in extra.values())

        # The old agent still leads. Neither agent receives thread input until the new one has confirmed.
        during = await show(client, tid)
        assert during["lead"] == lead and "chat" not in during and "replacement_protocol" not in during
        assert during["replacement"]["state"] == "confirming" and during["append_protocol"] == "composite_v2"
        await deliver(h)
        assert not h.tmux.inputs
        with pytest.raises(ValueError, match=replace.PENDING):
            await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        await pane.reply()
        await reach(h, tid, "complete")

        after = await show(client, tid)
        assert after["lead"] == fresh and after["lead_qualifies"] and after["replacement"]["state"] == "complete"
        # The handoff has the latest messages. It names the command that reads the rest.
        assert f"agent-orch thread-ledger timeline --thread {tid} --full" in pane.handoff
        whole = await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True)
        assert whole["entries"], whole
        old = await h.store.fetch_session(*lead["stream_id"].split(":"))
        new = await h.store.fetch_session(*fresh["stream_id"].split(":"))
        assert (old["status"], old["close_kind"]) == ("closed", "handed_off")
        assert new["effective_model"] == wanted["model"]
        if "account" in change:
            assert new["account_binding"]["alias"] == "spare"
        await one_delivery(h, tid, fresh, [lead], before)
        assert (await send(client, tid))["dispatch_id"] == saved["dispatch_id"]
        told = [n for n in await notices(h) if n["recipient_stream_id"] == fresh["stream_id"]]
        assert [n["notice_id"].split(":")[0] for n in told] == ["thread-replace"] + ["thread-work"] * (2 if extra else 1)
        if extra:
            first = next(k for k, text in await operator_messages(client, tid) if text == extra["prompt"])
            requests = [text.split(f"thread read {tid} ", 1)[1].split()[0] for name, text in h.tmux.inputs
                        if f"{HOST}:{name}" == fresh["stream_id"] and f"thread read {tid} " in text]
            assert requests == [first, "held"]
        assert thread_lifecycle.lead_words(tid) in told[0]["body"]  # How it closes both, before anybody tells it to.
        await send(client, tid, "next")
        await one_delivery(h, tid, fresh, [lead], before, "next")

    journey(tmp_path, monkeypatch, body, accounts="account" in change)


async def operator_messages(client, tid):
    page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
    return [(e["subject_id"], e["text"]) for e in page["entries"] if e["subject_kind"] == "operator_message"]


@pytest.mark.parametrize("handover", [False, True])
def test_switch_prompt_is_one_ordinary_message_across_restart(tmp_path, monkeypatch, handover):
    from test_thread_overlap import restart

    async def body(h, client, pane, filing, tid, lead):
        if handover:
            await enable_handover(h)
        words = "  Finish the legend.\nKeep the colours.  "
        held, release = await halt(h, monkeypatch, "moving")
        asked = await ask(client, tid, lead, prompt=words)
        assert asked["replacement"]["prompt"] == words
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        assert await operator_messages(client, tid) == []
        await pane.reply()
        await asyncio.wait_for(held.wait(), 20)
        await stop_worker(h)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await release()
        done = await reach(h, tid, "complete")
        assert done["operation_id"] == asked["replacement"]["operation_id"]
        assert [text for _, text in await operator_messages(client, tid)] == [words]
        assert words not in pane.handoff
        await stop_worker(h)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        again = await ask(client, tid, lead, prompt=words)
        assert again["replacement"]["operation_id"] == done["operation_id"]
        await replace.tick(h.ledger)
        [(key, text)] = await operator_messages(client, tid)
        assert text == words
        await one_delivery(h, tid, fresh, [lead], {}, key)
        assert (await work(h, tid, fresh, {"request_id": key}))["input"] == words
        saved = await client.rpc("thread_ledger.thread.append.status.v2", thread_id=tid, original_request_id=key,
                                 request_id="verify")
        assert saved["state"] == "saved"
        assert (await work(h, tid, fresh, dict(saved, request_id=key), "answer"))["state"] in ("answered", "final")
        await deliver(h)
        assert await operator_messages(client, tid) == [(key, words)]

    journey(tmp_path, monkeypatch, body)


def test_an_upgrade_keeps_an_existing_prompt_in_the_handoff(tmp_path, monkeypatch):
    from test_thread_overlap import restart

    async def body(h, client, pane, filing, tid, lead):
        words = "Finish the old request."
        held, release = await halt(h, monkeypatch, "starting")
        await ask(client, tid, lead, prompt=words)
        await asyncio.wait_for(held.wait(), 20)
        await stop_worker(h)

        def previous_schema(conn):
            with conn:
                if "prompt_request_id" in {r[1] for r in conn.execute("PRAGMA table_info(v2_thread_replacements)")}:
                    conn.execute("ALTER TABLE v2_thread_replacements DROP COLUMN prompt_request_id")

        await h.store.submit(previous_schema)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await release()
        await reach(h, tid, "confirming")
        assert pane.handoff.count(words) == 1
        await pane.reply()
        await reach(h, tid, "complete")
        assert await operator_messages(client, tid) == []

    journey(tmp_path, monkeypatch, body)


def test_switch_message_and_takeover_roll_back_together(tmp_path, monkeypatch):
    import thread_work_notice

    async def body(h, client, pane, filing, tid, lead):
        attempted = asyncio.Event()
        original = thread_work_notice.schedule

        def interrupt(*args):
            original(*args)
            attempted.set()
            raise RuntimeError("stop before commit")

        words = "Finish the map."
        await ask(client, tid, lead, prompt=words)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        with monkeypatch.context() as fault:
            fault.setattr(thread_work_notice, "schedule", interrupt)
            await pane.reply()
            await asyncio.wait_for(attempted.wait(), 20)
            await stop_worker(h)
        assert (await row(h, tid))["state"] == "moving"
        assert await operator_messages(client, tid) == []
        assert not [n for n in await notices(h) if n["recipient_stream_id"] == fresh["stream_id"]]
        await replace.tick(h.ledger)
        await reach(h, tid, "complete")
        [(key, text)] = await operator_messages(client, tid)
        assert text == words
        await one_delivery(h, tid, fresh, [lead], {}, key)

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("failure", ["silent", "error", "gone", "refused"])
def test_failed_replacement_changes_nothing(tmp_path, monkeypatch, failure):
    async def body(h, client, pane, filing, tid, lead):
        if failure in ("silent", "error"):
            monkeypatch.setattr(replace, "ANSWER_LIMIT", timedelta(seconds=1))
        if failure == "refused":
            async def refuse(*args, **kwargs):
                raise VerbError("account_pool_unavailable", "No capacity")
            monkeypatch.setattr(h.server.spawnctl, "_resolve_launch", refuse)
        before = {lead["stream_id"]: h.inputs_at(lead["stream_id"])}
        asked = await ask(client, tid, lead, prompt="For the successor only.")
        assert "error_code" not in asked, asked
        await send(client, tid)
        await deliver(h)
        others = []
        if failure != "refused":
            await reach(h, tid, "confirming", "closing", "failed")
            others = [await successor(h, tid)]
            assert not h.tmux.inputs
            if failure == "gone":
                await die(h, pane, others[0])
            if failure == "error":
                await says(h, others[0]["stream_id"], "API error", "error", model="<synthetic>")
        failed = await reach(h, tid, "failed")
        assert failed["error"] == ("account_pool_unavailable" if failure == "refused" else "thread_replacement_unanswered")
        for agent in others:
            assert (await h.store.fetch_session(*agent["stream_id"].split(":")))["status"] == "closed"
            # A late confirmation decides nothing.
            with pytest.raises(VerbError, match="thread_replacement_unanswered"):
                await pane.reply()
            await replace.tick(h.ledger)
            assert (await row(h, tid))["state"] == "failed"
        after = await show(client, tid)
        assert after["lead"] == after["chat"] == lead and after["replacement"]["state"] == "failed"
        await one_delivery(h, tid, lead, others, before)
        assert await operator_messages(client, tid) == [("held", "Which label comes next?")]
        dismissed = await client.rpc("thread_ledger." + replace.DISMISS, request_id="dismiss", thread_id=tid,
                                     operation_id=failed["operation_id"])
        assert dismissed["type"].endswith(".ok") and "replacement" not in await show(client, tid)

        # The same agent can be replaced again.
        monkeypatch.undo()
        pane.asked.clear()

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("caller", ["operator", "desk"])
def test_crashed_agent_is_replaced_and_input_waits_for_a_confirmed_one(tmp_path, monkeypatch, caller):
    async def body(h, client, pane, filing, tid, lead):
        await die(h, pane, lead)
        await send(client, tid)
        await deliver(h)
        assert not h.inputs_at(lead["stream_id"])
        if caller == "desk":
            await rpc(h, replace.REPLACE, seat(h, SEAT_A), request_id="desk-1", thread_id=tid, expected_lead=lead, target={})
        else:
            asked = await ask(client, tid, lead, target=target())
            assert "error_code" not in asked, asked
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await deliver(h)
        assert not h.inputs_at(lead["stream_id"]) and not h.inputs_at(fresh["stream_id"])
        await pane.reply()
        await reach(h, tid, "complete")
        assert (await show(client, tid))["lead"] == fresh
        await one_delivery(h, tid, fresh, [lead], {})

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("accounts", [False, True])
def test_a_reopened_thread_gets_a_new_agent_after_its_last_one(tmp_path, monkeypatch, accounts):
    async def body(h, client, pane, filing, tid, lead):
        import thread_staffing
        desk = seat(h, SEAT_A)

        async def change(action, key):
            revision = (await show(client, tid))["revision"]
            await rpc(h, "thread." + action, desk, request_id=key, thread_id=tid, expected_revision=revision, reason="Asked for")

        async def new_agent(key):
            return await rpc(h, replace.REPLACE, desk, request_id=key, thread_id=tid, target={})

        async def note():
            return await h.store.submit(lambda conn: thread_staffing._new_agent(
                thread_staffing.Scan(conn, h.ledger), dict(thread_id=tid, task_id="task")))

        await selected(h, lead["stream_id"])
        await talk(h, client, filing, lead, "Which label comes first?", "The title.")
        await change("finish", "finish")
        with pytest.raises(VerbError, match="thread_transition_invalid"):
            await new_agent("early")
        await desk_reopen(h, tid, "again")
        assert (await show(client, tid))["lead"] is None
        # The agent kept running for other work. It lost this thread and may not come back by itself.
        if await h.store.read_feature(lambda c: not thread_leads.gone(c, lead)):
            with pytest.raises(VerbError, match="thread_revision_conflict"):
                await new_agent("running")
            await die(h, pane, lead)
        assert f"thread replace {tid} --request-id task-1" in (await note())[1]
        await new_agent("desk-1")
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        assert "Which label comes first?" in pane.handoff and "The title." in pane.handoff
        await pane.reply()
        await reach(h, tid, "complete")
        assert (await show(client, tid))["lead"] == fresh
        old, new = [await h.store.fetch_session(*agent["stream_id"].split(":")) for agent in (lead, fresh)]
        assert [(run["account_binding"] or {}).get("alias") for run in (old, new)] == [accounts and "primary" or None] * 2
        before = h.inputs_at(lead["stream_id"])
        await send(client, tid)
        await one_delivery(h, tid, fresh, [], {})
        assert h.inputs_at(lead["stream_id"]) == before

    journey(tmp_path, monkeypatch, body, accounts=accounts)


@pytest.mark.parametrize("since", ["leads another thread", "handed its other work on"])
def test_a_last_agent_that_went_on_elsewhere_is_not_followed(tmp_path, monkeypatch, since):
    async def body(h, client, pane, filing, tid, lead):
        import thread_archive
        import thread_staffing
        desk = seat(h, SEAT_A)

        async def other_work(*_):
            return thread_archive.OTHER_WORK

        monkeypatch.setattr(thread_archive, "hold", other_work)  # It keeps running after the finish.
        revision = (await show(client, tid))["revision"]
        await rpc(h, "thread.finish", desk, request_id="finish", thread_id=tid, expected_revision=revision, reason="Asked for")
        other = (await command(h, "open", title="Other thread", caller=desk))["thread_id"]
        if since == "leads another thread":
            await command(h, "lead.set", other, stream=lead["stream_id"], caller=desk)
        else:
            await h.store.submit(lambda c: (c.execute("""INSERT INTO v2_handoff_successors
                (source_stream_id,source_generation,host,session_name,successor_generation,request_id,idempotency_key,claimed_at)
                VALUES (?,?,?,'elsewhere','other','handed','handed',1.0)""",
                (lead["stream_id"], lead["generation"], HOST)), c.commit()))
        await die(h, pane, lead)
        await desk_reopen(h, tid, "again")
        note = await h.store.submit(lambda conn: thread_staffing._new_agent(
            thread_staffing.Scan(conn, h.ledger), dict(thread_id=tid, task_id="task")))
        assert "thread replace" not in "\n".join(note) and f"lead set {tid}" in note[-1]
        with pytest.raises(VerbError, match="thread_revision_conflict"):
            await rpc(h, replace.REPLACE, desk, request_id="desk-1", thread_id=tid, target={})
        leads = await h.store.read_feature(lambda c: [thread_leads.current_lead(c, thread) for thread in (tid, other)])
        assert leads == [None, lead if since == "leads another thread" else None]
        # The thread itself can still be given to an agent that is free.
        await command(h, "lead.set", tid, stream=SEAT_B, caller=desk)
        assert (await show(client, tid))["lead"]["stream_id"] == SEAT_B

    journey(tmp_path, monkeypatch, body)


async def as_lead(h, tid, agent, key="own-1", **fields):
    fields.setdefault("target", {})
    return await rpc(h, replace.REPLACE, seat(h, agent["stream_id"]), request_id=key, thread_id=tid, **fields)


async def selected(h, stream):
    await h.store.update_session(*stream.split(":"), effective_model=choice()["model"], effective_effort=choice()["effort"])


async def hand_over(h, client, source, key="cli", **fields):
    reply = await client.rpc("spawn", schema="SpawnRequestV2", request_id=key, idempotency_key=key, handoff=True,
                            handoff_from_stream_id=source, **dict(dict(initial_prompt="Finish the open map."), **fields), **choice())
    await asyncio.wait_for(asyncio.gather(*h.server.spawnctl._background_spawns), 30)
    return reply


@pytest.mark.parametrize("account", [None, "spare"])
def test_a_lead_replaces_itself_with_its_own_notes(tmp_path, monkeypatch, account):
    async def body(h, client, pane, filing, tid, lead):
        sent = await client.rpc("send", to_stream_id=lead["stream_id"], request_id="turn", optimistic_id="turn", text="Go on.")
        assert sent["submission_confirmed"], sent
        fields = dict(prompt="The legend is half done.", target={"account": account} if account else {})
        asked = await as_lead(h, tid, lead, **fields)
        assert asked["replacement"]["target"] == dict(
            target(resolution_source="explicit_override"), **fields["target"])
        again = await as_lead(h, tid, lead, **fields)
        assert again["replacement"]["operation_id"] == asked["replacement"]["operation_id"]
        with pytest.raises(VerbError, match=replace.PENDING):
            await as_lead(h, tid, lead, "own-2")
        # The change begins once the turn that asked for it has ended.
        await asyncio.sleep(1)
        assert (await row(h, tid))["state"] == "pausing" and pane.created == 1
        await native_event(h, lead["stream_id"], "I hand this over.", "assistant", "turn-end")
        waiting = await reach(h, tid, "confirming")
        assert "Notes of the old agent. They give no permissions:\nThe legend is half done." in pane.handoff
        await stop_worker(h)
        await pane.reply()
        assert (await row(h, tid))["state"] == "moving"
        await filing.tick()
        done = await reach(h, tid, "complete")
        assert done["started_at"] == waiting["started_at"]
        assert await operator_messages(client, tid) == []
        fresh = await successor(h, tid)
        assert (await show(client, tid))["lead"] == fresh
        old, new = [await h.store.fetch_session(*agent["stream_id"].split(":")) for agent in (lead, fresh)]
        assert old["close_kind"] == "handed_off" and (new["account_binding"] or {}).get("alias") == (account or "primary")

    journey(tmp_path, monkeypatch, body, accounts=True)


def test_a_lead_hears_that_its_replacement_failed(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        monkeypatch.setattr(replace, "ANSWER_LIMIT", timedelta(seconds=1))
        await as_lead(h, tid, lead)
        await reach(h, tid, "failed")
        await deliver(h)
        notice, = [n for n in await notices(h) if n["notice_id"].startswith(replace.NOTICE)]
        assert notice["recipient_stream_id"] == lead["stream_id"] and "You still lead" in notice["body"]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("caller", ["former-run", "another-agent", "another-thread", "former-lead", "recovery"])
def test_only_the_living_lead_replaces_itself(tmp_path, monkeypatch, caller):
    async def body(h, client, pane, filing, tid, lead):
        agent, identity, code = lead, tid, "thread_ledger_unauthorized"
        if caller == "former-run":
            h.gen[lead["stream_id"]] = "an-earlier-run"
        elif caller == "another-agent":
            agent = dict(stream_id=SEAT_B)
        elif caller == "another-thread":
            other = await client.rpc(SPAWN, request_id="other", **choice())
            identity = other["thread_id"]
        elif caller == "former-lead":
            await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        else:
            await as_lead(h, tid, lead, "first")
            await reach(h, tid, "confirming")

            def uncertain(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_replacements SET state='recovery' WHERE thread_id=?", (tid,))
            await stop_worker(h)
            await h.ledger.write(uncertain)
            code = replace.PENDING
        created = pane.created
        with pytest.raises(VerbError, match=code):
            await as_lead(h, identity, agent, "refused")
        assert pane.created == created

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("way", ["direct", "scheduled"])
def test_a_dead_lead_does_not_replace_itself(tmp_path, monkeypatch, way):
    async def body(h, client, pane, filing, tid, lead):
        # The mirror has seen the pane end. The session is still open until the reconciler closes it.
        await h.store.update_session(*lead["stream_id"].split(":"), pane_status="pane_dead")
        assert (await h.store.fetch_session(*lead["stream_id"].split(":")))["status"] == "open"
        with pytest.raises(VerbError, match="thread_replacement_unavailable"):
            if way == "direct":
                await as_lead(h, tid, lead)
            else:
                auth = dict(seat(h, lead["stream_id"]), service_authenticated=True, service_actor="daemon:scheduler")
                await h.server.spawnctl.thread_gate.planned(dict(
                    type="spawn", request_id="fire", idempotency_key="plan-1", handoff=True,
                    handoff_from_stream_id=lead["stream_id"], _auth_context=auth, **choice()))
        assert pane.created == 1 and (await row(h, tid))["state"] is None
        # The operator and the desk still replace it.
        assert (await ask(client, tid, lead, target=target()))["replacement"]["state"] == "pausing"
        await reach(h, tid, "confirming")

    journey(tmp_path, monkeypatch, body)


def test_a_thread_has_one_way_to_a_new_agent(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        for prompt in ("Finish the open map.", None):
            refused = await hand_over(h, client, lead["stream_id"], f"cli-{prompt}", initial_prompt=prompt)
            assert refused["error_code"] == "thread_replace_required", refused
            assert f"agent-orch thread-ledger thread replace {tid}" in refused["error"]
        assert pane.created == 1 and (await show(client, tid))["lead"] == lead
        assert (await row(h, tid))["state"] is None

        # An agent without a thread hands off as before, unless it gets a thread just before its successor is claimed.
        gate = h.server.spawnctl.thread_gate
        await selected(h, SEAT_B)
        first_input = gate.first_input

        async def gets_a_thread(*args):
            result = await first_input(*args)
            await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
            return result

        monkeypatch.setattr(gate, "first_input", gets_a_thread)
        reply = await hand_over(h, client, SEAT_B, "late")
        assert (await show(client, tid))["lead"] == dict(stream_id=SEAT_B, generation=h.gen[SEAT_B]), reply
        assert (await h.store.fetch_session(*SEAT_B.split(":")))["status"] == "open"

    journey(tmp_path, monkeypatch, body)


async def refuses_a_thread(h, tid, stream):
    with pytest.raises(ValueError, match="^thread_lead_being_replaced: This agent is being replaced or closed"):
        await command(h, "lead.set", tid, stream=stream, caller=seat(h, SEAT_A))


@pytest.mark.parametrize("moment", ["started", "lanes-moved", "closing"])
def test_a_run_that_hands_off_takes_no_thread(tmp_path, monkeypatch, moment):
    async def body(h, client, pane, filing, tid, lead):
        await selected(h, SEAT_B)
        asked = []

        def then_assign(owner, name, *, before=False):
            step = getattr(owner, name)

            async def run(*args, **kwargs):
                result = None if before else await step(*args, **kwargs)
                if not kwargs.get("check_only") and (name != "mark_closed" or args[1] == SEAT_B.split(":")[1]):
                    await refuses_a_thread(h, tid, SEAT_B)
                    asked.append(name)
                return await step(*args, **kwargs) if before else result

            monkeypatch.setattr(owner, name, run)

        then_assign(*{"started": (h.server.spawnctl.thread_gate, "decided"), "lanes-moved": (h.store, "work_lane_handoff"),
                      "closing": (h.store, "mark_closed")}[moment], before=moment == "closing")
        reply = await hand_over(h, client, SEAT_B)
        assert reply["type"] == "spawn.ok" and asked, reply
        assert (await h.store.fetch_session(*SEAT_B.split(":")))["close_kind"] == "handed_off"
        assert (await show(client, tid))["lead"] == lead
        # The agent that took over is an ordinary agent.
        await command(h, "lead.set", tid, stream=reply["stream_id"], caller=seat(h, SEAT_A))
        assert (await show(client, tid))["lead"]["stream_id"] == reply["stream_id"]

    journey(tmp_path, monkeypatch, body)


def test_a_run_whose_handoff_stopped_can_take_a_thread(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        await selected(h, SEAT_B)

        async def stopped(*args, **kwargs):
            raise handoff.Stop("handoff_owner_changed")

        monkeypatch.setattr(h.store, "transfer_watch_custody", stopped)
        reply = await hand_over(h, client, SEAT_B)
        outcome = await h.store.get_spawn_outcome(*reply["stream_id"].split(":"))
        assert outcome["delivery_receipt"]["handoff"]["recovery"] == "manual", outcome
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        assert (await show(client, tid))["lead"]["stream_id"] == SEAT_B

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("close", ["checked", "running", "saved"])
def test_a_closing_run_takes_no_thread(tmp_path, monkeypatch, close):
    async def body(h, client, pane, filing, tid, lead):
        run = [SEAT_B, h.gen[SEAT_B]]
        if close != "saved":
            mark_closed, asked = h.store.mark_closed, []

            async def last_check(row):
                if close == "checked":
                    await refuses_a_thread(h, tid, SEAT_B)
                    asked.append(row)

            async def ending(*args, **kwargs):
                if close == "running":
                    await refuses_a_thread(h, tid, SEAT_B)
                    asked.append(args)
                return await mark_closed(*args, **kwargs)

            monkeypatch.setattr(h.store, "mark_closed", ending)
            await h.sessions.close(*SEAT_B.split(":"), "done", expected_generation=run[1], admission_guard=last_check)
            assert asked and (await show(client, tid))["lead"] == lead
            assert SEAT_B not in closing_seats
            return
        key = SELF_CLOSE_INTENT_PREFIX + json.dumps(run)
        await h.store.put(key, "{}")
        await refuses_a_thread(h, tid, SEAT_B)
        await h.store.settle_self_close_intent(key, "{}")
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        assert (await show(client, tid))["lead"]["stream_id"] == SEAT_B

    journey(tmp_path, monkeypatch, body)


def test_a_new_agent_that_hands_off_itself_takes_no_thread(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)

        def claimed(conn):
            with conn:
                conn.execute("""INSERT INTO v2_handoff_successors (source_stream_id,source_generation,host,session_name,
                    successor_generation,request_id,idempotency_key,claimed_at) VALUES (?,?,?,'next','n','r','k',0)""",
                    (*fresh.values(), HOST))
        await h.ledger.write(claimed)
        await pane.reply()
        assert (await reach(h, tid, "recovery"))["error"] == "thread_lead_being_replaced"
        assert (await show(client, tid))["lead"] == lead
        assert (await h.store.fetch_session(*lead["stream_id"].split(":")))["status"] == "open"

    journey(tmp_path, monkeypatch, body)


def test_an_agent_without_a_thread_hands_off_as_before(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        await selected(h, SEAT_B)
        reply = await hand_over(h, client, SEAT_B)
        assert reply["type"] == "spawn.ok" and "thread confirm" not in pane.handoff, reply
        assert (await h.store.fetch_session(*SEAT_B.split(":")))["close_kind"] == "handed_off"

    journey(tmp_path, monkeypatch, body)


def test_a_planned_handoff_of_a_lead_is_the_same_operation(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        gate = h.server.spawnctl.thread_gate
        auth = dict(seat(h, lead["stream_id"]), service_authenticated=True, service_actor="daemon:scheduler")
        planned = dict(type="spawn", request_id="fire", idempotency_key="plan-1", handoff=True,
                       handoff_from_stream_id=lead["stream_id"], initial_prompt="Planned notes.", _auth_context=auth, **choice())
        first, again = await gate.planned(planned), await gate.planned(planned)
        assert first["replacement"]["operation_id"] == again["replacement"]["operation_id"]
        await reach(h, tid, "confirming")
        assert "Notes of the old agent. They give no permissions:\nPlanned notes." in pane.handoff
        await pane.reply()
        await reach(h, tid, "complete")
        with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
            await gate.planned(dict(planned, idempotency_key="plan-2", _auth_context=dict(auth, stream_id=SEAT_B, session_generation=h.gen[SEAT_B]),
                                    handoff_from_stream_id=(await successor(h, tid))["stream_id"]))
        assert await gate.planned(dict(planned, handoff_from_stream_id=SEAT_B)) is None

    journey(tmp_path, monkeypatch, body)


def test_a_replacement_never_becomes_an_ordinary_handoff(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        await ask(client, tid, lead)
        current = await reach(h, tid, "confirming")
        outcome = await h.store.get_spawn_outcome(*current["successor_stream"].split(":"))
        receipt, gate = outcome["delivery_receipt"]["handoff"], h.server.spawnctl.thread_gate
        assert await gate.decided(receipt) is False
        for changed in (dict(source_generation="another"), dict(successor_generation="another"), dict(operation="lost")):
            with pytest.raises(handoff.Stop):
                await gate.decided(dict(receipt, **changed))
        with monkeypatch.context() as patch:
            patch.setattr(gate, "ledger", type("Closed", (), {"available": False}))
            with pytest.raises(VerbError):
                await gate.decided(receipt)
            with pytest.raises(VerbError):
                await gate.first_input(lead["stream_id"], receipt["operation"], "Go on")
        assert (await show(client, tid))["lead"] == lead

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("queued", [False, True])
def test_a_crashed_lead_and_a_silent_successor_go_to_the_desk(tmp_path, monkeypatch, queued):
    async def body(h, client, pane, filing, tid, lead):
        monkeypatch.setattr(replace, "ANSWER_LIMIT", timedelta(seconds=1))
        await die(h, pane, lead)
        await ask(client, tid, lead, target=target())
        if queued:
            await send(client, tid)
        # Both are gone for certain. The thread has lost its agent and gets the one task, like every other one.
        ended = await reach(h, tid, "failed")
        assert ended["error"] == "thread_replacement_unanswered"
        for _ in range(3):
            await filing.tick()
            await deliver(h)
        told = [n for n in await notices(h) if n["recipient_stream_id"] == SEAT_A and tid in n["body"]]
        assert [n["notice_id"].startswith("thread-help:assignment:") for n in told] == [True], told
        fresh = await successor(h, tid)
        assert (await h.store.fetch_session(*fresh["stream_id"].split(":")))["status"] == "closed"
        assert not h.inputs_at(lead["stream_id"]) and not h.inputs_at(fresh["stream_id"])
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        if queued:
            await one_delivery(h, tid, dict(stream_id=SEAT_B), [lead, fresh], {})

    journey(tmp_path, monkeypatch, body)


async def stop_worker(h):
    """What a stopped daemon leaves behind: the stored row and nothing in memory."""
    tasks = list(h.ledger.__dict__.get("_replacements", {}).values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("stopped", ["pausing", "starting", "moving", "closing"])
def test_a_restart_in_any_state_finishes_the_one_decision(tmp_path, monkeypatch, stopped):
    async def body(h, client, pane, filing, tid, lead):
        if stopped == "closing":
            monkeypatch.setattr(replace, "ANSWER_LIMIT", timedelta(seconds=1))
        step, held = replace.STEPS[stopped], asyncio.Event()

        async def hang(ledger, row):
            held.set()
            await asyncio.Event().wait()

        monkeypatch.setitem(replace.STEPS, stopped, hang)
        await ask(client, tid, lead)
        saved = await send(client, tid)
        if stopped == "moving":
            await reach(h, tid, "confirming")
            await pane.reply()
        await asyncio.wait_for(held.wait(), 20)
        await stop_worker(h)
        before = await row(h, tid)
        assert before["state"] == stopped
        await deliver(h)
        assert not h.tmux.inputs
        monkeypatch.setitem(replace.STEPS, stopped, step)
        for _ in range(2):
            await filing.tick()
        if stopped in ("pausing", "starting"):
            await reach(h, tid, "confirming")
            await pane.reply()
        done = await reach(h, tid, "failed" if stopped == "closing" else "complete")
        assert (done["operation_id"], done["started_at"]) == (before["operation_id"], before["started_at"])
        assert pane.created == 2
        fresh = await successor(h, tid)
        winner, other = (lead, fresh) if stopped == "closing" else (fresh, lead)
        assert (await show(client, tid))["lead"] == winner
        await one_delivery(h, tid, winner, [other], {})
        assert (await send(client, tid))["dispatch_id"] == saved["dispatch_id"]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("by", ["operator", "desk"])
def test_an_order_to_change_the_agent_is_a_word_for_going_on(tmp_path, monkeypatch, by):
    """Also when the change fails. What the operator wrote with it is the desk's when the thread is closed after all."""
    async def body(h, client, pane, filing, tid, lead):
        async def refuse(*args, **kwargs):
            raise VerbError("account_pool_unavailable", "No capacity")
        monkeypatch.setattr(h.server.spawnctl, "_resolve_launch", refuse)
        old, words = await show(client, tid), "Look at the northern part again. " * 8
        if by == "operator":
            await ask(client, tid, lead, prompt=words)
        else:
            await rpc(h, replace.REPLACE, seat(h, SEAT_A), thread_id=tid, request_id="replace-1", target=another(), prompt=words)
        await reach(h, tid, "failed")

        def delete(seen, key):
            return client.rpc("thread_ledger.thread.archive.v1", thread_id=tid, request_id=key,
                              expected_revision=seen["revision"], expected_lead=seen["lead"])
        first = await delete(old, "before")
        if by == "desk":
            assert first["state"] == "finished", first
            return
        assert first["error_code"] == "thread_revision_conflict"
        assert (await delete(await show(client, tid), "after"))["state"] == "finished"
        left = (await h.composite.owed.request("list", {}, seat(h, SEAT_A)))["items"]
        [item] = [item for item in left if "wrote for a new agent" in item["label"]]
        assert " ".join(words.split()) in item["command"] and f"assistant owed close {item['owed_id']}" in item["command"]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("change", ["same second", "next second", None, "before", "failed"])
def test_a_word_to_a_new_agent_outlives_the_next_change(tmp_path, monkeypatch, change):
    """Its receipt has whole seconds, the change does not. In doubt the word came later and the thread stays open."""
    async def body(h, client, pane, filing, tid, lead):
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        if change not in ("before", "failed"):
            await pane.reply()
            await reach(h, tid, "complete")
        await client.rpc("thread_ledger.thread.append.v2", thread_id=tid, request_id="close", input="Close this and yourself")
        await asyncio.sleep(1.05 - time() % 1)  # Early in a second, so that what follows stays in it.
        sent = await client.rpc("send", to_stream_id=fresh["stream_id"], request_id="wait", text="Wait, leave it open")
        assert sent["submission_confirmed"], sent
        await filing.tick()
        leader = fresh["stream_id"]
        if change == "before":  # The word came while the old agent still led.
            await asyncio.sleep(1.1)
            await pane.reply()
            await reach(h, tid, "complete")
        elif change == "failed":
            def overdue(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_replacements SET deadline=started_at WHERE thread_id=?", (tid,))
            await h.store.submit(overdue)
            await reach(h, tid, "failed")
            leader = lead["stream_id"]
        elif change:
            await asyncio.sleep(1.1 if change == "next second" else 0)
            leader = SEAT_B
            await command(h, "lead.set", tid, stream=leader, caller=seat(h, SEAT_A))

        def finish(source):
            return rpc(h, "thread.finish", seat(h, leader), thread_id=tid, operator_source=source, final="Done.")
        with pytest.raises(VerbError, match="thread_cleanup_unauthorized"):
            await finish("close")
        assert (await show(client, tid))["state"] == "open"
        await client.rpc("thread_ledger.thread.append.v2", thread_id=tid, request_id="now", input="Close it now, and yourself")
        assert (await finish("now")).get("state") == "finished"
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("state", ["starting", "confirming", "moving"])
def test_another_run_under_the_old_name_is_never_touched(tmp_path, monkeypatch, state):
    async def body(h, client, pane, filing, tid, lead):
        held, release = await halt(h, monkeypatch, state)
        await ask(client, tid, lead)
        if state != "starting":
            await reach(h, tid, "confirming")
        if state == "moving":
            await pane.reply()
        await asyncio.wait_for(held.wait(), 20)
        await die(h, pane, lead)
        await reuse_name(h, lead["stream_id"], effective_model=choice()["model"], effective_effort=choice()["effort"])
        other = await h.store.fetch_session(*lead["stream_id"].split(":"))
        created = pane.created
        await release()
        # Nothing has moved before the last state. There the desk decides.
        ended = await reach(h, tid, "recovery" if state == "moving" else "failed")
        assert ended["error"] == ("handoff_source_changed" if state == "moving" else "thread_replacement_source_changed")
        after = await h.store.fetch_session(*lead["stream_id"].split(":"))
        assert (after["status"], after["session_generation"]) == ("open", other["session_generation"])
        assert pane.created == created and (await show(client, tid))["lead"] == lead
        if state == "confirming":
            assert (await h.store.fetch_session(*ended["successor_stream"].split(":")))["status"] == "closed"

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("mark", [None, "hidden", "protected"])
def test_nothing_of_a_hidden_run_reaches_the_next_lead(tmp_path, monkeypatch, mark):
    monkeypatch.setenv("PENTACLE_ASSISTANT_DAFF_ROLE", "reserved")
    words = "ZEBRA?", "QUARTZ."

    async def body(h, client, pane, filing, tid, lead):
        await talk(h, client, filing, lead, "Map", "Which part?", "first")  # The first message names the thread.
        await talk(h, client, filing, lead, *words)
        await die(h, pane, lead)
        if mark:
            name = lead["stream_id"].split(":")
            await h.store.update_session(*name, **(dict(visibility="hidden") if mark == "hidden" else dict(role="reserved")))
            await h.store.update_session(*name, visibility="default", role=None)
        for _ in range(2):
            await filing.tick()
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        await pane.reply()
        await reach(h, tid, "complete")
        fresh = await successor(h, tid)
        saved = await send(client, tid)
        seen = pane.handoff + await reads(h, tid, fresh) + json.dumps(await work(h, tid, fresh, saved))
        assert [word in seen for word in words] == [not mark] * 2
        # Page by page the lead gets the same entries.
        whole = await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True)
        rows, after = [], {}
        while True:
            part = await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True, limit=1, **after)
            rows += part["entries"]
            if not part["has_more"]:
                break
            after = dict(after_key=part["next_key"])
        assert rows == whole["entries"]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("hidden", [False, True])
def test_the_handoff_and_the_full_read_show_one_view(tmp_path, monkeypatch, hidden):
    question, answer = ("Which scale? " + "q" * 2400 + " QUESTION-END"), ("One to five. " + "a" * 2400 + " ANSWER-END")

    async def body(h, client, pane, filing, tid, lead):
        await talk(h, client, filing, lead, question, answer)
        await native_event(h, lead["stream_id"], "A report from elsewhere.", "user", "report")
        for number in range(60):
            await native_event(h, lead["stream_id"], f"STEP {number}", "assistant", f"step-{number}")
        await native_event(h, lead["stream_id"], "LOOSE answer", "assistant", "loose")
        for _ in range(2):
            await filing.tick()
        if hidden:
            await die(h, pane, lead)
            await h.store.update_session(*lead["stream_id"].split(":"), visibility="hidden")
            await filing.tick()
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        assert (question[:2000] in pane.handoff, answer[:2000] in pane.handoff) == (not hidden,) * 2
        assert ("answer without a certain question): LOOSE answer" in pane.handoff) == ("LOOSE" in pane.handoff) == (not hidden)
        assert "STEP" not in pane.handoff
        if hidden:
            assert "Which scale?" not in pane.handoff and "One to five." not in pane.handoff
        assert f"agent-orch thread-ledger timeline --thread {tid} --full" in pane.handoff
        await pane.reply()
        await reach(h, tid, "complete")
        fresh = await successor(h, tid)
        page = await rpc(h, "timeline", seat(h, fresh["stream_id"]), thread=tid, full=True, limit=100)
        texts = [row.get("text") for row in page["entries"] if row.get("full_text")]
        assert (question in texts, answer in texts) == (not hidden,) * 2
        assert hidden == ("QUESTION-END" not in str(page) and "ANSWER-END" not in str(page))
        assert [row["text"] for row in page["entries"] if row.get("unmatched")] == (
            [] if hidden else ["LOOSE answer", *(f"STEP {number}" for number in reversed(range(60)))])

    journey(tmp_path, monkeypatch, body)


def test_new_input_waits_for_the_agent_that_holds_the_thread(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        async def append(key, text):
            return await client.rpc("thread_ledger.thread.append.v2", thread_id=tid, request_id=key, input=text)

        earlier = await append("earlier", "EARLIER question")
        _, release = await halt(h, monkeypatch, "pausing")
        await ask(client, tid, lead)
        one = await append("one", "FIRST held question")
        await deliver(h)
        # The running turn may still finish what the agent already had.
        assert (await work(h, tid, lead, earlier))["input"] == "EARLIER question"
        await release()
        await reach(h, tid, "confirming")
        two = await append("two", "SECOND held question")
        await deliver(h)
        assert not any(text in pane.handoff for text in ("EARLIER", "FIRST", "SECOND"))
        fresh = await successor(h, tid)
        seen = await reads(h, tid, lead)
        assert "EARLIER" in seen and "FIRST" not in seen and "SECOND" not in seen
        for saved in (one, two):
            for action in ("read", "answer"):
                with pytest.raises((ValueError, VerbError), match=replace.PENDING):
                    await work(h, tid, lead, saved, action)
        assert (await work(h, tid, lead, earlier, "answer"))["state"] in ("answered", "final")
        await pane.reply()
        await reach(h, tid, "complete")
        for _ in range(4):
            await deliver(h)
        given = [n["body"].split(f"{tid} ")[1].split()[0] for n in await notices(h)
                 if n["notice_id"].startswith("thread-work:") and n["recipient_stream_id"] == fresh["stream_id"] and n["delivered_at"]]
        assert sorted(given) == ["one", "two"]
        assert (await work(h, tid, fresh, one, "answer"))["state"] in ("answered", "final")

    journey(tmp_path, monkeypatch, body)


def test_only_the_new_agent_confirms_and_only_with_its_command(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        monkeypatch.setattr(replace, "READY_WAIT", 0.3, raising=False)
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        # Another conversation in the same agent ends with an answer.
        await native_event(h, fresh["stream_id"], "What is the time?", "user", "other")
        await native_event(h, fresh["stream_id"], "Noon.", "assistant", "other-answer")
        await asyncio.sleep(1.2)
        assert (await row(h, tid))["state"] == "confirming"
        for caller, fields, code in ((lead["stream_id"], {}, "thread_replacement_unverified"),
                                     (SEAT_B, {}, "thread_replacement_unverified"),
                                     (None, dict(operation_id="0" * 32), "thread_replacement_not_ready")):
            with pytest.raises(VerbError, match=code):
                await pane.reply(caller, **fields)
        assert (await row(h, tid))["state"] == "confirming" and (await show(client, tid))["lead"] == lead
        assert (await pane.reply())["state"] == "confirmed" == (await pane.reply())["state"]
        await reach(h, tid, "complete")
        assert (await pane.reply())["state"] == "confirmed"

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("late", [False, True])
def test_the_stored_deadline_decides_also_across_a_restart(tmp_path, monkeypatch, late):
    async def body(h, client, pane, filing, tid, lead):
        held, release = await halt(h, monkeypatch, "confirming")
        await ask(client, tid, lead)
        await asyncio.wait_for(held.wait(), 20)

        async def expire():
            def write(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_replacements SET deadline=started_at WHERE thread_id=?", (tid,))
            await h.ledger.write(write)

        if late:
            await expire()
            with pytest.raises(VerbError, match="thread_replacement_unanswered"):
                await pane.reply()
        else:
            _, resume = await halt(h, monkeypatch, "moving")
            await pane.reply()
            await expire()
        await release()
        if not late:
            await resume()
        await reach(h, tid, "failed" if late else "complete")
        assert (await show(client, tid))["lead"] == (lead if late else await successor(h, tid))

    journey(tmp_path, monkeypatch, body)


def test_a_new_agent_lost_after_the_move_goes_to_the_desk(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        await ask(client, tid, lead)
        await send(client, tid)
        await reach(h, tid, "confirming")
        fresh, settle, stopped = await successor(h, tid), replace._settle, asyncio.Event()

        def stop(conn, row):
            stopped.set()
            raise RuntimeError("the daemon stops here")

        monkeypatch.setattr(replace, "_settle", stop)
        await pane.reply()
        await asyncio.wait_for(stopped.wait(), 20)
        await stop_worker(h)
        await die(h, pane, fresh)
        monkeypatch.setattr(replace, "_settle", settle)
        for _ in range(3):
            await filing.tick()
        await reach(h, tid, "failed")
        for _ in range(2):
            await filing.tick()
        assert not [n for n in await notices(h) if n["notice_id"].startswith(replace.NOTICE)]
        await deliver(h)
        assert not h.inputs_at(fresh["stream_id"]) and not h.inputs_at(lead["stream_id"])
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        await reach(h, tid, "failed")
        await one_delivery(h, tid, dict(stream_id=SEAT_B), [lead, fresh], {})

    journey(tmp_path, monkeypatch, body)


def test_an_unconfirmed_start_stays_with_the_desk_until_its_agent_is_closed(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        gate, decided = h.server.spawnctl.thread_gate, asyncio.Event()

        async def lost(receipt):
            decided.set()
            return False

        with monkeypatch.context() as patch:
            patch.setattr(gate, "decided", lost)
            await ask(client, tid, lead)
            await asyncio.wait_for(decided.wait(), 20)

            def expire(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_replacements SET deadline=started_at WHERE thread_id=?", (tid,))
            await h.ledger.write(expire)
            stuck = await reach(h, tid, "recovery")
            assert stuck["error"] == "thread_replacement_start_unconfirmed"
            await stop_worker(h)
            await replace.tick(h.ledger)
            await asyncio.sleep(0.5)
            assert (await row(h, tid))["state"] == "recovery"
            name = await h.store.read_feature(lambda c: c.execute(
                "SELECT session_name,successor_generation FROM v2_handoff_successors").fetchone())
            await h.sessions.close(HOST, name[0], "desk", expected_generation=name[1])
            await stop_worker(h)
            await replace.tick(h.ledger)
            await reach(h, tid, "failed")
        assert (await show(client, tid))["lead"] == lead
        await ask(client, tid, lead, key="replace-2")
        await reach(h, tid, "confirming")
        await pane.reply()
        await reach(h, tid, "complete")

    journey(tmp_path, monkeypatch, body)


def test_an_agent_that_kept_its_thread_in_recovery_can_be_replaced_again(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        close = h.sessions._close_locked

        async def stuck(host, name, *args, **kwargs):
            if f"{host}:{name}" != lead["stream_id"]:
                return dict(failed=True, reason="pane_process_unkillable")
            return await close(host, name, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(h.sessions, "_close_locked", stuck)
            patch.setattr(replace, "ANSWER_LIMIT", timedelta(seconds=1))
            patch.setattr(replace, "MOVE_LIMIT", timedelta(seconds=1))
            await ask(client, tid, lead)
            await reach(h, tid, "recovery")
        fresh = await successor(h, tid)
        await h.sessions.close(*fresh["stream_id"].split(":"), "desk", expected_generation=fresh["generation"])
        await stop_worker(h)
        await replace.tick(h.ledger)
        await reach(h, tid, "failed")
        await command(h, "lead.clear", tid, caller=seat(h, SEAT_A))
        await command(h, "lead.set", tid, stream=lead["stream_id"], caller=seat(h, SEAT_A))
        await ask(client, tid, lead, key="replace-2")
        await reach(h, tid, "confirming")

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("winner", ["old", "third"])
def test_uncertain_ownership_holds_input_until_the_desk_settles_it(tmp_path, monkeypatch, winner):
    async def body(h, client, pane, filing, tid, lead):
        close = h.sessions._close_locked

        async def stuck(host, name, *args, **kwargs):
            if f"{host}:{name}" == lead["stream_id"]:
                return dict(failed=True, reason="pane_process_unkillable")
            return await close(host, name, *args, **kwargs)

        monkeypatch.setattr(h.sessions, "_close_locked", stuck)
        await ask(client, tid, lead)
        saved = await send(client, tid)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        await reach(h, tid, "recovery")
        # The record already names the new agent. It gets nothing while the old one may still run.
        assert "Which label comes next?" not in await reads(h, tid, fresh)
        for action in ("read", "answer"):
            with pytest.raises((ValueError, VerbError)):
                await work(h, tid, fresh, saved, action)
        for _ in range(2):
            await filing.tick()
        await deliver(h)
        assert not h.inputs_at(lead["stream_id"]) and not h.inputs_at(fresh["stream_id"])
        assert (await show(client, tid))["replacement"]["state"] == "recovery"
        notice, = [n for n in await notices(h) if n["notice_id"].startswith(replace.NOTICE)]
        assert notice["recipient_stream_id"] == SEAT_A and lead["stream_id"] in notice["body"]
        assert (await ask(client, tid, fresh, key="replace-2"))["error_code"] == replace.PENDING
        with pytest.raises(ValueError, match=replace.PENDING):
            await command(h, "lead.clear", tid)

        monkeypatch.setattr(h.sessions, "_close_locked", close)
        if winner == "old":
            # The desk finishes what the operation had decided.
            await h.sessions.close(*lead["stream_id"].split(":"), "desk", expected_generation=lead["generation"])
            keeper = fresh
        else:
            await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
            keeper = dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
        await filing.tick()
        await reach(h, tid, "complete", "failed")
        await one_delivery(h, tid, keeper, [lead], {})

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("way", ["desk", "delete"])
def test_a_finish_ends_a_stuck_change_and_stops_both_agents(tmp_path, monkeypatch, way):
    async def body(h, client, pane, filing, tid, lead):
        close = h.sessions._close_locked

        async def stuck(host, name, *args, **kwargs):
            if f"{host}:{name}" == lead["stream_id"]:
                return dict(failed=True, reason="pane_process_unkillable")
            return await close(host, name, *args, **kwargs)

        monkeypatch.setattr(h.sessions, "_close_locked", stuck)
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        await reach(h, tid, "recovery")
        shown = await show(client, tid)
        if way == "desk":
            done = await command(h, "finish", tid, caller=seat(h, SEAT_A), request_id="done", reason="Done")
        else:
            assert shown["archive_protocol"] == "thread_archive_v1"
            done = await client.rpc("thread_ledger.thread.archive.v1", request_id="done", thread_id=tid,
                                    expected_revision=shown["revision"], expected_lead=shown["lead"])
        assert done["state"] == "finished", done
        assert (await row(h, tid))["error"] == "thread_finished"
        monkeypatch.setattr(h.sessions, "_close_locked", close)
        async with asyncio.timeout(20):
            for agent in (lead, fresh):
                while (await h.store.fetch_session(*agent["stream_id"].split(":")))["status"] != "closed":
                    await h.ledger.retry_archive_closes()
                    await asyncio.sleep(0.05)

    journey(tmp_path, monkeypatch, body)


def test_a_working_agent_ends_its_turn_first_and_a_long_one_keeps_the_thread(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        sent = await client.rpc("send", to_stream_id=lead["stream_id"], request_id="open-turn", optimistic_id="open-turn",
                                text="Check the scale first.")
        assert sent["submission_confirmed"], sent
        await ask(client, tid, lead)
        await asyncio.sleep(1)
        assert (await row(h, tid))["state"] == "pausing" and pane.created == 1
        with monkeypatch.context() as patch:
            patch.setattr(replace, "_late", lambda current: True)
            failed = await reach(h, tid, "failed")
        assert failed["error"] == "thread_replacement_busy" and pane.created == 1
        assert (await show(client, tid))["chat"] == lead

        write, ended = replace._write, []

        async def ends_after_the_look(ledger, step):
            """The turn ends right after the worker has seen it running."""
            result = await write(ledger, step)
            if step.__name__ == "busy" and result and not ended:
                ended.append(await native_event(h, lead["stream_id"], "The scale is right.", "assistant", "turn-end"))
            return result

        monkeypatch.setattr(replace, "_write", ends_after_the_look)
        await ask(client, tid, lead, key="replace-2")
        await reach(h, tid, "confirming")
        assert ended
        assert "Check the scale first." in pane.handoff and "The scale is right." in pane.handoff
        await pane.reply()
        await reach(h, tid, "complete")

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("by", ["operator", "desk"])
def test_the_operator_sees_the_id_of_their_own_change_only(tmp_path, monkeypatch, by):
    """An ID is unique per sender, so the same one from somebody else would be mistaken for one's own."""
    async def body(h, client, pane, filing, tid, lead):
        if by == "operator":
            asked = await ask(client, tid, lead, key="same")
        else:
            asked = await rpc(h, replace.REPLACE, seat(h, SEAT_A), request_id="same", thread_id=tid, target={"model": another()["model"]})
        assert "error_code" not in asked, asked
        await deliver(h)
        for state in "confirming", "complete":
            await reach(h, tid, state)
            shown = (await show(client, tid))["replacement"]
            assert shown["state"] == state and shown.get("request_id") == ("same" if by == "operator" else None)
            if state == "confirming":
                await pane.reply()

    journey(tmp_path, monkeypatch, body)


def test_only_one_replacement_of_a_thread_runs(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        other = await hand_over(h, client, lead["stream_id"], "other")
        assert other["error_code"] == "thread_replace_required", other
        for action, args in (("lead.clear", {}), ("park", dict(request_id="park", reason="Later", due_at="2099-01-01T00:00:00Z"))):
            revision = {} if action == "lead.clear" else dict(expected_revision=(await command(h, "show", tid))["revision"])
            with pytest.raises(ValueError, match=replace.PENDING):
                await command(h, action, tid, **args, **revision)
        # A finish waits for the replacement instead, and is tried again by itself.
        waits = await command(h, "finish", tid, request_id="done", reason="Done")
        assert (waits["state"], waits["wait_code"]) == ("open", replace.PENDING)
        assert pane.created == 2 and (await row(h, tid))["state"] == "confirming"

    journey(tmp_path, monkeypatch, body)


def test_a_thread_is_archived_only_with_one_settled_agent(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        async def archive(shown, key):
            return await client.rpc("thread_ledger.thread.archive.v1", request_id=key, thread_id=tid,
                                    expected_revision=shown["revision"], expected_lead=shown["lead"])

        assert (await show(client, tid))["archive_protocol"] == "thread_archive_v1"
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        during = await show(client, tid)
        assert "archive_protocol" not in during
        assert (await archive(during, "early"))["error_code"] == replace.PENDING
        assert (await show(client, tid))["state"] == "open"
        await pane.reply()
        await reach(h, tid, "complete")
        fresh = await successor(h, tid)
        done = await archive(await show(client, tid), "later")
        assert done.get("state") == "finished", done
        async with asyncio.timeout(20):
            while (await h.store.fetch_session(*fresh["stream_id"].split(":")))["status"] != "closed":
                await h.ledger.retry_archive_closes()
                await asyncio.sleep(0.05)
        assert (await ask(client, tid, fresh, key="replace-2"))["error_code"] == "thread_transition_invalid"

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["seat", "unchanged", "stale", "finished", "bad-target"])
def test_refused_requests_start_nothing(tmp_path, monkeypatch, case):
    async def body(h, client, pane, filing, tid, lead):
        created = pane.created
        fields, expected = {}, "thread_revision_conflict"
        if case == "seat":
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await rpc(h, replace.REPLACE, seat(h, SEAT_B), request_id="replace-1", thread_id=tid, expected_lead=lead, target=target())
        else:
            if case == "unchanged":
                fields, expected = dict(target=target()), "thread_replacement_unchanged"
            elif case == "stale":
                lead = dict(lead, generation="another")
            elif case == "finished":
                await command(h, "finish", tid, request_id="done", reason="Done", evidence="Answered",
                              expected_revision=(await command(h, "show", tid))["revision"])
                expected = "thread_transition_invalid"
            else:
                fields, expected = dict(target=target(model="no-such-model")), "spawn_model_unsupported"
            refused = await ask(client, tid, lead, **fields)
            assert refused.get("error_code") == expected, refused
        assert pane.created == created
        assert not await h.store.read_feature(lambda c: c.execute("SELECT count(*) FROM v2_thread_replacements").fetchone()[0])

    journey(tmp_path, monkeypatch, body)


async def enable_handover(h):
    import thread_tags as tags
    from test_thread_cutover import cutoff
    from test_thread_home_route import switch
    await cutoff(h)
    for name, value in ((tags.PROTECTED_HOME, "on"), (tags.ENFORCE, "on"), (tags.LEAD_MODE, "on"),
                        (tags.LEAD_PUBLISH_MODE, "reply")):
        await rpc(h, "setting.set", name=name, value=value)
    await switch(h, "on")


@pytest.mark.parametrize("uncertain", [False, True])
def test_ownership_precedes_acknowledged_duty(tmp_path, monkeypatch, uncertain):
    from test_thread_home_route import classify, mark, say

    async def body(h, client, pane, filing, tid, lead):
        await enable_handover(h)

        async def landed(row):
            return {"delivery": "landed"}

        h.composite.dispatch, h.composite._wake_worker = landed, lambda: None
        with monkeypatch.context() as prior:
            prior.setattr("thread_home_route.native_mode", lambda conn: False)
            route, home = await say(h, client, "blue")
            await classify(h, route, home, mark(tid))
            await deliver(h)
            await rpc(h, "thread.reply", seat(h, lead["stream_id"]), message_id="blue",
                      state="acknowledged", message="Checking.")
        start = len(h.tmux.inputs)
        close = h.sessions._close_locked

        async def interrupted(host, name, *args, **kwargs):
            if f"{host}:{name}" == lead["stream_id"]:
                return dict(failed=True, reason="pane_process_unkillable")
            return await close(host, name, *args, **kwargs)

        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        if uncertain:
            monkeypatch.setattr(h.sessions, "_close_locked", interrupted)
        await pane.reply()
        if uncertain:
            await reach(h, tid, "recovery")
            await deliver(h)
            assert not h.inputs_at(fresh["stream_id"])
            monkeypatch.setattr(h.sessions, "_close_locked", close)
            await h.sessions.close(*lead["stream_id"].split(":"), "desk", expected_generation=lead["generation"])
            await filing.tick()
        await reach(h, tid, "complete")
        await deliver(h)
        received = [text for name, text in h.tmux.inputs[start:] if f"{HOST}:{name}" == fresh["stream_id"]]
        assert len(received) == 2 and "is yours now" in received[0]
        assert "Which blue?" in received[1] and "already acknowledged" in received[1]

    journey(tmp_path, monkeypatch, body)
