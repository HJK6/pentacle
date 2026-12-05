"""Scorecard dispatch remains a transparent, standalone CLI passthrough."""
import sys
from agent_orch import cli


def test_scorecard_passes_arguments_and_status(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.subprocess, 'call', lambda argv: calls.append(argv) or 7)
    args = ['--since', '2026-11-28T00:00:00Z', '--until', '2026-12-05T00:00:00Z', '--json']
    assert cli.main(['usage', 'scorecard', *args]) == 7
    assert calls == [[sys.executable, str(cli.USAGE_SCORECARD_TOOL), *args]]
