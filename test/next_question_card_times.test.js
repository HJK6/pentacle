'use strict';

// Question cards draw their UTC times in the device zone (spec_pentacle__chat_date_phrase_utc_convert_2026_12,
// criteria 5 and 9, reopened). The card's own created time is the context; what is sent back stays raw.

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createQuestions } = require('../renderer/next/questions');

const CREATED = '2026-12-15T10:17:01Z';
const ZONES = [
  ['America/Chicago', { at: '7:30 AM CST', reset: '10:00 AM CST', range: '9:00 AM CST–10:00 AM CST', drill: '10:25 AM CST-11:45 AM CST' }],
  ['Asia/Kolkata', { at: '7:00 PM GMT+5:30', reset: '9:30 PM GMT+5:30', range: '8:30 PM GMT+5:30–9:30 PM GMT+5:30', drill: '9:55 PM GMT+5:30-11:15 PM GMT+5:30' }],
];

function under(zone, fn) {
  const saved = process.env.TZ;
  process.env.TZ = zone;
  return Promise.resolve().then(fn).finally(() => { if (saved === undefined) delete process.env.TZ; else process.env.TZ = saved; });
}

function typed() {
  return {
    notification_id: 'n-typed', producer: 'agent_question.v1', state: 'open', severity: 'info', created_at: CREATED,
    title: 'Our Claude hits 90% around 13:30 UTC', body: 'Body words 13:30 UTC',
    actions: [{ kind: 'yes_no' }],
    question: {
      question_id: 'q-typed', producer_stream_id: 'fixture:v2-lead', response_mode: 'single_choice', state: 'open', answer: null, snoozed_until: null, allow_custom: true,
      options: [
        { label: 'Wait until 16:00 UTC', value: 'wait-16:00 UTC', description: 'Back at 13:30Z' },
        { label: 'Stop now', value: 'stop' },
      ],
      card: {
        v: 1, kind: 'decision', deadline: 'by 16:00 UTC',
        blocks: [
          { type: 'text', text: 'No heavy work 15:00–16:00Z' },
          { type: 'facts', rows: [{ label: 'Drill', value: '16:25-17:45 UTC' }] },
        ],
        blocks_after: [{ type: 'text', text: 'Resumes 16:00 UTC' }],
      },
    },
  };
}

function plain() {
  return {
    notification_id: 'n-plain', producer: 'agent_question.v1', state: 'open', severity: 'info', created_at: CREATED,
    title: 'Plain at 13:30 UTC', body: 'Plain body 16:25-17:45 UTC',
    actions: [{ kind: 'yes_no' }],
    question: {
      question_id: 'q-plain', producer_stream_id: 'fixture:v2-lead', response_mode: 'single_choice', state: 'open', answer: null, snoozed_until: null, allow_custom: true,
      options: [{ label: 'Keep until 16:00 UTC', value: 'keep-16:00 UTC', description: 'Until 13:30Z' }, { label: 'Drop', value: 'drop' }],
    },
  };
}

// An option delivered without a `value`: the answer is the label as written, never the converted label.
function noValue() {
  const notification = plain();
  notification.notification_id = 'n-novalue';
  notification.question.question_id = 'q-novalue';
  notification.question.options = [{ label: 'Wait until 16:00 UTC', description: 'Back at 13:30Z' }, { label: 'Stop now', value: 'stop' }];
  return notification;
}

function setup(notifications) {
  const dom = new JSDOM('<!doctype html><html><body><div id="card"></div></body></html>', { url: 'https://example.test/' });
  const calls = [];
  const control = createQuestions({
    document: dom.window.document, notifications, receiptMs: 30, storage: null,
    cc: { notificationResolve: async (...args) => { calls.push(args); return { ok: true }; } },
  });
  control.mountCard(dom.window.document.getElementById('card'), { onClose() {} });
  const $ = selector => dom.window.document.querySelector(selector);
  const $$ = selector => [...dom.window.document.querySelectorAll(selector)];
  return { control, calls, $, $$, text: () => dom.window.document.getElementById('card').textContent, dispose() { control.dispose(); dom.window.close(); } };
}

for (const [zone, want] of ZONES) {
  test(`${zone}: the list row, the typed card and the plain card draw every time in the device zone`, async t => {
    await under(zone, async () => {
      const s = setup([typed(), plain()]);
      t.after(() => s.dispose());
      assert.deepEqual(s.$$('.nq-row-title').map(node => node.textContent), [`Our Claude hits 90% around ${want.at}`, `Plain at ${want.at}`]);
      s.$$('.nq-row')[0].click();
      assert.equal(s.$('.nq-title').textContent, `Our Claude hits 90% around ${want.at}`);
      assert.equal(s.$('.nq-due').textContent.includes(want.reset), true, s.$('.nq-due').textContent);
      const words = s.text();
      for (const part of [want.range, want.drill, `Resumes ${want.reset}`, `Wait until ${want.reset}`, `Back at ${want.at}`]) assert.ok(words.includes(part), `${part} in ${words}`);
      assert.ok(!/\bUTC\b|\d{2}:\d{2}Z/.test(words), words);
      // The answer sent back is the raw option value.
      s.$$('.next-question-option')[0].click();
      s.$('.next-question-send').click();
      await new Promise(resolve => setTimeout(resolve, 20));
      assert.deepEqual(s.calls[0][2], { selections: ['wait-16:00 UTC'], submit: true });
    });
  });

  test(`${zone}: the plain question card converts its prompt and option text, and sends the raw value`, async t => {
    await under(zone, async () => {
      const s = setup([plain()]);
      t.after(() => s.dispose());
      s.$('.nq-row').click();
      const words = s.text();
      for (const part of [`Plain at ${want.at}`, `Plain body ${want.drill}`, `Keep until ${want.reset}`, `Until ${want.at}`]) assert.ok(words.includes(part), `${part} in ${words}`);
      assert.ok(!/\bUTC\b|\d{2}:\d{2}Z/.test(words), words);
      s.$$('.next-question-option')[0].click();
      s.$('.next-question-send').click();
      await new Promise(resolve => setTimeout(resolve, 20));
      assert.deepEqual(s.calls[0][2], { selections: ['keep-16:00 UTC'], submit: true });
    });
  });
}

for (const [zone, want] of ZONES) {
  test(`${zone}: an option with no value sends its label as written, and draws the converted label`, async t => {
    await under(zone, async () => {
      const s = setup([noValue()]);
      t.after(() => s.dispose());
      s.$('.nq-row').click();
      assert.ok(s.text().includes(`Wait until ${want.reset}`), s.text());
      s.$$('.next-question-option')[0].click();
      s.$('.next-question-send').click();
      await new Promise(resolve => setTimeout(resolve, 20));
      assert.deepEqual(s.calls[0][2], { selections: ['Wait until 16:00 UTC'], submit: true });
    });
  });
}

for (const [zone] of ZONES) {
  test(`${zone}: Later quotes the question title to the agent as written`, async t => {
    await under(zone, async () => {
      const sent = [];
      const dom = new JSDOM('<!doctype html><html><body><div id="card"></div></body></html>', { url: 'https://example.test/' });
      const control = createQuestions({
        document: dom.window.document, notifications: [typed()], storage: null,
        cc: { notificationResolve: async () => ({ ok: true }), promptSnooze: async () => ({ ok: true }) },
        sendLaterMessage: message => { sent.push(message); return 'send-1'; }, laterMessageState: () => ({ status: 'dispatched' }),
      });
      t.after(() => { control.dispose(); dom.window.close(); });
      const card = dom.window.document.getElementById('card');
      control.mountCard(card, { onClose() {} });
      const click = label => [...card.querySelectorAll('button')].find(button => button.textContent === label).click();
      card.querySelector('.nq-row').click();
      click('Later');
      click('Something else');
      const input = card.querySelector('[aria-label="When should this question return?"]');
      input.value = 'After 16:00 UTC';
      input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
      click('Send to front desk');
      assert.deepEqual(sent, ['Later for question q-typed "Our Claude hits 90% around 13:30 UTC": After 16:00 UTC']);
    });
  });
}

test('a frame that repeats a question converts nothing again; a changed question or a new zone redraws', async t => {
  await under('America/Chicago', async () => {
    const cards = Array.from({ length: 5 }, (_, at) => ({ ...typed(), notification_id: `n${at}`, question: { ...typed().question, question_id: `q${at}` } }));
    const s = setup(cards);
    t.after(() => s.dispose());
    const Real = Intl.DateTimeFormat;
    let built = 0;
    Intl.DateTimeFormat = function (...args) { built += 1; return new Real(...args); };
    try {
      s.control.update({ notifications: cards.map(card => ({ ...card })) });
    } finally {
      Intl.DateTimeFormat = Real;
    }
    // One read of the device zone for the frame; no card is converted again.
    assert.equal(built, 1);
    s.control.update({ notifications: [{ ...cards[0], title: 'Moved to 14:30 UTC' }, ...cards.slice(1)] });
    assert.equal(s.$$('.nq-row-title')[0].textContent, 'Moved to 8:30 AM CST');
    process.env.TZ = 'Asia/Kolkata';
    s.control.update({ notifications: cards });
    assert.equal(s.$$('.nq-row-title')[0].textContent, 'Our Claude hits 90% around 7:00 PM GMT+5:30');
  });
});

// The release run loads the card modules with plain node, no tsx: chat-core's sibling imports need their `.ts`.
test('the card models load in plain node with no loader', () => {
  const { execFileSync } = require('node:child_process');
  const path = require('node:path');
  const env = { ...process.env };
  delete env.NODE_OPTIONS;
  // Absolute paths, so the packaging scan's require search finds no relative literal here.
  const models = ['renderer/next/question_card_model.js', 'renderer/durable_question_model.js'].map(file => JSON.stringify(path.join(__dirname, '..', file)));
  const load = `${models.map(file => `require(${file});`).join(' ')} process.stdout.write('loaded')`;
  assert.equal(execFileSync(process.execPath, ['-e', load], { env, encoding: 'utf8' }), 'loaded');
});
