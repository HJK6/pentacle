#!/usr/bin/env python3
"""Read-only health scan of a Claude Code auto-memory folder.

Prints numbers only. It never writes, moves or deletes anything.

  python3 memory_scan.py MEMORY_DIR
  python3 memory_scan.py MEMORY_DIR --transcripts PROJECT_DIR

MEMORY_DIR holds MEMORY.md (the index) and one note per .md file.
PROJECT_DIR holds the session logs (*.jsonl) for the same project; with it,
the scan also counts which notes were opened again in later sessions (slow).
"""
import argparse
import collections
import datetime
import glob
import itertools
import json
import os
import re

LIMIT_BYTES = 25000   # Claude Code loads the first 200 lines or 25KB of MEMORY.md
LIMIT_LINES = 200
# Case-sensitive on purpose: words like "closed window" are often live notes.
CLOSED = re.compile(r"CLOSED|TORN DOWN|PAUSED|\bparked\b|\bfrozen\b")
STOP = set("the a an and or of to in for on is are was be with no not by at "
           "from it this that as owner only via use".split())


def words(text):
    return set(w for w in re.findall(r"[a-z0-9]+", text.lower())
               if w not in STOP and len(w) > 2)


def load_notes(mem):
    notes = {}
    for name in sorted(os.listdir(mem)):
        if name.endswith(".md") and name != "MEMORY.md":
            with open(os.path.join(mem, name)) as fh:
                notes[name] = fh.read()
    return notes


def file_date(path):
    st = os.stat(path)
    return datetime.date.fromtimestamp(getattr(st, "st_birthtime", st.st_mtime))


def scan(mem):
    notes = load_notes(mem)
    index = open(os.path.join(mem, "MEMORY.md")).read()
    size = len(index.encode())
    lines = index.count("\n")
    print("notes: %d" % len(notes))

    # 1. index size against the load limit
    today = datetime.date.today()
    week = sum((today - file_date(os.path.join(mem, n))).days < 7 for n in notes)
    per_line = size / max(1, lines)
    room = max(0, min(int((LIMIT_BYTES - size) / max(1, per_line)), LIMIT_LINES - lines))
    print("index: %d lines, %d bytes (limit %d lines / %d bytes)"
          % (lines, size, LIMIT_LINES, LIMIT_BYTES))
    print("  room left: about %d more notes; %d notes were added in the last 7 days"
          % (room, week))
    trimmed = sum(min(len(l), 120) + 1 for l in index.splitlines())
    print("  average line %d chars; trimmed to 120 chars the index would be about %d bytes"
          % (per_line, trimmed))

    # 2. types and writers
    types = collections.Counter(
        m.group(1) for t in notes.values()
        for m in [re.search(r"^\s*type:\s*(\w+)", t, re.M)] if m)
    print("types: %s" % dict(types))
    writers = set(re.findall(r"originSessionId:\s*(\S+)", "\n".join(notes.values())))
    print("distinct sessions that wrote notes (where recorded): %d" % len(writers))

    # 3. likely duplicates (same slug words, or very similar text)
    print("likely duplicate or overlapping pairs:")
    tok = {n: words(t) for n, t in notes.items()}
    slug = {n: words(n[:-3].replace("-", " ")) for n in notes}
    for a, b in itertools.combinations(notes, 2):
        body = len(tok[a] & tok[b]) / max(1, len(tok[a] | tok[b]))
        name = len(slug[a] & slug[b]) / max(1, len(slug[a] | slug[b]))
        if body > 0.38 or name >= 0.5:
            print("  %.2f text / %.2f name  %s  <->  %s" % (body, name, a, b))

    # 4. home-relative or absolute paths named in notes that do not exist here
    home = os.path.expanduser("~")
    path_re = re.compile(r"(~/[A-Za-z0-9_./-]+|" + re.escape(home) + r"/[A-Za-z0-9_./-]+)")
    dead = collections.defaultdict(list)
    total = 0
    for n, t in notes.items():
        for p in set(path_re.findall(t)):
            total += 1
            if not os.path.exists(os.path.expanduser(p.rstrip(".,;:)"))):
                dead[n].append(p)
    print("paths named in notes: %d; missing on this host: %d in %d notes"
          % (total, sum(len(v) for v in dead.values()), len(dead)))
    for n, ps in sorted(dead.items()):
        print("  %s: %d missing" % (n, len(ps)))

    # 5. index lines about closed or paused work
    closed = [l for l in index.splitlines() if CLOSED.search(l)]
    print("index lines that look closed, paused or parked (check by hand): %d" % len(closed))
    for l in closed:
        print("  " + l[:70])

    # 6. broken [[links]]
    names = set(n[:-3] for n in notes)
    links = [l for t in notes.values() for l in re.findall(r"\[\[([^\]]+)\]\]", t)]
    print("[[links]]: %d, broken: %d" % (len(links), sum(l not in names for l in links)))
    return notes


def scan_transcripts(mem, project, notes):
    # 7. which notes were opened again by a tool in past session logs
    pat = re.compile(re.escape(os.path.abspath(mem) + "/") + r"([A-Za-z0-9._-]+\.md)")
    read_in = collections.defaultdict(set)
    wrote_in = collections.defaultdict(set)
    logs = glob.glob(os.path.join(project, "*.jsonl"))
    for fp in logs:
        with open(fp, "rb") as fh:
            for line in fh:
                if b"/memory/" not in line or b'"tool_use"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("type") != "assistant":
                    continue
                for part in obj.get("message", {}).get("content") or []:
                    if not isinstance(part, dict) or part.get("type") != "tool_use":
                        continue
                    tool = part.get("name")
                    for n in set(pat.findall(json.dumps(part.get("input")))):
                        if n not in notes:
                            continue
                        cmd = (part.get("input") or {}).get("command", "")
                        if tool in ("Write", "Edit") or (
                                tool == "Bash" and re.search(r">\s*\S*" + re.escape(n), cmd)):
                            wrote_in[n].add(fp)
                        elif tool in ("Read", "Bash"):
                            read_in[n].add(fp)
    opened = set(read_in)
    other = [n for n in opened if read_in[n] - wrote_in.get(n, set())]
    print("session logs scanned: %d" % len(logs))
    print("notes opened again by a tool (Read or shell): %d of %d" % (len(opened), len(notes)))
    print("  opened in a session that did not write them: %d" % len(other))
    print("  never opened again: %d" % (len(notes) - len(opened)))
    top = sorted(read_in.items(), key=lambda kv: -len(kv[1]))[:5]
    for n, s in top:
        print("  most opened: %s (%d sessions)" % (n, len(s)))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("memory_dir", help="folder with MEMORY.md and note files")
    ap.add_argument("--transcripts", metavar="PROJECT_DIR",
                    help="folder with the project's session logs (*.jsonl)")
    args = ap.parse_args()
    notes = scan(args.memory_dir)
    if args.transcripts:
        scan_transcripts(args.memory_dir, args.transcripts, notes)


if __name__ == "__main__":
    main()
