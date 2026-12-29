#!/usr/bin/env python3
"""Real isolated installs by the README quick start and the exact UPGRADE.md Bash blocks, on macOS/Linux."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(SOURCE / "tools"))
from pentacle import discovery as d, rules
from pentacle.install import atomic_json

BASELINE = "798c71bdc7015e5f04a73cf79389c7e946fcc566"
WEB_SOURCE = Path(os.environ.get("PENTACLE_WEB_GATE_CONSUMER_ROOT") or SOURCE.parent / "pentacle-web").resolve()
WEB_REMOTE = "https://github.com/HJK6/pentacle-web.git"
OFFICIAL = "https://github.com/HJK6/pentacle.git"
NO_RELEASE = "No stable Pentacle release is published yet"


def readme_blocks(text):
    """The quick start's fenced sh blocks: clone, select, install, credential, daemon, web."""
    section = text.split("\n## Quick start\n", 1)[1].split("\n## ", 1)[0]
    blocks = [block + "\n" for block in re.findall(r"```sh\n(.*?)\n```", section, flags=re.S)]
    assert len(blocks) == 6, "The quick start has exactly six fenced sh blocks"
    return blocks


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Journey:
    def __init__(self, evidence):
        self.evidence = evidence.resolve()
        self.evidence.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.root = Path(tempfile.mkdtemp(prefix="pentacle journey ")).resolve()
        self.checkout = self.root / "install space"
        self.home = self.root / "users/reader space"
        self.python = self.checkout / ".venv/bin/python"
        self.config = self.home / ".config/private config/pentacle.config.js"
        self.token = self.config.parent / "desktop.token"
        self.release = self.root / "release repo"
        self.daemon_url = f"ws://127.0.0.1:{free_port()}"
        self.web_url = f"http://127.0.0.1:{free_port()}"
        self.children = []
        self.active = {}
        self.records = []
        self.stream = None
        self.socket_root = Path(tempfile.mkdtemp(prefix="pj-", dir="/tmp"))
        self.tmux = self.root / "tmux"
        self.env = {"HOME": str(self.home), "PATH": str(self.python.parent) + os.pathsep + os.environ.get("PATH", os.defpath),
                    "LANG": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"}
        self.candidate = d.run(["git", "-C", SOURCE, "rev-parse", "HEAD"]).stdout.strip()
        self.web_commit = (SOURCE / "releases/web.commit").read_text().strip()
        self.blocks = re.findall(r"```bash\n(.*?)\n\s*```", (SOURCE / "UPGRADE.md").read_text(), flags=re.S)
        self.blocks = ["\n".join(line[3:] if line.startswith("   ") else line for line in block.splitlines()) + "\n" for block in self.blocks]
        assert len(self.blocks) == 9, "The reviewed checklist has exactly nine fenced Bash blocks"
        self.readme = readme_blocks((SOURCE / "README.md").read_text())
        self.empty_release = self.root / "empty release repo"
        harness = self.evidence / "harness"; harness.mkdir()
        hashes = {}
        for name in ("tools/pentacle/tests/checklist_journey.py", "tools/pentacle/tests/journey_client.py",
                     "services/chat-stream-v2/tests/smoke/ingest_provider_stub.py", "UPGRADE.md", "README.md"):
            data = (SOURCE / name).read_bytes()
            (harness / Path(name).name).write_bytes(data)
            hashes[name] = hashlib.sha256(data).hexdigest()
        atomic_json(harness / "hashes.json", hashes)
        atomic_json(self.evidence / "identity.json", {"candidate": self.candidate, "baseline": BASELINE, "web_commit": self.web_commit,
                    "platform": sys.platform, "python": sys.version, "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    "checklist_sha256": hashlib.sha256((SOURCE / "UPGRADE.md").read_bytes()).hexdigest(),
                    "readme_sha256": hashlib.sha256((SOURCE / "README.md").read_bytes()).hexdigest(), "fixture": str(self.root)})

    def run(self, argv, *, cwd=None, env=None, expected=0, timeout=900, input=None, secret=False):
        result = subprocess.run(list(map(str, argv)), cwd=cwd or self.checkout, env=self.env if env is None else env,
                                input=input, capture_output=True, text=True, timeout=timeout)
        index = len(self.records)
        record = {"command": list(map(str, argv)), "returncode": result.returncode}
        if not secret:
            path = self.evidence / f"command-{index:03}.log"
            path.write_text(result.stdout + result.stderr)
            record.update(log=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        self.records.append(record)
        atomic_json(self.evidence / "commands.json", self.records)
        if expected is not None and result.returncode != expected:
            raise RuntimeError(f"Command {index} exited {result.returncode}; expected {expected}")
        return result

    def git(self, *args, cwd=None):
        return self.run(["git", *args], cwd=cwd).stdout.strip()

    def setup_bundled(self):
        self.home.mkdir(parents=True)
        self.git("clone", "--no-hardlinks", "--no-checkout", SOURCE, self.checkout, cwd=self.root)
        self.git("checkout", "--detach", BASELINE)
        self.git("remote", "set-url", "origin", "https://github.com/HJK6/pentacle.git")
        self.run([sys.executable, "-m", "venv", self.python.parent.parent])
        self.install_and_build()
        self.make_provider()
        self.config.parent.mkdir(parents=True, mode=0o700)
        self.config.parent.chmod(0o700)
        self.config.write_text("module.exports=" + json.dumps({"localHostId": "local", "features": {"mic": False},
                              "chatStream": {"url": self.daemon_url, "hosts": ["local"], "tokenPath": str(self.token)}}) + ";\n")
        self.config.chmod(0o600)
        issued = self.run([self.python, "services/chat-stream-v2/tools/operator_auth_cli.py", "issue", "--client-kind", "pentacle", "--label", "fixture"], secret=True)
        self.token.write_text(json.loads(issued.stdout)["code"])
        self.token.chmod(0o600)
        self.make_tmux()
        (self.home / "workspace").mkdir()
        (self.home / "state space").mkdir(mode=0o700)
        self.process_env = {**self.env, "PENTACLE_CONFIG": str(self.config), "CHAT_STREAM_STUB_ROOT": str(self.home / ".claude/projects")}
        self.commands = {
            "daemon": [self.python, self.checkout / "services/chat-stream-v2/main.py", "--host", "127.0.0.1",
                       "--port", str(d.endpoint_port(self.daemon_url)), "--local-host", "local", "--db", self.home / "state space/sessions.db",
                       "--spawn-cwd", self.home / "workspace", "--projects-root", self.home / ".claude/projects",
                       "--claude-bin", self.provider, "--tmux-bin", self.tmux],
            "web": [shutil.which("node"), self.checkout / "server", "--port", str(d.endpoint_port(self.web_url))]}
        self.make_release()
        self.record_git()

    def make_provider(self):
        # Existing provider identity parsing accepts an executable path without
        # spaces. Only the providers live here; the reviewed install, config,
        # state and venv paths all retain spaces.
        provider = self.socket_root / "OUTSIDE_DIRECTORY_SEED"
        provider.mkdir()
        shutil.copyfile(SOURCE / "services/chat-stream-v2/tests/smoke/ingest_provider_stub.py", provider / "ingest_provider_stub.py")
        self.provider = provider / "claude"
        self.provider.write_text("#!" + sys.executable + "\nimport runpy,sys\nfrom pathlib import Path\nif '--version' in sys.argv:\n print('2.1.312 (fixture)');sys.exit(0)\nrunpy.run_path(str(Path(__file__).with_name('ingest_provider_stub.py')),run_name='__main__')\n")
        self.provider.chmod(0o700)
        # The README names codex too; a version-only stub keeps any real CLI out.
        codex = provider / "codex"
        codex.write_text("#!/bin/sh\necho 0.0.0-fixture\n")
        codex.chmod(0o700)
        return provider

    def make_tmux(self):
        self.tmux.parent.mkdir(parents=True, exist_ok=True)
        self.tmux.write_text("#!/bin/sh\nexec " + shlex.join([shutil.which("tmux"), "-S", str(self.socket_root / "socket")]) + ' "$@"\n')
        self.tmux.chmod(0o700)

    def record_git(self):
        # Every subsequent Git command, including the extracted blocks, passes
        # a recording wrapper that refuses non-local fetch destinations and
        # clones the local release repository in place of the official URL.
        directory = self.root / "recording tools"; directory.mkdir()
        wrapper = directory / "git"
        real_git = shutil.which("git")
        self.git_calls = self.evidence / "git.jsonl"
        wrapper.write_text("#!" + sys.executable + "\n" + f'''import json,os,sys
args=sys.argv[1:]
with open({str(self.git_calls)!r},'a') as out: out.write(json.dumps(args)+'\\n')
verb=args[2:] if args[:1]==['-C'] else args
if verb[:1]==['fetch'] and verb[1] not in {[str(self.release), str(self.empty_release)]!r}: sys.exit(93)
if verb[:1]==['clone'] and {WEB_REMOTE!r} in args:
    args=[{str(WEB_SOURCE)!r} if v=={WEB_REMOTE!r} else v for v in args]
if verb[:1]==['clone'] and {OFFICIAL!r} in args:
    # Keep the directory name the official URL would give.
    args=[{str(self.release)!r} if v=={OFFICIAL!r} else v for v in args]+(['pentacle'] if args[-1]=={OFFICIAL!r} else [])
os.execv({real_git!r},[{real_git!r},*args])
''')
        wrapper.chmod(0o700)
        self.env["PATH"] = str(directory) + os.pathsep + self.env["PATH"]

    def readme_setup(self):
        """Install by the README quick start, isolating only ports, home, tmux, provider and release source."""
        self.home.mkdir(parents=True)
        provider = self.make_provider()
        self.tmux = self.root / "isolated tools/tmux"
        self.make_tmux()
        self.make_release()
        self.record_git()
        parent = self.root / "install space"; parent.mkdir()
        self.checkout = parent / "pentacle"
        self.python = self.checkout / ".venv/bin/python"
        self.config = self.home / ".config/pentacle/host.json"
        self.token = self.home / ".config/pentacle/desktop.token"
        self.env["PATH"] = os.pathsep.join([self.env["PATH"].split(os.pathsep, 1)[0], str(provider), str(self.tmux.parent),
                                            str(self.python.parent), *self.env["PATH"].split(os.pathsep)[1:]])
        self.process_env = {**self.env, "CHAT_STREAM_STUB_ROOT": str(self.home / ".claude/projects")}
        self.readme_block(0, cwd=parent)
        self.git("remote", "set-url", "origin", OFFICIAL)
        tip = self.git("rev-parse", "HEAD")
        assert tip != self.candidate, "The cloned main tip must differ from the stable commit"
        cases = []
        # Empty release list: the select block stops and changes nothing.
        self.config.parent.mkdir(parents=True)
        self.config.write_text("// existing config fixture\n")
        before = (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain", "--untracked-files=all"), self.config.read_bytes())
        refused = self.readme_block(1, expected=None, remote=self.empty_release)
        after = (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain", "--untracked-files=all"), self.config.read_bytes())
        assert refused.returncode != 0 and NO_RELEASE in refused.stderr and before == after, "Empty release list must stop unchanged"
        cases.append({"case": "empty release list", "returncode": refused.returncode, "unchanged": True})
        shutil.rmtree(self.config.parent)
        # One applied README mutation: without its checkout, the journey must fail.
        mutated = self.readme[1].replace('git checkout --detach "$stable"', ":")
        assert mutated != self.readme[1]
        self.run(["bash", "-c", mutated], env={**self.env, "PENTACLE_RELEASE_REMOTE": str(self.release)})
        try:
            self.assert_stable()
            detected = False
        except AssertionError:
            detected = True
        assert detected, "The journey did not detect the README mutation"
        cases.append({"case": "mutation: select block without its checkout", "journey_failed": detected})
        self.readme_block(1)
        self.assert_stable()
        cases.append({"case": "populated release list", "from": tip, "selected": self.candidate})
        atomic_json(self.evidence / "readme-select.json", cases)
        self.readme_block(2)
        memory = rules.memory_root(self.env)
        for name in (*rules.SHARED, *rules.PRIVATE):
            assert (memory / name).read_bytes() == (self.checkout / "process" / name).read_bytes()
        self.readme_block(3)
        self.configure_web()
        self.capture_commands()

    @property
    def web_checkout(self):
        return self.checkout.parent / "pentacle-web"

    def create_login(self, private):
        self.login = private / "login.token"
        self.login.write_text(secrets.token_urlsafe(32))
        self.login.chmod(0o600)

    def configure_web(self, *, reuse_login=False):
        """Supply the Web guide's local example using disposable files and ports."""
        assert self.git("rev-parse", "HEAD", cwd=self.web_checkout) == self.web_commit
        private = self.home / ".config/pentacle"
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in ("catalog", "design"):
            (private / name).mkdir()
        if not reuse_login:
            self.create_login(private)
        profile = private / "profile.js"
        profile.write_text("module.exports = " + json.dumps({
            "chatStream": {"url": self.daemon_url, "hosts": ["local"], "localHost": "local",
                           "tokenPath": str(self.token)},
            "dashboards": {"catalogRoot": str(private / "catalog"), "designLibraryRoot": str(private / "design")}
        }) + ";\n")
        profile.chmod(0o600)
        self.descriptor = private / "host.json"
        atomic_json(self.descriptor, {"bind": "127.0.0.1", "port": d.endpoint_port(self.web_url),
                    "origin": self.web_url, "identity": "token", "credential": str(self.token),
                    "token_file": str(self.login), "profile": str(profile)})

    def verify_signed_in_web(self, expected, *, bundled=False):
        # New isolated request context for the fixture only. No browser state or secrets in logs.
        script = r"""
const {request} = require('playwright');
(async () => {
  const client = await request.newContext({baseURL: process.argv[1]});
  try {
    const token = require('fs').readFileSync(0, 'utf8');
    const login = await client.post('/login', {form:{token}, maxRedirects:0});
    if (login.status() !== 302) throw Error();
    const page = await client.get('/', {maxRedirects:0});
    if (!page.ok() || !page.headers()['content-type']?.includes('text/html')) throw Error();
    const health = await client.get('/api/health', {maxRedirects:0});
    const {ok, build_commit, release_sha, build_id} = await health.json();
    if (!health.ok() || ok !== true) throw Error();
    console.log(JSON.stringify({build_commit, release_sha, build_id}));
  } finally { await client.dispose(); }
})().catch(() => {process.exitCode = 1;});
"""
        response = self.run(["node", "-e", script, self.web_url], cwd=self.checkout if bundled else self.web_checkout,
                            input=self.login.read_text(), timeout=45, secret=True)
        value = json.loads(response.stdout)
        assert value["build_commit"] == value["release_sha"] == expected
        assert re.fullmatch(r"[0-9a-f]{16}", value["build_id"])
        atomic_json(self.evidence / f"health-{len(self.records)}.json", value)
        return value["build_commit"]

    def assert_stable(self):
        assert self.git("rev-parse", "HEAD") == self.candidate, "The select block did not check out the stable commit"

    def readme_text(self, index):
        ports = {"7791": str(d.endpoint_port(self.daemon_url)), "7795": str(d.endpoint_port(self.web_url))}
        return re.sub(r"\b(7791|7795)\b", lambda m: ports[m.group(1)], self.readme[index])

    def readme_block(self, index, *, cwd=None, expected=0, remote=None):
        env = {**self.process_env, "PENTACLE_RELEASE_REMOTE": str(remote or self.release)}
        return self.run(["bash", "-c", self.readme_text(index)], cwd=cwd, env=env, expected=expected)

    def capture_commands(self):
        """The exact argv and environment the README daemon and web blocks start."""
        shadow = {4: 'python() { printf "%s\\0" "$(command -v python)" "$@"; }\n',
                  5: 'node() { if [ "$2" != --validate-desktop-config ]; then printf "%s\\0" "$(command -v node)" "$@"; fi; }\n'}
        captured = {}
        for index, kind in ((4, "daemon"), (5, "web")):
            result = self.run(["bash", "-c", shadow[index] + self.readme_text(index)], env=self.process_env)
            captured[kind] = result.stdout.split("\0")[:-1]
        assert captured["web"][1:] == ["server", "--config", str(self.descriptor)]
        self.commands = captured
        atomic_json(self.evidence / "readme-commands.json", {"daemon_options": captured["daemon"][2::2], "web_options": captured["web"][2::2]})

    def readme_start(self):
        """Run the README daemon and web blocks themselves, each in its own process group."""
        for index, kind in ((4, "daemon"), (5, "web")):
            with (self.evidence / (kind + ".log")).open("a") as log:
                child = subprocess.Popen(["bash", "-c", self.readme_text(index)], cwd=self.checkout, env=self.process_env,
                                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            self.children.append(child); self.active[kind] = child
        self.wait_ready(timeout=900)

    def install_and_build(self):
        self.run([self.python, "-m", "pip", "install", "-r", "services/chat-stream-v2/requirements.txt", "-e", "services/agent-orch"])
        self.run(["npm", "ci"])
        self.run(["npm", "run", "build:web"])

    def make_release(self):
        self.git("clone", "--no-hardlinks", "--no-checkout", SOURCE, self.release, cwd=self.root)
        self.git("clone", "--no-hardlinks", "--no-checkout", SOURCE, self.empty_release, cwd=self.root)
        self.git("checkout", "-B", "main", self.candidate, cwd=self.empty_release)
        if d.read_json(self.empty_release / "releases/manifest.json") != {"schema_version": 1, "releases": []}:
            self.git("config", "user.name", "Example Agent", cwd=self.empty_release)
            self.git("config", "user.email", "agent@example.invalid", cwd=self.empty_release)
            atomic_json(self.empty_release / "releases/manifest.json", {"schema_version": 1, "releases": []})
            self.git("commit", "-qam", "Empty fixture release list", cwd=self.empty_release)
        self.git("checkout", "-B", "main", self.candidate, cwd=self.release)
        self.git("config", "user.name", "Example Agent", cwd=self.release)
        self.git("config", "user.email", "agent@example.invalid", cwd=self.release)
        entry = {"version": "3.0.0", "commit": self.candidate, "date": "2026-11-14", "changelog_sections": ["2026-11-13"],
                 "tested_update_from": [BASELINE], "required_actions": ["Confirm the fixture checklist action."], "evidence_sha256": "a" * 64}
        atomic_json(self.release / "releases/manifest.json", {"schema_version": 1, "releases": [entry]})
        self.git("add", "releases/manifest.json", cwd=self.release)
        self.git("commit", "-qm", "Fixture release record", cwd=self.release)

    def start(self, launchers=False):
        for kind in ("daemon", "web"):
            self.start_one(kind, launchers)
        self.wait_ready()

    def start_one(self, kind, launchers=False):
        split_web = kind == "web" and (self.checkout / "releases/web.commit").is_file()
        cwd = self.web_checkout if split_web else self.checkout
        if split_web and launchers:
            # The bundled launcher belongs to the previous installation only.
            command = [shutil.which("node"), "server", "--config", self.descriptor]
            env = {key: self.process_env[key] for key in ("HOME", "PATH", "CHAT_STREAM_STUB_ROOT")}
        else:
            upgraded = kind == "daemon" and (self.checkout / "releases/web.commit").is_file()
            launcher = "start-upgraded-daemon.sh" if upgraded else f"start-{kind}.sh"
            command = [self.plan / launcher] if launchers else self.commands[kind]
            env = {} if launchers else self.process_env
        with (self.evidence / (kind + ".log")).open("a") as log:
            child = subprocess.Popen(list(map(str, command)), cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        self.children.append(child); self.active[kind] = child

    def wait_ready(self, timeout=60):
        head = self.git("rev-parse", "HEAD")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            welcome = d.welcome(self.daemon_url, timeout=2)
            state, web = d.web_health(self.web_url, timeout=2)
            login_required = head == self.candidate or "--token-file" in self.commands["web"]
            ready = state == "challenge" if login_required else web and web.get("build_commit") == head
            if welcome and welcome.get("runtime_sha") == head and ready:
                return
            if any(child.poll() is not None for child in self.active.values()):
                raise RuntimeError("An owned service exited before readiness")
            time.sleep(0.2)
        raise RuntimeError("Owned services did not become ready")

    def stop(self):
        for kind in ("web", "daemon"):
            self.stop_one(kind)

    def stop_one(self, kind):
        child = self.active.pop(kind, None)
        if child:
            try:
                os.killpg(child.pid, signal.SIGTERM)  # The README blocks run their service under bash.
            except ProcessLookupError:
                pass
            child.wait(timeout=20)

    def client(self, mode, marker=""):
        env = {**self.env, "PYTHONPATH": str(self.checkout / "services"), "AGENT_ORCH_WS_URL": self.daemon_url,
               "AGENT_ORCH_HOST_ID": "local", "AGENT_ORCH_TOKEN": self.token.read_text().strip()}
        result = self.run([self.python, SOURCE / "tools/pentacle/tests/journey_client.py", mode, self.stream or "", marker], env=env, timeout=180)
        value = json.loads(result.stdout)
        self.stream = None if mode == "close" else value["stream"]
        return value

    def block(self, index, expected=0, prepare_env=False, remote=None, verified_web=None):
        env = dict(self.env)
        if prepare_env:
            env.update(PENTACLE_CONFIG=str(self.config), PENTACLE_DAEMON_URL=self.daemon_url,
                       PENTACLE_WEB_URL=self.web_url, PENTACLE_RELEASE_REMOTE=str(remote or self.release), PENTACLE_KEEP_ENV="CHAT_STREAM_STUB_ROOT")
        if verified_web:
            assert index in (1, 2) and prepare_env
            env["PENTACLE_VERIFIED_WEB_COMMIT"] = verified_web
        return self.run(["bash"], input=self.blocks[index], env=env, expected=expected)

    def doctor(self, *, live=False, env=None, expected=0):
        command = [self.python, self.checkout / "bin/pentacle", "doctor", "--config", self.config,
                   "--daemon-url", self.daemon_url, "--web-url", self.web_url, "--release-remote", self.release, "--json"]
        if live:
            command.append("--live")
        result = self.run(command, env=env, expected=expected, timeout=180)
        return json.loads(result.stdout)

    def seed_stores(self):
        from unittest.mock import patch

        expected = {self.home / "state space/sessions.db", self.home / ".local/share/pentacle-stream/notifications.db",
                    self.home / ".local/share/pentacle-stream/assets.db"}
        daemon = self.active["daemon"]
        deadline = time.monotonic() + 10
        run_discovery = d.run

        class ProbeUnavailable(Exception):
            pass

        def run_before_deadline(argv, *, timeout=20, **kwargs):
            remaining = deadline - time.monotonic()
            if remaining < 0.001:
                raise ProbeUnavailable
            result = run_discovery(argv, timeout=min(timeout, remaining), **kwargs)
            if result.returncode == 127:  # Discovery uses this for timeouts and invocation failures.
                raise ProbeUnavailable
            return result

        self.stores = []
        while daemon.poll() is None and time.monotonic() < deadline:
            try:
                with patch.object(d, "run", run_before_deadline):
                    listener = d.listener(self.daemon_url)
                    if listener is not None and listener.pid == daemon.pid and time.monotonic() < deadline:
                        self.stores = d.open_stores(listener)
            except ProbeUnavailable:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0 or set(self.stores) == expected:
                break
            time.sleep(min(0.1, remaining))
        assert set(self.stores) == expected and daemon.poll() is None and time.monotonic() < deadline, (
            f"All three real stores, including README defaults, must be found; observed {sorted(map(str, self.stores))}"
        )
        for path in self.stores:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE doctor_rehearsal(value TEXT)")
                db.execute("INSERT INTO doctor_rehearsal VALUES ('before-upgrade')")

    def read_seeds(self, paths):
        for path in paths:
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("SELECT value FROM doctor_rehearsal").fetchall() == [("before-upgrade",)]

    def verify_live_reply(self):
        result = self.block(7)
        assert re.search(r"^\s*live\.reply\s+ok\b", result.stdout, re.M), "Doctor did not verify a provider reply"

    def rehearsal(self, *, bundled_login=False):
        self.setup_bundled()
        memory = self.home / "operator memory"
        self.process_env[rules.MEMORY] = str(memory)
        for name in rules.SHARED:
            old = self.checkout / "process" / name
            if old.is_file():
                (memory / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(old, memory / name)
        for name in rules.PRIVATE:
            (memory / name).parent.mkdir(parents=True, exist_ok=True)
            (memory / name).write_text("fixture preference\n")
        original_rules = rules.read_files(memory)
        if bundled_login:
            self.create_login(self.config.parent)
            original_login = self.login.read_bytes()
            self.commands["web"].extend(["--token-file", self.login])
        self.start()
        observed = self.verify_signed_in_web(BASELINE, bundled=True) if bundled_login else None
        original_config = self.config.read_bytes()
        self.seed_stores()
        self.client("spawn", "REHEARSAL_BEFORE_UPGRADE")
        self.client("send", "REHEARSAL_BEFORE_UPGRADE_SECOND")
        original_sessions = self.run([self.tmux, "list-sessions", "-F", "#{session_name}"]).stdout
        earlier = self.checkout / ".pentacle-deploy/upgrade-helper/COMMIT"
        earlier.parent.mkdir(parents=True)
        earlier.write_text("earlier helper fixture\n")
        before = (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain", "--untracked-files=all"), self.config.read_bytes(), earlier.read_bytes())
        refused = self.block(0, expected=None, prepare_env=True, remote=self.empty_release)
        after = (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain", "--untracked-files=all"), self.config.read_bytes(), earlier.read_bytes())
        assert refused.returncode != 0 and NO_RELEASE in refused.stderr and before == after, "Block 1 must stop unchanged on an empty release list"
        atomic_json(self.evidence / "empty-release-block-1.json", {"returncode": refused.returncode, "unchanged": True})
        self.block(0, prepare_env=True)
        refused = self.block(1, expected=2, prepare_env=True, verified_web=observed)
        assert "Confirm the fixture checklist action." in refused.stderr
        assert not (self.checkout / ".pentacle-deploy/upgrade-current").exists()
        self.block(3, expected=2)
        assert self.block(4, expected=None).returncode != 0
        assert self.git("rev-parse", "HEAD") == BASELINE
        if bundled_login:
            self.block(2, expected=2, prepare_env=True)
            assert not (self.checkout / ".pentacle-deploy/upgrade-current").exists()
        # Preparation can run in a shell without the old venv's installed CLI.
        self.run([sys.executable, "-I", "-B", "-c",
                  "import sys; sys.path.insert(0, '.pentacle-deploy/upgrade-helper/tools'); "
                  "from pentacle.rules import body; assert body(b'---\\nid: test\\n---\\nhello') == 'hello'"])
        self.block(2, prepare_env=True, verified_web=observed)
        self.plan = Path((self.checkout / ".pentacle-deploy/upgrade-current").read_text().strip())
        plan = d.read_json(self.plan / "plan.json")
        web_launcher = (self.plan / "start-web.sh").read_bytes()
        if bundled_login:
            assert plan["web"]["argv"][-2:] == ["--token-file", str(self.login)]
        atomic_json(self.evidence / "prepared-plan.json", plan)
        atomic_json(self.evidence / "prepare-expectations.json", {"stores": list(map(str, self.stores)), "python": str(self.python)})
        plan_stores = list(map(Path, plan["stores"]))
        # A real conversation lazily opens sessions_archive.db as well. The
        # three seeded application stores must be present, and every additional
        # discovered database must also be copied and restored.
        assert set(self.stores) <= set(plan_stores), "A seeded real store is absent from the plan"
        assert plan["daemon"]["argv"][0] == str(self.python), "Prepared interpreter differs from the fixture invocation"
        self.block(3, expected=2)
        assert self.block(4, expected=None).returncode != 0
        self.stop()
        self.block(3)
        copies = [self.plan / f"store-{i}.db" for i in range(len(plan_stores))]
        self.read_seeds([copy for path, copy in zip(plan_stores, copies) if path in self.stores])
        from pentacle.stores import verified
        assert all(verified(path) for path in copies)
        hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in copies]
        for index in (4, 5, 6):
            self.block(index)
        updated = rules.read_files(memory)
        for name in rules.PRIVATE:
            assert updated[name] == original_rules[name]
        for name in rules.SHARED:
            suffix = original_rules[rules.PRIVATE[2]] if name == rules.SHARED[2] else b""
            assert updated[name] == (self.checkout / "process" / name).read_bytes() + suffix
        self.configure_web(reuse_login=bundled_login)
        self.start(launchers=True)
        self.verify_signed_in_web(self.web_commit)
        self.verify_live_reply()
        assert self.config.read_bytes() == original_config
        assert self.run([self.tmux, "list-sessions", "-F", "#{session_name}"]).stdout == original_sessions
        self.client("inspect", "REHEARSAL_BEFORE_UPGRADE")
        self.client("send", "REHEARSAL_AFTER_UPGRADE")
        self.read_seeds(self.stores)
        # Mac's kernel launcher and the language runtimes may synthesize their
        # own variables; no unapproved caller environment may be inherited.
        for kind in ("daemon", "web"):
            proc = d.listener(self.daemon_url if kind == "daemon" else self.web_url)
            assert proc is not None
            assert "CHAT_STREAM_STUB_ROOT" in proc.env
            allowed = set(plan[kind].get("upgraded_environment", plan[kind]["environment"])) | {"__PYVENV_LAUNCHER__", "__CF_USER_TEXT_ENCODING", "LC_CTYPE", "_", "SHLVL", "PWD"}
            atomic_json(self.evidence / (kind + "-environment-names.json"), {"recorded": plan[kind]["environment"],
                        "observed": sorted(proc.env), "runtime_synthesized": sorted(set(proc.env) - set(plan[kind]["environment"]))})
            assert set(proc.env) <= allowed, "Launcher inherited an unapproved environment name"
        self.stop()
        self.block(8)
        assert rules.read_files(memory) == original_rules
        assert (self.plan / "start-web.sh").read_bytes() == web_launcher
        self.start(launchers=True)
        assert self.git("rev-parse", "HEAD") == BASELINE
        if bundled_login:
            assert self.login.read_bytes() == original_login
            self.verify_signed_in_web(BASELINE, bundled=True)
        self.verify_live_reply()
        self.client("inspect", "REHEARSAL_BEFORE_UPGRADE")
        self.client("send", "REHEARSAL_AFTER_ROLLBACK")
        assert hashes == [hashlib.sha256(path.read_bytes()).hexdigest() for path in copies]
        self.client("close")
        for path in self.stores:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO doctor_rehearsal VALUES ('after-copy')")
        self.stop()
        self.run([self.plan / "restore-stores.sh"])
        assert [path.read_bytes() for path in plan_stores] == [path.read_bytes() for path in copies]
        assert all(not Path(str(path) + suffix).exists() for path in plan_stores for suffix in ("-wal", "-shm"))
        # These prepare refusals must invalidate the old successful plan too.
        with (self.checkout / "README.md").open("a") as target:
            target.write("\nOwned refusal fixture\n")
        self.block(2, expected=2, prepare_env=True)
        assert not (self.checkout / ".pentacle-deploy/upgrade-current").exists()
        self.git("restore", "README.md")
        self.git("checkout", "--orphan", "divergent-fixture")
        self.git("config", "user.name", "Example Agent")
        self.git("config", "user.email", "agent@example.invalid")
        self.git("commit", "-qm", "Non-ancestor fixture")
        self.block(2, expected=2, prepare_env=True)
        assert not (self.checkout / ".pentacle-deploy/upgrade-current").exists()
        atomic_json(self.evidence / "rehearsal.json", {"status": "passed", "candidate": self.candidate,
                    "stores": len(plan_stores), "seeded_stores": 3, "copy_hashes": hashes, "exact_bash_blocks": len(self.blocks), "upgrade_reply": True,
                    "rollback_reply": True, "retained_history": True, "explicit_restore": True,
                    "bundled_login": bundled_login, "original_launcher_unchanged": True,
                    "rules_upgraded_and_restored": True, "private_rules_preserved": True})

    def install(self):
        self.readme_setup()
        self.readme_start()
        self.verify_signed_in_web(self.web_commit)
        healthy = self.doctor(live=True)
        live_reply = next(item["status"] for item in healthy["checks"] if item["id"] == "live.reply")
        assert healthy["summary"]["fail"] == 0 and live_reply == "ok"
        expected = {key: "ok" for key in (
            "prereq.os", "prereq.node", "prereq.python", "prereq.tmux", "prereq.git",
            "source.clean", "source.remote", "source.release", "source.latest", "deps.node", "deps.python", "deps.cli",
            "daemon.reachable", "daemon.commit", "daemon.process", "daemon.service", "web.reachable", "web.commit",
            "config.readable", "config.permissions", "providers.executables")}
        expected.update({"workspace.roots": "skip", "live.reply": "skip", "web.build": "ok",
                         "web.reachable": "warn", "web.commit": "skip", "atlas.names": "skip",
                         "atlas.assignments": "skip"})
        cases = []

        def check(name, changes=None, env=None):
            want = {**expected, **(changes or {})}
            value = self.doctor(env=env, expected=1 if "fail" in want.values() else 0)
            actual = {item["id"]: item["status"] for item in value["checks"]}
            cases.append({"fault": name, "expected": want, "actual": actual})
            atomic_json(self.evidence / "fault-status-table.json", cases)
            if actual.get("deps.node") != want.get("deps.node"):
                # Package names only: the npm error lines that explain the dependency verdict.
                listing = subprocess.run(["npm", "ls", "--all", "--json"], cwd=self.web_checkout, env=env or self.env,
                                         capture_output=True, text=True, timeout=300)
                (self.evidence / "deps-node-diagnosis.log").write_text(
                    f"returncode {listing.returncode}\n" + "\n".join(line for line in listing.stderr.splitlines() if line.startswith("npm error"))[:20000])
            assert actual == want, name + ": " + str({key: (want.get(key), actual.get(key)) for key in want.keys() | actual.keys() if want.get(key) != actual.get(key)})
            return value

        check("healthy")
        self.stop()
        self.start()
        self.verify_signed_in_web(self.web_commit)
        check("restarted by the captured README commands")
        tools = self.root / "fault tools"; tools.mkdir()
        node = tools / "node"
        node.write_text("#!/bin/sh\necho v18.0.0\n"); node.chmod(0o700)
        check("old Node", {"prereq.node": "fail", "deps.node": "skip", "config.readable": "skip",
                           "config.permissions": "skip"},
              {**self.env, "PATH": str(tools) + os.pathsep + self.env["PATH"]})
        node.unlink()
        # Keep the existing tools available while making only tmux absent.
        for name in ("node", "npm", "git", "ps", "lsof", "python3", "agent-orch"):
            found = shutil.which(name, path=self.env["PATH"])
            if found:
                (tools / name).symlink_to(found)
        check("missing tmux", {"prereq.tmux": "fail"}, {**self.env, "PATH": str(tools)})
        tracked = self.checkout / "README.md"; original = tracked.read_bytes()
        tracked.write_bytes(original + b"\nFixture modified file\n")
        check("modified source", {"source.clean": "fail"})
        tracked.write_bytes(original)
        package = self.web_checkout / "node_modules/ws"; hidden = self.root / "hidden package"
        package.rename(hidden)
        check("missing Node dependency", {"deps.node": "fail"})
        hidden.rename(package)
        metadata = next((self.python.parent.parent / "lib").glob("python*/site-packages/websockets-*.dist-info"))
        hidden = self.root / "hidden metadata"; metadata.rename(hidden)
        check("missing Python requirement", {"deps.python": "fail"})
        hidden.rename(metadata)
        site = metadata.parent
        modules = [site / name for name in ("pip", "packaging") if (site / name).is_dir()]
        assert site / "pip" in modules
        for module in modules:
            module.rename(self.root / ("hidden " + module.name))
        check("interpreter without pip")
        metadata.rename(hidden)
        check("missing Python requirement without pip", {"deps.python": "fail"})
        hidden.rename(metadata)
        for module in modules:
            (self.root / ("hidden " + module.name)).rename(module)
        second = self.root / "second checkout"
        self.git("clone", "--no-hardlinks", SOURCE, second, cwd=self.root)
        self.git("checkout", "--detach", self.candidate, cwd=second)
        self.run([self.python, "-m", "pip", "install", "--no-deps", "-e", second / "services/agent-orch"])
        check("CLI from another checkout", {"deps.cli": "fail"})
        self.run([self.python, "-m", "pip", "install", "--no-deps", "-e", self.checkout / "services/agent-orch"])
        self.stop_one("daemon")
        check("stopped daemon", {"daemon.reachable": "fail", "daemon.commit": "skip", "daemon.process": "skip",
                                  "daemon.service": "skip", "providers.executables": "skip"})
        first_command = list(self.commands["daemon"])
        self.commands["daemon"][1] = second / "services/chat-stream-v2/main.py"
        self.start_one("daemon"); self.wait_ready()
        check("daemon from another checkout", {"daemon.process": "fail"})
        self.stop_one("daemon"); self.commands["daemon"] = first_command
        self.start_one("daemon"); self.wait_ready()
        script = self.checkout / "services/chat-stream-v2/main.py"
        def unit(script_path):
            argv = [str(self.python), str(script_path), *map(str, self.commands["daemon"][2:])]
            if sys.platform == "darwin":
                path = self.home / "Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist"
                data = plistlib.dumps({"Label": "com.pentacle.chat-streamd-v2", "ProgramArguments": argv})
            else:
                path = self.home / ".config/systemd/user/pentacle-chat-streamd-v2.service"
                data = ("[Service]\nExecStart=" + shlex.join(argv) + "\n").encode()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)  # Written only; never loaded into launchd or systemd.
            return path
        unit_path = unit(script)
        check("unit by absolute path without working directory")
        unit(second / "services/chat-stream-v2/main.py")
        check("unit naming another checkout", {"daemon.service": "fail"})
        unit_path.unlink()
        self.stop_one("web")
        build = self.web_checkout / "renderer/dist/web/build-commit.json"; original_build = build.read_bytes()
        build.write_text(json.dumps({"schema_version": 1, "build_commit": BASELINE}))
        self.start_one("web"); self.wait_ready()
        self.verify_signed_in_web(BASELINE)
        check("stale web build", {"web.build": "fail"})
        self.stop_one("web")
        build.write_bytes(original_build)
        self.start_one("web")
        self.wait_ready()
        self.verify_signed_in_web(self.web_commit)
        check("restored signed-in web host")
        original_config = self.config.read_bytes()
        self.config.write_bytes(original_config + b"invalid")
        check("malformed Web descriptor", {"config.readable": "fail",
                                           "config.permissions": "skip"})
        self.config.write_bytes(original_config)
        self.token.chmod(0o644)
        check("readable token", {"config.permissions": "fail"})
        self.token.chmod(0o600)
        hidden = self.root / "hidden provider"; self.provider.rename(hidden)
        check("missing provider", {"providers.executables": "fail"})
        hidden.rename(self.provider)
        first = self.home / "memory first"; first.mkdir()
        other = self.home / "memory other"; other.mkdir()
        client_config = self.home / ".agent-orch/config.json"; client_config.parent.mkdir(exist_ok=True)
        atomic_json(client_config, {"memory_repo_path": str(other)})
        self.stop_one("daemon"); self.process_env["PENTACLE_MEMORY_ROOT"] = str(first)
        self.start_one("daemon"); self.wait_ready()
        check("different workspace roots", {"workspace.roots": "fail"})
        self.stop_one("daemon"); del self.process_env["PENTACLE_MEMORY_ROOT"]; client_config.unlink()
        self.start_one("daemon"); self.wait_ready()
        unavailable = self.root / "unavailable release"; self.release.rename(unavailable)
        cached = check("offline with fresh cache")
        assert cached["identity"]["manifest"]["source"] == "cache"
        cache = self.checkout / ".pentacle-deploy/releases-cache.json"
        cached_data = d.read_json(cache); cached_data["fetched_at"] = "2020-01-01T00:00:00+00:00"; atomic_json(cache, cached_data)
        check("offline with stale cache", {"source.latest": "warn"})
        cache.unlink()
        check("offline without cache", {"source.latest": "warn", "source.release": "warn"})
        unavailable.rename(self.release)
        (self.release / "releases/manifest.json").write_text("malformed")
        self.git("add", "releases/manifest.json", cwd=self.release)
        self.git("commit", "-qm", "Malformed fixture manifest", cwd=self.release)
        check("malformed manifest", {"source.latest": "warn", "source.release": "warn"})
        # Exercise the complete public command, not just the formatting helper,
        # against hostile file contents and subprocess output in both forms.
        markers = ["TOKEN_SEED", "UNKNOWN_KEY_SEED", "CONFIG_VALUE_SEED", "THROWN_SEED",
                   "PROVIDER_STDOUT_SEED", "PROVIDER_STDERR_SEED", "URL_QUERY_SEED", "OUTSIDE_DIRECTORY_SEED"]
        token = self.token.read_bytes(); provider = self.provider.read_bytes()
        self.token.write_text("TOKEN_SEED")
        self.provider.write_text("#!/bin/sh\necho PROVIDER_STDOUT_SEED\necho PROVIDER_STDERR_SEED >&2\nexit 1\n")
        profile = Path(json.loads(original_config)["profile"])
        original_profile = profile.read_bytes()
        for broken in (False, True):
            if broken:
                self.config.write_text("throw Error('THROWN_SEED')")
            else:
                data = json.loads(original_profile.decode().removeprefix("module.exports = ").strip().removesuffix(";"))
                data["UNKNOWN_KEY_SEED"] = "CONFIG_VALUE_SEED"
                profile.write_text("module.exports = " + json.dumps(data) + ";\n")
                assert d.config(self.checkout, self.config) is not None
            for json_output in (False, True):
                args = [self.python, self.checkout / "bin/pentacle", "doctor", "--config", self.config,
                        "--daemon-url", self.daemon_url + "/?URL_QUERY_SEED", "--web-url", self.web_url,
                        "--release-remote", self.release]
                if json_output:
                    args.append("--json")
                result = self.run(args, expected=None)
                assert result.returncode in {0, 1}
                import pwd
                for marker in [*markers, pwd.getpwuid(os.getuid()).pw_name, socket.gethostname()]:
                    assert marker not in result.stdout + result.stderr, "Doctor leaked a seeded or identity value"
        profile.write_bytes(original_profile)
        self.config.write_bytes(original_config); self.token.write_bytes(token); self.provider.write_bytes(provider)
        atomic_json(self.evidence / "install.json", {"status": "passed", "candidate": self.candidate, "faults": len(cases) - 1,
                    "live_reply": live_reply})

    def cleanup(self):
        errors = []
        if self.stream and "daemon" in self.active:
            try:
                self.client("close")
            except Exception:
                errors.append("conversation close failed")
        try:
            self.stop()
        except Exception:
            errors.append("process stop failed")
        remaining = 0
        if self.tmux.exists():
            result = d.run([self.tmux, "list-sessions", "-F", "#{session_name}"], env=self.env)
            remaining = len(result.stdout.splitlines()) if result.returncode == 0 else 0
            d.run([self.tmux, "kill-server"], env=self.env)
        alive = [child.pid for child in self.children if child.poll() is None]
        if alive:
            errors.append("owned processes remain")
        # Both directories were exclusively created with mkdtemp by this run.
        if not alive:
            shutil.rmtree(self.root)
            shutil.rmtree(self.socket_root)
        atomic_json(self.evidence / "cleanup.json", {"owned_processes": len(self.children), "remaining_processes": alive,
                    "sessions_before_teardown": remaining, "fixture_removed": not self.root.exists(),
                    "socket_removed": not self.socket_root.exists(), "service_units_touched": 0, "errors": errors})
        if errors:
            raise RuntimeError("Owned fixture cleanup failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["rehearsal", "diagnostic", "install"])
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--bundled-login", action="store_true", help="Keep a 2.0.0 token login through upgrade and rollback")
    args = parser.parse_args()
    if args.bundled_login and args.mode != "rehearsal":
        parser.error("--bundled-login requires rehearsal")
    journey = Journey(args.evidence)
    try:
        if args.mode == "install":
            journey.install()
        elif args.mode == "rehearsal":
            journey.rehearsal(bundled_login=args.bundled_login)
        else:
            journey.readme_setup()
            journey.readme_start()
            journey.verify_signed_in_web(journey.web_commit)
            journey.doctor(live=True)
        return 0
    except Exception as error:
        import traceback
        (journey.evidence / "failure-traceback.log").write_text(traceback.format_exc())
        atomic_json(journey.evidence / "failure.json", {"classification": "unclassified", "type": type(error).__name__, "message": str(error)})
        print("Journey failed; inspect the evidence directory.", file=sys.stderr)
        return 1
    finally:
        journey.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
