'use strict';

// The web gate scenario for typed question cards (spec_pentacle__web_question_card_types_2026_12): the twelve fixture
// cards delivered as notification frames, drawn in the Questions card, screenshotted and answered once each.

const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const FIXTURE = path.join(__dirname, '..', '..', '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'typed_cards_v1.json');
// A 4 by 3 PNG for every blob, so pictures draw without a blob store.
const PICTURE = 'iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmRAAAAFElEQVR4nGP8z8Dwn4EIwESMolGFxAEAj6gDDVQ1A2gAAAAASUVORK5CYII=';

function seeded(card) {
  let counter = 0;
  return JSON.parse(JSON.stringify(card).replace(/0{64}/g, () => String((counter++ % 9) + 1).repeat(64)));
}

function notification(card) {
  if (card.card.design) card.card.design.current = true;
  return {
    notification_id: `typed-notice-${card.id}`, producer: 'agent_question.v1', state: 'open', severity: 'info', title: card.title, body: card.body,
    created_at: new Date(Date.now() - 5 * 60000).toISOString(), actions: [{ kind: 'yes_no' }],
    question: {
      question_id: `typed-${card.id}`, producer_stream_id: 'local:web-gate-1', response_mode: card.response_mode, options: card.options,
      state: 'open', answer: null, snoozed_until: null, spec_id: null, allow_custom: true, card: card.card,
    },
  };
}

// What each fixture card sends for its natural answer: how to give it, and the resolve arguments.
const NATURAL = {
  spend: { send: true, args: { selections: ['approve'], submit: true } },
  send: { send: true, args: { selections: ['full'], submit: true } },
  limit: { send: true, args: { selections: ['raise_90'], submit: true } },
  permission: { send: true, args: { selections: ['read_once'], submit: true } },
  routine: { click: '.nq-routine-first', args: { selections: ['start'], submit: true } },
  decision: { send: true, args: { selections: ['auto'], submit: true } },
  'decision-pictures': { send: true, args: { selections: ['steps'], submit: true } },
  action: { send: true, args: { selections: ['done'], submit: true } },
  'action-code': { type: ['.nq-input', 'CODE-1'], send: true, args: { custom_text: 'CODE-1', submit: true } },
  input: { type: ['.nq-input', '8'], send: true, args: { text: '8 mm', submit: true } },
  check: { click: '.next-question-option', send: true, args: { selections: ['yes'], submit: true } },
  review: { click: '.nq-approve', args: { selections: ['approve'], submit: true } },
};

async function typedQuestions(ctx) {
  const { session, report } = ctx;
  const cards = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards.map(seeded);
  const notices = cards.map(notification);
  const wait = (expression, label) => session.waitFor(expression, { timeoutMs: ctx.timeoutMs, label });
  const shot = name => session.screenshot(path.join(report.dir, name));
  const capture = await session.send('Page.addScriptToEvaluateOnNewDocument', { source: `(() => { const Native=window.WebSocket; window.WebSocket=class extends Native { constructor(...args) { super(...args); window.__fixtureSocket=this; } }; })()` });
  const { visit } = require('./next_scenarios');
  try {
    await visit(ctx, 1440);
    await session.eval(`(() => {
      window.__fixtureAnswers = [];
      window.cc.notificationResolve = async (...args) => { window.__fixtureAnswers.push(args); return { ok: true }; };
      window.cc.chatFetchBlob = async () => ({ ok: true, content_b64: ${JSON.stringify(PICTURE)} });
      window.cc.promptList = async () => ({ ok: true, questions: [] });
      window.cc.notificationList = async args => ({ ok: true, notifications: ${JSON.stringify(notices)}.filter(item => (args?.notification_ids || []).includes(item.notification_id)) });
      const emit = frame => window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', args: [frame], fixture: true }) }));
      for (const notice of ${JSON.stringify(notices)}) emit({ type: 'notification', notification: notice });
      return true;
    })()`);
    await wait(`document.querySelector('.rail-button[aria-label^="Questions"]')?.dataset.count === '${cards.length}'`, 'the rail counts the twelve questions');
    // A seat that is already open on Lanes takes the question mark in place.
    await session.click('.rail-button[aria-label^="Questions"]');
    await wait("!!document.querySelector('.questions-face:not([hidden]) .nq-row')", 'the Questions card lists the questions');
    report.ok('the question mark opens Questions in the Lanes seat and no popover', await session.eval(`!document.querySelector('.questions-popover') && document.querySelectorAll('.nq-row').length === ${cards.length} && document.querySelector('.nq-count').textContent === '${cards.length} waiting'`));
    await shot('next-typed-list.png');

    for (const card of cards) {
      const natural = NATURAL[card.id];
      await session.click(`.nq-row[data-question-id="typed-${card.id}"]`);
      await wait(`document.querySelector('.nq-form')?.dataset.kind === '${card.card.kind}' && document.querySelector('.nq-title')?.textContent === ${JSON.stringify(card.title)}`, `${card.id} card drawn`);
      await session.eval('new Promise(resolve => setTimeout(resolve, 250))');
      await shot(`next-typed-${card.id}.png`);
      report.ok(`${card.id}: kind line, title and the parts of its card`, await session.eval(`document.querySelector('.nq-kind').textContent.startsWith(${JSON.stringify(card.card.kind.toUpperCase())}) && document.documentElement.scrollWidth <= document.documentElement.clientWidth`));
      if (natural.type) await session.eval(`(() => { const field = document.querySelector(${JSON.stringify(natural.type[0])}); field.value = ${JSON.stringify(natural.type[1])}; field.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
      if (natural.click) await session.click(natural.click);
      if (natural.send) await session.click('.next-question-send');
      await wait(`window.__fixtureAnswers.length === ${cards.indexOf(card) + 1}`, `${card.id} answered`);
      const sent = await session.eval('window.__fixtureAnswers.at(-1)');
      assert.equal(sent[0], `typed-notice-${card.id}`);
      assert.deepEqual(sent[2], natural.args, `${card.id} arguments`);
      report.ok(`${card.id}: exactly one answer leaves with its arguments`, true, sent[2]);
      await wait("!!document.querySelector('.next-question-sent-label')", `${card.id} receipt`);
      if (card.id === 'spend') await shot('next-typed-spend-sent.png');
      if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
      await wait("document.querySelector('.nq-card-title')?.textContent === 'Questions'", 'back to the list');
    }

    // The spend card in each theme, and the list and the spend card at phone width without sideways overflow.
    await session.eval(`(() => {
      window.__fixtureAnswers.length = 0;
      const emit = frame => window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', args: [{ ...frame, notification: { ...frame.notification, notification_id: frame.notification.notification_id + '-again', question: { ...frame.notification.question, question_id: frame.notification.question.question_id + '-again' } } }], fixture: true }) }));
      for (const notice of ${JSON.stringify(notices)}) emit({ type: 'notification', notification: notice });
      return true;
    })()`);
    await wait("document.querySelectorAll('.nq-row').length === 12", 'the questions are asked again for the theme shots');
    for (const theme of ['light', 'cosmic', 'dark']) {
      await session.eval(`document.documentElement.dataset.theme = ${JSON.stringify(theme)}; true`);
      await shot(`next-typed-list-${theme}.png`);
    }
    await session.send('Emulation.setDeviceMetricsOverride', { width: 440, height: 956, deviceScaleFactor: 1, mobile: false });
    await wait('window.innerWidth === 440', 'phone width');
    report.ok('the list fits at 440 wide', await session.eval('document.documentElement.scrollWidth <= document.documentElement.clientWidth'));
    await shot('next-typed-list-440.png');
    report.ok('the Questions card takes the stage under 600 px', await session.eval("!!document.querySelector('.questions-face:not([hidden])') && document.querySelector('.pane').hidden"));
  } finally { await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: capture.identifier }); }
}

module.exports = { typedQuestions };
