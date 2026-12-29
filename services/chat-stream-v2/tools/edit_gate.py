"""PreToolUse. Only an explicit Claude enforce answer can return blocking exit 2."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlsplit
import uuid


def run(args, deadline, data=""):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return subprocess.run(args, input=data, text=True, capture_output=True, timeout=remaining)


def git(directory, deadline, *args):
    result = run(["git", "-C", str(directory), *args], deadline)
    if result.returncode:
        raise ValueError("git unavailable")
    return result.stdout.strip()


def address(value):
    """Return a login-free network identity or a local path. Never forward raw Git URLs."""
    if "://" in value:
        parsed = urlsplit(value)
        if parsed.scheme == "file" and parsed.hostname in (None, "localhost"):
            return Path(unquote(parsed.path))
        host, path = parsed.hostname, parsed.path
    elif match := re.fullmatch(r"(?:[^/@]+@)?([^/:]+):(.+)", value):
        host, path = match.groups()
    else:
        return Path(value).expanduser()
    if not host or not path:
        raise ValueError("invalid remote")
    return host.lower() + "/" + path.strip("/").removesuffix(".git")


def origins(tree, memory, deadline, seen=()):
    if tree in seen or len(seen) > 3 or not tree.is_dir():
        raise ValueError("unresolved local remote")
    if tree == memory:
        return []
    if seen and git(tree, deadline, "rev-parse", "--show-prefix"):
        raise ValueError("local remote is not a repository root")
    names = git(tree, deadline, "remote").splitlines()
    result = []
    for name in (["origin"] if "origin" in names else names):
        target = address(git(tree, deadline, "remote", "get-url", "--", name))
        if isinstance(target, Path):
            result.extend(origins((tree / target).resolve(), memory, deadline, (*seen, tree)))
        else:
            result.append(target)
    return result


def shell_targets(command, cwd):
    """Literal destinations only. Never run shell input or expand expressions."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n")
    lexer.whitespace, lexer.whitespace_split = " \t\r", True
    words = []
    heredoc = False
    for token in lexer:
        if token.startswith("<<"):
            heredoc = True
            next(lexer, None)
            continue  # Finish the redirects on this line, then skip the body.
        if token in {">", ">>", "&>", "&>>", ">|"}:
            yield cwd / next(lexer, "")
        elif token == ">&":
            next(lexer, None)
        elif token.strip(";&|\n"):
            words.append(token)
        else:
            yield from operands(words, cwd)
            if heredoc and "\n" in token:
                return
            if len(words) == 2 and words[0] == "cd":
                cwd = cwd / words[1]
            words = []
    yield from operands(words, cwd)


def operands(words, cwd):
    if not words:
        return
    tool, args = Path(words[0]).name, words[1:]
    paths = [arg for arg in args if arg and not arg.startswith("-")]
    if tool in ("cp", "install"):
        paths = paths[-1:]
    elif tool == "sed" and any(arg.startswith("-i") for arg in args):
        paths = paths[-1:]
    elif tool not in ("tee", "touch", "mv", "rm", "truncate"):
        return
    for path in paths:
        yield cwd / path


def targets(event):
    tool, inputs = event["tool_name"], event["tool_input"]
    cwd = Path(event["cwd"])
    if not cwd.is_absolute():
        raise ValueError("missing cwd")
    if tool == "apply_patch":
        for line in inputs["command"].splitlines():
            match = re.fullmatch(r"\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)", line)
            if match:
                yield cwd / match[1]
    elif tool == "Bash":
        for path in shell_targets(inputs["command"], cwd):
            if path != cwd and not any(c in str(path) for c in "$`*?~"):
                yield path
    else:
        field = {"Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path"}[tool]
        for entry in inputs if isinstance(inputs, list) else [inputs]:
            if not isinstance(entry[field], str) or not entry[field]:
                raise ValueError("missing path")
            yield cwd / entry[field]


def repositories(event, memory, deadline):
    trees = {}
    for target in targets(event):
        path = target.resolve()
        if path.is_relative_to(memory):
            continue
        parent = next(p for p in path.parents if p.is_dir())
        probe = run(["git", "-C", str(parent), "rev-parse", "--show-toplevel"], deadline)
        if not probe.returncode:
            tree = Path(probe.stdout.strip()).resolve()
            if tree not in trees:
                trees[tree] = origins(tree, memory, deadline)
    return trees


def review_line(tree):
    folder = str(Path(tempfile.gettempdir()) / f"review-{uuid.uuid4().hex}")
    return (shlex.join(["git", "clone", "--no-hardlinks", str(tree), folder]) + " && " +
            shlex.join(["git", "-C", folder, "remote", "remove", "origin"]))


def main(route, root):
    deadline = time.monotonic() + 4
    event = json.load(sys.stdin)
    if event.get("hook_event_name") != "PreToolUse":
        return
    if route == "codex" and next(targets(event), None) is None:
        return
    cli = ["agent-orch", "work", "edit-check"]
    if not root:
        # Peer paths belong to the seat's own CLI configuration.
        lookup = run([*cli, "--memory-root"], deadline)
        root = lookup.stdout.strip() if not lookup.returncode else ""
    memory = Path(root).resolve() if root and Path(root).is_absolute() else None
    trees = {}
    cause = None
    if memory is None or not memory.is_dir():
        cause = "memory_unknown"
    else:
        try:
            trees = repositories(event, memory, deadline)
        except (OSError, ValueError, RuntimeError):
            cause = "repository_unknown"
        if not trees and not cause:
            return
    payload = {"route": route, "trees": list(trees.values()), "cause": cause}
    result = run(cli, deadline, json.dumps(payload))
    if route == "codex" or result.returncode or cause:
        return
    answer = json.loads(result.stdout)
    if (answer.get("type") == "work.edit.check.ok" and answer.get("decision") == "refuse"
            and answer.get("mode") == "enforce" and answer.get("message")):
        print(answer["message"], file=sys.stderr)
        if answer.get("review"):
            for tree in trees:
                print(review_line(tree), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        pass  # Malformed events and transport failures never block an edit.
