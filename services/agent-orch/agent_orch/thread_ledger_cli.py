"""Argument registration for the thread ledger commands."""

import argparse
import json

from _shared.thread_update_form import form

VERBS = frozenset("thread_ledger." + name for name in (
    "tag.add", "tag.remove", "tags", "timeline", "audit", "rebuild", "brief", "setting.get", "setting.set",
    "subscription.get", "subscription.list", "subscription.set", "subscription.remove",
    "request", "rows.list", "rows.set", "rows.remove",
    "thread.open", "thread.rename", "thread.park", "thread.reopen", "thread.finish", "thread.show", "thread.list", "thread.file",
    "thread.lead.set", "thread.lead.clear", "thread.replace.v1", "thread.replace.confirm.v1", "thread.replace.dismiss.v1", "thread.post", "thread.reply", "thread.take-back", "home.routes",
    "thread.read.v2", "thread.answer.v2", "thread.pending-replies", "thread.reconcile-replies", "thread.update", "thread.status", "thread.points", "thread.place", "thread.due",
    "thread.merge.preview", "thread.merge", "thread.merge.undo.preview", "thread.merge.undo",
    "message.summary.save", "message.summary.show",
))
FIELDS = ("subject", "stream", "lead", "tag", "none_reason", "goal", "lane", "kind", "before", "after_key",
          "since", "until", "outbox", "limit", "name", "value", "timing", "event_id", "detail", "all_led_lanes", "words",
          "manifest", "mode", "journal_id", "cursor",
          "reply_set", "reply_subset", "next_final", "blocked", "thread", "thread_id", "title", "request_id", "state", "full", "message_id", "key", "message", "status",
          "original_request_id", "assignment_sequence", "dispatch_id", "stay_active_reason",
          "survivor_id", "expected_revision", "expected_survivor_revision", "reason", "work_tags", "ruling_message_id", "due_at",
          "owes", "owes_due", "owes_lane", "updates", "closes", "include_context", "filing_mode", "expected_filing", "home_lane", "decisions", "spec", "source", "after",
          "filing_position", "places", "review", "show_first_message_id", "preview", "expected_review",
          "next_check", "keep_open", "keep_open_until", "text", "replace", "reference", "prompt", "operation_id",
          "operator_source", "final", "members")
REPLACEMENT = ("host", "provider", "model", "effort", "account")


def _review(value):
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("Expected one review object")
    return parsed


def _filing_sequence(value):
    try:
        sequence = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a nonnegative filing sequence") from None
    if sequence < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative filing sequence")
    return sequence


def _json_list(message):
    def parse(value):
        try:
            key = json.loads(value)
        except ValueError:
            key = None
        if not isinstance(key, list):
            raise argparse.ArgumentTypeError(message)
        return key
    return parse


def _source(value):
    try:
        source = json.loads(value)
    except ValueError:
        source = None
    if not isinstance(source, dict) or not {"subject_kind", "subject_stream", "subject_id"} <= set(source):
        raise argparse.ArgumentTypeError("expected a JSON object with subject_kind, subject_stream and subject_id")
    return {key: source[key] for key in ("subject_kind", "subject_stream", "subject_id")}


def _place(value):
    target, equals, choice = value.partition("=")
    kind, colon, identity = target.partition(":")
    place, _, lead = choice.partition(",")
    if not equals or not colon or not identity or not place:
        raise argparse.ArgumentTypeError("expected KIND:ID=PLACE or KIND:ID=now,LEAD_STREAM")
    return {"kind": kind, "id": identity, "place": place, **({"lead": lead} if lead else {})}


def register_summary(subparsers, handler):
    summary = subparsers.add_parser("summary", help="Save a short summary of a long operator message you received")
    summary.add_argument("reference", help="Message reference, copied from the summary request")
    summary.add_argument("text", nargs="?", help="Points, one per line; read from stdin when omitted")
    summary.add_argument("--replace", action="store_true", default=None, help="Replace a summary another seat saved")
    summary.add_argument("--show", action="store_const", const="message.summary.show", dest="ledger_action",
                         default="message.summary.save", help="Print the saved summary and its earlier versions")
    summary.add_argument("--json", action="store_true", help="Print the structured daemon response")
    summary.add_argument("--timeout", type=float, default=30.0)
    summary.set_defaults(func=handler)


_after_key = _json_list("expected the JSON next_key list from a --json timeline page")
_cursor = _json_list("expected the JSON next_cursor list from a --json pending-replies page")


def register(subparsers, handler):
    ledger = subparsers.add_parser("thread-ledger", help="Read and manage the tagged work timeline")
    actions = ledger.add_subparsers(dest="ledger_action", required=True)

    def verb(parent, name, help_text, action=None):
        result = parent.add_parser(name, help=help_text)
        result.add_argument("--json", action="store_true", help="Print the structured daemon response")
        result.add_argument("--timeout", type=float, default=300.0 if name == "rebuild" else 30.0)
        result.set_defaults(func=handler, ledger_action=action or name)
        return result

    correction = actions.add_parser("tag", help="Correct a subject's live tags").add_subparsers(required=True)
    for action in ("add", "remove"):
        command = verb(correction, action, f"{action.capitalize()} a target", "tag." + action)
        command.add_argument("--subject", required=True, help="Subject kind and source ID")
        command.add_argument("--stream", help="Stream containing the source record")
        command.add_argument("--tag", required=True, help="Enabled goal:<id>, lane:<id>, thread:<id> or other tag")
        if action == "add":
            command.add_argument("--none-reason", help="Explain --tag none in one nonblank line of up to 200 characters")
        else:
            command.add_argument(
                "--none-reason",
                help="Give a one-line reason for none when removing the last required assistant tag")

    tags = verb(actions, "tags", "List a subject's live and retired tag episodes")
    tags.add_argument("--subject", required=True, help="Subject kind and source ID")
    tags.add_argument("--stream", help="Stream containing the source record")
    timeline = verb(actions, "timeline", "Read entries newest first")
    selection = timeline.add_mutually_exclusive_group(required=True)
    for name in ("goal", "lane", "stream", "thread"):
        selection.add_argument("--" + name)
    timeline.add_argument("--full", action="store_true", default=None,
                          help="With --thread, read full operator messages and chat replies")
    timeline.add_argument("--kind", help="Filter by entry kind, including thread_event")
    timeline.add_argument("--limit", type=int)
    timeline.add_argument("--before", help="Strictly earlier than this time; skips entries tied with it")
    timeline.add_argument("--after-key", type=_after_key,
                          help="Continue after the printed next_key, with no gap at tied times")
    threads = actions.add_parser("thread", help="Manage named timelines").add_subparsers(required=True)
    opening = verb(threads, "open", "Open a new thread", "thread.open")
    opening.add_argument("--title", required=True, help="One plain line")
    opening.add_argument("--lead", metavar="STREAM", help="Running agent that leads the thread")
    opening.add_argument("--home-lane", help="Existing lane ID, or null for no lane")
    opening.add_argument("--request-id", help="Reuse this ID to retry an open without duplicating the thread")
    for action in ("rename", "park", "reopen", "finish", "show"):
        command = verb(threads, action, f"{action.capitalize()} a thread", "thread." + action)
        command.add_argument("thread_id")
        if action == "rename":
            command.add_argument("--title", required=True, help="One plain line")
        if action in {"park", "reopen", "finish"}:
            command.add_argument("--request-id", help="Reuse this ID to retry the same cleanup")
            command.add_argument("--expected-revision", help="Current revision from thread show")
            command.add_argument("--reason", help="Operator's cleanup reason")
            command.add_argument("--ruling-message-id", help="Original operator message authorizing desk cleanup")
        if action == "reopen":
            command.add_argument("--lead", metavar="STREAM", help="Running agent that leads the thread from now on. Start it first with "
                                      "agent-orch spawn --thread THREAD_ID --home-message-id MESSAGE_ID, the message "
                                      "that asks for the thread")
            command.add_argument("--home-lane", help="Another lane for the thread, or null for no lane. "
                                                             "Without it the thread stays in its lane")
        if action == "finish":
            command.add_argument("--operator-source", metavar="ID",
                                 help="As its lead: the operator's message telling you to close this thread and yourself")
            command.add_argument("--final", metavar="TEXT", help="Your last answer, required with --operator-source")
            command.add_argument("--covers", dest="members", nargs=3, action="append", metavar=("KIND", "STREAM", "ID"),
                                 help="A message this last answer settles, repeat for each")
        if action == "park":
            command.add_argument("--due-at", help="UTC return time for desk cleanup")
        if action == "show":
            command.add_argument("--include-context", action="store_true", default=None,
                                 help="Include authorized filing and thread context")
    filing = verb(threads, "file", "Set or clear the home lane using the current filing sequence", "thread.file")
    filing.add_argument("thread_id")
    filing.add_argument("--expected-filing", required=True, type=_filing_sequence,
                        help="Sequence from contextual thread show")
    placement = filing.add_mutually_exclusive_group(required=True)
    placement.add_argument("--home-lane", help="Existing lane ID")
    placement.add_argument("--clear", dest="home_lane", action="store_const", const=None,
                           help="Clear the current home lane")
    filing.set_defaults(filing_mode="home_lane_v1")
    for name, action in (("merge", "thread.merge"), ("undo", "thread.merge.undo")):
        preview = verb(threads, name + "-preview", "Inspect revisions and affected work", action + ".preview")
        change = verb(threads, name, "Apply the reviewed " + name + " decision", action)
        for command in (preview, change):
            command.add_argument("thread_id", help="Source thread")
            command.add_argument("survivor_id", help="Destination thread")
        change.add_argument("--request-id", required=True)
        change.add_argument("--reason", required=True)
        change.add_argument("--expected-revision", required=True)
        change.add_argument("--expected-survivor-revision", required=True)
        if name == "undo":
            change.add_argument("--work-tags", required=True, type=json.loads,
                                help="Complete JSON work_tags array from undo-preview with chosen thread IDs")
    update = verb(threads, "update", "Record changed status facts from a JSON array on stdin", "thread.update")
    update.formatter_class = argparse.RawDescriptionHelpFormatter
    update.epilog = form().replace("%", "%%")
    update.add_argument("thread_id")
    update.add_argument("--key", required=True, help="Reuse this key to retry the same batch")
    status = verb(threads, "status", "Read current status and paged change history", "thread.status")
    status.add_argument("thread_id")
    status.add_argument("--decisions", action="store_true", default=None)
    status.add_argument("--before", type=int, help="Exclusive sequence cursor from next_before")
    points = verb(threads, "points", "List points by where they were filed or by their message", "thread.points")
    chosen = points.add_mutually_exclusive_group(required=True)
    chosen.add_argument("--spec", help="Spec ID named by a filing statement")
    chosen.add_argument("--goal", help="Goal ID named by a filing statement")
    chosen.add_argument("--message", dest="source", type=_source, help="JSON source object from a status or points read")
    points.add_argument("--after", help="Continue from the next value of the page before")
    place = verb(threads, "place", "Record the desk's review and where the filed work was placed", "thread.place")
    place.add_argument("thread_id")
    place.add_argument("--expected-revision", required=True, help="revision from the status read you reviewed")
    place.add_argument("--filing-position", required=True, help="filing_position from the same status read")
    place.add_argument("--place", dest="places", type=_place, action="append", default=[], metavar="KIND:ID=PLACE",
                       help="Place of a named spec or goal: now,LEAD_STREAM or next, later, parked. Repeat for each")
    place.add_argument("--next-check", help="UTC time to look at the thread again")
    review_limit = "Do not combine --review-json with --keep-open, --keep-open-until, or --clear-keep-open."
    place.add_argument("--review-json", dest="review", type=_review,
                       help=f"Desk outcome with kind, reason and required evidence. {review_limit} "
                            "See docs/reference/thread-ledger.md")
    place.add_argument("--show-first-message-id", help="Explicit operator requirement to review before finish")
    pin = place.add_mutually_exclusive_group()
    pin.add_argument("--keep-open", action="store_true", default=None,
                     help="Hold for one hour or until an earlier future --next-check. "
                          f"Only the operator's own Keep open has no expiry. {review_limit}")
    pin.add_argument("--keep-open-until", help=f"Hold until the time requested by the operator in UTC. {review_limit}")
    pin.add_argument("--clear-keep-open", dest="keep_open", action="store_false", default=None,
                     help=f"Release the hold. {review_limit}")
    due = verb(threads, "due", "List threads due for review and items left after a reminder", "thread.due")
    due.add_argument("--preview", action="store_true", default=None, help="Preview rolling cutover membership as desk")
    repair = verb(threads, "reconcile-replies", "Inspect or repair registered Chat receipts as desk",
                  "thread.reconcile-replies")
    repair.add_argument("--mode", choices=("preview", "apply", "reverse", "hold", "restore"), default="preview")
    repair.add_argument("--manifest", help="Reviewed JSON file for explicit historical evidence")
    repair.add_argument("--cursor", type=int)
    repair.add_argument("--limit", type=int)
    repair.add_argument("--journal-id", type=int)
    pending = verb(threads, "pending-replies", "Freeze the current answerable inputs", "thread.pending-replies")
    pending.add_argument("thread_id")
    pending.add_argument("--cursor", type=_cursor, help="JSON next_cursor from the previous page; repeat until null")
    read = verb(threads, "read", "Read a pending request and its thread history", "thread.read.v2")
    answer = verb(threads, "answer", "Publish a final answer to a saved thread request", "thread.answer.v2")
    for command in (read, answer):
        command.add_argument("thread_id")
        command.add_argument("original_request_id", help="Saved request ID from the assignment notice")
        command.add_argument("--assignment-sequence", required=command is read, type=int,
                             help="Sequence from the assignment notice")
    read.add_argument("--limit", type=int, help="History entries per page (1 to 100)")
    read.add_argument("--after-key", type=_after_key, help="JSON next_key from the previous page")
    answer.add_argument("--dispatch-id", help="Dispatch ID returned by read")
    answer.add_argument("--stream", help="As the desk, instead of the sequence and dispatch ID: the agent's chat that got "
                        "this direct message, which passed to you when its thread was finished")
    answer.add_argument("--message", required=True, help="Final answer to the operator")
    answer.add_argument("--stay-active-reason", help="Why to keep a temporarily resumed thread active after the last answer")
    answer.set_defaults(state="final")
    reply = verb(threads, "reply", "Answer a delegated operator message", "thread.reply")
    reply.add_argument("message_id")
    state = reply.add_mutually_exclusive_group(required=True)
    state.add_argument("--ack", dest="state", action="store_const", const="acknowledged")
    state.add_argument("--final", dest="state", action="store_const", const="final")
    state.add_argument("--return", dest="state", action="store_const", const="returned",
                       help="Hand a marked message back to the desk with --reason")
    state.add_argument("--next-final", action="store_true", default=None, help="Bind the next native final")
    reply.add_argument("--message")
    reply.add_argument("--reason", help="Why this message is not for you, with --return")
    reply.add_argument("--reply-subset", action="append", help="Include a native input ID, repeat for each")
    for command in (answer, reply):
        command.add_argument("--reply-set", help="Frozen digest from thread pending-replies")
    taking = verb(threads, "take-back", "Take an unanswered message back from its lead as the desk", "thread.take-back")
    taking.add_argument("message_id")
    taking.add_argument("--thread-id", help="Take back only this thread's outstanding result")
    taking.add_argument("--reason", required=True, choices=("wrong_mark", "lead_unreachable", "cross_lane_ruling"))
    post = verb(threads, "post", "Post to this thread as its lead", "thread.post")
    post.add_argument("thread_id")
    post.add_argument("--key", required=True, help="Retry key for this thread, 1 to 120 characters without whitespace")
    post.add_argument("--message", required=True, help="Text to post")
    post.add_argument("--status", action="store_true", default=None, help="Post a status line")
    from .file_delivery import promise_options
    promise_options(post)
    leads = threads.add_parser("lead", help="Manage a thread's lead").add_subparsers(required=True)
    assign = verb(leads, "set", "Assign a seat at its current generation", "thread.lead.set")
    assign.add_argument("thread_id")
    assign.add_argument("--stream", required=True, help="The seat's stream ID")
    assign.add_argument("--ready-for", dest="key", metavar="KEY",
                        help="As the desk, confirm that this lead is ready. Needs --reference and assigns nobody")
    assign.add_argument("--reference", metavar="TELL_ID", help="The lead's own tell that it has read the thread")
    verb(leads, "clear", "Remove the lead", "thread.lead.clear").add_argument("thread_id")
    replacement = verb(threads, "replace", "Give an open thread a new agent, which leads it once it has confirmed",
                       "thread.replace.v1")
    replacement.add_argument("thread_id")
    replacement.add_argument("--request-id", required=True, help="Retry key for this replacement")
    for name in REPLACEMENT:
        replacement.add_argument("--" + name, help=f"New {name}. Defaults to the current agent's")
    replacement.add_argument("--prompt", help="Guidance for the new agent")
    confirmation = verb(threads, "confirm", "As the new agent, confirm the handoff that names this operation",
                        "thread.replace.confirm.v1")
    confirmation.add_argument("thread_id")
    confirmation.add_argument("--operation-id", required=True, help="Operation ID from the handoff")
    dismissal = verb(threads, "replace-dismiss", "Hide the notice of a failed replacement", "thread.replace.dismiss.v1")
    dismissal.add_argument("thread_id")
    dismissal.add_argument("--operation-id", required=True, help="Operation ID from the reply to thread replace")
    listing = verb(threads, "list", "List threads in the assistant chat", "thread.list")
    listing.add_argument("--state", choices=("open", "parked", "finished"))
    audit = verb(actions, "audit", "Count gaps and list open tagged instructions")
    audit.add_argument("--since")
    audit.add_argument("--outbox", action="store_true", default=None,
                       help="List terminal outbox rows since --since and pending rows past their deadline")
    routes = verb(actions, "home-routes", "List who answered each assistant chat message in a period", "home.routes")
    routes.add_argument("--since", required=True, help="UTC start of the period")
    routes.add_argument("--until", help="UTC end of the period. Defaults to now")
    routes.add_argument("--limit", type=int, help="Messages to list, 1 to 500")
    verb(actions, "rebuild", "Reconstruct the timeline from its source records")
    brief = verb(actions, "brief", "Read a goal or lane briefing").add_mutually_exclusive_group(required=True)
    brief.add_argument("--goal")
    brief.add_argument("--lane")
    settings = actions.add_parser("setting", help="Read or change ledger settings").add_subparsers(required=True)
    verb(settings, "get", "Read a setting", "setting.get").add_argument("name")
    setter = verb(settings, "set", "Change a setting", "setting.set")
    setter.add_argument("name")
    setter.add_argument("value")
    setter.add_argument("--expected-review", help=(
        "Digest from thread due --preview. Optional for the bound desk when enabling rolling review. "
        "A supplied digest must match the current membership"))
    setter.add_argument("--ruling-message-id", help=(
        "Original registered operator message ID, one use per ruling. The bound desk needs it to change "
        "status enforcement or set assistant.home.discussions to enforce. "
        "Home enforcement also accepts answer:QUESTION_ID for a verified Home discussion approval"))
    setter.add_argument("--reason", help=(
        "Required for desk changes. A reason alone lets the bound desk switch rolling review, the close check "
        "or close notices on or off, or switch Home discussions off"))

    subscriptions = actions.add_parser("subscription", help="Manage the primary desk's lane subscriptions")
    commands = subscriptions.add_subparsers(required=True)
    get = verb(commands, "get", "Read the preference or one completion's delivery decision", "subscription.get")
    get.add_argument("--event-id")
    for name, help_text in (("set", "Add or edit a subscription row"),
                            ("list", "List subscription rows"),
                            ("remove", "Remove a subscription row")):
        command = verb(commands, name, help_text, f"subscription.{name}")
        scope = command.add_mutually_exclusive_group(required=name == "set")
        scope.add_argument("--lane", help="Select an exact work lane")
        scope.add_argument("--all-led-lanes", action="store_true", default=None,
                           help="Select every lane with a bound lead")
        kinds = ("spec_completion", "lane_update", "tell", "notice")
        # A failure row from before can still be listed and removed.
        command.add_argument("--kind", choices=kinds if name == "set" else (*kinds, "failure"))
        command.add_argument("--detail", help="Select an exact entry detail")
        command.add_argument("--timing", required=name == "set", choices=("immediate", "next_wake", "record_only", "dropped"))

    rows = actions.add_parser("rows", help="Manage a lane owner's request rows").add_subparsers(required=True)
    for name, help_text in (("list", "List a lane's rows and the defaults they override"),
                            ("set", "Set a request row's timing for a lane"),
                            ("remove", "Remove a lane's request row so the default applies again")):
        command = verb(rows, name, help_text, f"rows.{name}")
        command.add_argument("--lane", required=True, help="The exact work lane")
        if name != "list":
            command.add_argument("--kind", required=True, choices=("request", "failure", "lane_update"))
            command.add_argument("--detail", required=True, choices=("none", "blocked", "report", "lane_blocked"))
        if name == "set":
            command.add_argument("--timing", required=True, choices=("immediate", "next_wake", "record_only", "dropped"))

    request = verb(subparsers, "request", "File a need or a block with no recipient; the daemon routes it")
    request.add_argument("words", help="What you need, in plain words")
    request.add_argument("--blocked", action="store_true", default=None, help="You cannot continue without it")
    place = request.add_mutually_exclusive_group()
    place.add_argument("--lane", help="File it in this lane instead of your own place")
    place.add_argument("--goal", help="File it in this goal instead of your own place")
