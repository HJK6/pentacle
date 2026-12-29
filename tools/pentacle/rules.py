"""Install the selected release's Markdown rules into one private memory root."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from . import discovery as d
from .install import atomic_json, commit, safe_sha
from .stores import Refused

SHARED = ("agents/assistant_baseline.md", "agents/assistant_authority_baseline.md",
          "agents/planner_baseline.md", "agents/assistant_conversation_baseline.md")
PRIVATE = ("agents/private/desk.md", "agents/private/advisor.md", "agents/private/planner.md")
FRONT, ADVISOR = ("PENTACLE_ASSISTANT_GUIDELINES_" + role + "_FILES" for role in ("FRONT_DESK", "ADVISOR"))
MEMORY = "AGENT_ORCH_MEMORY_REPO"


def memory_root(env):
    home = Path(env.get("HOME") or Path.home())
    config = home / ".agent-orch/config.json"
    value = env.get(MEMORY)
    if not value and config.exists():
        value = json.loads(config.read_text(encoding="utf-8")).get("memory_repo_path")
    path = Path(value or home / ".config/pentacle/memory").expanduser()
    if not path.is_absolute() or path.is_symlink():
        raise Refused("Use an absolute memory directory without a symlink.")
    return path.resolve()


def delivery_environment(memory, env):
    result = {MEMORY: str(memory)}
    for key, shared, private in zip((FRONT, ADVISOR), SHARED, PRIVATE):
        paths = [shared]
        if file_bytes(memory / private) is not None:
            paths.append(private)
        for name in filter(None, env.get(key, "").split(os.pathsep)):
            if name in (shared, private):
                continue
            path = memory / name
            if (Path(name).is_absolute() or path.resolve() != path or not path.is_relative_to(memory)
                    or file_bytes(path) is None):
                raise Refused(f"Review the custom {key} paths before upgrading.")
            paths.append(name)
        result[key] = os.pathsep.join(paths)
    return result


def file_bytes(path):
    if path.parent.resolve() != path.parent or path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise Refused("Expected regular, unlinked rule files.")
    return path.read_bytes() if path.exists() else None


def read_files(memory):
    files = {}
    for name in (*SHARED, *PRIVATE):
        path = memory / name
        files[name] = file_bytes(path)
    return files


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def body(data):
    # The extracted prepare helper may run outside the installed environment.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services/agent-orch"))
    try:
        from agent_orch.role_baseline import _strip_front_matter
    finally:
        sys.path.pop(0)
    return _strip_front_matter((data or b"").decode().replace("\r\n", "\n").replace("\r", "\n"))


def source(root, revision, name):
    if not safe_sha(revision):
        raise Refused("A full Git revision is required for the rules.")
    result = subprocess.run(["git", "-C", root, "show", revision + ":process/" + name],
                            capture_output=True, timeout=15)
    if result.returncode:
        return None
    return result.stdout


def render(root, revision, files):
    rules = {name: source(root, revision, name) for name in SHARED}
    for name, data in rules.items():
        if not data or not data.endswith(b"\n") or not body(data).strip():
            raise Refused("Missing or incomplete release rule: " + name)
    rules[SHARED[2]] += body(files[PRIVATE[2]]).encode()
    return rules


def conflict(name, current, wanted):
    # A local change may contain private instructions. Do not put the diff in a log.
    diff = difflib.unified_diff(current.decode().splitlines(True), wanted.decode().splitlines(True),
                                fromfile="local/" + name, tofile="release/" + name)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="pentacle-rules-", suffix=".diff", delete=False) as f:
        f.writelines(diff)
    if sys.stderr.isatty():
        print(Path(f.name).read_text(encoding="utf-8"), file=sys.stderr)
    private = PRIVATE[SHARED.index(name)] if name != SHARED[3] else PRIVATE[0]
    raise Refused(f"Edited shared file {name}. Review the private diff at {f.name}. "
                  f"Keep your file and stop, or move local instructions to {private}, set the edited file aside and repeat.")


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if data is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def replace_set(memory, before, outputs):
    if read_files(memory) != before:
        raise Refused("Rules changed during preparation. Check them and retry.")
    changed = []
    try:
        for name, value in outputs.items():
            if value != before[name]:
                write(memory / name, value)
                changed.append(name)
    except OSError:
        for name in reversed(changed):
            write(memory / name, before[name])
        raise


def install(root, *, plan_dir=None, previous=None, stage=None, preview=False, revision=None, memory=None):
    memory = memory or memory_root(os.environ)
    revision = revision or commit(root)
    if (memory / "scripts/memory_client.py").exists() and not stage and not preview:
        raise Refused("Use --stage-rules with the memory publisher. No live memory files were changed.")
    files = read_files(memory)
    outputs = render(root, revision, files)
    record = root / ".pentacle-deploy/rules.json"
    old = json.loads(file_bytes(record) or b"{}")
    if old and (not safe_sha(old.get("commit")) or set(old.get("hashes", {})) != set(SHARED)):
        raise Refused("The installed rules record needs review.")
    state = {"commit": revision, "hashes": {k: digest(v) for k, v in outputs.items()}}
    if stage:
        stage = Path(stage).expanduser().resolve()
        if stage.is_relative_to(memory) or stage.is_relative_to(root):
            raise Refused("Choose a new staging directory outside the install and memory.")
        stage.mkdir(mode=0o700)
        for name, value in outputs.items():
            write(stage / name, value)
        atomic_json(stage / "rules.json", dict(state, expected={k: digest(files[k]) for k in SHARED}))
        print("Shared rules staged for publisher review. Live memory was not changed.")
        return
    for name, value in outputs.items():
        current = files[name]
        if current is None or current == value or digest(current) == old.get("hashes", {}).get(name):
            continue
        if not old and previous and current == source(root, previous, name):
            continue
        conflict(name, current, value)
    if preview:
        return
    if plan_dir:
        backup = plan_dir / "rules-before.json"
        if backup.exists():
            saved = json.loads(backup.read_bytes())
            if saved["memory"] != str(memory) or saved["after"] != state:
                raise Refused("The saved rule upgrade differs. Check the plan before trying again.")
        else:
            atomic_json(backup, {"memory": str(memory), "state": old, "after": state,
                                 "before": {k: None if files[k] is None else files[k].decode() for k in SHARED}})
    else:
        # Only setup creates missing templates. Existing private files are never written.
        templates = {name: source(root, revision, name) for name in PRIVATE if files[name] is None}
        if any(value is None or body(value).strip() for value in templates.values()):
            raise Refused("Expected empty private templates in the selected release.")
        for name, template in templates.items():
            path = memory / name
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                f.write(template)
            files[name] = template
    replace_set(memory, files, outputs)
    atomic_json(record, state)
    print("Assistant, advisor and planner rules installed.")


def restore(root, directory):
    path = directory / "rules-before.json"
    if not path.exists():
        return  # A rollback before the install step.
    saved = json.loads(path.read_bytes())
    memory = memory_root(os.environ)
    if str(memory) != saved["memory"] or (memory / "scripts/memory_client.py").exists():
        raise Refused("Restore rules in the original memory through the original installation method.")
    files = read_files(memory)
    prior = saved["state"]
    outputs = {k: saved["before"][k].encode() if saved["before"][k] is not None else None for k in SHARED}
    if prior:
        outputs[SHARED[2]] = render(root, prior["commit"], files)[SHARED[2]]
        prior["hashes"][SHARED[2]] = digest(outputs[SHARED[2]])
    for name, value in outputs.items():
        if files[name] != value and digest(files[name]) != saved["after"]["hashes"][name]:
            conflict(name, files[name] or b"", value or b"")
    replace_set(memory, files, outputs)
    record = root / ".pentacle-deploy/rules.json"
    if prior:
        atomic_json(record, prior)
    else:
        record.unlink(missing_ok=True)
    print("Previous shared rules restored. Private files were left in place.")


def delivery_proof(operator):
    binding = operator.rpc({"type": "assistant.binding"})
    if binding.get("type") != "assistant.binding.ok":
        raise Refused("Cannot verify delivery. Cannot read the current assistant binding.")
    stream = binding.get("stream_id")
    if binding.get("source") == "unconfigured" and stream == binding.get("generation") == "":
        return None  # Only an explicit unbound response can skip automatic delivery.
    if not stream or not binding.get("generation"):
        raise Refused("Cannot verify delivery. The current assistant binding is incomplete.")
    view = operator.rpc({"type": "inspect_stream", "stream_id": stream, "event_tail": 0})
    if view.get("type") != "inspect_stream.ok":
        raise Refused("Cannot inspect the bound assistant.")
    if view.get("stream_id") != stream or (view.get("session") or {}).get("session_generation") != binding["generation"]:
        return {}
    return view.get("assistant_guidelines") or {}


def inspect_delivery(root, url):
    # Use bootstrap's operator connection for both reads, including after rebind.
    services = root / "services"
    sys.path[:0] = [str(services / "chat-stream-v2"), str(services)]
    try:
        from tools.live_window import authenticated_operator_connection
    finally:
        del sys.path[:2]
    credential = Path(os.environ.get("OPERATOR_CREDENTIAL") or "~/pentacle-private/operator.token").expanduser()
    try:
        with authenticated_operator_connection(url, credential, 15, snapshot=False) as operator:
            return delivery_proof(operator)
    except Refused:
        raise
    except Exception:
        # Never interpolate transport data or credentials.
        raise Refused("Cannot verify delivery. Check the operator credential file and daemon address.") from None


def verify(root, url):
    memory = memory_root(os.environ)
    files = read_files(memory)
    revision = commit(root)
    expected = render(root, revision, files)
    if any(files[k] != value for k, value in expected.items()):
        raise Refused("Shared rules differ from this release. Check the installed rules before delivery.")
    proc = d.listener(url)
    if proc is None:
        raise Refused("Cannot verify guideline delivery without the local daemon.")
    enabled = proc.env.get("PENTACLE_ASSISTANT_GUIDELINES_ENABLED")
    automatic = enabled is None
    if automatic:
        enabled = proc.env.get("PENTACLE_ASSISTANT_COMPOSITE_ENABLED", "").strip()
    if enabled.lower() not in ("1", "yes", "true", "on"):
        print("Assistant guidelines disabled. Rules installed but not delivered.")
        return
    proof = inspect_delivery(root, url)
    if automatic and proof is None:
        print("Assistant delivery disabled without a bound desk. Rules installed.")
        return
    paths = delivery_environment(memory, proc.env)
    if memory_root(proc.env) != memory or any(proc.env.get(k, base) != paths[k]
                                              for k, base in zip((FRONT, ADVISOR), SHARED)):
        raise Refused("The running daemon needs the installed memory and shared-then-private paths.")
    identity = digest("".join(body(file_bytes(memory / name))
                              for name in paths[FRONT].split(os.pathsep)).encode())
    if not (proof and proof.get("seat") == "front_desk" and proof.get("delivery_status") == "delivered"
            and proof.get("matches_current") is True and proof.get("identity") == identity):
        raise Refused("Assistant delivery pending or stale. Check the bound assistant again after the next eligible reading.")
    print("Assistant loaded the current rules. Delivered identity " + identity[:12] + ".")
