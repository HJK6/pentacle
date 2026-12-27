# Scheduled job warnings

Unattended jobs can submit a warning to the current primary desk using a
dedicated file-backed service identity. The daemon derives the sender from the
credential and chooses the desk from its primary binding.

The warning verb uses service hello and the daemon's existing outbound notice
queue. The job submits a warning and keeps retry custody until the daemon
commits the notice.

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
response has type `scheduled_job.warning.ok`, status `accepted`, and a
`notice_id`. Acceptance means the notice is durable. The notice dispatcher
selects the current primary desk before input, including after a rebind. Once a
generation has possible input, the dispatcher checks evidence at that original
generation. A failure before the input reservation leaves the notice eligible
for another attempt.

The daemon allows six attempts per job each minute. It renders the warning and
deduplicates notice acceptance by job, fault, occurrence and receipt.
Identical retries return the original notice ID. Changed contents for an
existing key are refused. The notice record and its delivery receipt identify
the verified job.

Exit status 64 identifies a refused connection or daemon drain. A job may
use its configured desk email fallback on that status, while keeping the
same warning pending for the daemon. Other failures leave the warning pending
without calling the outage fallback. Each enrolled identity can submit desk
warnings only.

Install the daemon and CLI before configuring jobs. Read back both versions and
the approved enrollment metadata. Prove one attributed warning with a fresh
occurrence before switching an existing job, then correlate the desk receipt
with the verified service ID. Preserve each job's pending records and the
runtime preimages. Avoid replaying historical alerts during setup.
