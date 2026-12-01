"""Read first-attempt hosted results for quarantine reconciliation."""
from __future__ import annotations

from . import reliability_hosted as hosted
from .reliability_receipts import instant, read, stamp


def load_rows(cfg, as_of):
    if cfg.get("snapshot"):
        return read(cfg["snapshot"])
    return hosted.live(cfg["repository"], stamp(as_of))


def hosted_score(settings, as_of, *, since=None):
    rows = load_rows(settings, as_of) if since is None or settings.get("snapshot") else (
        hosted.live(settings["repository"], stamp(as_of), since=stamp(since)))
    decisions = {}
    for d in settings.get("decisions", []):
        key = (str(d["run"]), d["sha"], d["job"], d["step"])
        if (int(d["attempt"]) != 1 or not all(d.get(k) for k in ("reviewer", "reason", "revision", "source", "causes"))
                or any(c.get("kind") not in {"code", "non_code", "unclassified"}
                       or not c.get("cause") or not c.get("cause_class") for c in d["causes"])
                or key in decisions):
            raise ValueError("invalid or duplicate first-attempt decision")
        decisions[key] = d
    retained = {}
    if settings.get("retained_csv"):
        retained = {r["id"]: r for r in hosted.retained(settings["retained_csv"], settings["retained_runs"],
                                                          settings["repository"])}
    unique = {}
    for row in rows:
        if instant(row["created"]) <= as_of:
            if row["id"] in unique and row != unique[row["id"]]:
                raise ValueError("conflicting observations for workflow ID")
            unique[row["id"]] = row
    sample = sorted(unique.values(), key=lambda r: (instant(r["created"]), int(r["id"])))
    sample = sample[-100:] if since is None else [r for r in sample if instant(r["created"]) >= since]
    for row in sample:
        original = retained.get(row["id"])
        if original and original.get("review_category"):
            row["review_category"] = original["review_category"]
            if row["sha"] != original["sha"] or row["first"] != original["first"]:
                row["missing"] = "first attempt conflicts with retained receipt"
        # A rerun updates workflow.updated_at. For reruns the attempts/1 API
        # supplies the original finish time.
        if row.get("finished") and instant(row["finished"]) > as_of:
            row["first"] = "pending"
        row["classification"], row["causes"] = hosted.classifications(row, decisions,
            settings.get("signatures", []), settings.get("checkout"))
        row["occurrence"] = f"public-checks/{row['id']}/1"
        row["first_source"] = row["source"] + "/attempts/1"
        row["later_attempts"] = [dict(number=n, source=f"{row['source']}/attempts/{n}",
                                      outcome=row["latest"] if n == row["attempt"] else None)
                                 for n in range(2, row["attempt"]+1)]
    return sample


def source_paths(value, base):
    """Keep a private receipt bundle relocatable with its source map."""
    if isinstance(value, list):
        return [source_paths(v, base) for v in value]
    if isinstance(value, dict):
        return {k: source_paths(v, base) for k, v in value.items()}
    if isinstance(value, str) and value.startswith("./"):
        return str(base / value[2:])
    return value
