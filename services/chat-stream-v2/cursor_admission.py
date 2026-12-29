"""Bounded, zero-model-request Cursor admission. Called off the event loop."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import subprocess
import time
import uuid


def _create_chat(agent: str, cwd: str, timeout: float = 20) -> str:
    master, slave = pty.openpty()
    child = None
    try:
        child = subprocess.Popen([agent, 'create-chat'], cwd=cwd, stdin=slave, stdout=slave,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        os.close(slave)
        slave = -1
        output = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if select.select([master], [], [], min(.1, max(0, deadline-time.monotonic())))[0]:
                try:
                    part = os.read(master, 4096)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    part = b''
                if not part:
                    break
                output.extend(part)
                if len(output) > 65536:
                    raise ValueError('cursor_chat_create_failed')
            if child.poll() is not None:
                # Drain any final UUID bytes before inspecting the exit status.
                if not select.select([master], [], [], 0)[0]:
                    break
        remaining = deadline - time.monotonic()
        if remaining <= 0 or child.wait(timeout=max(.01, remaining)) != 0:
            raise ValueError('cursor_chat_create_failed')
        # Cursor also writes control sequences to its terminal, one of them after the id.
        value = _CONTROL.sub('', output.decode('utf-8', 'replace')).strip()
        if str(uuid.UUID(value)) != value:
            raise ValueError('cursor_chat_create_failed')
        return value
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ValueError('cursor_chat_create_failed') from None
    finally:
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        os.close(master)
        if slave != -1:
            os.close(slave)


# One sentence per refusal code. Every path that refuses a Cursor start uses it.
REFUSALS = {
    'cursor_not_authenticated': 'Cursor is signed out on this machine. Sign in with the Cursor command line, then start again.',
    'provider_executable_missing': 'Set cursor_agent_bin to the full path of the pinned Cursor launcher on this machine.',
    'cursor_version_mismatch': 'The Cursor release on this machine is not the one Pentacle is set to use.',
    'cursor_status_unreadable': 'Cursor did not answer the sign-in check. Try again in a minute.',
    'cursor_chat_create_failed': 'Cursor could not create a chat. Try again in a minute.',
    'cursor_cwd_invalid': 'Cursor cannot use that folder.',
    'cursor_remote_unsupported': 'Cursor chats can only start on the machine that runs Pentacle.',
    'cursor_named_accounts_unsupported': 'Cursor uses the one account signed in on this machine.',
    'cursor_resume_not_found': 'No closed Cursor chat with that id is known here.',
    'cursor_resume_still_open': 'That Cursor chat is still open. Close it before resuming.',
    'cursor_resume_cwd_mismatch': 'A resumed Cursor chat keeps its original folder. Leave the folder option out.',
}

#: The whole admission, plan read included, answers within this many seconds.
DEADLINE_S = 25.0
VERSION_S, STATUS_S, PLAN_S, CREATE_S = 15.0, 15.0, 4.0, 20.0
_CONTROL = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_PLAN = re.compile(r'[A-Za-z0-9 ]{1,40}')


def cursor_refusal(code: str) -> str:
    """The plain sentence for a Cursor refusal code; other codes stay as they are."""
    return REFUSALS.get(code, code)


def plan_notice(plan: str) -> str:
    return f'Cursor plan: {plan}. Cursor does not report how much allowance is left.'


def _read_plan(agent: str, timeout: float) -> str:
    """Cursor's subscription tier, or 'unknown'. Never refuses; makes no model request."""
    if timeout <= 0:
        return 'unknown'
    try:
        result = subprocess.run([agent, 'about', '--format', 'json'], capture_output=True,
                                timeout=timeout, text=True)
        tier = json.loads(result.stdout).get('subscriptionTier') if result.returncode == 0 else None
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return 'unknown'
    return tier if isinstance(tier, str) and _PLAN.fullmatch(tier) else 'unknown'


def prepare_cursor(machine, *, cwd: str | None = None, chat_id: str | None = None) -> dict:
    """Check the pinned release, sign-in and plan; create a chat unless resuming ``chat_id``."""
    deadline = time.monotonic() + DEADLINE_S

    def remaining(cap: float, code: str) -> float:
        left = min(cap, deadline - time.monotonic())
        if left <= 0:
            raise ValueError(code)
        return left

    try:
        target = Path(cwd or machine.cwd).resolve(strict=True)
        if not target.is_dir() or not os.access(target, os.W_OK):
            raise OSError()
        for part in (target / '.cursor', target / '.cursor/sessions'):
            if part.is_symlink() or (part.exists() and not part.is_dir()):
                raise OSError()
    except (OSError, RuntimeError):
        raise ValueError('cursor_cwd_invalid') from None
    agent = machine.cursor_agent_bin and shutil.which(machine.cursor_agent_bin)
    if not agent:
        raise ValueError('provider_executable_missing')
    agent = str(Path(agent).resolve())
    try:
        result = subprocess.run([agent, '--version'], capture_output=True, text=True,
                                timeout=remaining(VERSION_S, 'cursor_version_mismatch'))
        if result.returncode != 0 or result.stdout.strip() != machine.cursor_version:
            raise ValueError('cursor_version_mismatch')
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('cursor_version_mismatch') from None
    try:
        result = subprocess.run([agent, 'status', '--format', 'json'], capture_output=True, text=True,
                                timeout=remaining(STATUS_S, 'cursor_status_unreadable'))
        status = json.loads(result.stdout)
        if result.returncode != 0 or not isinstance(status, dict) or type(status.get('isAuthenticated')) is not bool:
            raise ValueError()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ValueError('cursor_status_unreadable') from None
    if status['isAuthenticated'] is not True:
        raise ValueError('cursor_not_authenticated')
    if chat_id is None:
        chat_id = _create_chat(agent, str(target), remaining(CREATE_S, 'cursor_chat_create_failed'))
    # The optional plan read goes last and gets only what is left, so it can never refuse a start.
    plan = _read_plan(agent, min(PLAN_S, deadline - time.monotonic()))
    return {'agent': agent, 'cwd': str(target), 'cli_version': machine.cursor_version,
            'chat_id': chat_id, 'plan': plan}
