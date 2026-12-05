# Thread ledger

The thread ledger follows work by goal, lane or chat stream. Entries point to
the original records and show their opening words, with whitespace collapsed
and a limit of 160 characters. Tags and their correction history are durable.
The timeline is a derived readout of subjects that have been tagged.

## Publish and correct tags

Use repeatable `--tag goal:<epic-id>`, `--tag lane:<lane-id>` or `--tag none`
with `assistant publish`, `send-file`, `send-image` and `send-design-link`.
`none` is exclusive. The daemon stores well-formed targets and reports
unresolved goals and lanes. An unavailable work index makes
`tags_unresolved` null. A retry returns the current live tags for that
publication, including any corrections, and keeps the original publish key
and payload rules.

A reply passes supplied tags to the operator messages it answers. Real targets
join existing real targets. An untagged operator message can receive `none`.
For a direct chat, the daemon tags a landed operator message using the seat's
assignment when it files the entry. It finds the first turn-final reply
following the proven input in the same seat session and provider transcript.
The reply can precede the landed receipt and must occur within 24 hours of it.

```sh
agent-orch thread-ledger tags --subject publication:<publish-key>
agent-orch thread-ledger tag add --subject direct_message:<request-id> --stream <stream-id> --tag goal:<epic-id>
agent-orch thread-ledger tag remove --subject direct_message:<request-id> --stream <stream-id> --tag goal:<epic-id>
```

The subject kinds are `operator_message`, `publication`, `direct_message`,
`direct_reply` and `spec_completion`. For a lane update, use its publication
key. For a completion, use the lane event ID. Supply `--stream` when a request
ID exists in more than one stream. Removing the last real target gives the
subject a `none` tag. Re-adding a retired target preserves the previous
episode and records a new setter and time.

## Read the ledger

```sh
agent-orch thread-ledger timeline --goal <epic-id>
agent-orch thread-ledger timeline --lane <lane-id> --kind lane_update --limit 20
agent-orch thread-ledger timeline --stream <stream-id> --before <timestamp>
agent-orch thread-ledger brief --lane <lane-id>
agent-orch thread-ledger audit --since <timestamp>
```

A lane timeline includes entries with a live lane tag and those with live
goal tags for that lane. The brief shows member counts, open owed items,
open question cards and recent entries from storage. The audit counts none
tags, expired reply waits, unknown targets and sources marked missing. It
also shows open dispatches and notices with frozen tagged instructions.

Reads report each source's reached time and show `paused` when filing is off.
An operator or current front desk can read, correct and administer the ledger.
The current ruling advisor can read. A verified seat can read its own stream
timeline and read or correct its own direct message and reply tags. Scoped
and external restricted credentials have no ledger access.

## Settings and rebuild

```sh
agent-orch thread-ledger setting get thread.tags.required
agent-orch thread-ledger setting set thread.filing.enabled on
agent-orch thread-ledger rebuild
```

`thread.filing.enabled` and `thread.tags.required` default to `off` and apply
on the next request. Settings persist across restarts. `thread.tags.kinds`
defaults to `goal,lane` and accepts a comma-separated list. Custom kinds accept
IDs of 1–128 letters, digits, underscores, hyphens, dots or colons.

The outbox advances up to 200 raw records per source per pass and checks up
to 200 messages waiting for replies. An idle pass checks on the reader and
skips the writer. Reply checks proceed in stream and request ID order, starting
from the beginning after a restart. Filing includes source records stamped in
or after the first-enabled UTC second and resumes from stored positions after
a pause. The cutoff applies to the first landed receipt, the lane update
publication and the completion event. A qualifying direct message can have
a reply from before the cutoff. Lane updates and spec completions
are filed from existing lane and publication records. Rebuild reconstructs
entries from the tag list and existing entries, using hot and retained
sources. It swaps the entries in one transaction and keeps entries written
after its cutoff. Missing records keep their existing entry and gain a
missing marker. A failed source read leaves the earlier entries in place.

An offline compaction that renumbers source rowids must clear the three
source positions before the daemon resumes. With the daemon stopped and the
database backed up, delete only these cursor rows:

```sql
DELETE FROM v2_thread_filing_state
WHERE source IN ('publications', 'receipts', 'lane_events')
  AND subject_stream='' AND subject_id='';
```

The next pass rechecks the first-enabled second and skips existing subjects.

## Required-tag refusals

The daemon keeps one row in `v2_thread_publication_refusals` for each
authenticated publication it refuses for missing required tags. The row has the
UTC time, request, chat, publisher seat and generation, optional dispatch, and
reason code. Retrying with tags can accept the same request key. The previous
attempt stays in the audit. The row contains no message, attachment, or link.

On the daemon host, a read-only audit can find those attempts and link them to
a later delivery by request key. Bind the UTC interval when querying the live
database.

```sql
SELECT r.refused_at, r.request_id, r.actor_stream_id, r.reason,
       p.event_id AS delivered_event_id
FROM v2_thread_publication_refusals AS r
LEFT JOIN v2_assistant_composite_publications AS p
  ON p.publication_key = r.request_id AND p.stream_id = r.stream_id
WHERE r.refused_at >= :start_utc AND r.refused_at < :end_utc
ORDER BY r.refused_at, r.id;
```

Household reminders and account login links explicitly publish with `--tag
none`. A refusal is reported to the front desk and logs its error code. If a
tagged retry cannot clear a live refusal, switch `thread.tags.required` off
while the front desk investigates. Filing can continue.

## Rollback

Switch off the requirement and filing first. Withdraw the instruction that
asks the front desk to tag publications. Wait for both lists in the audit to
empty before restoring a release that does not accept the `tags` field. A
dispatch stays open until its final publication. A no-reply notice stays open
until delivery or cancellation, even after its dispatch's final publication.
The old daemon leaves the additive tables and all source records intact.
