"""The operator keeps the thread they opened through every change of the agent that answers it."""
import asyncio

import pytest

import test_send_semantics
import thread_leads
import thread_public_append as native
from account_runtime import AccountRuntime
from sessions import VerbError
from store import Store
from test_account_rotation import binding, policy
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_direct import OPERATOR
from test_thread_plus_manual import Pane, seat, show
from test_thread_record import opened, rpc
from test_thread_registry import command
from test_thread_spawn import (HOST, SPAWN, SpawnCtl, _native_machine, choice, clients,
                               enable, operator, prepare)
from test_thread_work_notice import drain, notices
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


class PromptPane(Pane):
    """The provider boundary is synthetic: it takes the successor's first prompt."""

    async def paste(self, name, text):
        self.prompt = name, text


async def named_accounts(h, ctl):
    from provider_cli_fixtures import seed_pin
    from test_provider_cli_pin import artifact_executor

    runtime = AccountRuntime(h.store, h.sessions, policy=policy())
    for alias in ("primary", "spare"):
        await runtime.run(lambda a, alias=alias: a.register(binding(alias, host=HOST, provider="claude")))
    await runtime.run(lambda a: a.set_default(host=HOST, provider="claude", alias="primary"))
    await seed_pin(runtime)
    await artifact_executor(runtime)
    runtime.attach(h.server, h.comms, h.comms)
    ctl.account_runtime = runtime

    async def confirmed(name, brief, *args, **kwargs):
        return ctl.tmux.prompt == (name, brief)

    ctl._confirm_brief_delivery = confirmed


async def change_account(h, ctl, client, source, account, during=None):
    """The automatic handoff of `spawn --handoff --account`. It writes the new lead as the daemon."""
    key = "handoff-" + account
    prompt = ctl.tmux.paste
    if during:
        async def hold(*args):
            await during()
            await prompt(*args)

        ctl.tmux.paste = hold
    result = await client.rpc("spawn", schema="SpawnRequestV2", request_id=key, idempotency_key=key,
                              handoff=True, handoff_from_stream_id=source, account=account,
                              initial_prompt="Checkpoint: continue the open work.", **choice())
    assert result["type"] == "spawn.ok", result
    await asyncio.wait_for(asyncio.gather(*ctl._background_spawns), 30)
    ctl.tmux.paste = prompt
    result = await client.rpc("await_spawn", spawn_request_id=key)
    assert result["state"] == "ready", result
    sid = result["stream_id"]
    row = await h.store.fetch_session(*sid.split(":"))
    assert row["account_binding"]["alias"] == account
    assert (await h.store.fetch_session(*source.split(":")))["close_kind"] == "handed_off"
    h.gen[sid] = row["session_generation"]
    return dict(stream_id=sid, generation=row["session_generation"])


async def exchange(h, client, filing, tid, lead, former, key, earlier=None):
    """One reply is saved once, reaches only the current lead and is answered once.

    `earlier` is the receipt of the same reply, sent while the change was still under way."""
    detail = await show(client, tid)
    assert detail["lead"] == lead and detail["lead_qualifies"] and "chat" not in detail
    before = {agent["stream_id"]: h.inputs_at(agent["stream_id"]) for agent in (lead, *former)}
    args = dict(thread_id=tid, request_id=key, input="Continue here: " + key)
    saved = await client.rpc("thread_ledger.thread.append.v2", **args)
    assert saved.get("state") == "saved", saved
    assert earlier is None or saved["dispatch_id"] == earlier["dispatch_id"]
    assert detail["append_protocol"] == "composite_v2"
    assert (await client.rpc("thread_ledger.thread.append.v2", **args))["dispatch_id"] == saved["dispatch_id"]
    changed = await client.rpc("thread_ledger.thread.append.v2", **dict(args, input="Different words"))
    assert changed["error_code"] == "thread_public_append_request_conflict"
    for _ in range(2):
        await return_due(h.composite)
        await drain(h)
    notice, = [n for n in await notices(h) if key in n["body"]]
    assert notice["recipient_stream_id"] == lead["stream_id"]
    assert h.inputs_at(lead["stream_id"]) == before[lead["stream_id"]] + 1
    assert all(h.inputs_at(agent["stream_id"]) == before[agent["stream_id"]] for agent in former)

    sequence = (await h.store.read_feature(lambda c: thread_leads.current_assignment(c, tid)))["assignment_sequence"]
    ref = dict(thread_id=tid, original_request_id=key, assignment_sequence=sequence)
    for agent in former:
        with pytest.raises(VerbError):
            await rpc(h, "thread.read.v2", seat(h, agent["stream_id"]), request_id="former-" + key, **ref)
    reader = seat(h, lead["stream_id"])
    read = await rpc(h, "thread.read.v2", reader, request_id="read-" + key, **ref)
    assert read["input"] == args["input"]
    answer = await rpc(h, "thread.answer.v2", reader, request_id="answer-" + key, **ref,
                       dispatch_id=read["dispatch_id"], state="final", message="Answer to " + key)
    assert answer["state"] == "answered"
    await filing.tick()
    page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
    for text in (args["input"], "Answer to " + key):
        assert sum(row.get("text") == text for row in page["entries"]) == 1, page


def journey(tmp_path, monkeypatch, body):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "handoff.db")))

    async def run(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        pane = PromptPane()
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        monkeypatch.setattr(h.sessions, "tmux", pane)
        async with clients(h, tmp_path) as devices:
            async with operator(h, devices[1][1]) as client:
                await enable(h)
                first = await client.rpc(SPAWN, request_id="open", **choice())
                h.gen[first["chat"]["stream_id"]] = first["chat"]["generation"]
                await body(h, ctl, client, filing, first["thread_id"], first["chat"], devices)

    _run(tmp_path, run, front_desk=True)


@pytest.mark.parametrize("second", ["account", "desk", "operator"])
def test_replies_follow_the_thread_through_two_changes_of_agent(tmp_path, monkeypatch, second):
    async def body(h, ctl, client, filing, tid, original, _):
        await named_accounts(h, ctl)
        assert (await show(client, tid))["chat"] == original
        saved = {}

        async def reply():
            assert (await show(client, tid))["lead"] == original
            saved.update(await client.rpc("thread_ledger.thread.append.v2", thread_id=tid, request_id="during-account",
                                          input="Continue here: during-account"))
            assert saved.get("state") == "saved", saved

        lead = await change_account(h, ctl, client, original["stream_id"], "spare", reply)
        await exchange(h, client, filing, tid, lead, [original], "during-account", saved)
        if second == "account":
            latest = await change_account(h, ctl, client, lead["stream_id"], "primary")
        else:
            caller = {"caller": seat(h, SEAT_A)} if second == "desk" else {}
            row = await h.sessions.open(HOST, "colleague", provider="claude", pane_status="pane_alive",
                                        account_binding=binding(host=HOST, provider="claude").public())
            await ctl.account_runtime.bind_launch(row)
            latest = dict(stream_id=HOST + ":colleague", generation=row["session_generation"])
            h.gen[latest["stream_id"]] = latest["generation"]
            await command(h, "lead.set", tid, stream=latest["stream_id"], **caller)
        await exchange(h, client, filing, tid, latest, [original, lead], "after-second")

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["revoked", "scoped", "standing", "no-opening", "private", "former-lead", "finished"])
def test_a_changed_agent_opens_the_thread_to_nobody_else(tmp_path, monkeypatch, case):
    async def body(h, ctl, client, filing, tid, original, devices):
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        lead = dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
        assert (await show(client, tid))["append_protocol"] == "composite_v2"
        send, args = "thread_ledger.thread.append.v2", dict(thread_id=tid, request_id="denied", input="No")
        expected = "thread_public_append_unauthorized"
        if case == "revoked":
            h.server.operator_credential_registry.revoke(devices[1][0])
        elif case == "scoped":
            with pytest.raises(VerbError):
                await rpc(h, "thread.append.v2", dict(OPERATOR, scoped_principal=True), **args)
            return
        elif case == "standing":
            h.ledger.public_append_standing_checker = lambda conn, source: source == tid
        elif case == "no-opening":
            # Without the record of its opening, a thread stays closed whoever leads it.
            def forget(conn):
                with conn:
                    conn.execute("DELETE FROM v2_thread_chats WHERE thread_id=?", (tid,))
            await h.store.submit(forget)
        elif case == "private":
            monkeypatch.setattr(native.thread_direct, "audience", lambda conn, identity: "operator:another")
        elif case == "former-lead":
            send, args = "thread_ledger.thread.append.v1", dict(args, expected_lead=original)
            expected = "thread_public_append_stale_lead"
        elif case == "finished":
            def finish(conn):
                import thread_lifecycle
                with conn:
                    thread_lifecycle._write(conn, tid, "finished", {}, OPERATOR["operator_principal"], None)
            await h.store.submit(finish)
            expected = "thread_transition_invalid"
        result = await client.rpc(send, **args)
        assert result.get("error_code") == expected, result
        for _ in range(2):
            await return_due(h.composite)
            await drain(h)
        assert h.inputs_at(lead["stream_id"]) == h.inputs_at(original["stream_id"]) == 0

    journey(tmp_path, monkeypatch, body)


WRITERS = {
    "thread.append": lambda tid, lead: dict(thread_id=tid, input="Hello", expected_lead=lead),
    "thread.append.v1": lambda tid, lead: dict(thread_id=tid, input="Hello", expected_lead=lead),
    "thread.append.v2": lambda tid, lead: dict(thread_id=tid, input="Hello"),
    "thread.start.v2": lambda tid, lead: dict(input="Hello"),
    "thread.spawn": lambda tid, lead: choice(),
    "thread.direct.start": lambda tid, lead: dict(confirmed=True, input="Hello", **{
        k: choice()[k] for k in ("host", "provider", "model", "effort")}),
    "thread.rename": lambda tid, lead: dict(thread_id=tid, title="Another name"),
    "thread.lead.set": lambda tid, lead: dict(thread_id=tid, stream=SENDER),
    "tag.add": lambda tid, lead: dict(subject="thread_event:1", tag="thread:" + tid),
}


def records(conn):
    tables = [row[0] for row in conn.execute("""SELECT name FROM main.sqlite_schema WHERE type='table'
        AND (name GLOB 'v2_thread*' OR name IN ('sessions','v2_send_receipts','v2_assistant_composite_routes'))""")]
    return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}


@pytest.mark.parametrize("action", WRITERS)
def test_a_revoked_login_writes_nothing_on_its_open_connection(tmp_path, monkeypatch, action):
    async def body(h, ctl, client, filing, tid, original, devices):
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        args = WRITERS[action](tid, dict(stream_id=SEAT_B, generation=h.gen[SEAT_B]))
        h.server.operator_credential_registry.revoke(devices[1][0])
        before = await h.store.submit(records)
        refused = await client.rpc("thread_ledger." + action, request_id="write", **args)
        assert "unauthorized" in refused.get("error_code", ""), refused
        assert await h.store.submit(records) == before and not h.tmux.inputs
        async with operator(h, devices[0][1]) as active:
            allowed = await active.rpc("thread_ledger." + action, request_id="write", **args)
            assert "unauthorized" not in allowed.get("error_code", ""), allowed

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("proved", [True, False])
def test_a_merged_thread_accepts_replies_only_with_every_opening(tmp_path, monkeypatch, proved):
    async def body(h, ctl, client, filing, tid, original, _):
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        if proved:
            other = (await client.rpc(SPAWN, request_id="other", **choice()))["thread_id"]
        else:
            other = await opened(h, "Another thread")
            await h.store.submit(lambda conn: forget_origin(conn, other))
        plan = await command(h, "merge.preview", other, survivor_id=tid)
        await command(h, "merge", other, survivor_id=tid, request_id="combine", reason="One topic",
                      expected_revision=plan["expected_revision"],
                      expected_survivor_revision=plan["expected_survivor_revision"])
        result = await client.rpc("thread_ledger.thread.append.v2", thread_id=tid, request_id="merged", input="Next")
        assert result.get("state") == "saved" if proved else (
            result.get("error_code") == "thread_public_append_unauthorized"), result

    journey(tmp_path, monkeypatch, body)


def forget_origin(conn, identity):
    with conn:
        conn.execute("DROP TRIGGER IF EXISTS v2_thread_public_origins_no_delete")
        conn.execute("DELETE FROM v2_thread_public_origins WHERE thread_id=?", (identity,))
