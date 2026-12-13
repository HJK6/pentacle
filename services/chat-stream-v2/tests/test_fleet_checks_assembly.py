"""The real daemon assembly registers the fleet guards with its outbound queue."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

CHILD = r'''
import asyncio, json, os, signal, sys
from pathlib import Path
import main
from outbound_notices import OutboundNoticeQueue

root = Path(sys.argv[1])
queues = []
original = OutboundNoticeQueue.__init__
def record(self, *a, **kw):
    original(self, *a, **kw)
    queues.append(self)
OutboundNoticeQueue.__init__ = record

async def watch():
    for _ in range(600):
        if queues and {"fleet_gap", "fleet_check_fault", "guidance_batch"} <= set(queues[0]._guards):
            print(json.dumps(sorted(queues[0]._guards)), flush=True)
            os.kill(os.getpid(), signal.SIGTERM)
            return
        await asyncio.sleep(0.05)
    print("never", flush=True)
    os.kill(os.getpid(), signal.SIGTERM)

original_configure = main.Server.configure_error_alerts
async def configure(self, *a, **kw):
    result = await original_configure(self, *a, **kw)
    asyncio.ensure_future(watch())
    return result
main.Server.configure_error_alerts = configure

args = main.parse_args(["--host", "127.0.0.1", "--port", "0", "--db", str(root / "sessions.db"),
    "--notifications-db", str(root / "notifications.db"), "--assets-db", str(root / "assets.db"),
    "--blob-root", str(root / "blobs"), "--local-host", "fixture-asm", "--tmux-bin", "/usr/bin/true",
    "--spawn-command", "/bin/false", "--claude-bin", "/bin/false", "--codex-bin", "/bin/false",
    "--spawn-cwd", str(root), "--projects-root", str(root / "projects")])
for key in vars(args):
    if key.startswith("disable_"):
        setattr(args, key, True)
main.configure_logging(40)
sys.exit(main.run_bounded(main.run(args)))
'''


@pytest.mark.timeout(120)
def test_the_daemon_assembly_registers_the_fleet_and_guidance_guards(tmp_path):
    root = tmp_path / "daemon"
    root.mkdir(mode=0o700)
    for name in ("home", "projects", "tmp"):
        (root / name).mkdir(mode=0o700)
    here = Path(__file__).parents[1]
    env = {**os.environ, "HOME": str(root / "home"), "TMPDIR": str(root / "tmp"),
           "PYTHONPATH": os.pathsep.join([str(here), str(here.parent)])}
    done = subprocess.run([sys.executable, "-c", CHILD, str(root)], cwd=here, env=env, capture_output=True,
                          text=True, timeout=100)
    lines = [line for line in done.stdout.splitlines() if line.startswith("[")]
    assert lines, (done.stdout[-500:], done.stderr[-1500:])
    kinds = json.loads(lines[0])
    assert {"fleet_gap", "fleet_check_fault", "guidance_batch", "owed_due"} <= set(kinds)
    print("registered guard kinds:", kinds)
