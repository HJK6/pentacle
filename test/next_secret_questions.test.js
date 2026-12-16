'use strict';

// The secret entry card on the web (spec_pentacle__secure_input_question_card_2026_12, items 13 to 19):
// the card face, the hidden field and its eye, Save through secret.put, nothing kept, Skip, Later and
// voice. Every value is a random canary made at run time; none is written to a fixture.

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { createQuestions } = require('../renderer/next/questions');
const { isVoiceEligible } = require('../renderer/voice_answers_binding');
const { durableQuestionOptionBModel } = require('../renderer/durable_question_model');
const { QUESTION_SKIP_TEXT } = require('../pentacle-chat-core/src/services/questionAnswerFormat.ts');

const FIXTURE = path.join(__dirname, '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'secret_card_v1.json');
const CARDS = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards;

const canary = () => `Cx${crypto.randomBytes(12).toString('hex')}`;
// The forms a value could leave in: as typed, base64, URL-encoded and JSON-escaped.
const forms = value => [value, Buffer.from(value).toString('base64'), encodeURIComponent(value), JSON.stringify(value).slice(1, -1)];

// The frame the daemon builds for one open secret question: single choice, the one decline, no allow_custom.
function notice(id = 'secret', extra = {}) {
  const card = JSON.parse(JSON.stringify(CARDS.find(candidate => candidate.id === id)));
  return {
    notification_id: `notice-${id}`, producer: 'agent_question.v1', state: 'open', severity: 'info',
    created_at: new Date(Date.now() - 5 * 60000).toISOString(), title: card.title, body: card.body, actions: [{ kind: 'yes_no' }],
    question: {
      question_id: `q-${id}`, producer_stream_id: 'fixture:v2-lead', response_mode: card.response_mode, options: card.options,
      state: 'open', answer: null, snoozed_until: null, card: card.card, ...(extra.question || {}),
    },
  };
}

const flush = async (n = 10) => { for (let i = 0; i < n; i += 1) await new Promise(resolve => setImmediate(resolve)); };
const until = async (check, ms = 2000) => { const end = Date.now() + ms; while (Date.now() < end) { if (check()) return; await new Promise(resolve => setTimeout(resolve, 5)); } assert.ok(check(), 'timed out waiting'); };

function memoryStorage() {
  const map = new Map();
  return { map, getItem: key => (map.has(key) ? map.get(key) : null), setItem: (key, value) => { map.set(key, String(value)); }, removeItem: key => { map.delete(key); } };
}

function setup(t, { id = 'secret', put = async () => ({ ok: true, question_id: `q-${id}`, name: 'x' }), cc = {}, notification = null } = {}) {
  const dom = new JSDOM('<!doctype html><html><body><div id="card"></div></body></html>', { url: 'https://example.test/', pretendToBeVisual: true });
  const { document, window } = dom.window;
  const resolves = [];
  const puts = [];
  const snoozes = [];
  const storage = memoryStorage();
  const snapshots = [];
  const control = createQuestions({
    document, notifications: [notification || notice(id)], receiptMs: 30, storage,
    cc: {
      notificationResolve: async (...args) => { resolves.push(args); return { ok: true }; },
      secretPut: async args => { puts.push(JSON.parse(JSON.stringify(args))); return put(args); },
      promptSnooze: async args => { snoozes.push(args); return { ok: true }; },
      ...cc,
    },
  });
  control.subscribe(snapshot => { try { snapshots.push(JSON.stringify(snapshot, (key, value) => (value instanceof Map ? [...value] : value))); } catch (_) { /* a cycle has no text in it */ } });
  control.mountCard(document.getElementById('card'), { onClose: () => {} });
  const $ = selector => document.querySelector(selector);
  const $$ = selector => [...document.querySelectorAll(selector)];
  const type = (element, value) => { element.value = value; element.dispatchEvent(new window.Event('input', { bubbles: true })); };
  const field = fieldId => $(`#card [data-secret-field="${fieldId}"]`);
  const save = () => $('#card .nq-secret-save');
  t.after(() => { control.dispose(); dom.window.close(); });
  $(`.nq-row[data-question-id="q-${id}"]`).click();
  return { control, document, window, resolves, puts, snoozes, storage, snapshots, $, $$, type, field, save };
}

const footerLabels = s => s.$$('#card .nq-footer-main button').map(button => button.textContent);

// ---------------------------------------------------------------- item 13: the card face
test('the card face: kind line with the lock, title, body, one field, the two facts, the decline, then Skip and Save', async t => {
  const s = setup(t);
  await flush();
  const card = CARDS[0];
  assert.equal(s.$('#card .nq-kind').textContent, 'INPUT · SECRET');
  assert.ok(s.$('#card .nq-kind svg rect'), 'the lock icon');
  assert.equal(s.$('#card .nq-title').textContent, card.title);
  assert.equal(s.$('#card .nq-body').textContent, card.body);
  assert.equal(s.$$('#card .nq-secret-field').length, 1);
  const facts = s.$$('#card .nq-secret-facts div').map(row => [row.querySelector('dt').textContent, row.querySelector('dd').textContent]);
  assert.deepEqual(facts, [['Saved as', 'cloudflare/api-token'], ['Used by', 'DNS updates for example.org']]);
  assert.ok(s.$('#card .nq-secret-facts code.nq-secret-name'), 'the name in the mono face');
  assert.deepEqual(s.$$('#card .nq-secret-chips .nq-chip').map(chip => chip.textContent), ['I don’t have it']);
  assert.equal(s.$('#card .next-question-options'), null, 'the decline is the chip alone, not also an option row');
  assert.equal(s.$$('#card button').filter(button => button.textContent.includes('I don’t have it')).length, 1);
  assert.deepEqual(footerLabels(s), ['Skip', 'Save']);
  assert.ok(s.save().querySelector('svg rect'), 'Save carries the lock');
  assert.equal(s.save().disabled, true, 'Save waits for a value');
  assert.equal(s.$('#card textarea.next-question-own'), null, 'no free text field');
  assert.equal(s.$('#card .nq-mic'), null, 'no mic');
  assert.equal(s.$('#card .nq-paste'), null, 'no Paste button');
  assert.doesNotMatch(s.$('#card').textContent, /Paste|see the value|can see/i);
  const order = ['.nq-title', '.nq-body', '.nq-secret-field', '.nq-secret-facts', '.nq-secret-chips', '.nq-footer'].map(selector => s.$(`#card ${selector}`));
  for (let i = 1; i < order.length; i += 1) {
    assert.ok(order[i - 1].compareDocumentPosition(order[i]) & s.window.Node.DOCUMENT_POSITION_FOLLOWING, `part ${i} follows part ${i - 1}`);
  }
});

// ---------------------------------------------------------------- item 14: the field
// A field id every plain object already answers to (`constructor`) is refused by the reader, and the
// card's own store for what is typed has no inherited names, so such a field could not start shown.
test('a field id of "constructor" is not read as a secret card', async t => {
  const odd = notice();
  odd.question.card.secret.fields[0].id = 'constructor';
  const s = setup(t, { notification: odd });
  await flush();
  assert.equal(s.$('#card .nq-secret-field'), null, 'not drawn as a secret card');
  assert.equal(s.$('#card textarea'), null, 'and has no text field');
  assert.equal(s.$('#card input'), null);
});

test('a field named like an inherited property starts hidden and empty', async t => {
  const cardModel = require('../renderer/next/question_card_model');
  const cardOf = cardModel.cardOf;
  // Past the reader, as a card the reader let through would be.
  cardModel.cardOf = notification => {
    const card = cardOf(notification);
    if (card?.secret) card.secret.fields = card.secret.fields.map(field => ({ ...field, id: 'constructor' }));
    return card;
  };
  t.after(() => { cardModel.cardOf = cardOf; });
  const s = setup(t);
  await flush();
  const input = s.field('constructor');
  assert.equal(input.tagName, 'INPUT');
  assert.equal(input.type, 'password', 'starts hidden');
  assert.equal(input.value, '', 'and empty');
  assert.equal(s.save().disabled, true, 'Save waits for a value');
  const value = canary();
  s.type(input, value);
  s.save().click();
  await flush();
  assert.deepEqual(Object.keys(s.puts[0].values), ['constructor']);
  assert.equal(s.puts[0].values.constructor, value);
});

test('a secret field is hidden as typed, is not completed or spell-checked, and the eye shows and hides it keeping the value and the cursor', async t => {
  const s = setup(t);
  const value = canary();
  let input = s.field('token');
  assert.equal(input.tagName, 'INPUT');
  assert.equal(input.type, 'password');
  assert.equal(input.getAttribute('autocomplete'), 'off');
  assert.equal(input.getAttribute('spellcheck'), 'false');
  assert.equal(input.placeholder, 'Paste the token');
  s.type(input, value);
  assert.equal(s.save().disabled, false, 'Save is ready once the field has a value');
  input.focus();
  input.setSelectionRange(5, 5);
  const eye = s.$('#card .nq-secret-eye');
  assert.equal(eye.getAttribute('aria-label'), 'Show');
  assert.equal(eye.getAttribute('aria-pressed'), 'false');
  eye.click();
  input = s.field('token');
  assert.equal(input.tagName, 'TEXTAREA', 'shown, the value wraps');
  assert.equal(input.value, value);
  assert.equal(input.getAttribute('autocomplete'), 'off');
  assert.equal(input.getAttribute('spellcheck'), 'false');
  assert.equal(s.document.activeElement, input);
  assert.equal(input.selectionStart, 5, 'the cursor stays');
  assert.equal(s.$('#card .nq-secret-field').classList.contains('is-tall'), true);
  assert.equal(s.$('#card .nq-secret-eye').getAttribute('aria-label'), 'Hide');
  assert.equal(s.$('#card .nq-secret-eye').getAttribute('aria-pressed'), 'true');
  s.$('#card .nq-secret-eye').click();
  input = s.field('token');
  assert.equal(input.type, 'password', 'hidden again');
  assert.equal(input.value, value);
  assert.equal(s.$('#card .nq-secret-field').classList.contains('is-tall'), false);
});

test('two fields each have their label above them, and an ordinary field has no lock or eye', async t => {
  const s = setup(t, { id: 'secret-login' });
  assert.deepEqual(s.$$('#card .nq-secret-label').map(label => label.textContent), ['User name', 'Password']);
  const [user, password] = s.$$('#card .nq-secret-field');
  assert.equal(user.querySelector('.nq-secret-lock'), null);
  assert.equal(user.querySelector('.nq-secret-eye'), null);
  assert.equal(user.querySelector('input').type, 'text');
  assert.ok(password.querySelector('.nq-secret-lock'));
  assert.equal(password.querySelector('input').type, 'password');
  s.type(s.field('user'), canary());
  assert.equal(s.save().disabled, true, 'every field needs a value');
  s.type(s.field('password'), canary());
  assert.equal(s.save().disabled, false);
});

// ---------------------------------------------------------------- item 15: saving and the receipt
test('Save sends the values with secret.put only, then the card reads Saved, Saved as the name, and no value', async t => {
  const s = setup(t, { id: 'secret-login' });
  const user = canary();
  const password = canary();
  s.type(s.field('user'), user);
  s.type(s.field('password'), password);
  s.save().click();
  await flush();
  assert.deepEqual(s.puts, [{ question_id: 'q-secret-login', values: { user, password } }]);
  assert.equal(s.resolves.length, 0, 'the values never go through notification.resolve');
  await until(() => s.$('#card .next-question-sent-label'));
  assert.equal(s.$('#card .next-question-sent-label').textContent, 'Saved');
  assert.equal(s.$('#card .next-question-sent-answer').textContent, 'Saved as portal/bids');
  const page = s.document.body.innerHTML;
  for (const value of [user, password]) for (const form of forms(value)) assert.equal(page.includes(form), false, 'no value on the page');
  assert.doesNotMatch(s.$('#card').textContent, new RegExp(`\\b${password.length}\\b`), 'nor its length');
});

test('Enter saves, and Save is disabled while the call is in flight', async t => {
  let release;
  const s = setup(t, { put: () => new Promise(resolve => { release = () => resolve({ ok: true }); }) });
  const input = s.field('token');
  s.type(input, canary());
  input.dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await flush();
  assert.equal(s.puts.length, 1);
  assert.equal(s.save().disabled, true);
  assert.equal(s.save().textContent, 'Saving…');
  s.save().click();
  input.dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await flush();
  assert.equal(s.puts.length, 1, 'one call at a time');
  release();
  await until(() => s.$('#card .next-question-sent-label'));
});

test('a refused save keeps the card and its values with fixed words, never the text of the reply', async t => {
  const value = canary();
  const s = setup(t, { put: async () => ({ ok: false, error: 'secret_write_failed', message: `boom ${value}` }) });
  s.type(s.field('token'), value);
  s.save().click();
  await until(() => !s.$('#card .nq-secret-error').hidden);
  assert.equal(s.$('#card .nq-secret-error').textContent, 'The secret store did not take it. Some fields may not be saved: check and enter the whole set again.');
  assert.equal(s.field('token').value, value, 'the value stays in the field');
  assert.equal(s.save().disabled, false, 'he can try again');
  assert.equal(s.$('#card .next-question-sent-label'), null);
  const unknown = setup(t, { put: async () => { throw new Error(`transport ${value}`); } });
  unknown.type(unknown.field('token'), value);
  unknown.save().click();
  await until(() => !unknown.$('#card .nq-secret-error').hidden);
  assert.equal(unknown.$('#card .nq-secret-error').textContent, 'No reply came back, so it may or may not be saved. If the card stays open, try again.');
  assert.equal(unknown.document.body.textContent.includes(`transport ${value}`), false);
  assert.equal(unknown.document.body.textContent.includes(`boom ${value}`), false);
});

// ---------------------------------------------------------------- item 16: nothing kept on the device
test('the values are in no snapshot, storage or console, before and after saving', async t => {
  const logged = [];
  const original = {};
  for (const name of ['log', 'info', 'warn', 'error', 'debug']) {
    original[name] = console[name];
    console[name] = (...args) => { logged.push(args.map(String).join(' ')); };
  }
  t.after(() => { for (const name of Object.keys(original)) console[name] = original[name]; });
  const s = setup(t, { id: 'secret-login' });
  const user = canary();
  const password = canary();
  s.type(s.field('user'), user);
  s.type(s.field('password'), password);
  s.$('#card .nq-secret-eye').click();
  const check = when => {
    const kept = [...s.snapshots, ...s.storage.map.values(), ...logged].join('\n');
    for (const value of [user, password]) for (const form of forms(value)) assert.equal(kept.includes(form), false, `${when}: a value was kept`);
  };
  check('before saving');
  s.save().click();
  await until(() => s.$('#card .next-question-sent-label'));
  check('after saving');
  assert.ok(s.snapshots.length > 0, 'the snapshots were read');
});

test('what was typed is cleared when the card is skipped, declined, sent to Later or left', async t => {
  for (const leave of ['skip', 'decline', 'later', 'back', 'close']) {
    const s = setup(t);
    const value = canary();
    s.type(s.field('token'), value);
    if (leave === 'skip') s.$('#card .next-question-skip').click();
    if (leave === 'decline') s.$('#card .nq-secret-chips .nq-chip').click();
    if (leave === 'later') {
      s.$$('#card .nq-footer-later button').find(button => button.textContent === 'Later').click();
      s.$$('#card .next-question-later button')[0].click();
    }
    if (leave === 'back') s.$('#card .nq-back').click();
    if (leave === 'close') s.control.leaveCard();
    await flush(20);
    await new Promise(resolve => setTimeout(resolve, 60));
    s.control.update({ notifications: [notice()] });
    await flush();
    const row = s.$('.nq-row[data-question-id="q-secret"]');
    if (row) {
      row.click();
      assert.equal(s.field('token').value, '', `${leave}: the field starts empty again`);
    }
    assert.equal(s.document.body.innerHTML.includes(value), false, `${leave}: the value is gone from the page`);
  }
});

// ---------------------------------------------------------------- item 17: declining and skipping
test('"I don’t have it" answers at once with the decline, and Skip sends the shared skip text with no value', async t => {
  const s = setup(t);
  s.$('#card .nq-secret-chips .nq-chip').click();
  await flush();
  assert.deepEqual(s.resolves[0][2], { selections: ['none'], submit: true });
  const k = setup(t);
  k.type(k.field('token'), canary());
  k.$('#card .next-question-skip').click();
  await flush();
  assert.deepEqual(k.resolves[0][2], { custom_text: QUESTION_SKIP_TEXT, submit: true });
  assert.equal(k.puts.length, 0);
});

test('Later keeps its presets but offers no "Something else" on a secret card', async t => {
  const s = setup(t);
  s.$$('#card .nq-footer-later button').find(button => button.textContent === 'Later').click();
  const labels = s.$$('#card .next-question-later button').map(button => button.textContent);
  assert.ok(labels.length > 0, 'the presets are there');
  assert.equal(labels.includes('Something else'), false);
  assert.equal(s.$('#card .next-question-later textarea'), null);
});

// ---------------------------------------------------------------- item 18: voice
test('a secret card takes no part in voice answers', () => {
  const page = { source: 'durable', key: 'k', notification: notice() };
  assert.equal(isVoiceEligible(page), false);
  const plain = notice();
  delete plain.question.card;
  assert.equal(isVoiceEligible({ source: 'durable', key: 'k', notification: plain }), true, 'only the secret card is left out');
});

// ---------------------------------------------------------------- items 5, 19: an older build
test('a build that cannot read the card draws the body and the one decline, and no text field', async t => {
  const model = durableQuestionOptionBModel(notice());
  assert.equal(model.free_text, false);
  assert.equal(model.customText, false);
  assert.deepEqual(model.options.map(option => [option.label, option.value]), [['I don’t have it', 'none']]);
  const broken = notice();
  broken.question.card.secret.fields = [];
  const s = setup(t, { id: 'secret' });
  s.control.update({ notifications: [broken] });
  await flush();
  const row = s.$('.nq-row[data-question-id="q-secret"]');
  if (row) row.click();
  await flush();
  assert.equal(s.$('#card .nq-secret-field'), null, 'an unreadable card is not drawn as a secret card');
  assert.equal(s.$('#card textarea'), null, 'and has no text field');
  assert.equal(s.$('#card input'), null);
});

test('a value is sent exactly as typed, spaces kept, and a blank field keeps Save disabled', async t => {
  const s = setup(t);
  s.type(s.field('token'), '   ');
  assert.equal(s.save().disabled, true, 'blank is not a value');
  const value = ` ${canary()} `;
  s.type(s.field('token'), value);
  s.save().click();
  await flush();
  assert.deepEqual(s.puts[0].values, { token: value });
});

// ---------------------------------------------------------------- the web host's bridge
test('the bridge passes only the question and the name back, and on a refusal only the rule or timed_out', async () => {
  const { registerNotificationIpcHandlers } = require('../main/notification_ipc_bridge');
  const value = canary();
  const handlers = new Map();
  const ipcMain = { handle: (channel, fn) => handlers.set(channel, fn) };
  let next = null;
  const sent = [];
  registerNotificationIpcHandlers(ipcMain, { secretPut: async payload => { sent.push(payload); return next(); } });
  const put = args => handlers.get('chat-stream:secret-put')(null, args);
  next = async () => ({ type: 'secret.put.ok', ok: true, question_id: 'q-secret', name: 'cloudflare/api-token', echo: value });
  assert.deepEqual(await put({ question_id: 'q-secret', values: { token: value }, extra: 'x' }), { ok: true, question_id: 'q-secret', name: 'cloudflare/api-token' });
  assert.deepEqual(sent[0], { question_id: 'q-secret', values: { token: value } }, 'only the two fields go on');
  next = async () => { throw { type: 'secret.put.error', error_code: 'secret_write_failed', error: 'secret_write_failed', message: `boom ${value}` }; };
  assert.deepEqual(await put({ question_id: 'q-secret', values: {} }), { ok: false, error: 'secret_write_failed' });
  next = async () => { throw { type: 'secret.put.error', error: 'timed_out', message: 'secret.put timed out after 90000ms' }; };
  assert.deepEqual(await put({}), { ok: false, error: 'timed_out' });
  for (const thrown of [new Error(`socket ${value}`), { error_code: `x_${value}` }, { error: value }]) {
    next = async () => { throw thrown; };
    const reply = await put({});
    assert.deepEqual(reply, { ok: false, error: 'failed' });
  }
});

test('a timed-out save says the outcome is unknown', async t => {
  const s = setup(t, { put: async () => ({ ok: false, error: 'timed_out' }) });
  s.type(s.field('token'), canary());
  s.save().click();
  await until(() => !s.$('#card .nq-secret-error').hidden);
  assert.match(s.$('#card .nq-secret-error').textContent, /may or may not be saved/);
});

test('while a save is in flight, Skip, the decline and Later are inactive and ignore input, and the card then reads Saved', async t => {
  let release;
  const s = setup(t, { put: () => new Promise(resolve => { release = () => resolve({ ok: true }); }) });
  s.$$('#card .nq-footer-later button').find(button => button.textContent === 'Later').click();
  s.type(s.field('token'), canary());
  s.save().click();
  await flush();
  assert.equal(s.puts.length, 1);
  const press = control => {
    control.click();
    control.dispatchEvent(new s.window.MouseEvent('click', { bubbles: true }));
  };
  const skip = s.$('#card .next-question-skip');
  const decline = s.$('#card .nq-secret-chips .nq-chip');
  const later = s.$$('#card .nq-footer-later button').find(button => button.textContent === 'Later');
  const preset = s.$$('#card .next-question-later button')[0];
  for (const [name, control] of [['Skip', skip], ['decline', decline], ['Later', later], ['a Later preset', preset]]) {
    assert.ok(control, `${name} is drawn`);
    assert.equal(control.disabled, true, `${name} is disabled while saving`);
    press(control);
  }
  await flush(20);
  assert.equal(s.resolves.length, 0, 'no skip or decline was sent');
  assert.equal(s.snoozes.length, 0, 'nothing went to Later');
  release();
  await until(() => s.$('#card .next-question-sent-label'));
  assert.equal(s.$('#card .next-question-sent-label').textContent, 'Saved');
  assert.equal(s.resolves.length, 0);
});

test('a save in flight stays in flight across leaving and reopening the card: Skip, the decline and Later stay inactive', async t => {
  let release;
  const s = setup(t, { put: () => new Promise(resolve => { release = () => resolve({ ok: true }); }) });
  const value = canary();
  s.type(s.field('token'), value);
  s.save().click();
  await flush();
  s.$('#card .nq-back').click();
  await flush();
  s.$('.nq-row[data-question-id="q-secret"]').click();
  await flush();
  assert.equal(s.field('token').value, '', 'what was typed is not kept');
  assert.equal(s.document.body.innerHTML.includes(value), false);
  const skip = s.$('#card .next-question-skip');
  const decline = s.$('#card .nq-secret-chips .nq-chip');
  const later = s.$$('#card .nq-footer-later button').find(button => button.textContent === 'Later');
  for (const [name, control] of [['Skip', skip], ['decline', decline], ['Later', later]]) {
    assert.equal(control.disabled, true, `${name} is disabled while the save is still in flight`);
    control.dispatchEvent(new s.window.MouseEvent('click', { bubbles: true }));
  }
  assert.equal(s.save().textContent, 'Saving…');
  await flush(20);
  assert.equal(s.resolves.length, 0);
  assert.equal(s.snoozes.length, 0);
  release();
  await until(() => s.$('#card .next-question-sent-label'));
  assert.equal(s.$('#card .next-question-sent-label').textContent, 'Saved');
});

// The edge set every reader refuses at either end of a secret card's text (phone, web reader and daemon
// checker alike): the union of JavaScript's \s and Python's isspace(), as explicit code points.
const EDGE_SET = [0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680,
  0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A,
  0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF];

test('the shared edge cards and every edge character at either end of a secret text are refused by the reader', () => {
  const { parseQuestionCard } = require('../pentacle-chat-core/src/services/questionCard.ts');
  const edges = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'secret_card_edges_v1.json'), 'utf8')).cards;
  assert.deepEqual(edges.map(card => card.id), ['secret-label-bom', 'secret-label-nel']);
  for (const edge of edges) assert.equal(parseQuestionCard({ card: edge.card, response_mode: edge.response_mode, options: edge.options }), null, edge.id);
  const base = CARDS.find(candidate => candidate.id === 'secret');
  const read = change => {
    const card = JSON.parse(JSON.stringify(base.card));
    change(card.secret);
    return parseQuestionCard({ card, response_mode: base.response_mode, options: base.options });
  };
  assert.ok(read(() => {}), 'the fixture card itself is read');
  assert.ok(read(secret => { secret.fields[0].label = 'API token'; }), 'inside a text it is kept');
  for (const point of EDGE_SET) {
    for (const text of [String.fromCodePoint(point) + 'API token', 'API token' + String.fromCodePoint(point)]) {
      const hex = `U+${point.toString(16).toUpperCase().padStart(4, '0')}`;
      assert.equal(read(secret => { secret.used_by = text; }), null, `used_by ${hex}`);
      assert.equal(read(secret => { secret.fields[0].label = text; }), null, `label ${hex}`);
      assert.equal(read(secret => { secret.fields[0].placeholder = text; }), null, `placeholder ${hex}`);
    }
  }
});
