"""Thread status uses authenticated CLI transport and leaves chat history alone."""

import asyncio
import json
import os
import sys

import pytest

from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command


async def status_cli(h, action, *extra, changes=None):
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "HOME": os.environ["HOME"], "AGENT_ORCH_STREAM_ID": h.source[0],
           "AGENT_ORCH_STREAM_TOKEN": h.token, "AGENT_ORCH_WS_URL": h.url,
           "AGENT_ORCH_HOST_ID": "node-a"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent_orch.cli", "thread-ledger", "thread", action,
        h.thread, "--json", *extra, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(
            json.dumps(changes).encode() if changes is not None else None), 15)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == 0, (out, err)
    result = json.loads(out)
    assert result["type"] == f"thread_ledger.thread.{action}.ok"
    return result


@pytest.mark.asyncio
async def test_empty_status_through_cli(tmp_path):
    async with daemon(tmp_path) as h:
        before = await command(h, "show", h.thread)
        result = await status_cli(h, "status")
        assert result["current"] == {"objective": None, "checks": [], "decisions": [], "progress": None}
        assert result["freshness"] == {"objective_present": False, "last_visible_save_at": None,
                                       "progress_at": None, "operator_messages_since_save": None}
        assert result["events"] == [] and result["next_before"] is None
        assert await command(h, "show", h.thread) == before
