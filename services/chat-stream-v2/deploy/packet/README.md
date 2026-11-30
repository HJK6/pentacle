# Deployment packet evidence

These helpers are adopted from the reviewed deployment packet. The caller owns
accepted configuration, preimages, private paths, resource limits and output
receipts. They do not restart a service or grant deployment authority.

Before window admission and before any web activation, complete the
[fleet installer preflight](../../../agent-orch/README.md#fleet-installer-preflight)
and retain/revalidate its exact interpreter and `apply_argv`. A failed preflight
prevents opening the window; its dry-run is not installed-runtime evidence.

- `health-probe.py EXPECTED_SHA [URL]` waits for welcome, the expected runtime SHA
  and pong. Readiness exceptions are caught inside the socket lifetime, so failed
  attempts close normally before retry. Transport failures remain failures.
  `run-health-probe.py EXPECTED_SHA URL ATTEMPTS_OUT` retains every attempt,
  including welcome connection identity when the server supplies it.
- `assert-no-watchdog.py [OVERLAY...]` records actual dependency absence under the
  selected interpreter. `pin-readback.py --state-root STATE --output OUT` opens
  databases read-only and reports all pin-drift facts plus an explicit census.
  Add `--satellite HOST` for each accepted satellite; fleet identities remain in
  caller configuration.
- `scrub-gate.py SOURCE OUTPUT` invokes the canonical merge gate, scrubbing ambient
  identity and opt-in variables only in the child. It records removed names,
  never values. Run it in the coordinator's granted heavy-gate window.

Focused checks: `python -m pytest tests/test_deploy_packet.py -q -rs` from the
service root. The final candidate still requires the canonical merge gate and independent
review. A welcome/pong probe establishes readiness; activation also requires the
affected feature journey, exact runtime/PID binding and owned cleanup receipts.
