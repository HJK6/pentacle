"""Cross-provider usage reports exercised through the rollup and real ledger schema."""
from __future__ import annotations

import json

import pytest

import usage_rollup as ur
from test_usage_rollup import OPUS, out
from test_usage_rollup_codex import Cx, at

HOST = 'usage-fixture'
SPEC = 'spec_demo__usage'
OTHER = 'spec_demo__other'
SOL = 'gpt-6.2-sol'
CLAUDE_ACCOUNT = '00000000-0000-4000-8000-0000000000a1'
CODEX_ACCOUNT = '00000000-0000-4000-8000-0000000000a2'


def seat(cx, name, provider='claude', role=None, specs=(SPEC,), *, binding=None):
    sid = f'{HOST}:{name}'
    cx.seat(sid, created=at(0), provider=provider, specs=specs)
    cx.conn.execute('INSERT INTO v2_session_generations VALUES (?,?,?)', (HOST, name, 'g'))
    cx.conn.execute('UPDATE sessions SET role=? WHERE session_name=?', (role, name))
    if binding:
        data = json.dumps({'provider': provider, 'host': HOST, 'pool_id': binding,
                           'provider_id': binding if provider == 'codex' else 'claude-user'})
        cx.conn.execute('INSERT INTO v2_account_session_bindings VALUES (?,?,?,?)', (sid, 'g', name, data))
    return sid


def proof(cx, native, responses):
    cx.conn.executemany(
        """INSERT INTO v2_usage_codex_thread_proof
           VALUES (?,?,?,NULL,?,?,?,?,?,'live',?)""",
        [(HOST, native, rid, *vector, observed) for rid, vector, observed in responses],
    )


def by(rows, field):
    return {row[field]: row for row in rows}


@pytest.fixture
def ledger(tmp_path):
    cx = Cx(tmp_path)
    cx.item(SPEC)
    cx.item(OTHER)
    return cx


def test_completed_item_and_fleet_share_provider_totals_and_dated_price(ledger):
    claude = seat(ledger, 'planner', role='planner', binding=CLAUDE_ACCOUNT)
    codex = seat(ledger, 'builder', 'codex', 'lead', binding=CODEX_ACCOUNT)
    ledger.rec(claude, dict.fromkeys(ur.BUCKETS, 1_000_000), host=HOST, observed=at(0), native='plan')
    ledger.rec(claude, out(500), host=HOST, observed=at(60), native='plan')
    ledger.session('build', [(at(25), SOL, 1_000_000, 800_000, 200_000, 100_000)],
                   stream=codex, host=HOST, account=CODEX_ACCOUNT,
                   cumulative={'input_total': 900_000, 'cached_input': 750_000,
                               'output': 150_000, 'reasoning': 80_000})
    proof(ledger, 'build', [('resp_1', (1_000_000, 800_000, 0, 200_000, 100_000), at(25))])

    result = ledger.run('--spec', SPEC, '--since', at(0), '--until', at(60))
    assert result['api_price_basis']['label'] == 'Estimated API price'
    assert result['api_price_basis']['date'] == '2026-12-05'
    assert result['specs'][0]['work_item']['status'] == 'completed'
    item = result['specs'][0]['usage']
    groups = by(item['by_role_model'], 'role')
    assert (groups['planner']['model'], groups['planner']['total_tokens']) == (OPUS, 4_000_000)
    assert (groups['lead']['model'], groups['lead']['total_tokens']) == (SOL, 1_200_000)
    assert groups['planner']['estimated_api_price_usd'] == pytest.approx(29.20)
    assert groups['lead']['estimated_api_price_usd'] == pytest.approx(2.48)
    assert item['estimated_api_price_usd'] == pytest.approx(31.68)

    fleet = by(result['fleet_totals']['usage']['by_provider'], 'provider')
    cl = by(fleet['claude']['by_account'], 'account_id')
    co = by(fleet['codex']['by_account'], 'account_id')
    assert cl[CLAUDE_ACCOUNT]['account_source_tokens'] == {'managed_binding': 4_000_000}
    assert co[CODEX_ACCOUNT]['account_source_tokens'] == {'transcript': 1_200_000}
    assert co[CODEX_ACCOUNT]['total_tokens'] == 1_200_000
    assert 'Estimated API price' in ur.render_text(result)
    assert '2026-12-05' in ur.render_text(result)

    redacted = json.dumps(ledger.run('--spec', SPEC, '--redact'))
    assert CLAUDE_ACCOUNT not in redacted
    assert CODEX_ACCOUNT not in redacted


@pytest.mark.parametrize(('model', 'proxy', 'api'), [
    # uncached_input, cache_write, cache_read, output (ur.BUCKETS), USD per million tokens
    ('claude-opus-5-6', (15, 18.75, 1.5, 75), (4, 5, 0.2, 20)),
    ('claude-sonnet-5-6', (3, 3.75, 0.3, 15), (2, 2.5, 0.1, 10)),
    ('claude-opus-5-5', (15, 18.75, 1.5, 75), (4, 5, 0.2, 20)),
    ('claude-sonnet-5-5', (3, 3.75, 0.3, 15), (2, 2.5, 0.1, 10)),
    ('claude-opus-4-8', (15, 18.75, 1.5, 75), (5, 6.25, 0.5, 25)),
])
def test_claude_generations_keep_proxy_weights_apart_from_api_prices(ledger, model, proxy, api):
    for name, bucket in zip('abcd', ur.BUCKETS):
        stream = seat(ledger, name, role=bucket)
        ledger.rec(stream, {**out(0), bucket: 1_000_000}, host=HOST, observed=at(0), native=name, model=model)
    spec = ledger.run('--spec', SPEC)['specs'][0]
    roles = by(spec['usage']['by_role_model'], 'role')
    assert {role: row['model'] for role, row in roles.items()} == dict.fromkeys(ur.BUCKETS, model)
    assert [roles[b]['estimated_api_price_usd'] for b in ur.BUCKETS] == pytest.approx(api)
    assert spec['claude']['dollars'] == pytest.approx(sum(proxy))
    assert spec['claude']['unpriced_tokens'] == spec['usage']['unpriced_tokens'] == 0
    weights = ur.Pricing.load(ur.PRICING_PATH).rates[model]
    assert [weights[b] for b in ur.BUCKETS] == pytest.approx(proxy)


def test_coordination_stays_out_of_items_and_seat_query_includes_generations(ledger):
    lead = seat(ledger, 'lead', role='lead')
    fd = seat(ledger, 'front-desk', role='lead')
    ledger.conn.execute('INSERT INTO v2_assistant_direct_binding VALUES (?,?,?,?,?)',
                        ('assistant', fd, 'g', 1, at(0)))
    coordinated = {
        fd: 20,
        seat(ledger, 'nexus', role='nexus', specs=(SPEC, OTHER)): 30,
        seat(ledger, 'multi-lead', role='lead', specs=(SPEC, OTHER)): 40,
        seat(ledger, 'untyped', specs=(SPEC, OTHER)): 50,
        seat(ledger, 'router', role='router'): 60,
    }
    advisor = seat(ledger, 'advisor')
    ledger.conn.execute("""INSERT INTO v2_advisor_sessions
                        (ruling_request_id,attempt,stream_id,generation,guidelines_identity,started_at,payload)
                        VALUES ('advice',1,?,'g','guidelines',0,'{}')""", (advisor,))
    coordinated[advisor] = 9
    for sid, tokens in {lead: 10, **coordinated}.items():
        ledger.rec(sid, out(tokens), host=HOST, observed=at(20), native=sid)
    ledger.rec(fd, out(7), host=HOST, observed=at(15), native=fd)
    ledger.conn.execute("UPDATE v2_usage_records SET generation='old' WHERE generation='g' AND stream_id=?",
                        (fd,))
    ledger.conn.execute("UPDATE v2_usage_records SET generation='g' WHERE record_key='msg_000002'")
    ledger.conn.execute("""INSERT INTO v2_assistant_rebind_audit
                        (request_id,payload_digest,actor_stream_id,actor_generation,old_binding_json,
                         new_binding_json,outcome,created_at,binding_name)
                        VALUES (?,?,?,?,?,?, 'ok',?,?)""",
                        ('bind', 'digest', fd, 'g', json.dumps({'stream_id': fd, 'generation': 'old'}),
                         json.dumps({'stream_id': fd, 'generation': 'g'}), at(16), 'assistant'))

    result = ledger.run('--spec', SPEC, OTHER, '--stream', fd, '--since', at(15), '--until', at(30))
    assert [item['usage']['total_tokens'] for item in result['specs']] == [10, 0]
    fleet = result['fleet_totals']
    assert fleet['usage']['total_tokens'] == 226
    assert fleet['coordination']['total_tokens'] == 216
    assert fleet['usage']['by_provider'][0]['by_attribution'] == {'item': 10, 'coordination': 216}
    assert by(fleet['coordination']['by_stream'], 'stream_id')[fd]['total_tokens'] == 27
    assert result['stream']['status'] == 'known'
    assert result['stream']['usage']['total_tokens'] == 27
    assert ledger.run('--stream', f'{HOST}:missing')['stream']['status'] == 'unknown_stream'
    assert ledger.run('--stream', lead, '--since', at(50))['stream']['usage']['total_tokens'] == 0


def test_withheld_proof_and_unresolved_accounts_keep_named_causes(ledger):
    claude = seat(ledger, 'writer', role='lead', binding=CLAUDE_ACCOUNT)
    codex = seat(ledger, 'builder', 'codex', 'worker')
    ledger.rec(claude, out(11), host=HOST, observed=at(5), native='conflict')
    ledger.ident('conflict', None, host=HOST, conflict=1)
    ledger.rec(claude, out(17), host=HOST, observed=at(6), native='unpriced', model='unpublished')
    ledger.rec(claude, out(19), host=HOST, observed=None, native='no-time')
    ledger.session('bad-proof', [(at(7), SOL, 200, 100, 10, 5)], stream=codex,
                   account=None, cumulative={'input_total': 100, 'cached_input': 50, 'output': 5, 'reasoning': 3})
    proof(ledger, 'bad-proof', [('resp_1', (201, 100, 0, 10, 5), at(7))])

    result = ledger.run('--spec', SPEC, '--since', at(0), '--until', at(30))['specs'][0]['usage']
    fleet = by(result['by_provider'], 'provider')
    assert fleet['claude']['withheld_tokens'] == {'missing_timestamp_or_provenance': 19}
    assert fleet['codex']['withheld_tokens'] == {'unverified_response_chain': 210}
    assert result['unpriced_tokens'] == 17
    accounts = by(fleet['claude']['by_account'], 'account_id')
    assert accounts['conflict']['account_source_tokens'] == {'transcript_identity_conflict': 11}
    assert accounts[CLAUDE_ACCOUNT]['total_tokens'] == 17


def test_old_generation_keeps_account_without_inheriting_item_or_role(ledger):
    sid = seat(ledger, 'reopened', role='qa', binding=CLAUDE_ACCOUNT)
    ledger.rec(sid, out(15), host=HOST, observed=at(5), native='old')
    ledger.conn.execute("UPDATE v2_usage_records SET generation='old' WHERE native_session_id='old'")
    ledger.rec(sid, out(25), host=HOST, observed=at(10), native='new')
    old_binding = json.dumps({'provider': 'claude', 'host': HOST, 'pool_id': 'old-org'})
    ledger.conn.execute('INSERT INTO v2_account_session_bindings VALUES (?,?,?,?)',
                        (sid, 'old', 'old-binding', old_binding))
    result = ledger.run('--spec', SPEC, '--stream', sid)
    assert result['specs'][0]['usage']['total_tokens'] == 25
    stream = result['stream']['usage']
    assert stream['unknown_role_tokens'] == {'generation_metadata_missing': 15}
    accounts = by(stream['by_provider'][0]['by_account'], 'account_id')
    assert accounts['old-org']['total_tokens'] == 15
    assert accounts[CLAUDE_ACCOUNT]['total_tokens'] == 25


def test_live_proof_chain_places_zero_delta_and_excludes_rows_after_close(ledger):
    sid = seat(ledger, 'builder', 'codex', 'lead')
    ledger.conn.execute("""INSERT INTO v2_session_generation_history
                        (host,session_name,generation,provider,created_at,precision,closed_at)
                        VALUES (?,'builder','g','codex',?,'ms',?)""", (HOST, at(0), at(10)))
    ledger.session('rollout', [(at(8), SOL, 100, 60, 10, 2), (at(7), SOL, 0, 0, 0, 0),
                               (at(10), SOL, 30, 20, 1, 1)], stream=sid, host=HOST, account=None,
                   cumulative={'input_total': 80, 'cached_input': 55, 'output': 7, 'reasoning': 2})
    proof(ledger, 'rollout', [('resp_1', (100, 60, 0, 10, 2), at(8)),
                              ('resp_2', (100, 60, 0, 10, 2), at(7)),
                              ('resp_3', (130, 80, 0, 11, 3), at(10))])
    result = ledger.run('--stream', sid)['stream']['usage']['by_provider'][1]
    assert result['total_tokens'] == 110
    assert result['records'] == 2
    assert result['withheld_tokens'] == {'outside_owner_generation': 31}
    assert result['by_account'][0]['account_source_tokens'] == {
        'missing_transcript_identity_and_managed_binding': 110,
    }
