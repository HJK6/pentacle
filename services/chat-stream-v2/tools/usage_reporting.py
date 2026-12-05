"""Observed token usage and list-price estimates for work items, seats and the fleet."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

RATE_PATH = Path(__file__).with_name('usage_rollup_config') / 'api_prices_2026-12-05.json'
COORDINATION_ROLES = {'advisor', 'nexus', 'router'}
PROVIDERS = ('claude', 'codex')


def object_json(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


@dataclass
class ReportingMetadata:
    bindings: dict = field(default_factory=dict)
    coordination: set = field(default_factory=set)
    bounds: dict = field(default_factory=dict)
    reasons: dict = field(default_factory=dict)

    def load(self, conn, tables, parse_ts):
        if 'v2_account_session_bindings' in tables:
            for stream, generation, raw in conn.execute(
                    'SELECT stream_id,generation,data FROM v2_account_session_bindings'):
                self.bindings[(stream, generation)] = object_json(raw)
        if 'v2_session_generation_history' in tables:
            for host, name, generation, start, end in conn.execute(
                    'SELECT host,session_name,generation,created_at,closed_at FROM v2_session_generation_history'):
                self.bounds[(f'{host}:{name}', generation)] = (parse_ts(start), parse_ts(end))
        if 'v2_usage_state' in tables:
            for stream, generation, raw in conn.execute('SELECT stream_id,generation,reasons FROM v2_usage_state'):
                try:
                    reasons = json.loads(raw)
                except (TypeError, ValueError):
                    reasons = None
                if isinstance(reasons, list):
                    self.reasons[(stream, generation)] = tuple(reason for reason in reasons if isinstance(reason, str))
        for table, columns, where in (
            ('v2_assistant_direct_binding', 'stream_id,generation', ''),
            ('v2_advisor_sessions', 'stream_id,generation', ''),
            ('v2_assistant_composite_lanes', 'bound_stream_id,bound_generation', 'WHERE work_state IS NOT NULL'),
        ):
            if table in tables and self.has_columns(conn, table, columns, where):
                self.coordination.update((stream, generation) for stream, generation in
                                         conn.execute(f'SELECT {columns} FROM {table} {where}')
                                         if stream and generation)
        for table, columns, where, fields in (
            ('v2_assistant_rebind_audit', 'old_binding_json,new_binding_json', "WHERE outcome='ok'", None),
            ('v2_work_lane_events', 'payload_json', "WHERE operation IN ('adopt','set_lead','lead_handoff')",
             ('lead', 'prior_lead', 'from', 'to')),
        ):
            if table not in tables:
                continue
            for row in conn.execute(f'SELECT {columns} FROM {table} {where}'):
                for raw in row:
                    payload = object_json(raw)
                    pointers = [payload] if fields is None else [payload.get(key) for key in fields]
                    for pointer in pointers:
                        if isinstance(pointer, dict) and pointer.get('stream_id') and pointer.get('generation'):
                            self.coordination.add((pointer['stream_id'], pointer['generation']))

    @staticmethod
    def has_columns(conn, table, columns, where):
        required = set(columns.split(','))
        if where:
            required.add('work_state')
        return required <= {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}


class ApiPrices:
    def __init__(self):
        data = json.loads(RATE_PATH.read_text(), parse_float=Decimal)
        self.basis = {k: data[k] for k in ('label', 'date', 'currency', 'basis', 'sources')}
        self.models = data['models']

    def amount(self, row, model):
        rate = self.models.get(model)
        if not rate or rate['provider'] != row.provider:
            return None
        rates = rate['rates']
        if any(value and bucket not in rates for bucket, value in row.tokens.items()):
            return None
        return sum(value * rates[bucket] for bucket, value in row.tokens.items() if value) / Decimal(1_000_000)


@dataclass
class Totals:
    tokens: Counter = field(default_factory=Counter)
    priced_tokens: int = 0
    rows: int = 0
    priced_rows: int = 0
    usd: Decimal = Decimal(0)

    def add(self, row, usd):
        self.rows += 1
        self.tokens.update(row.tokens)
        if usd is not None:
            self.priced_rows += 1
            self.priced_tokens += row.total
            self.usd += usd

    def result(self):
        total = sum(self.tokens.values())
        return {'total_tokens': total, 'tokens': dict(sorted(self.tokens.items())), 'records': self.rows,
                'estimated_api_price_usd': float(round(self.usd, 9)) if self.priced_rows else None,
                'priced_tokens': self.priced_tokens, 'unpriced_tokens': total - self.priced_tokens}


class UsageSummary:
    def __init__(self):
        self.total = Totals()
        self.providers = {name: Totals() for name in PROVIDERS}
        self.accounts = defaultdict(Totals)
        self.account_sources = defaultdict(Counter)
        self.roles = defaultdict(Totals)
        self.unknown_roles = Counter()
        self.attributed = defaultdict(Counter)
        self.withheld = defaultdict(Counter)
        self.coverage_reasons = set()

    def add(self, row, usd, *, account, account_source, role, role_cause, model, attribution):
        self.total.add(row, usd)
        self.providers[row.provider].add(row, usd)
        key = (row.provider, account)
        self.accounts[key].add(row, usd)
        self.account_sources[key][account_source] += row.total
        self.roles[(row.provider, role, model)].add(row, usd)
        self.attributed[row.provider][attribution] += row.total
        if role_cause:
            self.unknown_roles[role_cause] += row.total

    def result(self):
        providers = []
        for name, total in self.providers.items():
            providers.append({'provider': name, **total.result(),
                              'by_attribution': dict(self.attributed[name]),
                              'withheld_tokens': dict(self.withheld[name]),
                              'by_account': [
                                  {'account_id': account, **stats.result(),
                                   'account_source_tokens': dict(self.account_sources[(provider, account)])}
                                  for (provider, account), stats in sorted(self.accounts.items()) if provider == name
                              ]})
        return {**self.total.result(), 'by_provider': providers,
                'by_role_model': [{'provider': provider, 'role': role, 'model': model, **stats.result()}
                                  for (provider, role, model), stats in sorted(self.roles.items())],
                'unknown_role_tokens': dict(self.unknown_roles),
                'coverage_reasons': sorted({'history_not_verified'} | self.coverage_reasons)}


def live_proof_rows(session):
    """Place response rows only if their own-thread proofs form an exact chain from zero."""
    if session.cumulative is None or not session.proof or session.flags or session.account_state == 'conflict':
        return None
    if any(not proof.valid or proof.source != 'live' for proof in session.proof):
        return None
    responses = {row.response_id: row for row in session.responses}
    proofs = {proof.response_id: proof for proof in session.proof}
    if len(responses) != len(session.responses) or len(proofs) != len(session.proof) or responses.keys() != proofs.keys():
        return None

    # Each nonzero delta strictly increases the sum. At the same vector the one
    # nonzero delta (if any) must precede zero deltas, regardless of arrival order.
    vectors = [(proof.vector, responses[key]) for key, proof in proofs.items()]
    vectors.sort(key=lambda pair: (sum(pair[0].values()), -sum(pair[1].vector().values())))
    previous = dict.fromkeys(vectors[0][0], 0)
    placed = []
    for vector, row in vectors:
        delta = row.vector()
        if (any(value < 0 for value in delta.values()) or delta['cached_input'] > delta['input']
                or delta['reasoning_output'] > delta['output']
                or any(previous[k] + delta[k] != value for k, value in vector.items())):
            return None
        previous = vector
        placed.append(row)
    terminal = {'uncached_input': previous['input'] - previous['cached_input'],
                'cache_read': previous['cached_input'], 'cache_write': previous['cache_write_input'],
                'output': previous['output']}
    if (any(value > terminal.get(bucket, 0) for bucket, value in session.cumulative.items())
            or session.cumulative_record.reasoning > previous['reasoning_output']):
        return None
    return placed


class UsageReport:
    def __init__(self, ctx, attribute, specs, stream, account_aliases):
        self.ctx = ctx
        self.src = ctx.src
        self.metadata = self.src.reporting
        self.prices = ApiPrices()
        self.account_aliases = account_aliases
        self.fleet = UsageSummary()
        self.coordination = UsageSummary()
        self.coordinators = defaultdict(UsageSummary)
        self.items = {spec_id: UsageSummary() for spec_id in specs}
        self.stream_id = stream
        self.stream = UsageSummary()
        self.known_stream = stream in self.src.seats or stream in ctx.records_by_stream
        self.coordination_keys = self.metadata.coordination | {
            (seat.stream_id, seat.generation) for seat in self.src.seats.values() if self.is_coordinator(seat)
        }
        dedicated = {seat.stream_id for seat in self.src.seats.values() if seat.generation
                     and (seat.stream_id, seat.generation) not in self.coordination_keys}
        self.attribution = attribute(self.src.seats, dedicated=dedicated)

    @staticmethod
    def is_coordinator(seat):
        return (seat.role or '').lower() in COORDINATION_ROLES or len(seat.specs) > 1

    def account(self, key, row, seat, account, state):
        if state == 'conflict':
            return 'conflict', 'transcript_identity_conflict'
        bound = self.metadata.bindings.get(key)
        if bound is None and seat:
            bound = seat.account_binding
        bound_id = None
        if bound and bound.get('host') == row.host and bound.get('provider') == row.provider:
            bound_id = bound.get('pool_id' if row.provider == 'claude' else 'provider_id')
            bound_id = bound_id if isinstance(bound_id, str) and bound_id else None
        if row.provider == 'codex' and bound_id:
            bound_id = self.account_aliases.get(bound_id, bound_id)
        if account and bound_id and account != bound_id:
            return 'conflict', 'transcript_binding_disagreement'
        if account:
            return account, 'transcript_alias' if state == 'aliased' else 'transcript'
        if bound_id:
            return bound_id, 'managed_binding'
        if bound:
            return 'unknown', 'managed_binding_missing_or_mismatched_identity'
        return 'unknown', 'missing_transcript_identity_and_managed_binding'

    def destinations(self, key):
        stream, generation = key
        seat = self.src.seats.get(stream)
        if not seat or not generation or seat.generation != generation:
            seat = None
        scopes = [self.fleet]
        if stream is not None and stream == self.stream_id:
            scopes.append(self.stream)
        if key in self.coordination_keys:
            return seat, 'coordination', [*scopes, self.coordination, self.coordinators[stream]]
        spec, _ = self.attribution.get(stream, (None, False)) if seat else (None, False)
        if spec:
            if spec in self.items:
                scopes.append(self.items[spec])
            return seat, 'item', scopes
        return seat, 'unattributed', scopes

    def within(self, observed):
        return (observed is not None
                and (self.ctx.since is None or self.ctx.since <= observed)
                and (self.ctx.until is None or observed < self.ctx.until))

    def observe(self, row, key, seat, attribution, scopes, account, account_state):
        model = row.model or (seat.verified_model if seat else None) or 'unknown'
        role = seat.role if seat and seat.role else 'unknown'
        role_cause = None if role != 'unknown' else ('role_missing' if seat else 'generation_metadata_missing')
        account_id, source = self.account(key, row, seat, account, account_state)
        usd = self.prices.amount(row, model)
        for scope in scopes:
            scope.add(row, usd, account=account_id, account_source=source, role=role, role_cause=role_cause,
                      model=model, attribution=attribution)
            scope.coverage_reasons.update(self.metadata.reasons.get(key, ()))

    def withhold(self, scopes, key, provider, reason, tokens):
        if not tokens:
            return
        for scope in scopes:
            scope.withheld[provider][reason] += tokens
            scope.coverage_reasons.update(self.metadata.reasons.get(key, ()))

    def claude(self):
        # Newer live copies take precedence if both databases carry a ledger row.
        records = {(row.host, row.native, row.key): row for row in self.src.records if row.provider == 'claude'}
        for row in records.values():
            if row.observed is not None and not self.within(row.observed):
                continue
            key = (row.stream_id, row.generation)
            seat, attribution, scopes = self.destinations(key)
            if row.observed is None:
                self.withhold(scopes, key, 'claude', 'missing_timestamp_or_provenance', row.total)
            else:
                self.observe(row, key, seat, attribution, scopes, row.account, row.account_state)

    def codex(self):
        for session in self.src.codex:
            owner = session.cumulative_record
            key = (owner.stream_id, owner.generation) if owner else (None, None)
            seat, attribution, scopes = self.destinations(key)
            start, end = self.metadata.bounds.get(key, (None, None))
            rows = session.placed
            if session.cls == 'unverifiable':
                rows = live_proof_rows(session)
                if rows is None:
                    for row in session.responses:
                        if self.within(row.observed):
                            self.withhold(scopes, key, 'codex', 'unverified_response_chain', row.total)
                        elif row.observed is None:
                            self.withhold(scopes, key, 'codex', 'unverified_response_without_timestamp', row.total)
                    ledger_excess = sum(session.unverifiable.values()) - sum(session.received.values())
                    self.withhold(scopes, key, 'codex', 'unverified_cumulative_remainder', ledger_excess)
                    continue
            self.withhold(scopes, key, 'codex', 'missing_timestamp', sum(session.untimed.values()))
            self.withhold(scopes, key, 'codex', 'unreconciled_cumulative_remainder', sum(session.unreconciled.values()))
            for row in rows:
                if row.observed is None:
                    self.withhold(scopes, key, 'codex', 'missing_timestamp', row.total)
                elif self.within(row.observed):
                    if (start is not None and row.observed < start) or (end is not None and end <= row.observed):
                        self.withhold(scopes, key, 'codex', 'outside_owner_generation', row.total)
                    else:
                        self.observe(row, key, seat, attribution, scopes, session.account, session.account_state)

    def populate(self, result):
        self.claude()
        self.codex()
        result['api_price_basis'] = self.prices.basis
        fleet = result['fleet_totals']
        fleet['usage'] = self.fleet.result()
        fleet['coordination'] = self.coordination.result()
        fleet['coordination']['by_stream'] = [
            {'stream_id': stream, **usage.result()} for stream, usage in sorted(self.coordinators.items())
        ]
        for spec in result.get('specs', ()):
            spec['usage'] = self.items[spec['spec_id']].result()
        if self.stream_id:
            result['stream'] = {'stream_id': self.stream_id,
                                'status': 'known' if self.known_stream else 'unknown_stream',
                                'usage': self.stream.result()}
        return set(account for _, account in self.fleet.accounts if account not in ('unknown', 'conflict'))


def report_lines(label, usage, price_date, *, groups=False):
    def price(amount):
        return 'unavailable' if amount is None else f'USD {amount:,.4f}'

    yield (f"{label}  {usage['total_tokens']:,} observed tokens  "
           f"Estimated API price ({price_date}) {price(usage['estimated_api_price_usd'])}")
    if usage['unpriced_tokens']:
        yield f"  {usage['unpriced_tokens']:,} tokens without a price"
    for provider in usage['by_provider']:
        yield f"  {provider['provider']}  {provider['total_tokens']:,} observed tokens"
        for account in provider['by_account']:
            sources = ', '.join(f"{source}={tokens:,}" for source, tokens in account['account_source_tokens'].items())
            yield f"    account {account['account_id']}  {account['total_tokens']:,} tokens ({sources})"
        if provider['withheld_tokens']:
            yield '    withheld  ' + ', '.join(f'{cause}={tokens:,}'
                                               for cause, tokens in provider['withheld_tokens'].items())
    if groups:
        for row in usage['by_role_model']:
            yield (f"  {row['role']} / {row['provider']} / {row['model']}  {row['total_tokens']:,} tokens  "
                   f"Estimated API price {price(row['estimated_api_price_usd'])}")
        if usage['unknown_role_tokens']:
            yield '  unknown role  ' + ', '.join(f'{cause}={tokens:,}'
                                                 for cause, tokens in usage['unknown_role_tokens'].items())
    yield "  Coverage includes observed usage. Historical coverage remains unverified."
