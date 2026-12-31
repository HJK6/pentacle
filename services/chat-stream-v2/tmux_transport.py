"""Local and SSH tmux transport primitives."""

from __future__ import annotations

import asyncio
import base64
from contextvars import ContextVar
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from agent_stop import Agents, STOPPED
from boot_ready import choice_list_open
from machines import ssh_command, ssh_tmux_command
from prockill import spawn_options, terminate_and_reap
from sessions import VerbError, input_begins


log = logging.getLogger("chat_streamd_v2.tmux_transport")
RECEIPT_TIMEOUT_S = 15.0
POLL_INTERVAL_S = 0.1
CAPTURE_LINES = "-200"
NEEDLE_MAX = 24


TRANSCRIPT_DIRS = ("/.claude/projects/", "/.codex/sessions/", "/.gemini/sessions/", "/.cursor/sessions/")
#: A delayed-restart adoption means the brief was among the LAST things
#: submitted before the crash, so it lives near the tail of the log. Read only
#: the tail: bounds the boot-path file read without losing the relevant span.
MAX_TRANSCRIPT_BYTES = 4 * 1024 * 1024

# Provider TUIs become lossy once a paste is collapsed into a composer
# placeholder. Keep the wire pointer comfortably below the observed failure
# boundary and make the complete prompt durable on the target host instead.
INITIAL_PROMPT_STAGE_THRESHOLD_BYTES = 256
PROMPT_STAGE_ROOT = Path("/tmp")
PROMPT_STAGE_DIR_NAME = "pentacle-prompt-stage"


#: Codex opens a suggestion list for these endings, and the list takes F12.
_SUGGESTION_ENDING = re.compile(r"(?:\A/|(?<!\S)[@$])\S*\Z")

#: Everything a human keyboard cannot produce inside a paste. Tab, LF and CR
#: are the only control characters an injected message may legitimately carry.
_UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PASTE_END = "\x1b[201~"
SPEC_ID_RE = re.compile(r"^[A-Za-z0-9_-]+__[A-Za-z0-9_-]+$")


def _prompt_stage_path(text: str) -> tuple[Path, str, bytes]:
    data = text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    return PROMPT_STAGE_ROOT / PROMPT_STAGE_DIR_NAME / f"pentacle-initial-prompt-{digest}.txt", digest, data


def _atomic_stage_local(path: Path, data: bytes) -> None:
    """Write one content-addressed prompt with no visible partial file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Tighten only the daemon-owned staging directory. The configured root may
    # be a shared system directory such as /tmp and is never ours to chmod.
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex[:12]}")
    try:
        fd = os.open(str(temporary), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path.parent, 0o700)
        os.chmod(path, 0o600)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


INPUT_GUARD_FDS: ContextVar[tuple[int, ...]] = ContextVar("thread_public_transport_fds", default=())


class ChatGuard:
    """A copied task context must not grant another send the dispatch lock."""

    def __init__(self, fd, tmux, name):
        self.fd = fd
        self.owner = asyncio.current_task()
        # Hosts creates a fresh Tmux for each lookup. Bind the actual route.
        self.route = self._route(tmux)
        self.target = _target(name)

    @staticmethod
    def _route(tmux):
        return tuple(getattr(tmux, key, None) for key in ("ssh_target", "ssh_bin", "bin"))

    def check(self, tmux, args=()):
        if self.owner is not asyncio.current_task() or self.route != self._route(tmux):
            raise VerbError("thread_chat_transport_mismatch", "Chat transport owner or route changed")
        # Staging and buffer management have no pane. Every pane command
        # must carry exactly the bound session target.
        if not args:
            return
        targets = [value for flag, value in zip(args, args[1:]) if flag == "-t"]
        if args[0] in ("load-buffer", "delete-buffer") and not targets:
            return
        recipient = RECIPIENT.get()
        pane = _input_target(recipient.name) if recipient is not None and _target(recipient.name) == self.target else None
        if (args[0] not in ("capture-pane", "display-message", "paste-buffer", "send-keys")
                or targets not in ([self.target], [pane])):
            raise VerbError("thread_chat_transport_mismatch", "Chat pane changed")


CHAT_GUARDS: ContextVar[tuple[ChatGuard, ...]] = ContextVar("thread_chat_guards", default=())


class Recipient:
    """The session one message was accepted for, and the pane tmux first named for it.

    Read the pane before `look`: a pane read afterwards could already be the next
    session's. tmux never uses a pane ID again while its server runs. After a restart
    a session of the same name can get the same ID. `look` refuses it when the service
    opened that session, but not when it was started in tmux under a name the service
    still has open. A key after the look can reach either. The loaded text cannot: it
    is lost with the old server."""

    def __init__(self, name: str, look: Callable[[], Awaitable[None]], gone: Callable[[], VerbError]):
        self.name = name
        self.look = look
        self.gone = gone
        self.pane: str | None = None

    def pin(self, rc: int, out: str) -> None:
        """Keep the pane named last in tmux's answer; without one nothing may be sent."""
        if self.pane is not None:
            return
        pane = out.split()[-1:]
        if rc == 0 and pane and re.fullmatch(r"%[0-9]+", pane[0]):
            self.pane = pane[0]
        elif (rc == 0 and not out.strip()) or (rc != 0 and _pane_gone(out)):
            # For a missing session tmux fills the query with blanks and reports no error.
            raise self.gone()
        else:
            raise VerbError("paste_failed", out.strip() or "pane query failed", phase="not_started")


RECIPIENT: ContextVar[Recipient | None] = ContextVar("message_recipient", default=None)


def _recipient(name: str) -> Recipient | None:
    recipient = RECIPIENT.get()
    return recipient if recipient is not None and recipient.name == name else None


def _input_target(name: str) -> str:
    recipient = _recipient(name)
    # With the session in front, a pane number reused after a server restart is not found under another name.
    return f"{_target(name)}.{recipient.pane}" if recipient is not None and recipient.pane else _target(name)


def _pane_gone(out: str) -> bool:
    """Only a tmux that answers proves this; an unreachable one says nothing about the pane."""
    return any(text in out for text in ("can't find pane", "can't find session", "can't find window"))


#: Input that was held before anything was typed. The sender reads why, and what helps.
HELD_INPUT = frozenset({STOPPED, "choice_list_open", "screen_unreadable"})


def never_typed(exc: Any) -> bool:
    """The input was held and none of it reached the agent, so the same message may go out later."""
    return getattr(exc, "code", None) in HELD_INPUT and exc.extra.get("phase") == "not_started"


#: An agent can always be interrupted, also while it is stopped.
INTERRUPT_KEYS = ("Escape", "C-c")


def types_input(args: tuple[str, ...]) -> bool:
    return args[0] == "paste-buffer" or (args[0] == "send-keys" and "-X" not in args)


async def press_escape(tmux: Any, name: str) -> None:
    """Interrupt only the session the message was accepted for."""
    recipient = _recipient(name)
    if recipient is not None:
        recipient.pin(*await tmux.run("display-message", "-p", "-t", _input_target(name), "#{pane_id}"))
        await recipient.look()
    await tmux.run("send-keys", "-t", _input_target(name), "Escape")


_ACTIVE_LAUNCH_TMUX: ContextVar[Any] = ContextVar(
    "active_launch_tmux", default=None
)


def assert_injectable(text: str, what: str = "message") -> None:
    """Reject text that would escape the bracketed paste instead of riding
    inside it (ledger req 1: "no stray control sequences").

    `ESC[201~` is the paste TERMINATOR: embedded in a brief it ends the paste
    early and the remainder lands in the pane as raw keystrokes — arbitrary
    injection dressed as a message. Bare ESC is just as bad (it is the lead
    byte of every CSI sequence, and B6's interrupt). There is no safe encoding
    that still delivers the author's text verbatim, so this REJECTS: an
    explicit `unsafe_payload` failure, never a mangled injection.
    """
    if PASTE_END in text:
        raise VerbError("unsafe_payload", f"{what} contains a bracketed-paste terminator (ESC[201~)")
    if "\x1b" in text:
        raise VerbError("unsafe_payload", f"{what} contains an ESC control sequence")
    found = _UNSAFE_CONTROL.search(text)
    if found:
        raise VerbError("unsafe_payload", f"{what} contains control character 0x{ord(found.group()):02x}")


#: ANSI/VT control sequences, for the opt-in tell sanitizer (QA #17). CSI is
#: `ESC [ params intermediates final`; OSC is `ESC ] ... (BEL | ESC \)`.
_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def sanitize_injectable(text: str) -> str:
    """Strip ANSI/ESC control sequences so captured terminal output can be
    relayed as a message (QA #17 — opt-in only; the default stays reject).

    Removes CSI/OSC sequences, any remaining bare ESC (including the lead byte
    of the bracketed-paste terminator, whose tail is a CSI already stripped),
    and the other control characters a paste may not carry — leaving tab, LF,
    CR, and all printable text intact. The result is GUARANTEED to pass
    `assert_injectable`, so injection keeps its single safe chokepoint."""
    text = _ANSI_OSC.sub("", text)
    text = _ANSI_CSI.sub("", text)
    text = text.replace("\x1b", "")
    return _UNSAFE_CONTROL.sub("", text)


def _target(session: str) -> str:
    """`=<name>:` — the leading `=` forces an exact session-name match (a bare
    `-t <name>` is a prefix match and can hit another agent's pane); the
    trailing `:` makes it a session target resolving to the active pane, which
    pane-target commands (capture-pane/send-keys/paste-buffer) require. This
    form is the only one accepted by BOTH session- and pane-target commands.
    No shell quoting is needed here: v2 execs tmux directly, never via a shell.
    """
    return f"={session}:"


def _write_local_paste_file(data: bytes) -> str:
    """Write one private tmux input file without blocking the event loop."""
    fd, raw_path = tempfile.mkstemp(prefix="pentacle-paste-", suffix=".txt")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(raw_path)
        except OSError:
            pass
        raise
    return raw_path


def _remote_paste_path() -> str:
    root = f"/tmp/pentacle-paste-{uuid.uuid4().hex}"
    return f"{root}/payload.txt"


# Staging deadline scales with payload size. Small prompt briefs / launch tokens
# keep the historical 10s floor; multi-MB binary attachments (phone photos,
# base64 +33%) get proportionally longer so a slow Tailscale ssh transfer no
# longer trips a fixed 10s deadline (root cause of "failed to stage attachment").
STAGE_TIMEOUT_FLOOR_S = 10.0
STAGE_TIMEOUT_CEILING_S = 180.0
# Operator documents pass their own cap: the per-MiB rate reaches a 25 MiB
# document (about 307 s) before it. Every other payload keeps the cap above.
DOCUMENT_STAGE_TIMEOUT_CEILING_S = 310.0
STAGE_TIMEOUT_PER_MB_S = 12.0
# Payloads at or below this stay at the floor: prompt briefs, launch tokens and
# secrets are all KB-scale, so their staging deadline is left exactly unchanged.
STAGE_TIMEOUT_SMALL_PAYLOAD_BYTES = 256 * 1024

def _stage_timeout(nbytes: int, ceiling_s: float = STAGE_TIMEOUT_CEILING_S) -> float:
    """Payload-size-aware staging deadline in seconds.

    Returns STAGE_TIMEOUT_FLOOR_S for small prompt briefs and grows linearly
    with the raw (pre-base64) payload size above STAGE_TIMEOUT_SMALL_PAYLOAD_BYTES,
    up to ``ceiling_s`` (STAGE_TIMEOUT_CEILING_S unless the caller passes one).
    """
    over = max(0, nbytes - STAGE_TIMEOUT_SMALL_PAYLOAD_BYTES)
    mb = over / (1024 * 1024)
    scaled = STAGE_TIMEOUT_FLOOR_S + mb * STAGE_TIMEOUT_PER_MB_S
    return min(ceiling_s, scaled)


# tmux takes its global environment from the client that starts the server.
# Keep daemon-only settings out of the environment inherited by its panes.
_ASSISTANT_CONFIG_PREFIX = "PENTACLE_ASSISTANT_"
_DAEMON_ENV_KEYS = (
    "PENTACLE_DAEMON_PROGRESS_PATH",
    "PENTACLE_DAEMON_INSTANCE_ID",
    "PENTACLE_DAEMON_STDOUT_PATH",
    "PENTACLE_DAEMON_STDERR_PATH",
    "PENTACLE_DOT_TLS_PORT",
    "PENTACLE_DOT_TLS_BINDS",
    "PENTACLE_DOT_TLS_CERT",
    "PENTACLE_DOT_TLS_KEY",
)


def _local_tmux_env() -> dict[str, str]:
    """Copy the environment without daemon-only settings."""
    return {
        key: value for key, value in os.environ.items()
        if key not in _DAEMON_ENV_KEYS and not key.startswith(_ASSISTANT_CONFIG_PREFIX)
    }


class Tmux:
    """Every tmux call is an `exec` off the event loop — never a shell string,
    never a blocking subprocess (event-loop rule 1).

    A `ssh_target` makes this instance REMOTE: each call is exec'd as
    `ssh <opts> <target> <tmux ...>` via the lifted v1 command construction
    (`machines.ssh_tmux_command` — multiplexed connection, ConnectTimeout,
    ServerAlive), so the peer's tmux is driven over the same interface as the
    local one (`hosts.tmux_for`). Stdin (the paste buffer) is forwarded by SSH
    verbatim, so injection stays byte-exact."""

    def __init__(
        self, bin_path: str = "tmux", *, ssh_bin: str = "ssh",
        ssh_target: str | None = None, connect_timeout: float = 5.0,
        host: str = "", agents: Agents | None = None,
    ) -> None:
        self.bin = bin_path
        self.ssh_bin = ssh_bin
        self.ssh_target = ssh_target
        self.connect_timeout = connect_timeout
        self.host = host
        self.agents = agents or Agents()

    def _argv(self, args: tuple[str, ...]) -> list[str]:
        if self.ssh_target is None:
            return [self.bin, *args]
        return ssh_tmux_command(
            self.ssh_target, self.bin, args,
            ssh_bin=self.ssh_bin, connect_timeout=self.connect_timeout,
        )

    async def run(self, *args: str, stdin: bytes | None = None, timeout: float = 10.0) -> tuple[int, str]:
        """The one place where the service reaches a terminal. Every key passes the stop of its agent."""
        if types_input(args) and args[-1] not in INTERRUPT_KEYS:
            target = args[args.index("-t") + 1]
            name = target.removeprefix("=").partition(":")[0]
            async with self.agents.acting(f"{self.host}:{name}"):
                return await self._run(*args, stdin=stdin, timeout=timeout)
        return await self._run(*args, stdin=stdin, timeout=timeout)

    async def _run(self, *args: str, stdin: bytes | None = None, timeout: float = 10.0) -> tuple[int, str]:
        proc = None
        try:
            argv = self._argv(args)
            public_fds = INPUT_GUARD_FDS.get()
            options = spawn_options(argv)
            if public_fds and self.ssh_target is not None:
                raise VerbError("thread_public_append_remote_deferred", "Public thread input is local only")
            chats = CHAT_GUARDS.get()
            for chat in chats:
                chat.check(self, args)
            if types_input(args):
                input_begins()
            guard_fds = public_fds + tuple(chat.fd for chat in chats)
            if guard_fds:
                guard = str(Path(__file__).with_name("thread_public_send_guard.py"))
                argv = [sys.executable, guard, ",".join(map(str, guard_fds)), str(max(0.1, timeout - 1.0)), *argv]
                options = {**spawn_options(argv), "close_fds": True, "pass_fds": guard_fds}
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                # Remote calls run ssh, whose environment never reaches the peer's tmux.
                env=_local_tmux_env() if self.ssh_target is None else None,
                **options,
            )
            out, _ = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await terminate_and_reap(proc)
            raise VerbError("tmux_timeout", f"tmux {args[0]} timed out after {timeout}s") from exc
        except asyncio.CancelledError:
            await terminate_and_reap(proc)
            raise
        except OSError as exc:
            await terminate_and_reap(proc)
            raise VerbError("tmux_failed", str(exc)) from exc
        return proc.returncode or 0, (out or b"").decode("utf-8", "replace")

    async def has_session(self, name: str) -> bool:
        rc, _ = await self.run("has-session", "-t", _target(name))
        return rc == 0

    async def cwd_exists(self, cwd: str, *, timeout: float = 10.0) -> bool:
        """Check a spawn cwd on this tmux transport's target host.

        Local checks never invoke a shell. Remote checks run one bounded,
        quoted ``test -d`` through the same SSH target used for tmux, so the
        daemon cannot accidentally inspect its own host for a remote spawn.
        ``False`` is reserved for a missing/non-directory path; transport and
        timeout failures remain typed errors rather than false product proof.
        """
        if self.ssh_target is None:
            try:
                return await asyncio.to_thread(Path(cwd).is_dir)
            except (OSError, ValueError):
                return False

        command = f"test -d {shlex.quote(cwd)}"
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *ssh_command(
                    self.ssh_target,
                    command,
                    ssh_bin=self.ssh_bin,
                    connect_timeout=self.connect_timeout,
                ),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await terminate_and_reap(proc)
            raise VerbError("cwd_validation_failed", f"remote cwd check timed out after {timeout}s") from exc
        except asyncio.CancelledError:
            await terminate_and_reap(proc)
            raise
        except OSError as exc:
            await terminate_and_reap(proc)
            raise VerbError("cwd_validation_failed", str(exc)) from exc

        rc = proc.returncode
        if rc == 0:
            return True
        if rc == 1:
            return False
        detail = (out or b"").decode("utf-8", "replace").strip()
        raise VerbError(
            "cwd_validation_failed",
            detail or f"remote cwd check failed with exit {rc}",
        )

    async def session_state(self, name: str) -> str:
        """Tri-state liveness: `alive` / `gone` / `unreachable`.

        Over SSH, `has_session`'s bool collapses a connection failure (ssh exits
        255) into "no session", which would false-close a live remote pane. tmux
        itself exits 0 when the session exists and 1 when it does not, and ssh
        relays that exit code only when it CONNECTED — so any other code (255 no
        route, 127 no remote tmux) is a transport failure, never proof of death.
        Local tmux only ever yields 0/1, so this is correct on both paths."""
        rc, _ = await self.run("has-session", "-t", _target(name))
        if rc == 0:
            return "alive"
        if rc == 1:
            return "gone"
        return "unreachable"

    async def new_session(
        self, name: str, command: str, cwd: str | None = None,
        env: dict[str, str] | None = None, depends_on: tuple[str, ...] = (),
    ) -> None:
        """The only process start. No stop of an agent it depends on can fall between check and start."""
        args = ["new-session", "-d", "-s", name]
        if cwd:
            args += ["-c", cwd]
        # `-e KEY=VAL` injects the creation nonce (spec §D1) into the session's
        # environment so the pane is born carrying its identity — readable off
        # the live pane's process environment from the instant it exists, the
        # only signal that survives the F1 crash window. tmux 3.0+ supports
        # `-e`; the deploy host is 3.4.
        for key, value in (env or {}).items():
            args += ["-e", f"{key}={value}"]
        args.append(command)
        async with self.agents.acting(*depends_on):
            rc, out = await self.run(*args)
        if rc != 0:
            raise VerbError("tmux_launch_failed", out.strip() or "tmux new-session failed")

    async def capture_checked(self, name: str, *, timeout: float = 10.0) -> str:
        """Capture a pane and preserve a transport failure for proof callers.

        Routing-integrity sampling needs to distinguish an empty successful
        capture from a failed capture before it can mint live-pane proof. The
        ordinary ``capture`` method below intentionally keeps its historical
        empty-string-on-failure contract for delivery/readiness callers.
        """
        rc, out = await self.run(
            "capture-pane", "-p", "-J", "-t", _target(name), "-S", CAPTURE_LINES,
            timeout=timeout,
        )
        if rc != 0:
            raise VerbError("tmux_capture_failed", out.strip() or "tmux capture-pane failed")
        return out

    async def capture(self, name: str, *, timeout: float = 10.0) -> str:
        """`-J` joins wrapped lines: without it tmux breaks a long echo at the
        pane width and any needle spanning the break is invisible.

        This is a compatibility surface used after paste and by readiness,
        receipt, and mirror probes. A failed post-paste capture is inconclusive,
        not a failed delivery; routing-integrity proof callers use
        ``capture_checked`` explicitly.
        """
        try:
            return await self.capture_checked(name, timeout=timeout)
        except VerbError as exc:
            if exc.code == "tmux_capture_failed":
                return ""
            raise

    async def pane_pid(self, name: str) -> str:
        rc, out = await self.run("list-panes", "-t", _target(name), "-F", "#{pane_pid}")
        return out.strip().splitlines()[0] if rc == 0 and out.strip() else ""

    async def session_path(self, name: str) -> str:
        """The folder that the session was started in."""
        rc, out = await self.run("list-panes", "-t", _target(name), "-F", "#{session_path}")
        return out.strip().splitlines()[0] if rc == 0 and out.strip() else ""

    async def pane_identity(self, name: str) -> dict[str, str] | None:
        """Read the pane binding used for process-instance reaping proofs."""
        rc, out = await self.run(
            "list-panes", "-t", _target(name),
            "-F", "#{pane_pid}|#{pane_id}|#{pane_tty}|#{socket_path}|#{session_name}",
        )
        records = [line.split('|') for line in out.splitlines() if line.strip()] if rc == 0 else []
        if not records or any(
            len(fields) != 5 or not all(fields) or fields[4] != name
            or not fields[0].isascii() or not fields[0].isdigit() or int(fields[0]) <= 0
            for fields in records
        ):
            return None
        fields = records[0]
        return {
            "pane_pid": fields[0], "pane_id": fields[1], "tty": fields[2],
            "tmux_socket": fields[3], "session_name": fields[4],
        }

    async def close_pane_identity(self, name: str) -> dict[str, str] | None:
        """Read one live, unambiguous pane for the close ownership bracket.

        These server versions expose STATUSREADY through both exit fields,
        independently of pane_dead's delayed fd teardown. Unknown formats
        expand empty, so only a qualified responding-server version can make
        those empty fields evidence. Keep this separate from persisted proofs.
        """
        keys = ("pane_pid", "pane_id", "tty", "tmux_socket", "session_name",
                "session_id", "server_pid", "server_version", "pane_dead",
                "pane_pipe", "pane_dead_status", "pane_dead_signal")
        rc, out = await self.run(
            "list-panes", "-s", "-t", _target(name), "-F",
            "#{pane_pid}|#{pane_id}|#{pane_tty}|#{socket_path}|#{session_name}|"
            "#{session_id}|#{pid}|#{version}|#{pane_dead}|#{pane_pipe}|"
            "#{pane_dead_status}|#{pane_dead_signal}",
        )
        lines = out.splitlines()
        if rc != 0 or len(lines) != 1:
            return None
        fields = lines[0].split("|")
        if len(fields) != len(keys) or not all(fields[:-2]) or any(fields[-2:]):
            return None
        pane = dict(zip(keys, fields))
        if (pane["session_name"] != name or pane["server_version"] not in {"3.4", "3.7c"}
                or pane["pane_dead"] != "0" or pane["pane_pipe"] != "0"
                or not re.fullmatch(r"%[0-9]+", pane["pane_id"])
                or not re.fullmatch(r"\$[0-9]+", pane["session_id"])):
            return None
        for key in ("pane_pid", "server_pid"):
            if not re.fullmatch(r"[0-9]+", pane[key]) or int(pane[key]) <= 0:
                return None
        return pane

    async def kill_session(self, name: str) -> None:
        await self.run("kill-session", "-t", _target(name))

    async def kill_pane(self, pane_id: str) -> None:
        """Kill one already-resolved tmux pane, never a reused session name."""
        await self.run("kill-pane", "-t", pane_id)

    async def _cancel_copy_mode(self, name: str) -> bool:
        """Leave tmux copy-mode before a write can be consumed as a mode key."""
        recipient = _recipient(name)
        rc, out = await self.run(
            "display-message", "-p", "-t", _input_target(name), "#{pane_in_mode} #{pane_mode} #{pane_id}",
        )
        if recipient is not None:
            recipient.pin(rc, out)
        target = _input_target(name)
        if rc != 0:
            log.warning("pane_mode_query_failed stream=%s detail=%s", name, out.strip())
            return False
        fields = out.strip().split(maxsplit=1)
        if not fields or fields[0] != "1":
            return False
        mode = fields[1].split()[0] if len(fields) > 1 else "unknown"
        if recipient is not None:
            await recipient.look()
        rc, out = await self.run("send-keys", "-t", target, "-X", "cancel")
        if rc != 0:
            log.warning("pane_mode_cancel_failed stream=%s mode=%s detail=%s", name, mode, out.strip())
            return True
        rc, out = await self.run(
            "display-message", "-p", "-t", target, "#{pane_in_mode} #{pane_mode}",
        )
        if rc != 0 or out.strip().split(maxsplit=1)[:1] == ["1"]:
            log.warning("pane_mode_cancel_failed stream=%s mode=%s detail=%s", name, mode, out.strip())
            return True
        log.warning("pane_mode_cancelled stream=%s mode=%s", name, mode)
        return False

    async def input_mode_clear(self, name: str) -> bool:
        """Fail closed when the pane is in a tmux mode or cannot be inspected."""
        rc, out = await self.run(
            "display-message", "-p", "-t", _target(name), "#{pane_in_mode} #{pane_mode}",
        )
        return rc == 0 and out.strip().split(maxsplit=1)[:1] == ["0"]

    async def _look(self, name: str, phase: str) -> None:
        """Refuse input while a list is open, or while nobody can tell.

        F12 also covers a list that opens after this look. Agents started without
        that key keep the few milliseconds between look and Enter."""
        if phase == "not_started":
            self.agents.check(f"{self.host}:{name}")  # Before a delivery is reserved. The key asks again.
        if await self.input_choice_open(name, phase):
            raise VerbError("choice_list_open", "The agent shows a list that waits for a choice", phase=phase)

    async def input_choice_open(self, name: str, phase: str = "not_started") -> bool:
        """Read only the visible input screen. A choice in scrollback cannot hold new input."""
        try:
            rc, screen = await self.run("capture-pane", "-p", "-J", "-t", _input_target(name))
        except VerbError as exc:
            exc.extra["phase"] = phase
            raise
        if rc != 0:
            recipient = _recipient(name)
            if recipient is not None and _pane_gone(screen):
                raise recipient.gone()
            raise VerbError("screen_unreadable", screen.strip() or "capture-pane failed", phase=phase)
        return choice_list_open(screen)

    async def paste_compact(self, name: str, text: str) -> str | None:
        """Keep a compaction command out of copy mode, including a late mode entry."""
        return await self.paste(name, text, reject_mode=True)

    async def paste(self, name: str, text: str, *, reject_mode: bool = False,
                    preserve_newlines: bool = False,
                    before_body: Callable[[], Awaitable[None]] | None = None,
                    on_enter: Callable[[float], None] | None = None) -> str | None:
        """Human-equivalent injection (ledger req 1): ONE atomic bracketed
        paste of the whole message, then the submit key of the agent.
        No chunking or stray control sequences. tmux 3.4 does not treat `-` as a
        portable stdin path for `load-buffer`, so stage one private local or
        remote file and load that path instead. If supplied, `on_enter` receives
        the monotonic timestamp of successful Enter before paste-file cleanup."""
        assert_injectable(text)  # the one chokepoint every injection passes
        recipient = _recipient(name)
        if reject_mode:
            if not await self.input_mode_clear(name):
                raise VerbError(
                    "pane_mode_active", "pane mode blocks compaction input",
                    phase="not_started",
                )
            pane_in_mode = False
        else:
            pane_in_mode = await self._cancel_copy_mode(name)
        buf = f"v2-{uuid.uuid4().hex[:8]}"
        key = self.agents.submit_key(f"{self.host}:{name}")
        if key != "Enter" and _SUGGESTION_ENDING.search(text):
            text += " "  # Closes the suggestion list. Codex does not keep the space.
        data = text.encode("utf-8")
        paste_path = _remote_paste_path() if self.ssh_target is not None else None
        local_path: str | None = None
        phase = "not_started"
        try:
            if paste_path is not None:
                await self.stage_text(paste_path, data)
            else:
                local_path = await asyncio.to_thread(_write_local_paste_file, data)
                paste_path = local_path

            rc, out = await self.run("load-buffer", "-b", buf, paste_path)
            if rc != 0:
                raise VerbError("paste_failed", out.strip() or "load-buffer failed", phase=phase)
            # Staging cannot reach the receiver. Persist the hold only once
            # staging succeeds and before submitting any body to the pane.
            try:
                await self._look(name, phase)
                if recipient is not None:
                    await recipient.look()
                if before_body is not None:
                    await before_body()
            except BaseException:
                try:
                    await self.run("delete-buffer", "-b", buf)
                except Exception as cleanup_error:
                    log.warning("Staged buffer cleanup failed: %s", type(cleanup_error).__name__)
                raise
            phase = "body_maybe_pasted"
            command = ("paste-buffer", "-b", buf, "-t", _input_target(name), "-d", "-p")
            if preserve_newlines:
                command += ("-r",)
            rc, out = await self.run(*command)
            if rc != 0:
                if recipient is not None and _pane_gone(out):
                    raise recipient.gone()
                raise VerbError("paste_failed", out.strip() or "paste-buffer failed", phase=phase)
            # Returning from paste-buffer proves the bytes reached the pty, not
            # that a provider TUI finished folding the bracketed paste into its
            # composer. Give that transition one normal poll tick before Enter.
            await asyncio.sleep(POLL_INTERVAL_S)
            if reject_mode and not await self.input_mode_clear(name):
                # The body may already be in the composer. Do not cancel tmux
                # mode or send Enter; the caller must retain pending_input.
                raise VerbError(
                    "pane_mode_active", "pane mode changed after compaction paste",
                    phase=phase,
                )
            await self._look(name, phase)
            try:
                rc, out = await self.run("send-keys", "-t", _input_target(name), key)
            except VerbError as exc:
                if exc.code == STOPPED:
                    exc.extra["phase"] = phase  # The text is in the input line, without its key.
                raise
            phase = "enter_failed"
            if rc != 0:
                raise VerbError("paste_failed", out.strip() or "send-keys Enter failed", phase=phase)
            if on_enter is not None:
                on_enter(time.monotonic())
        finally:
            if local_path is not None:
                primary = sys.exception()
                try:
                    await asyncio.to_thread(Path(local_path).unlink, missing_ok=True)
                except Exception as cleanup_error:
                    if primary is None:
                        raise
                    log.warning("Local paste cleanup failed: %s", type(cleanup_error).__name__)
            elif paste_path is not None and self.ssh_target is not None:
                cleanup = (
                    f"rm -f -- {shlex.quote(paste_path)}; "
                    f"rmdir -- {shlex.quote(str(Path(paste_path).parent))}"
                )
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *ssh_command(
                            self.ssh_target,
                            cleanup,
                            ssh_bin=self.ssh_bin,
                            connect_timeout=self.connect_timeout,
                        ),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    await asyncio.wait_for(proc.communicate(), timeout=10.0)
                except Exception:  # noqa: BLE001 - delivery result already settled
                    log.warning("remote paste cleanup failed for %s", paste_path)
        return "pane_in_mode" if pane_in_mode else None

    async def send_enter_compact(self, name: str) -> str | None:
        """Recover only while the pane remains outside tmux modes."""
        return await self.send_enter(name, reject_mode=True)

    async def send_enter(self, name: str, *, reject_mode: bool = False) -> str | None:
        """Enter-only retry seam; callers must never paste the body again."""
        if reject_mode:
            if not await self.input_mode_clear(name):
                raise VerbError(
                    "pane_mode_active", "pane mode blocks compaction Enter",
                    phase="not_started",
                )
            pane_in_mode = False
        else:
            pane_in_mode = await self._cancel_copy_mode(name)
        await self._look(name, "not_started")
        await self._press(name, self.agents.submit_key(f"{self.host}:{name}"))
        return "pane_in_mode" if pane_in_mode else None

    async def answer_first_trust(self, name: str) -> None:
        """The only key the service gives to an open list: the folder question at the first start."""
        await self._cancel_copy_mode(name)
        await self._press(name, "Enter")

    async def _press(self, name: str, key: str) -> None:
        rc, out = await self.run("send-keys", "-t", _input_target(name), key)
        if rc != 0:
            raise VerbError(
                "paste_failed", out.strip() or "send-keys Enter failed", phase="enter_failed",
            )

    async def pretrust_codex_cwd(self, cwd: str, *, code_home: str | None = None) -> None:
        """Persist trust on the same host and CODEX_HOME as the provider."""
        from codex_trust import ensure_codex_trust
        if self.ssh_target is None:
            try:
                await asyncio.to_thread(ensure_codex_trust, cwd, code_home=code_home)
            except (OSError, ValueError) as exc:
                raise VerbError("codex_trust_failed", "local host could not persist cwd trust") from exc
            return
        source = await asyncio.to_thread(Path(__file__).with_name("codex_trust.py").read_text)
        command = "python3 - " + shlex.quote(cwd)
        if code_home is not None:
            command += " " + shlex.quote(code_home)
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *ssh_command(self.ssh_target, command, ssh_bin=self.ssh_bin,
                             connect_timeout=self.connect_timeout),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT)
            await asyncio.wait_for(proc.communicate(source.encode()), timeout=10.0)
            if proc.returncode:
                raise VerbError("codex_trust_failed", "target host could not persist cwd trust")
        except (OSError, asyncio.TimeoutError) as exc:
            await terminate_and_reap(proc)
            raise VerbError("codex_trust_failed", "cwd trust writer unavailable or timed out") from exc
        except asyncio.CancelledError:
            await terminate_and_reap(proc)
            raise

    async def stage_text(self, path: str, data: bytes, *, ceiling_s: float = STAGE_TIMEOUT_CEILING_S) -> None:
        """Atomically stage a prompt on the provider's host.

        Local writes run in the executor. Remote writes stream the bytes over
        the existing bounded SSH transport and perform the same temp-file plus
        rename sequence in the recipient host's shell. The provider therefore
        never observes a partially written brief.
        """
        for chat in CHAT_GUARDS.get():
            chat.check(self)
        if self.ssh_target is None:
            await asyncio.to_thread(_atomic_stage_local, Path(path), data)
            return
        temporary = f"{path}.tmp-{uuid.uuid4().hex[:12]}"
        parent = str(Path(path).parent)
        cleanup_action = f"rm -f -- {shlex.quote(temporary)}"
        command = (
            f"trap {shlex.quote(cleanup_action)} EXIT HUP INT TERM; "
            f"umask 077 && mkdir -p -- {shlex.quote(parent)} "
            f"&& chmod 700 {shlex.quote(parent)} "
            f"&& base64 -d > {shlex.quote(temporary)} "
            f'&& test "$(wc -c < {shlex.quote(temporary)})" -eq {len(data)} '
            f"&& chmod 600 {shlex.quote(temporary)} "
            f"&& mv -f {shlex.quote(temporary)} {shlex.quote(path)}; "
            "rc=$?; if [ \"$rc\" -ne 0 ]; then exit \"$rc\"; fi; "
            "trap - EXIT HUP INT TERM; exit 0"
        )
        stage_timeout = _stage_timeout(len(data), ceiling_s)
        encoded = await asyncio.to_thread(base64.b64encode, data)
        try:
            proc = await asyncio.create_subprocess_exec(
                *ssh_command(self.ssh_target, command, ssh_bin=self.ssh_bin, connect_timeout=self.connect_timeout),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as exc:
            raise VerbError("prompt_stage_failed", str(exc)) from exc
        try:
            out, _ = await asyncio.wait_for(proc.communicate(encoded), timeout=stage_timeout)
        except asyncio.CancelledError:
            await terminate_and_reap(proc)
            raise
        except asyncio.TimeoutError as exc:
            await terminate_and_reap(proc)
            raise VerbError(
                "prompt_stage_failed",
                f"remote staging timed out after {stage_timeout:.0f}s "
                f"(payload {len(data)} bytes)",
            ) from exc
        if proc.returncode != 0:
            detail = (out or b"").decode("utf-8", "replace").strip()
            if proc.returncode == 255:
                raise VerbError(
                    "prompt_stage_failed",
                    f"remote host unreachable: {detail}" if detail else "remote host unreachable",
                )
            raise VerbError("prompt_stage_failed", detail or "remote prompt staging failed")
        # The remote command enforces the private directory/file modes in the
        # same bounded transport round trip.



def _resolve_executable(args: tuple[str, ...]) -> tuple[str, ...]:
    """`lsof` is resolved from PATH, then its standard system locations, so a
    restricted daemon PATH still discovers transcripts."""
    if args and args[0] == "lsof":
        executable = shutil.which("lsof")
        if executable is None:
            executable = next(
                (
                    candidate
                    for candidate in ("/usr/sbin/lsof", "/sbin/lsof")
                    if os.path.isfile(candidate) and os.access(candidate, os.X_OK)
                ),
                "lsof",
            )
        args = (executable, *args[1:])
    return args


async def _exec(*args: str, timeout: float = 10.0) -> tuple[int, str]:
    """Run an arbitrary binary off the event loop, tolerating every failure.

    Used for the transcript probe's `ps`/`lsof` (QA #16) and the host probe's
    `ssh ... true` (hosts.py). `lsof` is resolved as `_resolve_executable` says.
    A missing executable is logged and returns a distinct result; timeout and
    non-zero exit remain inconclusive without raising into the probe loop. A
    timed-out child is KILLED before returning so a hung `ssh` never leaks."""
    args = _resolve_executable(args)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            **spawn_options(args),
        )
    except FileNotFoundError:
        log.error("subprocess executable not found: %s", args[0] if args else "<empty>")
        return 127, f"executable not found: {args[0] if args else '<empty>'}"
    except OSError:
        return 1, ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.CancelledError:
        await terminate_and_reap(proc)
        raise
    except asyncio.TimeoutError:
        await terminate_and_reap(proc)
        return 1, ""
    return proc.returncode or 0, (out or b"").decode("utf-8", "replace")


async def _exec_checked(*args: str, timeout: float = 10.0) -> tuple[int, str, str]:
    """Run a binary for a caller that must tell a run from a failure to run.

    Returns `(rc, stdout, stderr)`. A missing executable or a failed spawn
    raises OSError; a timeout raises TimeoutError after the child is killed."""
    args = _resolve_executable(args)
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException:
        await terminate_and_reap(proc)
        raise
    return (proc.returncode or 0, (out or b"").decode("utf-8", "replace"),
            (err or b"").decode("utf-8", "replace"))


def _search_transcripts(paths: list[str], needle: str) -> bool:
    """True if `needle` (collapsed) appears in the tail of any transcript file.

    Runs in a worker thread (blocking file I/O off the loop). Every read is
    guarded — an unreadable or vanished log is simply not-found, never a raise."""
    for path in paths:
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as fh:
                if size > MAX_TRANSCRIPT_BYTES:
                    fh.seek(size - MAX_TRANSCRIPT_BYTES)
                data = fh.read()
        except OSError:
            continue
        if needle in collapse_ws(data.decode("utf-8", "replace")):
            return True
    return False


def collapse_ws(text: str) -> str:
    """Whitespace-collapsed view of pane text. Applied to BOTH sides of the
    receipt comparison so pane width cannot decide whether a message was
    delivered: tmux wraps, pads and re-indents, and a false negative here made
    spawn kill a session that HAD received its brief."""
    return " ".join(text.split())


#: The provider TUIs collapse a large paste into a ONE-LINE placeholder instead
#: of echoing the pasted text — lifted from v1 `session.py`
#: (`claude_active_draft_has_collapsed_paste` + the codex `[Pasted Content N
#: chars]` form). When this is on screen the receipt's echo needle can NEVER
#: repaint (the brief's tail is inside the collapsed block), so the fast pane
#: tier is provably blind and the receipt must defer to the transcript tier.
_PASTE_PLACEHOLDER = {
    "claude": re.compile(r"\[Pasted text #\d+(?: [^\]]*)?\]"),
    "codex": re.compile(r"\[Pasted Content \d+ chars\]"),
}


def has_collapsed_paste(provider: str, pane_text: str) -> bool:
    """True iff `pane_text` shows `provider`'s collapsed-paste placeholder."""
    pat = _PASTE_PLACEHOLDER.get(provider)
    return bool(pat and pat.search(pane_text))


#: How much of the pre-paste pane tail to anchor the receipt search on. Long
#: enough to be distinctive across a poll, bounded so the search stays O(n).
RECEIPT_ANCHOR_LEN = 120


def new_since(before: str, after: str) -> str:
    """The slice of `after` that appeared AFTER `before` was captured.

    The pane appends at the bottom and drops lines off the top, so `after` is
    `before`'s surviving tail followed by new text. Anchor on the tail of
    `before` (bounded length, shrunk only if tmux reflowed it away) and return
    everything past its LAST occurrence — so a receipt is observed off the echo
    THIS paste produced, never an identical earlier one still on screen (QA
    #15). Both strings are already whitespace-collapsed by the caller."""
    if not before:
        return after
    anchor = before[-RECEIPT_ANCHOR_LEN:]
    while anchor:
        idx = after.rfind(anchor)
        if idx != -1:
            return after[idx + len(anchor):]
        anchor = anchor[1:]
    return after


def receipt_needle(text: str) -> str:
    """The distinctive tail of a message, used to observe its echo in the pane.
    Normalized and short by construction — see NEEDLE_MAX."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return collapse_ws(lines[-1] if lines else text)[:NEEDLE_MAX].strip()


#: Columns a spawn asks `sessions.open` to persist. Named once so the crash-safe
#: intent (written before the pane exists) and the real open can never drift.
OPEN_FIELD_KEYS = (
    "parent_stream_id", "handoff_from_stream_id", "role", "provider",
    "phase", "spec_id", "spec_ids",
    # Lifecycle authorization is independent of whether the spawn carries an
    # initial prompt. The report --terminate close leg reads this durable bit.
    "self_close_on_completion", "no_watch",
    # Arm (a) of the removed Codex runtime guard: the receipt echoes the
    # effective tuple at launch. Unobserved stays explicit (req 2).
    "effective_model", "effective_effort", "opened_by_host_id", "title",
    "spec_resolution", "qualified_spec_ids",
    "spec_binding_provenance", "assigned_spec_id",
)


def _intent(payload: Any) -> dict[str, Any]:
    """A reservation's persisted spawn intent. Unreadable payload -> adopt with
    what the pane itself provides; losing the row is the worse failure."""
    if not payload:
        return {}
    try:
        loaded = json.loads(str(payload))
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def open_fields(msg: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {k: msg.get(k) for k in OPEN_FIELD_KEYS}
    raw_spec_ids = msg.get("spec_ids")
    if isinstance(raw_spec_ids, str):
        fields["spec_ids"] = [raw_spec_ids]
    elif isinstance(raw_spec_ids, (list, tuple, set)):
        fields["spec_ids"] = [str(item) for item in raw_spec_ids if str(item).strip()]
    elif msg.get("spec_id"):
        fields["spec_ids"] = [str(msg["spec_id"])]
    else:
        fields["spec_ids"] = None
    # `sessions.self_close_on_completion` is NOT NULL. Normalize the optional
    # wire field on every spawn shape so bare spawns do not lose the lifecycle
    # state that prompt-bearing flows happen to exercise first.
    fields["self_close_on_completion"] = msg.get("self_close_on_completion") is True
    fields["objective"] = msg.get("objective")
    fields["objective_source"] = msg.get("objective_source")
    fields["visibility"] = msg.get("visibility") or (
        "hidden" if msg.get("parent_stream_id")
        and not (msg.get("handoff") or msg.get("handoff_from_stream_id")) else "default"
    )
    fields["no_watch"] = msg.get("no_watch") is True
    fields["requested_model"] = msg.get("model")
    fields["requested_effort"] = msg.get("effort")
    return fields
