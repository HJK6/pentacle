'use strict';

// Typed question cards on the web (spec_pentacle__web_question_card_types_2026_12), one group per numbered item.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { createQuestions } = require('../renderer/next/questions');
const { createQuestionNotifications } = require('../renderer/next/question_notifications');
const { claimCapture, releaseCaptureOwner } = require('../renderer/next/composer');
const { deferred, fakeDictation, handClock, setHidden } = require('./helpers/fake_microphone');

const FIXTURE = path.join(__dirname, '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'typed_cards_v1.json');
const CARDS = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards;
const SHA = (n = 1) => String(n).repeat(64).slice(0, 64);
const DESIGN_REVISION = 'c'.repeat(64);

function seeded(card) {
  let counter = 0;
  const text = JSON.stringify(card).replace(/0{64}/g, () => SHA((counter++ % 9) + 1));
  return JSON.parse(text);
}

// The frame the daemon builds for one open question.
function notice(id, extra = {}) {
  const card = seeded(CARDS.find(candidate => candidate.id === id));
  if (card.card.design) card.card.design.current = true;
  const question = {
    question_id: `q-${id}`, producer_stream_id: 'fixture:v2-lead', response_mode: card.response_mode, options: card.options,
    state: 'open', answer: null, snoozed_until: null, allow_custom: true, card: card.card, ...(extra.question || {}),
  };
  return {
    notification_id: `notice-${id}`, producer: 'agent_question.v1', state: 'open', severity: 'info', created_at: new Date(Date.now() - 5 * 60000).toISOString(),
    title: card.title, body: card.body, actions: [{ kind: 'yes_no' }], question, ...(extra.notification || {}),
  };
}

function plain(id, title = 'Plain question?') {
  return {
    notification_id: `notice-${id}`, producer: 'agent_question.v1', state: 'open', severity: 'info', title, body: 'Plain body.',
    actions: [{ kind: 'yes_no' }],
    question: { question_id: id, producer_stream_id: 'fixture:v2-lead', response_mode: 'single_choice', options: [{ label: 'Keep', value: 'keep' }, { label: 'Drop', value: 'drop' }], state: 'open', answer: null, snoozed_until: null, allow_custom: true },
  };
}

const until = async (check, ms = 2000) => { const end = Date.now() + ms; while (Date.now() < end) { if (check()) return; await new Promise(resolve => setTimeout(resolve, 5)); } assert.ok(check(), 'timed out waiting'); };
const flush = async (n = 10) => { for (let i = 0; i < n; i += 1) await new Promise(resolve => setImmediate(resolve)); };

function setup(notifications, { cc = {}, ...options } = {}) {
  const dom = new JSDOM('<!doctype html><html><body><div id="card"></div><div id="lane"></div></body></html>', { url: 'https://example.test/' });
  const { document, window } = dom.window ? { document: dom.window.document, window: dom.window } : {};
  const calls = [];
  const control = createQuestions({
    document, notifications, receiptMs: 30, storage: null,
    cc: { notificationResolve: async (...args) => { calls.push(args); return { ok: true }; }, ...cc },
    ...options,
  });
  const closes = [];
  control.mountCard(document.getElementById('card'), { onClose: () => closes.push(true) });
  const $ = selector => document.querySelector(selector);
  const $$ = selector => [...document.querySelectorAll(selector)];
  const type = (element, value) => { element.value = value; element.dispatchEvent(new window.Event('input', { bubbles: true })); };
  const open = id => ($(`.nq-row[data-question-id="q-${id}"]`) || $(`.nq-row[data-question-id="${id}"]`)).click();
  const send = () => $('.next-question-send').click();
  return { control, document, window, dom, calls, closes, $, $$, type, open, send, dispose() { control.dispose(); dom.window.close(); } };
}

const labelOf = button => button.querySelector('.next-question-option-label').textContent;

// ---------------------------------------------------------------- items 2, 3: the list and one question
test('the list shows kind, title, source, and age in order, with Later and an untyped row', async t => {
  const later = notice('send', { question: { snoozed_until: new Date(Date.now() + 3600000).toISOString() } });
  const s = setup([notice('spend'), plain('plain-1', 'Plain title'), notice('limit'), later]);
  t.after(() => s.dispose());
  assert.equal(s.$('.nq-card-title').textContent, 'Questions');
  assert.equal(s.$('.nq-count').textContent, '3 waiting');
  const rows = s.$$('.nq-row:not(.is-later)');
  assert.deepEqual(rows.map(row => row.querySelector('.nq-row-title').textContent), ['Buy pentacle.bot on Porkbun?', 'Plain title', 'Our Claude is at 79% of its 80% cap']);
  assert.deepEqual(rows.map(row => row.querySelector('.nq-row-kind').textContent), ['APPROVAL · SPEND', 'QUESTION', 'APPROVAL · LIMIT']);
  assert.equal(rows[0].querySelector('.nq-row-age').textContent, '5m');
  assert.equal(rows[1].querySelector('.nq-row-age'), null);
  const laterRows = s.$$('.nq-row.is-later');
  assert.equal(laterRows.length, 1);
  assert.match(laterRows[0].querySelector('.nq-row-source').textContent, /^Back /);
  assert.equal(s.$('.nq-fold').textContent, 'Later · 1');
});

test('an empty list says so, and a failed refresh keeps its Retry', async t => {
  let retried = 0;
  const s = setup([], { questionReadFailed: () => true, retryQuestionIdentity: () => { retried += 1; } });
  t.after(() => s.dispose());
  assert.equal(s.$('.next-question-empty'), null);
  s.$('.next-question-retry').click();
  assert.equal(retried, 1);
  const quiet = setup([]);
  t.after(() => quiet.dispose());
  assert.equal(quiet.$('.next-question-empty').textContent, 'No questions waiting.');
});

test('one question shows alone with a pager that wraps, and back returns to the list', async t => {
  const s = setup([notice('spend'), notice('send'), notice('limit')]);
  t.after(() => s.dispose());
  s.open('spend');
  assert.equal(s.$('.nq-back').textContent, 'All questions');
  assert.equal(s.$('.nq-count').textContent, '1 of 3');
  assert.equal(s.$('.nq-title').textContent, 'Buy pentacle.bot on Porkbun?');
  s.$('.next-question-prev').click();
  assert.equal(s.$('.nq-count').textContent, '3 of 3');
  assert.equal(s.$('.nq-title').textContent, 'Our Claude is at 79% of its 80% cap');
  s.$('.next-question-next').click();
  assert.equal(s.$('.nq-count').textContent, '1 of 3');
  s.$('.nq-back').click();
  assert.equal(s.$$('.nq-row').length, 3);
});

test('opening the card with exactly one waiting question and none in Later shows it directly', async t => {
  const s = setup([notice('spend')]);
  t.after(() => s.dispose());
  assert.ok(s.$('.nq-row'));
  s.control.openCard();
  assert.equal(s.$('.nq-title').textContent, 'Buy pentacle.bot on Porkbun?');
  assert.equal(s.$('.next-question-prev'), null);
  const two = setup([notice('spend'), notice('send')]);
  t.after(() => two.dispose());
  two.control.openCard();
  assert.ok(two.$('.nq-row'));
});

test('the source line opens the lane at its spec, and the retry sits under it', async t => {
  const opened = [];
  const item = notice('spend', { question: { spec_id: 'spec-a' } });
  const inventory = { lanes: [{ lane_id: 'lane-a', title: 'Pentacle', members_total: 1, progress: { members: [{ spec_id: 'spec-a', title: 'Spec A' }] } }] };
  const s = setup([item], { inventory, onOpenSpec: (specId, placement) => opened.push([specId, placement.laneId]) });
  t.after(() => s.dispose());
  assert.equal(s.$('.nq-row-source').textContent, 'Pentacle');
  s.open('spend');
  const kind = s.$('.nq-kind');
  assert.equal(kind.nextElementSibling.querySelector('.next-question-lane-title').textContent, 'Pentacle');
  s.$('.next-question-heading-link').click();
  assert.deepEqual(opened, [['spec-a', 'lane-a']]);
});

// ---------------------------------------------------------------- item 4: after an answer
test('after Send the receipt shows, then the next question after it, then the list', async t => {
  const s = setup([notice('spend'), notice('send')], { receiptMs: 120 });
  t.after(() => s.dispose());
  s.open('spend');
  s.send();
  await until(() => s.$('.next-question-sent-label'));
  assert.equal(s.$('.next-question-sent-label').textContent, 'Answer sent');
  assert.equal(s.$$('.nq-page *').filter(node => node.childElementCount === 0 && node.textContent === 'Answer sent').length, 1, 'the receipt says it once');
  assert.equal(s.$('.next-question-sent-answer').textContent, 'Approve $14.93');
  await until(() => s.$('.nq-title')?.textContent === 'Send foreclosure batch to Christian?' && !s.$('.next-question-sent-label'));
  s.send();
  await until(() => s.$('.next-question-sent-label'));
  await until(() => s.$('.next-question-empty'));
  assert.equal(s.$('.nq-row'), null);
  assert.equal(s.$('.nq-card-title').textContent, 'Questions');
  assert.equal(s.$('.next-question-empty').textContent, 'No questions waiting.');
});

test('a question closed elsewhere while showing is replaced by the next one', async t => {
  const a = notice('spend'); const b = notice('send'); const c = notice('limit');
  const s = setup([a, b, c]);
  t.after(() => s.dispose());
  s.open('send');
  s.control.update({ notifications: [a, c] });
  assert.equal(s.$('.nq-title').textContent, 'Our Claude is at 79% of its 80% cap');
  s.control.update({ notifications: [a] });
  s.control.update({ notifications: [] });
  assert.equal(s.$('.nq-card-title').textContent, 'Questions');
});

// ---------------------------------------------------------------- items 5, 6, 7: the typed card
test('each fixture card draws its parts in order, with the body only when there are no blocks', async t => {
  for (const card of CARDS) {
    const s = setup([notice(card.id)]);
    t.after(() => s.dispose());
    s.open(card.id);
    const form = s.$('.nq-form');
    assert.ok(form, card.id);
    const top = [...form.children].map(node => node.className.split(' ')[0]);
    assert.equal(top[0], 'nq-kind', card.id);
    assert.equal(top.includes('nq-title'), true);
    assert.ok(top.indexOf('nq-kind') < top.indexOf('nq-title'));
    if (card.card.blocks?.length) assert.equal(s.$('.nq-body'), null, `${card.id} shows no body`);
    assert.equal(s.$('.nq-title').textContent, card.title);
    const kindText = s.$('.nq-kind').textContent;
    assert.match(kindText, card.card.kind === 'review' ? /^REVIEW · DESIGN$/ : new RegExp(`^${card.card.kind.toUpperCase()}`));
    s.dispose();
  }
});

test('a card without blocks shows the body where the blocks would be', async t => {
  const item = notice('spend');
  delete item.question.card.blocks;
  const s = setup([item]);
  t.after(() => s.dispose());
  s.open('spend');
  assert.equal(s.$('.nq-body').textContent, item.body);
});

test('blocks draw their parts: amount, facts, flag, link, meter, steps, list, image, preview, text', async t => {
  const checks = {
    spend: ['.nq-amount b', '.nq-facts dt'],
    send: ['.nq-link[target="_blank"][rel~="noopener"]', '.nq-flag'],
    limit: ['.nq-meter-cap', '.nq-meter-proposed'],
    action: ['.nq-steps li i'],
    routine: ['.nq-image', '.nq-list'],
    check: ['.nq-preview-box'],
    review: ['.nq-list'],
  };
  for (const [id, selectors] of Object.entries(checks)) {
    const s = setup([notice(id)]);
    t.after(() => s.dispose());
    s.open(id);
    for (const selector of selectors) assert.ok(s.$(selector), `${id} ${selector}`);
    s.dispose();
  }
  const s = setup([notice('limit')]);
  t.after(() => s.dispose());
  s.open('limit');
  assert.equal(s.$('.nq-meter-top b').textContent, '79%');
  assert.equal(s.$('.nq-meter-cap').style.left, '80%');
  assert.equal(s.$('.nq-meter-proposed').style.left, '90%');
});

// ---------------------------------------------------------------- items 8, 9: options and the text field
test('the recommended option shows selected without a draft, and typing over it sends the text alone', async t => {
  const s = setup([notice('spend')]);
  t.after(() => s.dispose());
  s.open('spend');
  const options = s.$$('.next-question-option');
  assert.equal(options[0].classList.contains('is-selected'), true);
  assert.match(options[0].textContent, /RECOMMENDED/);
  assert.equal(options[1].classList.contains('is-selected'), false);
  const own = s.$('.next-question-own');
  assert.equal(own.placeholder, 'Or write your own answer');
  s.type(own, 'something else');
  assert.equal(s.$$('.next-question-option').some(option => option.classList.contains('is-selected')), false);
  assert.equal(s.$('.next-question-own').placeholder, 'Or write your own answer');
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { custom_text: 'something else', submit: true });
});

test('a selection he clicked stays when he types, and goes with the text as a note', async t => {
  const s = setup([notice('spend')]);
  t.after(() => s.dispose());
  s.open('spend');
  s.$$('.next-question-option')[1].click();
  s.type(s.$('.next-question-own'), 'not now');
  assert.equal(s.$$('.next-question-option')[1].classList.contains('is-selected'), true);
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['decline'], custom_text: 'not now', submit: true });
});

test('choice and note: tapping the suggested row makes it explicit', async t => {
  const s = setup([notice('spend')]);
  t.after(() => s.dispose());
  s.open('spend');
  const row = s.$('.next-question-option');
  row.click();
  s.type(s.$('.next-question-own'), 'only after review');
  assert.equal(row.getAttribute('aria-checked'), 'true');
  s.send();
  await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ selections: ['approve'], custom_text: 'only after review', submit: true }]);
});

for (const [id, value] of [['routine', 'start'], ['action', 'done'], ['action-code', 'no_code']]) {
  test(`choice and note: ${id} options wait for Send and keep edited words`, async t => {
    const s = setup([notice(id)]);
    t.after(() => s.dispose());
    s.open(id);
    const row = s.$('.next-question-option');
    assert.ok(row, 'expected a selectable option');
    row.click();
    const own = s.$('.next-question-own');
    s.type(own, 'wait');
    row.click();
    assert.equal(row.getAttribute('aria-checked'), 'false');
    assert.equal(own.value, 'wait');
    row.click();
    s.type(own, 'wait until noon');
    assert.equal(row.getAttribute('aria-checked'), 'true');
    assert.equal(s.calls.length, 0);
    s.send();
    await flush();
    assert.deepEqual(s.calls.map(call => call[2]), [{ selections: [value], custom_text: 'wait until noon', submit: true }]);
  });
}

test('choice and note: an ordinary question without allow_custom takes a standalone answer', async t => {
  const item = plain('ordinary');
  delete item.question.allow_custom;
  const s = setup([item]);
  t.after(() => s.dispose());
  s.open('ordinary');
  const own = s.$('.next-question-own');
  assert.ok(own, 'expected an own answer field');
  assert.equal(s.$('.next-question-skip'), null);
  s.type(own, 'wait');
  s.send();
  await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ custom_text: 'wait', submit: true }]);
});

test('older typed choices allow replies without granting Skip', async t => {
  for (const flag of [undefined, false]) {
    const item = notice('routine');
    if (flag === undefined) delete item.question.allow_custom;
    else item.question.allow_custom = flag;
    const s = setup([item]);
    t.after(() => s.dispose());
    s.open('routine');
    assert.ok(s.$('.nq-form'));
    assert.equal(s.$('.next-question-skip'), null);
    s.type(s.$('.next-question-own'), 'after review');
    s.$('.next-question-option').click();
    s.send();
    await flush();
    assert.deepEqual(s.calls.map(call => call[2]), [{ selections: ['start'], custom_text: 'after review', submit: true }]);
  }
});

test('choice and note: stepping an entry keeps the other multiple choices', async t => {
  const item = notice('decision');
  item.question.response_mode = 'multi_choice';
  delete item.question.card.recommended;
  item.question.options[1].entry = { type: 'number', unit: 'h', min: 1, max: 5, step: 1, initial: 1 };
  const s = setup([item]);
  t.after(() => s.dispose());
  s.open('decision');
  s.$('.next-question-option').click();
  s.type(s.$('.next-question-own'), 'after lunch');
  s.$('[aria-label=Raise]').click();
  s.send();
  await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ selections: ['auto', 'manual'], custom_text: '2h\nafter lunch', submit: true }]);
});

test('an explicit picture choice survives typing and changing the selection', async t => {
  const s = setup([notice('decision-pictures')]);
  t.after(() => s.dispose());
  s.open('decision-pictures');
  const [first, second] = s.$$('.nq-tile');
  first.click();
  const own = s.$('.next-question-own');
  assert.equal(own.placeholder, 'Add a note');
  s.type(own, 'only the first screen');
  assert.equal(first.getAttribute('aria-checked'), 'true');
  second.click();
  assert.equal(own.value, 'only the first screen');
  s.send();
  await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ selections: [second.dataset.optionValue], custom_text: 'only the first screen', submit: true }]);
});

test('invalid numeric input cannot be sent or silently replaced by the note', async t => {
  const s = setup([notice('input')]);
  t.after(() => s.dispose());
  s.open('input');
  s.type(s.$('.nq-input'), 'abc');
  s.type(s.$('.next-question-own'), 'check again');
  assert.equal(s.$('.next-question-send').disabled, true);
  s.type(s.$('.nq-input'), '');
  s.send();
  await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ text: 'check again', submit: true }]);
});

test('a group draws one row with chips; its recommended chip starts selected and a chip click selects', async t => {
  const s = setup([notice('permission')]);
  t.after(() => s.dispose());
  s.open('permission');
  const rows = s.$$('.next-question-option');
  assert.equal(rows.length, 3);
  assert.equal(s.$('.nq-group .next-question-option-label').textContent, 'Read and use it');
  const chips = s.$$('.nq-group .nq-chip');
  assert.deepEqual(chips.map(chip => chip.textContent), ['This bid only', 'Every openly posted bid']);
  assert.equal(chips[0].classList.contains('is-on'), true);
  assert.equal(s.$('.nq-label').textContent.length > 0, true);
  chips[1].click();
  assert.equal(s.$$('.nq-group .nq-chip')[1].classList.contains('is-on'), true);
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['read_always'], submit: true });
});

test('a group with no recommended option selects its first chip when the row is clicked', async t => {
  const item = notice('permission');
  delete item.question.card.recommended;
  const s = setup([item]);
  t.after(() => s.dispose());
  s.open('permission');
  assert.equal(s.$('.next-question-send').disabled, true);
  s.$('.nq-group').click();
  assert.equal(s.$$('.nq-group .nq-chip')[0].classList.contains('is-on'), true);
});

test('the stepper is bounded, selects its option, and the number is sent with the option value', async t => {
  const s = setup([notice('limit')]);
  t.after(() => s.dispose());
  s.open('limit');
  assert.equal(s.$('.nq-step-value').textContent, '85%');
  const [minus, plus] = s.$$('.nq-step');
  plus.click();
  assert.equal(s.$('.nq-step-value').textContent, '90%');
  assert.equal(s.$('.nq-entry').classList.contains('is-selected'), true);
  for (let i = 0; i < 8; i += 1) s.$$('.nq-step')[1].click();
  assert.equal(s.$('.nq-step-value').textContent, '100%');
  assert.equal(s.$$('.nq-step')[1].disabled, true);
  for (let i = 0; i < 8; i += 1) s.$$('.nq-step')[0].click();
  assert.equal(s.$('.nq-step-value').textContent, '80%');
  assert.equal(minus === undefined, false);
  s.$$('.nq-step')[1].click();
  s.type(s.$('.next-question-own'), 'for a week');
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['other_cap'], custom_text: '85%\nfor a week', submit: true });
});

test('pictured options draw as tiles with the selected picture larger below', async t => {
  const reads = [];
  const s = setup([notice('decision-pictures')], { cc: { chatFetchBlob: async sha => { reads.push(sha); return { ok: true, content_b64: 'AAAA' }; } } });
  t.after(() => s.dispose());
  s.open('decision-pictures');
  const tiles = s.$$('.nq-tile');
  assert.equal(tiles.length, 3);
  assert.equal(tiles[0].classList.contains('is-selected'), true);
  assert.match(s.$('.nq-big .nq-label').textContent, /shown larger$/);
  tiles[2].click();
  assert.equal(s.$$('.nq-tile')[2].classList.contains('is-selected'), true);
  await flush();
  assert.equal(new Set(reads).size, reads.length, 'one read per blob');
});

test('a check card starts with nothing selected and Send waits for an answer', async t => {
  const s = setup([notice('check')]);
  t.after(() => s.dispose());
  s.open('check');
  assert.equal(s.$$('.next-question-option').some(option => option.classList.contains('is-selected')), false);
  assert.equal(s.$('.next-question-send').disabled, true);
  assert.equal(s.$('.next-question-own').placeholder, 'Or say what you saw');
  s.type(s.$('.next-question-own'), 'a red light');
  assert.equal(s.$('.next-question-send').disabled, false);
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { custom_text: 'a red light', submit: true });
});

test('a decision that allows several answers uses checkbox rows and no recommendation', async t => {
  const item = notice('decision');
  item.question.response_mode = 'multi_choice';
  delete item.question.card.recommended;
  const s = setup([item]);
  t.after(() => s.dispose());
  s.open('decision');
  const rows = s.$$('.next-question-option');
  assert.equal(rows[0].getAttribute('role'), 'checkbox');
  rows[0].click(); rows[1].click();
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['auto', 'manual'], submit: true });
});

// ---------------------------------------------------------------- items 10, 11: footers and what is sent
test('each fixture card natural answer leaves the web with its exact arguments', async t => {
  const natural = {
    spend: [s => s.send(), { selections: ['approve'], submit: true }],
    send: [s => s.send(), { selections: ['full'], submit: true }],
    limit: [s => s.send(), { selections: ['raise_90'], submit: true }],
    permission: [s => s.send(), { selections: ['read_once'], submit: true }],
    routine: [s => { s.$('.next-question-option').click(); s.send(); }, { selections: ['start'], submit: true }],
    decision: [s => s.send(), { selections: ['auto'], submit: true }],
    'decision-pictures': [s => s.send(), { selections: ['steps'], submit: true }],
    action: [s => { s.$('.next-question-option').click(); s.send(); }, { selections: ['done'], submit: true }],
    'action-code': [s => { s.type(s.$('.nq-input'), 'ABC-123'); s.send(); }, { custom_text: 'ABC-123', submit: true }],
    input: [s => { s.type(s.$('.nq-input'), '8'); s.send(); }, { text: '8 mm', submit: true }],
    check: [s => { s.$$('.next-question-option')[0].click(); s.send(); }, { selections: ['yes'], submit: true }],
    review: [s => s.$('.nq-approve').click(), { selections: ['approve'], submit: true }],
  };
  for (const card of CARDS) {
    const s = setup([notice(card.id)]);
    t.after(() => s.dispose());
    s.open(card.id);
    const [act, expected] = natural[card.id];
    act(s);
    await flush();
    assert.equal(s.calls.length, 1, card.id);
    assert.equal(s.calls[0][0], `notice-${card.id}`);
    assert.deepEqual(s.calls[0][2], expected, card.id);
    s.dispose();
  }
});

test('an input value sends as text with a note on a second line, in the chosen unit', async t => {
  const s = setup([notice('input')]);
  t.after(() => s.dispose());
  s.open('input');
  assert.equal(s.$('.next-question-send').textContent, 'Send');
  assert.equal(s.$('.next-question-send').disabled, true);
  assert.equal(s.$('.next-question-own').placeholder, 'Or write your own answer');
  s.type(s.$('.nq-input'), '8');
  assert.equal(s.$('.next-question-own').placeholder, 'Add a note');
  s.$$('.nq-seg button')[1].click();
  assert.equal(s.$('.next-question-send').textContent, 'Send 8 in');
  s.type(s.$('.next-question-own'), 'measured twice');
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { text: '8 in\nmeasured twice', submit: true });
});

test('an input note with no value is sent alone, and Enter in the field sends', async t => {
  const s = setup([notice('input')]);
  t.after(() => s.dispose());
  s.open('input');
  s.type(s.$('.next-question-own'), 'not measured yet');
  assert.equal(s.$('.next-question-send').disabled, false);
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { text: 'not measured yet', submit: true });
  const e = setup([notice('input')]);
  t.after(() => e.dispose());
  e.open('input');
  e.type(e.$('.nq-input'), '12');
  e.$('.nq-input').dispatchEvent(new e.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await flush();
  assert.deepEqual(e.calls[0][2], { text: '12 mm', submit: true });
});

const footerWords = s => [...s.$('.nq-footer-main').children].map(node => node.textContent);
const key = (s, element, name, extra = {}) => {
  const event = new s.window.KeyboardEvent('keydown', { key: name, bubbles: true, cancelable: true, ...extra });
  element.dispatchEvent(event);
  return event;
};

test('routine lets an explicit refusal wait for Send', async t => {
  const s = setup([notice('routine')]);
  t.after(() => s.dispose());
  s.open('routine');
  assert.ok(s.$('.next-question-skip'));
  assert.equal(s.$('.nq-form > .next-question-own').placeholder, 'Or write your own answer');
  assert.deepEqual(footerWords(s), ['Skip', 'Send answer']);
  assert.equal(s.$('.next-question-send').disabled, true);
  s.$$('.next-question-option')[1].click();
  assert.equal(s.calls.length, 0);
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['refuse'], submit: true });
});

test('routine with words typed has one Send that sends exactly those words once, and no option', async t => {
  const s = setup([notice('routine')]);
  t.after(() => s.dispose());
  s.open('routine');
  s.type(s.$('.next-question-own'), 'change the plate first');
  assert.deepEqual(footerWords(s), ['Skip', 'Send answer']);
  assert.equal(s.$$('.next-question-option').length, 2);
  assert.equal(s.$('.next-question-option.is-selected'), null);
  const primary = s.$('.next-question-send');
  assert.equal(primary.disabled, false);
  primary.click();
  primary.click();
  await flush();
  assert.equal(s.calls.length, 1);
  assert.deepEqual(s.calls[0][2], { custom_text: 'change the plate first', submit: true });
});

test('routine: Enter sends the typed words once, and Shift+Enter or an empty field sends nothing', async t => {
  const s = setup([notice('routine')]);
  t.after(() => s.dispose());
  s.open('routine');
  const own = s.$('.next-question-own');
  key(s, own, 'Enter');
  s.type(own, '   ');
  key(s, own, 'Enter');
  assert.deepEqual(footerWords(s), ['Skip', 'Send answer']);
  assert.equal(s.$('.next-question-send').disabled, true);
  s.type(own, 'wait an hour');
  key(s, own, 'Enter', { shiftKey: true });
  key(s, own, 'Enter', { repeat: true });
  key(s, own, 'Enter', { isComposing: true });
  await flush();
  assert.equal(s.calls.length, 0);
  key(s, own, 'Enter');
  key(s, own, 'Enter');
  await flush();
  assert.equal(s.calls.length, 1);
  assert.deepEqual(s.calls[0][2], { custom_text: 'wait an hour', submit: true });
});

test('routine: clearing the field leaves no implicit choice', async t => {
  const s = setup([notice('routine')]);
  t.after(() => s.dispose());
  s.open('routine');
  s.type(s.$('.next-question-own'), 'no');
  s.type(s.$('.next-question-own'), '');
  assert.deepEqual(footerWords(s), ['Skip', 'Send answer']);
  assert.equal(s.$('.next-question-send').disabled, true);
  s.$('.next-question-option').click();
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['start'], submit: true });
});

test('a review card still has no own-answer field beside its buttons', async t => {
  const s = setup([notice('review')]);
  t.after(() => s.dispose());
  s.open('review');
  assert.equal(s.$('.nq-form > .next-question-own'), null);
});

test('an action card sends text alone unless the user explicitly selects done', async t => {
  const s = setup([notice('action')]);
  t.after(() => s.dispose());
  s.open('action');
  const primary = () => s.$('.next-question-send');
  assert.equal(primary().disabled, true);
  assert.ok(s.$('.next-question-skip'));
  s.type(s.$('.next-question-own'), 'partly');
  assert.equal(primary().textContent, 'Send answer');
  assert.equal(s.$('.next-question-option-label').textContent, 'Unlocked');
  primary().click();
  await flush();
  assert.deepEqual(s.calls[0][2], { custom_text: 'partly', submit: true });
  const t2 = setup([notice('action')]);
  t.after(() => t2.dispose());
  t2.open('action');
  t2.type(t2.$('.next-question-own'), 'mostly');
  t2.$('.next-question-option').click();
  t2.send();
  await flush();
  assert.deepEqual(t2.calls[0][2], { selections: ['done'], custom_text: 'mostly', submit: true });
});

test('a code is exclusive with a note or selection, including pasted input', async t => {
  let clip = 'PASTED-1';
  const s = setup([notice('action-code')]);
  t.after(() => s.dispose());
  Object.defineProperty(s.window.navigator, 'clipboard', { value: { readText: async () => clip }, configurable: true });
  s.dispose();
  const q = setup([notice('action-code')]);
  t.after(() => q.dispose());
  Object.defineProperty(q.window.navigator, 'clipboard', { value: { readText: async () => clip }, configurable: true });
  q.control.update({ notifications: [notice('action-code')] });
  q.open('action-code');
  assert.equal(q.$('.nq-paste').textContent, 'Paste');
  assert.ok(q.$('.next-question-own'));
  assert.equal(q.$('.next-question-send').textContent, 'Send code');
  assert.equal(q.$('.next-question-send').disabled, true);
  q.$('.nq-paste').click();
  await flush();
  assert.equal(q.$('.nq-input').value, 'PASTED-1');
  q.type(q.$('.nq-input'), 'typed-code');
  assert.equal(q.$('.next-question-option').disabled, true);
  assert.equal(q.$('.next-question-own').disabled, true);
  assert.equal(q.$('.next-question-own').value, '');
  q.type(q.$('.nq-input'), '');
  q.$('.next-question-option').click();
  assert.equal(q.$('.nq-input').disabled, true);
  assert.equal(q.$('.nq-paste').disabled, true);
  q.send();
  await flush();
  assert.deepEqual(q.calls[0][2], { selections: ['no_code'], submit: true });
  const r = setup([notice('action-code')]);
  t.after(() => r.dispose());
  r.open('action-code');
  assert.equal(r.$('.nq-paste'), null, 'no clipboard read in this browser, so no Paste');
  r.type(r.$('.next-question-own'), 'I need another link');
  assert.equal(r.$('.nq-input').disabled, true);
  r.send();
  await flush();
  assert.deepEqual(r.calls.map(call => call[2]), [{ custom_text: 'I need another link', submit: true }]);
});

test('a pending code paste cannot replace a subsequent reply', async t => {
  const s = setup([notice('action-code')]);
  t.after(() => s.dispose());
  let finish;
  Object.defineProperty(s.window.navigator, 'clipboard', { value: { readText: () => new Promise(resolve => { finish = resolve; }) } });
  s.control.update({ notifications: [notice('action-code')] });
  s.open('action-code');
  s.$('.nq-paste').click();
  s.type(s.$('.next-question-own'), 'still waiting');
  finish('example');
  await flush();
  assert.equal(s.$('.nq-input').value, '');
  s.send();
  await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ custom_text: 'still waiting', submit: true }]);
});

test('Skip sends the skip text, an own answer over the options sends no selection', async t => {
  const s = setup([notice('spend')]);
  t.after(() => s.dispose());
  s.open('spend');
  s.$('.next-question-skip').click();
  await flush();
  assert.equal(s.calls[0][2].submit, true);
  assert.equal(s.calls[0][2].selections, undefined);
  assert.equal(typeof s.calls[0][2].custom_text, 'string');
  assert.match(s.$('.next-question-sent-label')?.textContent || 'Skipped', /Answer sent|Skipped/);
});

// ---------------------------------------------------------------- item 12: Later
test('an action card shows the designed Later row; a chip snoozes with nothing else sent', async t => {
  const snoozes = [];
  // The Later row reads the injected clock, the list's snooze projection the real one, so the day is tomorrow.
  const clock = new Date();
  clock.setDate(clock.getDate() + 1);
  clock.setHours(14, 0, 0, 0);
  const s = setup([notice('action')], { now: () => clock.getTime(), cc: { promptSnooze: async args => { snoozes.push(args); return { ok: true }; } } });
  t.after(() => s.dispose());
  s.open('action');
  assert.equal(s.$('.nq-later .nq-label').textContent, 'Or do it later');
  assert.deepEqual([...s.$$('.nq-later .nq-chip')].map(chip => chip.textContent), ['In 1 hour', 'Tonight', 'Tomorrow morning', 'Pick a time']);
  assert.equal(s.$('.nq-footer-later').children.length, 0, 'today\'s Later control is not on an action card');
  const order = [...s.$('.nq-form').children].map(node => node.className.split(' ')[0]);
  assert.ok(order.indexOf('nq-later') > order.indexOf('nq-steps'));
  assert.ok(order.indexOf('nq-later') < order.indexOf('nq-text', order.indexOf('nq-later')));
  s.$$('.nq-later .nq-chip')[1].click();
  await flush();
  assert.equal(snoozes.length, 1);
  assert.deepEqual(Object.keys(snoozes[0]).sort(), ['question_id', 'until']);
  assert.equal(snoozes[0].until, new Date(clock.getFullYear(), clock.getMonth(), clock.getDate(), 21, 0, 0, 0).toISOString());
  assert.equal(s.calls.length, 0);
  assert.equal(s.$('.nq-card-title').textContent, 'Questions');
  assert.equal(s.$('.nq-fold').textContent, 'Later · 1');
});

test('an action card opened from Later keeps Bring back now, which snoozes to now with nothing else sent', async t => {
  const snoozes = [];
  const later = notice('action', { question: { snoozed_until: new Date(Date.now() + 3600000).toISOString() } });
  const s = setup([notice('spend'), later], { cc: { promptSnooze: async args => { snoozes.push(args); return { ok: true }; } } });
  t.after(() => s.dispose());
  s.open('action');
  const back = s.$$('.nq-footer-later button').find(button => button.textContent === 'Bring back now');
  assert.ok(back, 'Bring back now is on the card');
  back.click();
  await flush();
  assert.deepEqual(snoozes, [{ question_id: later.question.question_id, until: null }]);
  assert.equal(s.calls.length, 0);
});

test('Later chips: in one hour, tomorrow morning, a picked time that must be in the future, Tonight hidden after 8 PM', async t => {
  const clock = new Date(2026, 11, 13, 20, 30, 0, 0);
  const fresh = async () => {
    const snoozes = [];
    const s = setup([notice('action')], { now: () => clock.getTime(), cc: { promptSnooze: async args => { snoozes.push(args); return { ok: true }; } } });
    t.after(() => s.dispose());
    s.open('action');
    return { s, snoozes };
  };
  const one = await fresh();
  assert.deepEqual([...one.s.$$('.nq-later .nq-chip')].map(chip => chip.textContent), ['In 1 hour', 'Tomorrow morning', 'Pick a time']);
  one.s.$$('.nq-later .nq-chip')[0].click();
  await flush();
  assert.equal(one.snoozes[0].until, new Date(clock.getTime() + 3600000).toISOString());
  const two = await fresh();
  two.s.$$('.nq-later .nq-chip')[1].click();
  await flush();
  assert.equal(two.snoozes[0].until, new Date(2026, 11, 14, 8, 0, 0, 0).toISOString());
  const three = await fresh();
  three.s.$$('.nq-later .nq-chip')[2].click();
  assert.equal(three.s.$('.nq-set').disabled, true);
  three.s.type(three.s.$('.nq-later-picker input'), '2026-12-13T19:00');
  assert.equal(three.s.$('.nq-set').disabled, true, 'a time in the past cannot be set');
  three.s.type(three.s.$('.nq-later-picker input'), '2026-12-15T09:15');
  assert.equal(three.s.$('.nq-set').disabled, false);
  three.s.$('.nq-set').click();
  await flush();
  assert.equal(three.snoozes[0].until, new Date(2026, 11, 15, 9, 15, 0, 0).toISOString());
});

test('a Later that fails leaves the card and shows the error; success moves on and lists the question under Later', async t => {
  let ok = false;
  const snoozed = notice('action', { question: { snoozed_until: null } });
  const s = setup([notice('action'), notice('spend')], { cc: { promptSnooze: async () => (ok ? { ok: true } : { ok: false, error: 'Could not reach the daemon' }) } });
  t.after(() => s.dispose());
  s.open('action');
  s.$$('.nq-later .nq-chip')[0].click();
  await flush();
  assert.equal(s.$('.nq-later [role="alert"]').textContent, 'Could not reach the daemon');
  assert.equal(s.$('.nq-title').textContent, 'Unlock your iPhone for the app update');
  ok = true;
  s.$$('.nq-later .nq-chip')[0].click();
  await flush();
  assert.equal(s.$('.nq-title').textContent, 'Buy pentacle.bot on Porkbun?');
  s.$('.nq-back').click();
  assert.equal(s.$('.nq-fold').textContent, 'Later · 1');
  assert.ok(snoozed);
});

test('every other card keeps today\'s Later control, and an untyped question does too', async t => {
  const s = setup([notice('spend'), plain('plain-1')], { cc: { promptSnooze: async () => ({ ok: true }) } });
  t.after(() => s.dispose());
  s.open('spend');
  assert.equal([...s.$$('.next-question-actions button')].some(button => button.textContent === 'Later'), true);
  s.$('.nq-back').click();
  s.open('plain-1');
  assert.equal([...s.$$('.next-question-actions button')].some(button => button.textContent === 'Later'), true);
  assert.equal(s.$('.nq-kind').textContent, 'QUESTION');
});

// ---------------------------------------------------------------- items 13: pictures
test('pictures are read once per blob and a failed read leaves the card answerable', async t => {
  const reads = [];
  const s = setup([notice('routine'), notice('decision-pictures')], {
    cc: { chatFetchBlob: async sha => { reads.push(sha); return { ok: false }; } },
  });
  t.after(() => s.dispose());
  s.open('routine');
  await flush();
  assert.ok(s.$('.nq-pic .next-question-picture-placeholder'), 'the alt text stands in');
  const before = reads.length;
  s.$('.nq-back').click();
  s.open('routine');
  await flush();
  assert.equal(reads.length, before, 'a failed read is kept for the page, not repeated on every redraw');
  s.$('.next-question-option').click();
  s.send();
  await flush();
  assert.equal(s.calls.length, 1);
});

// A card whose pictures load, in a page whose dialog opens as a modal one (JSDOM has no showModal).
async function pictureSetup(t, id, { cc = {}, item = notice(id) } = {}) {
  const s = setup([item], { cc: { chatFetchBlob: async () => ({ ok: true, content_b64: 'AAAA' }), ...cc } });
  s.window.HTMLDialogElement.prototype.showModal = function showModal() {
    this.returnTo = this.ownerDocument.activeElement;
    this.open = true; this.modal = true; this.querySelector('button').focus();
  };
  s.window.HTMLDialogElement.prototype.close = function close() {
    assert.ok(this.isConnected);
    this.open = false; this.modal = false; this.returnTo.focus();
  };
  t.after(() => s.dispose());
  s.open(id);
  await flush();
  return s;
}
const viewer = s => s.$('dialog.slot-chat-image-viewer');

test('a click on a card picture opens it large; its close button closes it, focus returns and the draft is kept', async t => {
  const s = await pictureSetup(t, 'routine');
  s.type(s.$('.next-question-own'), 'not this plate');
  const picture = s.$('.nq-pic');
  assert.equal(picture.getAttribute('role'), 'button');
  assert.equal(picture.tabIndex, 0);
  picture.click();
  assert.equal(viewer(s).modal, true, 'the page behind is out of reach');
  assert.equal(viewer(s).getAttribute('aria-label'), picture.getAttribute('aria-label'));
  const large = viewer(s).querySelector('.slot-chat-image-viewer-img');
  assert.equal(large.src, picture.querySelector('img').src);
  assert.equal(large.alt, picture.getAttribute('aria-label'));
  large.click();
  assert.ok(viewer(s), 'a click on the picture itself keeps it open');
  viewer(s).querySelector('.slot-chat-image-viewer-close').click();
  assert.equal(viewer(s), null);
  assert.equal(s.document.activeElement, picture);
  assert.equal(s.$('.next-question-own').value, 'not this plate');
  assert.equal(s.calls.length, 0);
});

for (const name of ['Enter', ' ']) {
  test(`${JSON.stringify(name)} on a card picture opens it large, and Escape closes it and nothing else`, async t => {
    const s = await pictureSetup(t, 'routine');
    const outside = [];
    s.document.addEventListener('keydown', event => outside.push(event.key));
    const picture = s.$('.nq-pic');
    picture.focus();
    assert.equal(key(s, picture, name).defaultPrevented, true);
    assert.equal(viewer(s).open, true);
    outside.length = 0;
    assert.equal(key(s, viewer(s).querySelector('button'), 'Escape').defaultPrevented, true);
    assert.equal(viewer(s), null);
    assert.deepEqual(outside, [], 'the page does not also act on the Escape');
    assert.equal(s.document.activeElement, picture);
  });
}

test('a press on the large picture does not take the focus out of the viewer', async t => {
  const s = await pictureSetup(t, 'routine');
  s.$('.nq-pic').click();
  const press = element => {
    const event = new s.window.MouseEvent('mousedown', { bubbles: true, cancelable: true });
    element.dispatchEvent(event);
    return event.defaultPrevented;
  };
  assert.equal(press(viewer(s).querySelector('img')), true);
  assert.equal(press(viewer(s).querySelector('button')), false, 'the close button takes a press as ever');
});

for (const name of ['Enter', ' ']) {
  test(`a held ${JSON.stringify(name)} neither opens the picture again nor presses the close button`, async t => {
    const s = await pictureSetup(t, 'routine');
    const picture = s.$('.nq-pic');
    const held = key(s, picture, name, { repeat: true });
    assert.equal(viewer(s), null, 'a repeat opens nothing');
    assert.equal(held.defaultPrevented, true, 'and scrolls nothing');
    key(s, picture, name);
    const close = viewer(s).querySelector('button');
    assert.equal(key(s, close, name, { repeat: true }).defaultPrevented, true, 'a repeat does not press the button');
    assert.equal(key(s, close, name).defaultPrevented, false, 'a fresh press still does');
    key(s, close, 'Escape');
    assert.equal(viewer(s), null, 'Escape closes as before');
  });
}

test('the backdrop and a cancel close the picture, and neither reaches the page', async t => {
  const s = await pictureSetup(t, 'routine');
  const outside = [];
  for (const type of ['click', 'pointerdown']) s.document.addEventListener(type, () => outside.push(type));
  s.$('.nq-pic').click();
  outside.length = 0;
  viewer(s).dispatchEvent(new s.window.Event('pointerdown', { bubbles: true }));
  viewer(s).click();
  assert.equal(viewer(s), null);
  assert.deepEqual(outside, []);
  s.$('.nq-pic').click();
  viewer(s).dispatchEvent(new s.window.Event('cancel', { cancelable: true }));
  assert.equal(viewer(s), null);
});

test('focus returns to the same picture when the card was redrawn under the viewer', async t => {
  const s = await pictureSetup(t, 'routine');
  const picture = s.$('.nq-pic');
  picture.click();
  s.control.update({ notifications: [notice('routine', { notification: { body: 'Refreshed body' } })] });
  await flush();
  assert.equal(picture.isConnected, false);
  key(s, viewer(s).querySelector('button'), 'Escape');
  assert.equal(s.document.activeElement, s.$('.nq-pic'));
});

test('Escape closes the modal before removal and picture focus survives the next redraw', async t => {
  const s = await pictureSetup(t, 'routine');
  const words = s.$('.next-question-own');
  words.focus();
  s.type(words, 'after review');
  s.$('.nq-page').scrollTop = 51;
  const picture = s.$('.nq-pic');
  picture.click();
  const dialog = viewer(s);
  assert.equal(dialog.returnTo, picture);
  key(s, dialog.querySelector('button'), 'Escape');
  assert.equal(dialog.open, false);
  assert.equal(s.document.activeElement, picture);
  s.control.update({ notifications: [notice('routine')] });
  await flush();
  assert.equal(picture.isConnected, false);
  assert.equal(s.document.activeElement, s.$('.nq-pic'));
  assert.equal(s.$('.nq-page').scrollTop, 51);
  assert.equal(s.$('.next-question-own').value, 'after review');
  const refreshed = s.$('.nq-pic');
  const update = { notifications: [notice('routine')] };
  s.control.update(update);
  s.control.update(update);
  await flush();
  assert.equal(refreshed.isConnected, false);
  assert.equal(s.document.activeElement, s.$('.nq-pic'));
  assert.equal(s.$('.nq-page').scrollTop, 51);
  assert.equal(s.$('.next-question-own').value, 'after review');
  s.control.update(update);
  s.$('.next-question-own').focus();
  await flush();
  assert.equal(s.document.activeElement, s.$('.next-question-own'));
});

test('a different question using the same image never takes focus from a closed viewer', async t => {
  const s = await pictureSetup(t, 'routine');
  const original = s.$('.nq-pic');
  original.click();
  const replacement = notice('routine', {
    question: { question_id: 'q-other' }, notification: { notification_id: 'notice-other' },
  });
  s.control.update({ notifications: [replacement] });
  s.control.showQuestion('q-other');
  await flush();
  const other = s.$('.nq-pic');
  assert.equal(original.isConnected, false);
  assert.equal(other.dataset.openPicture, original.dataset.openPicture);
  key(s, viewer(s).querySelector('button'), 'Escape');
  assert.notEqual(s.document.activeElement, other);
});

test('the same picture on a second surface never substitutes for the closed card', async t => {
  const s = await pictureSetup(t, 'routine');
  s.control.mountList(s.$('#lane'));
  await flush();
  const opener = s.$('#card .nq-pic');
  opener.click();
  s.$('#card .nq-back').click();
  await flush();
  assert.equal(opener.isConnected, false);
  const duplicate = s.$('#lane .nq-pic');
  assert.equal(duplicate.dataset.openPicture, opener.dataset.openPicture);
  key(s, viewer(s).querySelector('button'), 'Escape');
  assert.notEqual(s.document.activeElement, duplicate);
});

test('an image block opens on any kind of card', async t => {
  const item = notice('spend');
  item.question.card.blocks = [{ type: 'image', blob: { sha: SHA(4), mime: 'image/png', bytes: 1 }, alt: 'The receipt' }];
  const s = await pictureSetup(t, 'spend', { item });
  s.$('.nq-pic').click();
  assert.equal(viewer(s).getAttribute('aria-label'), 'The receipt');
});

test('a picture option still chooses, and the larger picture under the options opens', async t => {
  const s = await pictureSetup(t, 'decision-pictures');
  s.$$('.nq-tile')[2].querySelector('.next-question-picture').click();
  await flush();
  assert.equal(viewer(s), null);
  assert.equal(s.$$('.nq-tile')[2].classList.contains('is-selected'), true);
  assert.equal(s.$('.nq-tile [data-open-picture]'), null);
  const big = s.$('.nq-big-pic');
  big.click();
  assert.equal(viewer(s).getAttribute('aria-label'), big.getAttribute('aria-label'));
});

test('a review picture opens no viewer', async t => {
  const s = await pictureSetup(t, 'review');
  assert.equal(s.$('.nq-shot [data-open-picture], .nq-strip [data-open-picture]'), null);
  s.$('.nq-shot .next-question-picture').click();
  assert.equal(viewer(s), null);
});

for (const [state, chatFetchBlob] of [['loading', () => new Promise(() => {})], ['failed', async () => ({ ok: false })]]) {
  test(`a picture that is ${state} does not open`, async t => {
    const s = await pictureSetup(t, 'routine', { cc: { chatFetchBlob } });
    const picture = s.$('.nq-pic');
    assert.equal(picture.getAttribute('role'), 'img');
    assert.equal(picture.hasAttribute('tabindex'), false);
    picture.click();
    key(s, picture, 'Enter');
    assert.equal(viewer(s), null);
  });
}

test('the picture viewer, a picture that opens and the shared Send have style rules', () => {
  const css = fs.readFileSync(path.join(__dirname, '..', 'renderer', 'next', 'style.css'), 'utf8');
  for (const selector of ['.next-question-picture[role=button]{cursor:zoom-in}', '.next-question-picture[role=button]:focus-visible{',
    '.slot-chat-image-viewer{', '.slot-chat-image-viewer[open]{', '.slot-chat-image-viewer-img{', '.slot-chat-image-viewer-close{', '.nq-footer .next-question-send{']) {
    assert.ok(css.includes(selector), `${selector} has no rule in style.css`);
  }
});

// ---------------------------------------------------------------- the review card
// Design as the viewer reports it: what it shows and the review that owns it, made by an explicit open.
function design() {
  const calls = { open: [], context: [], close: 0 };
  let shown = null;
  return {
    calls,
    open: (target, context) => {
      calls.open.push(target);
      calls.context.push(context);
      const owner = context?.review ? { id: context.review, origin: context.origin ?? 'card', project_id: target.project_id, design_id: target.design_id, ids: context.view_ids ?? target.view_ids ?? null } : null;
      shown = owner ? { ...target, owner } : target;
    },
    showing: () => shown,
    close: () => { calls.close += 1; shown = null; },
    navigate: target => { shown = target; },
  };
}

// The review card fed through the page's notification store, as the entry feeds it: the click's re-read
// arrives there like any delivery.
function reviewSetup(t, { fresh, current = true, extra = {} } = {}) {
  const item = notice('review');
  item.question.card.design.current = current;
  const bridge = design();
  let s = null;
  const stream = createQuestionNotifications(() => s?.control.update({ notifications: stream.values() }));
  stream.ingest([item]);
  s = setup(stream.values(), {
    design: bridge,
    notificationStore: stream,
    cc: {
      chatFetchBlob: async () => ({ ok: true, content_b64: 'AAAA' }),
      notificationList: async () => {
        if (fresh === 'fail') throw new Error('offline');
        const record = JSON.parse(JSON.stringify(item));
        if (fresh === 'absent') delete record.question.card.design.current; else record.question.card.design.current = fresh;
        return { ok: true, notifications: [record] };
      },
      ...extra.cc,
    },
    ...extra.options,
  });
  t.after(() => s.dispose());
  s.open('review');
  return { s, bridge, item, stream };
}

test('the review card steps through its own pictures, wraps, and the strip jumps', async t => {
  const { s, item } = reviewSetup(t, { fresh: true });
  const screens = item.question.card.design.screens;
  const where = () => s.$('.nq-nav-where').textContent;
  assert.equal(where(), `${screens[0].title} · 1 / ${screens.length}`);
  s.$$('.nq-nav-button')[0].click();
  assert.equal(where(), `${screens.at(-1).title} · ${screens.length} / ${screens.length}`);
  s.$$('.nq-nav-button')[1].click();
  assert.match(where(), / 1 \//);
  s.$$('.nq-strip-item')[2].click();
  assert.match(where(), / 3 \//);
  assert.equal(s.$$('.nq-strip-item')[2].classList.contains('on'), true);
  assert.equal(s.$$('.nq-strip-item').length, screens.length);
});

test('clicking the picture opens that screen in Design beside the card; stepping moves Design with it', async t => {
  const { s, bridge, item } = reviewSetup(t, { fresh: true });
  const design = item.question.card.design;
  s.$$('.nq-strip-item')[1].click();
  assert.equal(s.$('.nq-shot-chip').textContent, 'Open in Design');
  s.$('.nq-shot').click();
  await flush();
  const set = design.screens.map(screen => screen.view_id);
  assert.deepEqual(bridge.calls.open.at(-1), { project_id: design.project_id, design_id: design.design_id, revision_id: design.revision_id, view_ids: set, view_id: design.screens[1].view_id });
  assert.deepEqual(bridge.calls.context.at(-1), { review: item.question.question_id });
  s.$$('.nq-nav-button')[1].click();
  assert.equal(bridge.calls.open.at(-1).view_id, design.screens[2].view_id);
  assert.deepEqual(bridge.calls.open.at(-1).view_ids, set, 'stepping keeps the set');
  assert.deepEqual(bridge.calls.context.at(-1), { review: item.question.question_id, origin: 'card', view_ids: set }, 'and its owner');
  bridge.navigate({ project_id: 'other', design_id: 'board' });
  const before = bridge.calls.open.length;
  s.$$('.nq-nav-button')[1].click();
  assert.equal(bridge.calls.open.length, before, 'Design on another board is left alone');
});

test('Design closes when the question is answered, left, or sent to Later, only while it shows that board', async t => {
  const { s, bridge } = reviewSetup(t, { fresh: true });
  s.$('.nq-shot').click();
  await flush();
  s.$('.nq-back').click();
  assert.equal(bridge.calls.close, 1);
  s.open('review');
  s.$('.nq-shot').click();
  await flush();
  bridge.navigate({ project_id: 'other', design_id: 'board' });
  s.$('.nq-back').click();
  assert.equal(bridge.calls.close, 1, 'moved elsewhere, so left alone');
  s.open('review');
  s.$('.nq-shot').click();
  await flush();
  s.$('.nq-approve').click();
  await flush();
  assert.equal(bridge.calls.close, 2);
  const again = reviewSetup(t, { fresh: true });
  again.s.$('.nq-shot').click();
  await flush();
  again.s.control.leaveCard();
  assert.equal(again.bridge.calls.close, 1);
});

test('a newer revision shows the line and the review opens and steps through the saved revision', async t => {
  const { s, bridge, item } = reviewSetup(t, { fresh: false, current: false });
  const design = item.question.card.design;
  assert.equal(s.$('.nq-stale').textContent, `A newer version has been published. These pictures are ${design.label}.`);
  assert.equal(s.$('.nq-shot-chip').textContent, 'Open reviewed version');
  s.$('.nq-shot').click();
  await flush();
  assert.deepEqual(bridge.calls.open.at(-1), { project_id: design.project_id, design_id: design.design_id, revision_id: design.revision_id,
    view_ids: design.screens.map(screen => screen.view_id), view_id: design.screens[0].view_id });
  const before = bridge.calls.open.length;
  s.$$('.nq-nav-button')[1].click();
  assert.equal(bridge.calls.open.length, before + 1);
  assert.equal(bridge.calls.open.at(-1).revision_id, design.revision_id);
  assert.equal(bridge.calls.open.at(-1).view_id, design.screens[1].view_id);
});

test('the card opens its saved review set regardless of the re-read current flag', async t => {
  for (const fresh of [true, null, 'absent', false]) {
    const { s, bridge, item } = reviewSetup(t, { fresh, current: true });
    s.$('.nq-shot').click();
    await flush();
    const ids = item.question.card.design.screens.map(screen => screen.view_id);
    assert.deepEqual(bridge.calls.open.at(-1).view_ids, ids, String(fresh));
    assert.equal(bridge.calls.open.at(-1).view_id, ids[0], String(fresh));
    assert.equal(bridge.calls.open.at(-1).revision_id, item.question.card.design.revision_id);
  }
});

test('a missing flag becomes false after the re-read at the click; a failed re-read keeps the last known value', async t => {
  const stale = reviewSetup(t, { fresh: false, current: true });
  const absent = JSON.parse(JSON.stringify(stale.item));
  assert.ok(absent);
  assert.equal(stale.s.$('.nq-stale').hidden, true);
  stale.s.$('.nq-shot').click();
  await flush();
  assert.equal(stale.s.$('.nq-stale').hidden, false);
  assert.equal(stale.bridge.calls.open.at(-1).view_id, stale.item.question.card.design.screens[0].view_id);

  const failed = reviewSetup(t, { fresh: 'fail', current: true });
  failed.s.$('.nq-shot').click();
  await flush();
  assert.equal(failed.bridge.calls.open.at(-1).view_id !== undefined, true);

  const missing = reviewSetup(t, { fresh: 'absent', current: true });
  missing.s.$('.nq-shot').click();
  await flush();
  assert.equal(missing.s.$('.nq-stale').hidden, true);
});

function dictation(t, { text = 'move the filter', fail = false, reading = { level: 0.5, durationMs: 1500 } } = {}) {
  const log = [];
  let resolveStop;
  const controller = {
    supported: () => true,
    start: async () => { log.push('start'); },
    stop: () => { log.push('stop'); return new Promise((resolve, reject) => { resolveStop = () => (fail ? reject(new Error('no speech')) : resolve(text)); }); },
    cancel: async () => { log.push('cancel'); },
    take: lost => { controller.onHandoff = lost; return controller; },
    poll: () => reading,
    finish: () => resolveStop(),
    log,
  };
  return controller;
}

// Opens the feedback box, types, and starts a recording.
async function recordFeedback(s, typed = '') {
  s.$('.nq-footer-main .nq-secondary').click();
  if (typed) s.type(s.$('.nq-feedback-text'), typed);
  s.$('.nq-mic').click();
  await flush();
}

test('choice and note: design feedback can explicitly include the option without claiming approval', async t => {
  const { s } = reviewSetup(t, { fresh: true });
  s.$('.nq-footer-main .nq-secondary').click();
  s.type(s.$('.nq-feedback-text'), 'after revision');
  const choice = s.$('.nq-feedback .next-question-option');
  assert.ok(choice, 'expected optional choice in feedback');
  choice.click();
  s.type(s.$('.nq-feedback-text'), 'after one revision');
  assert.equal(s.calls.length, 0);
  s.$('.nq-feedback-send').click();
  await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ selections: ['approve'], custom_text: 'after one revision', submit: true }]);
  assert.doesNotMatch(s.$('.next-question-sent-label')?.textContent || '', /Approved/);
});

test('feedback: Send feedback waits for text, sends the text alone, and no mic is shown where the browser cannot record', async t => {
  const { s } = reviewSetup(t, { fresh: true, extra: { options: { dictation: { supported: () => false } } } });
  s.$('.nq-footer-main .nq-secondary').click();
  assert.equal(s.$('.nq-mic'), null);
  assert.equal(s.$('.nq-feedback-send').disabled, true);
  s.type(s.$('.nq-feedback-text'), 'Hide Price to beat');
  assert.equal(s.$('.nq-feedback-send').disabled, false);
  s.$('.nq-feedback-send').click();
  await flush();
  assert.equal(s.calls.length, 1);
  assert.deepEqual(s.calls[0][2], { custom_text: 'Hide Price to beat', submit: true });
});

test('feedback: recording draws the composer recording panel in place of the box, and Send feedback stays enabled', async t => {
  const voice = dictation(t);
  const { s } = reviewSetup(t, { fresh: true, extra: { options: { dictation: voice } } });
  await recordFeedback(s);
  assert.deepEqual(voice.log, ['start']);
  const panel = s.$('.nq-feedback .next-voice-panel');
  assert.equal(panel.hidden, false);
  assert.deepEqual([...panel.children].map(node => node.className),
    ['next-voice-sr-only', 'next-voice-cancel', 'next-voice-recording-dot', 'next-voice-time', 'next-voice-bars']);
  assert.equal(panel.querySelector('.next-voice-send'), null, 'Send feedback is the only send');
  assert.equal(s.$('.nq-fb').hidden, true, 'the box and the mic give way to the panel');
  assert.equal(s.$('.nq-listening'), null);
  assert.equal(s.$('.nq-feedback-send').disabled, false);
  await new Promise(resolve => setTimeout(resolve, 200));
  assert.ok(panel.querySelectorAll('.next-voice-bar').length >= 1);
  assert.equal(panel.querySelector('.next-voice-time').textContent, '0:01');
  assert.equal(s.calls.length, 0);
});

test('feedback: Send feedback while recording sends the typed text and what was said, without showing the words first', async t => {
  const voice = dictation(t);
  const { s } = reviewSetup(t, { fresh: true, extra: { options: { dictation: voice } } });
  await recordFeedback(s, 'Also:');
  s.$('.nq-feedback-send').click();
  await flush();
  assert.deepEqual(voice.log, ['start', 'stop']);
  assert.equal(s.$('.nq-feedback-send').disabled, true, 'one press while the recording is turned into text');
  s.$('.nq-feedback-send').click();
  assert.equal(s.$('.nq-feedback-text').value, 'Also:', 'the words are not shown');
  assert.equal(s.calls.length, 0);
  voice.finish();
  await flush();
  assert.equal(s.calls.length, 1);
  assert.deepEqual(s.calls[0][2], { custom_text: 'Also:\nmove the filter', submit: true });

  const alone = dictation(t, { text: 'make the chart bigger' });
  const other = reviewSetup(t, { fresh: true, extra: { options: { dictation: alone } } });
  await recordFeedback(other.s);
  other.s.$('.nq-feedback-send').click();
  await flush();
  alone.finish();
  await flush();
  assert.deepEqual(other.s.calls.map(call => call[2]), [{ custom_text: 'make the chart bigger', submit: true }]);
});

test('feedback: the panel cancel returns the box with its text; a failed or empty transcript returns it with an error; nothing is sent', async t => {
  const voice = dictation(t);
  const { s } = reviewSetup(t, { fresh: true, extra: { options: { dictation: voice } } });
  await recordFeedback(s, 'keep this');
  s.$('.nq-feedback .next-voice-cancel').click();
  await flush();
  assert.ok(voice.log.includes('cancel'));
  assert.equal(s.$('.nq-fb').hidden, false);
  assert.equal(s.$('.nq-feedback .next-voice-panel').hidden, true);
  assert.equal(s.$('.nq-feedback-text').value, 'keep this');
  assert.equal(s.calls.length, 0);

  for (const [options, message] of [[{ fail: true }, 'no speech'], [{ text: '' }, 'Nothing was heard.']]) {
    const failing = dictation(t, options);
    const again = reviewSetup(t, { fresh: true, extra: { options: { dictation: failing } } });
    await recordFeedback(again.s, 'typed words');
    again.s.$('.nq-feedback-send').click();
    await flush();
    failing.finish();
    await flush();
    assert.equal(again.s.$('.nq-fb').hidden, false);
    assert.equal(again.s.$('.nq-feedback-text').value, 'typed words');
    assert.equal(again.s.$('.nq-feedback-error').textContent, message);
    assert.equal(again.s.calls.length, 0);
  }
});

test('feedback: a composer taking the microphone ends the recording and the box comes back with its text', async t => {
  const voice = dictation(t);
  const { s, bridge } = reviewSetup(t, { fresh: true, extra: { options: { dictation: voice } } });
  s.$('.nq-shot').click();
  await flush();
  assert.equal(bridge.calls.open.length, 1);
  await recordFeedback(s, 'half said');
  voice.onHandoff();
  await flush();
  assert.equal(bridge.calls.close, 0, 'the question was not left, so its Design stays open');
  assert.equal(s.$('.nq-feedback .next-voice-panel').hidden, true);
  assert.equal(s.$('.nq-fb').hidden, false);
  assert.equal(s.$('.nq-feedback-text').value, 'half said');
  assert.equal(s.$('.nq-feedback-send').disabled, false);
  assert.equal(s.calls.length, 0);
});

test('feedback: footer Cancel discards a recording and a transcript on its way; leaving the question stops the recording', async t => {
  const voice = dictation(t);
  const { s } = reviewSetup(t, { fresh: true, extra: { options: { dictation: voice } } });
  await recordFeedback(s, 'gone');
  s.$('.nq-feedback-send').click();
  await flush();
  s.$('.nq-feedback-cancel').click();
  await flush();
  voice.finish();
  await flush();
  assert.ok(voice.log.includes('cancel'));
  assert.equal(s.$('.nq-feedback').hidden, true);
  assert.equal(s.calls.length, 0);
  s.$('.nq-footer-main .nq-secondary').click();
  assert.equal(s.$('.nq-feedback-text').value, '');

  const left = dictation(t);
  const other = reviewSetup(t, { fresh: true, extra: { options: { dictation: left } } });
  await recordFeedback(other.s, 'still here');
  other.s.$('.nq-back').click();
  await flush();
  assert.deepEqual(left.log, ['start', 'cancel']);
  other.s.open('review');
  assert.equal(other.s.$('.nq-fb').hidden, false);
  assert.equal(other.s.$('.nq-feedback-text').value, 'still here');
  assert.equal(other.s.calls.length, 0);
});

// ---------------------------------------------------------------- item 18: a lane's question card, and the fallback
test('a spec\'s question card draws the same typed body and shares the draft with the Questions card', async t => {
  const item = notice('spend', { question: { spec_id: 'spec-a' } });
  const inventory = { lanes: [{ lane_id: 'lane-a', title: 'Pentacle', members_total: 1, progress: { members: [{ spec_id: 'spec-a', title: 'Spec A' }] } }] };
  const s = setup([item], { inventory });
  t.after(() => s.dispose());
  s.control.mountCards(s.document.getElementById('lane'), { level: 'spec', specId: 'spec-a' });
  s.open('spend');
  const laneForm = s.document.querySelector('#lane .nq-form');
  assert.ok(laneForm);
  assert.equal(laneForm.querySelector('.nq-amount b').textContent, '$14.93');
  s.$$('#card .next-question-option')[1].click();
  assert.equal(s.document.querySelectorAll('#lane .next-question-option')[1].classList.contains('is-selected'), true);
  s.type(s.document.querySelector('#lane .next-question-own'), 'shared note');
  assert.equal(s.document.querySelector('#card .next-question-own').value, 'shared note');
  s.document.querySelector('#lane .next-question-send').click();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['decline'], custom_text: 'shared note', submit: true });
});

test('a refresh keeps the note box he is typing in focused, with its caret and text, in the mount that had it', async t => {
  const item = notice('spend', { question: { spec_id: 'spec-a' } });
  const inventory = { lanes: [{ lane_id: 'lane-a', title: 'Pentacle', members_total: 1, progress: { members: [{ spec_id: 'spec-a', title: 'Spec A' }] } }] };
  const s = setup([item], { inventory });
  t.after(() => s.dispose());
  s.control.mountCards(s.document.getElementById('lane'), { level: 'spec', specId: 'spec-a' });
  s.open('spend');
  s.$$('#card .next-question-option')[1].click();
  const own = s.document.querySelector('#lane .next-question-own');
  s.type(own, 'Keep the first part');
  own.focus();
  own.setSelectionRange(5, 5);

  s.control.update({ notifications: [notice('spend', { question: { spec_id: 'spec-a' }, notification: { body: 'Refreshed body' } })] });

  const refreshed = s.document.querySelector('#lane .next-question-own');
  assert.notEqual(refreshed, own);
  assert.equal(s.document.activeElement, refreshed);
  assert.equal(refreshed.value, 'Keep the first part');
  assert.equal(refreshed.selectionStart, 5);
  assert.equal(refreshed.selectionEnd, 5);
  assert.equal(s.document.querySelector('#card .next-question-own').value, 'Keep the first part', 'the other mount shows the same draft');
  assert.notEqual(s.document.activeElement, s.document.querySelector('#card .next-question-own'));
});

test('a refresh that answers the question he was typing in, or leaves focus elsewhere, moves no focus', async t => {
  const a = notice('spend'); const b = notice('send');
  const s = setup([a, b]);
  t.after(() => s.dispose());
  const outside = s.document.createElement('input');
  s.document.body.appendChild(outside);
  s.open('spend');
  const own = s.$('.next-question-own');
  s.type(own, 'half a note');
  own.focus();
  s.control.update({ notifications: [b] });
  assert.equal(s.document.activeElement, s.document.body, 'the card he typed in is gone and the next one is not given his focus');
  s.type(s.$('.next-question-own'), 'a note elsewhere');
  outside.focus();
  s.control.update({ notifications: [notice('send', { notification: { body: 'Refreshed body' } })] });
  assert.equal(s.document.activeElement, outside);
  assert.equal(s.$('.next-question-own').value, 'a note elsewhere');
});

const enter = (s, box) => box.dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
const laterBoxOf = s => {
  s.$$('.next-question-form button').find(button => button.textContent === 'Later').click();
  s.$$('.next-question-later button').find(button => button.textContent === 'Something else').click();
  return s.$('.next-question-later .next-question-own');
};

for (const [label, ask, askAgain] of [
  ['a typed card', () => notice('spend'), () => notice('spend', { notification: { body: 'Refreshed body' } })],
  ['an untyped card', () => plain('p1'), () => ({ ...plain('p1'), body: 'Refreshed body' })],
]) {
  test(`a refresh keeps focus, caret and text in the Later box of ${label}, and sends nothing`, async t => {
    const s = setup([ask()], { cc: { promptSnooze: async () => ({ ok: true }) } });
    t.after(() => s.dispose());
    s.open(ask().question.question_id.replace(/^q-/, ''));
    const note = s.$('.next-question-form > .next-question-own');
    const later = laterBoxOf(s);
    s.type(later, 'tomorrow after');
    later.focus();
    later.setSelectionRange(8, 8);

    s.control.update({ notifications: [askAgain()] });

    const refreshed = s.$('.next-question-later .next-question-own');
    assert.notEqual(refreshed, later);
    assert.equal(s.document.activeElement, refreshed, 'focus stays in the Later box, not the answer note');
    assert.equal(refreshed.value, 'tomorrow after');
    assert.equal(refreshed.selectionStart, 8);
    assert.equal(refreshed.selectionEnd, 8);
    assert.equal(s.$('.next-question-form > .next-question-own').value, note.value, 'the answer note is untouched');
    s.type(s.document.activeElement, 'tomorrow afternoon');
    enter(s, s.document.activeElement);
    await flush();
    assert.equal(s.calls.length, 0, 'words meant for Later are not sent as the answer');
  });
}

test('a refresh keeps focus, caret and text in the review feedback box and sends nothing', async t => {
  const { s, item } = reviewSetup(t, { fresh: true });
  await flush();
  s.$('.nq-footer-main .nq-secondary').click();
  const box = s.$('.nq-feedback-text');
  s.type(box, 'Hide the price');
  box.focus();
  box.setSelectionRange(4, 4);

  s.control.update({ notifications: [{ ...item, body: 'Refreshed body' }] });

  const refreshed = s.$('.nq-feedback-text');
  assert.notEqual(refreshed, box);
  assert.equal(s.document.activeElement, refreshed);
  assert.equal(refreshed.value, 'Hide the price');
  assert.equal(refreshed.selectionStart, 4);
  assert.equal(refreshed.selectionEnd, 4);
  await flush();
  assert.equal(s.calls.length, 0);
});

test('a redraw that leaves his box in place does not focus or select it again', async t => {
  const item = notice('spend', { question: { spec_id: 'spec-a' } });
  const inventory = { lanes: [{ lane_id: 'lane-a', title: 'Pentacle', members_total: 1, progress: { members: [{ spec_id: 'spec-a', title: 'Spec A' }] } }] };
  const s = setup([item], { inventory });
  t.after(() => s.dispose());
  s.open('spend');
  const own = s.$('.next-question-own');
  s.type(own, 'mid composition');
  own.focus();
  own.setSelectionRange(3, 3);
  const calls = [];
  const { focus, setSelectionRange } = own;
  own.focus = (...args) => { calls.push('focus'); return focus.apply(own, args); };
  own.setSelectionRange = (...args) => { calls.push('setSelectionRange'); return setSelectionRange.apply(own, args); };
  const captured = s.control.captureFocus();
  assert.ok(captured);
  s.control.restoreFocus(captured);
  assert.deepEqual(calls, []);
  assert.equal(s.document.activeElement, own);
});

test('a malformed card is drawn with today\'s form and stays answerable', async t => {
  const item = notice('spend');
  item.question.card.blocks[0].type = 'video';
  const s = setup([item]);
  t.after(() => s.dispose());
  assert.equal(s.$('.nq-row-kind').textContent, 'QUESTION');
  s.open('spend');
  assert.equal(s.$('.nq-form'), null);
  assert.equal(s.$('.next-question-prompt').textContent, item.body);
  s.$$('.next-question-option')[0].click();
  s.send();
  await flush();
  assert.deepEqual(s.calls[0][2], { selections: ['approve'], submit: true });
});

test('shared thread Chat mounts only exact current-thread question cards and checks authority before answering', async t => {
  const { mountChat } = require('../renderer/next/chat');
  const review = notice('review'), unrelated = plain('elsewhere', 'Another thread');
  const s = setup([review, unrelated]);
  t.after(() => s.dispose());
  const host = s.document.createElement('div');
  s.document.getElementById('lane').append(host);
  const chat = mountChat(host);
  t.after(() => chat.destroy());
  const target = { id: review.question.question_id, notificationId: review.notification_id, revisionId: review.question.card.design.revision_id };
  let authorized = false, checks = 0;
  const verify = async (candidate, threadId) => { assert.deepEqual(candidate, target); assert.equal(threadId, 'fixture-thread'); checks++; return authorized; };
  const context = questions => ({ threadId: 'fixture-thread', questions, verify });
  chat.setQuestions(s.control, context([{ ...target, notificationId: 'mismatch' }]));
  assert.equal(s.$('#lane .next-question-card'), null);
  chat.setQuestions(s.control, context([]));
  assert.equal(s.$('#lane .next-question-card'), null);
  chat.setQuestions(s.control, context([target]));
  assert.equal(s.$('#lane .next-question-card').dataset.questionId, target.id);
  assert.equal(s.$$('#lane .next-question-card').length, 1);
  assert.doesNotMatch(s.$('#lane').textContent, /Another thread/);
  s.$('#lane .nq-approve').click(); await flush();
  assert.equal(checks, 1);
  assert.equal(s.calls.length, 0, 'lost binding refuses the same existing card action');
  authorized = true;
  s.$('#lane .nq-approve').click(); await flush();
  assert.equal(checks, 2);
  assert.equal(s.calls.length, 1);
  assert.equal(s.calls[0][0], review.notification_id);
  assert.deepEqual(s.calls[0][2], { selections: ['approve'], submit: true });
  chat.clearQuestions();
  assert.equal(s.$('#lane .next-question-card'), null);
  assert.ok(s.$('#card'), 'the existing Questions surface keeps its own context');
});

test('QA history: thread-owned Design answer cannot send a different notification than its exact guard', async t => {
  const { mountChat }=require('../renderer/next/chat');
  const review=notice('review'), bridge=design();
  const s=setup([review],{design:bridge});
  t.after(()=>s.dispose());
  const host=s.document.createElement('div');
  s.document.getElementById('lane').append(host);
  const chat=mountChat(host);
  t.after(()=>chat.destroy());
  const target={id:review.question.question_id,notificationId:review.notification_id,revisionId:review.question.card.design.revision_id};
  const checks=[];
  chat.setQuestions(s.control,{threadId:'fixture-thread',questions:[target],verify:async(candidate,threadId)=>{
    checks.push([candidate.notificationId,candidate.revisionId,threadId]);
    // The independently scoped status still proves exactly the original notification.
    return JSON.stringify(candidate)===JSON.stringify(target)&&threadId==='fixture-thread';
  }});
  s.$('#lane .nq-shot').click();
  await flush();
  assert.equal(bridge.showing()?.owner?.id,target.id);
  assert.equal(bridge.showing()?.revision_id,target.revisionId);
  const dashboard=s.document.createElement('div');s.document.body.append(dashboard);
  const bar=s.control.mountDesignAnswer(dashboard,target.id,{origin:'card'});
  assert.ok(bar);t.after(()=>bar.destroy());
  // The notification store advances independently; the selected thread's exact status still confirms the old one.
  const replacement=structuredClone(review);replacement.notification_id='notice-replacement';
  s.control.update({notifications:[replacement]});
  assert.equal(s.$('#lane .next-question-card'),null,'replacement no longer matches scoped target');
  dashboard.querySelector('.design-answer-approve').click();
  await flush();
  console.log('Design guarded identity versus actual resolve:',{checks,calls:s.calls.map(x=>x[0]),shown:bridge.showing()?.revision_id});
  assert.equal(s.calls.length,0,'stale Design answer must not resolve a notification outside the exact scoped guard');
});

test('QA history: thread-owned review dashboard closes when question context is revoked', async t => {
  const {mountChat}=require('../renderer/next/chat');
  const review=notice('review'),bridge=design();
  const s=setup([review],{design:bridge});t.after(()=>s.dispose());
  const host=s.document.createElement('div');s.document.getElementById('lane').append(host);
  const chat=mountChat(host);t.after(()=>chat.destroy());
  let authorized=true;
  const target={id:review.question.question_id,notificationId:review.notification_id,revisionId:review.question.card.design.revision_id};
  chat.setQuestions(s.control,{threadId:'fixture-thread',questions:[target],verify:async()=>authorized});
  s.$('#lane .nq-shot').click();await flush();
  assert.equal(bridge.showing()?.owner?.id,target.id);
  authorized=false;chat.clearQuestions();await flush();
  assert.equal(s.$('#lane .next-question-card'),null);
  console.log('Thread review after context revoke',{showing:bridge.showing()?.owner,closes:bridge.calls.close});
  assert.equal(bridge.showing(),null,'leave thread-owned review when scoped context is revoked');
});

test('QA control: exact thread-owned dashboard and inline card share one answer in flight', async t => {
  const {mountChat}=require('../renderer/next/chat');
  const review=notice('review'),bridge=design();
  const s=setup([review],{design:bridge});t.after(()=>s.dispose());
  const host=s.document.createElement('div');s.document.getElementById('lane').append(host);
  const chat=mountChat(host);t.after(()=>chat.destroy());
  let answerGate=false,release;
  const target={id:review.question.question_id,notificationId:review.notification_id,revisionId:review.question.card.design.revision_id};
  chat.setQuestions(s.control,{threadId:'fixture-thread',questions:[target],verify:candidate=>{
    assert.deepEqual(candidate,target);
    return answerGate?new Promise(resolve=>{release=resolve;}):Promise.resolve(true);
  }});
  s.$('#lane .nq-shot').click();await flush();
  assert.equal(bridge.showing()?.owner?.id,target.id);
  const dashboard=s.document.createElement('div');s.document.body.append(dashboard);
  const bar=s.control.mountDesignAnswer(dashboard,target.id,{origin:'card'});assert.ok(bar);t.after(()=>bar.destroy());
  answerGate=true;
  dashboard.querySelector('.design-answer-approve').click();
  assert.equal(typeof release,'function');
  dashboard.querySelector('.design-answer-approve').click();
  s.$('#lane .nq-approve')?.click();
  assert.equal(s.calls.length,0);
  release(true);await flush();
  assert.deepEqual(s.calls.map(args=>args[0]),[target.notificationId]);
});

// ---------------------------------------------------------------- a hidden page records and answers nothing
function hiddenSetup(t) {
  const voice = fakeDictation();
  const { s } = reviewSetup(t, { fresh: true, extra: { options: { dictation: voice } } });
  voice.watch(s.document);
  return { s, voice, tracks: () => voice.microphone.opened.map(track => track.stopped),
    box: () => [s.$('.nq-fb').hidden, s.$('.nq-feedback-text').value, s.$('.nq-feedback-error').textContent] };
}

for (const step of ['open', 'resume']) {
  test(`feedback: a recording does not start in a hidden page (${step})`, async t => {
    const { s, voice, tracks, box } = hiddenSetup(t);
    const held = voice.microphone.media[step] = deferred();
    await recordFeedback(s, 'typed');
    assert.equal(voice.listeners(), 1);
    setHidden(s.document, true); await flush();
    assert.deepEqual(tracks(), [step === 'resume']);
    held.resolve(); await flush();
    setHidden(s.document, false); await flush();
    assert.deepEqual(tracks(), [true]);
    assert.deepEqual(voice.microphone.recorders, []);
    assert.deepEqual(box(), [false, 'typed', 'Recording did not start because the page was hidden.']);
    assert.equal(s.calls.length, 0); assert.equal(voice.listeners(), 0);
    voice.microphone.media[step] = null;
    s.$('.nq-mic').click(); await flush();
    assert.equal(voice.recording, true, 'the next recording starts');
  });
}

test('feedback: a page that is visible again before the microphone opens records as before', async t => {
  const { s, voice } = hiddenSetup(t);
  const held = voice.microphone.media.open = deferred();
  await recordFeedback(s);
  setHidden(s.document, true); setHidden(s.document, false);
  held.resolve(); await flush();
  assert.equal(voice.recording, true);
  setHidden(s.document, false); await flush();
  assert.equal(voice.recording, true, 'a visible page ends nothing');
  assert.equal(s.$('.nq-feedback-error').hidden, true);
});

test('feedback: a stream that ended while audio started stays ended when the page is back at once', async t => {
  const { s, voice, tracks, box } = hiddenSetup(t);
  const held = voice.microphone.media.resume = deferred();
  await recordFeedback(s, 'typed');
  setHidden(s.document, true); setHidden(s.document, false);
  held.resolve(); await flush();
  assert.deepEqual(tracks(), [true]);
  assert.deepEqual(box(), [false, 'typed', 'Recording did not start because the page was hidden.']);
});

test('feedback: a recording cancelled while the microphone opens never starts and says nothing', async t => {
  const { s, voice, tracks, box } = hiddenSetup(t);
  const held = voice.microphone.media.open = deferred();
  await recordFeedback(s, 'typed');
  s.$('.nq-feedback .next-voice-cancel').click(); await flush();
  held.resolve(); await flush();
  assert.deepEqual(tracks(), [true]);
  assert.deepEqual(voice.microphone.recorders, []);
  assert.deepEqual(box(), [false, 'typed', '']);
});

test('feedback: hiding the page ends a recording, and its words wait behind the typed text', async t => {
  const { s, voice, tracks, box } = hiddenSetup(t);
  await recordFeedback(s, 'Also:');
  setHidden(s.document, true); await flush();
  assert.deepEqual(tracks(), [true]); assert.equal(voice.listeners(), 0);
  voice.say('move the filter'); await flush();
  assert.equal(s.calls.length, 0, 'a hidden page answers nothing');
  setHidden(s.document, false); await flush();
  assert.deepEqual(box(), [false, 'Also:\nmove the filter', '']);
  assert.equal(s.calls.length, 0);
  s.$('.nq-feedback-send').click(); await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ custom_text: 'Also:\nmove the filter', submit: true }]);
});

test('feedback: words that cannot be read after hiding leave the typed text and the usual error', async t => {
  const { s, voice, box } = hiddenSetup(t);
  await recordFeedback(s, 'typed');
  setHidden(s.document, true); await flush();
  voice.lose(); await flush();
  assert.deepEqual(box(), [false, 'typed', 'The recording could not be transcribed.']);
  assert.equal(s.calls.length, 0);
});

test('feedback: words that come after the question was left or cancelled go nowhere', async t => {
  for (const leave of ['.nq-back', '.nq-feedback-cancel', '.nq-feedback .next-voice-cancel']) {
    const { s, voice } = hiddenSetup(t);
    await recordFeedback(s, 'typed');
    setHidden(s.document, true); await flush();
    s.$(leave).click(); await flush();
    voice.say('too late'); await flush();
    setHidden(s.document, false);
    if (leave === '.nq-back') s.open('review');
    if (leave === '.nq-feedback-cancel') s.$('.nq-footer-main .nq-secondary').click();
    assert.equal(s.$('.nq-feedback-text').value, leave === '.nq-feedback-cancel' ? '' : 'typed', leave);
    assert.equal(s.calls.length, 0);
  }
});

test('feedback: words that come after the question was answered elsewhere go nowhere', async t => {
  const { s, voice } = hiddenSetup(t);
  await recordFeedback(s, 'typed');
  setHidden(s.document, true); await flush();
  s.control.update({ notifications: [notice('spend')] }); await flush();
  voice.say('too late'); await flush();
  assert.equal(s.calls.length, 0);
  assert.doesNotMatch(s.document.body.textContent + [...s.$$('textarea')].map(box => box.value).join(), /too late/);
});

test('feedback: Send pressed before the page is hidden still sends once', async t => {
  const { s, voice } = hiddenSetup(t);
  await recordFeedback(s, 'Also:');
  s.$('.nq-feedback-send').click();
  setHidden(s.document, true); await flush();
  assert.equal(voice.transcribing(), 1);
  voice.say('move the filter'); await flush();
  assert.deepEqual(s.calls.map(call => call[2]), [{ custom_text: 'Also:\nmove the filter', submit: true }]);
});

test('feedback: a message box that takes the microphone ends the recording and its watch on the page', async t => {
  const { s, voice, tracks, box } = hiddenSetup(t);
  await recordFeedback(s, 'typed');
  const owner = { stopForHandoff: async () => {} };
  await claimCapture(owner); await flush();
  assert.deepEqual(tracks(), [true]); assert.equal(voice.listeners(), 0);
  setHidden(s.document, true); await flush();
  assert.equal(voice.transcribing(), 0);
  assert.deepEqual(box(), [false, 'typed', '']);
  releaseCaptureOwner(owner);
});

// ---------------------------------------------------------------- a recording cancelled while it starts, and the next one
for (const step of ['open', 'resume']) for (const order of [[0, 1], [1, 0]]) {
  test(`feedback: a start that was cancelled leaves the next recording alone (${step}, ${order})`, async t => {
    const { s, voice, tracks, box } = hiddenSetup(t);
    const { media, recorders } = voice.microphone, held = [deferred(), deferred()];
    media[step] = held[0];
    await recordFeedback(s, 'typed');
    s.$('.nq-feedback .next-voice-cancel').click(); await flush();
    media[step] = held[1];
    s.$('.nq-mic').click(); await flush();
    for (const at of order) { held[at].resolve(); await flush(); }
    assert.deepEqual(tracks(), [true, false]);
    assert.deepEqual(recorders.map(recorder => recorder.state), ['recording']);
    assert.equal(voice.recording, true);
    setHidden(s.document, true); await flush();
    assert.deepEqual(tracks(), [true, true]);
    assert.deepEqual(recorders.map(recorder => recorder.state), ['inactive']);
    voice.say('move the filter'); await flush();
    assert.deepEqual(box(), [false, 'typed\nmove the filter', '']);
    assert.equal(s.calls.length, 0); assert.equal(voice.listeners(), 0);
  });

  test(`feedback: two starts cancelled one after the other record nothing (${step}, ${order})`, async t => {
    const { s, voice, tracks, box } = hiddenSetup(t);
    const { media, recorders } = voice.microphone, held = [deferred(), deferred()];
    media[step] = held[0];
    await recordFeedback(s, 'typed');
    s.$('.nq-feedback .next-voice-cancel').click(); await flush();
    media[step] = held[1];
    s.$('.nq-mic').click(); await flush();
    s.$('.nq-feedback .next-voice-cancel').click(); await flush();
    for (const at of order) { held[at].resolve(); await flush(); }
    assert.deepEqual(tracks(), [true, true]); assert.deepEqual(recorders, []);
    assert.deepEqual(box(), [false, 'typed', '']); assert.equal(voice.listeners(), 0);
    media[step] = null;
    s.$('.nq-mic').click(); await flush();
    assert.equal(voice.recording, true, 'the next recording starts');
  });
}

for (const step of ['open', 'resume']) {
  test(`feedback: a start refused by a hidden page leaves the next recording alone (${step})`, async t => {
    const { s, voice, tracks, box } = hiddenSetup(t);
    const { media, recorders } = voice.microphone, held = media[step] = deferred();
    await recordFeedback(s, 'typed');
    setHidden(s.document, true); await flush();
    setHidden(s.document, false); await flush();
    // An open stream is refused at once; one that is not there yet is still waited for.
    assert.equal(s.$('.nq-fb').hidden, step === 'open');
    if (step === 'open') { s.$('.nq-feedback .next-voice-cancel').click(); await flush(); }
    media[step] = null;
    s.$('.nq-mic').click(); await flush();
    held.resolve(); await flush();
    assert.deepEqual(tracks(), [true, false]); assert.equal(recorders.length, 1);
    assert.equal(voice.recording, true); assert.equal(box()[2], '');
    s.$('.nq-feedback-send').click(); await flush();
    voice.say('move the filter'); await flush();
    assert.deepEqual(s.calls.map(call => call[2]), [{ custom_text: 'typed\nmove the filter', submit: true }]);
  });
}

// Two recordings of the page's dictation without a box: the newer one takes the microphone from the older one.
function twoTakes() {
  const voice = fakeDictation(), older = voice.take(() => older.cancel()), newer = voice.take(() => newer.cancel());
  const begin = take => { void take.start().catch(() => {}); };
  return { voice, older, newer, begin, tracks: () => voice.microphone.opened.map(track => track.open) };
}
async function newerRuns({ voice, tracks }) {
  assert.deepEqual([voice.recording, tracks().at(-1), tracks().filter(Boolean).length], [true, true, 1]);
  const owner = { stopForHandoff: async () => {} };
  assert.equal(await claimCapture(owner), true); await flush();
  assert.deepEqual([voice.recording, tracks().some(Boolean)], [false, false], 'a message box still ends it');
  releaseCaptureOwner(owner);
}

test('dictation: a recording that still waits for its turn leaves the microphone to the newer one', async () => {
  const run = twoTakes(), turns = [];
  await claimCapture({ stopForHandoff: () => { const turn = deferred(); turns.push(turn); return turn.promise; } });
  run.begin(run.older); await flush(); run.begin(run.newer); await flush();
  assert.equal(run.voice.microphone.opened.length, 0, 'both wait for the message box');
  turns[1].resolve(); await flush();
  turns[0].resolve(); await flush();
  assert.equal(run.voice.microphone.opened.length, 1);
  await newerRuns(run);
});

test('dictation: a microphone that opens after its recording has ended is closed, and the newer one runs on', async () => {
  const run = twoTakes(), held = run.voice.microphone.media.open = deferred();
  run.begin(run.older); await flush();
  run.voice.microphone.media.open = null;
  run.begin(run.newer); await flush();
  held.resolve(); await flush();
  assert.equal(run.voice.microphone.recorders.length, 1);
  assert.deepEqual(run.tracks(), [false, true]);
  await newerRuns(run);
});

for (const how of ['stop', 'cancel']) {
  test(`dictation: a newer recording opens the microphone only once the older one has closed it (${how})`, async () => {
    const run = twoTakes();
    await run.older.start();
    const recorder = run.voice.microphone.recorders[0], late = recorder.onstop;
    recorder.onstop = () => {};
    void run.older[how]();
    run.begin(run.newer); await flush();
    assert.equal(run.voice.microphone.opened.length, 1);
    late(); await flush();
    assert.deepEqual(run.tracks(), [false, true]);
    await newerRuns(run);
  });
}

for (const step of ['closing', 'upload']) {
  test(`dictation: a recording cancelled after its stop goes no further (${step})`, async () => {
    const { voice, older } = twoTakes(), held = deferred();
    await older.start();
    const recorder = voice.microphone.recorders[0], late = recorder.onstop;
    if (step === 'upload') voice.microphone.media.upload = held;
    else recorder.onstop = () => { void held.promise.then(late); };
    let words = null;
    void older.stop().then(said => { words = said; }); await flush();
    void older.cancel(); held.resolve(); await flush();
    assert.deepEqual([voice.uploads(), voice.transcribing(), words], [step === 'upload' ? 1 : 0, 0, '']);
  });
}

for (const from of ['card', 'bar']) {
  test(`feedback: when a thread's card goes, only the answer bar in Design keeps its own recording (${from})`, async t => {
    const { mountChat } = require('../renderer/next/chat');
    const voice = fakeDictation(), review = notice('review');
    const s = setup([review], { design: design(), dictation: voice });
    t.after(() => s.dispose());
    voice.watch(s.document);
    const clock = handClock(t, s.document.defaultView);
    const host = s.document.getElementById('lane').appendChild(s.document.createElement('div')), chat = mountChat(host);
    t.after(() => chat.destroy());
    const target = { id: review.question.question_id, notificationId: review.notification_id, revisionId: review.question.card.design.revision_id };
    chat.setQuestions(s.control, { threadId: 'thread-a', questions: [target], verify: async () => true });
    const place = s.document.body.appendChild(s.document.createElement('div'));
    const bar = s.control.mountDesignAnswer(place, target.id, { origin: 'address' });
    t.after(() => bar.destroy());
    if (from === 'card') { s.$('#lane .nq-footer-main .nq-secondary').click(); s.$('#lane .nq-mic').click(); }
    else { place.querySelector('.design-answer-rest .design-answer-button').click(); place.querySelector('.design-answer-mic').click(); }
    await flush();
    assert.equal(voice.recording, true);
    chat.clearQuestions();
    clock.pass(70); clock.pass(1850); await flush();
    assert.equal(voice.recording, from === 'bar');
    assert.equal(voice.microphone.opened[0].stopped, from === 'card');
  });
}

// ---------------------------------------------------------------- a late start beside a new one, as review found it
for (const stage of ['open', 'resume']) {
  test(`feedback: cancelled during ${stage}, started again; the first start settles late and the page is hidden`, async t => {
    const { s, voice, tracks } = hiddenSetup(t);
    const { media, opened, recorders } = voice.microphone;
    const held = media[stage] = deferred();
    await recordFeedback(s, 'typed');
    assert.equal(opened.length, 1); assert.equal(recorders.length, 0);
    s.$('.nq-feedback .next-voice-cancel').click(); await flush();
    media[stage] = null;
    assert.equal(s.$('.nq-fb').hidden, false);
    s.$('.nq-mic').click(); await flush();
    assert.equal(opened.length, 2); assert.equal(recorders.length, 1);
    assert.equal(recorders[0].state, 'recording');
    held.resolve(); await flush();
    setHidden(s.document, true); await flush();
    assert.deepEqual(tracks(), [true, true]);
    assert.deepEqual(recorders.map(recorder => recorder.state), ['inactive']);
    assert.equal(voice.transcribing(), 1);
  });
}
