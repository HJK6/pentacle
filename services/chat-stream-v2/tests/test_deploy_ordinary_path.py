"""Ordinary serving proof and restoration with owned files and native fakes."""
from pathlib import Path

import pytest


@pytest.mark.parametrize('connected', [True, False])
def test_report_only_smoke_suppresses_cell_notifications(monkeypatch, connected):
    from contextlib import contextmanager
    from tools import spawn_fleet_smoke as smoke
    @contextmanager
    def connection(*args):
        if not connected:
            raise RuntimeError('connection failure')
        yield (None,) * 5
    def failed_cell(*args, **kwargs):
        raise RuntimeError('cell failure')
    monkeypatch.setattr(smoke, '_operator_connection', connection)
    monkeypatch.setattr(smoke, 'run_cell', failed_cell)
    monkeypatch.setattr(smoke, 'publish_smoke_card', lambda *a: pytest.fail('per-cell card'))
    monkeypatch.setattr(smoke, 'notify_operator_failure', lambda *a: pytest.fail('per-cell notification'))
    rows = smoke.run_matrix('ws://fixture.invalid', Path('unused'), 1,
        (('fixture','codex','promptless'),), report_only=True)
    assert len(rows) == 1 and rows[0]['class'] == 'failure'
