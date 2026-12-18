"""Compare shadow and actual delivery records by their exact source and logical ID."""

from collections import Counter, defaultdict
from hashlib import sha256

import thread_delivery_events as delivery
import thread_delivery_shadow as shadow
import thread_source_events as sources
import thread_subscription as subscriptions

EXAMPLES = 3
CATEGORIES = ("agree", "recipient", "timing", "shadow_only", "actual_only")


def _group():
    return {**dict.fromkeys(CATEGORIES, 0), "compared": 0, "examples": {}}


def _sample(group, category, example):
    group[category] += 1
    examples = group["examples"].setdefault(category, [])
    if len(examples) < EXAMPLES:
        examples.append(example)


def _subject(row):
    return tuple(row[key] for key in ("subject_kind", "subject_stream", "subject_id"))


def _late_identity(conn, source, prediction):
    if prediction["path"] != "operator_dispatch":
        return None
    row = conn.execute("""SELECT dispatch_id FROM v2_assistant_composite_routes
        WHERE stream_id=? AND input_identity=?""", (source[1], source[2])).fetchone()
    return f"dispatch:{row[0]}" if row and row[0] else None


def audit(conn, since=None):
    activation = shadow._activation(conn)
    result = {"available": True, "activation": activation, "paths": {}, "lookups": {}, "default_rows": {},
              "coverage": {"filed": 0, "recorded": 0, "missing": 0, "empty": 0, "by_recipient": []},
              "reasons": {}, "disagreements": [], "compatibility": {"missing_reason": _missing({})}}
    if activation is None:
        return result
    opening = shadow.activation_second(activation)
    lower_bound = max(opening, since or opening)
    boundary = "e.written_at>=? AND e.happened_at>=?"
    args = activation, lower_bound
    result["coverage"]["filed"] = conn.execute(
        "SELECT COUNT(*) FROM v2_thread_entries e WHERE " + boundary, args).fetchone()[0]
    records = {}
    predictions = {}
    paths = defaultdict(_group)
    lookups = defaultdict(lambda: {"same": 0, "different": 0, "unavailable": 0, "examples": []})
    defaults = {row["id"]: dict(subscriptions._default_result(row), count=0)
                for row in subscriptions.rows(conn, defaults=True)}
    reasons = Counter()
    missing_reason = {}
    disagreements = {}
    coverage_by_recipient = defaultdict(dict)

    def report(path, category, source, identity, prediction=None, actual=None):
        observation = records.get(source)
        gap = actual.get("source_gap") if actual else observation.get("reason") if observation else None
        example = {"source": source, "delivery_id": identity}
        if prediction:
            example["shadow"] = {key: prediction[key] for key in ("recipient", "timing", "rule")}
        if actual:
            example["actual"] = {key: actual.get(key) for key in
                                 ("recipient_stream_id", "recipient_generation", "disposition")}
        _sample(paths[path], category, example)
        if category == "agree":
            return
        kind, detail = ((observation["kind"], observation["detail"]) if observation else
                        (source[0] if source else "unknown", None))
        key = (path, category, kind, detail, gap)
        summary = disagreements.setdefault(key, {
            "path": path, "class": category, "kind": kind, "detail": detail,
            "reason": gap, "count": 0, "examples": [],
        })
        summary["count"] += 1
        if len(summary["examples"]) < EXAMPLES:
            summary["examples"].append(example)

    for item in conn.execute(f"""SELECT * FROM {shadow.TABLE} WHERE happened_at>=?
        ORDER BY happened_at,subject_kind,subject_stream,subject_id""", (lower_bound,)):
        source = _subject(item)
        observation = sources.object_json(item["observation"])
        records[source] = observation
        if "reason" not in observation:
            # Older active tracking rows omit the field; count each source once, never as a reason.
            missing_reason[source] = sha256(item["observation"].encode()).hexdigest()
        elif reason := observation["reason"]:
            reasons[reason] += 1
        if not observation["decisions"]:
            result["coverage"]["empty"] += 1
        for site, outcome in observation["lookup"].items():
            counts = lookups[site]
            category = "unavailable" if outcome.get("reason") else "different" if outcome["different"] else "same"
            counts[category] += 1
            if category != "same" and len(counts["examples"]) < EXAMPLES:
                counts["examples"].append({"source": source, **outcome})
        for prediction in observation["decisions"]:
            if prediction["default"] and prediction["rule"] in defaults:
                defaults[prediction["rule"]]["count"] += 1
            identity = prediction["delivery_id"] or _late_identity(conn, source, prediction)
            if identity:
                predictions.setdefault((source, identity), []).append(prediction)
            else:
                report(prediction["path"], "shadow_only", source, None, prediction=prediction)
    result["coverage"]["recorded"] = len(records)

    # The direct operator observation is immutable. A copy has its own
    # admission and follows the outbox's current generation through custody.
    for item in conn.execute("""SELECT d.*,n.recipient_stream_id,
            json_extract(n.metadata,'$.root_generation') AS generation
        FROM v2_thread_lead_deliveries d LEFT JOIN v2_outbound_notices n USING(notice_id)
        WHERE d.notice_id IS NOT NULL AND d.decided_at>=?""", (lower_bound,)):
        source = ("operator_message", item["stream_id"], item["message_id"])
        predictions[(source, item["notice_id"])] = [{
            "path": "thread_lead", "rule": "thread_lead", "timing": "immediate",
            "recipient": [item["recipient_stream_id"], item["generation"]],
        }]

    # Retained pairs are grouped by actual path. Each batch member keeps the batch ID.
    actual_sql = """SELECT e.* FROM v2_thread_entries e WHERE e.subject_kind='delivery'
        AND e.subject_stream='' AND """ + boundary
    for item in conn.execute(actual_sql + " ORDER BY happened_at,subject_id", args):
        witness = sources.object_json(item["pointer_json"])
        identity = item["subject_id"]
        path = witness.get("path") or "unknown"
        linked = dict.fromkeys(key for entry in witness.get("sources", ()) if (key := delivery._source_tuple(entry)))
        if not linked:
            report(path, "actual_only", None, identity, actual=witness)
        for source in linked:
            target = (witness.get("recipient_stream_id"), witness.get("recipient_generation"), witness.get("cohort"))
            if target[0]:
                coverage_by_recipient[target][source] = source in records
            bound = predictions.pop((source, identity), ())
            if len(bound) != 1:
                report(path, "actual_only", source, identity, actual=witness)
                for prediction in bound:
                    report(prediction["path"], "shadow_only", source, identity, prediction=prediction)
                continue
            prediction = bound[0]
            paths[path]["compared"] += 1
            wrong_target = prediction["recipient"] != [witness.get("recipient_stream_id"),
                                                         witness.get("recipient_generation")]
            wrong_timing = prediction["timing"] != witness.get("disposition")
            if wrong_target:
                report(path, "recipient", source, identity, prediction, witness)
            if wrong_timing:
                report(path, "timing", source, identity, prediction, witness)
            if not (wrong_target or wrong_timing):
                report(path, "agree", source, identity, prediction, witness)
    for (source, identity), pending in predictions.items():
        for prediction in pending:
            report(prediction["path"], "shadow_only", source, identity, prediction=prediction)

    coverage = result["coverage"]
    coverage["missing"] = conn.execute(f"""SELECT COUNT(*) FROM v2_thread_entries e
        WHERE {boundary} AND NOT EXISTS (
        SELECT 1 FROM {shadow.TABLE} s WHERE s.subject_kind=e.subject_kind
        AND s.subject_stream=e.subject_stream AND s.subject_id=e.subject_id)""", args).fetchone()[0]
    for (stream, generation, cohort), checked in sorted(coverage_by_recipient.items(), key=lambda pair: repr(pair[0])):
        coverage["by_recipient"].append({"stream": stream, "generation": generation, "cohort": cohort,
                                          "sources": len(checked), "recorded": sum(checked.values())})
    result.update(paths=dict(paths), lookups=dict(lookups), default_rows=defaults,
                  reasons=dict(reasons), disagreements=list(disagreements.values()),
                  compatibility={"missing_reason": _missing(missing_reason)})
    return result


def _missing(fingerprints):
    return {"count": len(fingerprints), "examples": [
        {"source": list(source), "fingerprint": fingerprint}
        for source, fingerprint in sorted(fingerprints.items())[:EXAMPLES]]}


def lines(result):
    if not result["available"]:
        return ["delivery shadow unavailable"]
    if result["activation"] is None:
        return ["delivery shadow awaiting activation"]
    coverage = result["coverage"]
    text = [f"delivery shadow active since {result['activation']}",
            f"  sources recorded {coverage['recorded']} missing {coverage['missing']} empty {coverage['empty']}"]
    for recipient in coverage["by_recipient"]:
        text.append(f"  {recipient['stream']}@{recipient['generation']} "
                    f"{recipient['recorded']} of {recipient['sources']} linked sources recorded")
    for reason, count in sorted(result["reasons"].items()):
        text.append(f"  {reason.replace('_', ' ')} {count}")
    if missing := result["compatibility"]["missing_reason"]["count"]:
        text.append(f"  missing reason {missing} (older observations, not a disagreement)")
    for path, row in sorted(result["paths"].items()):
        counts = ", ".join(f"{category.replace('_', ' ')} {row[category]}" for category in CATEGORIES)
        text.append(f"  {path}: {row['compared']} exact joins, {counts}")
        for category, examples in sorted(row["examples"].items()):
            if category != "agree":
                text.extend(f"    {category.replace('_', ' ')} {item['source']} delivery {item['delivery_id'] or 'unavailable'}"
                            for item in examples)
    for site, row in sorted(result["lookups"].items()):
        text.append(f"  lane owner {site}: {row['same']} same, {row['different']} different, "
                    f"{row['unavailable']} unavailable")
    for row in result["default_rows"].values():
        text.append(f"  default {row['role']} {row['selector']} {row['kind']}:{row['detail']} {row['count']}")
    return text
