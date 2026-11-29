"""Amendment-1 synthetic writer and verifier evidence, never live fixtures."""
import copy
import pytest
from deploy import restoration as r
from deploy import coordinated as c
from .test_deploy_prior_ancestry import BINDING, PRIOR, ANCESTOR, sealed_receipt, forward_qualified, with_ancestry


def ordinary(tmp_path, target=PRIOR):
    path = tmp_path / 'receipt.json'
    receipt = sealed_receipt(path, PRIOR)
    stamp = with_ancestry(forward_qualified(target), str(path))
    stamp['prior_sha'] = PRIOR
    r.complete_ordinary_qualification(stamp, receipt['receipt_sha256'])
    return stamp


@pytest.mark.parametrize('target', [PRIOR, ANCESTOR])
def test_new_writer_roundtrip(tmp_path, target):
    stamp = ordinary(tmp_path, target)
    result = r.qualified_prior(stamp, target, [BINDING])
    assert result['ancestry_receipt'] == stamp['coordinated_receipt']
    assert 'receipt' not in result
    retained = r.qualification_stamp(stamp)
    assert r.qualified_prior(retained, target, [BINDING])['ancestry_receipt'] == result['ancestry_receipt']


def test_actual_old_same_target_shape_stays_rejected(tmp_path):
    sealed_receipt(tmp_path/'receipt.json', PRIOR)
    stamp = with_ancestry(fleet_stamp(PRIOR), str(tmp_path/'receipt.json'))
    stamp['prior_qualification']['stamp']['fleet_smoke'] = {'outcome':'failed', 'cells':[]}
    with pytest.raises(c.Invalid):
        r.qualified_prior(stamp, PRIOR, [BINDING])


def fleet_stamp(sha):
    stamp = forward_qualified(sha)
    stamp['fleet_smoke']['cells'] = []
    for host in ('fixture', 'peer'):
        for provider in ('claude', 'codex'):
            binding = dict(BINDING, host=host, provider=provider)
            for mode in ('prompted', 'promptless'):
                stamp['fleet_smoke']['cells'].append(dict(host=host, provider=provider,
                    prompt_mode=mode, outcome='passed', account_binding=binding))
    return stamp


@pytest.mark.parametrize('field', ['version', 'kind', 'sha', 'prior_sha', 'receipt', 'receipt_sha256', 'qualification_sha256'])
@pytest.mark.parametrize('operation', ['remove', 'alter'])
def test_record_each_field_rejected(tmp_path, field, operation):
    stamp = ordinary(tmp_path)
    if operation == 'remove': del stamp['ordinary_provenance'][field]
    else: stamp['ordinary_provenance'][field] = 'bad'
    with pytest.raises(c.Invalid): r.qualified_prior(stamp, PRIOR, [BINDING])


@pytest.mark.parametrize('field', ('host', 'provider', 'alias', 'generation', 'executable_sha256', 'version'))
def test_every_binding_mismatch_rejected(tmp_path, field):
    stamp = ordinary(tmp_path)
    binding = dict(BINDING); binding[field] = 'other'
    with pytest.raises(c.Invalid): r.qualified_prior(stamp, PRIOR, [binding])


@pytest.mark.parametrize('change', ['strip', 'null', 'extra', 'bool_version', 'direct', 'source',
    'prior_source', 'nested_source', 'nested_pointer', 'pointer', 'digest', 'boot', 'runtime',
    'cell', 'failed_extra_cell', 'missing_mode', 'duplicate', 'receipt_bytes', 'missing_receipt', 'stale_receipt'])
def test_inconsistent_shapes_rejected(tmp_path, change):
    stamp = ordinary(tmp_path)
    record = stamp['ordinary_provenance']
    if change == 'strip': del stamp['ordinary_provenance']
    elif change == 'null': stamp['ordinary_provenance'] = None
    elif change == 'extra': record['unknown'] = True
    elif change == 'bool_version': record['version'] = True
    elif change == 'direct': stamp['receipt_sha256'] = record['receipt_sha256']
    elif change == 'source': stamp['sha'] = ANCESTOR
    elif change == 'prior_source': stamp['prior_sha'] = ANCESTOR
    elif change == 'nested_source': stamp['prior_qualification']['stamp']['sha'] = ANCESTOR
    elif change == 'nested_pointer': stamp['prior_qualification']['stamp']['coordinated_receipt'] = 'other'
    elif change == 'pointer': del stamp['coordinated_receipt']
    elif change == 'digest': record['qualification_sha256'] = '0'*64
    elif change == 'boot': stamp['daemon_boot_readback']['pid'] = 123
    elif change == 'runtime': stamp['daemon_runtime_readback']['pid'] = 123
    elif change == 'cell': stamp['fleet_smoke']['cells'][0]['account_binding']['version'] = 'different'
    elif change == 'failed_extra_cell': stamp['fleet_smoke']['cells'].append({'outcome':'failed'})
    elif change == 'missing_mode': stamp['fleet_smoke']['cells'].pop()
    elif change == 'duplicate': stamp['fleet_smoke']['cells'].append(copy.deepcopy(stamp['fleet_smoke']['cells'][0]))
    elif change == 'receipt_bytes': (tmp_path/'receipt.json').write_text('{"truncated":')
    elif change == 'missing_receipt': (tmp_path/'receipt.json').unlink()
    elif change == 'stale_receipt': sealed_receipt(tmp_path/'receipt.json', ANCESTOR)
    with pytest.raises(c.Invalid): r.qualified_prior(stamp, PRIOR, [BINDING])


def test_receipt_changes_between_capture_and_writer_refuses(tmp_path):
    stamp = ordinary(tmp_path)
    captured = stamp.pop('ordinary_provenance')['receipt_sha256']
    sealed_receipt(tmp_path/'receipt.json', ANCESTOR)
    with pytest.raises(c.Invalid): r.complete_ordinary_qualification(stamp, captured)
    assert 'ordinary_provenance' not in stamp


def test_identical_records_have_identical_verdicts(tmp_path):
    stamp = ordinary(tmp_path)
    assert r.qualified_prior(copy.deepcopy(stamp), PRIOR, [BINDING]) == r.qualified_prior(stamp, PRIOR, [BINDING])


@pytest.mark.parametrize('shape', [None, [], {'fleet_smoke':None}, {'sha':PRIOR,'fleet_smoke':{'outcome':'passed','cells':[None]}}])
def test_malformed_qualification_refuses(shape):
    with pytest.raises(c.Invalid): r.qualified_prior(shape, PRIOR, [BINDING])


def test_direct_claim_cannot_contradict_ordinary_ancestry(tmp_path):
    stamp = ordinary(tmp_path)
    seal = stamp.pop('ordinary_provenance')['receipt_sha256']
    stamp['receipt_sha256'] = seal
    with pytest.raises(c.Invalid): r.qualified_prior(stamp, PRIOR, [BINDING])


def test_stripping_record_and_pointer_does_not_hide_retained_ancestry(tmp_path):
    stamp = ordinary(tmp_path)
    del stamp['ordinary_provenance']; del stamp['coordinated_receipt']
    with pytest.raises(c.Invalid): r.qualified_prior(stamp, PRIOR, [BINDING])


# --- declared host exclusions (SKIPPED_DECLARED) ------------------------------------------------

AUTHORITY = 'example__optional_host_readiness_2026_11'


def declared_rows(host='optional'):
    return [dict(host=host, provider=provider, prompt_mode=mode, outcome='SKIPPED_DECLARED',
                 reason='native provider readiness failure', authority=AUTHORITY)
            for provider in ('claude', 'codex') for mode in ('prompted', 'promptless')]


def declared_stamp(sha=PRIOR, hosts=('fixture', 'peer')):
    """Live release shape: 8 passed cells plus 4 declared skips of one optional host, no skip binding."""
    stamp = forward_qualified(sha)
    smoke = stamp['fleet_smoke']
    smoke['cells'] = []
    bindings = []
    for host in hosts:
        for provider in ('claude', 'codex'):
            binding = dict(BINDING, host=host, provider=provider)
            bindings.append(binding)
            for mode in ('prompted', 'promptless'):
                smoke['cells'].append(dict(host=host, provider=provider, prompt_mode=mode,
                                           outcome='passed', account_binding=dict(binding)))
    skips = declared_rows()
    smoke['cells'].extend(copy.deepcopy(skips))
    smoke.update(skipped=skips, not_selected=[])
    return stamp, bindings


def write_declared(tmp_path, mutate=None):
    path = tmp_path / 'receipt.json'
    receipt = sealed_receipt(path, PRIOR)
    stamp, bindings = declared_stamp()
    stamp = with_ancestry(stamp, str(path))
    stamp['prior_sha'] = PRIOR
    if mutate:
        mutate(stamp)
    r.complete_ordinary_qualification(stamp, receipt['receipt_sha256'])
    return stamp, bindings


def test_declared_skips_yield_record_and_direct_restoration_accepts(tmp_path):
    stamp, bindings = write_declared(tmp_path)
    assert stamp['ordinary_provenance']['kind'] == 'ordinary_inherited'
    assert len(bindings) == 4
    reference = r.qualified_prior(stamp, PRIOR, bindings)
    assert reference['ancestry_receipt'] == stamp['coordinated_receipt']
    retained = r.qualification_stamp(stamp)
    assert r.qualified_prior(retained, PRIOR, bindings) == reference


def test_declared_skip_hosts_may_be_not_selected(tmp_path):
    def move(stamp):
        smoke = stamp['fleet_smoke']
        smoke['not_selected'], smoke['skipped'] = smoke['skipped'], []
    stamp, bindings = write_declared(tmp_path, move)
    assert r.qualified_prior(stamp, PRIOR, bindings)['ancestry_receipt'] == stamp['coordinated_receipt']


def test_declared_skip_record_matches_all_passed_digest_rule(tmp_path):
    """The skip rows are part of the digested payload; tampering with them refuses."""
    stamp, bindings = write_declared(tmp_path)
    stamp['fleet_smoke']['cells'][-1]['reason'] = 'edited after sealing'
    with pytest.raises(c.Invalid):
        r.qualified_prior(stamp, PRIOR, bindings)


def undeclared_host(stamp):
    stamp['fleet_smoke']['skipped'] = []


def other_outcome(stamp):
    stamp['fleet_smoke']['cells'][-1]['outcome'] = 'SKIPPED_OFFLINE'


def no_authority(stamp):
    for row in stamp['fleet_smoke']['cells'][-4:]:
        del row['authority']


def blank_authority(stamp):
    stamp['fleet_smoke']['cells'][-1]['authority'] = ''


def no_reason(stamp):
    del stamp['fleet_smoke']['cells'][-1]['reason']


def nonstring_reason(stamp):
    stamp['fleet_smoke']['cells'][-1]['reason'] = 7


def failed_cell(stamp):
    stamp['fleet_smoke']['cells'][0]['outcome'] = 'failed'


def unpaired_mode(stamp):
    del stamp['fleet_smoke']['cells'][1]


def all_skipped(stamp):
    smoke = stamp['fleet_smoke']
    smoke['cells'] = [dict(row, outcome='SKIPPED_DECLARED', reason='r', authority=AUTHORITY)
                      for row in smoke['cells']]
    smoke['skipped'] = copy.deepcopy(smoke['cells'])
    for row in smoke['cells']:
        row.pop('account_binding', None)


@pytest.mark.parametrize('mutate', [undeclared_host, other_outcome, no_authority, blank_authority, no_reason,
                                    nonstring_reason, failed_cell, unpaired_mode, all_skipped])
def test_writer_refuses_undeclared_or_failed_cells(tmp_path, mutate):
    path = tmp_path / 'receipt.json'
    receipt = sealed_receipt(path, PRIOR)
    stamp, _ = declared_stamp()
    stamp = with_ancestry(stamp, str(path))
    stamp['prior_sha'] = PRIOR
    mutate(stamp)
    with pytest.raises(c.Invalid, match='invalid ordinary inherited qualification'):
        r.complete_ordinary_qualification(stamp, receipt['receipt_sha256'])
    assert 'ordinary_provenance' not in stamp


@pytest.mark.parametrize('mutate', [undeclared_host, other_outcome, no_authority, no_reason, failed_cell,
                                    all_skipped])
def test_prior_refuses_undeclared_or_failed_cells_even_after_sealing(tmp_path, mutate):
    """A good record sealed first, then its smoke edited: the verifier refuses on its own."""
    stamp, bindings = write_declared(tmp_path)
    mutate(stamp)
    with pytest.raises(c.Invalid):
        r.qualified_prior(stamp, PRIOR, bindings)


@pytest.mark.parametrize('mutate', [undeclared_host, other_outcome, no_authority, no_reason, failed_cell])
def test_direct_prior_refuses_undeclared_or_failed_cells(tmp_path, mutate):
    """Direct (receipt-sealed) priors share the coverage rule; no ordinary record to catch it."""
    path = tmp_path / 'receipt.json'
    receipt = sealed_receipt(path, PRIOR)
    stamp, bindings = declared_stamp()
    stamp.update(coordinated_receipt=str(path), receipt_sha256=receipt['receipt_sha256'])
    assert r.qualified_prior(stamp, PRIOR, bindings)['receipt_sha256'] == receipt['receipt_sha256']
    mutate(stamp)
    with pytest.raises(c.Invalid):
        r.qualified_prior(stamp, PRIOR, bindings)
