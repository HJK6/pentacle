"""Points an operator made in a thread, and the lead's statements of where each was filed.

A point is derived from the saved facts. Only its filing statement is stored here.
"""

import json
import re

import thread_registry as registry
import thread_status_enforcement as enforcement
import thread_tags as tags

READ = "thread.points"
KINDS = {"decision": "decision", "check": "requirement"}
CHANGES = frozenset({"decision", "check", "idea"})
HOMES = frozenset({"spec", "goal", "lane", "rule", "contact"})
MAX_HOME = 200
PAGE_SIZE = 100
INVALID = "thread_point_invalid"


def initialize(conn):
    # Kept apart from the status batches, whose earlier readers show an unknown kind as a decision.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_point_statements (
        position INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, point INTEGER NOT NULL,
        home_kind TEXT NOT NULL, home_id TEXT NOT NULL, source_json TEXT,
        writer TEXT NOT NULL, generation TEXT NOT NULL, saved_at TEXT NOT NULL)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_point_statements_point
        ON v2_thread_point_statements(thread_id,point,position)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_thread_point_statements_home
        ON v2_thread_point_statements(home_kind,home_id)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_point_receipts (
        thread_id TEXT NOT NULL, retry_key TEXT NOT NULL, points_json TEXT NOT NULL,
        PRIMARY KEY(thread_id, retry_key))""")


def validate_home(home):
    from thread_status import _source_identity

    if not isinstance(home, dict):
        raise ValueError(INVALID)
    if home.get("kind") == "dropped":
        if set(home) != {"kind", "source"}:
            raise ValueError(INVALID)
        _source_identity(home["source"])
        return
    identity = home.get("id")
    if (set(home) != {"kind", "id"} or home["kind"] not in HOMES or not isinstance(identity, str)
            or not identity.strip() or len(identity) > MAX_HOME or tags.REASON_CONTROL.search(identity)):
        raise ValueError(INVALID)


def idea(fact, sequence):
    """Store an idea as a check: earlier readers keep its number and never list it as a decision."""
    return dict({key: value for key, value in fact.items() if key != "kind"},
                kind="check", idea=True, check_id=f"idea#{sequence}", state="open")


def fold(records, counted=None):
    """Points by number, the current requirement of each check, what replaced each point, and each fact's point.

    With `counted`, only facts from those messages take part, so no other fact can replace a point or take its number.
    """
    items, checks, replaced, owner = {}, {}, {}, {}

    def replace(old, new):
        old = owner.get(old, old)
        if new not in replaced.setdefault(old, []):
            replaced[old].append(new)

    for record in records:
        kind = "idea" if record.get("idea") else KINDS.get(record["kind"])
        if kind is None or counted is not None and _subject(record["source"]) not in counted:
            continue
        number = record["sequence"]
        prior = checks.get(record["check_id"]) if kind == "requirement" else None
        parent = record.get("supersedes")
        if (prior is not None and prior["text"] == record["text"] and prior["point"] not in replaced
                and owner.get(parent) != prior["point"]):
            # Only its state or source changed.
            owner[number] = prior["point"]
            if record["source"] not in prior["sources"]:
                prior["sources"].append(record["source"])
            if parent is not None:
                replace(parent, prior["point"])
            continue
        if prior is not None:
            replace(prior["point"], number)
        text = record["choice"] if kind == "decision" else record["text"]
        items[number] = {"point": number, "kind": kind, "text": text, "sources": [record["source"]]}
        owner[number] = number
        if kind == "requirement":
            checks[record["check_id"]] = items[number]
        if parent is not None:
            replace(parent, number)
    return items, checks, replaced, owner


def fold_counted(conn, identity, records):
    subjects = {_subject(record["source"]) for record in records if record["source"] is not None}
    return fold(records, enforcement.counted(conn, identity, subjects))


def _subject(source):
    from thread_status import SOURCE_FIELDS

    return tuple(source[field] for field in SOURCE_FIELDS)


def _seen(conn, ledger, identity, actor, sources, strict=False):
    """The operator messages among these that this reader may see now, from this thread and not from one merged into it."""
    from thread_status import _resolve_row, _rows

    subjects = {_subject(source) for source in sources if source["subject_kind"] in enforcement.INPUT_KINDS}
    result = {}
    for row in _rows(conn, identity, actor, subjects=list(subjects), own=True):
        source = _resolve_row(conn, ledger, identity, actor, row, strict=strict) if row["author"] == "operator" else None
        if source is not None:
            result[_subject(source)] = source, row["opening_words"]
    return result


def _number(sequence):
    """How a point is named within its thread."""
    return {"id": f"P{sequence}", "point": sequence}


def statements(conn, identity):
    """The current statement of each point. A later one replaces it."""
    return {row["point"]: row for row in conn.execute("""SELECT * FROM v2_thread_point_statements
        WHERE position IN (SELECT max(position) FROM v2_thread_point_statements WHERE thread_id=? GROUP BY point)""",
        (identity,))}


def _home(row):
    home = {"kind": row["home_kind"]}
    if row["home_kind"] == "dropped":
        home["source"] = json.loads(row["source_json"])
    else:
        home["id"] = row["home_id"]
    return home


def visible(conn, ledger, identity, actor, records, *, strict=False):
    """The points this reader may see, with their current statements. Replaced points name their successors."""
    items, _, replaced, _ = fold_counted(conn, identity, records)
    saved = {number: (row, _home(row)) for number, row in statements(conn, identity).items() if number in items}
    witnesses = [home["source"] for _, home in saved.values() if home["kind"] == "dropped"]
    # A thread's points come from its own messages, also after a merge.
    seen = _seen(conn, ledger, identity, actor, [
        *(source for item in items.values() for source in item["sources"]), *witnesses], strict)

    def current(source):
        return seen.get(_subject(source), (None,))[0] == source

    sources = {number: [source for source in item["sources"] if current(source)] for number, item in items.items()}

    def successors(number):
        # A successor nobody can see any more carries nothing, so what it replaced holds again.
        return list(dict.fromkeys(found for new in replaced.get(number, ())
                                  for found in ([new] if sources[new] else successors(new))))

    result = []
    for number, item in items.items():
        if not sources[number]:
            continue
        row, home = saved.get(number, (None, None))
        if home and home["kind"] == "dropped" and not current(home["source"]):
            home = {"kind": "dropped", "source": None}
        point = {**_number(number), "thread_id": identity, "kind": item["kind"],
                 "text": item["text"], "source": sources[number][0], "sources": sources[number],
                 "opening_words": seen[_subject(sources[number][0])][1], "home": home,
                 "filed_by": row and row["writer"], "filed_at": row and row["saved_at"],
                 "statement": row and row["position"]}
        if new := successors(number):
            point["replaced_by"] = new
        result.append(point)
    return result


def open_points(seen):
    return [{key: point[key] for key in ("id", "point", "kind", "text", "source")} for point in seen
            if point["home"] is None and "replaced_by" not in point]


def filing_position(conn, identity, records):
    """Moves with every saved point and statement. The thread revision does not."""
    items = fold_counted(conn, identity, records)[0]
    statement = conn.execute("SELECT coalesce(max(position),0) FROM v2_thread_point_statements WHERE thread_id=?",
                             (identity,)).fetchone()[0]
    return f"{max(items, default=0)}.{statement}"


def _exists(conn, kind, identity):
    from store_work_index import _state_conn

    if kind == "spec":
        row = conn.execute("SELECT record_json FROM v2_work_item_observations WHERE spec_id=?", (identity,)).fetchone()
        return bool(row) and json.loads(row[0])["member"]["observation"]["quality"] != "missing"
    if kind == "goal":
        goal = _state_conn(conn).get("goal_observations", {}).get(identity)
        return goal is not None and goal["quality"] != "missing"
    return True


def _drop_source(conn, ledger, identity, actor, source):
    from thread_status import _source_identity

    subject = _source_identity(source)
    found = _seen(conn, ledger, identity, actor, [source], strict=True).get(subject)
    if found is None:
        raise ValueError("thread_point_drop_source_invalid")
    return found[0]


def save(conn, ledger, identity, key, actor, generation, requested, facts, records, saved_at, *, closed_origin=None):
    """Save the batch's statements and return each point change's number.

    `facts` maps a change's index to its stored fact, new or unchanged.
    """
    from thread_status import _closed_origin_source

    items, _, _, owner = fold_counted(conn, identity, records)
    points = {index: owner[fact["sequence"]] for index, fact in facts.items() if fact["sequence"] in owner}
    points.update((index, change["point"]) for index, change in enumerate(requested) if change["kind"] == "filing")
    if any("home" in change and index not in points for index, change in enumerate(requested)):
        raise ValueError("thread_point_unavailable")
    if not points:
        return []
    known = {point["point"]: point for point in visible(conn, ledger, identity, actor, records, strict=True)}
    current = statements(conn, identity)
    result = []
    for index, number in sorted(points.items()):
        change = requested[index]
        if "home" in change:
            if "replaced_by" in known.get(number, {"replaced_by": None}):
                raise ValueError("thread_point_unavailable")
            if closed_origin is not None and any(
                    _closed_origin_source(conn, ledger, identity, actor, closed_origin, _subject(source)) != source
                    for source in items[number]["sources"]):
                raise ValueError("thread_point_unavailable")
            home = change["home"]
            source = None
            if home["kind"] == "dropped":
                source = _drop_source(conn, ledger, identity, actor, home["source"])
                if closed_origin is not None:
                    witness = _closed_origin_source(conn, ledger, identity, actor, closed_origin, _subject(source))
                    if witness != source:
                        raise ValueError("thread_point_drop_source_invalid")
                home = {"kind": "dropped", "source": source}
            elif not _exists(conn, home["kind"], home["id"]):
                raise ValueError("thread_point_home_not_found")
            if number not in current or _home(current[number]) != home:
                conn.execute("""INSERT INTO v2_thread_point_statements
                    (thread_id,point,home_kind,home_id,source_json,writer,generation,saved_at)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (identity, number, home["kind"], home.get("id", ""), source and json.dumps(source, sort_keys=True),
                     actor, generation, saved_at))
                current = statements(conn, identity)
        if number in known:
            result.append({"change": index, **_number(number)})
    if result:
        conn.execute("INSERT INTO v2_thread_point_receipts VALUES (?,?,?)", (identity, key, json.dumps(result)))
    return result


def receipt(conn, identity, key):
    row = conn.execute("SELECT points_json FROM v2_thread_point_receipts WHERE thread_id=? AND retry_key=?",
                       (identity, key)).fetchone()
    return json.loads(row[0]) if row else []


def _readable(conn, ledger, identity, role, actor, generation, auth):
    from thread_status import _authorize_read_scope, authorize_read

    try:
        # A merged thread is read through its survivor, whose lead is the current one.
        authorize_read(conn, ledger, registry.canonical_thread_id(conn, identity), role, actor, generation, auth)
        _authorize_read_scope(conn, identity)
    except ValueError:
        return False
    return True


def _after(value):
    identity, _, number = value.rpartition(":") if isinstance(value, str) else ("", "", "")
    if not tags.THREAD_ID.fullmatch(identity) or not re.fullmatch(r"[1-9][0-9]{0,18}", number):
        raise ValueError(INVALID)
    return identity, int(number)


def read(conn, ledger, args, role, actor, generation, auth):
    """Points by the spec or goal they were filed in, or by the message they came from."""
    from thread_status import TRANSPORT_FIELDS, _history, _source_identity

    registry.require_enabled(conn)
    selector = set(args) - TRANSPORT_FIELDS - {"after"}
    if selector == {"source"}:
        from thread_home_route import handover_thread

        subject = _source_identity(args["source"])
        threads = [row[0] for row in conn.execute(f"""SELECT target_id FROM v2_thread_tags
            WHERE {tags.SUBJECT_MATCH} AND target_kind='thread' AND retired_at IS NULL ORDER BY id""", subject)]
        owner = handover_thread(conn, subject)
        if owner and owner not in threads:
            threads.append(owner)
        own = subject[1].removeprefix("thread:")
        if own != subject[1] and own not in threads:
            threads.append(own)
        matches = lambda point: any(_subject(source) == subject for source in point["sources"])
    elif selector in ({"spec"}, {"goal"}):
        kind, = selector
        home = {"kind": kind, "id": args[kind]}
        validate_home(home)
        # The first statement never moves, so a later page continues in the same order.
        threads = [row[0] for row in conn.execute("""SELECT thread_id FROM v2_thread_point_statements
            WHERE home_kind=? AND home_id=? GROUP BY thread_id ORDER BY min(position) DESC""", (kind, home["id"]))]
        matches = lambda point: point["home"] == home and "replaced_by" not in point
    else:
        raise ValueError(INVALID)
    start, after = _after(args["after"]) if "after" in args else (None, 0)
    if start is not None:
        threads = threads[threads.index(start):] if start in threads else [start]
    found = []
    for identity in threads:
        points = []
        if tags.THREAD_ID.fullmatch(identity) and _readable(conn, ledger, identity, role, actor, generation, auth):
            points = [point for point in visible(conn, ledger, identity, actor, _history(conn, identity)[0]) if matches(point)]
        if identity == start:
            if not points:
                # Whether the thread is unknown, hidden or holds nothing here, the reader learns the same.
                raise ValueError(INVALID)
            points = [point for point in points if point["point"] > after]
        found.extend(points)
        if len(found) > PAGE_SIZE:
            break
    page = found[:PAGE_SIZE]
    return {"points": page, "next": _next(page) if len(found) > PAGE_SIZE else None}


def _next(page):
    return f"{page[-1]['thread_id']}:{page[-1]['point']}"


def confirm(conn, ledger, args, role, actor, generation, auth, result):
    """Drop what the reader lost access to while the page was built, and continue from what is left."""
    from thread_status import _history

    fresh = {identity: visible(conn, ledger, identity, actor, _history(conn, identity)[0])
             if _readable(conn, ledger, identity, role, actor, generation, auth) else []
             for identity in {point["thread_id"] for point in result["points"]}}
    page, more = [point for point in result["points"] if point in fresh[point["thread_id"]]], result["next"]
    if more and page:
        more = _next(page)
    elif more:
        # Nothing of the page is left. Build it again from what may be read now.
        again = read(conn, ledger, args, role, actor, generation, auth)
        page, more = again["points"], again["next"]
    result["next"] = more
    result["points"] = [{key: value for key, value in point.items() if key not in ("sources", "statement")}
                        for point in page]
