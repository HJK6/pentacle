"""Ask the same idle lead privately for a due result. Link the one answer whose turn holds only that question."""
import hashlib
import json
import re
import time

from _shared.thread_update_form import command
import home_handover as handover
import thread_filing as filing
import thread_home_route as routes
import thread_native as native
import thread_registry as registry
import thread_remaining
import thread_reply_duty as duty
import thread_status as status
import thread_subscription as subscriptions
import thread_tags as tags
import thread_turn_boundary as boundary
from thread_work_notice import RESULT

UNAVAILABLE = "home_result_unavailable"
LATER = re.compile(r"next update in ([0-9]{1,5}) minutes?")
OTHER_FORM = re.compile(r"next update ?(?:in|at|:)|that was the complete result|^nothing new(?: yet| so far| for now| to report)?\W*$")
MARKUP = re.compile(r"[*_`>\"“”]")
COMPLETE = "That was the complete result."
MINIMUM_MINUTES = 5


def pending(part):
    return (part.get("ongoing") and part["state"] == "answered"
            and not part.get("result") and not part.get("result_return"))


def public(part):
    item = {k: part[k] for k in ("thread_id", "request_id", "state", "reason")}
    if pending(part):
        item["state"] = "result_open"
    if part.get("result_return"):
        item.update(state="result_returned", reason=part["result_return"])
    return item


def owes(conn, stream, thread):
    return routes._installed(conn) and conn.execute("""SELECT 1 FROM v2_home_route_marks m, json_each(m.handover_json,'$.parts') p
            WHERE m.stream_id=? AND m.state IN ('forwarding','result_open')
            AND json_extract(p.value,'$.thread_id')=? AND json_extract(p.value,'$.ongoing')
            AND json_extract(p.value,'$.state')<>'returned' AND json_extract(p.value,'$.result') IS NULL
            AND json_extract(p.value,'$.result_return') IS NULL LIMIT 1""", (stream, thread)).fetchone() is not None


def guard_close(conn, stream, thread):
    if owes(conn, stream, thread):
        raise ValueError("home_result_pending")


def _text(event):
    return json.loads(event["event_json"]).get("text", "")


def _stamp(event):
    return tags.instant(event["event_ts"]).timestamp()


def _first(conn, ledger, key, data, part):
    """The proved first answer, while its request, lead and access still hold."""
    try:
        checked = part.copy()
        answer = routes.native_mode(conn) and handover._landed(conn, ledger, key, data, checked)
    except ValueError:
        return None
    return tags.bound_event(conn, answer[0]) if answer and checked["receipt_id"] == part["receipt_id"] else None


def _idle(conn, ledger, first):
    """The lead's last turn has ended. The notice queue sends one input at a time, so the next one sees the last."""
    stream = first["stream_id"]
    last, = boundary.events(conn, stream, first["session_created_at"], f"{boundary.INPUT} OR {boundary.FINAL}", 1)
    return tags.is_turn_final(json.loads(last["event_json"])) and not thread_remaining.working(ledger, stream)


def _decision(conn, ledger, key, data, part, first, now):
    """The only question that may reach this lead now, both when it is due and right before its input."""
    ask, binding = part["ask"], part["binding"]
    question = RESULT + hashlib.sha256(json.dumps([part["request_id"], ask["number"]]).encode()).hexdigest()
    if not ask["due"] <= now < _stamp(first) + filing.REPLY_WINDOW.total_seconds() or not _idle(conn, ledger, first):
        return None
    _, _, (request, _, _) = handover.discussion.source(conn, ledger.composite_stream, key)
    title = conn.execute(registry.CURRENT + " AND t.thread_id=?",
                         (ledger.composite_stream, part["thread_id"])).fetchone()["title"]
    subject = json.dumps(" ".join(request.split())[:200] or title, ensure_ascii=False)
    records, _ = status._history(conn, part["thread_id"])
    allowed = status.shown(conn, ledger, part["thread_id"], binding["stream_id"], records)
    checks = [json.dumps({**{field: check[field] for field in ("kind", "check_id", "text")}, "state": "met",
                          "source": {field: check["source"][field] for field in status.SOURCE_FIELDS}}, ensure_ascii=False)
              for check in status._fold(records)[1].values() if check["state"] == "open" and check["sequence"] in allowed]
    # The command starts empty. A wrong tick is worse than an open check, and a check sent back as open could undo a tick.
    finish = ("\n\nBefore you reply, tick the open checks that this result finishes, and no others. If it finishes none, skip "
              "this command. Put only their lines from below between the brackets, with commas, and run\n"
              + command(part["thread_id"], [], "result-" + question.removeprefix(RESULT)[:16])
              + "\n".join(checks[-5:]) if checks else "")
    if more := len(checks[:-5]):
        finish += (f"\n{more} more {'is' if more == 1 else 'are'} open. See all with agent-orch thread-ledger thread status "
                   f"{part['thread_id']} --json")
    seen = json.dumps(" ".join(_text(first).split())[:200], ensure_ascii=False)
    return question, (binding["stream_id"], binding["generation"]), (
        f"The result of this earlier request in your thread is due: {subject}. Finish your part and reply with its "
        f"result only. Do not repeat an action that is already done. The user has seen only your first answer: {seen}. "
        f"Nothing you said later reached them. If that answer already gave the whole result, reply only \"{COMPLETE}\" "
        f"If you need more time, reply only \"Next update in 60 minutes.\" with the number of whole minutes you need, "
        f"at least {MINIMUM_MINUTES}.{finish}")


def due_question(conn, ledger, key, question):
    """Recheck a queued question at the input fence of the notice queue."""
    mark = routes.saved(conn, ledger.composite_stream, key)
    data = json.loads(mark["handover_json"])
    for part in data["parts"]:
        if pending(part) and part.get("ask", {}).get("question") == question:
            first = _first(conn, ledger, key, data, part)
            return first and _decision(conn, ledger, key, data, part, first, time.time())


def _reply(conn, part, first, source):
    """The final of the turn whose only input is our question. None while that turn still runs."""
    event = tags.bound_event(conn, source)
    final = filing.first_native_final(conn, event, tags.archived_event_table(conn))
    turn = boundary.input_window(conn, event["stream_id"], event["session_created_at"], final=final)
    if (not turn or [row["event_id"] for row in turn[0]] != [source]
            or final and not native._complete(conn, part["binding"], event["session_created_at"], turn[1], final, {})):
        raise ValueError("home_answer_shared")
    if final and _text(final).strip() in ("", _text(first).strip()):
        raise ValueError("home_answer_unverified")
    return final


def _fixed(text):
    """The minutes the lead asks for, True for complete, None for a result. Only a whole reply is a fixed sentence."""
    words = " ".join(MARKUP.sub("", text).split()).rstrip(".!").casefold()
    if words == COMPLETE.rstrip(".").casefold():
        return True
    if found := LATER.fullmatch(words):
        return max(MINIMUM_MINUTES, int(found[1]))
    if OTHER_FORM.search(words):
        raise ValueError("home_answer_unclear")


def _ask(conn, ledger, key, data, part, now):
    """One step for one due result. Returns what it linked."""
    from thread_status_reminders import _tell_event

    first = _first(conn, ledger, key, data, part)
    if not first:
        return give_back(conn, ledger, key, part, "unverified")
    end = _stamp(first) + filing.REPLY_WINDOW.total_seconds()
    ask, binding = part.setdefault("ask", {"due": _stamp(first), "number": 1}), part["binding"]
    if question := ask.get("question"):
        source = _tell_event(conn, question, binding["stream_id"], binding["generation"])
        if source:
            try:
                final = _reply(conn, part, first, source)
                fixed = final and _fixed(_text(final))
            except ValueError:
                return give_back(conn, ledger, key, part, "unverified")
            if final and _stamp(final) <= end:
                if fixed is True:
                    part["result"] = {"complete": True}
                elif fixed:
                    part["ask"] = {"due": _stamp(final) + fixed * 60, "number": ask["number"] + 1}
                else:
                    return handover._publish(conn, ledger, key, data, part, _text(final), post=final["event_id"])
                return
        else:
            notice = conn.execute("""SELECT terminal_at,json_extract(metadata,'$.thread_work_prepared') AS prepared
                FROM v2_outbound_notices WHERE notice_id=?""", (question,)).fetchone()
            if notice["terminal_at"] and notice["prepared"]:
                return give_back(conn, ledger, key, part, "unverified")
            if notice["terminal_at"]:
                # Nothing reached the lead, who was busy again. A new question waits for the end of that turn.
                part["ask"] = ask = {"due": ask["due"], "number": ask["number"] + 1}
    if now >= end:
        return give_back(conn, ledger, key, part, "timeout")
    if "question" not in ask and (decision := _decision(conn, ledger, key, data, part, first, now)):
        ask["question"], recipient, body = decision
        subscriptions.notify(conn, ask["question"], ("operator_message", ledger.composite_stream, key), recipient, body,
                             kind="thread_delivery", event=("notice", "home_result"), path="home_result")


def give_back(conn, ledger, key, part, reason):
    """A result notice never opens another final on the already answered input."""
    part["result_return"] = reason
    route = routes.follow_desk(conn, ledger, routes._route(conn, ledger.composite_stream, key))
    if route:
        duty._notify(conn, route, part, reason, False, result=part["request_id"])
        part["notified"] = True


def check(conn, ledger, key, data, now):
    linked = []
    for part in data["parts"]:
        if pending(part):
            linked.append(_ask(conn, ledger, key, data, part, now))
        elif part.get("ongoing") and part.get("result_return") and not part.get("notified"):
            give_back(conn, ledger, key, part, part["result_return"])
    return [stored for stored in linked if stored]


def take_back(conn, ledger, key, identity, reason):
    stream = ledger.composite_stream
    mark = routes.saved(conn, stream, key)
    if not isinstance(identity, str) or not identity or not mark or not mark["handover_json"]:
        raise ValueError(UNAVAILABLE)
    data = json.loads(mark["handover_json"])
    part = next((p for p in data["parts"] if p["thread_id"] == identity), None)
    if not part or not pending(part):
        if part and part.get("result_return") == reason:
            return
        raise ValueError(UNAVAILABLE)
    give_back(conn, ledger, key, part, reason)
    handover._save(conn, stream, key, data, mark["state"])
