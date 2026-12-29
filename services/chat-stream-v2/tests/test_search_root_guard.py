"""The seat guard refuses whole-disk and home searches and the overwriting plutil form; the Claude seat launch carries it."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import launch
from provider_accounts import Binding

GUARD = Path(__file__).resolve().parents[1] / "tools" / "search_root_guard.py"
REFUSE = ["find / -name x", "rg foo ~", "grep -r x {home}/", "sudo find / -name x -type f", "cd /tmp && ugrep -r x /",
          "find {home} -name x", "rg foo $HOME", 'grep -r x "${{HOME}}/"', "bfs / -name x", "env LC_ALL=C grep -r x /",
          "ls | xargs -0 rg foo {home}", "/usr/bin/find / -maxdepth 0 2>/dev/null", "echo $(find ~ -name x)",
          "rg -g '*.py' foo ~", "grep -rn -e foo /", "bash -c 'true' && rg \"it's\" ~", "cd x\nfind / -name y",
          "rg foo / 2>/dev/null", "find -L / -name x", "for d in a b; do find / -name $d; done", "for d in a\ndo find ~ -name x\ndone",
          "if true; then rg foo ~; else ls; fi", "if true; then ls; else sudo grep -r x /; fi", "! find / -name x",
          "{{ find / -name x; }}", "while read d; do nice bfs /; done",
          "if find / -name x; then ls; fi", "while grep -r x /; do ls; done", 'x="$(find / -name y)"']
ALLOW = ["rg foo {home}/work/x", "find . -name x", "grep x file", "mdfind -name x", "find {home}/work -name x", "rg foo",
         "cat log | grep /", "grep -r / src", "rg -e / src", "ls /", "git grep foo", 'echo "find / -name x"', "cd / && ls",
         "find {home}x -name y", "xargs rg foo < list", "rg foo src\nls ~", "grep -r x src\ncd / && ls",
         "find . -path /", "find src -newer ~", "find . -name x -exec ls / \\;", "grep -C 2 -rn {home} docs",
         "grep -rn --exclude-dir .git {home} .", "grep -m 5 -rn '$HOME' src", "grep -A 3 -r / src",
         "grep -r --exclude-dir node_modules / src", "rg -t py / src", "rg -g '*.py' / src",
         "for d in a b; do find . -name $d; done", "if true; then rg foo src; else ls /; fi", "! grep -q x file", "{{ ls ~; }}",
         "for word in find / grep ~; do echo $word; done", "echo do find /", "echo then rg foo ~", "test ! find -a /",
         "if grep -q x file; then echo y; else echo n; fi", "if [ -d / ]; then ls /; fi", "for f in $(git ls-files); do grep -n x \"$f\"; done",
         'x="$(find . -name y)"', 'echo "$(ls /) $((1 + 2))"', "rg 'foo$(' src", "diff <(ls /) <(ls ~)",
         "agent-orch tell x 'A seat ran `find / -name y` today'"]
# The command that replaced a live service file: a plain read, with the plutil form that writes back.
OVERWROTE = ("ls ~/Library/LaunchAgents/ | grep -i pentacle | head -20; for f in ~/Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist; "
             'do /usr/bin/plutil -extract EnvironmentVariables.PENTACLE_MACHINES_FILE raw "$f" 2>&1; '
             """/usr/bin/plutil -extract ProgramArguments json "$f" 2>&1 | tr ',' '\\n' | head; done""")
PLUTIL_REFUSE = [OVERWROTE, "plutil -extract K json f.plist", "plutil -extract K xml1 f.plist", "plutil -extract K binary1 f.plist",
                 "/usr/bin/plutil -extract K json f.plist", "sudo plutil -extract K json f.plist", "plutil -extract K json f.plist > out.json",
                 "plutil -extract K json -r f.plist 2>/dev/null", "plutil -extract K json -expect array a.plist b.plist",
                 "plutil -extract K json -- f.plist -o -", "ls *.plist | xargs plutil -extract K json", "plutil -extract K json - f.plist",
                 'x="$(plutil -extract K json "$f")"', "x=$(plutil -extract K json f.plist)", 'echo "$(plutil -extract K json f.plist)" | jq .',
                 'jq . <<< "$(plutil -extract K json f.plist)"',
                 "jq . <(plutil -extract K json f.plist)", "diff <(plutil -extract K json a.plist) <(plutil -extract K json b.plist)",
                 "tee >(plutil -extract K json f.plist)", "if plutil -extract K json f.plist >/dev/null 2>&1; then echo yes; fi",
                 "if ! plutil -extract K json f.plist; then echo no; fi", "if true; then ls; elif plutil -extract K json f.plist; then ls; fi",
                 "while plutil -extract K json f.plist; do sleep 1; done", "until plutil -extract K json f.plist; do sleep 1; done"]
PLUTIL_ALLOW = [OVERWROTE.replace('json "$f"', 'json -o - "$f"'), "plutil -extract K json -o - f.plist", "plutil -extract K json -o out.json f.plist",
                "plutil -extract K json f.plist -o -", "plutil -extract K json 2>/dev/null -o - -- f.plist", "plutil -extract K json -e json f.plist",
                "plutil -extract K raw f.plist", "plutil -extract K raw -n f.plist", 'echo "plutil -extract K json f.plist"',
                "echo plutil -extract K json f.plist", "plutil -p f.plist", "plutil -lint f.plist", "plutil f.plist", "plutil",
                "plutil -convert json f.plist", "plutil -insert K -string x f.plist", "plutil -extract", "plutil -extract K",
                "plutil -extract K swift f.plist", "plutil -extract K objc f.plist", "cat f.plist | plutil -extract K json -",
                "plutil -extract K json - 2>/dev/null < f.plist", "plutil -extract K json 'f.plist",
                'x="$(plutil -extract K json -o - "$f")"', "jq . <(plutil -extract K json -o - f.plist)", "agent-orch tell x 'Never run `plutil -extract K json f.plist` here'",
                'git commit -m "Never run \\`plutil -extract K json f.plist\\` here"',
                "if plutil -extract K raw f.plist >/dev/null 2>&1; then echo yes; fi",
                "cat > note.md <<'EOF'\n`plutil -extract KEY json FILE` overwrites the file.\nEOF"]
# The optional host-local roots file: absent, two kinds of garbage (each must be ignored whole), and a good one.
ROOTS_FILES = {"missing": None, "binary": b"\xff\xfe\x00garbage", "relative": b"# extra\nfixture-root\n{extra}\n",
               "good": b"\n# extra\n{extra}/\n"}


def run_guard(stdin, home):
    env = {"PATH": "/usr/bin:/bin", "HOME": home}
    return subprocess.run([sys.executable, str(GUARD)], input=stdin, env=env, text=True, capture_output=True, timeout=10)


def make_home(tmp_path, roots_file):
    home, extra = tmp_path / "fixture-home", tmp_path / "extra-root"
    if roots_file is not None:
        (home / ".config" / "pentacle-stream").mkdir(parents=True)
        (home / ".config" / "pentacle-stream" / "search-guard-roots").write_bytes(roots_file.replace(b"{extra}", str(extra).encode()))
    return str(home), str(extra)


def bash_call(command):
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})


@pytest.mark.parametrize("state", ROOTS_FILES)
@pytest.mark.parametrize("expected,command", [(2, c) for c in REFUSE] + [(0, c) for c in ALLOW])
def test_guard_refuses_only_whole_disk_or_home_roots(tmp_path, expected, command, state):
    home, _ = make_home(tmp_path, ROOTS_FILES[state])
    result = run_guard(bash_call(command.format(home=home)), home)
    assert result.returncode == expected, (command, result.stderr)
    if expected == 2:
        assert "mdfind -name" in result.stderr and "named folder" in result.stderr


@pytest.mark.parametrize("expected,command", [(2, c) for c in PLUTIL_REFUSE] + [(0, c) for c in PLUTIL_ALLOW])
def test_guard_refuses_only_the_plutil_form_that_overwrites_its_file(tmp_path, expected, command):
    result = run_guard(bash_call(command), str(tmp_path))
    assert result.returncode == expected, (command, result.stderr)
    if expected == 2:
        assert all(text in result.stderr for text in ("overwrites the file", "`plutil -extract KEY json -o - FILE`", "plistlib", "plain values only"))
        assert "mdfind" not in result.stderr


@pytest.mark.parametrize("state", ROOTS_FILES)
@pytest.mark.parametrize("command", ["find {extra} -name x", "rg foo {extra}/", "find {extra}/sub -name x"])
def test_host_roots_file_adds_exact_roots_only(tmp_path, state, command):
    home, extra = make_home(tmp_path, ROOTS_FILES[state])
    expected = 2 if state == "good" and "/sub" not in command else 0
    assert run_guard(bash_call(command.format(extra=extra)), home).returncode == expected, (state, command)


# rg --files takes no pattern, so every operand is a path; rg's -d/--max-depth take a value, grep's -d an ACTION.
@pytest.mark.parametrize("expected,command", [(2, "rg --files ~"), (2, "rg --files /"), (2, "rg --files ~ --max-depth 0"),
    (2, "rg --files {extra}"), (2, "rg foo ~ --max-depth 0"), (2, "rg foo ~ -d 1"), (0, "rg --files {home}/sub"),
    (0, "rg --files"), (0, "rg foo ~/sub"), (0, "rg --files-with-matches / src"), (0, "grep -r foo ~ -d skip")])
def test_rg_file_listing_refuses_only_roots(tmp_path, expected, command):
    home, extra = make_home(tmp_path, ROOTS_FILES["good"])
    assert run_guard(bash_call(command.format(home=home, extra=extra)), home).returncode == expected, command


@pytest.mark.parametrize("stdin", ["not json", "[]", bash_call("rg 'unterminated ~"), json.dumps({"tool_input": None})])
def test_guard_fails_open_on_bad_input(tmp_path, stdin):
    assert run_guard(stdin, str(tmp_path)).returncode == 0


def test_claude_seat_launch_carries_the_guard_hook(tmp_path):
    account = Binding("claude", "primary", "host-a", str(tmp_path / "named"), "login-a", "browser", "/bin/echo", "fixture", "macos")
    machine = launch.local_machine("host-a", cwd=str(tmp_path), claude_bin="/bin/echo")
    plan = launch.build_launch(machine, provider="claude", tmux_session="guarded", launch_model="fixture-model",
        launch_effort="high", account_binding=account)
    argv = shlex.split(shlex.split(plan.command)[-1])
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["autoMemoryEnabled"] is False and settings["forceLoginMethod"] == "claudeai"
    entry, = [e for e in settings["hooks"]["PreToolUse"] if e["matcher"] == "Bash"]
    (hook,) = entry["hooks"]
    assert entry["matcher"] == "Bash" and hook["type"] == "command" and 0 < hook["timeout"] <= 10
    assert str(GUARD) in hook["command"] and os.path.isabs(shlex.split(hook["command"])[-1])

    def hook_exit(command, stdin):
        return subprocess.run(["/bin/sh", "-c", command], input=stdin, env={"HOME": str(tmp_path)}, text=True,
                              capture_output=True, timeout=10).returncode
    assert (hook_exit(hook["command"], bash_call("find / -maxdepth 0")), hook_exit(hook["command"], bash_call("find . -name x"))) == (2, 0)
    # A moved or rolled-back checkout must never block every Bash call.
    assert hook_exit(hook["command"].replace(str(GUARD), str(tmp_path / "gone" / "guard.py")), bash_call("ls")) != 2
