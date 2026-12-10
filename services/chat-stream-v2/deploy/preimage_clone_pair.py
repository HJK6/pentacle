"""DB preimage by APFS clonefile of both stores while the daemon is stopped.

Usage: preimage_clone_pair.py <dest-folder> <daemon --db path>
The live directory is the parent of the daemon's --db. clonefile(2) only (no copy fallback), same volume,
destination outside the live directory and not yet existing, no -journal present, and lsof must prove no
process holds any file. Reads no pages; prints a receipt with sizes and each header's page count only.
A failure after the destination exists leaves a FAILED file there holding the STOP text; success leaves
receipt.json, so a directory with neither is incomplete.
"""
import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

STORES = ("sessions.db", "sessions_archive.db")
LIBC = ctypes.CDLL("libc.dylib", use_errno=True)
WAIT_SECONDS = 30
POLL_SECONDS = 2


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


def store_files(live):
    sources = []
    for store in STORES:
        if not (live / store).is_file():
            fail(f"{store} missing")
        if (live / f"{store}-journal").exists():
            fail(f"{store}-journal present")
        sources += [live / n for n in (store, f"{store}-wal", f"{store}-shm") if (live / n).exists()]
    return sources


def inspect_holders(sources, timeout):
    # macOS lsof can return 1 with matches when another input file has no holder.
    proc = subprocess.run(["/usr/sbin/lsof", "-Fpc", "--", *map(str, sources)],
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode not in (0, 1) or proc.stderr.strip():
        fail(f"unable to check stopped stores (lsof exit {proc.returncode})")
    if proc.returncode == 1 and not proc.stdout.strip():
        return {}
    holders = {}
    pid = None
    for line in proc.stdout.splitlines():
        if line.startswith("p") and line[1:].isascii() and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("c") and pid is not None and line[1:]:
            holders[pid] = line[1:]
            pid = None
        elif not line.startswith("f"):
            fail("invalid lsof holder readback")
    if not holders or pid is not None:
        fail("incomplete lsof holder readback")
    return holders


def wait_for_stores(live):
    deadline = monotonic() + WAIT_SECONDS
    holders = {}
    while (remaining := deadline - monotonic()) > 0:
        try:
            holders = inspect_holders(store_files(live), remaining)
            if not holders and (remaining := deadline - monotonic()) > 0:
                # Inspect again at the clone boundary, including newly created sidecars.
                sources = store_files(live)
                holders = inspect_holders(sources, remaining)
                if not holders:
                    return sources
        except subprocess.TimeoutExpired:
            break
        sleep(min(POLL_SECONDS, max(0, deadline - monotonic())))
    if holders:
        names = ", ".join(f"{pid} ({name!r})" for pid, name in sorted(holders.items()))
        fail(f"stores still held after {WAIT_SECONDS}s: {names}")
    fail(f"could not prove stopped stores quiescent within {WAIT_SECONDS}s")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        fail("usage: preimage_clone_pair.py <dest-folder> <daemon --db path>")
    dest, db = map(Path, argv)
    if not db.is_absolute() or db.name != STORES[0]:
        fail(f"--db must be an absolute path to {STORES[0]}")
    live = db.parent.resolve()
    dest = dest.absolute()
    dest = dest.parent.resolve() / dest.name
    if dest == live or live in dest.parents:
        fail("destination is inside the live directory")
    if dest.exists() or dest.is_symlink():
        fail("destination already exists")
    sources = wait_for_stores(live)
    dest.mkdir(parents=True, exist_ok=False)
    try:
        clone(live, dest, sources)
    except BaseException as exc:
        message = str(exc) if isinstance(exc, SystemExit) else f"STOP: {type(exc).__name__}: {exc}"
        (dest / "FAILED").write_text(message + "\n")
        raise


def clone(live, dest, sources):
    if os.stat(dest).st_dev != os.stat(live).st_dev:
        fail("destination is on a different volume")
    receipt = {"live_dir": str(live), "dest": str(dest), "files": [], "headers": {}}
    for src in sources:
        target = dest / src.name
        if LIBC.clonefile(str(src).encode(), str(target).encode(), 0) != 0:
            fail(f"clonefile {src.name}: errno {ctypes.get_errno()}")
        receipt["files"].append({"name": src.name, "bytes": os.stat(target).st_size,
                                 "source_bytes": os.stat(src).st_size})
    for store in STORES:
        receipt["headers"][store] = header(dest / store)
    text = json.dumps(receipt, indent=2)
    (dest / "receipt.json").write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
