"""launch.py - provider CLI launch-command + env construction (B3 contract).

LIFTED from v1 per the v1 code-reuse map (2026-08-05, `_artifacts/
v1_code_reuse_map.md`): the launch-command + env construction is healthy v1
code, so it is MIGRATED here in shape rather than reinvented. Sources:
the retired v1 session launcher (claude launch string, `stream_env_assignments`,
`agent_orch_path_export`, `slugify_cwd`, `jsonl_path_for`, `mint_stream_token`,
`CLAUDE_DISALLOWED_TOOLS`) and `codex_provider.py` (`_codex_launch_prefix`,
`_codex_path_export`, `CODEX_OPERATOR_QUESTION_INSTRUCTION`).

What changes vs v1 (the cross-cutting lift rule: logic ports, I/O placement does
not): this module is PURE string construction with no syscalls — the one blocking
step, `tmux new-session`, stays in `spawnctl.Tmux` off the event loop. The
provider/model/effort TUPLE is resolved by the SHARED `_shared.spawn_profiles`
module (imported by `spawnctl.py`, never copied); this module only turns an
already-resolved tuple into the exact shell command + env v1 emits.

B3 contract (spawnctl docstring req 3): the launch envelope carries the declared
env (`PENTACLE_STREAM_ID` / `AGENT_ORCH_STREAM_ID` /
`AGENT_ORCH_STREAM_TOKEN_FILE`) +
caller identity, agent-orch on PATH, and the resolved model/effort flags in v1's
exact form. The `*_launch_tuple` fields in `spawn.ok` are byte-parity with v1.

Machine profile: v2 spawn is localhost-only (spec Phase C), so only the LOCAL
machine's paths are needed. `LocalMachine` mirrors v1 `machines.MachineConfig`'s
field NAMES so the eventual swap to Lane 5's real machines.json subsystem is a
drop-in — Lane 5 owns that subsystem; this is the lane-7 stopgap, resolved from
daemon args/env with the same defaults as v1's `_default_local_machine`.
"""

from __future__ import annotations

import os
import secrets
import shlex
import shutil
import uuid
import hashlib
import inspect
import json
import logging
import sys
from pathlib import Path
from typing import Any
from dataclasses import dataclass, replace

#: The one tool a spawned Claude seat must not expose (operator questions route
#: through `agent-orch prompt ask`, not AskUserQuestion).
CLAUDE_DISALLOWED_TOOLS = "AskUserQuestion"

#: `--no-connectors`: four locks, each named on every start of the seat. The
#: variable and the setting stop the account's connectors before they load, the
#: strict empty list keeps every other MCP server out, and the deny list also
#: covers the built-in tools that reach the account or the web.
NO_CONNECTORS_ENV = "ENABLE_CLAUDEAI_MCP_SERVERS=false"
NO_CONNECTORS_SETTING = {"disableClaudeAiConnectors": True}
NO_CONNECTORS_DISALLOWED_TOOLS = ",".join((
    CLAUDE_DISALLOWED_TOOLS, "mcp__*", "RemoteTrigger", "DesignSync", "WebFetch", "WebSearch",
    "Artifact", "ArtifactData", "ArtifactComments",
))
NO_CONNECTORS_MCP_CONFIG = '{"mcpServers":{}}'
#: The oldest Claude Code the four locks were measured on.
NO_CONNECTORS_MIN_VERSION = (2, 1, 321)

#: Orchestrated Codex seats run with approvals and the sandbox fully bypassed
#: (operator order 2026-11-29). The CLI flag outranks a retained config.toml
#: `sandbox_mode`/`approval_policy`; managed Codex requirements can still refuse
#: it at boot.
CODEX_REQUIRED_FLAGS = ("--dangerously-bypass-approvals-and-sandbox", "--no-alt-screen")
#: No list accepts this key, so a submit can never choose a model or an answer.
CODEX_SUBMIT_KEY_CONFIG = 'tui.keymap.composer.submit=["enter","f12"]'
CODEX_STARTUP_CONFIG = ("check_for_update_on_startup=false", "notice.hide_rate_limit_model_nudge=true",
                        CODEX_SUBMIT_KEY_CONFIG)
CODEX_DISABLED_FEATURES = ("plugins",)

#: Where WSL keeps its per-session Windows-interop sockets.
WSL_INTEROP_ROOT = "/run/WSL"


def _wsl_interop_export() -> str:
    """Shell that exports a live WSL_INTEROP, then execs the seat in its place.

    A tmux pane inherits the server's environment, which has no live socket, so
    each Windows call from the seat (Claude Code's startup registry probe
    included) would stall. The check runs on the seat's host at launch."""
    from provider_accounts import live_wsl_interop
    program = (inspect.getsource(live_wsl_interop) + "import os\n"
               f"print(live_wsl_interop(os.environ.get('WSL_INTEROP'), {WSL_INTEROP_ROOT!r}) or '')\n")
    return (f"interop=$(python3 -c {shlex.quote(program)} 2>/dev/null) && "
            '[ -n "$interop" ] && export WSL_INTEROP="$interop"; exec ')


def _hook_paths(peer_helper):
    helper = peer_helper if isinstance(peer_helper, dict) else {}
    python, script = helper.get("python"), helper.get("script")
    if not all(isinstance(p, str) and os.path.isabs(p) and Path(p).name for p in (python, script)):
        python, script = sys.executable, str(Path(__file__).resolve())
        return python, Path(script).with_name("tools"), False
    return python, Path(script).with_name("tools"), True


def _claude_seat_settings(*, account, peer_helper, no_connectors, route, memory_root):
    """Use the seat host's helper release. A missing hook exits 1 and never blocks."""
    python, tools, peer = _hook_paths(peer_helper)
    if route == "peer" and not peer:
        route = "account" if account else "bare"

    def hook(matcher, filename, *args):
        path = str(tools / filename)
        quoted = shlex.quote(path)
        # Python exits 2 on an unreadable file. Claude treats that as an explicit refusal.
        command = f"test -f {quoted} && test -r {quoted} && exec " + shlex.join([python, "-I", path, *args])
        return {"matcher": matcher, "hooks": [{"type": "command", "timeout": 5, "command": command}]}

    entries = []
    settings = {"hooks": {"PreToolUse": entries}}
    if account:
        settings.update(forceLoginMethod="claudeai", apiKeyHelper="", autoMemoryEnabled=False)
        entries.append(hook("Bash", "search_root_guard.py"))
    if no_connectors:
        settings.update(NO_CONNECTORS_SETTING)
    entries.append(hook("Edit|Write|NotebookEdit", "edit_gate.py", route, str(memory_root or "")))
    return json.dumps(settings, separators=(",", ":"))


#: Operator-question policy injected as a launch-level developer_instructions
#: override (ranks above AGENTS.md). The portable public default routes operator
#: questions through `agent-orch prompt ask` (asynchronous and durable); it is
#: deliberately not fleet-specific. A fleet that wants different behavior (for
#: example a visible seat asking directly in the active chat) injects its own
#: override on top of this one. No apostrophes/quotes so `shlex.quote` of the
#: `key=value` argv element stays clean.
CODEX_OPERATOR_QUESTION_INSTRUCTION = (
    "Orchestrated Pentacle seat: never ask the operator a question by emitting a "
    "prose question and ending your turn, and never via a native approval or "
    "request_user_input surface. When you need operator input, run agent-orch "
    "prompt ask (asynchronous and durable) then continue or report; if that is "
    "impossible, report blocked to your lead. Do not stop your turn waiting for an "
    "operator reply in the pane."
)

THREAD_OUTCOME_INSTRUCTION = (
    "As thread lead, record the next step and owner or ask the outstanding question. When discussion ends, "
    "answer every message, file decisions and hand off work and dated promises. Use agent-orch thread-ledger thread update THREAD_ID --key KEY to save a "
    "progress outcome with the latest operator input as source and done: true. Its --help shows the exact form. This asks the desk to review closure while work continues."
)

# Whatever a lead writes in its thread is read by the user, also in a turn that a private notice started.
PRIVATE_WORK_INSTRUCTION = (
    "This work is private, but the user reads every word you write in this chat. Write none while you work on it, also not "
    "between two commands. Do not repeat an answer, and do not give a result early that the service will ask you for. If you have "
    "nothing to ask or tell the user, your only words are this last line: Nothing new. The user does not see that line. For a report "
    "the user asked for at a set time, always write a full sentence that names its subject instead, for example: No new offers today."
)

FIRST_ANSWER_INSTRUCTION = (
    "In your first answer to a message, already answer everything you can, except what the user wants separately or later. "
    "Never only announce an answer that you could give now. "
)

# Visible, top-level seats are the operator's durable work surface. The idle
# nudge remains a recovery mechanism, but it deliberately does not interrupt a
# working provider. Injecting this launch contract prevents a busy new chat
# from remaining untitled and without a status card indefinitely.
VISIBLE_SESSION_METADATA_INSTRUCTION = (
    "Pentacle visible-session setup: after the first substantive operator request "
    "and before extended work, run `agent-orch title` with a concise durable goal "
    "(two or three words, five at most) and `agent-orch status` with the goal, plan, and current update. Refresh the "
    "status card at material milestones. If `agent-orch title` prints a thread with "
    "thread_id and filing_sequence, run `agent-orch thread-ledger thread show <thread_id> "
    "--include-context --json`; if one of its lane_choices fits the work, run "
    "`agent-orch thread-ledger thread file <thread_id> --expected-filing <filing_sequence> "
    "--home-lane <lane_id>`, otherwise leave it unfiled. Never guess a lane. "
    "Before you start implementing by changing files in a code repository, make sure your work item is in progress "
    "and assigned to you: move it if needed, then run `agent-orch spec assign <stream_id> <spec_id>` with your own "
    "stream_id (PENTACLE_STREAM_ID). Questions, planning, review and memory work need no start. "
    "Execute these commands; do not merely describe them. "
    f"{FIRST_ANSWER_INSTRUCTION}"
    "If you are only taking over a thread being reopened, work silently and end your first turn with exactly this line: Nothing new. "
    f"{THREAD_OUTCOME_INSTRUCTION}"
)

# The marker is deliberately stable: spawnctl uses it to distinguish a real
# tuple launch, which can use Codex's positional initial prompt, from an
# explicit command (usually a test/smoke stub) whose input contract is unknown.
NATIVE_INITIAL_PROMPT_LAUNCHER = "pentacle-native-initial-prompt"


@dataclass(frozen=True)
class LocalMachine:
    """The local host's launch paths. Field names mirror v1 `MachineConfig` so a
    later swap to the real machines.json record is a drop-in (Lane 5)."""

    name: str
    cwd: str
    codex_cwd: str
    claude_bin: str
    codex_bin: str
    projects_root: str
    agent_orch_bin_dir: str | None = None
    gemini_bin: str = "gemini"
    resolve_cwd_locally: bool = True
    cursor_agent_bin: str = ""
    cursor_repl: str = str(Path(__file__).with_name("cursor_repl.py"))
    cursor_version: str = "2026.10.22-27dcf5f"
    claude_file_mentions: bool = False


def local_machine(
    name: str,
    *,
    cwd: str | None = None,
    claude_bin: str | None = None,
    codex_bin: str | None = None,
    gemini_bin: str | None = None,
    cursor_agent_bin: str | None = None,
    cursor_repl: str | None = None,
    cursor_version: str | None = None,
    projects_root: str | None = None,
    agent_orch_bin_dir: str | None = None,
) -> LocalMachine:
    """Resolve the local machine profile from daemon args/env, defaulting exactly
    as v1's `_default_local_machine` (session.py). Every field is overridable so a
    test can point `claude_bin`/`codex_bin` at a stub and `cwd` at a tmp dir."""
    home = os.path.expanduser("~")
    resolved_cwd = cwd or os.path.join(home, "agent-workspace")
    resolved_claude = claude_bin or os.path.join(home, ".local/bin/claude")
    return LocalMachine(
        name=name,
        cwd=resolved_cwd,
        codex_cwd=resolved_cwd,
        claude_bin=resolved_claude,
        codex_bin=codex_bin or "codex",
        gemini_bin=gemini_bin or "gemini",
        cursor_agent_bin=(cursor_agent_bin or "").strip(),
        cursor_repl=cursor_repl or str(Path(__file__).with_name("cursor_repl.py")),
        cursor_version=cursor_version or "2026.10.22-27dcf5f",
        projects_root=projects_root or os.path.join(home, ".claude/projects"),
        # Keep an explicit profile/CLI value here. When it is absent, the
        # provider-specific command builder derives the fallback after the
        # active provider is known; resolving from Claude here misroutes a
        # local Codex launch when the two installs live in different dirs.
        agent_orch_bin_dir=agent_orch_bin_dir,
    )


def machine_from_config(cfg: Any, *, provider: str = "claude") -> LocalMachine:
    """A launch profile for a PEER host from its parsed machines.json record
    (`machines.MachineConfig` — same field names as v1). Every path must be
    remote-absolute; missing essentials raise so a remote tuple spawn fails
    with a configuration error instead of running local paths on the peer
    (the cutover-day remote-canary failure mode). The active provider is
    validated independently so a Codex-only legacy profile does not need a
    Claude path merely to launch Codex."""
    if provider == "cursor":
        if getattr(cfg, "ssh_target", None) is not None:
            raise ValueError("cursor_remote_unsupported")
        return local_machine_from_config(cfg)
    if provider not in ("claude", "codex", "gemini"):
        raise ValueError(f"provider_unknown: {provider}")
    provider_bin = getattr(cfg, f"{provider}_bin", "") or ""
    if not (provider_bin and cfg.cwd and cfg.projects_root):
        raise ValueError(
            f"machines.json entry for {cfg.name} lacks {provider}_bin/cwd/projects_root"
        )
    ssh_target = getattr(cfg, "ssh_target", None)
    if provider == "gemini" and ssh_target is not None:
        raise ValueError("gemini_remote_unsupported: native recording ingest is local only")
    if ssh_target is not None and not str(ssh_target).strip():
        raise ValueError(f"machines.json entry for {cfg.name} has a blank ssh_target")
    explicit_agent_orch = getattr(cfg, "agent_orch_bin_dir", None)
    if explicit_agent_orch and not os.path.isabs(explicit_agent_orch):
        raise ValueError(
            f"machines.json entry for {cfg.name} needs an absolute agent_orch_bin_dir"
        )
    provider_executable = _shell_executable(provider_bin)
    if ssh_target is not None and (
        not os.path.isabs(provider_executable)
        or not os.path.isabs(cfg.cwd)
        or not os.path.isabs(cfg.projects_root)
    ):
        raise ValueError(
            f"machines.json entry for {cfg.name} needs absolute {provider}_bin/cwd/projects_root "
            "for remote tuple launch"
        )
    return LocalMachine(
        name=cfg.name,
        resolve_cwd_locally=ssh_target is None,
        cwd=cfg.cwd,
        codex_cwd=getattr(cfg, "codex_cwd", None) or cfg.cwd,
        claude_bin=cfg.claude_bin or "",
        codex_bin=cfg.codex_bin or "",
        gemini_bin=getattr(cfg, "gemini_bin", "") or "",
        projects_root=cfg.projects_root,
        agent_orch_bin_dir=(
            explicit_agent_orch
            or _agent_orch_bin_dir_default(
                provider_bin=provider_bin, tmux_bin=cfg.tmux_bin or "tmux",
                allow_ambient=False,
            )
        ),
        claude_file_mentions=getattr(cfg, "claude_file_mentions", False),
    )


def raw_command_machine_from_config(cfg: Any) -> LocalMachine:
    """Build the target profile needed to envelope a raw command launch.

    Raw commands have no provider tuple to select a binary from, but they still
    run on a concrete host. Prefer the explicit target-host orchestration path;
    when it is omitted, derive it from one of that host's absolute provider
    paths. Never fall back to the daemon's ambient PATH for a remote target.
    """
    explicit_agent_orch = getattr(cfg, "agent_orch_bin_dir", None)
    provider_bin = getattr(cfg, "claude_bin", "") or getattr(cfg, "codex_bin", "") or getattr(cfg, "gemini_bin", "") or ""
    provider_executable = _shell_executable(provider_bin) if provider_bin else ""
    is_remote = getattr(cfg, "ssh_target", None) is not None
    if is_remote and not explicit_agent_orch and not os.path.isabs(provider_executable):
        raise ValueError(
            f"machines.json entry for {cfg.name} needs an absolute provider path "
            "or explicit agent_orch_bin_dir for raw command launch"
        )
    if explicit_agent_orch and not os.path.isabs(explicit_agent_orch):
        raise ValueError(
            f"machines.json entry for {cfg.name} needs an absolute agent_orch_bin_dir"
        )
    agent_orch_bin_dir = explicit_agent_orch
    if not agent_orch_bin_dir and provider_bin:
        agent_orch_bin_dir = _agent_orch_bin_dir_default(
            provider_bin=provider_bin, tmux_bin=getattr(cfg, "tmux_bin", "tmux") or "tmux",
            allow_ambient=False,
        )
    if is_remote and not agent_orch_bin_dir:
        raise ValueError(
            f"machines.json entry for {cfg.name} has no target-host agent-orch path"
        )
    return LocalMachine(
        name=cfg.name,
        cwd=getattr(cfg, "cwd", "") or "",
        codex_cwd=getattr(cfg, "codex_cwd", None) or getattr(cfg, "cwd", "") or "",
        claude_bin=getattr(cfg, "claude_bin", "") or "",
        codex_bin=getattr(cfg, "codex_bin", "") or "",
        projects_root=getattr(cfg, "projects_root", "") or "",
        agent_orch_bin_dir=agent_orch_bin_dir,
    )


def _shell_executable(command: str) -> str:
    """Return the executable portion of a shell-style configured command."""
    parts = _command_parts(command)
    return parts[0] if parts else ""


def _command_parts(command: str) -> list[str]:
    """Split a configured command while preserving absolute paths with spaces."""
    if not os.path.isabs(command):
        return shlex.split(command)
    # Keep the raw executable substring intact. `shlex.split` cannot round-trip
    # a literal apostrophe in an unquoted path, while provider arguments in the
    # supported command form begin with an option flag.
    for idx, char in enumerate(command):
        if char.isspace():
            remainder = command[idx:].lstrip()
            if remainder.startswith("-"):
                return [command[:idx], *shlex.split(remainder)]
    return [command]


def _resolve_local_executable(executable: str) -> str:
    """Make a bare local provider executable survive a stripped child PATH."""
    if os.path.isabs(executable):
        return executable
    resolved = shutil.which(executable)
    if not resolved:
        raise ValueError(
            f"local provider executable {executable!r} is not discoverable on the daemon PATH"
        )
    return os.path.realpath(os.path.abspath(resolved))


def _agent_orch_bin_dir_default(
    *, provider_bin: str, tmux_bin: str, allow_ambient: bool = True,
) -> str:
    """Infer the target host's install directory without coupling it to tmux.

    `tmux` is often installed by Homebrew while the orchestration CLI is a
    user-local script (coordinator's production daemon is exactly this shape). Provider
    paths are the useful profile signal; explicit ``agent_orch_bin_dir`` remains
    authoritative for hosts whose CLI lives elsewhere. Ambient PATH lookup is
    retained only for local fallback resolution; remote profiles must never use
    the daemon host's PATH to infer a peer install directory.
    """
    del tmux_bin  # retained in the signature for callers carrying v1 profiles
    provider_executable = _shell_executable(provider_bin)
    provider_dir = os.path.dirname(provider_executable)
    if provider_dir:
        return provider_dir
    if allow_ambient:
        provider_path = shutil.which(provider_executable)
        if provider_path:
            return os.path.dirname(os.path.realpath(os.path.abspath(provider_path)))
        bin_path = os.environ.get("AGENT_ORCH_BIN") or shutil.which("agent-orch")
        if bin_path:
            return os.path.dirname(os.path.realpath(bin_path))
    return os.path.join(os.path.expanduser("~"), ".local/bin")


def local_machine_from_config(
    cfg: Any,
    *,
    cwd: str | None = None,
    claude_bin: str | None = None,
    codex_bin: str | None = None,
    gemini_bin: str | None = None,
    cursor_agent_bin: str | None = None,
    cursor_repl: str | None = None,
    cursor_version: str | None = None,
    projects_root: str | None = None,
    agent_orch_bin_dir: str | None = None,
) -> LocalMachine:
    """Build the local launch profile from the daemon's host config.

    CLI overrides remain higher priority, but the configured local profile is
    the source of truth when the daemon itself runs with a minimal PATH.
    """
    return replace(local_machine(
        cfg.name,
        cwd=cwd or cfg.cwd or None,
        claude_bin=claude_bin or cfg.claude_bin or None,
        codex_bin=codex_bin or cfg.codex_bin or None,
        gemini_bin=gemini_bin or getattr(cfg, "gemini_bin", None) or None,
        cursor_agent_bin=cursor_agent_bin or getattr(cfg, "cursor_agent_bin", None),
        cursor_repl=cursor_repl or getattr(cfg, "cursor_repl", None),
        cursor_version=cursor_version or getattr(cfg, "cursor_version", None),
        projects_root=projects_root or cfg.projects_root or None,
        agent_orch_bin_dir=(
            agent_orch_bin_dir or cfg.agent_orch_bin_dir or None
        ),
    ), claude_file_mentions=getattr(cfg, "claude_file_mentions", False))


# -- env construction (lifted verbatim from v1 session.py) --------------------

def mint_stream_token() -> str:
    return secrets.token_urlsafe(32)


def slugify_cwd(cwd: str) -> str:
    """v1 session.py:225 — mirror Claude Code's project-dir naming so the derived
    jsonl path agrees with where the CLI actually writes."""
    return cwd.replace("/", "-").replace("_", "-").replace(".", "-")


def jsonl_path_for(machine: LocalMachine, cwd: str, session_id: str) -> str:
    resolved_cwd = os.path.realpath(cwd) if machine.resolve_cwd_locally else cwd
    return f"{machine.projects_root}/{slugify_cwd(resolved_cwd)}/{session_id}.jsonl"


def stream_token_file_for(machine: LocalMachine, tmux_session: str) -> str:
    """Return a non-secret, deterministic path for a seat's private token file."""
    seat_key = hashlib.sha256(
        f"{machine.name}:{tmux_session}".encode("utf-8")
    ).hexdigest()[:24]
    return f"{machine.cwd}/.pentacle-stream-tokens/{seat_key}.token"


def stream_env_assignments(
    machine: LocalMachine,
    tmux_session: str,
    stream_token_file: str | None = None,
) -> str:
    """The caller-identity env every spawned pane carries.

    Only the private token-file path is put in the launch command. The token is
    read by the CLI from that file when a request is built.
    """
    stream_id = f"{machine.name}:{tmux_session}"
    assignments = (
        f"PENTACLE_STREAM_ID={shlex.quote(stream_id)} "
        f"AGENT_ORCH_STREAM_ID={shlex.quote(stream_id)}"
    )
    if stream_token_file:
        assignments = (
            f"{assignments} AGENT_ORCH_STREAM_TOKEN_FILE="
            f"{shlex.quote(stream_token_file)}"
        )
    return assignments


def agent_orch_path_export(
    machine: LocalMachine | None = None, *, provider_bin: str | None = None,
) -> str:
    """Make the target profile's agent-orch CLI authoritative in the pane.

    A spawned pane runs a non-login shell that never sources the profile which
    prepends the configured bin directory. Always putting that directory first
    also prevents an ambient local agent-orch installation from silently
    replacing the target host's resolved CLI. Returns a `PATH` envelope, or
    `""` if the directory cannot be resolved.
    """
    bin_dir = machine.agent_orch_bin_dir if machine else None
    if not bin_dir and provider_bin:
        bin_dir = _agent_orch_bin_dir_default(
            provider_bin=provider_bin, tmux_bin="tmux",
        )
    if not bin_dir and machine:
        machine_provider_bin = machine.claude_bin or machine.codex_bin or machine.gemini_bin
        if machine_provider_bin:
            bin_dir = _agent_orch_bin_dir_default(
                provider_bin=machine_provider_bin, tmux_bin="tmux",
            )
    if not bin_dir:
        bin_dir = os.environ.get("AGENT_ORCH_BIN_DIR")
    if not bin_dir:
        bin_path = os.environ.get("AGENT_ORCH_BIN") or shutil.which("agent-orch")
        if not bin_path:
            return ""
        bin_dir = os.path.dirname(os.path.realpath(bin_path))
    if not bin_dir:
        return ""
    return f"export PATH={shlex.quote(bin_dir)}:$PATH && "


def _codex_path_export(codex_bin: str) -> str:
    """Keep the user's PATH precedence while exposing Codex sibling tools."""
    bin_dir = os.path.dirname(codex_bin)
    if not bin_dir:
        return ""
    return f"export PATH=$PATH:{shlex.quote(bin_dir)} && "


# -- command construction (lifted from v1, resolved tuple in) -----------------

def _claude_command(
    machine: LocalMachine, tmux_session: str, session_id: str,
    stream_token_file: str,
    *, launch_model: str | None, launch_effort: str | None,
    operator_facing: bool = False,
    resume: bool = False,
    launch_cwd: str | None = None,
    no_connectors: bool = False,
    settings: str,
    account: bool,
) -> str:
    """The claude launch shell command (v1 session.py:1417). `launch_model`/
    `launch_effort` are the flags v1 passes ONLY when the client explicitly asked
    for them; a profile-default spawn passes none and the CLI uses its own default
    (which the profile is defined to match)."""
    claude_bin = _resolve_local_executable(_shell_executable(machine.claude_bin))
    model_flag = f"--model {shlex.quote(launch_model)} " if launch_model else ""
    effort_flag = f"--effort {shlex.quote(launch_effort)} " if launch_effort else ""
    metadata_flag = (
        f"--append-system-prompt {shlex.quote(VISIBLE_SESSION_METADATA_INSTRUCTION)} "
        if operator_facing else ""
    )
    identity_flag = "--resume" if resume else "--session-id"
    env_lock = f"{NO_CONNECTORS_ENV} " if no_connectors else ""
    disallowed_tools = CLAUDE_DISALLOWED_TOOLS
    if no_connectors:
        disallowed_tools = (
            f"{shlex.quote(NO_CONNECTORS_DISALLOWED_TOOLS)} "
            f"--strict-mcp-config --mcp-config {shlex.quote(NO_CONNECTORS_MCP_CONFIG)}"
        )
    sources = "--setting-sources user " if account else ""
    return (
        f"cd {shlex.quote(launch_cwd or machine.cwd)} && "
        f"{agent_orch_path_export(machine, provider_bin=claude_bin)}"
        f"{stream_env_assignments(machine, tmux_session, stream_token_file)} "
        f"{env_lock}exec {shlex.quote(claude_bin)} "
        f"{sources}--settings {shlex.quote(settings)} "
        f"--dangerously-skip-permissions "
        f"--permission-mode bypassPermissions "
        f"--disallowed-tools {disallowed_tools} "
        f"{model_flag}{effort_flag}{metadata_flag}{identity_flag} {shlex.quote(session_id)}"
    )


def _gemini_command(
    machine: LocalMachine, tmux_session: str, session_id: str,
    stream_token_file: str,
    *, launch_model: str | None, launch_effort: str | None,
    operator_facing: bool = False,
    resume: bool = False,
    resume_cwd: str | None = None,
) -> str:
    """Keep the provider TTY attached; discover its native recording separately."""
    gemini_bin = _resolve_local_executable(_shell_executable(machine.gemini_bin))
    model_flag = f"--model {shlex.quote(launch_model)} " if launch_model else ""
    identity_flag = f"--resume {shlex.quote(session_id)}" if resume else f"--session-id {shlex.quote(session_id)}"
    transcript_dir = os.path.join(machine.cwd, ".gemini/sessions")
    transcript_file = os.path.join(transcript_dir, f"{session_id}.jsonl")
    # Match the FULL native header identity, not only the filename's 8-char
    # prefix. Quote glob prefixes so spaces in HOME/project names are preserved.
    # A helper runs at most 240 polls and stops after provider exit.
    # Resume already has an exact, identity-checked native path; no watcher.
    header_pattern = shlex.quote(r'"sessionId"[[:space:]]*:[[:space:]]*"' + session_id + '"')
    watcher = ""
    if not resume:
        watcher = (
            "owner=$$; { ( i=0; while [ $i -lt 240 ] && kill -0 \"$owner\" 2>/dev/null; do "
            "match=; count=0; for f in \"$HOME\"/.gemini/tmp/*/chats/session-*-"
            f"{session_id[:8]}.jsonl; do "
            "[ -f \"$f\" ] || continue; "
            f"head -c 4096 \"$f\" | head -n 1 | grep -Eq {header_pattern} || continue; "
            "match=$f; count=$((count+1)); done; "
            "[ $count -gt 1 ] && exit 1; "
            f"[ $count -eq 1 ] && {{ ln -sfn \"$match\" {shlex.quote(transcript_file)}; exit; }}; "
            "i=$((i+1)); sleep 0.5; done ) >/dev/null 2>&1 & }; "
        )
    return (
        f"command -v {shlex.quote(gemini_bin)} >/dev/null 2>&1 && "
        f"mkdir -p {shlex.quote(transcript_dir)} && "
        f"cd {shlex.quote(resume_cwd or machine.cwd)} && "
        f"{agent_orch_path_export(machine, provider_bin=gemini_bin)}"
        f"{{ {watcher}"
        f"{stream_env_assignments(machine, tmux_session, stream_token_file)} "
        f"exec {shlex.quote(gemini_bin)} {model_flag}{identity_flag}; }}"
    )


# Exact session definitions reviewed with Codex hooks/list. A change needs a new
# review and pin. Never import trust from a home or approve unrelated hooks.
_CODEX_HOOKS = (
    ("^(Bash|apply_patch)$",
     '"$PENTACLE_HOOK_PYTHON" -I "$PENTACLE_HOOK_DIR/edit_gate.py" codex "$PENTACLE_HOOK_MEMORY" >/dev/null 2>&1 || :',
     "sha256:a66ced16bd043477e04d4a45ea216889a94f1fbdd6598512d065d19ba5701461"),
    ("^Bash$",
     'guard="$PENTACLE_HOOK_DIR/search_root_guard.py"; test -f "$guard" && test -r "$guard" && exec "$PENTACLE_HOOK_PYTHON" -I "$guard"',
     "sha256:dc8d4238df81324f085cdcef1254a5b0b852d3e6b0a7aa2cc39e5a981527d9aa"),
)


def _codex_hook_args():
    hooks, state = [], []
    for index, (matcher, command, digest) in enumerate(_CODEX_HOOKS):
        hooks.append('{matcher=' + json.dumps(matcher) + ',hooks=[{type="command",command='
                     + json.dumps(command) + ',timeout=5}]}')
        key = f"/<session-flags>/config.toml:pre_tool_use:{index}:0"
        state.append(json.dumps(key) + '={trusted_hash=' + json.dumps(digest) + '}')
    return ["-c", "hooks.PreToolUse=[" + ",".join(hooks) + "]",
            "-c", "hooks.state={" + ",".join(state) + "}"]


def _codex_command(
    machine: LocalMachine, tmux_session: str, stream_token_file: str,
    *, launch_model: str | None, launch_effort: str | None,
    operator_facing: bool = False,
    initial_prompt_file: str | None = None,
    launch_cwd: str | None = None,
    resume_session_id: str | None = None,
    peer_helper=None, memory_root=None,
) -> str:
    """The codex launch shell command (v1 codex_provider.py:_codex_launch_prefix).

    Required flags, resolved model/effort (explicit-only, as for claude), the
    apps-off guard (`features.apps=false`, opt back in with
    PENTACLE_CODEX_ENABLE_APPS=1), and the operator-question developer_instructions
    mandate merged last-wins.

    ``launch_cwd`` is the spawn-requested working directory; absent it the
    machine's ``codex_cwd`` default is used. Without this the command always
    cd'd to ``codex_cwd`` and silently ignored a spawn ``--cwd``."""
    effective_cwd = launch_cwd or machine.codex_cwd
    parts = _command_parts(machine.codex_bin)
    executable = _resolve_local_executable(parts[0] if parts else "codex")
    args = parts[1:]
    # Codex splits -c keys on dots even inside quotes. SpawnCtl already
    # persists trust for the exact directory before creating the pane.
    if "." not in effective_cwd:
        args.extend(["-c", f'projects."{effective_cwd}".trust_level="trusted"'])
    for required in CODEX_REQUIRED_FLAGS:
        if required not in args:
            args.append(required)
    if launch_model:
        args.extend(["-m", launch_model])
    if launch_effort:
        args.extend(["-c", f"model_reasoning_effort={launch_effort}"])
    if os.environ.get("PENTACLE_CODEX_ENABLE_APPS") not in ("1", "true", "True"):
        if "features.apps=false" not in args:
            args.extend(["-c", "features.apps=false"])
    for config_override in CODEX_STARTUP_CONFIG:
        if config_override not in args:
            args.extend(["-c", config_override])
    for feature in CODEX_DISABLED_FEATURES:
        args.extend(["--disable", feature])
    # developer_instructions is last-wins in codex: strip any preexisting one,
    # merge its text ahead of the mandate, append the merged value last (v1 QA
    # 2026-07-06 — a bare guard would let a custom value suppress the mandate).
    existing = ""
    stripped: list[str] = []
    skip_next = False
    for idx, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg == "-c" and idx + 1 < len(args) and args[idx + 1].startswith("developer_instructions="):
            existing = args[idx + 1][len("developer_instructions="):]
            skip_next = True
            continue
        stripped.append(arg)
    args = stripped
    required_instructions = [CODEX_OPERATOR_QUESTION_INSTRUCTION]
    if operator_facing:
        required_instructions.append(VISIBLE_SESSION_METADATA_INSTRUCTION)
    merged_parts = [existing] if existing else []
    merged_parts.extend(
        instruction for instruction in required_instructions
        if instruction not in existing
    )
    merged = "\n\n".join(merged_parts)
    args.extend(_codex_hook_args())
    args.extend(["-c", f"developer_instructions={merged}"])
    if resume_session_id is not None:
        args.extend(["resume", resume_session_id])
    argv = " ".join(shlex.quote(part) for part in [executable, *args])
    python, tools, _ = _hook_paths(peer_helper)
    env_prefix = (f"{stream_env_assignments(machine, tmux_session, stream_token_file)} "
                  f"PENTACLE_HOOK_PYTHON={shlex.quote(python)} PENTACLE_HOOK_DIR={shlex.quote(str(tools))} "
                  f"PENTACLE_HOOK_MEMORY={shlex.quote(str(memory_root or ''))} ")
    if initial_prompt_file:
        # Keep the prompt out of tmux's command line. The sentinel preserves
        # trailing newlines through command substitution, then Codex receives
        # the staged bytes as its one positional initial-prompt argument after
        # an option terminator so a leading `-` stays data.
        launcher = "\n".join((
            "prompt_file=$1",
            "shift",
            "prompt=$(cat \"$prompt_file\"; printf '\\001')",
            "prompt=${prompt%?}",
            "unset CODEX_SESSION_ID CODEX_THREAD_ID CODEX_CI PENTACLE_SPAWN_NONCE",
            "exec \"$@\" -- \"$prompt\"",
        ))
        return (
            f"cd {shlex.quote(effective_cwd)} && "
            f"{agent_orch_path_export(machine, provider_bin=executable)}"
            f"{_codex_path_export(executable)}"
            f"{env_prefix}exec /bin/sh -c {shlex.quote(launcher)} "
            f"{shlex.quote(NATIVE_INITIAL_PROMPT_LAUNCHER)} "
            f"{shlex.quote(initial_prompt_file)} {argv}"
        )
    return (
        f"cd {shlex.quote(effective_cwd)} && "
        f"{agent_orch_path_export(machine, provider_bin=executable)}"
        f"{_codex_path_export(executable)}"
        f"{env_prefix}exec {argv}"
    )


@dataclass(frozen=True)
class LaunchPlan:
    """A fully-resolved launch: the shell command for `tmux new-session`, plus the
    identity v2 persists so the transcript-evidence probe (#16) and B10 adoption
    can find the pane's session log."""

    command: str
    session_id: str
    jsonl_path: str
    stream_token: str
    stream_token_file: str
    cursor_binding: dict | None = None


def cursor_python_executable() -> str:
    """Launch the actual interpreter, including macOS framework re-exec."""
    framework = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
    if sys.platform == "darwin" and framework.is_file():
        return str(framework.resolve())
    return os.path.realpath(sys.executable)


def build_launch(
    machine: LocalMachine,
    *,
    provider: str,
    tmux_session: str,
    launch_model: str | None,
    launch_effort: str | None,
    operator_facing: bool = False,
    initial_prompt_file: str | None = None,
    resume_session_id: str | None = None,
    resume_jsonl_path: str | None = None,
    resume_cwd: str | None = None,
    cwd: str | None = None,
    account_binding: Any = None,
    cursor_resume: dict | None = None,
    peer_helper: Any = None,
    no_connectors: bool = False,
    memory_root: Path | None = None,
    handoff: bool = False,
    _account: bool = False,
) -> LaunchPlan:
    """Turn a RESOLVED (provider, model, effort) tuple into the exact launch v1
    emits. `launch_model`/`launch_effort` are None for a profile-default spawn
    (no flag passed, CLI default used) and the canonical value for an explicit
    request — matching v1's `launch_model = model if requested_model is not None`.
    """
    if no_connectors and provider != "claude":
        raise ValueError("no_connectors_unsupported_provider")
    if account_binding is not None and provider == "cursor":
        raise ValueError("cursor_named_accounts_unsupported")
    if account_binding is not None and provider == "gemini":
        raise ValueError("gemini_named_accounts_unsupported")
    if account_binding is not None:
        from provider_accounts import ENV_ALLOWLIST, transcript_allowed
        if (account_binding.provider != provider or account_binding.host != machine.name
                or not os.path.isabs(account_binding.home) or not os.path.isabs(account_binding.executable)):
            raise ValueError("account_launch_binding_mismatch")
        if resume_session_id is not None and (not resume_jsonl_path or not transcript_allowed(
                resume_jsonl_path, provider, {"provider": provider, "transcript_root": account_binding.transcript_root})):
            raise ValueError("account_resume_cross_home_forbidden")
        selected_machine = replace(machine, projects_root=account_binding.transcript_root,
            **{f"{provider}_bin": (account_binding.executable if provider == "claude" else
                shlex.join([account_binding.executable, "-c", 'cli_auth_credentials_store="file"',
                            "-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"']))})
        plan = build_launch(selected_machine, provider=provider, tmux_session=tmux_session,
            launch_model=launch_model, launch_effort=launch_effort, operator_facing=operator_facing,
            initial_prompt_file=initial_prompt_file, resume_session_id=resume_session_id,
            resume_jsonl_path=resume_jsonl_path, resume_cwd=resume_cwd, cwd=cwd,
            no_connectors=no_connectors, peer_helper=peer_helper, memory_root=memory_root,
            handoff=handoff, _account=True)
        # The target shell expands only allowlisted names, then execs a clean
        # non-login shell. API/WIF/cloud/token/endpoint overrides cannot leak in.
        passthrough = " ".join(f'{key}="${{{key}-}}"' for key in sorted(ENV_ALLOWLIST - {"PENTACLE_AUTH_CLAUDE_BIN"}))
        home_key = "CODEX_HOME" if provider == "codex" else "CLAUDE_CONFIG_DIR"
        wrapper = (" PENTACLE_AUTH_CLAUDE_BIN=" + shlex.quote(account_binding.observer_executable)
                   if provider == "claude" and getattr(account_binding, "observer_executable", "") else "")
        # Shared memory is the only store: a Claude seat keeps no notes of its own.
        wrapper += " CLAUDE_CODE_DISABLE_AUTO_MEMORY=1" if provider == "claude" else ""
        # Text from outside must not attach a local file with a pasted "@path".
        if provider == "claude" and not machine.claude_file_mentions:
            wrapper += " CLAUDE_CODE_DISABLE_FILE_MENTIONS=1"
        clean = f"env -i {passthrough} {home_key}={shlex.quote(account_binding.home)}{wrapper} /bin/sh -c {shlex.quote(plan.command)}"
        if getattr(account_binding, "platform", None) == "wsl":
            clean = _wsl_interop_export() + clean
        return replace(plan, command=clean)
    stream_token = mint_stream_token()
    stream_token_file = stream_token_file_for(machine, tmux_session)
    if provider == "claude":
        session_id = resume_session_id or str(uuid.uuid4())
        if cwd and not resume_cwd and not machine.resolve_cwd_locally:
            cwd = None
        elif cwd and not resume_cwd and not Path(cwd).resolve().is_relative_to(Path(machine.cwd).resolve()):
            logging.getLogger(__name__).warning("Ignoring Claude cwd %s: folder trust is not established", cwd)
            cwd = None
        effective_cwd = resume_cwd or cwd or machine.cwd
        route = ("handoff" if handoff else "resume" if resume_session_id else
                 "no-connectors" if no_connectors else "peer" if peer_helper else
                 "account" if _account else "bare")
        settings = _claude_seat_settings(account=_account, peer_helper=peer_helper,
            no_connectors=no_connectors, route=route, memory_root=memory_root)
        command = _claude_command(
            machine, tmux_session, session_id, stream_token_file,
            launch_model=launch_model, launch_effort=launch_effort,
            operator_facing=operator_facing,
            resume=resume_session_id is not None,
            launch_cwd=effective_cwd,
            no_connectors=no_connectors, settings=settings, account=_account,
        )
        jsonl_path = (
            resume_jsonl_path
            if resume_session_id is not None and resume_jsonl_path
            else jsonl_path_for(machine, effective_cwd, session_id)
        )
        return LaunchPlan(
            command=command,
            session_id=session_id,
            jsonl_path=jsonl_path,
            stream_token=stream_token,
            stream_token_file=stream_token_file,
        )
    if provider == "codex":
        command = _codex_command(
            machine, tmux_session, stream_token_file,
            launch_model=launch_model, launch_effort=launch_effort,
            operator_facing=operator_facing, peer_helper=peer_helper, memory_root=memory_root,
            initial_prompt_file=initial_prompt_file,
            launch_cwd=resume_cwd or cwd,
            resume_session_id=resume_session_id,
        )
        return LaunchPlan(
            command=command,
            session_id="",
            jsonl_path="",
            stream_token=stream_token,
            stream_token_file=stream_token_file,
        )
    if provider == "cursor":
        from cursor_admission import prepare_cursor
        # A resume reuses the stored chat and folder; spawnctl has checked both.
        resumed = cursor_resume or {}
        native = prepare_cursor(machine, cwd=resumed.get("cwd") or cwd, chat_id=resumed.get("chat_id"))
        plan_name = native.pop("plan")
        session_id = str(uuid.uuid4())
        transcript_root = os.path.join(native["cwd"], ".cursor", "sessions")
        jsonl_path = os.path.join(transcript_root, session_id + ".jsonl")
        binding = {**native, "session_id": session_id, "transcript_root": transcript_root,
                   "jsonl_path": jsonl_path, "provider": "cursor", "model": launch_model or "auto",
                   "python": cursor_python_executable(), "repl": os.path.realpath(machine.cursor_repl)}
        argv = [binding["python"], binding["repl"], "--agent", native["agent"],
                "--session-id", session_id, "--chat-id", native["chat_id"],
                "--transcript", jsonl_path, "--cwd", native["cwd"], "--model", binding["model"],
                "--cli-version", native["cli_version"], "--plan", plan_name]
        command = (f"cd {shlex.quote(native['cwd'])} && "
                   + agent_orch_path_export(machine, provider_bin=native["agent"])
                   + stream_env_assignments(machine, tmux_session, stream_token_file)
                   + " exec " + shlex.join(argv))
        return LaunchPlan(command, session_id, jsonl_path, stream_token, stream_token_file, binding)
    if provider == "gemini":
        if launch_effort not in (None, "default"):
            raise ValueError("gemini_effort_unsupported: use default")
        session_id = resume_session_id or str(uuid.uuid4())
        try:
            if str(uuid.UUID(session_id)) != session_id:
                raise ValueError()
        except (ValueError, AttributeError):
            raise ValueError("gemini_session_id_invalid") from None
        if resume_session_id is not None:
            from provider_accounts import transcript_allowed
            if not resume_jsonl_path or not transcript_allowed(resume_jsonl_path, "gemini"):
                raise ValueError("gemini_resume_recording_required")
            try:
                with open(resume_jsonl_path, encoding="utf-8") as recording:
                    native = json.loads(recording.readline(4096))
                if not isinstance(native, dict) or native.get("sessionId") != session_id:
                    raise ValueError()
            except (OSError, ValueError):
                raise ValueError("gemini_resume_identity_mismatch") from None
        command = _gemini_command(
            machine, tmux_session, session_id, stream_token_file,
            launch_model=launch_model, launch_effort=launch_effort,
            operator_facing=operator_facing,
            resume=resume_session_id is not None,
            resume_cwd=resume_cwd or cwd,
        )
        jsonl_path = (
            resume_jsonl_path
            if resume_session_id is not None and resume_jsonl_path
            else os.path.join(machine.cwd, ".gemini/sessions", f"{session_id}.jsonl")
        )
        return LaunchPlan(
            command=command,
            session_id=session_id,
            jsonl_path=jsonl_path,
            stream_token=stream_token,
            stream_token_file=stream_token_file,
        )
    raise ValueError(f"provider_unknown: {provider}")
