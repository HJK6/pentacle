"""Read sealed direct-tell receipt exports by content hash and exact row key."""

from functools import lru_cache
from hashlib import sha256
from itertools import islice
import json
import logging
from math import isfinite
from stat import S_ISREG
from pathlib import Path
import re

DIRECTORY = "direct-tell-receipt-sources"
CURSOR = "direct_tell_archive_replay"
DIGEST = re.compile(r"[0-9a-f]{64}")
log = logging.getLogger(__name__)


def directory(conn):
    main = next((file for _, name, file in conn.execute("PRAGMA database_list") if name == "main"), "")
    return Path(main).parent / DIRECTORY if main else None


@lru_cache(maxsize=8)
def _load(path, digest, identity):
    try:
        content = path.read_bytes()
        if sha256(content).hexdigest() != digest:
            raise ValueError("receipt archive hash mismatch")
        document = json.loads(content)
        records = {}
        for row in document["rows"]:
            rowid, tell_id = row["filing_rowid"], row["tell_id"]
            key = rowid, tell_id
            if (type(rowid) is not int or rowid <= 0 or not isinstance(tell_id, str) or not tell_id
                    or not isinstance(row["reply"], str) or type(row["created_at"]) not in {int, float}
                    or not isfinite(row["created_at"]) or key in records):
                raise ValueError("invalid or repeated receipt key")
            records[key] = {**row, "receipt_source": {"sha256": digest, "rowid": rowid, "tell_id": tell_id}}
        return records
    except (OSError, ValueError, TypeError, KeyError):
        log.warning("Direct tell receipt archive %s is unavailable or invalid", digest)
        return {}


def _records(home, digest):
    if home is None or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        return {}
    path = home / (digest + ".json")
    if path.is_symlink():
        return {}
    try:
        stat = path.stat()
    except OSError:
        return {}
    if not S_ISREG(stat.st_mode):
        return {}
    return _load(path, digest, (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size))


def resolve(conn, pointer, tell_id):
    if not isinstance(pointer, dict) or pointer.get("tell_id") != tell_id:
        return None
    rowid = pointer.get("rowid")
    if type(rowid) is not int or rowid <= 0:
        return None
    return _records(directory(conn), pointer.get("sha256")).get((rowid, tell_id))


def next_page(conn, limit):
    home = directory(conn)
    if home is None:
        return None
    files = sorted(home.glob("*.json"))
    if not files:
        return None
    cursors = {digest: (position, json.loads(state or "{}")) for digest, position, state in conn.execute(
        """SELECT subject_id,position,reply_state FROM v2_thread_filing_state
            WHERE source=? AND subject_stream=''""", (CURSOR,))}
    for path in files:
        digest = path.stem
        position, state = cursors.get(digest, (0, {}))
        if state.get("complete"):
            continue
        records = _records(home, digest)
        if position < len(records):
            page = list(islice(records.values(), position, position + limit))
            end = position + len(page)
            return digest, end, page, end == len(records)
    return None
