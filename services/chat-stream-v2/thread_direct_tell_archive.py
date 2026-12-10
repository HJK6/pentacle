"""Read sealed direct-tell receipt exports by content hash and exact row key."""

from dataclasses import dataclass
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
SEND_CURSOR = "direct_send_archive_replay"
SEND_DIRECTORY = "send-replay"
SEND_FORMAT = "direct_send_replay_keys_v1"
DIGEST = re.compile(r"[0-9a-f]{64}")
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Page:
    cursor: str
    digest: str
    position: int
    rows: list
    complete: bool


@dataclass(frozen=True)
class SendKey:
    category: str
    recipient: str
    request_id: str
    receipt_id: str
    receipt_rowid: int
    delivery_id: str

    @property
    def key(self):
        return self.recipient, self.request_id, self.receipt_id, self.receipt_rowid


def directory(conn):
    main = next((file for _, name, file in conn.execute("PRAGMA database_list") if name == "main"), "")
    return Path(main).parent / DIRECTORY if main else None


@lru_cache(maxsize=8)
def _load(path, digest, identity, kind):
    try:
        content = path.read_bytes()
        if sha256(content).hexdigest() != digest:
            raise ValueError("receipt archive hash mismatch")
        document = json.loads(content)
        if kind == SEND_CURSOR:
            return _send_keys(document)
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
        log.warning("Direct input receipt archive %s is unavailable or invalid", digest)
        return {}


def _send_keys(document):
    if document["format"] != SEND_FORMAT:
        raise ValueError("unrecognized send replay format")
    records = {}
    for item in document["keys"]:
        value = SendKey(item["class"], item["to_stream_id"], item["request_id"], item["receipt_id"],
                        item["receipt_rowid"], item["delivery_id"])
        if (value.category not in {"operator_send", "compact_self_input"} or type(value.receipt_rowid) is not int
                or value.receipt_rowid <= 0 or any(not isinstance(field, str) or not field for field in (
                    value.recipient, value.request_id, value.receipt_id, value.delivery_id)) or value.key in records):
            raise ValueError("invalid or repeated send replay key")
        records[value.key] = value
    return records


def _records(home, digest, kind=CURSOR):
    if home is None or home.is_symlink() or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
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
    return _load(path, digest, (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size), kind)


def resolve(conn, pointer, tell_id):
    if not isinstance(pointer, dict) or pointer.get("tell_id") != tell_id:
        return None
    rowid = pointer.get("rowid")
    if type(rowid) is not int or rowid <= 0:
        return None
    return _records(directory(conn), pointer.get("sha256")).get((rowid, tell_id))


def send_key(conn, digest, key):
    home = directory(conn)
    return _records(home / SEND_DIRECTORY if home else None, digest, SEND_CURSOR).get(key)


def send_manifest_status(conn, saved_digests):
    home = directory(conn)
    home = home / SEND_DIRECTORY if home is not None else None
    installed = {path.stem for path in home.glob("*.json")} if home is not None and not home.is_symlink() else set()
    known = installed | set(saved_digests)
    return bool(known), {digest: "send_replay_manifest_unavailable" for digest in sorted(known)
                         if not _records(home, digest, SEND_CURSOR)}


def _next_page(conn, home, cursor, limit):
    if home.is_symlink():
        return None
    files = sorted(home.glob("*.json"))
    if not files:
        return None
    cursors = {digest: (position, json.loads(state or "{}")) for digest, position, state in conn.execute(
        """SELECT subject_id,position,reply_state FROM v2_thread_filing_state
            WHERE source=? AND subject_stream=''""", (cursor,))}
    for path in files:
        digest = path.stem
        position, state = cursors.get(digest, (0, {}))
        if state.get("complete"):
            continue
        records = _records(home, digest, cursor)
        if position < len(records):
            page = list(islice(records.values(), position, position + limit))
            end = position + len(page)
            return Page(cursor, digest, end, page, end == len(records))
    return None


def next_page(conn, limit):
    home = directory(conn)
    if home is None:
        return None
    return _next_page(conn, home, CURSOR, limit) or _next_page(conn, home / SEND_DIRECTORY, SEND_CURSOR, limit)
