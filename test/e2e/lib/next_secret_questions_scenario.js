'use strict';

// The web gate scenario for the secret entry card (spec_pentacle__secure_input_question_card_2026_12, items 13 to
// 19): the fixture cards delivered as notification frames, a value typed hidden, shown and hidden again, saved
// with Enter through secret.put, and the two-field and retry cards; Later without "Something else"; and a card
// this build cannot read drawn with no text field. Each step is screenshotted beside its still. The value is a
// random stand-in made at run time, never a secret; the page, storage and console are searched for it.

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const FIXTURE = path.join(__dirname, '..', '..', '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'secret_card_v1.json');

function notification(card, suffix, change = () => {}) {
  const copy = JSON.parse(JSON.stringify(card));
  change(copy);
  return {
    notification_id: `secret-notice-${suffix}`, producer: 'agent_question.v1', state: 'open', severity: 'info', title: copy.title, body: copy.body,
    created_at: new Date(Date.now() - 3 * 60000).toISOString(), actions: [{ kind: 'yes_no' }],
    // As the daemon sends a secret question: single choice, the one decline, and no allow_custom.
    question: {
      question_id: `secret-${suffix}`, producer_stream_id: 'local:web-gate-1', response_mode: copy.response_mode, options: copy.options,
      state: 'open', answer: null, snoozed_until: null, spec_id: null, card: copy.card,
    },
  };
}

async function secretQuestions(ctx) {
  const { session, report } = ctx;
  const cards = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards;
  const one = cards.find(card => card.id === 'secret');
  const login = cards.find(card => card.id === 'secret-login');
  const notices = {
    one: notification(one, 'one'),
    login: notification(login, 'login'),
    retry: notification(one, 'retry', card => { card.card.blocks = [{ type: 'flag', text: 'The token you saved was refused by Cloudflare. Enter a new one.' }]; }),
    later: notification(one, 'later'),
    broken: notification(one, 'broken', card => { card.card.secret.fields = []; }),
  };
  const value = `stand-in-${crypto.randomBytes(10).toString('hex')}`;
  const forms = [value, Buffer.from(value).toString('base64'), encodeURIComponent(value)];
  const wait = (expression, label) => session.waitFor(expression, { timeoutMs: ctx.timeoutMs, label });
  const shot = name => session.screenshot(path.join(report.dir, name));
  const row = suffix => `.nq-row[data-question-id="secret-${suffix}"]`;
  const emit = notice => session.eval(`(() => { window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', args: [{ type: 'notification', notification: ${JSON.stringify(notice)} }], fixture: true }) })); return true; })()`);
  const open = async suffix => {
    if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
    await wait(`!!document.querySelector(${JSON.stringify(row(suffix))})`, `the ${suffix} card is listed`);
    await session.click(row(suffix));
    await wait(`document.querySelector('.nq-page')?.dataset.questionId === 'secret-${suffix}'`, `the ${suffix} card opens`);
  };
  // Nothing kept: the value is not in browser storage or the console, in any of its forms.
  const kept = async when => {
    await session.drainConsole();
    const storage = await session.eval('JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])');
    const lines = session.consoleLines.map(entry => JSON.stringify(entry)).join('\n');
    report.ok(`${when}: the value is in no browser storage and no console line`, !forms.some(form => storage.includes(form) || lines.includes(form)));
  };
  const capture = await session.send('Page.addScriptToEvaluateOnNewDocument', { source: `(() => { const Native=window.WebSocket; window.WebSocket=class extends Native { constructor(...args) { super(...args); window.__fixtureSocket=this; } }; })()` });
  const { visit } = require('./next_scenarios');
  try {
    await visit(ctx, 1440);
    await session.eval(`(() => {
      window.__fixtureAnswers = [];
      window.__fixturePuts = [];
      window.cc.notificationResolve = async (...args) => { window.__fixtureAnswers.push(args); return { ok: true }; };
      window.cc.secretPut = async args => { window.__fixturePuts.push(args); return { ok: true, question_id: args.question_id, name: 'x' }; };
      window.cc.promptSnooze = async () => ({ ok: true });
      window.cc.promptList = async () => ({ ok: true, questions: [] });
      return true;
    })()`);
    await emit(notices.one);
    await wait("document.querySelector('.rail-button[aria-label^=\"Questions\"]')?.dataset.count === '1'", 'the rail counts the secret question');
    await session.click('.rail-button[aria-label^="Questions"]');
    await wait("document.querySelector('.nq-page')?.dataset.questionId === 'secret-one'", 'the one secret question opens');
    await session.click('.nq-back');
    await wait(`!!document.querySelector(${JSON.stringify(row('one'))})`, 'the secret question is listed');
    report.ok('web-secret-prototype: the list row reads INPUT · SECRET', await session.eval(`document.querySelector(${JSON.stringify(row('one'))} + ' .nq-row-kind')?.textContent === 'INPUT · SECRET'`));
    await session.click(row('one'));

    // ---- the card face, empty (web-secret-prototype)
    await wait("!!document.querySelector('.nq-secret-field input')", 'the secret field');
    const face = await session.eval(`(() => ({
      kind: document.querySelector('.nq-kind').textContent,
      type: document.querySelector('.nq-secret-field input').type,
      autocomplete: document.querySelector('.nq-secret-field input').getAttribute('autocomplete'),
      spellcheck: document.querySelector('.nq-secret-field input').getAttribute('spellcheck'),
      facts: [...document.querySelectorAll('.nq-secret-facts div')].map(row => row.textContent),
      chips: [...document.querySelectorAll('.nq-secret-chips .nq-chip')].map(chip => chip.textContent),
      declines: [...document.querySelectorAll('.nq-form button')].filter(button => button.textContent.includes('I don’t have it')).length,
      footer: [...document.querySelectorAll('.nq-footer-main button')].map(button => button.textContent),
      saveDisabled: document.querySelector('.nq-secret-save').disabled,
      own: !!document.querySelector('.nq-form textarea'), mic: !!document.querySelector('.nq-form .nq-mic'), paste: !!document.querySelector('.nq-paste'),
      fits: document.documentElement.scrollWidth <= document.documentElement.clientWidth }))()`);
    report.ok('web-secret-prototype: kind line, a hidden field, the two facts, the decline, Skip and a disabled Save, no text box, mic or Paste',
      face.kind === 'INPUT · SECRET' && face.type === 'password' && face.autocomplete === 'off' && face.spellcheck === 'false'
      && JSON.stringify(face.facts) === JSON.stringify(['Saved ascloudflare/api-token', 'Used byDNS updates for example.org'])
      && JSON.stringify(face.chips) === '["I don’t have it"]' && face.declines === 1 && JSON.stringify(face.footer) === '["Skip","Save"]'
      && face.saveDisabled && !face.own && !face.mic && !face.paste && face.fits, face);
    await session.eval('new Promise(resolve => setTimeout(resolve, 250))');
    await shot('next-secret-prototype.png');

    // ---- typed and hidden (web-secret-hidden)
    await session.type('.nq-secret-field input', value);
    report.ok('web-secret-hidden: dots as typed and Save ready', await session.eval("document.querySelector('.nq-secret-field input').type === 'password' && !document.querySelector('.nq-secret-save').disabled"));
    await shot('next-secret-hidden.png');

    // ---- shown (web-secret-shown): the value wraps, the eye reads Hide
    await session.click('.nq-secret-eye');
    await wait("document.querySelector('.nq-secret-field textarea')?.value.length > 0", 'the value shown');
    report.ok('web-secret-shown: the value is shown in full and the eye reads Hide', await session.eval(`document.querySelector('.nq-secret-field textarea').value === ${JSON.stringify(value)} && document.querySelector('.nq-secret-eye').getAttribute('aria-label') === 'Hide'`));
    await shot('next-secret-shown.png');
    await session.click('.nq-secret-eye');
    await wait("document.querySelector('.nq-secret-field input')?.type === 'password'", 'hidden again');
    report.ok('hiding again keeps the value', await session.eval(`document.querySelector('.nq-secret-field input').value === ${JSON.stringify(value)}`));
    await kept('before saving');

    // ---- Enter saves (web-secret-saved)
    await session.eval(`(() => { const el = document.querySelector('.nq-secret-field input'); el.focus(); el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); return true; })()`);
    await wait('window.__fixturePuts.length === 1', 'Enter saves');
    const put = await session.eval('window.__fixturePuts[0]');
    report.ok('Save sends the value with secret.put and nothing through an answer', put.question_id === 'secret-one' && put.values.token === value
      && await session.eval('window.__fixtureAnswers.length === 0'), { question_id: put.question_id, fields: Object.keys(put.values) });
    await wait("document.querySelector('.next-question-sent-label')?.textContent === 'Saved'", 'the receipt');
    report.ok('web-secret-saved: Saved, and Saved as the name', await session.eval("document.querySelector('.next-question-sent-answer')?.textContent === 'Saved as cloudflare/api-token'"));
    await shot('next-secret-saved.png');
    report.ok('the page holds no form of the value after saving', await session.eval(`!${JSON.stringify(forms)}.some(form => document.documentElement.outerHTML.includes(form))`));
    await kept('after saving');

    // ---- two fields (web-secret-login)
    await emit(notices.login);
    await open('login');
    report.ok('web-secret-login: two labelled fields, the user name plain and the password hidden', await session.eval(`(() => {
      const labels = [...document.querySelectorAll('.nq-secret-label')].map(label => label.textContent);
      const inputs = [...document.querySelectorAll('.nq-secret-field input')].map(input => input.type);
      return JSON.stringify(labels) === '["User name","Password"]' && JSON.stringify(inputs) === '["text","password"]';
    })()`));
    await shot('next-secret-login.png');

    // ---- the retry card (web-secret-retry)
    await emit(notices.retry);
    await open('retry');
    report.ok('web-secret-retry: the flag above the field', await session.eval("!!document.querySelector('.nq-form .nq-flag, .nq-form [class*=flag]') && !!document.querySelector('.nq-secret-field')"));
    await shot('next-secret-retry.png');

    // ---- Later keeps its presets and has no "Something else"
    await emit(notices.later);
    await open('later');
    await session.eval(`(() => { [...document.querySelectorAll('.nq-footer-later button')].find(button => button.textContent === 'Later').click(); return true; })()`);
    await wait("document.querySelectorAll('.next-question-later button').length > 0", 'the Later presets');
    report.ok('Later offers its presets and no "Something else"', await session.eval("![...document.querySelectorAll('.next-question-later button')].some(button => button.textContent === 'Something else') && !document.querySelector('.next-question-later textarea')"));

    // ---- a card this build cannot read: the body and the one decline, no text field
    await emit(notices.broken);
    await open('broken');
    report.ok('an unreadable secret card is drawn with the decline and no text field', await session.eval("!document.querySelector('.nq-page textarea') && !document.querySelector('.nq-page input[type=text], .nq-page input:not([type])') && !document.querySelector('.nq-secret-field') && [...document.querySelectorAll('.nq-page button')].some(button => button.textContent.includes('I don’t have it'))"));
    await shot('next-secret-unreadable.png');
  } finally { await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: capture.identifier }); }
}

module.exports = { secretQuestions };
