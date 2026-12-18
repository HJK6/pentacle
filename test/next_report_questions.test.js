'use strict';

// The report review card on the web (spec_pentacle__report_question_cards_2026_12, items 7 to 16): the
// card face, the report opened beside it in the dashboard seat, the three answers, the reject box and
// the comment box with voice.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { renderAsset } = require('../renderer/asset_render');
const { createQuestions } = require('../renderer/next/questions');
const { isVoiceEligible } = require('../renderer/voice_answers_binding');

const FIXTURE = path.join(__dirname, '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'typed_cards_report_v1.json');
const CARD = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards[0];
const STREAM = CARD.card.report.stream_id;
const ASSET = CARD.card.report.asset_id;

const REPORT = {
  schema_version: 1,
  title: 'Host migration report',
  sections: [{
    id: 'moves',
    title: 'What moved',
    status: 'done',
    blocks: [
      { id: 'b1', type: 'para', runs: [{ type: 'text', text: 'The chat daemon moved on Tuesday.' }] },
      { id: 'b2', type: 'para', runs: [{ type: 'text', text: 'Syncthing carries the memory tree.' }] },
    ],
  }],
};

function notice(extra = {}) {
  const card = JSON.parse(JSON.stringify(CARD));
  return {
    notification_id: 'notice-report', producer: 'agent_question.v1', state: 'open', severity: 'info',
    created_at: new Date(Date.now() - 5 * 60000).toISOString(), title: card.title, body: card.body,
    actions: [{ kind: 'yes_no' }],
    question: {
      question_id: 'q-report', producer_stream_id: 'fixture:v2-lead', response_mode: card.response_mode, options: card.options,
      state: 'open', answer: null, snoozed_until: null, allow_custom: true, card: card.card, ...(extra.question || {}),
    },
  };
}

const flush = async (n = 10) => { for (let i = 0; i < n; i += 1) await new Promise(resolve => setImmediate(resolve)); };
const until = async (check, ms = 2000) => { const end = Date.now() + ms; while (Date.now() < end) { if (check()) return; await new Promise(resolve => setTimeout(resolve, 5)); } assert.ok(check(), 'timed out waiting'); };
// Observe the receipt as soon as it appears. Keep it mounted throughout the
// wait even if the event loop stalls. Teardown clears the dismissal timer.
const receiptTimeout = 10_000;
const waitForReceipt = s => until(() => s.$('.next-question-sent-label'), receiptTimeout);

const comment = (id, blockId, body, resolved = false) => ({ comment_id: id, section_id: 'moves', block_id: blockId, body, created_at: '2026-12-15T03:00:00Z', resolved });

// The daemon's asset and comment calls for the one report row, recorded.
function daemon({ comments = [], assetFails = false, commentsFail = false, holdComments = false, body = REPORT, projected = false } = {}) {
  const log = [];
  const state = { comments: comments.slice(), seq: 0, assetFails, commentsFail };
  let hold = holdComments ? new Promise(resolve => { state.release = resolve; }) : null;
  const row = args => { assert.equal(args.stream_id, STREAM); assert.equal(args.asset_id, ASSET); };
  return {
    log,
    state,
    releaseComments: () => state.release?.(),
    cc: {
      assetGet: async args => { log.push(['assetGet', args]); row(args); return state.assetFails ? { ok: false, error: 'asset_not_found' } : { ok: true, body_projected: projected, asset: { asset_id: ASSET, title: REPORT.title, body, revision: 1, updated_at: new Date(Date.now() - 12 * 60000).toISOString() } }; },
      assetCommentsList: async args => { log.push(['assetCommentsList', args]); row(args); if (state.commentsFail) return { ok: false, error: 'asset_comments_unavailable' }; const snapshot = state.comments.slice(); if (hold) { const wait = hold; hold = null; await wait; } return { ok: true, comments: snapshot }; },
      assetCommentAdd: async args => { log.push(['assetCommentAdd', args]); row(args); state.comments.push(comment(`c${++state.seq}`, args.block_id, args.body)); return { ok: true }; },
      assetCommentEdit: async args => { log.push(['assetCommentEdit', args]); row(args); return { ok: true }; },
      assetCommentDelete: async args => { log.push(['assetCommentDelete', args]); row(args); state.comments = state.comments.filter(c => c.comment_id !== args.comment_id); return { ok: true }; },
    },
  };
}

// The dashboard seat the report opens in, beside the card.
function seat(document) {
  const calls = { open: [], close: 0 };
  let shown = null;
  const host = document.createElement('div');
  host.id = 'seat';
  document.body.appendChild(host);
  return {
    calls,
    host,
    open: (key, title) => { calls.open.push([key, title]); shown = key; return host; },
    retitle: (key, title) => { if (shown === key) calls.open.at(-1)[1] = title; },
    showing: () => shown,
    close: () => { calls.close += 1; shown = null; host.replaceChildren(); },
    elsewhere: () => { shown = 'design:other'; },
  };
}

function dictation({ text = 'the dates are wrong', fail = false } = {}) {
  const log = [];
  let resolveStop;
  return {
    supported: () => true,
    start: async () => { log.push('start'); },
    stop: () => { log.push('stop'); return new Promise((resolve, reject) => { resolveStop = () => (fail ? reject(new Error('no speech')) : resolve(text)); }); },
    cancel: async () => { log.push('cancel'); },
    poll: () => ({ level: 0.5, durationMs: 1500 }),
    finish: () => resolveStop(),
    log,
  };
}

function setup(t, { comments, voice = { supported: () => false }, assetFails, commentsFail, holdComments, item = notice(), inventory, body, projected } = {}) {
  const dom = new JSDOM('<!doctype html><html><body><div id="card"></div><div id="lane"></div></body></html>', { url: 'https://example.test/' });
  const { document, window } = dom.window;
  const backend = daemon({ comments, assetFails, commentsFail, holdComments, body, projected });
  const resolves = [];
  const report = seat(document);
  const control = createQuestions({
    document, notifications: [item], receiptMs: 2 * receiptTimeout, storage: null, dictation: voice, report, inventory,
    cc: { notificationResolve: async (...args) => { resolves.push(args); return { ok: true }; }, ...backend.cc },
  });
  control.mountCard(document.getElementById('card'), { onClose: () => {} });
  const $ = selector => document.querySelector(selector);
  const $$ = selector => [...document.querySelectorAll(selector)];
  const type = (element, value) => { element.value = value; element.dispatchEvent(new window.Event('input', { bubbles: true })); };
  t.after(() => { control.dispose(); dom.window.close(); });
  $('.nq-row[data-question-id="q-report"]').click();
  return { control, document, window, backend, resolves, report, $, $$, type };
}

const footerLabels = s => s.$$('#card .nq-footer-main button').map(button => button.textContent);
const block = (s, id) => s.report.host.querySelector(`.slot-asset-report-block[data-block-id="${id}"]`);
// Asset calls other than reading the report and the existing comment calls.
const otherAssetCalls = s => s.backend.log.filter(([name]) => !['assetGet', 'assetCommentsList', 'assetCommentAdd', 'assetCommentEdit', 'assetCommentDelete'].includes(name));

async function openReport(s) {
  s.$('#card .nq-report-tile').click();
  await until(() => block(s, 'b1'));
}

// ---------------------------------------------------------------- item 7: the card face
test('the card face: kind line, title, body, the report as one tile, then Reject and Accept with no Skip', async t => {
  const s = setup(t);
  await flush();
  assert.equal(s.$('#card .nq-kind').textContent, 'REVIEW · REPORT');
  assert.equal(s.$('#card .nq-title').textContent, CARD.title);
  assert.equal(s.$('#card .nq-body').textContent, CARD.body);
  const tile = s.$('#card .nq-report-tile');
  assert.equal(tile.querySelector('.nq-report-title').textContent, CARD.card.report.title);
  assert.equal(tile.querySelector('.nq-report-meta').textContent, 'Report · 12m ago');
  assert.equal(tile.querySelector('.nq-report-chip').textContent, 'Open report');
  assert.ok(tile.compareDocumentPosition(s.$('#card .nq-body')) & s.window.Node.DOCUMENT_POSITION_PRECEDING, 'the tile comes after the body');
  assert.deepEqual(footerLabels(s), ['Reject', 'Accept']);
  assert.equal(s.$('#card .nq-report-accept').classList.contains('nq-primary'), true);
  assert.equal(s.$('#card .next-question-skip:not(.nq-reject-cancel)'), null, 'no Skip');
  assert.ok(s.$('#card .nq-footer-later'), 'Later stays');
  assert.doesNotMatch(s.$('#card').textContent, /chat daemon moved/, 'nothing from inside the report is on the card');
});

// ---------------------------------------------------------------- item 8: opening the report
test('the tile opens the report beside the card in its from-a-card mode, and the chip reads Open beside', async t => {
  const s = setup(t);
  await openReport(s);
  assert.equal(s.report.calls.open[0][0], `${STREAM}/${ASSET}`);
  assert.match(s.report.calls.open[0][1], /12m ago$/);
  const root = s.report.host.querySelector('.slot-asset-report');
  assert.equal(root.classList.contains('is-card'), true);
  assert.equal(root.querySelector('.slot-asset-report-send-btn'), null, 'no Send to chat from a card');
  assert.equal(s.$('#card .nq-report-chip').textContent, 'Open beside');
  assert.equal(s.$('#card .nq-report-tile').classList.contains('is-open'), true);
});

test('the report closes when the question is left, sent to Later or answered, only while the seat shows it', async t => {
  const s = setup(t);
  await openReport(s);
  s.$('#card .nq-back').click();
  assert.equal(s.report.calls.close, 1);
  s.$('.nq-row[data-question-id="q-report"]').click();
  await openReport(s);
  s.report.elsewhere();
  s.$('#card .nq-back').click();
  assert.equal(s.report.calls.close, 1, 'the seat moved on, so it is left alone');
  s.$('.nq-row[data-question-id="q-report"]').click();
  await openReport(s);
  s.$('#card .nq-report-accept').click();
  await flush();
  assert.equal(s.report.calls.close, 2);
  const later = setup(t);
  await openReport(later);
  later.control.leaveCard();
  assert.equal(later.report.calls.close, 1);
});

test('a report that cannot be read says so in the seat', async t => {
  const s = setup(t, { assetFails: true });
  s.$('#card .nq-report-tile').click();
  await until(() => s.report.host.querySelector('.nq-report-state')?.textContent === 'asset_not_found');
});

for (const [what, fails, words] of [['the report', 'assetFails', 'The report could not be read.'],
  ['its comments', 'commentsFail', 'The comments on the report could not be read.']]) {
  test(`when ${what} cannot be read, the decision stays disabled and the card shows the error with a Retry that re-reads`, async t => {
    const s = setup(t, { [fails]: true });
    await until(() => s.$('#card .nq-report-error') && !s.$('#card .nq-report-error').hidden);
    assert.equal(s.$('#card .nq-report-error-text').textContent, words);
    const unknown = fails === 'assetFails';
    assert.deepEqual(footerLabels(s), unknown ? ['Submit'] : ['Reject', 'Accept']);
    for (const name of unknown ? ['.nq-report-submit'] : ['.nq-report-reject', '.nq-report-accept']) {
      const control = s.$(`#card ${name}`);
      assert.equal(control.disabled, true, `${name} is disabled`);
      control.click();
      control.dispatchEvent(new s.window.MouseEvent('click', { bubbles: true }));
    }
    await flush();
    assert.equal(s.resolves.length, 0, 'nothing was answered');
    assert.equal(s.$('#card .nq-reject').hidden, true, 'the reason box stays shut');
    const reads = s.backend.log.length;
    s.backend.state[fails] = false;
    s.$('#card .nq-report-retry').click();
    await until(() => s.$('#card .nq-report-error').hidden);
    assert.ok(s.backend.log.slice(reads).some(([name]) => name === 'assetGet'), 'Retry reads the report again');
    assert.ok(s.backend.log.slice(reads).some(([name]) => name === 'assetCommentsList'), 'and its comments');
    assert.equal(s.$('#card .nq-report-accept').disabled, false);
    s.$('#card .nq-report-accept').click();
    await flush();
    assert.deepEqual(s.resolves[0][2], { selections: ['accept'], submit: true });
  });
}

// ---------------------------------------------------------------- items 9, 10: Accept and Reject
test('Accept answers at once with accept and no text, and the receipt reads Accepted', async t => {
  const s = setup(t);
  await flush();
  s.$('#card .nq-report-accept').click();
  await waitForReceipt(s);
  assert.equal(s.resolves.length, 1);
  assert.deepEqual(s.resolves[0][2], { selections: ['accept'], submit: true });
  assert.equal(s.$('.next-question-sent-label').textContent, 'Accepted');
  assert.deepEqual(otherAssetCalls(s), []);
});

test('Reject opens the reason box; its Reject waits for text, Cancel closes it, and the receipt reads Rejected with the reason', async t => {
  const s = setup(t);
  await flush();
  s.$('#card .nq-report-reject').click();
  const box = s.$('#card .nq-reject');
  assert.equal(box.hidden, false);
  assert.equal(box.querySelector('.nq-label').textContent, 'Why you are rejecting it');
  assert.equal(s.$('#card .nq-footer-main').closest('[hidden]') !== null, true, 'the footer gives way to the box');
  assert.equal(s.$('#card .nq-reject-send').disabled, true);
  assert.equal(s.$('#card .nq-reject-send').classList.contains('nq-danger'), true);
  s.$('#card .nq-reject-cancel').click();
  await flush();
  assert.equal(s.$('#card .nq-reject').hidden, true);
  s.$('#card .nq-report-reject').click();
  s.type(s.$('#card .nq-reject-text'), 'Wrong host in section 2');
  assert.equal(s.$('#card .nq-reject-send').disabled, false);
  s.$('#card .nq-reject-send').click();
  await waitForReceipt(s);
  assert.deepEqual(s.resolves[0][2], { selections: ['reject'], custom_text: 'Wrong host in section 2', submit: true });
  assert.equal(s.$('.next-question-sent-label').textContent, 'Rejected');
  assert.equal(s.$('.next-question-sent-answer').textContent, 'Wrong host in section 2');
  assert.deepEqual(otherAssetCalls(s), []);
});

// ---------------------------------------------------------------- item 15: voice in the reject box
test('a spoken rejection: the recording panel takes the box, Reject stays enabled and sends what was said unseen', async t => {
  const voice = dictation();
  const s = setup(t, { voice });
  await flush();
  s.$('#card .nq-report-reject').click();
  s.$('#card .nq-reject .nq-mic').click();
  await flush();
  const panel = s.$('#card .nq-reject .next-voice-panel');
  assert.equal(panel.hidden, false);
  assert.equal(s.$('#card .nq-reject .nq-fb').hidden, true);
  assert.equal(s.$('#card .nq-reject-send').disabled, false);
  s.$('#card .nq-reject-send').click();
  await flush();
  assert.deepEqual(voice.log, ['start', 'stop']);
  assert.equal(s.resolves.length, 0);
  assert.equal(s.$('#card .nq-reject-text').value, '');
  voice.finish();
  await flush();
  assert.deepEqual(s.resolves[0][2], { selections: ['reject'], custom_text: 'the dates are wrong', submit: true });
});

test('a failed transcription returns the reason box with the error and sends nothing; cancel discards a recording', async t => {
  const voice = dictation({ fail: true });
  const s = setup(t, { voice });
  await flush();
  s.$('#card .nq-report-reject').click();
  s.type(s.$('#card .nq-reject-text'), 'typed first');
  s.$('#card .nq-reject .nq-mic').click();
  await flush();
  s.$('#card .nq-reject-send').click();
  voice.finish();
  await flush();
  assert.equal(s.resolves.length, 0);
  assert.equal(s.$('#card .nq-reject .nq-fb').hidden, false);
  assert.equal(s.$('#card .nq-reject-text').value, 'typed first');
  assert.equal(s.$('#card .nq-reject .nq-feedback-error').textContent, 'no speech');
  s.$('#card .nq-reject .nq-mic').click();
  await flush();
  s.$('#card .nq-reject .next-voice-cancel').click();
  await flush();
  assert.equal(s.$('#card .nq-reject .next-voice-panel').hidden, true);
  assert.equal(s.$('#card .nq-reject .nq-fb').hidden, false);
  assert.equal(s.resolves.length, 0);
});

// ---------------------------------------------------------------- items 11 to 14: comments and Submit feedback
test('a comment made in the report turns Reject and Accept into Submit feedback 1; deleting it brings them back', async t => {
  const s = setup(t);
  await openReport(s);
  block(s, 'b1').querySelector('.slot-asset-report-block-body').click();
  assert.equal(s.report.host.querySelector('.slot-asset-report-panel').classList.contains('is-open'), false, 'a press only picks');
  block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  const field = s.report.host.querySelector('.slot-asset-report-comment-input');
  s.type(field, 'Tuesday was the 8th.');
  s.report.host.querySelector('.slot-asset-report-comment-submit').click();
  await until(() => footerLabels(s).length === 1);
  assert.equal(s.$('#card .nq-report-feedback').textContent, 'Submit feedback1');
  assert.equal(s.$('#card .nq-report-feedback .nq-count').textContent, '1');
  const added = s.backend.log.find(([name]) => name === 'assetCommentAdd')[1];
  assert.equal(added.block_id, 'b1');
  assert.equal(added.body, 'Tuesday was the 8th.');
  block(s, 'b1').querySelector('.slot-asset-report-block-body').click();
  s.report.host.querySelector('.slot-asset-report-comment-list [aria-label="Delete"]').click();
  await until(() => footerLabels(s).length === 2);
  assert.deepEqual(footerLabels(s), ['Reject', 'Accept']);
});

test('Submit feedback sends the count as text and the receipt reads Feedback sent; one and three comments', async t => {
  for (const [count, words] of [[1, '1 comment'], [3, '3 comments']]) {
    const existing = Array.from({ length: count }, (_, i) => comment(`c${i}`, 'b1', `note ${i}`));
    const s = setup(t, { comments: [...existing, comment('done', 'b2', 'resolved one', true)] });
    await until(() => s.$('#card .nq-report-feedback'));
    assert.equal(s.$('#card .nq-report-feedback .nq-count').textContent, String(count), 'only unresolved comments count');
    s.$('#card .nq-report-feedback').click();
    await waitForReceipt(s);
    assert.deepEqual(s.resolves[0][2], { selections: ['feedback'], custom_text: words, submit: true });
    assert.equal(s.$('.next-question-sent-label').textContent, 'Feedback sent');
    assert.equal(s.$('.next-question-sent-answer').textContent, `${words} on the report`);
    assert.deepEqual(otherAssetCalls(s), []);
  }
});

test('a comment made elsewhere reaches the count through the asset frame; a new publication redraws the report', async t => {
  const s = setup(t);
  await openReport(s);
  const reads = () => s.backend.log.filter(([name]) => name === 'assetGet').length;
  const before = reads();
  s.backend.state.comments.push(comment('far', 'b2', 'from the phone'));
  s.control.assetFrame({ type: 'asset.update', session_key: { host: 'fixture', session_name: 'v2-fixture01', stream_id: STREAM }, asset_id: ASSET, revision: 1 });
  await until(() => s.$('#card .nq-report-feedback'));
  assert.equal(reads(), before, 'a comment change does not reread the report');
  s.control.assetFrame({ type: 'asset.update', session_key: { host: 'fixture', session_name: 'v2-other', stream_id: 'fixture:v2-other' }, asset_id: ASSET, revision: 5 });
  await flush();
  assert.equal(reads(), before, 'another publisher\'s row with the same asset id is not this report');
  s.control.assetFrame({ type: 'asset.update', session_key: { host: 'fixture', session_name: 'v2-fixture01', stream_id: STREAM }, asset_id: ASSET, revision: 2 });
  await until(() => reads() === before + 1);
});

test('a spoken comment: the panel takes the field, the send button sends what was said unseen, cancel returns the field', async t => {
  const voice = dictation({ text: 'say the eighth' });
  const s = setup(t, { voice });
  await openReport(s);
  block(s, 'b2').querySelector('.slot-asset-report-comment-pin').click();
  const compose = s.report.host.querySelector('.slot-asset-report-compose');
  compose.querySelector('.nq-report-mic').click();
  await flush();
  assert.equal(compose.querySelector('.next-voice-panel').hidden, false);
  assert.equal(compose.querySelector('.slot-asset-report-comment-input').hidden, true);
  assert.equal(compose.querySelector('.nq-report-mic').hidden, true);
  const submit = compose.querySelector('.slot-asset-report-comment-submit');
  assert.equal(submit.disabled, false);
  submit.click();
  await flush();
  assert.equal(s.backend.log.some(([name]) => name === 'assetCommentAdd'), false, 'nothing sent before the words are back');
  voice.finish();
  await until(() => s.backend.log.some(([name]) => name === 'assetCommentAdd'));
  const added = s.backend.log.find(([name]) => name === 'assetCommentAdd')[1];
  assert.equal(added.block_id, 'b2');
  assert.equal(added.body, 'say the eighth');
  assert.equal(s.backend.log.filter(([name]) => name === 'assetCommentAdd').length, 1);
  assert.equal(s.resolves.length, 0, 'a recording made here never goes to a chat');
  await until(() => s.$('#card .nq-report-feedback'));

  block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  const again = s.report.host.querySelector('.slot-asset-report-compose');
  again.querySelector('.nq-report-mic').click();
  await flush();
  again.querySelector('.next-voice-cancel').click();
  await flush();
  assert.equal(again.querySelector('.slot-asset-report-comment-input').hidden, false);
  assert.equal(again.querySelector('.next-voice-panel').hidden, true);
});

test('a failed comment recording returns the field with the error and adds nothing', async t => {
  const voice = dictation({ fail: true });
  const s = setup(t, { voice });
  await openReport(s);
  block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  const compose = s.report.host.querySelector('.slot-asset-report-compose');
  compose.querySelector('.nq-report-mic').click();
  await flush();
  compose.querySelector('.slot-asset-report-comment-submit').click();
  voice.finish();
  await flush();
  assert.equal(compose.querySelector('.slot-asset-report-comment-input').hidden, false);
  assert.equal(compose.parentElement.querySelector('.nq-report-comment-error').textContent, 'no speech');
  assert.equal(s.backend.log.some(([name]) => name === 'assetCommentAdd'), false);
});

// ---------------------------------------------------------------- the lane, voice answers, the fallback
test('the card in a lane draws and answers the same', async t => {
  const inventory = { lanes: [{ lane_id: 'lane-a', title: 'Pentacle', members_total: 1, progress: { members: [{ spec_id: 'spec-a', title: 'Spec A' }] } }] };
  const s = setup(t, { item: notice({ question: { spec_id: 'spec-a' } }), inventory });
  s.control.mountCards(s.document.getElementById('lane'), { level: 'spec', specId: 'spec-a' });
  await flush();
  const lane = s.document.getElementById('lane');
  assert.equal(lane.querySelector('.nq-kind').textContent, 'REVIEW · REPORT');
  assert.ok(lane.querySelector('.nq-report-tile'));
  lane.querySelector('.nq-report-accept').click();
  await flush();
  assert.deepEqual(s.resolves[0][2], { selections: ['accept'], submit: true });
});

test('the report card is not offered to voice answers', () => {
  const item = notice();
  const page = { source: 'durable', key: 'k', notification: item };
  assert.equal(isVoiceEligible(page), false);
  const plainReview = notice();
  delete plainReview.question.card;
  assert.equal(isVoiceEligible({ ...page, notification: plainReview }), true);
});

test('a card the reader refuses is drawn with today\'s form and stays answerable', async t => {
  const item = notice();
  delete item.question.card.report.revision;
  const s = setup(t, { item });
  assert.equal(s.$('#card .nq-form'), null);
  assert.equal(s.$('#card .next-question-prompt').textContent, CARD.body);
  s.$$('#card .next-question-option')[0].click();
  s.$('#card .next-question-send').click();
  await flush();
  assert.deepEqual(s.resolves[0][2], { selections: ['accept'], submit: true });
});

// ---------------------------------------------------------------- final QA repairs (report 6f2e9a5b)
// B2: a recording made in the comment box ends when the box shuts or moves, and never lands on another part.
for (const [how, shut] of [
  ['Escape', s => s.report.host.querySelector('.slot-asset-report').dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))],
  ['a press elsewhere', s => block(s, 'b1').querySelector('p, .slot-asset-report-block-body, *').click()],
]) {
  test(`${how} during a comment recording throws the recording away, and the next box sends only what is typed`, async t => {
    const voice = dictation({ text: 'said for b2' });
    const s = setup(t, { voice });
    await openReport(s);
    block(s, 'b2').querySelector('.slot-asset-report-comment-pin').click();
    s.report.host.querySelector('.slot-asset-report-compose .nq-report-mic').click();
    await flush();
    assert.deepEqual(voice.log, ['start']);
    shut(s);
    await flush();
    assert.ok(voice.log.includes('cancel'), `the recording is cancelled: ${JSON.stringify(voice.log)}`);
    block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click();
    await flush();
    const compose = s.report.host.querySelector('.slot-asset-report-compose');
    assert.equal(compose.querySelector('.slot-asset-report-comment-input').hidden, false, 'the field shows');
    assert.equal(compose.classList.contains('is-recording'), false, 'nothing is recording');
    s.type(compose.querySelector('.slot-asset-report-comment-input'), 'typed for b1');
    compose.querySelector('.slot-asset-report-comment-submit').click();
    await until(() => s.backend.log.some(([name]) => name === 'assetCommentAdd'));
    const added = s.backend.log.filter(([name]) => name === 'assetCommentAdd').map(([, args]) => [args.block_id, args.body]);
    assert.deepEqual(added, [['b1', 'typed for b1']]);
    assert.equal(voice.log.includes('stop'), false, 'what was said for b2 is never sent');
  });
}

// M1: a comment made while the reason box is open closes it; the answer becomes Submit feedback.
test('a comment added while the reason box is open closes the box, and Reject cannot be sent with a comment', async t => {
  const s = setup(t);
  await openReport(s);
  s.$('#card .nq-report-reject').click();
  s.type(s.$('#card .nq-reject-text'), 'no');
  block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  s.type(s.report.host.querySelector('.slot-asset-report-comment-input'), 'a comment');
  s.report.host.querySelector('.slot-asset-report-comment-submit').click();
  await until(() => s.backend.log.some(([name]) => name === 'assetCommentAdd'));
  await until(() => s.$('#card .nq-report-feedback'));
  assert.equal(s.$('#card .nq-reject').hidden, true, 'the reason box is closed');
  assert.equal(s.$('#card .nq-footer-main').hidden, false);
  assert.deepEqual(footerLabels(s), ['Submit feedback1']);
  s.$('#card .nq-reject-send').click();
  await flush();
  assert.deepEqual(s.resolves, [], 'nothing was rejected');
});

// M9: Reject and Accept wait for the count, and a frame that arrives during a read is counted.
test('Reject and Accept wait until the comments are counted, and a comment frame during a read is not lost', async t => {
  const s = setup(t);
  await openReport(s);
  assert.equal(s.$('#card .nq-report-accept').disabled, false, 'counted: Accept is ready');
  // A fresh card whose first comment read is held: a comment is made elsewhere while it is held.
  const held = setup(t, { holdComments: true });
  assert.deepEqual(footerLabels(held), ['Submit']);
  assert.equal(held.$('#card .nq-report-submit').disabled, true, 'no decision before the first report read');
  held.backend.state.comments.push(comment('c-elsewhere', 'b1', 'made on another device'));
  held.control.assetFrame({ type: 'asset.update', session_key: { host: 'fixture', session_name: 'v2-fixture01', stream_id: STREAM }, asset_id: ASSET, revision: 1 });
  held.backend.releaseComments();
  await until(() => held.$('#card .nq-report-feedback'));
  assert.deepEqual(footerLabels(held), ['Submit feedback1']);
});

const frameFor = revision => ({ type: 'asset.update', session_key: { host: 'fixture', session_name: 'v2-fixture01', stream_id: STREAM }, asset_id: ASSET, revision });

test('a comment saved whose recount fails keeps the decision disabled with the error and a Retry', async t => {
  const s = setup(t);
  await openReport(s);
  s.backend.state.commentsFail = true;
  block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  s.type(s.report.host.querySelector('.slot-asset-report-comment-input'), 'Tuesday was the 8th.');
  s.report.host.querySelector('.slot-asset-report-comment-submit').click();
  await until(() => !s.$('#card .nq-report-error').hidden);
  assert.equal(s.$('#card .nq-report-error-text').textContent, 'The comments on the report could not be read.');
  for (const control of s.$$('#card .nq-footer-main button')) {
    assert.equal(control.disabled, true, control.textContent);
    control.dispatchEvent(new s.window.MouseEvent('click', { bubbles: true }));
  }
  await flush();
  assert.equal(s.resolves.length, 0, 'nothing is answered on a count that could not be read');
  s.backend.state.commentsFail = false;
  s.$('#card .nq-report-retry').click();
  await until(() => s.$('#card .nq-report-error').hidden);
  assert.equal(s.$('#card .nq-report-feedback .nq-count').textContent, '1');
});

test('after a failed re-read of the report, only a report that reads again clears the error', async t => {
  const s = setup(t);
  await openReport(s);
  s.backend.state.assetFails = true;
  s.control.assetFrame(frameFor(2));
  await until(() => !s.$('#card .nq-report-error').hidden);
  assert.equal(s.$('#card .nq-report-error-text').textContent, 'The report could not be read.');
  const reads = () => s.backend.log.filter(([name]) => name === 'assetGet').length;
  const before = reads();
  s.control.assetFrame(frameFor(1));
  await until(() => reads() === before + 1);
  await flush(20);
  assert.equal(s.$('#card .nq-report-error').hidden, false, 'a comment change reads the report again, and it still fails');
  assert.equal(s.$('#card .nq-report-accept').disabled, true);
  s.backend.state.assetFails = false;
  s.$('#card .nq-report-tile').click();
  await until(() => s.$('#card .nq-report-error').hidden);
  assert.equal(s.$('#card .nq-report-accept').disabled, false, 'opening the report reads it again');
});

test('a count that fails while a spoken Reject is transcribed sends nothing and keeps what was said', async t => {
  const voice = dictation();
  const s = setup(t, { voice });
  await flush();
  s.$('#card .nq-report-reject').click();
  s.$('#card .nq-reject .nq-mic').click();
  await flush();
  s.$('#card .nq-reject-send').click();
  await flush();
  s.backend.state.commentsFail = true;
  s.control.assetFrame(frameFor(1));
  await until(() => !s.$('#card .nq-report-error').hidden);
  voice.finish();
  await flush(20);
  assert.equal(s.resolves.length, 0, 'no reject is sent while the count cannot be read');
  assert.equal(s.$('#card .nq-reject-text').value, 'the dates are wrong', 'what was said stays in the box');
  assert.equal(s.$('#card .nq-reject-send').disabled, true);
});

test('a report that could not be read stays failed through a comment recount that fails and then recovers', async t => {
  const s = setup(t);
  await openReport(s);
  s.backend.state.assetFails = true;
  s.control.assetFrame(frameFor(2));
  await until(() => !s.$('#card .nq-report-error').hidden);
  const comment = async (blockId, body) => {
    block(s, blockId).querySelector('.slot-asset-report-comment-pin').click();
    s.type(s.report.host.querySelector('.slot-asset-report-comment-input'), body);
    s.report.host.querySelector('.slot-asset-report-comment-submit').click();
    await flush(20);
  };
  s.backend.state.commentsFail = true;
  await comment('b1', 'Tuesday was the 8th.');
  s.backend.state.commentsFail = false;
  await comment('b2', 'And the 9th.');
  await until(() => s.$('#card .nq-report-feedback'));
  assert.equal(s.$('#card .nq-report-error').hidden, false, 'the report itself has still not been read again');
  assert.equal(s.$('#card .nq-report-error-text').textContent, 'The report could not be read.');
  const submit = s.$('#card .nq-report-feedback');
  assert.equal(submit.disabled, true);
  submit.dispatchEvent(new s.window.MouseEvent('click', { bubbles: true }));
  await flush();
  assert.equal(s.resolves.length, 0, 'no feedback is sent without a report that was read');
  s.backend.state.assetFails = false;
  s.$('#card .nq-report-retry').click();
  await until(() => s.$('#card .nq-report-error').hidden);
  assert.equal(s.$('#card .nq-report-feedback').disabled, false);
});

test('Validation C: each projected version 1 document draws alone in each viewer', async t => {
  const directory = path.join(path.dirname(FIXTURE), 'reports');
  const files = fs.readdirSync(directory).filter(name => name.endsWith('.v1.json'));
  assert.equal(files.length, 17);
  for (const file of files) {
    const body = fs.readFileSync(path.join(directory, file), 'utf8');
    const report = JSON.parse(body);
    assert.equal(report.schema_version, 1);
    for (const viewer of ['card', 'desktop']) {
      await t.test(viewer + ' ' + file, async t => {
        let view;
        if (viewer === 'card') {
          const s = setup(t, { body, projected: true });
          s.$('.nq-report-tile').click();
          await flush();
          view = s.report.host.querySelector('.slot-asset-report.is-card');
          assert.deepEqual(footerLabels(s), ['Reject', 'Accept']);
        } else {
          const { window } = new JSDOM();
          t.after(() => window.close());
          view = renderAsset(window.document, 'report', body, {
            classPrefix: 'slot-asset', asset: { asset_key: file, asset_id: file },
          });
          window.document.body.append(view);
        }
        assert.ok(view);
        assert.equal(view.querySelector('.slot-asset-report-banner, .slot-asset-report-placeholder, .slot-asset-raw-json-fallback'), null);
        const sections = [...view.querySelectorAll('.slot-asset-report-section')];
        assert.deepEqual(sections.map(s => s.id), report.sections.map(s => s.id));
        for (const [i, section] of report.sections.entries()) {
          const blocks = [...sections[i].querySelectorAll('.slot-asset-report-block')];
          assert.deepEqual(blocks.map(b => b.dataset.blockId), section.blocks.map(b => b.id));
          for (const [j, block] of section.blocks.entries()) {
            if (block.type === 'table') assert.equal(blocks[j].querySelectorAll('tbody tr').length, block.rows.length);
          }
        }
      });
    }
  }
});

test('21, 33: removing a version 1 report leaves the open viewer and disables both decisions', async t => {
  const s = setup(t);
  await openReport(s);
  await flush();
  const original = block(s, 'b1');
  s.control.assetFrame({ type: 'asset.removed', session_key: { stream_id: STREAM }, asset_id: ASSET });
  await flush();
  assert.equal(block(s, 'b1'), original);
  assert.deepEqual(footerLabels(s), ['Reject', 'Accept']);
  assert.ok(s.$('.nq-report-reject').disabled && s.$('.nq-report-accept').disabled);
});

for (const [name, body] of [['malformed JSON', '{broken'], ['unknown schema', JSON.stringify({ ...REPORT, schema_version: 9 })]]) {
  test('21, 33: ' + name + ' keeps the legacy viewer fallback and answer controls', async t => {
    const s = setup(t, { body });
    s.$('.nq-report-tile').click();
    await flush();
    if (name === 'malformed JSON') assert.equal(s.$('.slot-asset-raw-json-fallback pre').textContent, body);
    else assert.match(s.$('.slot-asset-report-banner').textContent, /schema 9/);
    assert.deepEqual(footerLabels(s), ['Reject', 'Accept']);
    assert.equal(s.$('.nq-report-reject').disabled, false);
    s.$('.nq-report-accept').click();
    await flush();
    assert.deepEqual(s.resolves[0][2], { selections: ['accept'], submit: true });
  });
}
