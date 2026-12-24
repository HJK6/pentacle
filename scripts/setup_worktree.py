#!/usr/bin/env python3
"""Prepare a fresh developer checkout. Never change an existing install."""
from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
WEB_INPUTS = ("package.json", "package-lock.json", "pentacle-chat-core/package.json",
              "scripts/prepare-native.js")
REQ = "services/chat-stream-v2/requirements.txt"


def run(*args, cwd=ROOT):
    subprocess.run(args, cwd=cwd, check=True)


def require_empty(root):
    for path in (root / "node_modules", root / ".venv"):
        if os.path.lexists(path):
            raise FileExistsError(f"Existing install at {path}. Use a fresh checkout.")


def digest(root):
    """Bind content, executable bits and link text without following links."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Expected a dependency directory at {root}")
    result = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            value = os.readlink(path)
            target = Path(os.path.normpath(path.parent / value))
            local_core = rel in ("chat-core", "pentacle-chat-core") and value == "../pentacle-chat-core"
            if os.path.isabs(value) or not (target.is_relative_to(root) or local_core):
                raise ValueError(f"External dependency link at {rel}")
        elif stat.S_ISREG(mode):
            with path.open("rb") as f:
                value = hashlib.file_digest(f, "sha256").hexdigest()
        elif stat.S_ISDIR(mode):
            value = None
        else:
            raise ValueError(f"Unexpected file at {rel}")
        result.update(json.dumps([rel, mode, value]).encode())
    return result.hexdigest()


def reserve(target, cleanup):
    """Undo only directories this invocation created, even after a failed copy."""
    target.mkdir()
    created = target.lstat()

    @cleanup.callback
    def discard():
        if os.path.lexists(target) and os.path.samestat(created, target.lstat()):
            shutil.rmtree(target)


def clone(seed, target, expected, cleanup):
    if digest(seed) != expected:
        raise ValueError(f"Dependency cache changed at {seed}")
    flags = ["-cRpP"] if sys.platform == "darwin" else ["-a", "--reflink=always"]
    reserve(target, cleanup)
    run("cp", *flags, str(seed) + "/.", target)
    if digest(target) != expected:
        raise ValueError("Dependency copy differs from the seed")


def cache_key(root):
    versions = [subprocess.check_output(command, cwd=root, text=True).strip() for command in (
        ["node", "-p", "JSON.stringify([process.platform,process.arch,process.versions])"],
        ["npm", "--version"])]
    inputs = []
    for name in WEB_INPUTS:
        path = root / name
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError(f"Expected a checkout-local input at {name}")
        inputs.append(hashlib.sha256(path.read_bytes()).hexdigest())
    return hashlib.sha256(json.dumps(["web-v1", versions, inputs]).encode()).hexdigest()


def prepare_web(root, cache, cleanup):
    key = cache_key(root)
    entry = cache / key
    if not os.path.lexists(entry):
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            build = Path(tmp) / "build"
            for name in WEB_INPUTS:
                (build / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / name, build / name)
            if cache_key(build) != key:
                raise ValueError("Inputs changed during preparation")
            # Use prebuilt packages for Web and skip native builds tied to the seed path.
            run("npm", "ci", "--ignore-scripts", "--include=dev", "--include=optional",
                "--no-audit", "--no-fund", cwd=build)
            run("node", "scripts/prepare-native.js", cwd=build)
            run("node", "-e", "require('ws');require('esbuild').transformSync('let x=1')", cwd=build)
            (build / "digest").write_text(digest(build / "node_modules"))
            build.rename(entry)
    if entry.is_symlink() or (entry / "digest").is_symlink() or cache_key(root) != key:
        raise ValueError("Invalid dependency cache or changed checkout")
    clone(entry / "node_modules", root / "node_modules", (entry / "digest").read_text(), cleanup)


def main():
    require_empty(ROOT)
    if sys.version_info < (3, 11):
        raise SystemExit("Use Python 3.11 or newer.")
    if not shutil.which("uv"):
        raise SystemExit("This optional setup requires uv. For standard installs see README.md.")
    cache = Path.home() / ".cache" / "pentacle-worktrees"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    if cache.is_symlink() or cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o077:
        raise PermissionError(f"Expected a private cache at {cache}")
    fd = os.open(cache / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock, ExitStack() as cleanup:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_empty(ROOT)
        prepare_web(ROOT, cache, cleanup)
        # Virtual environments contain absolute paths. Let uv clone cached
        # wheels and create this checkout's own launchers and editable link.
        env = ROOT / ".venv"
        reserve(env, cleanup)
        run(sys.executable, "-m", "venv", env)
        python = env / "bin/python"
        run("uv", "pip", "install", "--python", python, "--link-mode", "clone",
            "-r", REQ, "-e", "services/agent-orch")
        run("uv", "pip", "check", "--python", python)
        run(python, "-I", "-c", "import agent_orch, websockets, pytest")
        cleanup.pop_all()


if __name__ == "__main__":
    main()
