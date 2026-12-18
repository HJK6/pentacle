"""The desk's read must still be true in the transaction retiring that exact occurrence."""
import json
import pytest

from test_release_accountability import _commission

from ledger import Ledger
from test_operator_wait_blocked_idle import ask
from test_work_item_expected_wait import (DAY, FD, FIRST, grant, instance, isolated_config, adopt, seed, register,
                                          wait_row, tracking_clock, LocalPeer, sweep, dispatch, record_recipient_input)
from test_work_item_reminder_routing import LEAD
from work_waits import retirement_key

REVISIONS = {"spec.md": "a"*64, "summary.md": "b"*64}
ACTION = "Compare wake counts on the review date."


async def prepare(s, clock):
    await adopt(s, kind="stale")
    await seed(s, clock[0])
    def pin(conn):
        with conn:
            conn.execute("""UPDATE v2_work_item_observations SET record_json=json_set(record_json,
                '$.document_revisions',json(?)) WHERE spec_id=?""", (json.dumps(REVISIONS), FIRST))
    await s.store.submit(pin)
    desk = await grant(s, FD)
    assert (await register(s, desk, clock[0]+30*DAY))["type"] == "work.defer.ok"
    return {"type": "work.wait.retire", "request_id": "desk", "spec_id": FIRST, "expected": await wait_row(s),
            "from_stream_id": FD, "stream_token": desk, "revisions": REVISIONS, "next_action": ACTION}


async def rpc(s, msg):
    return (await s.server._dispatch(json.dumps(msg), websocket=LocalPeer()))[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["error", "renew", "question", "revision", "deadline", "lead", "active"])
async def test_turnover(tmp_path, monkeypatch, tracking_clock, event):
    async with instance(tmp_path) as s:
        msg = await prepare(s, tracking_clock)
        inputs = record_recipient_input(s, monkeypatch)
        row = msg["expected"]
        if event == "error":
            await s.server.sessions.open("fixture", "observer", provider="shell", role="worker", no_watch=True,
                                         parent_stream_id=FD, spec_ids=[FIRST],
                                         spec_binding_provenance=_commission(FIRST, principal=FD))
            snapshot = await Ledger(s.store, sessions=s.server.sessions)._report_routing_snapshot("fixture:observer")
            assert snapshot["qualified_spec_ids"] == [FIRST]
            await s.store.put_report({"report_id": "observer-failed", "from_stream_id": "fixture:observer",
                "to_stream_id": FD, "msg_id": 0, "status": "error", "summary": "Comparison input missing.",
                "findings": [], "next_action": "none", "ingested_at": row["registered_at"]}, routing_snapshot=snapshot)
            assert (await wait_row(s))["ended_at"]
        if event == "renew":
            tracking_clock[0] += 5
            assert (await register(s, msg["stream_token"], tracking_clock[0]+40*DAY, renew=True))["renewed"]
        if event == "question":
            await ask(s, "q-held", FIRST)
            reply = await s.notify.prompt({"type": "prompt.answer", "question_id": "q-held", "selections": ["yes"],
                                           "_auth_context": {"operator_authenticated": True}})
            assert reply["type"] == "prompt.answer.ok"
        if event == "lead":
            msg.update(from_stream_id=LEAD, stream_token=await grant(s, LEAD))
        if event == "revision":
            msg["revisions"] = REVISIONS | {"summary.md": "c"*64}
        if event == "deadline":
            monkeypatch.setattr("work_wait_retirement.now", lambda: tracking_clock[0]+30*DAY)
        before = await wait_row(s)
        result = await rpc(s, msg)
        proof = await s.store.submit(lambda c: c.execute("SELECT v FROM kv WHERE k=?", (retirement_key(FIRST),)).fetchone())
        if event == "active":
            assert result["type"] == "work.wait.retire.ok", result
            assert (await wait_row(s)) is None and json.loads(proof[0])["start"] == row["registered_at"]
            assert (await rpc(s, msg))["error_code"] == "wait_changed"
        else:
            assert result.get("error_code") == ("unauthorized" if event == "lead" else "wait_changed"), result
            assert not proof and await wait_row(s) == before
        if event == "error":
            for _ in range(2):
                await sweep(s, tracking_clock)
                await dispatch(s)
            assert len([text for _, text in inputs if "ended early" in text]) == 1


@pytest.mark.asyncio
async def test_only_bound_desk_can_retire_through_cli(tmp_path, tracking_clock):
    import asyncio
    import os
    from pathlib import Path
    import sys

    async with instance(tmp_path) as s:
        msg = await prepare(s, tracking_clock)
        receipt = {k: msg[k] for k in ("spec_id", "revisions", "next_action", "expected")}
        s.server.port = 0
        s.server.blobs = None
        port = await s.server.bind()
        async def invoke(actor, token):
            env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8",
                   "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "agent-orch"),
                   "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_HOST_ID": "fixture",
                   "AGENT_ORCH_STREAM_ID": actor, "AGENT_ORCH_STREAM_TOKEN": token,
                   "AGENT_ORCH_TOKEN": "", "AGENT_ORCH_RUNTIME_DIR": str(tmp_path / "cli")}
            proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli",
                "work", "retire-observation", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env)
            out, err = await asyncio.wait_for(proc.communicate(json.dumps(receipt).encode()), 15)
            assert not err, err
            return proc.returncode, json.loads(out)
        try:
            code, reply = await invoke(LEAD, await grant(s, LEAD))
            assert code == 1 and reply["error_code"] == "unauthorized"
            assert await wait_row(s) == msg["expected"]
            code, reply = await invoke(FD, msg["stream_token"])
            assert code == 0 and reply["type"] == "work.wait.retire.ok"
            assert not await wait_row(s)
        finally:
            await s.server.close()
