"""Design review comments: one binding per review question, under a reserved asset id.

A binding is not an asset row. It lives in its own table, so older daemons and
clients never list, draw or write it, and no publish, delete or alias can reach it.
Its comments are ordinary `asset_comments` rows keyed by the binding, with the
pin's place in the `anchor` column. See docs/typed_question_cards.md.
"""

from __future__ import annotations

import json
import math
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

from .report_review import ReviewError

PREFIX = "design-review-"
PINS_MAX = 999
CLIENT_REF_MAX = 64
WHOLE = {"section_id": "design", "block_id": "whole", "excerpt": "Whole design"}
_PIN = re.compile(r"pin-([1-9][0-9]{0,2})")
_COUNT_TEXT = re.compile(r"[0-9]+ (?:comment|comments)")
_ANCHOR_KEYS = frozenset({"v", "view_id", "x", "y"})
_COLUMNS = ("comment_id", "host", "session_name", "asset_id", "section_id", "block_id", "run_index", "excerpt",
            "body", "author", "created_at", "updated_at", "resolved", "resolved_by", "resolved_at",
            "resolution_note", "parent_comment_id", "anchor")
SCOPE = "host=? AND session_name=? AND asset_id=?"


class DesignReviewError(ReviewError):
    """A refusal by its fixed wire name. Nothing was saved."""


def reserved(asset_id) -> bool:
    return isinstance(asset_id, str) and asset_id.strip().startswith(PREFIX)


def asset_id_for(question_id: str) -> str:
    return PREFIX + question_id


def card_design(question) -> dict | None:
    """The design a review question shows, or None for any other question."""
    envelope = (question or {}).get("envelope") if isinstance(question, dict) else None
    card = envelope.get("card") if isinstance(envelope, dict) else None
    if isinstance(card, dict) and card.get("kind") == "review" and isinstance(card.get("design"), dict):
        return card["design"]
    return None


def install(conn, comment_columns) -> None:
    if "anchor" not in comment_columns:
        conn.execute("ALTER TABLE asset_comments ADD COLUMN anchor TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS design_review_bindings (
        asset_id TEXT PRIMARY KEY, question_id TEXT NOT NULL UNIQUE, stream_id TEXT NOT NULL,
        host TEXT NOT NULL, session_name TEXT NOT NULL, project_id TEXT NOT NULL, design_id TEXT NOT NULL,
        revision_id TEXT NOT NULL, screens TEXT NOT NULL, pins INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, answered_at TEXT)""")
    # One receipt per add that carried a client_ref, kept after its comment is deleted, so a late
    # retry of an acknowledged add replays the first result and never inserts again (Contract 6).
    conn.execute("""CREATE TABLE IF NOT EXISTS design_review_receipts (
        asset_id TEXT NOT NULL, client_ref TEXT NOT NULL, comment TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY (asset_id, client_ref))""")


def _binding(row) -> dict | None:
    if row is None:
        return None
    return {**dict(row), "screens": json.loads(row["screens"])}


def get(conn, asset_id: str) -> dict | None:
    return _binding(conn.execute("SELECT * FROM design_review_bindings WHERE asset_id=?", (asset_id,)).fetchone())


def key(binding: dict) -> tuple[str, str, str]:
    return binding["host"], binding["session_name"], binding["asset_id"]


def proof(binding: dict, question_open: bool) -> dict:
    """What a client checks before it offers Comment."""
    return {"schema_version": 1, "question_id": binding["question_id"], "revision_id": binding["revision_id"],
            "open": bool(question_open and binding["answered_at"] is None)}


def bind(conn, question: dict, now: str) -> dict | None:
    """Create the question's binding if absent. None when no binding can exist."""
    design = card_design(question)
    question_id = str((question or {}).get("question_id") or "")
    if design is None or not question_id:
        return None
    asset_id = asset_id_for(question_id)
    existing = get(conn, asset_id)
    if existing is not None:
        return existing if existing["question_id"] == question_id else None
    # An ordinary row that already holds the id keeps it, and the review has no comment store.
    if conn.execute("SELECT 1 FROM assets WHERE asset_id=? LIMIT 1", (asset_id,)).fetchone():
        return None
    stream_id = str(question.get("producer_stream_id") or "")
    host, _, session_name = stream_id.partition(":")
    screens = [{k: screen[k] for k in ("view_id", "title", "w", "h")} for screen in design["screens"]]
    conn.execute("""INSERT INTO design_review_bindings (asset_id, question_id, stream_id, host, session_name,
        project_id, design_id, revision_id, screens, pins, created_at) VALUES (?,?,?,?,?,?,?,?,?,0,?)""",
                 (asset_id, question_id, stream_id, host, session_name, design["project_id"], design["design_id"],
                  design["revision_id"], json.dumps(screens, separators=(",", ":")), now))
    return get(conn, asset_id)


def comment(row) -> dict:
    record = {column: row[column] for column in _COLUMNS}
    record["resolved"] = bool(record["resolved"])
    record["anchor"] = json.loads(record["anchor"]) if record["anchor"] else None
    return record


def _row(conn, binding, comment_id):
    return conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM asset_comments WHERE comment_id=? AND {SCOPE}",
                        (comment_id, *key(binding))).fetchone()


def comments(conn, binding: dict, *, unresolved: bool = False) -> list[dict]:
    sql = f"SELECT {', '.join(_COLUMNS)} FROM asset_comments WHERE {SCOPE}"
    if unresolved:
        sql += " AND resolved=0"
    return [comment(row) for row in conn.execute(sql + " ORDER BY created_at ASC, comment_id ASC", key(binding))]


def _anchor(value, binding: dict) -> dict:
    if (not isinstance(value, dict) or set(value) != _ANCHOR_KEYS or type(value["v"]) is not int
            or value["v"] != 1 or not isinstance(value["view_id"], str)):
        raise DesignReviewError("design_anchor_invalid")
    for axis in ("x", "y"):
        number = value[axis]
        # Type and bounds before any float conversion: a JSON integer such as 10**400 is out of range,
        # not an overflow.
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise DesignReviewError("design_anchor_invalid")
        if (isinstance(number, float) and not math.isfinite(number)) or not 0 <= number <= 1:
            raise DesignReviewError("design_anchor_invalid")
    if value["view_id"] not in {screen["view_id"] for screen in binding["screens"]}:
        raise DesignReviewError("design_view_unknown")
    return {"v": 1, "view_id": value["view_id"], "x": value["x"], "y": value["y"]}


def _body(msg) -> str:
    body = str(msg.get("body") or "").strip()
    if not body:
        raise DesignReviewError("asset_invalid", message="comment body must be non-empty")
    return body


def add(conn, binding: dict, msg: dict, now: str) -> dict:
    """Add one comment: start a pin, add to a pin, or comment on the whole design."""
    body = _body(msg)
    ref = msg.get("client_ref")
    if ref is not None and (not isinstance(ref, str) or not 1 <= len(ref) <= CLIENT_REF_MAX):
        raise DesignReviewError("asset_invalid", message=f"client_ref must be 1 to {CLIENT_REF_MAX} characters")
    comment_id = str(uuid5(NAMESPACE_URL, f"{binding['asset_id']}\0{ref}")) if ref else str(uuid4())
    if ref and (receipt := conn.execute("SELECT comment FROM design_review_receipts WHERE asset_id=? AND client_ref=?",
                                        (binding["asset_id"], ref)).fetchone()) is not None:
        # The first result, even after that comment was deleted.
        return json.loads(receipt["comment"])
    block, sent = msg.get("block_id"), msg.get("anchor") is not None
    pin = _PIN.fullmatch(block) if isinstance(block, str) else None
    if block == "new":
        anchor = _anchor(msg.get("anchor"), binding)
        number = binding["pins"] + 1
        if number > PINS_MAX:
            raise DesignReviewError("design_pins_full")
        conn.execute("UPDATE design_review_bindings SET pins=? WHERE asset_id=?", (number, binding["asset_id"]))
        title = next(s["title"] for s in binding["screens"] if s["view_id"] == anchor["view_id"])
        place = {"section_id": anchor["view_id"], "block_id": f"pin-{number}", "excerpt": title,
                 "anchor": json.dumps(anchor, separators=(",", ":"))}
    elif block == "whole" and msg.get("section_id") in (None, "design") and not sent:
        place = {**WHOLE, "anchor": None}
    elif pin and not sent:
        first = conn.execute(f"""SELECT section_id, excerpt, anchor FROM asset_comments WHERE {SCOPE}
            AND block_id=? ORDER BY created_at ASC, comment_id ASC LIMIT 1""", (*key(binding), block)).fetchone()
        if first is None:
            raise DesignReviewError("design_pin_gone")
        place = {"section_id": first["section_id"], "block_id": block, "excerpt": first["excerpt"],
                 "anchor": first["anchor"]}
    else:
        raise DesignReviewError("design_anchor_invalid")
    conn.execute("""INSERT INTO asset_comments (comment_id, host, session_name, asset_id, section_id, block_id,
        run_index, excerpt, body, author, created_at, updated_at, resolved, anchor)
        VALUES (?,?,?,?,?,?,NULL,?,?,'operator',?,?,0,?)""",
                 (comment_id, *key(binding), place["section_id"], place["block_id"], place["excerpt"], body,
                  now, now, place["anchor"]))
    added = comment(_row(conn, binding, comment_id))
    if ref:
        conn.execute("INSERT INTO design_review_receipts (asset_id, client_ref, comment, created_at) VALUES (?,?,?,?)",
                     (binding["asset_id"], ref, json.dumps(added, separators=(",", ":")), now))
    return added


def _existing(conn, binding, comment_id):
    row = _row(conn, binding, str(comment_id or ""))
    if row is None:
        raise DesignReviewError("asset_not_found", asset_id=binding["asset_id"])
    return row


def edit(conn, binding: dict, msg: dict, now: str) -> dict:
    body = _body(msg)
    row = _existing(conn, binding, msg.get("comment_id"))
    conn.execute("UPDATE asset_comments SET body=?, updated_at=? WHERE comment_id=?", (body, now, row["comment_id"]))
    return comment(_row(conn, binding, row["comment_id"]))


def delete(conn, binding: dict, msg: dict) -> dict:
    row = _existing(conn, binding, msg.get("comment_id"))
    conn.execute("DELETE FROM asset_comments WHERE comment_id=?", (row["comment_id"],))
    return comment(row)


def resolve(conn, binding: dict, msg: dict, by: str, now: str) -> dict:
    row = _existing(conn, binding, msg.get("comment_id"))
    done = msg.get("resolved") is not False
    note = str(msg.get("note") or "").strip() or None
    conn.execute("""UPDATE asset_comments SET resolved=?, resolved_by=?, resolved_at=?, resolution_note=?,
        updated_at=? WHERE comment_id=?""",
                 (1 if done else 0, by if done else None, now if done else None, note if done else None, now,
                  row["comment_id"]))
    return comment(_row(conn, binding, row["comment_id"]))


def close(conn, binding: dict, now: str) -> dict:
    """Mark the binding closed once its question is no longer open. The question's own state is the
    record; this mark only repeats it, so it is set whenever a closed question's binding is touched."""
    conn.execute("UPDATE design_review_bindings SET answered_at=? WHERE asset_id=? AND answered_at IS NULL",
                 (now, binding["asset_id"]))
    return get(conn, binding["asset_id"])


def counted(conn, binding: dict, custom_text) -> tuple[str | None, int]:
    """The answer text with the stored count, when the text is exactly a number followed by
    `comment` or `comments`, otherwise None (kept as typed), and that count. Writes nothing: it runs
    inside the answer's acceptance, which holds the notification lock every comment write also needs."""
    count = conn.execute(f"SELECT COUNT(*) FROM asset_comments WHERE {SCOPE}", key(binding)).fetchone()[0]
    if not isinstance(custom_text, str) or not _COUNT_TEXT.fullmatch(custom_text):
        return None, count
    return f"{count} {'comment' if count == 1 else 'comments'}", count
