#!/usr/bin/env python3
"""Closed web-gate subject: existing real-browser journey and interrupt contract."""
import json
import os
import subprocess
import sys
from pathlib import Path


def read_scenario_results(root):
    try:
        verdicts = sorted(Path(root).glob('*/web_gate/verdict.json')) if root else []
        verdict = json.loads(verdicts[0].read_text()) if verdicts else {}
    except (OSError, ValueError):
        return {}
    if isinstance(verdict, dict):
        return {key: verdict[key] for key in ('scenarios_passed', 'scenarios_failed', 'failed_scenarios') if key in verdict}
    return {}


def main():
    summary = Path(sys.argv[1])
    summary.parent.mkdir(parents=True, exist_ok=True)
    phases = []
    selected = os.environ.get('PENTACLE_WEB_GATE_SCENARIOS', '').split(',')
    scenario_args = [arg for name in selected if name for arg in ('--scenario', name)]
    commands = [('browser', ['node', 'test/e2e/web_gate.js', *scenario_args]),
                ('interrupt', ['node', '--test', 'test/e2e/web_gate_interrupt.test.js'])]
    for name, argv in commands:
        with (summary.parent / ('web-%s.log' % name)).open('w') as log:
            done = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT)
        phase = {'name': name, 'returncode': done.returncode}
        if name == 'browser':
            phase.update(read_scenario_results(os.environ.get('PENTACLE_WEB_GATE_REPORT_ROOT')))
        phases.append(phase)
        summary.write_text(json.dumps({'schema': 'pentacle.web-gate-summary.v1', 'phases': phases}) + '\n')
        if done.returncode:
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
