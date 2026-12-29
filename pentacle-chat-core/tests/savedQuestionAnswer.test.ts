import assert from 'node:assert/strict';
import test from 'node:test';
import { threadAnswerId } from '../src/services/threadTimeline.ts';
import { savedQuestionAnswer } from '../src/services/questionAnswerFormat.ts';

const question = {
  state: 'consumed', options: [{ value: 'a', label: 'First' }, { value: 'b', label: 'Second' }],
  card: { recommended: 'a' }, answer: { selections: ['b'], note: 'Line 1\nLine 2' },
};

test('saved choices use option identity, including multiple selections and older single values', () => {
  assert.deepEqual(savedQuestionAnswer(question), { selectedIndices: [2], text: '', note: 'Line 1\nLine 2' });
  for (const value of ['b', { answer: 'b' }]) {
    assert.deepEqual(savedQuestionAnswer({ ...question, answer: { value } })?.selectedIndices, [2]);
  }
  assert.deepEqual(savedQuestionAnswer({ ...question, answer: { selections: ['b', 'a'], custom_text: 'Extra\nwords' } }),
    { selectedIndices: [1, 2], text: 'Extra\nwords', note: '' });
  assert.deepEqual(savedQuestionAnswer({ ...question, answer: { custom_text: 'Other' } })?.selectedIndices, []);
});

test('no invented choice or completed answer for an unavailable, skipped, secret or unsettled record', () => {
  for (const state of ['open', 'expired', 'dismissed', 'pending', 'failed']) {
    assert.equal(savedQuestionAnswer({ ...question, state }), null);
  }
  for (const card of [{ subkind: 'secret' }, { secret_view: {} }, { subkind: 'secret_view' }, { secret: {} }, { input: { type: 'code' } }]) {
    assert.equal(savedQuestionAnswer({ ...question, card }), null);
  }
  for (const answer of [{ selections: ['unknown'] }, { text: 'Skipped by operator' }, { note: 'Just a note' }]) {
    assert.equal(savedQuestionAnswer({ ...question, answer }), null);
  }
});

test('a thread answer must be complete, visible and bound to the same question', () => {
  const row = { author: 'operator', happened_at: '2026-01-01T00:00Z', opening_words: 'Second', detail: '',
    subject_kind: 'answer', subject_stream: '', entry_kind: 'answer', subject_id: 'one',
    pointer: { question_id: 'one', notification_id: 'notice' }, full_text: true, text: 'Second', source_missing: false };
  assert.equal(threadAnswerId(row), 'notice');
  for (const changed of [{ source_missing: true }, { full_text: false }, { subject_id: 'two' }, { entry_kind: 'question' }]) {
    assert.equal(threadAnswerId({ ...row, ...changed }), undefined);
  }
});
