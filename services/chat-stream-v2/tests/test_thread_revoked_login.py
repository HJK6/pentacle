"""A login that ends while its connection stays open can write nothing more to threads."""
import asyncio

import pytest

import thread_registry
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_send_semantics import HOST
from test_thread_direct import install_fake_launcher, install_transcript, native_event, prepare
from test_thread_plus_manual import Pane, seat
from test_thread_record import enable
from test_thread_registry import OPERATOR, command
from test_thread_request import LANE, _bind_lane_lead
from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, operator

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def revision(h, tid):
    return (await command(h, "show", tid))["revision"]


# Each writer runs twice: with the valid login it must succeed, after revocation it must change nothing.
WRITERS = {
    "thread.append": lambda h, n: dict(thread_id=h.thread, input=f"Hello {n}", expected_lead=h.lead),
    "thread.append.v1": lambda h, n: dict(thread_id=h.thread, input=f"Hello {n}", expected_lead=h.lead),
    "thread.append.v2": lambda h, n: dict(thread_id=h.thread, input=f"Hello {n}"),
    "thread.start.v2": lambda h, n: dict(input=f"Hello {n}"),
    "thread.spawn": lambda h, n: choice(),
    "thread.direct.start": lambda h, n: dict(confirmed=True, input=f"Hello {n}", host=HOST, provider="claude"),
    "thread.direct.send": lambda h, n: dict(thread_id=h.private["thread_id"], input=f"Hello {n}",
                                            expected_lead=h.private["lead"]),
    "thread.open": lambda h, n: dict(title=f"Thread {n}"),
    "thread.rename": lambda h, n: dict(thread_id=h.thread, title=f"Name {n}"),
    "thread.lead.set": lambda h, n: dict(thread_id=h.thread, stream=[SENDER, SEAT_B][n]),
    "thread.lead.clear": lambda h, n: dict(thread_id=[h.other, h.thread][n]),
    "thread.finish": lambda h, n: dict(thread_id=[h.other, h.thread][n], reason="Done", evidence="Answered",
                                       expected_revision=h.revisions[n]),
    "tag.add": lambda h, n: dict(subject=f"direct_message:question-{n}", stream=h.chat["stream_id"], tag="thread:" + h.thread),
    "setting.set": lambda h, n: dict(name="thread.evolution.writes", value=["off", "on"][n]),
    "rows.set": lambda h, n: dict(lane=LANE, kind="request", detail="none", timing=["record_only", "immediate"][n]),
    "rows.remove": lambda h, n: dict(lane=LANE, kind="request", detail="none"),  # The second finds no row to remove.
}


def records(conn):
    tables = [row[0] for row in conn.execute("""SELECT name FROM main.sqlite_schema WHERE type='table'
        AND (name GLOB 'v2_thread*' OR name IN ('sessions','v2_send_receipts','v2_assistant_composite_routes','kv'))""")]
    return {table: sorted(map(repr, map(tuple, conn.execute(f"SELECT * FROM {table}")))) for table in tables}


def journey(tmp_path, monkeypatch, action, body):
    monkeypatch.chdir(tmp_path)

    async def run(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as devices, operator(h, devices[1][1]) as client:
            await enable(h)
            first, second = [await client.rpc(SPAWN, request_id=key, **choice()) for key in ("one", "two")]
            h.thread, h.other, h.chat = first["thread_id"], second["thread_id"], second["chat"]
            await command(h, "lead.set", h.thread, stream=SEAT_B, caller=seat(h, SEAT_A))
            h.lead = dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
            install_transcript(h, monkeypatch)
            if action in ("tag.add", "tags"):
                for n in range(2):
                    await client.rpc("send", to_stream_id=h.chat["stream_id"], request_id=f"question-{n}",
                                     optimistic_id=f"question-{n}", text=f"Question {n}")
                    await native_event(h, h.chat["stream_id"], f"Answer {n}", "assistant", f"answer-{n}")
                    await filing.tick()
            if action.startswith("rows"):
                await _bind_lane_lead(h, SEAT_B)
            if action.startswith("thread.direct"):
                monkeypatch.setattr(thread_registry, "evolution_writes", lambda: True)
                install_fake_launcher(h, monkeypatch, [])
                h.private = await client.rpc("thread_ledger.thread.direct.start", request_id="private", confirmed=True,
                                             input="Private", host=HOST, provider="claude")
                await native_event(h, h.private["lead"]["stream_id"], "Private answer", "assistant", "private-answer")
            h.revisions = [await revision(h, h.other), await revision(h, h.thread)]
            await body(h, client, lambda: h.server.operator_credential_registry.revoke(devices[1][0]))

    _run(tmp_path, run, front_desk=True)


@pytest.mark.parametrize("action", WRITERS)
def test_a_revoked_login_writes_nothing_on_its_open_connection(tmp_path, monkeypatch, action):
    async def body(h, client, revoke):
        async def write(n):
            if action == "rows.remove" and not n:
                await h.ledger.request("rows.set", WRITERS["rows.set"](h, 0), OPERATOR)
            return await client.rpc("thread_ledger." + action, request_id=f"write-{n}", **WRITERS[action](h, n))

        allowed = await write(0)
        assert allowed["type"] == f"thread_ledger.{action}.ok", allowed
        if h.inputs_at(SEAT_B):
            await native_event(h, SEAT_B, "Answered.", "assistant", "answer")
        revoke()
        before, inputs = await h.store.submit(records), list(h.tmux.inputs)
        refused = await write(1)
        assert "unauthorized" in refused.get("error_code", ""), refused
        assert await h.store.submit(records) == before and h.tmux.inputs == inputs

    journey(tmp_path, monkeypatch, action, body)


READERS = {
    "thread.direct.show": lambda h: dict(thread_id=h.private["thread_id"]),
    "thread.show": lambda h: dict(thread_id=h.thread, include_context=True),
    "thread.list": lambda h: {},
    "timeline": lambda h: dict(thread=h.thread, full=True),
    "tags": lambda h: dict(subject="direct_message:question-0", stream=h.chat["stream_id"]),
    "thread.status": lambda h: dict(thread_id=h.thread),
    "thread.pending.v2": lambda h: dict(thread_id=h.thread),
    "thread.append.status.v2": lambda h: dict(thread_id=h.thread, original_request_id="saved"),
    "rows.list": lambda h: dict(lane=LANE),
}


@pytest.mark.parametrize("action", READERS)
def test_a_revoked_login_reads_nothing_on_its_open_connection(tmp_path, monkeypatch, action):
    async def body(h, client, revoke):
        args = READERS[action](h)
        allowed = await client.rpc("thread_ledger." + action, request_id="read-1", **args)
        assert allowed["type"] == f"thread_ledger.{action}.ok", allowed
        revoke()
        refused = await client.rpc("thread_ledger." + action, request_id="read-2", **args)
        assert "unauthorized" in refused.get("error_code", ""), refused
        assert set(refused) <= {"type", "request_id", "error", "error_code"}, refused

    journey(tmp_path, monkeypatch, action, body)


@pytest.mark.parametrize("action", ["thread.direct.start", "thread.direct.send", "thread.append"])
def test_a_login_revoked_while_its_write_waits_changes_nothing(tmp_path, monkeypatch, action):
    async def body(h, client, revoke):
        before, inputs = await h.store.submit(records), list(h.tmux.inputs)
        async with h.ledger.direct_lock:
            waiting = asyncio.create_task(client.rpc("thread_ledger." + action, request_id="late", **WRITERS[action](h, 0)))
            async with asyncio.timeout(5):
                while not h.ledger.direct_lock._waiters:
                    await asyncio.sleep(0.01)
            revoke()
        refused = await waiting
        assert "unauthorized" in refused.get("error_code", ""), refused
        assert await h.store.submit(records) == before and h.tmux.inputs == inputs

    journey(tmp_path, monkeypatch, action, body)
