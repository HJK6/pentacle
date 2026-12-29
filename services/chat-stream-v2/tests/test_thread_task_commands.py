"""Every command in the desk's task text runs as it stands, in every way a thread can lose its agent."""

import asyncio
import re
import shlex
from time import time
from uuid import uuid4

import pytest

import agent_stop
import thread_replace as replace
import thread_staffing as staffing
from account_store import AccountStore
from agent_orch import cli
from store_specs import session_row_conn
from test_account_rotation import binding, observation
from test_assistant_composite_addressing import SEAT_A, SENDER
from test_thread_plus_manual import die, seat
from test_thread_record import rpc
from test_thread_replace import HOST, another, ask, journey, reach, send, successor
from test_thread_registry import command
from test_thread_spawn import choice
from test_thread_task import waits
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
LOSSES = ("closed", "dead", "stopped", "account", "no_account", "failed", "lost_successor", "stuck", "cleared", "went_on")


def lines(text, *words):
    """The command lines of the text, all or those with one of these words."""
    return [line for line in re.findall(r"^agent-orch .+$", text, re.M) if not words or any(f" {word} " in line for word in words)]


async def run(h, monkeypatch, line, caller=SEAT_A):
    """What this line does in a shell of the desk: the real parser, and its request to the service."""
    sent = []

    async def once(_config, payload, **_options):
        payload.setdefault("request_id", f"line-{uuid4()}")  # As the real one does.
        sent.append(payload)
        return {"type": payload["type"] + ".ok"}
    monkeypatch.setattr(cli, "assistant_once", once)
    args = cli.build_parser().parse_args(shlex.split(line)[1:])
    assert await asyncio.to_thread(args.func, args) == 0
    [payload] = sent
    action = payload.pop("type").removeprefix("thread_ledger.")
    return await rpc(h, action, seat(h, caller), **payload)


@pytest.mark.asyncio
async def test_printed_finish_refuses_new_input_after_discussion_task_withdrawal(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_thread_status import update
    from test_thread_task import decide, input_source, live, look, notices, tags

    async with live(tmp_path, preview=False) as h:
        desk = h.desk["stream_id"]
        h.gen = {desk: h.desk["session_generation"]}
        monkeypatch.setattr(h.composite.front_desk_digest, "binding", lambda: (desk, h.gen[desk]))
        source = await decide(h)
        said = tags.instant(source.pop("happened_at"))
        await update(h, "early", [dict(kind="progress", source=source, outcome="Settled", done=True)])
        assert await look(h, monkeypatch, said) == ["done"]
        [body] = [n["body"] for n in await notices(h) if n["notice_id"].startswith(f"thread-help:assignment:{h.thread}:")]
        [finish] = lines(body, "finish")

        await input_source(h, "again", "Wait, one more thing.")
        assert not await look(h, monkeypatch, said)
        with pytest.raises(VerbError, match="thread_revision_conflict"):
            await run(h, monkeypatch, finish, caller=desk)
        assert (await command(h, "show", h.thread))["state"] == "open"


async def meter(h, lead, *, spare):
    """The account of this agent has nothing left. Another one has, or has not."""
    def update(conn):
        store, now = AccountStore(conn, {"enabled": True}, initialize=False), time()
        for alias, pct in (("primary", 100), ("spare", spare)):
            account = binding(alias, host=HOST, provider="claude")
            reading = observation(account, now)
            reading["windows"]["weekly"].update(pct=pct, reset_at=now + 3600)
            store.observe(account.key, reading, now=now)
    await h.store.submit(update)


async def stop(h, stream):
    def step(conn):
        with conn:
            agent_stop.store_stop(conn, session_row_conn(conn, *stream.split(":")), "model", code=None, native="n",
                                  model="another", effort="high", at=agent_stop.stamp())
        return None, agent_stop.current(conn, stream)
    await h.store.agents.change(stream, h.store.submit(step))


async def answer_direct(h, monkeypatch, line):
    """What the agent left unanswered in its own chat is on the list, each with a command that settles it."""
    [item] = (await run(h, monkeypatch, line))["direct_messages"]
    assert item["original_request_id"] == "direct"
    await run(h, monkeypatch, item["command"])
    assert "direct_messages" not in await run(h, monkeypatch, line)


async def lose(h, client, pane, monkeypatch, tid, lead, how):
    if how in ("dead", "failed"):
        await die(h, pane, lead)
    if how == "closed":
        await h.sessions.close(*lead["stream_id"].split(":"), "gone", operator_confirm=True)
    elif how == "stopped":
        await stop(h, lead["stream_id"])
    elif how in ("account", "no_account"):
        # It has a question that it can no longer answer. Its replacement does not wait for that.
        assert (await client.rpc("send", to_stream_id=lead["stream_id"], request_id="asked", optimistic_id="asked",
                                 text="Are you there?"))["submission_confirmed"]
        await meter(h, lead, spare=20 if how == "account" else 100)
    elif how == "cleared":
        await command(h, "lead.clear", tid, caller=seat(h, SEAT_A))
    elif how == "went_on":
        # Nobody is lost. The operator wrote again while a finish had to wait, so that finish no longer fits.
        reasons = waits(monkeypatch)
        assert (await command(h, "finish", tid, caller=seat(h, SEAT_A), request_id="early", reason="Settled"))["wait_code"]
        await send(client, tid, "more")
        reasons.clear()
        with monkeypatch.context() as later:
            later.setattr(staffing, "time", lambda: time() + 60)
            await staffing.retry(h.ledger)
    elif how == "failed":
        monkeypatch.setattr(replace, "ANSWER_LIMIT", replace.timedelta(seconds=1))
        await run(h, monkeypatch, lines((await due(h, tid))["text"], "replace")[0])
        await reach(h, tid, "failed")
        monkeypatch.setattr(replace, "ANSWER_LIMIT", replace.timedelta(seconds=300))
    elif how in ("lost_successor", "stuck"):
        close = h.sessions._close_locked

        async def stuck(host, name, *args, **kwargs):
            if f"{host}:{name}" == lead["stream_id"]:
                return dict(failed=True, reason="pane_process_unkillable")
            return await close(host, name, *args, **kwargs)
        if how == "stuck":
            monkeypatch.setattr(h.sessions, "_close_locked", stuck)
        await ask(client, tid, lead)
        await reach(h, tid, "confirming")
        fresh = await successor(h, tid)
        await pane.reply()
        await reach(h, tid, "recovery" if how == "stuck" else "complete")
        await die(h, pane, fresh)


async def due(h, tid):
    """The task as the desk reads it now."""
    await return_due(h.composite)
    [item] = [item for item in await h.store.read_feature(lambda conn: staffing.due(conn, h.ledger, SEAT_A))
              if item["thread_id"] == tid]
    return item


def world(tmp_path, monkeypatch, how, body, *, asked=False):
    async def scenario(h, client, pane, filing, tid, lead):
        await h.sessions.refresh()
        if asked:
            assert (await client.rpc("send", to_stream_id=lead["stream_id"], request_id="direct", optimistic_id="direct",
                                     text="And in your own chat?"))["submission_confirmed"]
            await filing.tick()
        await lose(h, client, pane, monkeypatch, tid, lead, how)
        if how != "stuck":
            await send(client, tid, "waiting")
        await body(h, client, pane, tid)
    journey(tmp_path, monkeypatch, scenario, accounts=how in ("account", "no_account"))


@pytest.mark.parametrize("which", ["agent", "finish", "answer"])
@pytest.mark.parametrize("how", LOSSES)
def test_each_command_of_the_task_does_what_it_says(tmp_path, monkeypatch, how, which) -> None:
    asked = which == "answer" and how in ("closed", "dead", "stopped", "failed", "cleared")

    async def body(h, client, pane, tid):
        item = await due(h, tid)
        text = item["text"]
        assert len(lines(text, "finish")) == 1 and len(lines(text, "replace", "set")) == 1, text
        assert bool(lines(text, "replace")) == (how not in ("no_account", "stuck", "cleared", "went_on")), text
        assert bool(lines(text, "--ready-for")) == (how == "went_on") and "ONE LINE FOR THE OPERATOR" in lines(text, "finish")[0]
        if which == "answer":
            # An agent that is only out of usage may still come back and answer.
            assert bool(found := lines(text, "pending-replies")) == (how not in ("account", "no_account", "stuck", "went_on")), text
            for line in found:
                [group] = (await run(h, monkeypatch, line))["reply_sets"]
                assert group["members"] == ["waiting"]
                if asked:
                    await answer_direct(h, monkeypatch, line)
        elif which == "finish":
            done = await run(h, monkeypatch, lines(text, "finish")[0])
            assert done["state"] == "finished" and "wait_code" not in done
        elif found := lines(text, "replace"):
            started = (await run(h, monkeypatch, found[0]))["replacement"]
            ordered = another() if how == "lost_successor" else choice()
            assert (started["state"], started["target"]["model"]) == ("pausing", ordered["model"])
            await reach(h, tid, "confirming")
            fresh = await successor(h, tid)
            if how == "account":
                assert (await h.store.fetch_session(*fresh["stream_id"].split(":")))["account_binding"]["alias"] == "spare"
            assert (await due(h, tid))["text"].count("replace") == 0
            await pane.reply()
            await reach(h, tid, "complete")
        elif how == "went_on":
            lead = item["lead"]["stream_id"]
            await h.tell(tell_id="read", to_stream_id=SEAT_A, from_stream_id=lead, text="I have read it.", _auth_context=seat(h, lead))
            await run(h, monkeypatch, lines(text, "set")[0].replace("TELL_ID", "read"))
            assert await h.store.read_feature(lambda conn: staffing.due(conn, h.ledger, SEAT_A)) == []
        else:
            await run(h, monkeypatch, lines(text, "set")[0].replace("AGENT", SENDER))
            assert (await due(h, tid))["lead"]["stream_id"] == SENDER
    world(tmp_path, monkeypatch, how, body, asked=asked)


def test_a_refused_agent_names_no_way_around_the_ruling(tmp_path, monkeypatch) -> None:
    async def body(h, client, pane, tid):
        def refuse(conn):
            with conn:
                conn.execute("UPDATE v2_routing_integrity SET stop_cause='refusal',stop_code='cyber_policy'")
        await h.store.submit(refuse)
        text = (await due(h, tid))["text"]
        assert lines(text, "agent-stop") and not lines(text, "replace", "set")
    world(tmp_path, monkeypatch, "stopped", body)
