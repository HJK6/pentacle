# Scheduled job warnings

Unattended jobs can submit a warning to the current primary desk using a
dedicated file-backed service identity. The daemon derives the sender from the
credential and chooses the desk from its primary binding.

Governance ruling: necessity=attribute retried scheduler warnings to their actual job; reused substrate=service hello and the composite tell ledger; authority=approved scheduled sender scope

## Enrollment

Set the daemon's `PENTACLE_SCHEDULED_JOB_PRODUCERS_CONFIG` to the path of a
private, user-owned regular file with mode `0600`. The JSON object maps a
`scheduled-job:<job>` identity to its absolute token-file path. This file is
the sole enrollment source for that namespace.

```json
{
  "scheduled-job:storage-observer": "/private/tokens/storage-observer",
  "scheduled-job:mail-dispatcher": "/private/tokens/mail-dispatcher"
}
```

Use a different token for each job and the existing owner-only service
enrollment procedure. Install each token as a separate mode-`0600` regular
file. The job process sets `AGENT_ORCH_STREAM_ID` to its enrolled identity and
`AGENT_ORCH_STREAM_TOKEN_FILE` to its token-file path. Keep enrollment and token
files out of the checkout. Removal or rotation revokes an old connection's
credential on its next request. The service rejects ambiguous identity sources.

## Retry and receipt

Save a fault occurrence before sending. Supply a fixed short fault code, UTC time
to the second, a positive count and a relative internal receipt path.

```sh
agent-orch job-warning --fault operation-refused --when 2030-01-01T00:00:00Z \
  --count 1 --receipt receipts/run-001.json
```

Reuse the same fields after refusal or an uncertain response. A successful
response has type `scheduled_job.warning.ok` and a `tell_id`. The job keeps
retry custody while the primary desk lacks a live binding or delivery is refused.
The job can use exit status 64 to recognize a refused connection or daemon
drain and apply its established outage fallback. Other failures leave the
local warning pending.

The daemon allows six attempts per job each minute. It renders the warning
itself and uses the composite tell ledger to deduplicate by job, fault,
occurrence and receipt. A configured job can call this warning operation
only. That operation delivers to the desk's pane and has no operator
notification, assistant publication or session-management action.

Install the daemon and CLI before configuring jobs. Read back both versions and
the approved enrollment metadata. Prove one attributed warning with a fresh
occurrence before switching an existing job, then correlate the desk receipt
with the verified service ID. Preserve each job's pending records and the
runtime preimages. Avoid replaying historical alerts during setup.
