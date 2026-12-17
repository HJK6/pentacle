"""Reconcile complete native sessions before applying attribution and time filters."""
import json
from collections import Counter, defaultdict
from types import SimpleNamespace

from guidance_cursor import many, one
from learning_config import fingerprint, require
from retro_proposals import moment


def observations(c, row, pricing):
    from tools.usage_reporting import live_proof_rows
    from tools.usage_rollup import CodexRow, CodexSession, ProofRow, codex_ledger_buckets
    host, provider, native = row["host"], row["provider"], row["native_session_id"]
    tokens = json.loads(row["tokens"])
    identity = (host, native)
    if provider == "claude":
        p = one(c, """SELECT observed_at,model FROM v2_usage_provenance
            WHERE host=? AND provider='claude' AND native_session_id=? AND record_key=?""",
                (*identity, row["record_key"])) or {}
        yield row["record_key"], moment(p.get("observed_at")), p.get("model"), tokens, tokens, None
        return
    cumulative = SimpleNamespace(stream_id=row["stream_id"], reasoning=tokens.get("reasoning", 0), tokens=codex_ledger_buckets(tokens))
    def rows(table):
        return many(c, f"SELECT * FROM {table} WHERE host=? AND native_session_id=?", identity)
    responses = [CodexRow(r, pricing) for r in rows("v2_usage_codex_responses")]
    proof = [ProofRow(r) for r in rows("v2_usage_codex_thread_proof")]
    flags = {r["flag"]: 1 for r in rows("v2_usage_codex_thread_flags")}
    conflict = one(c, """SELECT conflict FROM v2_usage_identity WHERE host=? AND provider='codex'
                       AND native_session_id=?""", identity)
    session = CodexSession(host, native, cumulative, responses, (None, "unknown"), proof, flags,
                           conflict and conflict["conflict"])
    if (flags or conflict and conflict["conflict"] or session.cls == "unverifiable" and live_proof_rows(session) is None
            or session.cls == "reconciled" and sum(r.reasoning for r in responses) != tokens.get("reasoning", 0)):
        yield None, None, None, {}, {}, "unverifiable_session"
        return
    for r in responses:
        v = r.vector()
        native_fields = dict(input_total=v["input"], cached_input=v["cached_input"], reasoning=v["reasoning_output"],
                             output=v["output"], cache_write=v["cache_write_input"])
        yield r.response_id, r.observed, r.model, native_fields, r.tokens, None
    if session.cls == "partial":
        # A cumulative remainder has no event boundary. Only a dedicated seat's lifetime can own it.
        delta = session.unreconciled
        reason = tokens.get("reasoning", 0) - sum(r.reasoning for r in responses)
        if reason < 0 or reason > delta["output"]:
            yield None, None, None, {}, {}, "counter_regression"
        else:
            yield "cumulative", None, None, dict(input_total=delta["uncached_input"] + delta["cache_read"],
                    cached_input=delta["cache_read"], output=delta["output"], reasoning=reason,
                    cache_write=delta["cache_write"]), delta, None


def reconcile(c, host, ident, *, run=None, since=None, until=None):
    """Use one native snapshot, including every competing claim, before slicing a window."""
    if c.in_transaction:
        return _snapshot(c, ident, run, since, until)
    c.execute("BEGIN DEFERRED")
    try:
        return _snapshot(c, ident, run, since, until)
    finally:
        c.rollback()


def _snapshot(c, ident, run, since, until):
    from tools.usage_reporting import ApiPrices
    prices = ApiPrices()
    # The reconciliation helper also supports proxy pricing. It is deliberately disabled here.
    pricing = SimpleNamespace(dollars=lambda *_: None)
    require(all(x is None or type(x) in (float, int) for x in (since, until))
            and (since is None or until is None or until > since), "window")
    attempts = many(c, """SELECT a.*,r.id FROM learning_attempt a JOIN learning_run r USING(run)
                          ORDER BY a.started,a.attempt""")
    owned, seats, claims, missing = {}, defaultdict(list), defaultdict(dict), defaultdict(set)
    unassigned, at, candidates = set(), [], defaultdict(list)
    for a in attempts:
        aid = a["attempt"]
        if a["id"] == ident and (not run or run == a["run"]):
            owned[aid] = dict(attempt=aid, run=a["run"], kind=a["kind"], state=a["state"], known=0,
                              models={}, known_cost_usd=0.0, unpriced_tokens=0)
        if a["state"] == "not_sent":
            continue
        if a["actor"]:
            seats[a["actor"], a["seat_generation"]].append(a)
        elif a["state"] != "not_sent":
            missing[aid].add("unbound")
    for seat, members in seats.items():
        # Retrieve all competing claims for this seat, including retired loops and failed attempts.
        ledger = many(c, "SELECT * FROM v2_usage_records WHERE stream_id=? AND generation=?", seat)
        state = one(c, "SELECT updated_at,reasons FROM v2_usage_state WHERE stream_id=? AND generation=?", seat)
        seen = set()
        bounds = one(c, """SELECT created_at,closed_at FROM v2_session_generation_history
                       WHERE host||':'||session_name=? AND generation=?""", seat)
        opened = moment(bounds["created_at"]) if bounds else None
        closed = moment(bounds["closed_at"]) if bounds else None
        for a in members:
            if a["attempt"] in owned and state:
                at.append(state["updated_at"])
            if not a["finished"] and a["state"] in ("reserved", "running"):
                missing[a["attempt"]].add("in_progress")
            if not ledger or not state or json.loads(state["reasons"]):
                missing[a["attempt"]].add("ledger_coverage")
            if a["shared"] and not json.loads(a["records"]):
                missing[a["attempt"]].add("no_event_proof")
        for row in ledger:
            native = row["native_session_id"]
            provider = row["provider"]
            for event, observed, model, fields, buckets, gap in observations(c, row, pricing):
                token = fingerprint([provider, native, event])
                if gap:
                    for a in members:
                        missing[a["attempt"]].add(gap)
                    continue
                event_at = observed.timestamp() if hasattr(observed, "timestamp") else observed
                if event_at is not None and (opened and event_at < opened.timestamp() or closed and event_at >= closed.timestamp()):
                    for a in members:
                        missing[a["attempt"]].add("outside_generation")
                    continue
                for a in members:
                    if a["attempt"] in owned and a["shared"] and event_at is not None and (
                            not a["started"] or a["started"] <= event_at) and (not a["finished"] or event_at < a["finished"]):
                        candidates[a["attempt"]].append(dict(event=token, observed=event_at, provider=provider))
                seen.add(token)
                if all(a["shared"] for a in members) and not any(token in json.loads(a["records"]) for a in members):
                    if any(a["attempt"] in owned and not json.loads(a["records"]) for a in members):
                        unassigned.add(token)
                    continue
                for a in members:
                    aid = a["attempt"]
                    if a["shared"] and (token not in json.loads(a["records"]) or event == "cumulative"):
                        continue
                    if a["shared"] and (event_at is None or a["started"] and event_at < a["started"]
                                        or a["finished"] and event_at >= a["finished"]):
                        missing[aid].add("unproved_boundary")
                        if aid in owned:
                            unassigned.add(token)
                        continue
                    if not a["shared"] and len(members) != 1:
                        missing[aid].add("seat_reused")
                        continue
                    if token in claims and aid in claims[token] and claims[token][aid] != (provider, model, fields, buckets, event_at):
                        missing[aid].add("identity_conflict")
                        if aid in owned:
                            unassigned.add(token)
                    claims[token][aid] = (provider, model, fields, buckets, event_at)
        for a in members:
            if set(json.loads(a["records"])) - seen:
                missing[a["attempt"]].add("late_or_missing")
    for token, owners in claims.items():
        if len(owners) != 1 or token in unassigned:
            for aid in owners:
                missing[aid].add("overlap")
                if aid in owned:
                    unassigned.add(token)
            continue
        aid, (provider, model, fields, buckets, when) = next(iter(owners.items()))
        if aid not in owned:
            continue
        if when is None and (since is not None or until is not None):
            missing[aid].add("untimed")
            continue
        if since is not None and when < since or until is not None and when >= until:
            continue
        entry = owned[aid]
        name = provider + "/" + (model or "unknown")
        components = entry["models"].setdefault(name, Counter())
        components.update(fields)
        total = (fields["input_total"] + fields["output"] if provider == "codex" else sum(fields.values()))
        entry["known"] += total
        cost = prices.amount(SimpleNamespace(provider=provider, tokens=buckets), model)
        if cost is None:
            entry["unpriced_tokens"] += total
        else:
            entry["known_cost_usd"] += float(cost)
    for aid, detail in owned.items():
        detail["missing"] = sorted(missing[aid])
        if candidates[aid]:
            detail["event_candidates"] = candidates[aid]
    incomplete = any(v["missing"] for v in owned.values())
    subtotal = sum(v["known"] for v in owned.values())
    unpriced = sum(v["unpriced_tokens"] for v in owned.values())
    price = sum(v["known_cost_usd"] for v in owned.values())
    return dict(attempts=list(owned.values()), known_tokens=subtotal, total_tokens=None if incomplete else subtotal,
                incomplete=incomplete, unattributed=len(unassigned), freshness=min(at, default=None),
                pricing_version=prices.basis["date"], known_cost_usd=price, unpriced_tokens=unpriced,
                estimated_api_usd=None if incomplete or unpriced else price)
