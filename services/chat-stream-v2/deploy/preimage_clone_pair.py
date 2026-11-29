"""DB preimage by APFS clonefile of both stores while the daemon is stopped.

Usage: preimage_clone_pair.py <dest-folder>
clonefile(2) only (no copy fallback), same volume, destination outside the live directory and not yet
existing, no -journal present, and lsof must prove no process holds any file. Reads no pages; prints a
receipt with sizes and each header's page count only.
"""
import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path

LIVE = Path.home() / ".local/share/pentacle-stream"
STORES = ("sessions.db", "sessions_archive.db")
LIBC = ctypes.CDLL("libc.dylib", use_errno=True)


def fail(message):
    raise SystemExit(f"STOP: {message}")


def header(path):
    with open(path, "rb") as f:
        head = f.read(100)
    if head[:16] != b"SQLite format 3\x00":
        fail(f"{path.name} clone header is not SQLite")
    size = int.from_bytes(head[16:18], "big")
    return {"page_size": 65536 if size == 1 else size, "page_count": int.from_bytes(head[28:32], "big"),
            "journal": {(1, 1): "rollback", (2, 2): "wal"}.get((head[18], head[19]), "other")}


def main():
    dest = Path(sys.argv[1]).absolute()
    if dest == LIVE or LIVE in dest.parents:
        fail("destination is inside the live directory")
    sources = []
    for store in STORES:
        if not (LIVE / store).exists():
            fail(f"{store} missing")
        if (LIVE / f"{store}-journal").exists():
            fail(f"{store}-journal present")
        sources += [LIVE / n for n in (store, f"{store}-wal", f"{store}-shm") if (LIVE / n).exists()]
    proc = subprocess.run(["/usr/sbin/lsof", "-t", "--", *map(str, sources)],
                          capture_output=True, text=True, timeout=30)
    if not (proc.returncode == 1 and not proc.stdout.strip() and not proc.stderr.strip()):
        fail(f"not quiescent (rc={proc.returncode}, pids={proc.stdout.split()}, err={proc.stderr.strip()[:120]!r})")
    dest.mkdir(parents=True, exist_ok=False)
    if os.stat(dest).st_dev != os.stat(LIVE).st_dev:
        fail("destination is on a different volume")
    receipt = {"live_dir": str(LIVE), "dest": str(dest), "files": [], "headers": {}}
    for src in sources:
        target = dest / src.name
        if LIBC.clonefile(str(src).encode(), str(target).encode(), 0) != 0:
            fail(f"clonefile {src.name}: errno {ctypes.get_errno()}")
        receipt["files"].append({"name": src.name, "bytes": os.stat(target).st_size,
                                 "source_bytes": os.stat(src).st_size})
    for store in STORES:
        receipt["headers"][store] = header(dest / store)
    print(json.dumps(receipt, indent=2))


main()
