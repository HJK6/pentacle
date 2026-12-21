"""Exercise the actual CLI instructions in a delivered tell against an isolated socket."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import sys

import pytest

from store import STREAM_TOKEN_HASH_VERSION
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_outbound_notices import _DelayedUserProof
from test_thread_answer import save, status
from test_thread_cutover import cutoff
from test_thread_direct import prepare
from test_thread_record import enable, opened
from test_thread_work_notice import bind, drain, notices, pending
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def cli(env, command, **values):
    executable, *args = shlex.split(command)
    assert executable == "agent-orch" and args[:2] == ["thread-ledger", "thread"]
    assert args[2] in ("read", "answer")
    args = [values[arg[1:]] if arg.startswith("$") else arg for arg in args]
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", *args, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, (args[2], process.returncode, stderr.decode()[:200])
    if args[2] == "read":
        return json.loads(stdout)


def test_delivered_commands_round_trip_on_loopback(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        h.thread = await opened(h)
        await bind(h, SEAT_B)
        await cutoff(h)
        await enable(h)
        token = secrets.token_urlsafe(32)
        assert await h.store.grant_stream_token(
            *SEAT_B.split(":"), hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION) == "ok"
        h.server.host, h.server.binds, h.server.port = "127.0.0.1", ["127.0.0.1"], 0
        services = Path(__file__).resolve().parents[2]
        env = dict(HOME=str(tmp_path), PATH=os.defpath, PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=os.pathsep.join(map(str, (services, services / "agent-orch"))),
                   PENTACLE_HOST_ID=SEAT_B.split(":")[0], AGENT_ORCH_STREAM_ID=SEAT_B,
                   AGENT_ORCH_WS_URL="ws://127.0.0.1:" + str(await h.server.bind()),
                   AGENT_ORCH_STREAM_TOKEN=token, AGENT_ORCH_RUNTIME_DIR=str(tmp_path / "runtime"))
        try:
            for i in range(1, 4):
                proof = h.comms.submission_proof = _DelayedUserProof()
                original = "Return exactly " + secrets.token_hex(8)
                saved = await save(h, h.thread, key=f"notice-{i}", text=original)
                await return_due(h.composite)
                await drain(h)
                proof.landed = True
                await drain(h)
                assert h.inputs_at(SEAT_B) == i
                text = h.tmux.inputs[-1][1]
                assert original not in text
                read, answer = [line for line in text.splitlines() if line.startswith("agent-orch ")]
                view = await cli(env, read)
                assert view["input"] == original and view["dispatch_id"] == saved["dispatch_id"]
                result = view["input"].removeprefix("Return exactly ")
                await cli(env, answer, dispatch_id=view["dispatch_id"], answer=result)
                assert (await status(h, saved))["state"] == "answered"
                assert not await pending(h)
                await return_due(h.composite)
                await drain(h)
                assert h.inputs_at(SEAT_A) == 0 and h.inputs_at(SEAT_B) == i
                assert len(await notices(h)) == i
                row, = await h.store.submit(lambda conn: conn.execute(
                    "SELECT canonical_payload_json FROM v2_assistant_composite_publications WHERE dispatch_id=?",
                    (saved["dispatch_id"],)).fetchall())
                assert json.loads(row[0])["message"] == result
        finally:
            await h.server.close()

    _run(tmp_path, journey, front_desk=True)
