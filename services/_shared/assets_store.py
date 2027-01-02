"""Durable store for session-scoped review assets."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import design_review
from . import report_review as review
from .asset_schema import (
    report_block_text,
    report_has_block,
    normalize_content_type,
    normalize_tags,
    validate_asset_payload,
)


def report_work_id(stream, asset, revision):
    return "report:" + json.dumps([stream, asset, revision], separators=(",", ":"))


def thread_report_work(db, sources, assignments=None, *, busy=False):
    """Open reviews and receipts for the exact bound publication, including earlier revisions."""
    assignments = assignments or {}

    def owned(key):
        origin, *publication = key
        return assignments.get((origin, report_work_id(*publication)), origin) in sources

    for origin in set(sources) | {key[0] for key in assignments}:
        for pending in db.execute("""SELECT stream_id,asset_id,revision FROM report_submits
                WHERE delivery='pending' AND json_extract(receipt,'$.origin_thread_id')=?""", (origin,)):
            key = (origin, *pending)
            if owned(key):
                yield key, False
        for row in db.execute("SELECT * FROM assets WHERE origin_thread_id=?", (origin,)):
            key = (origin, row["stream_id"], row["asset_id"], row["revision"])
            if not owned(key):
                continue
            if busy:
                yield key, False
                continue
            doc = review.document(row)
            if doc is None:
                if row["review_status"] == "pending_review":
                    yield key, True
                continue
            if db.execute("""SELECT 1 FROM report_submits WHERE delivery='pending'
                    AND stream_id=? AND asset_id=? AND revision=?
                    AND json_extract(receipt,'$.origin_thread_id') IS NULL LIMIT 1""", key[1:]).fetchone():
                yield key, False
                continue
            state = review.Review(db, row, doc).snapshot(True)
            if state["left"] or state["comments"] or any(state["unsent"].values()):
                yield key, False


def thread_report_facts(db, sources, assignments=None):
    """Why each report of these threads is still open. One publication can have several reasons.

    `card` marks a verdict that a consumed question card may already have settled. Only the question store knows."""
    assignments = assignments or {}

    def fact(origin, publication, kind, card=False, **more):
        stored = db.execute("SELECT title FROM assets WHERE stream_id=? AND asset_id=?", publication[:2]).fetchone()
        return dict(thread_id=origin, stream_id=publication[0], asset_id=publication[1], revision=publication[2],
                    title=stored and stored[0], kind=kind, card=card, **more)

    for origin in sorted(set(sources) | {key[0] for key in assignments}):
        sending = {tuple(row) for row in db.execute("""SELECT stream_id,asset_id,revision FROM report_submits
            WHERE delivery='pending' AND json_extract(receipt,'$.origin_thread_id')=?""", (origin,))}
        found = [fact(origin, key, "submitting") for key in sorted(sending)]
        for row in db.execute("SELECT * FROM assets WHERE origin_thread_id=?", (origin,)):
            key = (row["stream_id"], row["asset_id"], row["revision"])
            if key not in sending and db.execute("""SELECT 1 FROM report_submits WHERE delivery='pending'
                    AND stream_id=? AND asset_id=? AND revision=? LIMIT 1""", key).fetchone():
                found.append(fact(origin, key, "submitting"))
            doc = review.document(row)
            if doc is None:
                if row["review_status"] == "pending_review":
                    found.append(fact(origin, key, "verdict", card=True))
                    if any(entry["sent_revision"] is None and entry["author"] == "operator"
                           for entry in review.entries(db, review.row_key(row))):
                        found.append(fact(origin, key, "unsent"))
                continue
            state = review.Review(db, row, doc).snapshot(True)
            sent = [entry for comment in state["comments"] for entry in (comment, *comment["replies"])
                    if entry["sent_revision"] is not None]
            for kind, holds in (("verdict", state["left"]), ("comments", sent), ("unsent", any(state["unsent"].values()))):
                if holds:
                    # A comment is settled as a whole, with all its replies.
                    found.append(fact(origin, key, kind, **({"comments": [entry["comment_id"] for entry in state["comments"]
                        if entry in sent or any(reply in sent for reply in entry["replies"])]} if kind == "comments" else {})))
        for item in found:
            work = report_work_id(item["stream_id"], item["asset_id"], item["revision"])
            if assignments.get((origin, work), origin) in sources:
                yield item


DEFAULT_DB_PATH = Path.home() / ".local/share/pentacle-stream/assets.db"
DB_PATH_ENV = "PENTACLE_STREAM_ASSETS_DB"
REVIEW_STATUSES = frozenset({"pending_review", "changes_requested", "approved"})
SCHEMA_VERSION = 1

ASSET_COLUMNS = (
    "host",
    "session_name",
    "stream_id",
    "asset_id",
    "title",
    "content_type",
    "body",
    "tags",
    "producer",
    "origin_thread_id",
    "author_generation",
    "review_status",
    "read_at",
    "spec_id",
    "revision",
    "created_at",
    "updated_at",
)

COMMENT_COLUMNS = (
    "comment_id",
    "host",
    "session_name",
    "asset_id",
    "section_id",
    "block_id",
    "run_index",
    "excerpt",
    "body",
    "author",
    "created_at",
    "updated_at",
    "resolved",
    "resolved_by",
    "resolved_at",
    "resolution_note",
    "parent_comment_id",
)


class AssetStoreError(Exception):
    """Base for asset store errors."""


class AssetStoreUnhealthy(AssetStoreError):
    """Raised when ``PRAGMA integrity_check`` fails on store open."""


class AssetNotFound(AssetStoreError):
    """Raised when an asset lookup misses."""


class InvalidAsset(AssetStoreError):
    """Raised for invalid asset metadata."""


def normalize_asset_identity(value: object) -> str:
    """The stored text form of an asset identity component."""
    return str(value or "").strip()


def _default_path() -> str:
    return os.environ.get(DB_PATH_ENV) or str(DEFAULT_DB_PATH)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _row_to_dict(row: sqlite3.Row) -> dict:
    record = {column: row[column] for column in ASSET_COLUMNS}
    if record["origin_thread_id"] is None:
        del record["origin_thread_id"], record["author_generation"]
    tags_raw = record.get("tags")
    if tags_raw:
        decoded = json.loads(tags_raw)
        record["tags"] = decoded if isinstance(decoded, list) else []
    else:
        record["tags"] = []
    return record


def asset_metadata(record: dict) -> dict:
    return {
        "asset_id": record["asset_id"],
        "title": record["title"],
        "content_type": record["content_type"],
        "tags": list(record.get("tags") or []),
        "review_status": record.get("review_status") or "pending_review",
        "read": bool(record.get("read_at")),
        "read_at": record.get("read_at"),
        "spec_id": record.get("spec_id"),
        "producer": record.get("producer"),
        # Owner session of the row: the target an operator `asset.get` names.
        "stream_id": record.get("stream_id"),
        # Which publication of the row this is: 1 when first published, +1 on each publish.
        "revision": record.get("revision") or 1,
        "updated_at": record["updated_at"],
    }


def _comment_row_to_dict(row: sqlite3.Row, *, asset_body: str | None = None) -> dict:
    record = {column: row[column] for column in COMMENT_COLUMNS}
    record["resolved"] = bool(record.get("resolved"))
    if asset_body is not None:
        record["anchored"] = report_has_block(
            asset_body, str(record.get("section_id") or ""), str(record.get("block_id") or "")
        )
    return record


class AssetStore:
    """SQLite-backed review asset store."""

    DEFAULT_DB_PATH = DEFAULT_DB_PATH

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = str(path or _default_path())
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            integrity_rows = self._conn.execute("PRAGMA integrity_check").fetchall()
            integrity = [str(row[0]) for row in integrity_rows]
            if integrity != ["ok"]:
                try:
                    self._conn.close()
                finally:
                    self._closed = True
                raise AssetStoreUnhealthy(
                    f"sqlite integrity_check failed on {self.path}: {integrity!r}"
                )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS assets (
                    host TEXT NOT NULL,
                    session_name TEXT NOT NULL,
                    stream_id TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    body TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    producer TEXT NOT NULL,
                    read_at TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (host, session_name, asset_id)
                )
                """
            )
            columns = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(assets)").fetchall()
            }
            for column, ddl in (
                ("stream_id", "ALTER TABLE assets ADD COLUMN stream_id TEXT"),
                ("tags", "ALTER TABLE assets ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'"),
                ("producer", "ALTER TABLE assets ADD COLUMN producer TEXT NOT NULL DEFAULT ''"),
                (
                    "review_status",
                    "ALTER TABLE assets ADD COLUMN review_status TEXT NOT NULL DEFAULT 'pending_review'",
                ),
                ("read_at", "ALTER TABLE assets ADD COLUMN read_at TEXT"),
                ("spec_id", "ALTER TABLE assets ADD COLUMN spec_id TEXT"),
                ("revision", "ALTER TABLE assets ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"),
                ("origin_thread_id", "ALTER TABLE assets ADD COLUMN origin_thread_id TEXT"),
                ("author_generation", "ALTER TABLE assets ADD COLUMN author_generation TEXT"),
            ):
                if column not in columns:
                    self._conn.execute(ddl)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_session_updated "
                "ON assets(host, session_name, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_spec_updated "
                "ON assets(spec_id, updated_at DESC)"
            )
            # Bounded dashboard report windows (list_spec_window): an id range
            # under one spec, optionally for one producer, read in id order.
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_spec_asset "
                "ON assets(spec_id, asset_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_spec_producer_asset "
                "ON assets(spec_id, producer, asset_id)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS asset_comments (
                    comment_id TEXT NOT NULL PRIMARY KEY,
                    host TEXT NOT NULL,
                    session_name TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    block_id TEXT NOT NULL,
                    run_index INTEGER,
                    excerpt TEXT NOT NULL,
                    body TEXT NOT NULL,
                    author TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0,
                    resolved_by TEXT,
                    resolved_at TEXT,
                    resolution_note TEXT,
                    parent_comment_id TEXT
                )
                """
            )
            comment_columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(asset_comments)").fetchall()
            }
            review.install(self._conn, comment_columns)
            design_review.install(self._conn, comment_columns)
            self._conn.execute("""CREATE INDEX IF NOT EXISTS idx_assets_thread
                ON assets(origin_thread_id) WHERE origin_thread_id IS NOT NULL""")
            self._conn.execute("""CREATE INDEX IF NOT EXISTS idx_pending_report_thread
                ON report_submits(json_extract(receipt,'$.origin_thread_id')) WHERE delivery='pending'""")
            if "resolution_note" not in comment_columns:
                self._conn.execute("ALTER TABLE asset_comments ADD COLUMN resolution_note TEXT")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_asset_comments_asset "
                "ON asset_comments(host, session_name, asset_id, resolved, created_at)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS catalog_owner_transfers ("
                "audit_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
                "request_id TEXT NOT NULL, details TEXT NOT NULL)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS desk_comment_audit ("
                "audit_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
                "request_id TEXT NOT NULL, details TEXT NOT NULL)"
            )
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()

    def identity(self) -> dict[str, int | str | None]:
        """Return non-sensitive durable-store identity for split-brain checks."""
        if self.path == ":memory:":
            return {"path": self.path, "device": None, "inode": None, "schema_version": SCHEMA_VERSION}
        path = Path(self.path).expanduser().resolve(strict=False)
        stat = path.stat()
        return {
            "path": str(path),
            "device": stat.st_dev,
            "inode": stat.st_ino,
            "schema_version": SCHEMA_VERSION,
        }

    def publish_asset(
        self,
        *,
        host: str,
        session_name: str,
        stream_id: str,
        title: str,
        content_type: str,
        body: str,
        tags: list[str] | None = None,
        producer: str | None = None,
        origin_thread_id: str | None = None,
        author_generation: str | None = None,
        spec_id: str | None = None,
        asset_id: str | None = None,
        now: str | None = None,
    ) -> dict:
        if design_review.reserved(asset_id):
            raise design_review.DesignReviewError("asset_id_reserved")
        host = normalize_asset_identity(host)
        session_name = normalize_asset_identity(session_name)
        stream_id = normalize_asset_identity(stream_id)
        title = str(title or "").strip()
        producer = str(producer or stream_id or "asset.publish").strip()
        spec_id = normalize_asset_identity(spec_id) or None
        if not host:
            raise InvalidAsset("host must be non-empty")
        if not session_name:
            raise InvalidAsset("session_name must be non-empty")
        if not stream_id:
            raise InvalidAsset("stream_id must be non-empty")
        if not title:
            raise InvalidAsset("title must be non-empty")
        content_type = normalize_content_type(content_type)
        body = validate_asset_payload(content_type, body)
        new = review.document(dict(content_type=content_type, body=body))
        if new:
            if os.environ.get("PENTACLE_REPORT_SCHEMA_2", "1") != "1":
                raise review.ReviewError("report_schema_off")
            review.project(new)
        normalized_tags = normalize_tags(tags)
        aid = normalize_asset_identity(asset_id or uuid.uuid4())
        if not aid:
            raise InvalidAsset("asset_id must be non-empty")
        ts = now or _iso_now()
        tags_json = json.dumps(normalized_tags, ensure_ascii=False, separators=(",", ":"))
        with self._lock, self._conn:
            self._require_open()
            self._conn.execute("BEGIN IMMEDIATE")
            existing = None
            if spec_id:
                existing = self._conn.execute(
                    "SELECT * FROM assets WHERE spec_id=? AND asset_id=? ORDER BY updated_at DESC LIMIT 1",
                    (spec_id, aid),
                ).fetchone()
                if existing is not None:
                    host, session_name = existing["host"], existing["session_name"]
            predecessor = existing
            if predecessor is None:
                predecessor = self._conn.execute(
                    "SELECT * FROM assets WHERE host=? AND session_name=? AND asset_id=?",
                    (host, session_name, aid),
                ).fetchone()
                # Check the physical upsert target even on a spec miss. A v1
                # spec miss must still take the original insert path.
                if not spec_id or new:
                    existing = predecessor
            # Check the actual upsert target, including spec aliases. A new
            # publication cannot adopt an old row or change its original author.
            if origin_thread_id is not None or author_generation is not None:
                if (not origin_thread_id or not author_generation or content_type != "report"
                        or producer != stream_id or stream_id != f"{host}:{session_name}"):
                    raise InvalidAsset("invalid thread report author")
            if predecessor is not None and (predecessor["origin_thread_id"] != origin_thread_id
                                            or predecessor["author_generation"] != author_generation):
                raise InvalidAsset("immutable thread report binding")
            old = review.document(predecessor)
            if old:
                review.check_changes(old, new)
            created_at = existing["created_at"] if existing is not None else ts
            self._conn.execute(
                """
                INSERT INTO assets (
                    host, session_name, stream_id, asset_id, title, content_type,
                    body, tags, producer, review_status, read_at, spec_id, revision, created_at, updated_at,
                    origin_thread_id, author_generation
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(host, session_name, asset_id) DO UPDATE SET
                    revision = assets.revision + 1,
                    title = excluded.title,
                    content_type = excluded.content_type,
                    body = excluded.body,
                    tags = excluded.tags,
                    review_status = excluded.review_status,
                    read_at = excluded.read_at,
                    updated_at = excluded.updated_at
                """,
                (
                    host,
                    session_name,
                    stream_id,
                    aid,
                    title,
                    content_type,
                    body,
                    tags_json,
                    producer,
                    "pending_review",
                    None,
                    spec_id,
                    created_at,
                    ts,
                    origin_thread_id,
                    author_generation,
                ),
            )
            record = self._get_locked(host, session_name, aid)
            key = (host, session_name, aid)
            if old:
                review.carry(self._conn, key, old, new)
            elif existing is not None:
                self._conn.execute(f"DELETE FROM asset_comments WHERE {review.SCOPE}", key)
            if new:
                review.Review(self._conn, record, new).save()
            return record

    def thread_close_cards(self, sources, *, busy, assignments=None):
        """Return required consumed cards, or None when review or delivery still blocks close."""
        cards = []
        with self._lock:
            for key, needs_card in thread_report_work(self._conn, sources, assignments, busy=busy):
                if not needs_card:
                    return None
                cards.append(key)
        return cards

    def thread_report_facts(self, sources, assignments=None):
        with self._lock:
            return list(thread_report_facts(self._conn, sources, assignments))

    def review_snapshot(self, record, operator):
        with self._lock:
            return review.Review(self._conn, record, review.document(record)).snapshot(operator)

    def review_comments(self, record, operator, unresolved):
        with self._lock:
            rows = review.entries(self._conn, review.row_key(record))
            resolved = {r["comment_id"] for r in rows if r["resolved"]}
            return [r for r in rows if (operator or r["sent_revision"] is not None)
                    and (not unresolved or (r["parent_comment_id"] or r["comment_id"]) not in resolved)]

    def review_write(self, record, actor, msg, question, *, home_answer_actor=None, desk=None):
        if design_review.reserved(record.get("asset_id")):
            raise design_review.DesignReviewError("asset_id_reserved")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._get_locked(*review.row_key(record))
            if not current or current["revision"] != record["revision"]:
                raise review.ReviewError("report_stale")
            if actor == "operator":
                review.check_revision(current, msg)
            doc = review.document(current)
            if desk:
                return self._desk_comment(current, doc, actor, msg, desk)
            if not doc and current.get("origin_thread_id") and actor != "operator":
                # A submitted V1 comment has the same author, parent and resolution rules.
                return review.Review(self._conn, current, json.loads(current["body"])).comment(msg, actor, _iso_now())
            state = review.Review(self._conn, current, doc)
            if msg["type"] == "asset.review.submit":
                return state.submit(msg, question, home_answer_actor=home_answer_actor)
            if msg["type"] == "asset.section.accept":
                result = state.accept(msg.get("section_id"), msg.get("accepted"))
            else:
                result = state.comment(msg, actor, _iso_now())
            state.save()
            return result

    def _desk_comment(self, record, doc, actor, msg, desk):
        """One front desk reply or resolution and its audit row, in the caller's transaction."""
        state = review.Review(self._conn, record, doc or json.loads(record["body"]))
        now = _iso_now()
        before = self._conn.total_changes
        result = state.comment(msg, actor, now, resolve_once=True)
        if self._conn.total_changes == before:
            return result  # A replayed reply wrote nothing.
        if doc:
            state.save()
        details = {"actor": {key: desk[key] for key in ("kind", "identity", "generation")},
                   "reason": desk["reason"], "verb": msg["type"], "stream_id": record["stream_id"],
                   "asset_id": record["asset_id"], "revision": record["revision"],
                   "comment_id": result["comment"]["comment_id"]}
        self._conn.execute(
            "INSERT INTO desk_comment_audit (audit_id, created_at, request_id, details) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), now, desk["request_id"], json.dumps(details, sort_keys=True)))
        return result

    def submit_bound_review(self, record, status):
        """Commit one standalone schema-1 decision and its existing outbox receipt together."""
        if design_review.reserved(record.get("asset_id")):
            raise design_review.DesignReviewError("asset_id_reserved")
        if status not in {"approved", "changes_requested"}:
            raise InvalidAsset("review requires approved or changes_requested")
        key = review.row_key(record)
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._get_locked(*key)
            if (not current or not current.get("origin_thread_id") or review.document(current)
                    or any(current[k] != record[k] for k in ("origin_thread_id", "author_generation", "revision"))):
                raise review.ReviewError("report_stale")
            if current["review_status"] != "pending_review":
                raise review.ReviewError("report_already_reviewed")
            self._conn.execute(f"UPDATE assets SET review_status=?, updated_at=? WHERE {review.SCOPE}",
                               (status, _iso_now(), *key))
            count = 0
            if status == "changes_requested":
                count = self._conn.execute(f"""UPDATE asset_comments SET sent_revision=?
                    WHERE {review.SCOPE} AND resolved=0""", (record["revision"], *key)).rowcount
            result = dict(submit_id=str(uuid.uuid4()), revision=record["revision"], outcome=status, left=0)
            receipt = dict(result=result, stream_id=record["stream_id"], asset_id=record["asset_id"],
                           origin_thread_id=record["origin_thread_id"], author_generation=record["author_generation"],
                           standalone=True, unresolved=count)
            self._conn.execute("""INSERT INTO report_submits
                (submit_id,stream_id,asset_id,revision,receipt,delivery) VALUES (?,?,?,?,?,'pending')""",
                (result["submit_id"], record["stream_id"], key[2], record["revision"], json.dumps(receipt)))
            return self._get_locked(*key), receipt

    def submit_replay(self, msg):
        with self._lock:
            row = self._conn.execute("SELECT * FROM report_submits WHERE submit_id=?", (msg["submit_id"],)).fetchone()
            if row is None:
                return None
            if (row["question_id"] is None or type(msg.get("expected_revision")) is not int
                    or msg["expected_revision"] != row["revision"]
                    or any(msg.get(k) != row[k] for k in ("stream_id", "asset_id", "question_id"))):
                raise review.ReviewError("submit_id_conflict")
            return json.loads(row["receipt"])

    def pending_submit(self, submit_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT receipt FROM report_submits WHERE submit_id=? AND delivery='pending'",
                (submit_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def pending_submits(self, record=None):
        sql = "SELECT receipt FROM report_submits WHERE delivery='pending'"
        args = ()
        if record:
            sql += " AND stream_id=? AND asset_id=?"
            args = (record["stream_id"], record["asset_id"])
        with self._lock:
            return [json.loads(r[0]) for r in self._conn.execute(sql + " ORDER BY rowid", args)]

    def finish_submit(self, submit_id, status):
        with self._lock, self._conn:
            self._conn.execute("UPDATE report_submits SET delivery=? WHERE submit_id=? AND delivery='pending'",
                               (status, submit_id))

    def submit_pending(self, submit_id):
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM report_submits WHERE submit_id=? AND delivery='pending'",
                (submit_id,)).fetchone() is not None

    def submit_delivery(self, submit_id):
        with self._lock:
            row = self._conn.execute("SELECT delivery FROM report_submits WHERE submit_id=?", (submit_id,)).fetchone()
            return row[0] if row else None

    def record_submit_failure(self, submit_id):
        with self._lock, self._conn:
            self._conn.execute("""UPDATE report_submits SET failures=failures+1,
                                 delivery=CASE WHEN failures+1 >= 3 THEN 'failed' ELSE 'pending' END
                                 WHERE submit_id=? AND delivery='pending'""", (submit_id,))
            return not self.submit_pending(submit_id)

    def guard_answer(self, report, *, accepted_home_question=None):
        # Called after notification validation on its worker. Never enter the
        # notification store while holding the asset store lock.
        with self._lock:
            current = self._get_locked(*report["stream_id"].split(":", 1), report["asset_id"])
            if not current or current["revision"] != report["revision"]:
                raise review.ReviewError("report_stale")
            if review.document(current):
                pending = next((r for r in self.pending_submits(current)
                                if not r["result"]["left"] and r["result"]["revision"] == current["revision"]
                                and not (accepted_home_question is not None and r.get("home_answer_actor")
                                         and r["question_id"] == accepted_home_question)), None)
                if pending or any(self.review_snapshot(current, True)["unsent"].values()):
                    raise review.ReviewError("report_unsent_pending", pending=pending)

    def mutate_dashboard_catalog(self, *, spec_id: str, asset_id: str, edit: Any) -> tuple[dict, dict]:
        """One serialized read/edit/write, preserving the catalog's asset and
        immutable package metadata. Caller admission belongs to the handler."""
        with self._lock:
            records = [r for r in self.find_assets_by_id(asset_id) if r.get("spec_id") == spec_id]
            if len(records) != 1:
                raise AssetNotFound(asset_id)
            record = records[0]
            catalog = json.loads(record["body"])
            outcome = edit(catalog)
            if not outcome.get("changed"):
                return record, outcome
            updated = self.publish_asset(**{key:record[key] for key in (
                "host", "session_name", "stream_id", "asset_id", "title", "content_type", "tags", "producer", "spec_id")},
                body=json.dumps(catalog, ensure_ascii=False))
            return updated, outcome

    def transfer_catalog_owner(self, *, spec_id: str, expected_owner: str,
                               target_stream_id: str, target_generation: str,
                               actor: dict, reason: str, request_id: str) -> tuple[dict, dict, dict]:
        """Move one catalog and its comments with an audit in the same transaction.

        Caller/target seat admission belongs to the handler. The expected owner
        is checked here against the row being moved, never a prior snapshot.
        """
        with self._lock, self._conn:
            self._require_open()
            rows = self._conn.execute(
                "SELECT * FROM assets WHERE spec_id = ? AND asset_id = ?",
                (spec_id, "dashboard-catalog"),
            ).fetchall()
            if not rows:
                raise AssetNotFound("dashboard-catalog")
            if len(rows) != 1:
                raise ValueError("dashboard_catalog_ambiguous")
            before = _row_to_dict(rows[0])
            if before["content_type"] != "dashboard-catalog":
                raise InvalidAsset("configured catalog has the wrong content type")
            old_owner = f'{before["host"]}:{before["session_name"]}'
            if old_owner != expected_owner:
                raise ValueError("dashboard_owner_mismatch")
            outcome = {"old_owner": old_owner, "new_owner": target_stream_id,
                       "target_generation": target_generation, "unchanged": old_owner == target_stream_id,
                       "audit_id": None}
            if outcome["unchanged"]:
                return before, before, outcome
            host, name = target_stream_id.split(":", 1)
            if self._get_locked(host, name, "dashboard-catalog") is not None:
                raise ValueError("dashboard_owner_collision")
            timestamp, audit_id = _iso_now(), str(uuid.uuid4())
            self._conn.execute(
                "UPDATE assets SET host = ?, session_name = ?, stream_id = ?, updated_at = ? "
                "WHERE host = ? AND session_name = ? AND asset_id = ?",
                (host, name, target_stream_id, timestamp, before["host"], before["session_name"], "dashboard-catalog"),
            )
            self._conn.execute(
                "UPDATE asset_comments SET host = ?, session_name = ? "
                "WHERE host = ? AND session_name = ? AND asset_id = ?",
                (host, name, before["host"], before["session_name"], "dashboard-catalog"),
            )
            details = {"actor": actor, "reason": reason, "spec_id": spec_id,
                       "asset_id": "dashboard-catalog", "old_owner": old_owner,
                       "new_owner": target_stream_id, "target_generation": target_generation,
                       "body_sha256": hashlib.sha256(before["body"].encode("utf-8")).hexdigest()}
            self._conn.execute(
                "INSERT INTO catalog_owner_transfers (audit_id, created_at, request_id, details) VALUES (?, ?, ?, ?)",
                (audit_id, timestamp, request_id, json.dumps(details, sort_keys=True)),
            )
            outcome["audit_id"] = audit_id
            return before, self._get_locked(host, name, "dashboard-catalog"), outcome

    def list_assets(
        self,
        *,
        host: str,
        session_name: str,
        limit: int | None = None,
    ) -> list[dict]:
        if limit is not None and int(limit) < 0:
            raise ValueError(f"limit must be >= 0 or None; got {limit}")
        cols = ", ".join(ASSET_COLUMNS)
        sql = (
            f"SELECT {cols} FROM assets "
            "WHERE host = ? AND session_name = ? "
            "ORDER BY updated_at DESC, asset_id DESC"
        )
        params: list[Any] = [host, session_name]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            self._require_open()
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [_row_to_dict(row) for row in rows]

    def list_assets_for_sessions(self, sessions: list[tuple[str, str]]) -> list[dict]:
        """`list_assets` of each (host, session_name) in one read, sessions in stream id order."""
        cols = ", ".join(ASSET_COLUMNS)
        sql = (
            f"SELECT {cols} FROM assets WHERE (host, session_name) IN "
            "(SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)) "
            "ORDER BY host || ':' || session_name, updated_at DESC, asset_id DESC"
        )
        with self._lock:
            self._require_open()
            rows = self._conn.execute(sql, (json.dumps(sessions),)).fetchall()
        return [_row_to_dict(row) for row in rows]

    def list_by_spec_id(self, spec_id: str, *, limit: int | None = None) -> list[dict]:
        spec_id = str(spec_id or "").strip()
        if not spec_id:
            raise InvalidAsset("spec_id must be non-empty")
        if limit is not None and int(limit) < 0:
            raise ValueError(f"limit must be >= 0 or None; got {limit}")
        cols = ", ".join(ASSET_COLUMNS)
        sql = (
            f"SELECT {cols} FROM assets "
            "WHERE spec_id = ? "
            "ORDER BY updated_at DESC, asset_id DESC"
        )
        params: list[Any] = [spec_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            self._require_open()
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [_row_to_dict(row) for row in rows]

    def list_spec_window(
        self,
        spec_id: str,
        *,
        limit: int,
        asset_id_prefix: str | None = None,
        producer: str | None = None,
    ) -> list[dict]:
        """At most `limit` rows of one spec, newest asset_id first (byte order),
        restricted to a literal id prefix and/or an exact producer. Served by
        idx_assets_spec_asset / idx_assets_spec_producer_asset, so the scan
        stops after `limit` matching rows instead of reading the namespace."""
        sql, params = self._spec_window_query(
            spec_id, limit=limit, asset_id_prefix=asset_id_prefix, producer=producer
        )
        with self._lock:
            self._require_open()
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_dict(row) for row in rows]

    @staticmethod
    def _spec_window_query(
        spec_id: str,
        *,
        limit: int,
        asset_id_prefix: str | None = None,
        producer: str | None = None,
    ) -> tuple[str, tuple[Any, ...]]:
        spec_id = str(spec_id or "").strip()
        if not spec_id:
            raise InvalidAsset("spec_id must be non-empty")
        if int(limit) < 1:
            raise ValueError(f"limit must be >= 1; got {limit}")
        cols = ", ".join(ASSET_COLUMNS)
        clauses = ["spec_id = ?"]
        params: list[Any] = [spec_id]
        # The index is named, not left to the planner: SQLite 3.53 serves the
        # producer filter from idx_assets_spec_asset and reads every other
        # producer's rows in the range before LIMIT applies.
        index = "idx_assets_spec_asset"
        if producer is not None:
            clauses.append("producer = ?")
            params.append(producer)
            index = "idx_assets_spec_producer_asset"
        if asset_id_prefix:
            # Half-open id range [prefix, prefix with its last character
            # incremented): exactly the ids that start with the prefix.
            upper = asset_id_prefix[:-1] + chr(ord(asset_id_prefix[-1]) + 1)
            clauses.append("asset_id >= ? AND asset_id < ?")
            params.extend([asset_id_prefix, upper])
        sql = (
            f"SELECT {cols} FROM assets INDEXED BY {index} WHERE {' AND '.join(clauses)} "
            "ORDER BY asset_id DESC LIMIT ?"
        )
        params.append(int(limit))
        return sql, tuple(params)

    def list_all_assets(self, *, limit: int | None = None) -> list[dict]:
        if limit is not None and int(limit) < 0:
            raise ValueError(f"limit must be >= 0 or None; got {limit}")
        cols = ", ".join(ASSET_COLUMNS)
        sql = f"SELECT {cols} FROM assets ORDER BY updated_at DESC, asset_id DESC"
        params: tuple[Any, ...] = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (int(limit),)
        with self._lock:
            self._require_open()
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_dict(row) for row in rows]

    def find_assets_by_id(self, asset_id: str) -> list[dict]:
        cols = ", ".join(ASSET_COLUMNS)
        with self._lock:
            self._require_open()
            rows = self._conn.execute(
                f"SELECT {cols} FROM assets WHERE asset_id = ? ORDER BY updated_at DESC",
                (str(asset_id or ""),),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]


    def get_asset(self, *, host: str, session_name: str, asset_id: str) -> dict:
        with self._lock:
            self._require_open()
            record = self._get_locked(host, session_name, asset_id)
        if record is None:
            raise AssetNotFound(asset_id)
        return record


    def set_review_status(
        self,
        *,
        host: str,
        session_name: str,
        asset_id: str,
        review_status: str,
        now: str | None = None,
    ) -> dict:
        if design_review.reserved(asset_id):
            raise design_review.DesignReviewError("asset_id_reserved")
        if review_status not in REVIEW_STATUSES:
            raise InvalidAsset("review_status must be one of: " + ", ".join(sorted(REVIEW_STATUSES)))
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            record = self._get_locked(host, session_name, asset_id)
            if record is None:
                raise AssetNotFound(asset_id)
            self._conn.execute(
                """
                UPDATE assets
                SET review_status = ?, updated_at = ?
                WHERE host = ? AND session_name = ? AND asset_id = ?
                """,
                (review_status, ts, host, session_name, asset_id),
            )
            self._conn.commit()
            return self._get_locked(host, session_name, asset_id)

    def set_read(
        self,
        *,
        host: str,
        session_name: str,
        asset_id: str,
        read: bool,
        now: str | None = None,
    ) -> dict:
        if not isinstance(read, bool):
            raise InvalidAsset("read must be a boolean")
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            record = self._get_locked(host, session_name, asset_id)
            if record is None:
                raise AssetNotFound(asset_id)
            self._conn.execute(
                """
                UPDATE assets
                SET read_at = ?, updated_at = ?
                WHERE host = ? AND session_name = ? AND asset_id = ?
                """,
                (ts if read else None, ts, host, session_name, asset_id),
            )
            self._conn.commit()
            return self._get_locked(host, session_name, asset_id)

    def add_comment(
        self,
        *,
        host: str,
        session_name: str,
        asset_id: str,
        section_id: str,
        block_id: str,
        body: str,
        author: str,
        run_index: int | None = None,
        excerpt: str | None = None,
        parent_comment_id: str | None = None,
        comment_id: str | None = None,
        now: str | None = None,
    ) -> dict:
        section_id = str(section_id or "").strip()
        block_id = str(block_id or "").strip()
        body = str(body or "").strip()
        author = str(author or "").strip()
        if not section_id:
            raise InvalidAsset("section_id must be non-empty")
        if not block_id:
            raise InvalidAsset("block_id must be non-empty")
        if not body:
            raise InvalidAsset("comment body must be non-empty")
        if not author:
            raise InvalidAsset("comment author must be non-empty")
        if run_index is not None and int(run_index) < 0:
            raise InvalidAsset("run_index must be >= 0 when present")
        cid = str(comment_id or uuid.uuid4()).strip()
        if not cid:
            raise InvalidAsset("comment_id must be non-empty")
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            asset = self._get_locked(host, session_name, asset_id)
            if asset is None:
                raise AssetNotFound(asset_id)
            snapshot = excerpt
            if snapshot is None and asset.get("content_type") == "report":
                snapshot = report_block_text(asset.get("body") or "", section_id, block_id)
            snapshot = str(snapshot or "").strip()
            if not snapshot:
                raise InvalidAsset("excerpt must be non-empty for an unknown block")
            self._conn.execute(
                """
                INSERT INTO asset_comments (
                    comment_id, host, session_name, asset_id, section_id, block_id,
                    run_index, excerpt, body, author, created_at, updated_at,
                    resolved, resolved_by, resolved_at, parent_comment_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, ?)
                """,
                (
                    cid,
                    host,
                    session_name,
                    asset_id,
                    section_id,
                    block_id,
                    int(run_index) if run_index is not None else None,
                    snapshot,
                    body,
                    author,
                    ts,
                    ts,
                    parent_comment_id,
                ),
            )
            self._conn.commit()
            row = self._get_comment_locked(cid)
        return _comment_row_to_dict(row, asset_body=asset.get("body") if asset else None)

    def edit_comment(
        self,
        *,
        comment_id: str,
        body: str,
        host: str | None = None,
        session_name: str | None = None,
        asset_id: str | None = None,
        now: str | None = None,
    ) -> dict:
        body = str(body or "").strip()
        if not body:
            raise InvalidAsset("comment body must be non-empty")
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            row = self._get_comment_locked(comment_id)
            if row is None:
                raise AssetNotFound(comment_id)
            self._require_comment_scope(row, host, session_name, asset_id)
            self._conn.execute(
                "UPDATE asset_comments SET body = ?, updated_at = ? WHERE comment_id = ?",
                (body, ts, comment_id),
            )
            self._conn.commit()
            row = self._get_comment_locked(comment_id)
            asset = self._get_locked(row["host"], row["session_name"], row["asset_id"])
        return _comment_row_to_dict(row, asset_body=asset.get("body") if asset else None)

    def delete_comment(
        self,
        *,
        comment_id: str,
        host: str | None = None,
        session_name: str | None = None,
        asset_id: str | None = None,
    ) -> dict:
        with self._lock:
            self._require_open()
            row = self._get_comment_locked(comment_id)
            if row is None:
                raise AssetNotFound(comment_id)
            self._require_comment_scope(row, host, session_name, asset_id)
            self._conn.execute("DELETE FROM asset_comments WHERE comment_id = ?", (comment_id,))
            self._conn.commit()
        return _comment_row_to_dict(row)

    def delete_asset(self, *, host: str, session_name: str, asset_id: str) -> dict:
        """Delete an asset and all of its comments. Returns the deleted record."""
        if design_review.reserved(asset_id):
            raise design_review.DesignReviewError("asset_id_reserved")
        with self._lock:
            self._require_open()
            record = self._get_locked(host, session_name, asset_id)
            if record is None:
                raise AssetNotFound(asset_id)
            self._conn.execute(f"DELETE FROM report_reviews WHERE {review.SCOPE}", (host, session_name, asset_id))
            self._conn.execute(
                "DELETE FROM asset_comments WHERE host = ? AND session_name = ? AND asset_id = ?",
                (host, session_name, asset_id),
            )
            self._conn.execute(
                "DELETE FROM assets WHERE host = ? AND session_name = ? AND asset_id = ?",
                (host, session_name, asset_id),
            )
            self._conn.commit()
        return record

    def resolve_comment(
        self,
        *,
        comment_id: str,
        resolved: bool = True,
        resolved_by: str | None = None,
        resolution_note: str | None = None,
        host: str | None = None,
        session_name: str | None = None,
        asset_id: str | None = None,
        now: str | None = None,
    ) -> dict:
        ts = now or _iso_now()
        with self._lock:
            self._require_open()
            row = self._get_comment_locked(comment_id)
            if row is None:
                raise AssetNotFound(comment_id)
            self._require_comment_scope(row, host, session_name, asset_id)
            self._conn.execute(
                """
                UPDATE asset_comments
                SET resolved = ?, resolved_by = ?, resolved_at = ?, resolution_note = ?, updated_at = ?
                WHERE comment_id = ?
                """,
                (
                    1 if resolved else 0,
                    str(resolved_by or "").strip() or None if resolved else None,
                    ts if resolved else None,
                    str(resolution_note or "").strip() or None if resolved else None,
                    ts,
                    comment_id,
                ),
            )
            self._conn.commit()
            row = self._get_comment_locked(comment_id)
            asset = self._get_locked(row["host"], row["session_name"], row["asset_id"])
        return _comment_row_to_dict(row, asset_body=asset.get("body") if asset else None)

    def list_comments(
        self,
        *,
        host: str,
        session_name: str,
        asset_id: str,
        unresolved_only: bool = False,
    ) -> list[dict]:
        with self._lock:
            self._require_open()
            asset = self._get_locked(host, session_name, asset_id)
            if asset is None:
                raise AssetNotFound(asset_id)
            sql = (
                "SELECT "
                + ", ".join(COMMENT_COLUMNS)
                + " FROM asset_comments WHERE host = ? AND session_name = ? AND asset_id = ?"
            )
            params: list[Any] = [host, session_name, asset_id]
            if unresolved_only:
                sql += " AND resolved = 0"
            sql += " ORDER BY created_at ASC, comment_id ASC"
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [_comment_row_to_dict(row, asset_body=asset.get("body")) for row in rows]

    # -- design review bindings (design_review.py) ----------------------------

    def design_binding(self, *, asset_id: str) -> dict | None:
        with self._lock:
            self._require_open()
            return design_review.get(self._conn, asset_id)

    def bind_design_review(self, *, question: dict) -> dict | None:
        """The question's binding, created if absent; None when it cannot exist."""
        with self._lock, self._conn:
            self._require_open()
            self._conn.execute("BEGIN IMMEDIATE")
            return design_review.bind(self._conn, question, _iso_now())

    def design_comments(self, *, asset_id: str, unresolved_only: bool = False) -> list[dict]:
        with self._lock:
            self._require_open()
            binding = design_review.get(self._conn, asset_id)
            if binding is None:
                raise design_review.DesignReviewError("design_review_unavailable")
            return design_review.comments(self._conn, binding, unresolved=unresolved_only)

    def design_comment(self, *, asset_id: str, verb: str, msg: dict, by: str = "operator") -> dict:
        """One comment write. Every write but resolve is refused once the answer is recorded."""
        with self._lock, self._conn:
            self._require_open()
            self._conn.execute("BEGIN IMMEDIATE")
            binding = design_review.get(self._conn, asset_id)
            if binding is None:
                raise design_review.DesignReviewError("design_review_unavailable")
            if verb == "asset.comment.resolve":
                return design_review.resolve(self._conn, binding, msg, by, _iso_now())
            if binding["answered_at"] is not None:
                raise design_review.DesignReviewError("design_review_closed")
            if verb == "asset.comment.add":
                return design_review.add(self._conn, binding, msg, _iso_now())
            if verb == "asset.comment.edit":
                return design_review.edit(self._conn, binding, msg, _iso_now())
            return design_review.delete(self._conn, binding, msg)

    def design_answered(self, *, question_id: str, custom_text: object) -> tuple[str | None, int] | None:
        """The stored count for the review's answer. Reads only: the answer is recorded first."""
        with self._lock:
            self._require_open()
            binding = design_review.get(self._conn, design_review.asset_id_for(question_id))
            if binding is None:
                return None
            return design_review.counted(self._conn, binding, custom_text)

    def close_design_review(self, *, asset_id: str) -> dict | None:
        """Repeat a closed question's state on its binding; idempotent."""
        with self._lock, self._conn:
            self._require_open()
            self._conn.execute("BEGIN IMMEDIATE")
            binding = design_review.get(self._conn, asset_id)
            return design_review.close(self._conn, binding, _iso_now()) if binding else None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._conn.close()
            self._closed = True

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("asset store is closed")

    def _get_locked(self, host: str, session_name: str, asset_id: str) -> dict | None:
        cols = ", ".join(ASSET_COLUMNS)
        row = self._conn.execute(
            f"SELECT {cols} FROM assets WHERE host = ? AND session_name = ? AND asset_id = ?",
            (host, session_name, asset_id),
        ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def _get_by_asset_id_and_specs_locked(
        self, asset_id: str, spec_ids: list[str]
    ) -> dict | None:
        cleaned = [str(spec_id).strip() for spec_id in spec_ids if str(spec_id).strip()]
        if not cleaned:
            return None
        cols = ", ".join(ASSET_COLUMNS)
        placeholders = ", ".join("?" for _ in cleaned)
        row = self._conn.execute(
            f"""
            SELECT {cols} FROM assets
            WHERE asset_id = ? AND spec_id IN ({placeholders})
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (asset_id, *cleaned),
        ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def _get_comment_locked(self, comment_id: str) -> sqlite3.Row | None:
        cols = ", ".join(COMMENT_COLUMNS)
        return self._conn.execute(
            f"SELECT {cols} FROM asset_comments WHERE comment_id = ?",
            (comment_id,),
        ).fetchone()

    def _require_comment_scope(
        self,
        row: sqlite3.Row,
        host: str | None,
        session_name: str | None,
        asset_id: str | None,
    ) -> None:
        if host is not None and row["host"] != host:
            raise AssetNotFound(row["comment_id"])
        if session_name is not None and row["session_name"] != session_name:
            raise AssetNotFound(row["comment_id"])
        if asset_id is not None and row["asset_id"] != asset_id:
            raise AssetNotFound(row["comment_id"])


def open_store(path: str | os.PathLike[str] | None = None) -> AssetStore:
    return AssetStore(path)
