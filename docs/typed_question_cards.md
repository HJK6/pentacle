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
| `subkind` | optional. `approval`: `spend`, `send`, `limit`, `permission`, `routine`. `action`: `code`. Not on other kinds |
| `recommended` | optional option `value`; `single_choice` only; not on `check`, `review` or subkind `routine`. Clients mark and preselect it |
| `deadline` | optional, one line, 60 |
| `blocks` | optional, up to 6, shown between the title and the answer area in the given order |
| `blocks_after` | optional, up to 2 `text` blocks, shown after the options |
| `input` | required on `input`; allowed on `action` with subkind `code`; not elsewhere |
| `design` | required on `review`; not elsewhere |

Types are strict: numbers are finite JSON numbers (not strings or booleans), every list holds the stated count, text is a single trimmed non-empty line, and a key not listed is refused. Limits count Unicode code points.

Kind rules: `input` uses `free_text` and no options; every other kind uses `single_choice` (`decision` may use `multi_choice`, without `recommended`); `routine` has exactly two options; `review` has exactly one, the approval; an `action` without `input` gives its done option first.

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

## Refusals

A violation is refused at ask time with the existing `QuestionFormatError` shape (`field`, `rule`, `message`, `limit`, `actual`); the command applies the same checks first and prints them. Rules begin `card_`, `option_` or `design_`; a missing blob is `card_blob_missing`. This validates the new field only: a question without `card` is accepted exactly as before, and a `card` key, which used to be kept without being read, is now checked. A card already stored that does not pass is not served; clients get the question without `card`.

## Answers do not change

`prompt.answer` stays `{question_id, selections?, text?}` and `notification.resolve` stays as it is; the web card sends a choice answer's note as `custom_text`. The lines an asking agent receives (`[notification.answer]`, with `text_json=` or `custom_text_json=` for multi-line text) are unchanged. The one text slot of a typed card is used like this:

- a value from `input`: the first line is the value, then a space and the unit when units exist (`8 mm`); a note follows on a new line;
- a number for `entry`: the option value is selected and the first line of the text is the number with its unit (`85%`), a note on a new line;
- a note on any other option: the option is selected and the text is the note;
- his own answer instead of the options: no selection, the text is the answer.

A client that does not draw `entry` can send that option with any text or none; the author gives the option a `description` that says what to type and treats a missing number as an incomplete answer.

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
```

`--kind`, `--subkind`, `--recommended` and `--deadline` build a card without blocks. `--card-file` is a JSON `card` object; an `image` block or option image may give `path` (PNG or JPEG) instead of `blob`, and the command uploads it. Flags and file combine; a key given both ways is an error. `--option-json` accepts `group`, `chip`, `entry` and `image`.

`--kind review` reads the board from the Design library on this host and fills `card.design`: with `--design-view` those screens in the order given, otherwise every screen of the board that is not a prototype, in board order (more than 12 fails and says how many). All screens come from one read of the verified current revision; if the selected revision changes while the command is resolving, it fails and nothing is asked. A board under review is not republished while its card is open: close the card, publish, ask again.

The inline fallback printed when the daemon is unreachable keeps today's fields and leaves `card` out.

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

## Web

The web client at `/` draws a typed card in the Questions card of the Lanes seat (`renderer/next/`). `parseQuestionCard` in `pentacle-chat-core/src/services/questionCard.ts` reads the card with the phone's rules; anything it cannot read is drawn as the plain form and stays answerable.

- **Where.** The list (`question_card` in `questions.js`) shows each waiting question by kind, title, source and age; one question shows alone with a pager. A spec's, goal's or lane's question card draws the same typed body and shares the draft.
- **Parts and order.** `question_typed.js` draws the kind line, source, title, deadline, the blocks (`question_blocks.js`) or the body, the answer area, `blocks_after`, the one text field and the footer. A recommended option starts selected until he types over it unclicked; a selection he clicked stays and the text becomes its note.
- **What is sent.** Through `notification.resolve`, as in [Answers do not change](#answers-do-not-change): an `input` value as `text` (`8 mm`), an `entry` number as the option plus `custom_text` (`85%`), a note on an option, his own answer or a code as `custom_text`, review feedback as `custom_text` with no selection. `question_card_model.js` builds each answer; nothing unseen is sent.
- **Later.** An action card without a code field shows the designed "Or do it later" row; every other card keeps the usual Later control.
- **Review.** The screens read from their blobs once per page (`question_pictures.js`). Clicking the picture re-reads the one notification, then opens that screen in Design beside the card, or the board when `design.current` is false. Stepping the card moves a Design that shows that board; the Design closes when the question is answered, sent to Later or left, unless it shows another board. Feedback can be typed or spoken (`question_dictation.js`, the composers' recorder and microphone rule). While it records, the box gives way to the chat composer's recording panel (cancel, dot, time, bars), and Send feedback sends the typed text and what was said without showing the words first; a failed or empty transcript brings the box back with an error and sends nothing, and leaving the question throws the recording away. A recording never reaches a chat; only Send feedback answers.
