'use strict';

// A typed card reaches today's web renderer as the daemon sends it: with `card` on the question and
// extra keys on its options. The renderer must still draw it as the plain card it knows and answer it
// exactly as before. How the web draws a typed card is a later item; this only proves nothing breaks.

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

for (const card of CARDS) {
  test(`typed card "${card.id}" still draws and answers as a plain card`, async () => {
    const notification = frame(card);
    const model = durableQuestionOptionBModel(notification);
    assert.equal(model.header, card.title);
    assert.equal(model.prompt, card.body);
    assert.equal(model.response_mode, card.response_mode);
    assert.deepEqual(model.options.map(option => [option.label, option.value]), card.options.map(option => [option.label, option.value]));

    const calls = [];
    const { dom, document } = mount();
    const questions = createQuestions({
      document, notifications: [notification],
      cc: { notificationResolve: async (...args) => { calls.push(args); return { ok: true }; } },
      receiptMs: 5000,
    });
    questions.mountList(document.getElementById('list'));
    assert.equal(document.querySelector('.next-question-heading-title').textContent, card.title);
    assert.equal(document.querySelector('.next-question-prompt').textContent, card.body);
    const options = [...document.querySelectorAll('.next-question-option')];
    assert.equal(options.length, card.options.length);
    assert.deepEqual(options.map(option => option.querySelector('.next-question-option-label').textContent), card.options.map(option => option.label));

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
    assert.equal(calls[0][0], notification.notification_id);
    assert.deepEqual(calls[0][2], card.response_mode === 'free_text'
      ? { text: '8 mm', submit: true }
      : { selections: [card.options[0].value], submit: true });
    questions.dispose();
    dom.window.close();
  });
}
