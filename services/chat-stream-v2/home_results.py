"""A lead can explicitly link one thread post after its verified first answer."""
import json
import time

from retention import RetentionError

import home_handover as handover
import thread_home_route as routes
import thread_native as native
import thread_reply_duty as duty
import thread_tags as tags

UNAVAILABLE = "home_result_unavailable"


def available(part):
    return (part["state"] == "answered" and not part.get("result") and not part.get("result_return")
            and (not part.get("service_result") or part.get("ongoing")))


def pending(part):
    return part.get("ongoing") and available(part)


def public(part):
    item = {k: part[k] for k in ("thread_id", "request_id", "state", "reason")}
    if pending(part):
        item["state"] = "result_open"
    if part.get("result_return"):
        item.update(state="result_returned", reason=part["result_return"])
    return item


def guard_close(conn, stream, thread):
    if routes._installed(conn) and conn.execute("""SELECT 1 FROM v2_home_route_marks m, json_each(m.handover_json,'$.parts') p
            WHERE m.stream_id=? AND m.state IN ('forwarding','result_open')
            AND json_extract(p.value,'$.thread_id')=? AND json_extract(p.value,'$.ongoing')
            AND json_extract(p.value,'$.state')<>'returned' AND json_extract(p.value,'$.result') IS NULL
            AND json_extract(p.value,'$.result_return') IS NULL LIMIT 1""", (stream, thread)).fetchone():
        raise ValueError("home_result_pending")


def show(conn, stream, identity, assignment):
    """The lead can recover the delivery key even after a process restart."""
    if not assignment or not routes.native_mode(conn):
        return []
    rows = conn.execute("""SELECT p.value FROM v2_home_route_marks m, json_each(m.handover_json,'$.parts') p
        WHERE m.stream_id=? AND json_extract(p.value,'$.thread_id')=?
        AND json_extract(p.value,'$.state')='answered' ORDER BY m.rowid DESC""", (stream, identity))
    results = []
    for row in rows:
        part = json.loads(row[0])
        if not part.get("service_result") and available(part) and all(part["binding"].get(k) == v for k, v in assignment.items()):
            request = part["request_id"]
            results.append(dict(request_id=request, pending=bool(pending(part)), command=handover.command(request)))
    return results


def _proof(conn, ledger, key, data, part):
    """Recheck the actual opening, live audience, assignment and sole native answer."""
    try:
        checked = part.copy()
        answer = handover._landed(conn, ledger, key, data, checked)
        if answer and checked["receipt_id"] == part["receipt_id"]:
            return answer[0]
    except ValueError:
        pass
    return None


def _awaiting_first(conn, ledger, key, data, part, lead):
    """Only a live, proven recipient can get the private continuation commands."""
    from thread_filing import REPLY_WINDOW

    if (not part["binding"] or any(part["binding"].get(k) != v for k, v in lead.items())
            or not handover.active(conn, ledger.composite_stream, key)):
        return False
    # _landed can return None for either missing proof or no final yet.
    checked = dict(part, receipt_id=None)
    try:
        answer = handover._landed(conn, ledger, key, data, checked)
    except (ValueError, RetentionError):
        return False
    return (answer is None and checked["receipt_id"] == part["receipt_id"]
            and time.time() < (tags.instant(checked["landed_at"]) + REPLY_WINDOW).timestamp())


def link(conn, ledger, identity, lead, request, stored):
    """The post and its link share a transaction, including repair of a missed link."""
    stream = ledger.composite_stream
    claim = native.winning_claim(conn, tags.receipt_rows(conn, request, lead["stream_id"]).fetchall())
    key = claim and claim["optimistic_id"]
    mark = key and routes.saved(conn, stream, key)
    if not mark or not mark["handover_json"] or not routes.native_mode(conn):
        raise ValueError(UNAVAILABLE)
    data = json.loads(mark["handover_json"])
    part = next((p for p in data["parts"] if p["request_id"] == request and p["thread_id"] == identity), None)
    if not part or part.get("service_result") or part.get("result_return") or part.get("receipt_id") != claim["receipt_id"]:
        raise ValueError(UNAVAILABLE)
    if part["state"] != "answered":
        if part["state"] == "landed" and _awaiting_first(conn, ledger, key, data, part, lead):
            raise ValueError(f"{UNAVAILABLE}: {handover.result_steps(request).strip()}")
        raise ValueError(UNAVAILABLE)
    native_final = _proof(conn, ledger, key, data, part)
    if not native_final:
        raise ValueError(UNAVAILABLE)
    event = stored["event_id"]
    if part.get("result"):
        if part["result"]["post"] != event:
            raise ValueError("thread_post_conflict")
        stored["home_event_id"] = part["result"]["event_id"]
        return
    # A local post can precede the deferred copy to Home.
    if event <= native_final or stored["stream_id"] != lead["stream_id"]:
        raise ValueError(UNAVAILABLE)
    if stored["duplicate"] and conn.execute("""SELECT 1 FROM v2_home_route_marks m,
            json_each(m.handover_json,'$.parts') p WHERE m.stream_id=?
            AND json_extract(p.value,'$.result.post')=? LIMIT 1""", (stream, event)).fetchone():
        raise ValueError("thread_post_conflict")
    linked = handover._publish(conn, ledger, key, data, part, stored["event"]["text"], post=event)
    handover._save(conn, stream, key, data, mark["state"])
    stored.update(home_event_id=linked["event_id"], home_result=linked)


def give_back(conn, ledger, key, part, reason):
    """A result notice never opens another final on the already answered input."""
    part["result_return"] = reason
    if part.get("ongoing"):
        route = routes.follow_desk(conn, ledger, routes._route(conn, ledger.composite_stream, key))
        if not route:
            return
        duty._notify(conn, route, part, reason, False, result=part["request_id"])
        part["notified"] = True


def check(conn, ledger, key, data):
    for part in data["parts"]:
        if pending(part) and (not routes.native_mode(conn) or not _proof(conn, ledger, key, data, part)):
            give_back(conn, ledger, key, part, "unverified")
        elif part.get("ongoing") and part.get("result_return") and not part.get("notified"):
            give_back(conn, ledger, key, part, part["result_return"])


def take_back(conn, ledger, key, identity, reason):
    stream = ledger.composite_stream
    mark = routes.saved(conn, stream, key)
    if not isinstance(identity, str) or not identity or not mark or not mark["handover_json"]:
        raise ValueError(UNAVAILABLE)
    data = json.loads(mark["handover_json"])
    part = next((p for p in data["parts"] if p["thread_id"] == identity), None)
    if not part or not available(part):
        if part and part.get("result_return") == reason:
            return
        raise ValueError(UNAVAILABLE)
    give_back(conn, ledger, key, part, reason)
    handover._save(conn, stream, key, data, mark["state"])
