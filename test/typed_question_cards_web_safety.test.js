'use strict';

// A typed card reaches the web renderer as the daemon sends it: with `card` on the question and extra
// keys on its options. The web draws it as its typed card and answers it through the unchanged resolve
// path; a card this build cannot read is drawn as the plain card it always was.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { createQuestions } = require('../renderer/next/questions');
const { durableQuestionOptionBModel } = require('../renderer/durable_question_model');

const FIXTURE = path.join(__dirname, '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'typed_cards_v1.json');
const CARDS = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards;
const SHA = 'b'.repeat(64);

// The frame the daemon builds for one open question (`Notify._serialize`).
function frame(card) {
  const seeded = JSON.parse(JSON.stringify(card).replaceAll('0'.repeat(64), SHA));
  const question = {
    question_id: `q-${seeded.id}`, producer_stream_id: 'fixture:v2-lead', response_mode: seeded.response_mode,
    options: seeded.options, state: 'open', answer: null, snoozed_until: null, allow_custom: true, card: seeded.card,
  };
  if (question.card.design) question.card.design.current = true;
  return {
    notification_id: `notice-${seeded.id}`, producer: 'agent_question.v1', state: 'open', severity: 'info',
    title: seeded.title, body: seeded.body, actions: [{ kind: 'yes_no' }], question,
  };
}

function mount() {
  const dom = new JSDOM('<!doctype html><html><body><div id="list"></div></body></html>');
  return { dom, document: dom.window.document };
}

const flush = async () => { for (let i = 0; i < 8; i += 1) await new Promise((resolve) => setImmediate(resolve)); };

test('unreadable phone-only view never falls back to an answer control', () => {
  const notification = {
    notification_id: 'view-notice', producer: 'agent_question.v1', state: 'open',
    title: 'See a secret', body: 'Open Pentacle on your phone to see it.',
    question: { question_id: 'view-request', producer_stream_id: 'host:agent', state: 'open',
      response_mode: 'free_text', allow_custom: true, options: [],
      card: { v: 2, kind: 'input', subkind: 'secret_view' } },
  };
  const model = durableQuestionOptionBModel(notification);
  assert.equal(model.free_text, false);
  assert.equal(model.canSkip, false);
  assert.equal(model._unavailable, true);
  const { dom, document } = mount();
  const questions = createQuestions({ document, notifications: [notification] });
  questions.mountList(document.getElementById('list'));
  assert.equal(document.querySelector('textarea, input, .next-question-send, .next-question-skip'), null);
  questions.dispose(); dom.window.close();
});

// One natural answer per card: the arguments `notification.resolve` must receive.
const NATURAL = {
  routine: { act: (document) => { document.querySelector('.next-question-option').click(); document.querySelector('.next-question-send').click(); }, expect: { selections: ['start'], submit: true } },
  action: { act: (document) => { document.querySelector('.next-question-option').click(); document.querySelector('.next-question-send').click(); }, expect: { selections: ['done'], submit: true } },
  'action-code': { act: (document, dom) => { const field = document.querySelector('.nq-input'); field.value = 'CODE-1'; field.dispatchEvent(new dom.window.Event('input', { bubbles: true })); document.querySelector('.next-question-send').click(); }, expect: { custom_text: 'CODE-1', submit: true } },
  input: { act: (document, dom) => { const field = document.querySelector('.nq-input'); field.value = '8'; field.dispatchEvent(new dom.window.Event('input', { bubbles: true })); document.querySelector('.next-question-send').click(); }, expect: { text: '8 mm', submit: true } },
  check: { act: (document) => { document.querySelector('.next-question-option').click(); document.querySelector('.next-question-send').click(); }, expect: (card) => ({ selections: [card.options[0].value], submit: true }) },
  review: { act: (document) => document.querySelector('.nq-approve').click(), expect: { selections: ['approve'], submit: true } },
};

for (const card of CARDS) {
  test(`typed card "${card.id}" keeps its options in the model and draws and answers as its typed card`, async () => {
    const notification = frame(card);
    const model = durableQuestionOptionBModel(notification);
    assert.equal(model.header, card.title);
    assert.equal(model.prompt, card.body);
    assert.equal(model.response_mode, card.response_mode);
    assert.deepEqual(model.options.map(option => [option.label, option.value]), card.options.map(option => [option.label, option.value]));
    for (const [index, option] of notification.question.options.entries()) {
      for (const key of ['group', 'chip', 'entry', 'image']) assert.deepEqual(model.options[index][key], option[key], `${card.id} option ${index} keeps ${key}`);
    }

    const calls = [];
    const { dom, document } = mount();
    const questions = createQuestions({
      document, notifications: [notification],
      cc: { notificationResolve: async (...args) => { calls.push(args); return { ok: true }; }, chatFetchBlob: async () => ({ ok: false }) },
      receiptMs: 5000,
    });
    questions.mountCard(document.getElementById('list'), {});
    document.querySelector('.nq-row').click();
    assert.ok(document.querySelector('.nq-form'), 'drawn as a typed card');
    assert.equal(document.querySelector('.nq-title').textContent, card.title);
    assert.match(document.querySelector('.nq-kind').textContent, new RegExp(`^${card.card.kind.toUpperCase()}`));

    const natural = NATURAL[card.id];
    if (natural) natural.act(document, dom);
    else document.querySelector('.next-question-send').click();
    await flush();
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], notification.notification_id);
    const expected = natural ? (typeof natural.expect === 'function' ? natural.expect(card) : natural.expect)
      : { selections: [card.card.recommended ?? card.options[0].value], submit: true };
    assert.deepEqual(calls[0][2], expected);
    questions.dispose();
    dom.window.close();
  });

  test(`typed card "${card.id}" with a card the reader refuses is drawn and answered as the plain card`, async () => {
    const notification = frame(card);
    notification.question.card = { ...notification.question.card, v: 2 };
    const calls = [];
    const { dom, document } = mount();
    const questions = createQuestions({
      document, notifications: [notification],
      cc: { notificationResolve: async (...args) => { calls.push(args); return { ok: true }; } },
      receiptMs: 5000,
    });
    questions.mountList(document.getElementById('list'));
    assert.equal(document.querySelector('.nq-form'), null);
    assert.equal(document.querySelector('.next-question-heading-title').textContent, card.title);
    assert.equal(document.querySelector('.next-question-prompt').textContent, card.body);
    const options = [...document.querySelectorAll('.next-question-option')];
    assert.equal(options.length, card.options.length);
    if (card.response_mode === 'free_text') {
      const own = document.querySelector('.next-question-own');
      own.value = '8 mm';
      own.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    } else {
      options[0].click();
    }
    document.querySelector('.next-question-send').click();
    await flush();
    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0][2], card.response_mode === 'free_text'
      ? { text: '8 mm', submit: true }
      : { selections: [card.options[0].value], submit: true });
    questions.dispose();
    dom.window.close();
  });
}
