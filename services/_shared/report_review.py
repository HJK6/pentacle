"""Version 2 report presentation and review rules for the asset store."""

from copy import deepcopy
import json
from uuid import uuid4

from .asset_schema import AssetBodyTooLarge, _block_text, _runs_text, validate_asset_payload


class ReviewError(ValueError):
    def __init__(self, code, **fields):
        super().__init__(code)
        self.fields = fields


def document(record):
    if record and record["content_type"] == "report":
        body = json.loads(record["body"])
        if isinstance(body, dict) and body.get("schema_version") == 2:
            return body
    return None


def outline(doc):
    return [{"id": "intro", "title": doc["title"], "blocks": doc.get("intro", [])}, *doc["sections"]]


def legacy_block(block):
    kind = block["type"]
    if kind in ("para", "list", "callout"):
        return block
    converted = {"id": block["id"], "type": "table"}
    if "section_id" in block:
        converted["section_id"] = block["section_id"]
    if kind == "change":
        parts = [block.get("label"), block.get("from"), "→" if "from" in block else None, block["to"]]
        return dict(converted, type="para", runs=[" ".join(filter(None, parts))])
    if kind == "table":
        def cell(value):
            if value is None:
                return []
            if isinstance(value, list):
                return value
            return [value["text"] if isinstance(value, dict) else str(value)]

        columns = block["columns"]
        rows = [[cell(v) for v in row] for row in block["rows"]]
    elif kind == "facts":
        columns = ["Item", "Value"]
        rows = [[[r["label"]], r["runs"]] for r in block["rows"]]
    elif kind == "stats":
        columns = ["Measure", "Value", "Change"]
        rows = [[[i["label"]], [i["value"]], [i["delta"]] if "delta" in i else []] for i in block["items"]]
    elif block["kind"] == "line":
        columns = [block["title"], *(s["name"] for s in block["series"])]
        rows = [[[label], *([str(s["values"][i])] for s in block["series"])]
                for i, label in enumerate(block["labels"])]
    else:
        columns = [block["title"], block.get("unit", "Value")]
        rows = [[[r["label"]], [str(r["value"])]] for r in block.get("rows", block.get("parts"))]
    return dict(converted, columns=columns, rows=rows)


def project(doc):
    sections = outline(doc)
    if doc.get("intro"):
        sections[0]["title"] = "Overview"
    else:
        sections.pop(0)
    legacy = dict(schema_version=1, title=doc["title"], sections=[
        dict(id=s["id"], title=s["title"], status="reference", blocks=list(map(legacy_block, s["blocks"])))
        for s in sections])
    try:
        return validate_asset_payload("report", legacy)
    except AssetBodyTooLarge:
        raise ReviewError("report_projection_too_large") from None


def _chip_defaults(value):
    if isinstance(value, list):
        for child in value:
            _chip_defaults(child)
    elif isinstance(value, dict):
        if value.get("type") == "chip" or "chip" in value:
            value["type"] = "chip"
            if value.get("variant") is None:
                value["variant"] = ("status" if value.get("status") is not None else
                                    "typed" if value.get("kind") is not None else "plain")
        for child in value.values():
            _chip_defaults(child)


def comparison(section):
    """Fill display defaults on a copy. Publication round trips keep omitted fields."""
    value = deepcopy(section)
    value.pop("needs_decision", None)
    _chip_defaults(value["blocks"])
    if "tag" in value:
        value.setdefault("tone", "plain")
    for block in value["blocks"]:
        block.setdefault("section_id", value["id"])
        kind = block["type"]
        if kind == "table":
            types = block.setdefault("column_types", ["text"] * len(block["columns"]))
            for row in block["rows"]:
                for cell, column in zip(row, types):
                    if column == "status" and cell is not None:
                        cell.setdefault("tone", "plain")
        elif kind == "stats":
            for item in block["items"]:
                if "delta" in item:
                    item.setdefault("delta_tone", "plain")
        elif kind == "list":
            block.setdefault("ordered", False)
        elif kind == "callout":
            block.setdefault("kind", "info")
        elif kind == "chart" and block["kind"] == "bar":
            block.setdefault("show_percent", False)
        elif kind == "chart" and block["kind"] == "line":
            block.setdefault("marks", [])
    return value


def check_changes(old, new):
    if not new:
        raise ReviewError("report_schema_downgrade")
    prior = {s["id"]: s for s in old["sections"]}
    changed = [s["id"] for s in new["sections"] if not s.get("needs_decision")
               and s["id"] in prior and comparison(s) != comparison(prior[s["id"]])]
    if changed:
        raise ReviewError("report_changed_unmarked", section_ids=changed)


def parts(block):
    if block["type"] == "list":
        return [_runs_text(item) for item in block["items"]]
    if block["type"] in ("table", "facts"):
        return [" | ".join(map(_runs_text, row)) for row in legacy_block(block)["rows"]]
    return []


def excerpt(section, block_id, part):
    if block_id is None and part is None:
        return section["title"]
    block = next((b for b in section["blocks"] if b["id"] == block_id), None)
    if block is None:
        raise ReviewError("comment_anchor_invalid")
    if part is None:
        return _block_text(legacy_block(block))
    items = parts(block)
    if type(part) is not int or not 0 <= part < len(items):
        raise ReviewError("comment_anchor_invalid")
    return items[part]


def moved_anchor(entry, old_blocks, new_blocks, sections):
    sid, bid, part = entry["section_id"], entry["block_id"], entry["part"]
    if bid not in new_blocks:
        return (sid if sid in sections else "intro", "", None)
    sid, block = new_blocks[bid]
    if part is None or old_blocks[bid]["type"] != block["type"]:
        return sid, bid, None
    texts = parts(block)
    text = entry["excerpt"]
    if part >= len(texts) or texts[part] != text:
        part = texts.index(text) if texts.count(text) == 1 else None
    return sid, bid, part


def install(conn, columns):
    for name in ("part", "sent_revision"):
        if name not in columns:
            conn.execute(f"ALTER TABLE asset_comments ADD COLUMN {name} INTEGER")
    conn.execute("""CREATE TABLE IF NOT EXISTS report_reviews (
        host TEXT, session_name TEXT, asset_id TEXT, revision INTEGER, accepts TEXT, asked TEXT,
        PRIMARY KEY(host,session_name,asset_id))""")
    # Keep receipts even after republication or deletion. Pending notices name the
    # original question and its recipient generation, independent of the live row.
    conn.execute("""CREATE TABLE IF NOT EXISTS report_submits (
        submit_id TEXT PRIMARY KEY, stream_id TEXT, asset_id TEXT, revision INTEGER,
        question_id TEXT, receipt TEXT, delivery TEXT, failures INTEGER NOT NULL DEFAULT 0)""")
    if "failures" not in {r[1] for r in conn.execute("PRAGMA table_info(report_submits)")}:
        conn.execute("ALTER TABLE report_submits ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")
    conn.execute("""CREATE INDEX IF NOT EXISTS pending_submits ON report_submits(stream_id,asset_id)
                    WHERE delivery='pending'""")


def row_key(record):
    return record["host"], record["session_name"], record["asset_id"]


SCOPE = "host=? AND session_name=? AND asset_id=?"


def entries(conn, key):
    rows = conn.execute(f"SELECT * FROM asset_comments WHERE {SCOPE} ORDER BY rowid", key)
    return [dict(r, block_id=r["block_id"] or None, resolved=bool(r["resolved"]), anchored=True)
            for r in rows]


def carry(conn, key, old, new):
    rows = entries(conn, key)
    drafts = {r["parent_comment_id"] for r in rows if r["sent_revision"] is None}
    sections = outline(new)
    ids = {s["id"] for s in sections}
    blocks = {b["id"]: (s["id"], b) for s in sections for b in s["blocks"]}
    prior = {b["id"]: b for s in outline(old) for b in s["blocks"]}
    for r in rows:
        if r["parent_comment_id"]:
            continue
        cid = r["comment_id"]
        # Scope both predicates. A legacy row may hold an unchecked parent ID.
        where = SCOPE + " AND (comment_id=? OR parent_comment_id=?)"
        args = (*key, cid, cid)
        if r["resolved"] and cid not in drafts:
            conn.execute(f"DELETE FROM asset_comments WHERE {where}", args)
        else:
            anchor = moved_anchor(r, prior, blocks, ids)
            conn.execute(f"UPDATE asset_comments SET section_id=?, block_id=?, part=? WHERE {where}",
                         (*anchor, *args))


def entry_view(r):
    return dict(comment_id=r["comment_id"], author=r["author"], text=r["body"],
                created_at=r["created_at"], sent_revision=r["sent_revision"])


class Review:
    """One row, used only under the asset store lock and the caller's transaction."""

    def __init__(self, conn, record, doc):
        self.conn = conn
        self.key = row_key(record)
        self.record = record
        self.revision = record["revision"]
        self.sections = {s["id"]: s for s in outline(doc)}
        # An unbound version 1 report has no unsent state: every comment is already visible.
        self.sends = doc.get("schema_version") == 2 or bool(record.get("origin_thread_id"))
        state = conn.execute(f"SELECT * FROM report_reviews WHERE {SCOPE}", self.key).fetchone()
        if state and state["revision"] == self.revision:
            self.accepts = json.loads(state["accepts"])
            self.asked = set(json.loads(state["asked"]))
        else:
            self.accepts = {}
            self.asked = {sid for sid, s in self.sections.items() if s.get("needs_decision")}

    def snapshot(self, operator):
        rows = entries(self.conn, self.key)
        visible = [r for r in rows if operator or r["sent_revision"] is not None]
        replies = {}
        for r in visible:
            if r["parent_comment_id"]:
                replies.setdefault(r["parent_comment_id"], []).append(entry_view(r))
        comments, waiting = [], set()
        for r in visible:
            if r["parent_comment_id"]:
                continue
            children = replies.get(r["comment_id"], [])
            if r["resolved"] and not any(x["sent_revision"] is None for x in children):
                continue
            last = children[-1] if children else r
            waits = not r["resolved"] and last["author"] != "operator"
            if waits:
                waiting.add(r["section_id"])
            comments.append(dict(entry_view(r), section_id=r["section_id"], block_id=r["block_id"],
                                 part=r["part"], excerpt=r["excerpt"], replies=children,
                                 waits_on="operator" if waits else "author"))
        accepted = [sid for sid in self.sections if sid in self.accepts and (operator or self.accepts[sid])]
        commented = {r["section_id"] for r in visible if r["author"] == "operator"
                     and r["sent_revision"] in (None, self.revision)}
        needed = waiting | ({sid for sid, s in self.sections.items() if s.get("needs_decision")}
                            - set(accepted) - commented)
        if not operator:
            return dict(asset_id=self.key[2], stream_id=self.record["stream_id"], revision=self.revision,
                        schema_version=2, accepted=accepted, comments=comments,
                        needs_operator=[sid for sid in self.sections if sid in needed])
        self.asked.update(waiting)
        asked = []
        for sid in self.sections:
            if sid in self.asked:
                state = ("open" if sid in needed else "accepted" if sid in self.accepts else
                         "commented" if sid in commented else "done")
                asked.append(dict(section_id=sid, state=state))
        return dict(revision=self.revision, asked=asked, left=len(needed), comments=comments,
                    accepts=[dict(section_id=sid, sent=self.accepts[sid]) for sid in accepted],
                    unsent=dict(accepts=sum(not v for v in self.accepts.values()),
                                entries=sum(r["sent_revision"] is None for r in rows)))

    def save(self):
        snapshot = self.snapshot(True)
        self.conn.execute("INSERT OR REPLACE INTO report_reviews VALUES (?,?,?,?,?,?)",
                          (*self.key, self.revision, json.dumps(self.accepts), json.dumps(sorted(self.asked))))
        return snapshot

    def accept(self, sid, accepted):
        if not isinstance(sid, str) or sid == "intro" or sid not in self.sections:
            raise ReviewError("comment_anchor_invalid")
        if type(accepted) is not bool:
            raise ReviewError("asset_invalid", message="accepted must be boolean")
        if accepted:
            self.accepts.setdefault(sid, False)
        elif self.accepts.get(sid):
            raise ReviewError("accept_sent")
        else:
            self.accepts.pop(sid, None)
        return dict(section_id=sid, accepted=accepted)

    def comment(self, msg, actor, now, *, resolve_once=False):
        action = msg["type"].split(".")[-1]
        operator = actor == "operator"
        cid = msg.get("comment_id", str(uuid4()) if action == "add" else None)
        if not isinstance(cid, str) or not cid.strip():
            raise ReviewError("asset_invalid", message="comment_id is required")
        row = self.conn.execute("SELECT * FROM asset_comments WHERE comment_id=?", (cid,)).fetchone()
        body = msg.get("body")
        if action in ("add", "edit"):
            if not isinstance(body, str) or not body.strip():
                raise ReviewError("asset_invalid", message="comment body is required")
            body = body.strip()
        if action == "add":
            parent = msg.get("parent_comment_id")
            if parent is not None:
                if not isinstance(parent, str):
                    raise ReviewError("comment_parent_invalid")
                top = self.conn.execute(f"""SELECT * FROM asset_comments WHERE {SCOPE} AND comment_id=?
                    AND (sent_revision IS NOT NULL OR NOT ?) AND parent_comment_id IS NULL""",
                    (*self.key, parent, self.sends)).fetchone()
                if top is None or (top["resolved"] and not row):
                    raise ReviewError("comment_parent_invalid")
                sid, bid, part, text = top["section_id"], top["block_id"], top["part"], top["excerpt"]
            else:
                if not operator:
                    raise ReviewError("review_operator_only")
                sid, bid, part = msg.get("section_id"), msg.get("block_id"), msg.get("part")
                if not isinstance(sid, str) or sid not in self.sections:
                    raise ReviewError("comment_anchor_invalid")
                text = excerpt(self.sections[sid], bid, part)
            if row:
                if (row_key(row) != self.key or row["author"] != actor or row["body"] != body
                        or row["parent_comment_id"] != parent or row["section_id"] != sid
                        or row["block_id"] != (bid or "") or row["part"] != part):
                    raise ReviewError("comment_id_taken")
            else:
                self.conn.execute("""INSERT INTO asset_comments
                    (comment_id,host,session_name,asset_id,section_id,block_id,part,excerpt,
                     body,author,parent_comment_id,created_at,updated_at,sent_revision)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (cid, *self.key, sid, bid or "", part, text, body, actor, parent, now, now,
                     None if operator or not self.sends else self.revision))
        elif not row or row_key(row) != self.key:
            raise ReviewError("comment_not_found")
        elif action == "resolve":
            unsent = self.sends and row["sent_revision"] is None
            if not operator and unsent:
                raise ReviewError("comment_not_found")
            if row["parent_comment_id"]:
                raise ReviewError("comment_parent_invalid")
            if unsent:
                raise ReviewError("comment_unsent")
            resolved = msg.get("resolved", True)
            once = resolve_once or self.record.get("origin_thread_id") and not operator
            if once and (row["resolved"] or resolved is not True):
                raise ReviewError("comment_already_resolved")
            if not isinstance(resolved, bool):
                raise ReviewError("asset_invalid", message="resolved must be boolean")
            self.conn.execute("""UPDATE asset_comments SET resolved=?, resolved_by=?, resolved_at=?,
                resolution_note=?, updated_at=? WHERE comment_id=?""",
                (resolved, actor if resolved else None, now if resolved else None,
                 str(msg.get("note") or "") if resolved else None, now, cid))
        elif row["author"] != actor:
            raise ReviewError("comment_not_yours")
        elif row["sent_revision"] is not None:
            raise ReviewError("comment_sent")
        elif action == "edit":
            self.conn.execute("UPDATE asset_comments SET body=?, updated_at=? WHERE comment_id=?", (body, now, cid))
        elif action == "delete":
            self.conn.execute("DELETE FROM asset_comments WHERE comment_id=?", (cid,))
        if action != "delete":
            row = self.conn.execute("SELECT * FROM asset_comments WHERE comment_id=?", (cid,)).fetchone()
        return dict(comment=dict(row, block_id=row["block_id"] or None, resolved=bool(row["resolved"])))

    def submit(self, msg, question, *, home_answer_actor=None):
        before = self.snapshot(True)["unsent"]
        self.accepts = dict.fromkeys(self.accepts, True)
        self.conn.execute(f"""UPDATE asset_comments SET resolved=0, resolved_by=NULL, resolved_at=NULL,
            resolution_note=NULL WHERE {SCOPE} AND resolved=1 AND comment_id IN
            (SELECT parent_comment_id FROM asset_comments WHERE {SCOPE} AND sent_revision IS NULL)""",
            self.key * 2)
        self.conn.execute(f"UPDATE asset_comments SET sent_revision=? WHERE {SCOPE} AND sent_revision IS NULL",
                          (self.revision, *self.key))
        after = self.save()
        if after["left"] and not any(before.values()):
            raise ReviewError("report_nothing_unsent")
        count = len(after["comments"])
        result = dict(submit_id=msg["submit_id"], revision=self.revision, accepted=before["accepts"],
                      comments=before["entries"], left=after["left"],
                      outcome="partial" if after["left"] else "feedback" if count else "accept")
        receipt = dict(result=result, stream_id=self.record["stream_id"], asset_id=self.key[2],
                       question_id=question["question_id"], notification_id=question["notification_id"],
                       producer_stream_id=question["producer_stream_id"],
                       producer_session_generation=question["producer_session_generation"], unresolved=count)
        if self.record.get("origin_thread_id"):
            receipt.update(origin_thread_id=self.record["origin_thread_id"],
                           author_generation=self.record["author_generation"])
        if home_answer_actor:
            receipt["home_answer_actor"] = home_answer_actor
        self.conn.execute("""INSERT INTO report_submits
                          (submit_id,stream_id,asset_id,revision,question_id,receipt,delivery)
                          VALUES (?,?,?,?,?,?,'pending')""",
                          (msg["submit_id"], receipt["stream_id"], self.key[2], self.revision,
                           question["question_id"], json.dumps(receipt)))
        return receipt


def check_revision(record, msg):
    if "expected_revision" not in msg:
        raise ReviewError("report_needs_new_client")
    if type(msg["expected_revision"]) is not int or msg["expected_revision"] != record["revision"]:
        raise ReviewError("report_stale")
