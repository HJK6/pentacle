# Typed question cards

An operator question is a title, a body and up to five options. A **typed card** adds one optional `card` object to that envelope: it says what kind of ask this is and shows that kind's details in a fixed place (an amount for a purchase, a meter for a limit, steps for an action, the screens for a design review). It does not change how an answer travels, so a question asked the old way, and a client that has not been updated, keep working.

- Validator (one module for the command and the daemon): `services/_shared/question_card.py`.
- Fixture of the twelve approved cards, copied unchanged into both services' tests: `services/agent-orch/tests/fixtures/typed_cards_v1.json` and `services/chat-stream-v2/tests/fixtures/typed_cards_v1.json`.
- How a card is drawn belongs to each client, not to this document.

## The envelope

`schema_version` stays 1. Without `card` everything behaves as before. With it, the existing fields keep their meaning: `title` is the question, `body` is the complete plain-language ask, and the options and `response_mode` decide what an answer is.

`body` must stay complete on its own. A client that does not understand `card` shows only `body`, and voice reads only `body`.

| Key | Rule |
|---|---|
| `v` | the integer 1, required |
| `kind` | required: `approval`, `decision`, `action`, `input`, `check` or `review` |
| `subkind` | optional. `approval`: `spend`, `send`, `limit`, `permission`, `routine`. `action`: `code`. `review`: `report`. `input`: `secret`. Not on other kinds |
| `recommended` | optional option `value`; `single_choice` only; not on `check`, `review` or subkind `routine`. Clients mark and preselect it |
| `deadline` | optional, one line, 60 |
| `blocks` | optional, up to 6, shown between the title and the answer area in the given order |
| `blocks_after` | optional, up to 2 `text` blocks, shown after the options |
| `plan` | optional, only on `decision`: the plan this question asks about, see [Plans](#plans) |
| `input` | required on `input`; allowed on `action` with subkind `code`; not elsewhere |
| `design` | required on `review` without subkind `report`; not elsewhere |
| `report` | required on `review` with subkind `report`; not elsewhere |
| `secret` | required on `input` with subkind `secret`; not elsewhere ([Secret entry](#secret-entry)) |

Types are strict: numbers are finite JSON numbers (not strings or booleans), every list holds the stated count, text is a single trimmed non-empty line, and a key not listed is refused. Limits count Unicode code points.

Kind rules: `input` uses `free_text` and no options (except for `secret` and `secret_view` below); every other kind uses `single_choice` (`decision` may use `multi_choice`, without `recommended`); `routine` has exactly two options; `review` has exactly one, the approval, and a report review exactly three, `accept`, `reject` and `feedback` in that order, without `recommended`; an `action` without `input` gives its done option first.

## Blocks

| `type` | Keys and limits |
|---|---|
| `amount` | `value` 24, `caption` 60 |
| `facts` | `rows`: 1–5 of exactly `label` 24, `value` 80 |
| `text` | `text` 300, optional `label` 24 |
| `flag` | `text` 160 |
| `meter` | `value`, `cap`, optional `proposed`: numbers 0–100; `caption` 80 |
| `steps` | `items`: 1–5 of 80 |
| `list` | `style` `check` or `bullet`, `label` 40, `items`: 1–5 of 80 |
| `link` | `label` 40, `url` starting `https://` with no whitespace, 500 |
| `image` | `blob`, `alt` 80, optional `title` 40, optional `lines`: 1–3 of 40 |
| `preview` | `title` 60, `body` 160, optional `meta` 24, optional `label` 40 |

A `blob` is `{sha, mime, bytes}`: 64 lowercase hex, `image/png` or `image/jpeg`, a positive integer size. The daemon refuses a card naming a blob that is not in the blob store (`card_blob_missing`) or whose `bytes` or `mime` differ from the stored blob (`card_blob_mismatch`). A client that may see an open question reads its blobs with `fetch_blob`; an unrelated scoped credential cannot.

## Option keys

Options keep `label`, `value` (unique) and `description`, and gain three optional extras. An option carries at most one of them:

- `group` (40) with `chip` (28), always together. Options that share a `group` are one row with the chips as a secondary choice; a group is 2 or 3 adjacent options. `label` stays the full self-sufficient wording.
- `entry`: `{type: "number", unit, min, max, step, initial}`, `unit` up to 4 characters, `min ≤ initial ≤ max`, `step > 0`. At most one option has it. A client that draws it sends the number as `text`.
- `image`: `{blob, alt}`. Either every option has one or none does.

With a `card`, an option key outside these is refused. Without one, extra option keys are ignored as before.

## `input` and `design`

`input`: `{type, units?, placeholder?}`; `type` is `number`, `text` or `code`; `units` (1–3 of 6 characters) only with `number`; `placeholder` 40.

`design` (review): `{project_id, design_id, revision_id, label, screens}`. Ids follow the Design id rule `^[a-z0-9][a-z0-9-]{0,79}$`; `revision_id` is 64 hex; `label` 24 (for example `revision 3`); `screens` is 1–12 of `{view_id, title 60, blob, w, h}`, all from the one revision named, each `view_id` once. An ask that includes `design.current` is refused. On every delivery the daemon adds `card.design.current`: `true` when the Design library's selected revision for `project_id` on the daemon host equals `revision_id`, `false` when it differs, `null` when the library cannot be read (root: `PENTACLE_DESIGN_LIBRARY_ROOT`, else `~/agent-workspace/design-library`, file `projects/<project_id>/current.json`). A `project_id` outside the Design id rule gives `null` without any read. It is computed when the question is serialised and never stored; it is the only key a client receives that the ask did not carry.

## Report review

`report` (review, subkind `report`): `{asset_id, stream_id, revision, title}`. `asset_id` follows the asset id rule (trimmed, up to 512); `stream_id` is the publisher's `host:session`, which with `asset_id` names one report row; `revision` is the row's publication (a positive integer, see [Report Assets](report_assets.md#publish-contract)); `title` is the report's title, 80. The body stays complete on its own, so a client without the card shows the body and the three options.

When the question is asked, the daemon checks the row the card names; these checks do not run on delivery, so a later publish never hides a card. Rules: `report_missing` (no such row on this host), `report_not_report` (the row is not a `report`), `report_unauthorized` (the asking seat, the producer named on the question, neither owns the row nor shares its `spec_id`: the rule by which it later reads the comments), `report_stale` (`revision` is not the current publication), `report_card_open` (another open question, Later included, names the same row; the message names it). An identical replay of an ask the daemon holds returns the stored question without the checks.

While the card is open:

- Publishing the row again clears the question, so it leaves every client as a question closed elsewhere does, and queues one line to the asking seat through the outbox that carries the snooze notice: `[notification.superseded] notification_id=<id> asset_id=<asset_id> revision=<new revision>`. Ask a new card. Version 1 clears comments. Version 2 retains unresolved threads and drafts.
- An answer for a card whose `revision` is no longer current is refused with `report_stale`, and nothing reaches the asker.
- `asset.delete` of the row is refused with `report_card_open` and the question's `question_id` and `title`. Once the question is answered, skipped or cleared, delete works as before.

For version 1 the usual transport applies. Accept is `selections: ['accept']`; Reject is `selections: ['reject']` with the reason as `custom_text`; Submit feedback is `selections: ['feedback']` with `custom_text` `<n> comments` (`1 comment`). The comments stay in the report's comment store: after every answer the asking agent reads `agent-orch asset comments <asset_id> --unresolved` (with `--session <publisher>` when the row is not its own), treats `reject` without a reason as incomplete and text without a selection as feedback in words. Answers never change `review_status`.

### Version 2 review

The options and card stay unchanged. Version 2 publication is on by default. Follow the [wire frames and refusals](report_assets.md#version-2) for `asset.get` with `report_schema:2`, section accepts, comments and Submit. The operator stages changes against the open publication. Only the operator sees drafts. An upgraded viewer uses the returned review and Submit instead of drawing Reject. Older clients get a version 1 projection and can answer but cannot write comments.

A partial `asset.review.submit` leaves the question open. The asking seat receives one line through the superseded-notice outbox.

```text
[report.submitted] notification_id=<id> asset_id=<asset_id> revision=<n> accepted=<k> comments=<m> left=<j>
```

At zero left, Submit answers through the existing route. No unresolved threads means `selections:["accept"]`. Otherwise the selection is `["feedback"]` with the unresolved top comment count as `custom_text` (`1 comment` or `<n> comments`). Done is the same Submit with nothing staged and zero left. The daemon records the operation with the marks and retries delivery after restart and before another review write. A closed question takes no second answer. After three non-transient failures delivering a final answer, the daemon logs the failure and marks the record `failed`. The sent marks remain visible in `asset review` and that record stops blocking review writes and older answers.

Older answers, including spoken or text alone, leave the review intact. After normal validation, staged items or a pending final Submit block such answers with `report_unsent_pending` and trigger pending delivery. The guard exempts Skip (exactly `Skipped by operator` with no selections, even when typed), Later or clear via `prompt.snooze`, `prompt.cancel`, an answerless `notification.resolve` and a hold. After every notice and answer the owner or a seat sharing the work item runs `agent-orch asset review <asset_id>` (add `--session <publisher>` for a peer). Answer threads with `agent-orch asset comments reply <asset_id> <comment_id> --text <words>`.

## Plans

A decision can carry the plan it asks about, so the operator reads and answers the same version in one place. `body` stays complete on its own and says that the plan needs an updated app.

`card.plan` is `{markdown, revision}`. `markdown` holds 1 to 65,536 bytes of UTF-8 and is kept byte for byte, line endings included. `revision` is the lowercase SHA-256 of those bytes. The command derives it from the card file, and an ask with a missing or different one is refused. Blank text, NUL, invalid UTF-8, raw HTML and a table with uneven rows are refused, as is a question that would not fit one message frame. Rules: `card_plan_forbidden`, `plan_size`, `plan_utf8`, `plan_nul`, `plan_html`, `plan_table`, `plan_revision`, `frame_size`. Fixture: `test/fixtures/plan_fixtures_v1.json`, the same bytes in the Web and phone repositories.

**Reading.** Only `prompt.status` returns the text, and only while the question is open (Later included) and the reader has access to it. Every other frame carries `plan: {revision}`: the reply to an ask, lists, notifications, snapshots and pushes. A client offers the answers once that read gave it the plan for the question, notification and revision on screen.

**Answering.** Every answer names `plan_revision` at the top level of its request, Skip and a repeated answer included.

| Route | Where the revision goes |
|---|---|
| `prompt.answer`, `notification.resolve` | `plan_revision` beside the answer |
| `voice_answer.answer` | in the request, and in the recording's item for that question; both must match |
| `agent-orch prompt answer`, `agent-orch voice-answer answer` | `--plan-revision` |

A chat reply cannot answer a plan. So a question that is answered only that way, asked through the composite `question.open`, cannot carry one (`plan_asker_refused`): the assistant asks with `prompt ask`.

The daemon never fills one in. A missing one is refused with `plan_revision_required`, another one, a mismatched pair of IDs or an answer to a replaced question with `plan_stale`. A caller without access gets the access error, which says nothing about the plan. The store checks access, IDs and revision again inside the transaction that saves the answer, and a refusal changes nothing. While an agent answers for the operator, the desk cannot change hands until that answer is saved. If the desk is in use when an agent passes on an answer, `plan_answer_busy` comes back at once: the answer is not stored yet, and the same command is run again. The saved answer and its resolution record the revision. An app that does not know plans therefore cannot answer: its answers are refused and the question stays open. Later, `prompt.cancel`, `notification.resolve_by_dedup` and expiry need no revision. The last three close the question without an answer.

**Replacing.** A changed plan, title, body or option set is a new question. `prompt.ask` takes `supersedes_question_id` (`--supersedes`) beside the envelope. The new question needs a plan too, and its asker, generation, thread and audience must be those of the old one. One transaction closes the old question with the reason `plan_superseded` and creates the new one. If the old question was answered or closed first, the ask is refused with `plan_supersede_conflict` and writes nothing: read the answer, then ask an ordinary question. An answer that arrives after the replacement gets `plan_stale` and is never moved to the new question. While a replacement waits for a desk ruling the old question stays open, and everything is checked again at release, the asker's place in the thread included.

Plan cards are enabled by default. For older clients, set `PENTACLE_PLAN_CARDS=0`
in the daemon environment to stop new plan questions. If set, only `1`, `true`,
`on` or `yes` enable them, ignoring case and surrounding spaces. Other values
return `plan_disabled`. Existing questions still require the matching revision
and can be read, answered and withdrawn. A daemon from before plans would show such a question as an ordinary card and accept an answer without a revision, so withdraw every open plan question before going back to one.

## Design review comments

A design review (`kind` `review` with `design`) gets one comment store, a **binding**, in its own table `design_review_bindings` of the assets database (`services/_shared/design_review.py`). It holds the asking stream, `asset_id` `design-review-<question_id>`, the question, project, design and revision, the screens (`view_id`, title, `w`, `h`), a pin counter and the created time. The daemon creates it, only if absent, after the question row exists and before delivery; a failed write is logged and the question is still delivered. The first comment verb on the id by an authorised caller while the question is an open design review creates it if it is missing, so a replayed or interrupted ask, or a review asked before this release, ends with one binding. `prompt.ask.ok` carries it as `comments_asset_id`, and `prompt ask` prints it.

- **The id is reserved.** Ids beginning `design-review-` cannot be published (any content type), deleted, aliased, reviewed or sent to chat: `asset_id_reserved`. Comment verbs on such an id go to the binding by id alone, whatever stream the caller names. If an ordinary asset row already holds the id, no binding is made, nothing is overwritten and the verbs answer `design_review_unavailable`.
- **Comments** are the existing verbs `asset.comments.list`, `asset.comment.add`, `asset.comment.edit`, `asset.comment.delete` and `asset.comment.resolve`, stored in `asset_comments` with the nullable `anchor` column (JSON). A **pin** starts with `block_id` `new` and `anchor` exactly `{"v": 1, "view_id", "x", "y"}`: a screen of the binding, and finite numbers from 0 to 1 from the top left of its recorded picture. The server takes the next number in the same write and stores `section_id` the screen, `block_id` `pin-<n>`, `excerpt` the screen's title. Adding to a pin is `block_id` `pin-<n>` with no anchor; the server copies the pin's anchor, which never changes. **Whole design** is `section_id` `design`, `block_id` `whole`, `excerpt` `Whole design`, no anchor. A number is never reused, even after its comments are deleted; adding to a pin with none left is `design_pin_gone`, a pin after 999 is `design_pins_full`. An add may carry `client_ref` (up to 64 characters). The server keeps a receipt of each such add for the life of the review, in `design_review_receipts`, so a repeat with the same `client_ref` inserts nothing and returns `asset.comment.add.ok` with the first comment exactly as it was first added, whatever text, block or anchor the repeat carries, even after a restart and even when that comment has since been edited or deleted (its `comment_id` may then be missing from the list). Both clients treat such a reply only as "that add landed": they take the comments from the next list, never show the replayed body as what was saved for newer text, and use one `client_ref` for one submitted text only. A repeat after the review has closed is `design_review_closed`.
- **Refusals** save nothing: `design_anchor_invalid` (a missing, non-finite or out-of-range number, an unknown key or version, an anchor with `pin-<n>` or whole design), `design_view_unknown`, `design_pin_gone`, `design_pins_full`, `design_review_closed`, `design_review_operator_only`, `design_review_unavailable`, `asset_id_reserved`. An `anchor` on an ordinary asset's comment is `anchor_not_supported` ([Report Assets](report_assets.md#refusals)).
- **Who.** Add, edit and delete need an operator connection and an open question. The asking seat, the effective host owner, the seat the answer is delivered to (a thread's answer handler or direct recipient, or the front desk) and an operator connection may list and resolve, also after the answer. Any other seat gets `asset_unauthorized`.
- **Proof.** A list reply on a reserved id carries `design_review` `{schema_version: 1, question_id, revision_id, open}`. A client offers Comment only when it is present and matches the question and revision it shows; an error or a reply without it (an older daemon) means today's whole-design feedback.
- **Updates.** Every change broadcasts `design_review.update` `{asset_id, question_id}` with no content; `asset.update` is not sent and the binding is never in an asset list.
- **Sending.** Comments are saved as they are made. Send feedback is the usual answer with no selection and `custom_text` `<n> comments` (`1 comment`). The answer is recorded first. Every comment write checks the question and writes under the notification store's lock, which the answer, a cancellation and an expiry also take, so none of them commits between that check and the write, and once the question is answered, cancelled or past its deadline every write is refused `design_review_closed`. If the text is exactly a number and `comment` or `comments`, the daemon replaces the number with the count in the store, resolved comments included, inside the answer's acceptance and under that same lock; any other text is kept. Counting writes nothing: the binding's `answered_at` only repeats the question's recorded state and is set the next time a closed question's binding is touched, also after a restart. If the answer's commit fails, the question and its comments stay open. Approve is unchanged and leaves the comments readable. Whatever the answer, when the review has comments the message to the agent has a line `comments=<n>, read them with: agent-orch asset comments design-review-<question_id>` before the words; clients show the words alone.
- **The agent reads the store.** The number in the answer is only a summary. After a feedback answer the asking seat, or the seat that received the answer, runs `agent-orch asset comments design-review-<question_id>`; each comment prints its screen (`section_id`), pin (`block_id`), `anchor` (`x`, `y`; null for whole design) and text.
- **A new revision is a new review.** A binding belongs to one question and one revision and comments never move. A pin whose screen a client cannot draw is listed as Unanchored with its saved screen title.
- **Rollback.** An older daemon never reads the table: it answers `asset_not_found` for a reserved id, lists nothing extra and accepts no write, so every client falls back to today's feedback. The comments stay in `asset_comments` and return with the release. Nothing deletes comments whose asset row is missing; an older daemon's [recovery drill](internal/cold-recovery-drill.md) reports them as unreferenced once any exist. After a rollback that one finding is expected, and the comments must not be cleaned up.

## Refusals

A violation is refused at ask time with the existing `QuestionFormatError` shape (`field`, `rule`, `message`, `limit`, `actual`); the command applies the same checks first and prints them. Rules begin `card_`, `option_`, `design_`, `report_` or `plan_`; a missing blob is `card_blob_missing`. This validates the new field only: a question without `card` is accepted exactly as before, and a `card` key, which used to be kept without being read, is now checked. A card already stored that does not pass is not served; clients get the question without `card`.

## Answers do not change

`prompt.answer` stays `{question_id, selections?, text?}` and `notification.resolve` stays as it is; the web card sends a choice answer's note as `custom_text`. The lines an asking agent receives (`[notification.answer]`, with `text_json=` or `custom_text_json=` for multi-line text) are unchanged. The one text slot of a typed card is used like this:

- a value from `input`: the first line is the value, then a space and the unit when units exist (`8 mm`); a note follows on a new line;
- a number for `entry`: the option value is selected and the first line of the text is the number with its unit (`85%`), a note on a new line;
- a note on any other option: the option is selected and the text is the note;
- his own answer instead of the options: no selection, the text is the answer.

A client that does not draw `entry` can send that option with any text or none; the author gives the option a `description` that says what to type and treats a missing number as an incomplete answer.

## Answered questions in chat

The confirmed notification already contains the original question and the saved answer.
History matches its option values to the original labels. A recommendation never supplies
a missing answer. Secret and code inputs stay out of completed cards. A thread can restore a
card only for a visible full answer with matching question and notification IDs.

## Times in card text

Agents write times on a card in UTC (`around 13:30 UTC`, `15:00–16:00Z`). Every client draws them in the viewing device's zone with the zone shown (`7:30 AM CST`), using the chat converter `localizeUtcInText` (`pentacle-chat-core/src/services/utcProse.ts`) and no converter of its own. Its rules are the chat's: see "Times in the viewing device's zone" in `docs/desktop_chat_ui_shared_core.md`, which includes undated marked ranges. The card's own `created_at` is the context, so a time without a date means the day the question was asked. These texts are converted: title, body, the text of every block (`amount`, `facts`, `text`, `flag`, `meter`, `steps`, `list`, `link` label, `image` title and lines, `preview`), `deadline`, and each option's `label` and `description`, on the card and on the Questions list rows. Not converted: an option's `value`, a link's `url`, an image's `alt`, `group` and `chip`, and anything stored or sent, so an answer still carries the raw value. `pentacle-chat-core/src/services/questionCardTime.ts` only finds those texts and hands each one to the chat converter, after `parseQuestionCard` has checked the card's length limits on the words as delivered. The web Questions view builds a question's converted parts once per change of the notification or of the device zone, not on every frame. A test pins that a card text and the same text in chat convert identically in two zones.

## Snooze notice

When a snooze moves a question's `snoozed_until` to a new future time (a first snooze or a reschedule), the daemon queues one notice to the asking seat through the same outbox as an answer:

```
[notification.snoozed]
notification_id=<id>
until=<UTC time>
by=<operator | agent_relay:<front-desk seat>>
```

A retry with the same time and a clear (`until: null`) queue nothing. A notice is dropped, undelivered, if by delivery time the question is answered, cleared or snoozed to another time.

## Asking with the command

```
agent-orch prompt ask --title … --body … --option … --kind approval --subkind spend --recommended approve
agent-orch prompt ask … --card-file card.json          # blocks, input; image blocks and option images may give "path"
agent-orch prompt ask … --kind review --design-project P --design-board B --design-label "revision 3" [--design-view V …]
agent-orch prompt ask --title … --body … --kind review --subkind report --report-asset A [--report-session host:session]
agent-orch prompt ask … --kind decision --card-file card.json [--supersedes Q]   # plan.markdown in the file
```

`--kind`, `--subkind`, `--recommended` and `--deadline` build a card without blocks. `--card-file` is a JSON `card` object; an `image` block or option image may give `path` (PNG or JPEG) instead of `blob`, and the command uploads it. Flags and file combine; a key given both ways is an error. `--option-json` accepts `group`, `chip`, `entry` and `image`.

`--kind review` reads the board from the Design library on this host and fills `card.design`: with `--design-view` those screens in the order given, otherwise every screen of the board that is not a prototype, in board order (more than 12 fails and says how many). All screens come from one read of the verified current revision; if the selected revision changes while the command is resolving, it fails and nothing is asked. A board under review is not republished while its card is open: close the card, publish, ask again.

`--subkind report --report-asset A` reads the report row on this host's daemon by the rule of `agent-orch asset comments` and fills `card.report` (the row's publisher, current `revision` and title, cut to 80 code points with an ellipsis) and the three options Accept, Reject and Submit feedback; `--option` is refused. Without `--report-session` the asker's own row is read; `--report-session` names a spec-mate's row (give `--spec-id` too). A row the daemon will not return is refused before anything is asked.

The inline fallback printed when the daemon is unreachable keeps today's fields and leaves `card` out; a report review keeps its three options.

## Examples

The twelve cards in the fixture are the examples: `spend`, `send`, `limit`, `permission`, `routine`, `decision`, `decision-pictures`, `action`, `action-code`, `input`, `check`, `review`. For instance, a purchase approval:

```json
{
  "v": 1, "kind": "approval", "subkind": "spend", "recommended": "approve",
  "blocks": [
    {"type": "amount", "value": "$14.93", "caption": "today, for the first year"},
    {"type": "facts", "rows": [{"label": "Renews at", "value": "$52.01 a year"}, {"label": "Seller", "value": "Porkbun"}]},
    {"type": "text", "text": "Before paying, Bart confirms the name is still available at that price."}
  ]
}
```

with `options` `[{"label": "Approve $14.93", "value": "approve"}, {"label": "Don’t buy", "value": "decline"}]`.

## Secret entry

A secret card asks the operator for a password, a key or a token. The value goes from the card to the secret store and never through a chat, a model or a log; the asking agent is told only that it was saved, and uses it by running a command, never by reading it. Agents ask for a secret with this card, never in a chat or an ordinary question.

`card` is `{"v": 1, "kind": "input", "subkind": "secret", "secret": {"name", "used_by", "fields"}}` and must not carry `input` or `recommended`.

| Key | Rule |
|---|---|
| `name` | where the value is kept: up to four parts joined by `/`, each `^[a-z0-9][a-z0-9-]{0,39}$` (`cloudflare/api-token`) |
| `used_by` | one line, 60, saying what will use it |
| `fields` | one or two of `{id, label, secret, placeholder?}`: `id` is `^[a-z0-9][a-z0-9-]{0,23}$`, unique and not a name every JavaScript object already has (`constructor`; refused as `secret_field_id`, by the same rule in `question_card.py` and `questionCard.ts`), `label` one line of 40, `secret` a boolean (at least one field is true), `placeholder` one line of 40 |

`used_by`, `label` and `placeholder` may not begin or end with any of U+0009–000D, U+001C–001F, U+0020, U+0085, U+00A0, U+1680, U+2000–200A, U+2028, U+2029, U+202F, U+205F, U+3000 or U+FEFF: the union of JavaScript's `\s` and Python's `isspace()`, as an explicit set, since each language's own trim differs. The phone, the web reader and the daemon's checker refuse the same set; the phone's edge fixture `secret_card_edges_v1.json` sits beside `secret_card_v1.json` in both services' tests.

Refusals use the usual shape with a rule that begins `secret_`: `secret_required`, `secret_forbidden`, `secret_input_forbidden`, `secret_recommended`, `secret_response_mode`, `secret_options`, `secret_type`, `secret_unknown_key`, `secret_missing_key`, `secret_name`, `secret_used_by`, `secret_fields`, `secret_field_id`, `secret_field_duplicate`, `secret_field_label`, `secret_field_secret`, `secret_field_placeholder`. The daemon adds `secret_allow_custom`, `secret_disabled` and `secret_asker_refused` (below). Fixture: `secret_card_v1.json` beside the twelve cards, in both services' tests, with `secret_card_edges_v1.json` (two cards every reader refuses).

**It is never a text box.** A secret question is a `single_choice` with exactly one option, the decline (`label` “I don’t have it”, `value` `none`), and the daemon sets no `allow_custom` on it: the key is absent in every form a client reads. A client that cannot draw the card shows the body and that one option. `body` must say what is needed and that it must be entered on an updated app.

**Answers.** From a client the daemon accepts exactly two answers to a secret question, through `prompt.answer` and `notification.resolve`: the selection `none` with no text, and the shared skip text (`Skipped by operator`) with no selection, as `text` or, as the web sends it, `custom_text`. Any other text, and any `note`, is refused with `secret_text_refused`, without being stored, logged or echoed. The only other text a secret question can carry is the daemon's own `Saved as <name>`, with the card's own name. The store checks every secret answer again and keeps one form of each: the decline as the selection `none` with its canonical value, the skip as itself, and `Saved as` only with the card's own name; it refuses a note or any other selection, text or value, and keeps besides only the answer's record keys (ids, kind, label, `by`, `at`, `source`, actor provenance). The composite assistant, which answers by chat reply, cannot ask a secret card (`secret_asker_refused`). Any verified seat can still decline or skip another seat's secret card; that closes the card and carries no value.

**Off until the clients are out.** The daemon refuses to ask a secret card (`secret_disabled`) until `PENTACLE_SECRET_CARDS` is `1`, `true`, `on` or `yes`. Turn it on only after the web and phone builds that draw the card are released: an older client would offer the question to voice answers, draw Later's “Something else” box beside it, or keep a draft from its decline.

**Saving.** `secret.put {question_id, values}`, with `values` mapping every field id of the card to a non-empty single-line string of at most 4096 bytes, is accepted only on a connection authenticated as the operator (`admit_operator`); a seat's token (also one raised by the seat-operator setting), a service token, a scoped credential, the local-admin token and an anonymous loopback connection get `secret_unauthorized`. The daemon checks that the question is open and a secret card, writes each value to AWS SSM Parameter Store as a `SecureString` at `<prefix><name>/<field id>` (prefix `/pentacle/entered/`, set with `PENTACLE_ENTERED_SECRETS_PREFIX`; no description or tags), and only when every write has succeeded records the answer `Saved as <name>`, which the asking seat receives as the usual `[notification.answer]` line. The admitted principal is checked again just before that record. One save runs at a time per secret name, the store's own key: a lock on the name is held from the open check through the writes, any put-back and the answer, so of two saves at once (one card or two cards naming the same secret) one completes before the other starts, and a second save to an answered card gets `secret_question_closed` and writes nothing. That part runs to its end even when the saving connection closes, so a retry from another connection waits for a write still running. A skip, decline or Later (`notification.resolve`, `prompt.answer`, voice answers, `prompt.snooze`) sent to a secret card while it is being saved waits for the same lock, taken before the daemon's host-transfer lock as the save takes them, and then finds the card answered. The daemon reads the question id for that lock exactly as the answer's route reads it (a numeric id that routes to a card finds its lock too); if it cannot read the question first, it refuses the request with `question_read_failed` rather than run it without the lock. A card of two fields is written whole or not at all: the daemon first reads what the name holds (a failed read is `secret_write_failed` with nothing written), and when a later field write fails it puts back the earlier fields of this save, or deletes them where there was nothing before, and replies `secret_write_failed`. If the put-back itself fails (the store unreachable, say), it is logged by error class only and the name may be left holding a mix of old and new fields; the card stays open, so enter the complete pair again. The web card therefore never says nothing was saved: it says some fields may not be saved and asks for the whole set again. The daemon's AWS credentials therefore need `ssm:GetParametersByPath` with decryption and `ssm:DeleteParameter` on the prefix, besides `ssm:PutParameter`. A failure answers nothing, replies with a fixed message for its rule (`secret_values_invalid`, `secret_write_failed`, `secret_question_closed`, …) and never the text of an underlying error, and a retry overwrites. The store keeps earlier values of a name in its parameter history after it is saved again.

**A stored card that no longer passes the checker** (one asked before a rule tightened) is withheld: the daemon serves its notification without the question, leaves it out of `prompt.list` for every caller but its own asker, and logs a warning with the question id, so no client draws it as a plain question with a text box, voice or Later. The question stays open and the daemon still refuses any text answer to it; the asking agent can cancel it and ask again.

**Asking.** `agent-orch prompt ask --kind input --subkind secret --secret-name cloudflare/api-token --secret-used-by "DNS updates" --secret-field token:"API token":secret`; repeat `--secret-field id:label[:secret]` for a second field (a last part `secret` hides what is typed). The command builds the card and the decline option, takes no `--option`, and when the daemon cannot be reached it prints an error instead of asking inline in a chat. The answer line is one of the decline, a skip, or `Saved as <name>`. To ask again for a value that did not work, ask a new card for the same name with a `flag` block saying so.

**Using it.** `agent-orch secret run <name> --env VAR=<field id> [--env …] -- <command …>` reads the named fields from the store and runs the command on the seat's own host with each in its environment, and nowhere else: not its arguments, not the seat's environment. The command gets no terminal. Its standard output and standard error are passed through with every value, its base64 and URL-encoded forms and, for a card with two fields, the base64 of `<first>:<second>`, replaced by `[secret]`, also when split across two writes. A value under 8 characters is still replaced, and `secret run` prints once that a value this short cannot be hidden reliably. The exit status is returned. `agent-orch secret list` prints names, field ids and the time saved. No verb prints a value.

**What this does not protect.** An agent that deliberately calls the store with the host's own keys can read the value; so can one that reads the running command's environment (`/proc/<pid>/environ`, or `ps eww` on macOS), the files a command leaves behind when it caches a token, or a child process that inherits the environment; a command can transform a value and print it, which scrubbing does not catch. An agent on the machine that runs the web host can read the operator's own connection credential and so could call `secret.put` as the operator. A browser or system password manager may offer to save the field's value, and a pasted value stays on the clipboard. The stronger boundary is `spec_pentacle__agent_unreadable_secrets_2026_12`.

## View a stored parameter on the phone

An agent with an operator chat can run `agent-orch secret show /example/demo/wifi-password`. Only supply the full SSM name. A hidden worker asks its parent. The current desk uses its verified Home binding. The name is public metadata. The command returns a request ID and a requested status. The daemon checks the name without querying AWS, so the request gives no indication of whether the parameter exists.

The wire card is `{"v":1,"kind":"input","subkind":"secret_view","secret_view":{"store":"ssm","name":"/example/demo/wifi-password"}}`. Names start with a slash and have two to ten segments of one to 128 ASCII letters, digits, underscores, dots or hyphens. A segment cannot be `.` or `..`. The reserved `/aws/` prefix is refused. Entered parameters use their full paths too. The service supplies the title, body, asker stream ID, generation, display name and integer epoch seconds for creation and expiry. The deadline is ten minutes from the original request, including any time held for a ruling.

The existing question transport carries a single-choice record with one fixed decline (`not_shown`) for closing the card and no custom answer. Only one card may be open per requester. Both clients render the card inside the requesting chat. Web has no reveal action. The daemon rejects other answers, voice bindings, notes, snoozes, skips, dismissals and entry saves on this card. Only the service can record a receipt. A cancelled biometric check leaves the request open. After an authorized read, the outcome is Shown or Failed. Unused cards expire. A second read needs a fresh request.

The phone checks the exact name on the card before asking for fresh Face ID. The value remains local to the display for up to sixty seconds. Hide, backgrounding, disconnection, leaving the chat or locking drops it from the display. The operator must treat screenshots and screen recording as sensitive. See [approval and rollout](REMOTE_AUTH.md#phone-only-secret-viewing) for release conditions and limits.

## Web

The web client at `/` draws a typed card in the Questions card of the Lanes seat (`renderer/next/`). `parseQuestionCard` in `pentacle-chat-core/src/services/questionCard.ts` reads the card with the phone's rules; anything it cannot read is drawn as the plain form and stays answerable.

- **Where.** The list (`question_card` in `questions.js`) shows each waiting question by kind, title, source and age; one question shows alone with a pager. A spec's, goal's or lane's question card draws the same typed body and shares the draft.
- **Making a choice.** Routine and action cards use the same selection rows and Send as other choices. Typing replaces an untouched recommendation. Click a suggestion to keep it when adding words, click again to clear it, or choose another option. An input card starts without a selection. A code and a separate reply are mutually exclusive. Secret cards allow only the protected controls. The CLI explains these limits and warns about older phones on routine cards.
- **Pictures.** An image block and the larger picture under picture options open large on a click, Enter or Space; Escape, the close button or a press beside the picture closes it. A picture option still chooses and a review picture still opens Design.
- **What is sent.** `question_card_model.js` builds one [answer](#answers-do-not-change) for `notification.resolve`. An input value and note share `text`. Choice cards send `selections` and any words in `custom_text`, with the entry number on the first line when selected. Design feedback can include an explicitly selected option. It still requires words and leaves approval pending.
- **Later.** An action card without a code field shows the designed "Or do it later" row; every other card keeps the usual Later control.
- **Review.** The screens read from their blobs once per page (`question_pictures.js`). Clicking the picture re-reads the one notification, then opens the saved revision in Design beside the card as a set of its screens with that screen selected (`?rev=…&set=…`), including when `design.current` is false. The re-read is one more arrival in the page's notification store (`notificationStore`), ordered against every delivery like notification.list, so the newest observation of `design.current` wins; the card and the answer bar keep no copy and read the question as the page has it now. A click whose question is answered, closed, moved into or out of Later or left while its re-read is out, or that a newer click replaces, opens nothing; where the card is mounted (the Questions card, a lane, a spec page, the Later list) does not matter. A question sent to Later elsewhere closes the Design its card opened, as a Later from the card does; a card already in Later when it opened Design keeps it. The card's question owns the Design it opened ([the owner](WEB_NEXT.md), read from `design.showing().owner`). Stepping the card moves Design only while this question owns the same revision; Design owned by another review, or by none, stays as it is. Design this card opened closes when the question is answered, sent to Later or left while Design still shows that board, also after Whole board; after Home, another board or another review's set it stays. The set carries the review's answer bar, which answers through this card's send and draft; an answer sent from the bar closes Design after the bar's receipt. Design's Home lists open reviews first (see [WEB_NEXT.md](WEB_NEXT.md)). Feedback can be typed or spoken (`question_dictation.js`, the composers' recorder and microphone rule). While it records, the box gives way to the chat composer's recording panel (cancel, dot, time, bars), and Send feedback sends the typed text and what was said without showing the words first; a failed or empty transcript brings the box back with an error and sends nothing, and leaving the question throws the recording away. A recording never starts in a hidden page; one that is running when the page is hidden ends, and its words wait behind the typed text until the person sends them. A recording belongs to the box it was started in (`question_voice.js`): a redraw keeps it, and shutting the box or opening another comment ends it. It also ends, and is thrown away, within two seconds of its box leaving the screen for any reason. The microphone tapped last records, in a box or a chat, and ends the recording before it; words already on their way still reach their own box. A recording never reaches a chat; only Send feedback answers.
- **Design review comments.** Under the answer bar's set, Design offers a Preview | Comment switch once the store is proven ([Design review comments](#design-review-comments), [WEB_NEXT.md](WEB_NEXT.md)). Send feedback then answers `<n> comments`; in Comment mode Give feedback opens the whole design's group, and in Preview it is the feedback box as before. The Questions card is unchanged.
- **Report review.** Open the tile from Questions or a lane, goal or spec. The card shows one disabled Submit until it reads the report. A failed read names the report, review or comments and offers Retry. The web client requests [version 2](report_assets.md#version-2) with its build ID only for card reads.
  - **Version 1.** Reject and Accept wait for the comment count. Unresolved comments replace them with Submit feedback. A failed count disables answers, including a spoken Reject, and keeps the reason. Retry reads both the report and its comments.
  - **Version 2.** Open a section in the outline, check it to accept, or press its comment mark. Click the title, a block, a list item, a fact or a table row to comment there. Enter or the arrow adds the comment. The mic uses the same recording panel as review feedback. Section counts show unsent entries first, then unresolved threads when nothing is staged. Sort a table by pressing a heading. Empty cells stay last and comments follow their original rows. The browser draws charts locally.
  - **Submit.** Uncheck an unsent accept or delete an unsent entry to undo it. Submit sends all staged decisions, including replies. A partial submission leaves the card open with a receipt. Use Next to find open sections while replies are waiting. Resolve or reply under an answer. With no answers waiting, Accept the rest checks every remaining open section. Done finishes a review with nothing staged and nothing left. If a newer publication arrives, the old card can show it read-only until the new card takes over.
- **Secret entry.** `question_secret.js` keeps what is typed only in the card's entry (`values` and `shown` inherit nothing). While Save is in flight the card is inactive: Skip, the decline and Later (and its presets) are disabled and ignore a press, so the card never reads Skipped when a value was stored, or the reverse. Leaving the card and coming back while Save is in flight keeps it so (what was typed is cleared, the Saving state is not); the daemon also holds such an answer until the save ends.
