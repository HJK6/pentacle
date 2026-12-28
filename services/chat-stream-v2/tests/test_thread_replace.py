"""One operation replaces the agent of a thread. The current lead keeps it until the new one has answered."""
import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

import test_send_semantics
import thread_replace as replace
from _shared.spawn_profiles import catalog
from sessions import VerbError
from start_threads import StartThreads
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_account_handoff import PromptPane, named_accounts
from test_thread_direct import install_transcript, native_event
from test_thread_plus_manual import die, seat, show
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_spawn import HOST, SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare
from test_thread_turns import says
from test_thread_work_notice import drain, notices
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
READY = "Ready to continue."


class AnsweringPane(PromptPane):
    """Takes the handoff as the provider would and answers when the test lets it."""

    def __init__(self):
        super().__init__()
        self.release, self.answer, self.asked = asyncio.Event(), READY, asyncio.Event()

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

    async def reply(self, text=READY):
        await native_event(self.h, f"{HOST}:{self.first}", text, "assistant", "answer-" + self.first)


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


@pytest.mark.parametrize("change", ["model", "account", "guidance", "desk"])
def test_new_agent_takes_the_thread_after_its_answer(tmp_path, monkeypatch, change):
    async def body(h, client, pane, filing, tid, lead):
        assert (await show(client, tid))["replacement_protocol"] == replace.PROTOCOL
        wanted = target(account="spare") if change == "account" else another()
        extra = {"prompt": "Look at the legend first."} if change == "guidance" else {}
        before = {lead["stream_id"]: h.inputs_at(lead["stream_id"])}
        if change == "desk":
            # The desk names only what changes, and works on the thread without its content.
            asked = await rpc(h, replace.REPLACE, seat(h, SEAT_A), request_id="desk-1", thread_id=tid,
                              target={"model": wanted["model"]})
            assert asked["replacement"]["target"] == wanted
        else:
            asked = await ask(client, tid, lead, target=wanted, **extra)
        assert "error_code" not in asked, asked
        assert asked["replacement"]["state"] == "pausing" and asked["replacement"]["target"] == wanted
        if change != "desk":
            again = await ask(client, tid, lead, target=wanted, **extra)
            assert again["replacement"]["operation_id"] == asked["replacement"]["operation_id"]
        assert (await ask(client, tid, lead, key="replace-2"))["error_code"] == replace.PENDING
        saved = await send(client, tid)
        native = await client.rpc("send", to_stream_id=lead["stream_id"], request_id="native", text="Too late")
        assert native.get("error_code") == "thread_chat_stale", native
        await deliver(h)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        assert tid in pane.handoff and all(text in pane.handoff for text in extra.values())

        # The old agent still leads. Neither agent receives thread input until the new one has answered.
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
        if change == "account":
            assert new["account_binding"]["alias"] == "spare"
        await one_delivery(h, tid, fresh, [lead], before)
        assert (await send(client, tid))["dispatch_id"] == saved["dispatch_id"]
        order = [n["notice_id"].split(":")[0] for n in await notices(h) if n["recipient_stream_id"] == fresh["stream_id"]]
        assert order == ["thread-replace", "thread-work"]
        await send(client, tid, "next")
        await one_delivery(h, tid, fresh, [lead], before, "next")

    journey(tmp_path, monkeypatch, body, accounts=change == "account")


@pytest.mark.parametrize("failure", ["silent", "wrong-model", "gone", "refused"])
def test_failed_replacement_changes_nothing(tmp_path, monkeypatch, failure):
    async def body(h, client, pane, filing, tid, lead):
        if failure == "silent":
            monkeypatch.setattr(replace, "ANSWER_LIMIT", timedelta(seconds=1))
        if failure == "refused":
            async def refuse(*args, **kwargs):
                raise VerbError("account_pool_unavailable", "No capacity")
            monkeypatch.setattr(h.server.spawnctl, "_resolve_launch", refuse)
        before = {lead["stream_id"]: h.inputs_at(lead["stream_id"])}
        asked = await ask(client, tid, lead)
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
            if failure == "wrong-model":
                await says(h, others[0]["stream_id"], "API error", "error", model="<synthetic>")
        failed = await reach(h, tid, "failed")
        assert failed["error"] == ("account_pool_unavailable" if failure == "refused" else "thread_replacement_unanswered")
        for agent in others:
            assert (await h.store.fetch_session(*agent["stream_id"].split(":")))["status"] == "closed"
            # A late answer decides nothing.
            await pane.reply()
            await replace.tick(h.ledger)
            assert (await row(h, tid))["state"] == "failed"
        after = await show(client, tid)
        assert after["lead"] == after["chat"] == lead and after["replacement"]["state"] == "failed"
        await one_delivery(h, tid, lead, others, before)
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


def test_cli_handoff_waits_for_the_same_decision_across_a_restart(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        result = await client.rpc("spawn", schema="SpawnRequestV2", request_id="cli", idempotency_key="cli", handoff=True,
                                  handoff_from_stream_id=lead["stream_id"], initial_prompt="Finish the open map.", **choice())
        assert result["type"] == "spawn.ok", result
        waiting = await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        assert "Finish the open map." in pane.handoff and waiting["actor"] == "daemon"
        assert (await show(client, tid))["lead"] == lead
        for task in list(h.ledger.__dict__.get("_replacements", {}).values()):
            task.cancel()
        await asyncio.sleep(0)
        await pane.reply()
        assert (await row(h, tid))["state"] == "confirming"
        await filing.tick()
        done = await reach(h, tid, "complete")
        assert done["started_at"] == waiting["started_at"]
        assert (await show(client, tid))["lead"] == fresh
        assert (await h.store.fetch_session(*lead["stream_id"].split(":")))["close_kind"] == "handed_off"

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
        await send(client, tid)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        await reach(h, tid, "recovery")
        for _ in range(2):
            await filing.tick()
        await deliver(h)
        assert not h.inputs_at(lead["stream_id"]) and not h.inputs_at(fresh["stream_id"])
        assert (await show(client, tid))["replacement"]["state"] == "recovery"
        notice, = [n for n in await notices(h) if n["notice_id"].startswith(replace.NOTICE)]
        assert notice["recipient_stream_id"] == SEAT_A and lead["stream_id"] in notice["body"]
        assert (await ask(client, tid, fresh, key="replace-2"))["error_code"] == replace.PENDING
        # Ending the thread now would leave an agent that nobody decides about.
        with pytest.raises(ValueError, match=replace.PENDING):
            await command(h, "lead.clear", tid)
        revision = (await command(h, "show", tid))["revision"]
        with pytest.raises(ValueError, match=replace.PENDING):
            await command(h, "finish", tid, request_id="done", reason="Done", evidence="Answered", expected_revision=revision)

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


def test_only_one_replacement_of_a_thread_runs(tmp_path, monkeypatch):
    async def body(h, client, pane, filing, tid, lead):
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        other = await client.rpc("spawn", schema="SpawnRequestV2", request_id="other", idempotency_key="other", handoff=True,
                                 handoff_from_stream_id=lead["stream_id"], initial_prompt="Take over.", **choice())
        assert other.get("error_code") in (replace.PENDING, "handoff_replacement_unproved"), other
        for action, args in (("lead.clear", {}), ("park", dict(request_id="park", reason="Later", due_at="2099-01-01T00:00:00Z")),
                             ("finish", dict(request_id="done", reason="Done", evidence="Answered"))):
            revision = {} if action == "lead.clear" else dict(expected_revision=(await command(h, "show", tid))["revision"])
            with pytest.raises(ValueError, match=replace.PENDING):
                await command(h, action, tid, **args, **revision)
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
