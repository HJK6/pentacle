"""How a lead writes `thread update`. The command's help and the private status reminder show the same text."""
import json

SOURCE = {"subject_kind": "direct_message", "subject_stream": "host:v2-agent", "subject_id": "home-input-1234"}


def example(source=SOURCE):
    return [
        {"kind": "objective", "text": "Count the good apples", "source": source},
        {"kind": "check", "check_id": "boxes", "text": "Send the number of boxes", "state": "open", "source": source},
        {"kind": "decision", "choice": "Use boxes of 24", "source": source},
        {"kind": "progress", "outcome": "346 good apples", "done": True, "source": source},
    ]


def mark(source=SOURCE):
    return {"kind": "mark", "classification": "query", "source": source}


def command(thread, changes, key):
    rows = ",\n ".join(json.dumps(change, ensure_ascii=False) for change in changes)
    return f"agent-orch thread-ledger thread update {thread} --key {key} --json <<'END'\n[{rows}]\nEND\n"


def form(thread="THREAD_ID", source=SOURCE, key="KEY"):
    return (command(thread, example(source), key) +
            "This is the complete form with example words. Send only what changed, with a new key for each save. The first save "
            "needs the objective. To tick a check, send it again with state met. While work remains, progress has result, next "
            "and owner instead of outcome and done. A message that changes nothing gets only\n"
            f"{json.dumps(mark(source), ensure_ascii=False)}\n"
            "source names the user's message with exactly these three fields. Find it under pending in\n"
            f"agent-orch thread-ledger thread status {thread} --json\n"
            "and leave out its happened_at.")
