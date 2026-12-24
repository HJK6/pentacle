"""Claude seat PreToolUse hook: refuse searches rooted at / or home and plutil reads that overwrite; else fail open."""
import json, os, shlex, sys
from pathlib import Path

TOOLS, PREFIXES = {"find", "bfs", "grep", "ugrep", "rg"}, {
    "sudo", "env", "xargs", "command", "nice", "time",
    "do", "then", "else", "!", "{", "if", "elif", "while", "until"}  # a command follows these too
VALUED = {"-e", "-f", "--regexp", "--file"}
SEARCH = ("Refused: a search rooted at / or the home folder stalls this host. "
          "Use `mdfind -name <name>`, or search a named folder.")
PLUTIL = ("Refused: `plutil -extract KEY FORMAT FILE` overwrites the file. "
          "Print it with `plutil -extract KEY json -o - FILE`, or read the file with Python plistlib. "
          "The format raw prints plain values only.")


def extra_roots(home):  # optional host-local exact roots, one absolute path per line; any bad line drops the file
    try:
        with open(os.path.join(home, ".config", "pentacle-stream", "search-guard-roots"), encoding="utf-8") as f:
            paths = [s for s in map(str.strip, f) if s and not s.startswith("#")]
    except (OSError, ValueError):
        return set()
    return {p.rstrip("/") + t for p in paths for t in ("", "/")} - {""} if all(p.startswith("/") for p in paths) else set()


def before_redirection(args):
    cut = next((i for i, a in enumerate(args) if a and set(a) <= set("<>&")), len(args))
    return args[:cut - (0 < cut < len(args) and args[cut - 1].isdigit())]


def plutil_overwrites(args):  # swift, objc and stdin write a new file; raw prints; -o and -e name another output
    if args[:1] != ["-extract"] or args[2:3] not in (["json"], ["xml1"], ["binary1"]): return False
    options = args[3:args.index("--", 3) if "--" in args[3:] else len(args)]
    return not {"-o", "-e"}.intersection(options) and before_redirection(args[3:]) != ["-"]


def refusal(command, home):  # the message for a refused command, or None
    roots = {"/", "~", "~/", "$HOME", "$HOME/", "${HOME}", "${HOME}/", home, home + "/"} | extra_roots(home)
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace, lexer.whitespace_split = " \t\r", True  # a newline outside quotes separates commands
    segment = []
    for token in [*lexer, ";"]:
        if "$(" in token:  # a quoted command substitution: look inside it; quoted backticks are mostly Markdown
            try: inner = refusal(token.replace("$(", " ( "), home)
            except ValueError: inner = None
            if inner: return inner
        if not token or not (set(token) <= set("();|&\n") or token in ("<(", ">(")):
            segment.append(token); continue
        while segment and (segment[0] in PREFIXES or segment[0].startswith("-") or "=" in segment[0]):
            segment.pop(0)
        tool, args = (segment[0].rsplit("/", 1)[-1], segment[1:]) if segment else ("", [])
        if tool in {"find", "bfs"}:  # roots are the leading operands, after -H/-L/-P
            while args and args[0] in ("-H", "-L", "-P"): args.pop(0)
            if roots.intersection(args[:next((i for i, a in enumerate(args) if a.startswith(("-", "(", "!"))), len(args))]):
                return SEARCH
        elif tool == "plutil" and plutil_overwrites(args):
            return PLUTIL
        elif tool in TOOLS:  # the search root is the last operand; the pattern comes first unless -e/-f gives it
            args = before_redirection(args)
            valued = VALUED | ({"-d", "--max-depth"} if tool == "rg" else set())  # grep's -d takes an ACTION, not a depth
            plain = [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] not in valued)]
            explicit = any(a in VALUED or a.startswith(("--regexp=", "--file=")) for a in args)
            if tool == "rg" and "--files" in args and roots.intersection(plain): return SEARCH  # no pattern: all are paths
            if len(plain) >= (1 if explicit else 2) and plain[-1] in roots: return SEARCH
        segment = []
    return None


try:
    home = (os.environ.get("HOME") or str(Path.home())).rstrip("/") or "/"
    blocked = refusal(json.load(sys.stdin)["tool_input"]["command"], home)
except Exception:  # unparseable input or quoting: the command runs
    blocked = None
if blocked:
    print(blocked, file=sys.stderr)
    sys.exit(2)
