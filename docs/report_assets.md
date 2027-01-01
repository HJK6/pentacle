# Report Assets

`report` is the only asset type accepted for new operator-reviewed agent documents in Pentacle. Its structured JSON supports readable, commentable sections, status, chips, tables, and callouts.

Historical Markdown and JSON-table assets remain readable so existing tabs do not break, but neither legacy type can be newly published. Convert every new review artifact to this report schema instead of falling back when validation fails.

## When to publish

Publish a report asset only when the operator explicitly requests that artifact for review, or when a visible seat needs operator input and the artifact is needed for that decision. Task milestones, QA completion and task completion alone do not justify publication. Hidden and coordinator-commissioned workers send structured completion reports and evidence pointers to their parent; the visible parent publishes only under the same rule. Keep durable task evidence separately. This guidance does not replace completion reporting or the operator-question protocol.

## Publish Contract

Publish with `agent-orch asset publish --type report --content-file <json> [--asset-id <id>] [--spec-id <spec>]`. The daemon and CLI validate the same schema from `services/_shared/asset_schema.py`.

### Version 1

```json
{
  "schema_version": 1,
  "title": "Review title",
  "sections": [
    {
      "id": "summary",
      "title": "Summary",
      "status": "reference",
      "blocks": []
    }
  ]
}
```

Required rules:

- `schema_version` is `1`.
- Every section has a unique stable `id`, a `title`, a `status`, and a `blocks` array.
- Every block has a unique stable `id`. Prefer keeping the same id for the same logical paragraph/list/table/callout, and give new content a new id.
- A report published from a private chat belongs to the person who has that chat and to the chat’s own agents. For everyone else, other agents on the same item and the front desk included, it does not exist: `asset.list` leaves it out, every other request answers `asset_not_found` or `asset_unauthorized`, and `asset.update` and `asset.removed` go to its person alone. A private chat and another agent cannot share an `asset_id` on the same item: the second publish answers `asset_invalid`. Choose another ID.
- Comments are lightweight, per-revision feedback and do **not** carry across revisions: re-publishing an `asset_id` clears the prior comments (a revision is a fresh document). Within a single revision, if a commented block disappears before you re-publish, Pentacle shows the comment in the unanchored bucket with the saved excerpt.
- Payloads share the normal asset body cap and must not embed images.
- Every row has a `revision`: 1 when first published, one more on each publish of the same row, and unchanged by the review status or the read mark. `asset.get`, `asset.list` and the asset update broadcast return it.

### Version 1 vocabulary

Section statuses:

- `dispatched`
- `in_progress`
- `stalled`
- `blocked`
- `reference`

Block types:

- `para`: `runs`
- `list`: `ordered`, `items`
- `table`: `columns`, `rows`
- `callout`: `kind`, `title`, `runs`

Callout kinds:

- `info`
- `warn`

Run types:

- `text`: `text`
- `code`: `text`
- `link`: `text`, `href`
- `chip`: `text` or `chip`, plus optional `variant`, `kind`, `status`, `href`

Chip variants:

- `plain`
- `typed`
- `status`
- `link`

Chip kinds:

- `generic`
- `epic`
- `branch`
- `db`
- `database`
- `story`
- `file`

Chip statuses:

- `ok`
- `warn`
- `stop`
- `info`

Links must use `http://` or `https://`. Unknown keys are rejected by the validator so agents get actionable path-specific errors before the operator sees the asset.

### Version 1 feedback loop

Reports are a lightweight way for the operator to hand feedback to the producing agent — not a formal approve workflow. The operator clicks a block (or its pin) to open a thread and adds/edits/deletes short comments; comment cards show just the text and a timestamp. Comment mutations — including agent-side resolves arriving over the daemon broadcast — update an open viewer (slot tab or pop-out) in place: no reload, no scroll movement; only a re-publish or review-status change replaces the rendered document. `Send to chat` delivers a pointer tell to the producing stream so it can fetch the feedback:

```bash
agent-orch asset comments <asset_id> --unresolved
```

Agents may mark addressed comments (optional; the operator does not resolve in the UI):

```bash
agent-orch asset comments resolve <asset_id> <comment_id> --note "addressed in v2"
```

The agent then **regenerates the report** — re-publishing the same `asset_id` (which **clears** the prior comments — a revision is a fresh document) or publishing a new one — and the operator re-comments if needed. There is no Approve step, and no review status the operator manages. Closing a report's tab **deletes** the asset and its comments (and closes any pop-out of it); closing the chat never deletes an asset.

A report that needs the operator's decision is asked as a report review card (`agent-orch prompt ask --kind review --subkind report --report-asset <asset_id>`, see [Typed question cards](typed_question_cards.md#report-review)): accept, reject with a reason, or comment and submit feedback. While that card is open the row cannot be deleted (`report_card_open`), and publishing it again clears the card and tells the asking seat.

## Spec-Anchored Reports

Pass `--spec-id <spec_id>` when the report is durable work-product for a spec rather than a session-only exchange. Spec-anchored assets remain discoverable through an explicit spec search:

```bash
agent-orch asset list --spec-id <spec_id>
```

Chat report tabs list the chat's producing seat and its descendants, including closed workers and handoff continuity. Composite chats use their generation-verified backend binding as an additional ownership root. Shared spec tags do not add reports to chat tabs. Session-mode `asset.list` returns `scope_stream_ids`; each listed row retains its publisher `stream_id`, which clients must use for detail and review actions. Identical asset ids from different publishers remain separate reports.

Use session scope for ordinary review loops; use explicit spec searches for artifacts that another future agent must find after the producer closes. Spec-only dashboard searches retain their existing behavior.

## Report-Producer Principal

One fixed service principal may publish one kind of report asset without a seat. Its name and binding are runtime configuration, not source: the daemon's `PENTACLE_REPORT_PRODUCER_CONFIG` holds only the path of a user-owned mode-0600 JSON file (never a token). Unset, unreadable, foreign-owned, group/world-accessible or invalid means the principal is disabled; the file is re-read on every RPC, so removing or editing it takes effect on the next call.

```json
{"stream_id": "examplehost:daily-report",
 "token_file": "/private/local/daily-report-token",
 "spec_id": "spec_example__daily_reports",
 "asset_id_pattern": "^daily-report-([0-9]{8})(?:-r[0-9]+)?$",
 "cutoff_format": "%Y%m%d",
 "title_template": "Daily report {cutoff}",
 "tag": "daily-report",
 "body_max_bytes": 65536}
```

- `stream_id` is `host:session`, also the fixed storage anchor (no seat is created), and may not be the CD or WMI backup principal. `token_file` is an absolute path to its own user-owned 0600 token file; a value equal to the CD or WMI backup credential is refused.
- `asset_id_pattern` has exactly one group, the cutoff. `cutoff_format` (optional) must turn a sample date into text that parses back to the same calendar date (literal suffixes such as `T1300Z` are fine; `%Y` or `%m%d` alone are not). `title_template` contains `{cutoff}` once; `body_max_bytes` is at most 1 MiB.
- The client connects with an RPC hello (`from_stream_id` = the principal, `stream_token` = the file's token, `subscribe: {snapshot: false, mode: "rpc"}`) and may then send only `asset.publish`; every other verb, including one the daemon does not implement, is `system_producer_forbidden`. The publish must carry `from_stream_id`, `stream_id` and `producer` equal to the principal, type `report`, the configured spec id, exactly the configured tag, an asset id matching the pattern with a valid cutoff, the title for that cutoff and a body within the cap; anything else is `system_producer_payload_invalid` with no write.
- A published asset id is immutable. Republishing the identical title and body returns `asset.publish.ok` with `unchanged: true` and no write or broadcast; any other content for that id, including a malformed body, is `report_producer_immutable`. A correction is a new id (for example a `-rN` suffix).
- No other caller may claim the principal's producer id, or publish an id matching its pattern under its spec, first or later (`asset_unauthorized`). The check and the write are one store operation, so concurrent publishes cannot interleave. `asset.list` metadata carries `producer`, so readers can trust only records produced by the configured principal.

## Version 2

Version 2 publication is on by default. Older readers receive a version 1 projection.
Set `PENTACLE_REPORT_SCHEMA_2=0` in the daemon environment to stop new version 2 reports.
If the setting is present, only `1` enables publication. Disabling publication leaves existing reports readable and reviewable. Use version 2 for decisions. Publish with the same command as above. Give sections a one-line summary and prefer structured numbers, changes and facts over paragraphs.

```json
{
  "schema_version": 2,
  "title": "Capacity",
  "intro": [{"id":"totals","type":"stats","items":[{"label":"Jobs","value":"42","delta":"+2","delta_tone":"up"}]}],
  "sections": [{
    "id":"pool","title":"Workers","group":"Fleet","summary":"Raise the limit by two.",
    "tag":"Plan","tone":"change","detail":"This week","needs_decision":true,
    "blocks":[
      {"id":"trend","type":"chart","kind":"line","title":"Queue","unit":"s","labels":["Mon","Tue"],"series":[{"name":"Median","values":[3,6]}],"marks":[{"at":0.5,"text":"Release"}]},
      {"id":"load","type":"chart","kind":"bar","title":"Load","rows":[{"label":"Build","value":12}],"show_percent":true},
      {"id":"mix","type":"chart","kind":"split","title":"Mix","parts":[{"label":"Build","value":12},{"label":"Test","value":30}]},
      {"id":"limit","type":"change","label":"Workers","from":"4","to":"6"},
      {"id":"notes","type":"facts","rows":[{"label":"Owner","runs":["Build team"]}]},
      {"id":"rates","type":"table","columns":["Pool","Jobs","Seconds","State"],"column_types":["text","number","bar","status"],"rows":[[["East"],42,6,{"text":"Busy","tone":"attention"}],[["West"],null,null,null]]}
    ]
  }]
}
```

Lengths count trimmed Unicode code points. Omit unused optional text. Report and section titles are required. Unknown keys fail. IDs are nonblank and unique across sections and all blocks, including the optional `intro` list. The ID `intro` is reserved. Supply `sections` even with only introductory blocks. At least one section or introductory block is required. Each section requires `id`, `title` and `blocks` (possibly empty). It has no `status`. Optional fields are `summary` (1–160), `group` (1–40, adjacent sections), `tag` (1–16) and boolean `needs_decision` (default false). Only a tag permits `detail` (1–48) and `tone` (plain by default, add, change or attention).

Every block requires `id` and `type`. Optional `section_id` must match its container, including `intro`. Version 1 runs and blocks still work. Numbers must be finite JSON numbers between −10¹² and 10¹² inclusive. Display with thousands separators, up to two decimals, no trailing zeros and the chart unit if given.

| Block | Fields and limits |
| --- | --- |
| stats | 1–6 items. Each needs value (text 1–12) and label (1–60). Optional delta (text 1–8) permits delta_tone (up, down or plain, default plain). |
| chart | Required title (1–80) and kind. Optional unit (1–8). Use only the fields for that kind below. |
| line | 2–24 labels (1–16), 1–4 series with name (1–24) and one number per label. Optional marks (0–2) have text (1–40) and at (number from 0 to the last index, fractions allowed). |
| bar | 1–12 rows with label (1–40) and nonnegative value. Optional boolean show_percent shows rounded whole shares when the sum is positive. |
| split | 2–6 parts with label (1–24) and nonnegative value. Sum must be positive. |
| change | Required to and optional from (each 1–160), optional label (1–24). |
| facts | 1–12 rows with label (1–24) and runs. |
| table | Optional column_types has one entry per column. Each text cell (default) holds runs. number holds a number, bar a nonnegative number and status an object with text (1–16) and optional tag tone. These three types also allow null for empty. Put units in column names. |

Publishing over version 1 clears its comments. Version 2 cannot be downgraded. When replacing version 2, set `needs_decision:true` on every section whose title, summary, group, tag, tone, detail or blocks changed after defaults. IDs match sections across publications. New sections are the author's choice. Order, removals, the report title, intro and the decision flag alone do not trigger this check.

### Reads and compatibility

Send the publisher's stream and asset ID from the card. The daemon logs `client_name` and `client_build` on version 2 requests. The following frames show the review fields. Ordinary asset metadata is abbreviated. The body on the wire is always a JSON **string**.

```json
{"type":"asset.get","request_id":"g","stream_id":"host:seat","asset_id":"plan","report_schema":2,"client_name":"phone","client_build":"123"}
```

```json
{
  "type":"asset.get.ok","request_id":"g",
  "asset":{"asset_id":"plan","stream_id":"host:seat","revision":3,"body":"{\"schema_version\":2,\"title\":\"Capacity\",\"sections\":[{\"id\":\"pool\",\"title\":\"Workers\",\"needs_decision\":true,\"blocks\":[]}]}"},
  "review":{
    "revision":3,"accepts":[{"section_id":"pool","sent":false}],
    "comments":[{"comment_id":"c1","section_id":"pool","block_id":null,"part":null,"excerpt":"Workers","text":"Why?","author":"operator","created_at":"2026-01-01T10:00:00Z","sent_revision":2,"waits_on":"operator","replies":[{"comment_id":"r1","author":"host:seat","text":"Peak load","created_at":"2026-01-01T11:00:00Z","sent_revision":3}]}],
    "unsent":{"accepts":1,"entries":0},"asked":[{"section_id":"pool","state":"open"}],"left":1
  }
}
```

An operator gets top-level `review` on a version 2 get with `report_schema:2`. Use the decoded body version to choose the viewer. Version 1 rows keep their existing response. Without this integer opt-in, any body response (including `asset.publish.ok`) for version 2 has top-level `body_projected:true` and a version 1 `asset.body`. The stored body stays intact. The projection keeps IDs, adds a reference section “Overview” for introductory blocks and uses reference sections without the optional fields throughout. Typed cells become text runs or empty runs. Stats, facts and charts become tables (line marks omitted), changes become paragraphs. Both forms must fit the UTF-8 body cap (1 MiB by default, configurable via `PENTACLE_ASSET_BODY_MAX_BYTES`).

`sent_revision:null` identifies each unsent entry. A thread waits on the operator if unresolved and the author spoke last, otherwise on the author. A marked section is handled by an accept or an operator entry unsent or sent this revision, including in a resolved thread. Waiting threads always require attention. In outline order, `intro` first, `asked` retains every marked section and every section that has held a waiting thread this revision. States in priority order are `open`, `accepted`, `commented` and `done` (otherwise cleared). Count open sections once each in `left`. A resolved thread disappears except while holding an unsent reply. Submitting that reply reopens it.

### Operator writes

On version 2 rows a verified stream token identifies a seat, even if that token grants operator authority elsewhere. Without a target the daemon checks the seat's own row first, then a unique row sharing its work item.

Every write names the current publication and needs its open card. Use separate request IDs. These examples illustrate independent operations.

```jsonl
{"type":"asset.section.accept","request_id":"a","stream_id":"host:seat","asset_id":"plan","expected_revision":3,"section_id":"pool","accepted":true}
{"type":"asset.comment.add","request_id":"b","stream_id":"host:seat","asset_id":"plan","expected_revision":3,"section_id":"pool","block_id":"rates","part":0,"comment_id":"c2","body":"Check the first row"}
{"type":"asset.comment.add","request_id":"c","stream_id":"host:seat","asset_id":"plan","expected_revision":3,"parent_comment_id":"c1","comment_id":"r2","body":"Agreed"}
{"type":"asset.comment.edit","request_id":"d","stream_id":"host:seat","asset_id":"plan","expected_revision":3,"comment_id":"c2","body":"Check East"}
{"type":"asset.comment.delete","request_id":"e","stream_id":"host:seat","asset_id":"plan","expected_revision":3,"comment_id":"c2"}
{"type":"asset.comment.resolve","request_id":"f","stream_id":"host:seat","asset_id":"plan","expected_revision":3,"comment_id":"c1","resolved":true,"note":"Verified"}
{"type":"asset.review.submit","request_id":"s","stream_id":"host:seat","asset_id":"plan","expected_revision":3,"question_id":"q1","submit_id":"unique-client-id"}
```

```jsonl
{"type":"asset.section.accept.ok","request_id":"a","section_id":"pool","accepted":true}
{"type":"asset.review.submit.ok","request_id":"s","submit_id":"unique-client-id","revision":3,"accepted":1,"comments":1,"left":2,"outcome":"partial"}
{"type":"asset.error","request_id":"b","error_code":"report_stale","error":"report_stale"}
```

Comment successes use the existing verb plus `.ok`, echo `request_id` and return a flat `comment` with `body`, `comment_id`, `parent_comment_id`, `section_id`, `block_id`, `part`, `author`, `created_at`, `excerpt`, `resolved` and `sent_revision`. Read again on `asset.update` or `report_stale`. Use false to clear an unsent accept or reopen a sent top comment. Resolve notes are optional.

For a new top comment omit block and part to address the section, or use section `intro` alone for the report. Set only section and block for a whole block. A part is the zero-based published list item, table row or facts row even after sorting. The daemon saves the original excerpt. Replies inherit the anchor. Optional client comment IDs allow replay on the same row with the same text and anchor. Only the operator can stage accepts (any section except intro), top comments or operator replies, edit or delete their unsent entries and Submit. Connection authentication supplies names. Sent entries and accepts are fixed.

Submit sends all staged items. Counts are newly sent accepts and entries (replies included) and remaining open sections. Use a fresh nonempty string `submit_id` per operation and keep it for retries even after reconnect. The same row, revision, question and ID return the first result. Outcomes are `partial`, `accept` and `feedback`. See [report review](typed_question_cards.md#report-review) for delivery and Done.

### Author commands

```sh
agent-orch asset get plan
agent-orch asset review plan --session host:seat --spec-id spec_example__plan --json
agent-orch asset comments reply plan c1 --text "Peak load" --session host:seat
agent-orch asset comments resolve plan c1 --note "Verified" --session host:seat
```

The current front desk may also read another seat's report and its comments, reply to an existing comment and resolve one, on either version, if the report has no thread. It must name the revision it read, which `asset get` prints:

```sh
agent-orch asset get plan --session host:seat
agent-orch asset comments plan --session host:seat
agent-orch asset comments reply plan c1 --text "Fixed in the next build" --session host:seat --expected-revision 3
```

The daemon checks the desk's stream and generation against the live binding while it holds off desk changes, uses that verified name on the comment whatever the request says, and stores the caller, generation and reason in the asset store's `desk_comment_audit` table. Every other verb stays refused. A successor seat gains nothing from its handoff.

Get requests the stored version. Run review after every notice and answer. Omit `--json` for lines and `--session` for your own row. Review, reply and resolve take optional `--session`, `--spec-id` and `--json`. A verified seat owning the row or sharing its work item can read, reply under sent unresolved top comments and resolve or reopen sent top comments without a card or revision. Use the same add and resolve frames without `expected_revision`. Author replies are sent immediately. Only sent entries appear to seats, including in `asset.comments.list` and write responses. The review command uses these frames.

```jsonl
{"type":"asset.review.get","request_id":"r","stream_id":"host:seat","asset_id":"plan"}
{"type":"asset.review.get.ok","request_id":"r","review":{"asset_id":"plan","stream_id":"host:seat","revision":3,"schema_version":2,"accepted":[],"needs_operator":["pool"],"comments":[]}}
```

The JSON command prints the inner object. Comments have the same nested shape as above, limited to unresolved threads. Both ID lists use sent activity only. Hold republication until the answer unless work cannot proceed. Publishing again clears the card, sends the existing superseded notice, drops accepts and resolved threads without drafts, and retains other threads and unsent entries. Anchors follow block IDs. A part follows identical text at the same position or a unique new position within the same block kind. Otherwise it falls back to the block. Missing blocks fall back to their section and missing sections to the report.

### Refusals

Use `error_code` on `asset.error`. Existing transport, question authorization and answer validation errors still apply.

| Code | Meaning |
| --- | --- |
| asset_invalid, asset_body_too_large | Invalid fields (schema path in message) or input/stored body over cap |
| report_projection_too_large | Version 1 projection over cap |
| report_schema_off, report_schema_downgrade | Publication disabled or attempted downgrade |
| report_changed_unmarked | Changed sections missing the flag, listed in `section_ids` |
| asset_not_found, asset_unauthorized, asset_spec_ambiguous | Missing row, insufficient access or ambiguous target |
| report_version_1 | Version 2 operation on version 1. Use `asset comments` there |
| review_operator_only | Requires operator authentication |
| report_needs_new_client | Missing expected_revision or legacy Send to chat or review status write |
| report_stale, report_card_missing | Publication mismatch or missing or wrong open card |
| comment_anchor_invalid | Invalid section, block or part, including an invalid accept target |
| comment_parent_invalid | Invalid reply parent or resolve aimed at a reply |
| comment_id_taken, comment_not_found | Conflicting ID or entry unavailable on this row |
| comment_not_yours, comment_sent, accept_sent | Wrong owner or fixed sent item |
| comment_unsent | Resolve on a draft. Seats get comment_not_found |
| report_nothing_unsent | No staged items and sections remain |
| submit_id_conflict | Submit ID reused for another target |
| report_unsent_pending | Older answer blocked by staged items or pending final Submit |
| report_card_open | Cannot delete until the card closes |
