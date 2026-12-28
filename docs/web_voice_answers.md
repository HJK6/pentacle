# Voice input in Questions

Open **Questions** and choose a review. In a supported feedback or comment
field, select **Speak** and grant microphone access. Cancel to discard a take.
Use the send control when you are ready. The field uses the transcribed
words immediately, without a transcript preview. For reports, check the
staged items before [submitting the review](typed_question_cards.md#version-2-review).

Leaving the question stops the recording and keeps typed text. So does a box
that is off screen for two seconds. Starting a recording elsewhere on the page,
in another box or a chat, discards the previous take. Hiding the page ends the
recording and puts its words behind the typed text; nothing is sent. See
[microphone selection](web_mic_source.md) for input settings.

[Review controls](https://github.com/HJK6/pentacle-web/blob/main/renderer/next/question_voice.js) use
[browser dictation](https://github.com/HJK6/pentacle-web/blob/main/renderer/next/question_dictation.js). Dictation
returns text to the field. Its caller handles feedback, comments and
answers. Clients sending a recording bound to several questions use the
separate wire contract below.

## Wire contract and refusal

The `voice_answers.v1` contract carries question bindings. The daemon's authoritative shape
and validation live in [`voice_answers.py`](../services/chat-stream-v2/voice_answers.py);
its integration vectors live in
[`test_voice_answers.py`](../services/chat-stream-v2/tests/test_voice_answers.py).
Coverage segment timestamps preserve the mobile port's one-decimal rounding.
The host applies the daemon's three-decimal normalization to the wire shape.

The existing composite `send` carries only the newly allowed binding beside
ordinary voice metadata:

- `meta.voice`: positive captured duration in `duration_s`
- `meta.voice_answers`: `version: 1`, `recording_id`, `blob_sha`, `duration_s`,
  and 1–20 items
- Each item: unique `key`, `question_id`, `notification_id`,
  `producer_stream_id`, `surface_stream_id`, `prompt`, and
  `segment: { start_s, end_s }`

The five item identifiers, recording identifier and blob hash are nonempty
strings of at most 200 characters. The prompt is a string of at most 2,000
characters. Durations and segment endpoints are finite non-negative numbers,
not booleans; the end cannot precede the start. The host normalizes the allowed
shape and excludes unrelated metadata keys.

An invalid supplied binding is never stripped silently. The host does not
send it and returns `error_code: voice_answers_invalid`. Converting a rejected take to a plain voice note requires a separate
operator choice. A message with only `meta.voice` marks no question answered.

The real daemon validates question identities under the authenticated operator,
deduplicates on `recording_id`, and places `voice_answers_status` on the USER
echo. `bound` means the take was attached, not that a question was answered.
`dropped` produces **Couldn't attach questions**; stale keys remain available
on the projected row. The ported shared-core slice carries this status and the
bound-item count without syncing unrelated mobile changes.

## Verification

See [question tests](https://github.com/HJK6/pentacle-web/blob/main/test/next_questions.test.js) and
[report review tests](https://github.com/HJK6/pentacle-web/blob/main/test/next_report_questions.test.js). The multi-question
binding fixtures exercise a separate client flow. A passing fixture does
not establish browser microphone permission or successful live transcription.
