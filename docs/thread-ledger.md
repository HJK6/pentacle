# Thread ledger

The thread ledger follows work by goal, lane or chat stream. Entries point to
the original records and show their opening words, with whitespace collapsed
and a limit of 160 characters. Tags and their correction history are durable.
The timeline is a derived readout of subjects that have been tagged.

## Publish and correct tags

Use repeatable `--tag` with `assistant publish`, `send-file`, `send-image` and
`send-design-link`. Use `goal:<epic-id>` for a goal's work or `lane:<lane-id>`
for work about a lane. A lane can stand alone. When enabled, `management`
means assistant or fleet operations, `idea` means a new idea without a lane,
and `issue` means an operator-reported problem with a product or delivered
work. These three tags take no ID and can join other tags. Follow-up messages
use the places they continue.

`none` is exclusive. Use `--tag none --none-reason "Missing an intake lane"`
to flag a missing place with a single line of at most 200 characters. Plain
`none` is still valid. The reason stays in the explicitly tagged episode,
so the publication and its inherited operator tags count as one flag.
The daemon stores well-formed targets and reports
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
Direct corrections accept the same enabled tag kinds. A corrective
`tag add --tag none --none-reason TEXT` can create or update a flag. A changed
reason retires the old episode and keeps its history. Adding a real tag
resolves the flag, and removing the last real target gives plain `none`.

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
tags, expired reply waits, unknown targets and sources marked missing.
`missing_place` counts current flagged episodes and shows up to 50 recent
examples and their reasons. In this count, `--since` filters by the UTC flag
time, so a recent correction to an older message appears in the audit.
Read these examples periodically to propose additions or merges when a
gap repeats. A proposed change requires operator approval.
The audit also shows open dispatches and notices with frozen tagged instructions.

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
To enable bare kinds, read the existing value and append `management,idea,issue`
without dropping any other configured kinds. Existing explicit ID forms
continue to work. Install compatible daemon and CLI releases and verify the
current front desk has the updated help before delivering the new instruction.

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

If the new tags cause a publication refusal, the front desk can use existing
goal, lane or plain `none` tags and use the requirement switch as needed.
Keep the compatible daemon, CLI and enabled kinds in place until a reviewed
restoration of the prior tagging instruction is confirmed delivered to the
current front desk binding. Confirm its help and the daemon's guideline
delivery record for that same binding before restoring earlier settings or
binaries. The additive tag data stays in the ledger.

Switch off the requirement and filing first. Withdraw the instruction that
asks the front desk to tag publications. Wait for both lists in the audit to
empty before restoring a release that does not accept the `tags` field. A
dispatch stays open until its final publication. A no-reply notice stays open
until delivery or cancellation, even after its dispatch's final publication.
The old daemon leaves the additive tables and all source records intact.
