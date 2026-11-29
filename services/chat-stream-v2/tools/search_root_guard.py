"""Claude seat PreToolUse hook: refuse find/bfs/grep/ugrep/rg rooted at / or home; fail open on anything else."""
import json, os, shlex, sys
from pathlib import Path

TOOLS, GREPS = {"find", "bfs", "grep", "ugrep", "rg"}, {"grep", "ugrep", "rg"}
PREFIXES, SEPARATORS = {"sudo", "env", "xargs", "command", "nice", "time"}, {"&&", "||", ";", "|", "&", "(", ")"}
VALUED = {"-e", "-f", "--regexp", "--file"}


def refused(command, home):
    roots = {"/", "~", "~/", "$HOME", "$HOME/", "${HOME}", "${HOME}/", home, home + "/"}
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    segment = []
    for token in [*lexer, ";"]:
        if token not in SEPARATORS:
            segment.append(token); continue
        while segment and (segment[0] in PREFIXES or segment[0].startswith("-") or "=" in segment[0]):
            segment.pop(0)
        tool, args = (segment[0].rsplit("/", 1)[-1], segment[1:]) if segment else ("", [])
        if tool in TOOLS:
            explicit = tool not in GREPS or any(a in VALUED or a.startswith(("--regexp=", "--file=")) for a in args)
            plain = [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] not in VALUED)]
            if roots.intersection(plain[0 if explicit else 1:]): return True
        segment = []
    return False


try:
    home = (os.environ.get("HOME") or str(Path.home())).rstrip("/") or "/"
    blocked = refused(json.load(sys.stdin)["tool_input"]["command"], home)
except Exception:  # unparseable input or quoting: the command runs
    blocked = False
if blocked:
    print("Refused: a search rooted at / or the home folder stalls this host. "
          "Use `mdfind -name <name>`, or search a named folder.", file=sys.stderr)
    sys.exit(2)
