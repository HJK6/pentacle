"""A dedicated native turn for one ongoing Home destination. State lives on its original mark."""
import hashlib
import json
import re
import time

import home_handover as handover
import home_helpers
import home_results
import home_service_notices
import thread_filing as filing
import thread_native as native
import thread_remaining
import thread_tags as tags
import thread_turn_boundary as boundary
from outbound_notices import ensure_notice_marker
from thread_status_reminders import _tell_event


def _stamp(event):
    return tags.instant(event["event_ts"]).timestamp()


def _anchor(event):
    return [event["event_id"], native.body_hash(event)]


def _event(conn, pin):
    event = tags.bound_event(conn, pin[0])
    if not event or _anchor(event) != pin:
        raise ValueError("home_boundary_changed")
    return event


def _cutoff(state):
    return min(state["deadline"], state["due"] + handover.routes.WAIT_S)


def start(conn, ledger, key, data, part, answer, now):
    first = tags.bound_event(conn, answer)
    stamp = _stamp(first)
    part["follow"] = dict(first=_anchor(first), previous=_anchor(first), due=stamp,
                          deadline=stamp + filing.REPLY_WINDOW.total_seconds(), rounds=[])
    advance(conn, ledger, key, data, part, now)


def _notice(conn, key, part):
    binding, state = part["binding"], part["follow"]
    material = [part["request_id"], state["previous"]]
    notice = "home-follow:" + hashlib.sha256(json.dumps(material).encode()).hexdigest()
    title = conn.execute(handover.registry.CURRENT + " AND t.thread_id=?",
                          (binding["parent"], binding["thread_id"])).fetchone()["title"]
    body = (f'Follow up on your original task in {json.dumps(title, ensure_ascii=False)}. '
            'Finish the work and reply with the result. Do not repeat any action. '
            'If your first answer already gave the full result, reply only “That was the complete result.” '
            'If you need more time, reply only “Next update in 60 minutes.” '
            'Choose the number of whole minutes you need, at least five.')
    return dict(kind="thread_delivery", notice_id=notice, dedupe_key=notice, tell_id=notice,
                recipient_stream_id=binding["stream_id"], source_stream_id=binding["parent"],
                metadata=dict(root_generation=binding["generation"], home_message=key),
                body=ensure_notice_marker(notice, body))


def _turn(conn, part, previous, final):
    binding = part["binding"]
    stream, birth = binding["stream_id"], previous["session_created_at"]
    interval = boundary.input_window(conn, stream, birth, final=final)
    if (not interval or len(interval[0]) != 1 or not interval[1] or _anchor(interval[1]) != _anchor(previous)
            or native.has_projection(conn, stream, final["event_id"])
            or not native._complete(conn, binding, birth, previous, final, {})):
        raise ValueError("home_turn_shared")
    return interval[0][0]


def _quiet(conn, part, previous):
    """Even an incomplete interval can contain new input. Only a native end marker is harmless."""
    stream, birth = previous["stream_id"], previous["session_created_at"]
    if not native._complete(conn, part["binding"], birth, previous, None, {}):
        return False
    for row in boundary.events(conn, stream, birth,
                               f"{boundary.INPUT} OR {boundary.FINAL} OR {boundary.CONTROL}", 2):
        if row["event_id"] == previous["event_id"]:
            return _anchor(row) == _anchor(previous)
        if not boundary._control_turn(row, "task_complete") or boundary._transcript(row) != boundary._transcript(previous):
            return False
    return False


def reserve(conn, ledger, notice, delivery):
    """Last check after load-buffer. Persist possible input with the existing tell reservation."""
    from sessions import VerbError
    from thread_work_notice import STALE

    key = json.loads(notice["metadata"])["home_message"]
    stream = ledger.composite_stream
    mark = handover.routes.saved(conn, stream, key)
    if mark and mark["state"] in ("forwarding", "result_open") and handover.routes.native_mode(conn):
        data = json.loads(mark["handover_json"])
        for part in data["parts"]:
            state = part.get("follow")
            if not state or state.get("notice") != notice["notice_id"] or not home_results.pending(part):
                continue
            expected = _notice(conn, key, part)
            if ("reserved" not in state and delivery["to_stream_id"] == expected["recipient_stream_id"]
                    and delivery["notification_answer_generation"] == part["binding"]["generation"]
                    and delivery["text"] == notice["body"] == expected["body"]
                    and expected["notice_id"] == notice["notice_id"]
                    and home_results._proof(conn, ledger, key, data, part) == state["first"][0]
                    and _quiet(conn, part, _event(conn, state["previous"]))):
                now = time.time()
                if not state["due"] <= now < _cutoff(state):
                    break
                if thread_remaining.working(ledger, delivery["to_stream_id"]):
                    raise VerbError("home_follow_busy", "Wait for the current turn.", phase="not_started")
                state["reserved"] = now
                handover._save(conn, stream, key, data, mark["state"])
                return
    raise VerbError(STALE, STALE, phase="not_started")


def _finish(conn, ledger, key, data, part, source, final):
    state = part["follow"]
    text = json.loads(final["event_json"]).get("text", "")
    if not text.strip() or text.strip() == json.loads(_event(conn, state["first"])["event_json"])["text"].strip():
        return home_results.give_back(conn, ledger, key, part, "unverified")
    state["rounds"].append(dict(notice=state.pop("notice"), reserved=state.pop("reserved"),
                                source=_anchor(source), final=_anchor(final), due=state["due"]))
    state["previous"] = _anchor(final)
    if text.strip().casefold() == "that was the complete result.":
        part["result"] = {"complete": True}
        return
    match = re.fullmatch(r"next update in ([0-9]+) minutes\.", text.strip(), re.IGNORECASE | re.ASCII)
    if match:
        digits = match[1].lstrip("0") or "0"
        delay = int(digits) if len(digits) <= 4 else 1440
        if delay >= 5:
            state["due"] = min(state["deadline"], _stamp(final) + delay * 60)
            return
    return handover._publish(conn, ledger, key, data, part, text, post=final["event_id"])


def advance(conn, ledger, key, data, part, now):
    state, binding = part["follow"], part["binding"]
    try:
        previous = _event(conn, state["previous"])
    except ValueError:
        return home_results.give_back(conn, ledger, key, part, "unverified")
    notice = state.get("notice")
    if notice and "reserved" in state:
        anchor = _tell_event(conn, notice, binding["stream_id"], binding["generation"])
        if anchor:
            final = filing.first_native_final(conn, previous, tags.archived_event_table(conn))
            if final and _stamp(final) <= state["deadline"]:
                try:
                    source = _turn(conn, part, previous, final)
                except ValueError:
                    return home_results.give_back(conn, ledger, key, part, "unverified")
                if source["event_id"] != anchor:
                    return home_results.give_back(conn, ledger, key, part, "unverified")
                return _finish(conn, ledger, key, data, part, source, final)
            if now >= state["deadline"] or final:
                return home_results.give_back(conn, ledger, key, part, "timeout")
            # Do not wait a day for an interrupted or already shared turn.
            interval = boundary.input_window(conn, binding["stream_id"], previous["session_created_at"])
            if (not interval or not interval[1] or _anchor(interval[1]) != state["previous"]
                    or [row["event_id"] for row in interval[0]] != [anchor]):
                return home_results.give_back(conn, ledger, key, part, "unverified")
            return
    if now >= _cutoff(state):
        return home_results.give_back(conn, ledger, key, part, "timeout")
    if "reserved" not in state and not _quiet(conn, part, previous):
        final = filing.first_native_final(conn, previous, tags.archived_event_table(conn))
        try:
            interval = boundary.input_window(conn, binding["stream_id"], previous["session_created_at"], final=final)
            if interval and len(interval[0]) == 1 and interval[1] and _anchor(interval[1]) == state["previous"]:
                source, = interval[0]
                helper = home_helpers.report(conn, part, source)
                service = None if helper else home_service_notices.proven(conn, binding, source)
                if helper or service:
                    if not final:
                        return
                    source = _turn(conn, part, previous, final)
                    if helper:
                        link, report_id = helper
                        link.update(report=report_id, source=_anchor(source), final=_anchor(final))
                    # No paste reservation exists. The old notice now fails
                    # reserve() and the next check keeps the original due time.
                    state.pop("notice", None)
                    state["previous"] = _anchor(final)
                    return
        except ValueError:
            pass
        return home_results.give_back(conn, ledger, key, part, "unverified")
    if notice:
        outbox = conn.execute("SELECT terminal_at FROM v2_outbound_notices WHERE notice_id=?", (notice,)).fetchone()
        if not outbox or outbox[0]:
            return home_results.give_back(conn, ledger, key, part, "unverified")
        return
    if now >= state["due"] and not thread_remaining.working(ledger, binding["stream_id"]):
        row = _notice(conn, key, part)
        handover.routing._insert_outbound_notice_conn(conn, **row)
        state["notice"] = row["notice_id"]
