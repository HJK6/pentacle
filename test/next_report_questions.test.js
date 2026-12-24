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
const { mountChat } = require('../renderer/next/chat');
const { claimCapture, mountComposer, releaseCaptureOwner } = require('../renderer/next/composer');
const { mountLanesCard } = require('../renderer/next/lanes');
const { deferred, fakeDictation, handClock, setHidden } = require('./helpers/fake_microphone');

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
  const controller = {
    supported: () => true,
    start: async () => { log.push('start'); },
    stop: () => { log.push('stop'); return new Promise((resolve, reject) => { resolveStop = () => (fail ? reject(new Error('no speech')) : resolve(text)); }); },
    cancel: async () => { log.push('cancel'); },
    poll: () => ({ level: 0.5, durationMs: 1500 }),
    finish: () => resolveStop(),
    take: () => controller,
    log,
  };
  return controller;
}

function setup(t, { comments, voice = { supported: () => false }, assetFails, commentsFail, holdComments, item = notice(), more = [], inventory, laneReads, body, projected, prepare } = {}) {
  const dom = new JSDOM('<!doctype html><html><body><div id="card"></div><div id="lane"></div></body></html>', { url: 'https://example.test/' });
  const { document, window } = dom.window;
  const backend = daemon({ comments, assetFails, commentsFail, holdComments, body, projected });
  prepare?.(backend);
  const resolves = [];
  const report = seat(document);
  const control = createQuestions({
    document, notifications: [item, ...more], receiptMs: 2 * receiptTimeout, storage: null, dictation: voice, report, inventory, laneReads,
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

// ---------------------------------------------------------------- a hidden page records and answers nothing
const rejectBox = { async open(s) { await flush(); s.$('#card .nq-report-reject').click(); },
  field: s => s.$('#card .nq-reject-text'), mic: s => s.$('#card .nq-reject .nq-mic'), send: s => s.$('#card .nq-reject-send'),
  shut: s => s.$('#card .nq-reject-cancel').click(), error: s => s.$('#card .nq-reject .nq-feedback-error'),
  hidden: s => s.$('#card .nq-reject .nq-fb').hidden, sent: s => s.resolves.map(call => call[2].custom_text) };
const inReport = (s, selector) => s.report.host.querySelector(selector);
const commentBox = { async open(s) { await openReport(s); block(s, 'b2').querySelector('.slot-asset-report-comment-pin').click(); },
  field: s => inReport(s, '.slot-asset-report-comment-input'), mic: s => inReport(s, '.nq-report-mic'),
  send: s => inReport(s, '.slot-asset-report-comment-submit'),
  shut: s => inReport(s, '.slot-asset-report').dispatchEvent(new s.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })),
  error: s => inReport(s, '.nq-report-comment-error'), hidden: s => inReport(s, '.slot-asset-report-comment-input').hidden,
  sent: s => s.backend.log.filter(([name]) => name === 'assetCommentAdd').map(([, args]) => args.body) };

for (const [name, box] of [['the reason box', rejectBox], ['the comment box', commentBox]]) {
  const begin = async (t, prepare = () => {}) => {
    const voice = fakeDictation(), s = setup(t, { voice });
    voice.watch(s.document); prepare(voice);
    await box.open(s);
    s.type(box.field(s), 'typed first');
    box.mic(s).click(); await flush();
    return { s, voice };
  };

  test(`${name}: a recording does not start in a hidden page`, async t => {
    const held = deferred();
    const { s, voice } = await begin(t, v => { v.microphone.media.resume = held; });
    setHidden(s.document, true); await flush();
    assert.equal(voice.microphone.opened[0].stopped, true);
    held.resolve(); setHidden(s.document, false); await flush();
    assert.deepEqual(voice.microphone.recorders, []);
    assert.deepEqual([box.hidden(s), box.field(s).value, box.error(s).textContent],
      [false, 'typed first', 'Recording did not start because the page was hidden.']);
    assert.deepEqual(box.sent(s), []); assert.equal(voice.listeners(), 0);
  });

  test(`${name}: hiding the page keeps the words behind the typed text until they are sent`, async t => {
    const { s, voice } = await begin(t);
    setHidden(s.document, true); await flush();
    assert.equal(voice.microphone.opened[0].stopped, true);
    voice.say('said aloud'); await flush();
    setHidden(s.document, false); await flush();
    assert.deepEqual([box.hidden(s), box.field(s).value, box.error(s).textContent],
      [false, 'typed first\nsaid aloud', '']);
    assert.deepEqual(box.sent(s), []); assert.equal(voice.listeners(), 0);
    assert.equal(box.send(s).disabled, false);
    box.send(s).click(); await until(() => box.sent(s).length);
    assert.deepEqual(box.sent(s), ['typed first\nsaid aloud']);
  });

  test(`${name}: closed before the words are there, they are dropped`, async t => {
    const { s, voice } = await begin(t);
    setHidden(s.document, true); await flush();
    box.shut(s); await flush();
    voice.say('said aloud'); await flush();
    setHidden(s.document, false);
    await box.open(s);
    assert.doesNotMatch(box.field(s).value, /said aloud/);
    assert.deepEqual(box.sent(s), []);
  });

  test(`${name}: Send pressed before the page is hidden still sends once`, async t => {
    const { s, voice } = await begin(t);
    box.send(s).click(); setHidden(s.document, true); await flush();
    voice.say('said aloud'); await until(() => box.sent(s).length); await flush();
    assert.deepEqual(box.sent(s), ['typed first\nsaid aloud']);
  });
}

// ---------------------------------------------------------------- two boxes side by side
// The reason box records; the comment box is open beside it.
async function pair(t, during) {
  const voice = fakeDictation(), s = setup(t, { voice });
  voice.watch(s.document);
  await rejectBox.open(s);
  s.type(rejectBox.field(s), 'why');
  rejectBox.mic(s).click(); await flush();
  assert.equal(voice.recording, true);
  if (during === 'transcription') { setHidden(s.document, true); await flush(); setHidden(s.document, false); await flush(); assert.equal(voice.transcribing(), 1); }
  await commentBox.open(s);
  s.type(commentBox.field(s), 'note');
  assert.equal(commentBox.mic(s).disabled || commentBox.mic(s).hidden, false);
  return { s, voice };
}

test('two boxes: the second microphone ends the first recording, which keeps its typed text', async t => {
  const { s, voice } = await pair(t, 'recording');
  commentBox.mic(s).click(); await flush();
  assert.deepEqual([rejectBox.hidden(s), rejectBox.field(s).value, rejectBox.error(s).textContent], [false, 'why', '']);
  assert.equal(commentBox.hidden(s), true);
  assert.deepEqual(voice.microphone.opened.map(track => track.open), [false, true]);
  assert.equal(voice.listeners(), 1);
  setHidden(s.document, true); await flush(); setHidden(s.document, false);
  assert.equal(voice.transcribing(), 1, 'the first recording was thrown away');
  voice.say('reason'); await flush();
  assert.deepEqual([rejectBox.field(s).value, commentBox.field(s).value], ['why', 'note\nreason']);
  assert.deepEqual([rejectBox.sent(s), commentBox.sent(s)], [[], []]);
});

test('two boxes: words on their way reach their own box while another one records', async t => {
  const { s, voice } = await pair(t, 'transcription');
  commentBox.mic(s).click(); await flush();
  assert.equal(commentBox.hidden(s), true); assert.equal(voice.recording, true);
  setHidden(s.document, true); await flush(); setHidden(s.document, false);
  assert.equal(voice.transcribing(), 2);
  voice.say('reason'); await flush();
  assert.deepEqual([rejectBox.hidden(s), rejectBox.field(s).value, commentBox.field(s).value], [false, 'why\nreason', 'note']);
  voice.say('said'); await flush();
  assert.deepEqual([rejectBox.field(s).value, commentBox.field(s).value], ['why\nreason', 'note\nsaid']);
  assert.deepEqual([rejectBox.sent(s), commentBox.sent(s)], [[], []]);
});

test('two boxes: closing one box leaves the recording of the other alone', async t => {
  const { s, voice } = await pair(t, 'recording');
  commentBox.mic(s).click(); await flush();
  rejectBox.shut(s); await flush();
  assert.equal(voice.recording, true);
  commentBox.send(s).click(); await flush();
  voice.say('said'); await until(() => commentBox.sent(s).length);
  assert.deepEqual(commentBox.sent(s), ['note\nsaid']);
});

test('two boxes: a message box that records during the transcription leaves the words to the first box', async t => {
  const { s, voice } = await pair(t, 'transcription');
  let stopped = 0;
  const owner = { stopForHandoff: async () => { stopped += 1; } };
  await claimCapture(owner); await flush();
  voice.say('reason'); await flush();
  assert.equal(rejectBox.field(s).value, 'why\nreason');
  assert.equal(stopped, 0, 'the message box goes on recording');
  releaseCaptureOwner(owner);
});

test('two boxes: a message box that takes the microphone frees the other box', async t => {
  const { s, voice } = await pair(t, 'recording');
  const owner = { stopForHandoff: async () => {} };
  await claimCapture(owner); await flush();
  assert.deepEqual([rejectBox.hidden(s), rejectBox.field(s).value, voice.recording], [false, 'why', false]);
  releaseCaptureOwner(owner);
  commentBox.mic(s).click(); await flush();
  assert.equal(voice.recording, true); assert.equal(commentBox.hidden(s), true);
});

test('two boxes: the one that still waits for the message box comes back when the other one is tapped', async t => {
  const voice = fakeDictation(), s = setup(t, { voice }), closed = deferred();
  voice.watch(s.document);
  await claimCapture({ stopForHandoff: () => closed.promise });
  await rejectBox.open(s);
  s.type(rejectBox.field(s), 'why');
  rejectBox.mic(s).click(); await flush();
  await commentBox.open(s);
  commentBox.mic(s).click(); await flush();
  assert.deepEqual([rejectBox.hidden(s), commentBox.hidden(s), voice.microphone.opened.length], [true, true, 0]);
  closed.resolve(); await flush();
  assert.deepEqual([rejectBox.hidden(s), rejectBox.field(s).value, rejectBox.error(s).textContent], [false, 'why', '']);
  assert.deepEqual([commentBox.hidden(s), voice.recording, voice.microphone.opened.length], [true, true, 1]);
  assert.equal(voice.listeners(), 1);
});

// A message box that waits for the microphone, and a question box that is tapped again meanwhile.
test('a message box still waiting for the microphone gives way to a box tapped after it', async t => {
  const voice = fakeDictation(), s = setup(t, { voice });
  voice.watch(s.document);
  const host = s.document.createElement('div'); s.document.body.appendChild(host);
  const env = { ...voice.microphone.env, setInterval, clearInterval };
  const chat = mountComposer({ host, streamId: 'fixture:v2-lead', env, cc: {}, chatStore: { sendTurn() {}, getState: () => ({ sessions: [{ stream_id: 'fixture:v2-lead', session_kind: 'agent' }] }) } });
  const close = deferred();
  try {
    await rejectBox.open(s);
    rejectBox.mic(s).click(); await flush();
    assert.equal(voice.recording, true);
    const { resumes, recorders, opened } = voice.microphone;
    let closing = false;
    resumes[0].close = async () => { closing = true; await close.promise; };
    host.querySelector('[data-next-mic]').click(); await flush();
    assert.ok(closing); assert.equal(chat.snapshot().voicePhase, 'idle');
    const mic = rejectBox.mic(s);
    assert.ok(!mic.disabled && !mic.closest('[hidden]'));
    mic.click(); await flush();
    close.resolve(); await flush();
    assert.ok(recorders.filter(recorder => recorder.state === 'recording').length <= 1);
    assert.deepEqual(opened.map(track => track.open), [false, true]);
    assert.deepEqual([chat.snapshot().voicePhase, rejectBox.hidden(s)], ['idle', true], 'the box tapped last records');
  } finally { close.resolve(); await flush(); await chat.dispose(); }
});

// ---------------------------------------------------------------- a comment is spoken for one comment box
for (const step of ['hide', 'send']) test(`editing an older comment of the same part while a spoken one is on its way (${step})`, async t => {
  const voice = fakeDictation(), s = setup(t, { voice, comments: [comment('previous', 'b2', 'Already posted')] });
  voice.watch(s.document);
  await commentBox.open(s); await flush();
  s.type(commentBox.field(s), 'New comment');
  commentBox.mic(s).click(); await flush();
  assert.ok(voice.recording);
  if (step === 'hide') { setHidden(s.document, true); await flush(); setHidden(s.document, false); }
  else { commentBox.send(s).click(); await flush(); }
  assert.equal(voice.transcribing(), 1);
  const edit = inReport(s, '.slot-asset-report-comment-card [aria-label="Edit"]');
  assert.ok(edit && !edit.disabled && !edit.closest('[hidden]'));
  edit.click(); await flush();
  assert.equal(commentBox.field(s).value, 'Already posted');
  voice.say('words for new comment'); await flush();
  assert.equal(commentBox.field(s)?.value, 'Already posted', 'the edit box stays as it is');
  assert.deepEqual(commentBox.sent(s), step === 'send' ? ['New comment\nwords for new comment'] : []);
});

test('a recording ends when an older comment of the same part is opened for editing', async t => {
  const voice = fakeDictation(), s = setup(t, { voice, comments: [comment('previous', 'b2', 'Already posted')] });
  voice.watch(s.document);
  await commentBox.open(s); await flush();
  commentBox.mic(s).click(); await flush();
  inReport(s, '.slot-asset-report-comment-card [aria-label="Edit"]').click(); await flush();
  assert.deepEqual([voice.recording, commentBox.hidden(s), commentBox.field(s).value], [false, false, 'Already posted']);
  commentBox.mic(s).click(); await flush();
  setHidden(s.document, true); await flush(); voice.say('and more'); await flush(); setHidden(s.document, false);
  assert.equal(commentBox.field(s).value, 'Already posted\nand more');
});

for (const meanwhile of ['nothing', 'another edit', 'a new comment']) test(`Save while speaking in an edit box changes exactly that comment (meanwhile opened: ${meanwhile})`, async t => {
  const voice = fakeDictation(), s = setup(t, { voice, comments: [comment('first', 'b2', 'First'), comment('second', 'b2', 'Second')] });
  voice.watch(s.document);
  const edit = at => s.report.host.querySelectorAll('.slot-asset-report-comment-card [aria-label="Edit"]')[at].click();
  const edits = () => s.backend.log.filter(([name]) => name === 'assetCommentEdit').map(([, args]) => [args.comment_id, args.body]);
  await commentBox.open(s); await flush();
  edit(0); await flush();
  commentBox.mic(s).click(); await flush();
  commentBox.send(s).click(); await flush();
  assert.equal(voice.transcribing(), 1);
  if (meanwhile === 'another edit') edit(1);
  if (meanwhile === 'a new comment') { block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click(); s.type(commentBox.field(s), 'typed'); }
  await flush();
  voice.say('and more'); await flush();
  assert.deepEqual([edits(), commentBox.sent(s)], [[['first', 'First\nand more']], []]);
  if (meanwhile === 'nothing') { assert.equal(commentBox.field(s), null, 'its box closes'); return; }
  commentBox.send(s).click(); await flush();
  assert.deepEqual([edits().slice(1), commentBox.sent(s)], meanwhile === 'another edit' ? [[['second', 'Second']], []] : [[], ['typed']]);
});

// The save of a typed comment is held; `gate` ends it.
function heldSave(s, gate) {
  const put = s.backend.cc.assetCommentAdd;
  s.backend.cc.assetCommentAdd = async args => { gate.started = true; await gate.promise; return put(args); };
}
for (const result of ['success', 'failure']) test(`the late save of a closed report leaves the new recording and its words alone (${result})`, async t => {
  const gate = deferred(), voice = fakeDictation(), s = setup(t, { voice, prepare: backend => heldSave({ backend }, gate) });
  voice.watch(s.document);
  await commentBox.open(s); await flush();
  s.type(commentBox.field(s), 'previous typed comment');
  commentBox.send(s).click(); await flush();
  assert.equal(gate.started, true);
  s.report.close(); s.control.reportClosed();
  await openReport(s); await flush();
  block(s, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  s.type(commentBox.field(s), 'new draft');
  commentBox.mic(s).click(); await flush();
  assert.equal(voice.recording, true); assert.equal(commentBox.hidden(s), true);
  if (result === 'success') gate.resolve(); else gate.reject(new Error('save failed'));
  await flush();
  assert.equal(voice.recording, true); assert.equal(commentBox.hidden(s), true);
  setHidden(s.document, true); await flush();
  if (voice.transcribing()) voice.say('new words');
  await flush();
  assert.equal(commentBox.field(s)?.value, 'new draft\nnew words');
});

for (const which of ['new', 'edited']) test(`the late save of a typed comment closes only its own box (${which})`, async t => {
  const gate = deferred(), voice = fakeDictation();
  const s = setup(t, { voice, comments: [comment('first', 'b2', 'First'), comment('second', 'b2', 'Second')], prepare: backend => {
    heldSave({ backend }, gate);
    const edit = backend.cc.assetCommentEdit;
    backend.cc.assetCommentEdit = async args => { await gate.promise; return edit(args); };
  } });
  const edit = at => s.report.host.querySelectorAll('.slot-asset-report-comment-card [aria-label="Edit"]')[at].click();
  await commentBox.open(s); await flush();
  if (which === 'edited') edit(0); else s.type(commentBox.field(s), 'typed');
  commentBox.send(s).click(); await flush();
  edit(1); await flush();
  gate.resolve(); await flush();
  assert.equal(commentBox.field(s)?.value, 'Second');
});

// ---------------------------------------------------------------- a version 1 report that goes away with its comment box
const paneGoes = {
  'its pane is closed': s => { s.report.close(); s.control.reportClosed(); },
  'it is opened anew': s => s.$('#card .nq-report-tile').click(),
  'it is published again': s => s.control.assetFrame({ type: 'asset.update', session_key: { stream_id: STREAM }, asset_id: ASSET, revision: 2 }),
};
for (const [how, go] of Object.entries(paneGoes)) for (const phase of ['starting', 'recording']) {
  test(`an old report's comment is dropped when ${how} (${phase})`, async t => {
    const voice = fakeDictation(), s = setup(t, { voice }), held = deferred(), clock = handClock(t, s.window);
    voice.watch(s.document);
    await commentBox.open(s);
    if (phase === 'starting') voice.microphone.media.open = held;
    commentBox.mic(s).click(); await flush();
    go(s); await flush();
    clock.pass(1900); held.resolve(); await flush();
    assert.deepEqual([voice.recording, voice.microphone.opened[0].open, voice.listeners(), clock.timers.size], [false, false, 0, 0]);
    voice.microphone.media.open = null;
    await rejectBox.open(s);
    rejectBox.mic(s).click(); await flush();
    rejectBox.send(s).click(); await flush();
    voice.say('reason'); await flush();
    assert.deepEqual([rejectBox.sent(s), commentBox.sent(s)], [['reason'], []]);
  });
}

test('an open old report stays through a new list of sessions', async t => {
  const s = setup(t);
  await openReport(s);
  const shown = block(s, 'b1');
  s.control.update({ sessions: [] }); await flush();
  assert.equal(block(s, 'b1'), shown);
});

test('a comment microphone tapped twice while the microphone opens, then the page hidden and the report closed', async t => {
  const voice = fakeDictation(), s = setup(t, { voice });
  voice.watch(s.document);
  await commentBox.open(s);
  s.type(commentBox.field(s), 'note');
  const mic = commentBox.mic(s), held = voice.microphone.media.open = deferred();
  s.control.update({ sessions: [] }); await flush();
  assert.equal(commentBox.mic(s), mic);
  mic.click(); await flush();
  assert.equal(voice.microphone.opened.length, 1);
  mic.click(); await flush(); held.resolve(); await flush();
  setHidden(s.document, true); await flush();
  if (voice.transcribing()) voice.say('words');
  await flush();
  setHidden(s.document, false);
  assert.equal(commentBox.field(s).value, 'note\nwords');
  s.report.close(); s.control.reportClosed(); await flush();
  await rejectBox.open(s); rejectBox.mic(s).click(); await flush();
  assert.equal(voice.microphone.opened[0].stopped, true);
  assert.equal(voice.microphone.opened.length, 2);
});

test('a comment sent twice, or before its microphone is open, is sent once', async t => {
  const voice = fakeDictation(), s = setup(t, { voice }), held = voice.microphone.media.open = deferred();
  voice.watch(s.document);
  await commentBox.open(s);
  commentBox.mic(s).click(); await flush();
  commentBox.send(s).click(); await flush();
  held.resolve(); await flush();
  assert.equal(voice.recording, true, 'Send before the microphone is open changes nothing');
  commentBox.send(s).click(); commentBox.send(s).click(); await flush();
  assert.equal(voice.transcribing(), 1);
  voice.say('said'); await until(() => commentBox.sent(s).length); await flush();
  assert.deepEqual(commentBox.sent(s), ['said']);
});

// ---------------------------------------------------------------- cards in a lane, on a spec's page and in a thread's chat
const laneCard = Object.fromEntries(Object.entries({ mic: '.nq-reject .nq-mic', field: '.nq-reject-text', panel: '.nq-reject .nq-voice-panel', send: '.nq-reject-send', open: '.nq-report-reject' })
  .map(([name, selector]) => [name, s => s.$(`#lane ${selector}`)]));
const placed = (id, noticeId) => ({ ...notice({ question: { question_id: id, spec_id: 'spec-a' } }), notification_id: noticeId });

// One lane whose member is known only from its detail read, on the real lanes page, or the chat of one thread.
async function placedCard(t, place, prepare) {
  const voice = fakeDictation(), listeners = new Set();
  let revision = 'rev-a', read = { status: 'held' };
  const lane = () => ({ lane_id: 'lane-a', title: 'Lane', detail_revision: revision, goals: [], goals_total: 0, members: [], members_total: 1, progress: { members: [], members_total: 1 } });
  const inventory = () => ({ lanes: [lane()], truncated: false, counts: { open: 1 } });
  const members = [{ spec_id: 'spec-a', title: 'Spec A', status: 'ready_for_dev' }];
  const reads = {
    getRead: (id, kind) => (kind !== 'members' ? { status: 'idle', reply: null } : read.status !== 'held' ? { ...read, reply: null }
      : { status: 'held', detailRevision: revision, reply: { lane: { lane_id: 'lane-a' }, projection: { lane_id: 'lane-a', goals: [], members, members_total: 1 }, members, members_total: 1, detail_revision: revision } }),
    requestMembers() {}, requestGoals() {},
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
  };
  const s = setup(t, { voice, prepare, item: placed('q-report', 'notice-report'), more: [placed('q-next', 'notice-next')], inventory: inventory(), laneReads: reads });
  voice.watch(s.document);
  s.control.showQuestion('q-next');
  const host = s.document.getElementById('lane');
  const settle = async () => { await flush(); await new Promise(resolve => setTimeout(resolve, 5)); await flush(); };
  const page = { s, voice, settle };
  if (place === 'thread chat') {
    const inner = host.appendChild(s.document.createElement('div')), chat = mountChat(inner);
    t.after(() => chat.destroy());
    const target = (id, notificationId) => ({ id, notificationId, revisionId: null });
    const show = questions => chat.setQuestions(s.control, { threadId: 'thread-a', questions, verify: async () => true });
    const both = () => [target('q-report', 'notice-report'), target('q-next', 'notice-next')];
    show(both());
    Object.assign(page, { leave: () => chat.clearQuestions(), next: () => chat.openQuestion('q-next'), back: () => show(both()),
      redraw() { show(both()); s.control.update({}); }, lose: () => show(both().slice(1)),
      // The thread has its own list; what a lane reads does not matter to it.
      reread() { s.control.update({ inventory: { ...inventory(), lanes: [{ ...lane(), detail_revision: 'rev-b' }] } }); }, arrive() {}, fail() {} });
  } else {
    const lanes = mountLanesCard(host, { getState: () => ({ inventory: inventory() }), reads, questions: s.control });
    // As on the page: the lanes are drawn again after the questions.
    const stop = s.control.subscribe(() => queueMicrotask(() => lanes.render()));
    t.after(() => { stop(); lanes.destroy(); });
    const open = () => (place === 'lane' ? lanes.openLane('lane-a') : lanes.openSpec({ laneId: 'lane-a', specId: 'spec-a', specTitle: 'Spec A' }));
    const context = place === 'lane' ? { level: 'lane', laneId: 'lane-a' } : { level: 'spec', specId: 'spec-a' };
    const tell = () => { for (const listener of [...listeners]) listener(); };
    open();
    Object.assign(page, { leave: () => lanes.openTarget({ laneId: 'lane-other' }), next: () => s.control.selectContextQuestion(context, 'q-next'), back: open, destroy: () => lanes.destroy(),
      redraw() { s.control.update({ inventory: inventory() }); lanes.render(); },
      // A new state of the lane: its details, and with them the question's place, are read again.
      reread() { revision = 'rev-b'; read = { status: 'loading' }; s.control.update({ inventory: inventory() }); tell(); },
      arrive() { read = { status: 'held' }; tell(); },
      fail() { read = { status: 'failed' }; tell(); } });
  }
  page.first = () => s.control.selectContextQuestion(place === 'thread chat' ? { level: 'thread', threadId: 'thread-a' } : place === 'lane' ? { level: 'lane', laneId: 'lane-a' } : { level: 'spec', specId: 'spec-a' }, 'q-report');
  await settle(); page.first(); await settle();
  assert.equal(s.$('#lane .next-question-card').dataset.questionId, 'q-report');
  laneCard.open(s).click();
  s.type(laneCard.field(s), 'why');
  return page;
}
async function speak({ s, voice, settle }, phase) {
  const held = deferred();
  if (phase === 'starting') voice.microphone.media.open = held;
  laneCard.mic(s).click(); await flush();
  if (phase === 'transcription') { setHidden(s.document, true); await settle(); setHidden(s.document, false); await settle(); assert.equal(voice.transcribing(), 1); }
  voice.microphone.media.open = null;
  return held;
}
const PLACES = ['lane', 'spec page', 'thread chat'], PHASES = ['starting', 'recording', 'transcription'];

for (const place of PLACES) for (const phase of PHASES) {
  for (const way of ['leave', 'next']) {
    test(`${place}: a recording ends when its card goes (${way}, ${phase})`, async t => {
      const page = await placedCard(t, place), { s, voice, settle } = page, clock = handClock(t, s.window);
      const held = await speak(page, phase);
      page[way](); await settle();
      clock.pass(1900); await settle();
      held.resolve(); if (phase === 'transcription') voice.say('too late');
      await settle();
      assert.equal(voice.recording, false);
      assert.deepEqual(voice.microphone.opened.map(track => track.stopped), [true]);
      assert.equal(voice.listeners(), 0);

      // Another question's box records at once, and the typed text is still there, with the words of a hidden page.
      s.$('#card .nq-report-reject').click(); s.$('#card .nq-reject .nq-mic').click(); await settle();
      assert.equal(s.$('#card .nq-reject .nq-feedback-error').textContent, ''); assert.equal(voice.recording, true);
      s.$('#card .nq-reject-cancel').click(); await settle();
      s.control.showQuestion('q-report'); await settle();
      assert.equal(s.$('#card .nq-reject-text').value, phase === 'transcription' ? 'why\ntoo late' : 'why');
      assert.equal(s.resolves.length, 0);
    });
  }

  for (const how of place === 'thread chat' ? ['redraw'] : ['redraw', 'reread']) {
    test(`${place}: a ${how} in the background keeps the recording and its words (${phase})`, async t => {
      const page = await placedCard(t, place), { s, voice, settle } = page;
      const held = await speak(page, phase);
      page[how](); await settle();
      if (how === 'reread') { assert.equal(laneCard.panel(s).hidden, false, 'the card keeps its place'); page.arrive(); await settle(); }
      assert.equal(laneCard.panel(s).hidden, false);
      held.resolve(); await settle();
      if (phase !== 'transcription') { assert.equal(voice.recording, true); setHidden(s.document, true); await settle(); setHidden(s.document, false); }
      voice.say('reason'); await settle();
      assert.equal(laneCard.field(s).value, 'why\nreason');
      assert.equal(voice.microphone.opened.length, 1); assert.equal(voice.listeners(), 0);
    });
  }
}

for (const place of PLACES) test(`${place}: a recording ends within two seconds when its page is left while a lane is being read`, async t => {
  const page = await placedCard(t, place), { s, voice, settle } = page, clock = handClock(t, s.window);
  await speak(page, 'recording');
  assert.equal(voice.recording, true);
  page.reread(); await settle();
  assert.equal(voice.recording, true);
  page.leave(); await settle();
  assert.equal(laneCard.panel(s), null);
  clock.pass(1900); await settle();
  assert.deepEqual([voice.recording, voice.microphone.opened[0].open, voice.listeners()], [false, false, 0]);
  page.arrive(); page.back(); await settle();
  assert.equal(laneCard.field(s).value, 'why'); assert.equal(voice.microphone.opened.length, 1);
});

// ---------------------------------------------------------------- a microphone is never open for long with no box showing it
const boxGoes = {
  'the seat is hidden': { go: ({ s }) => { s.$('#lane').hidden = true; }, back: ({ s }) => { s.$('#lane').hidden = false; } },
  'its page is taken out': { go(page) { page.parent = page.s.$('#lane'); page.parent.remove(); }, back: page => page.s.document.body.append(page.parent) },
  'only its style hides it': { go: ({ s }) => { s.window.Element.prototype.checkVisibility = () => false; }, back: ({ s }) => { delete s.window.Element.prototype.checkVisibility; } },
};
for (const [how, { go, back }] of Object.entries(boxGoes)) {
  for (const phase of ['starting', 'recording']) test(`a recording nobody sees ends within two seconds: ${how} (${phase})`, async t => {
    const page = await placedCard(t, 'lane'), { s, voice, settle } = page, clock = handClock(t, s.window);
    const held = await speak(page, phase);
    for (let at = 0; at < 60; at += 1) clock.pass(70);
    await settle();
    assert.equal(clock.timers.size, 1, 'a box that is shown records on');
    go(page); await settle();
    // The page looks every 70 ms; the last look before two seconds is over has ended it.
    for (let at = 0; at < 28; at += 1) clock.pass(70);
    held.resolve(); await settle();
    assert.deepEqual([voice.recording, voice.microphone.opened[0].open, voice.listeners(), clock.timers.size], [false, false, 0, 0]);
    back(page); s.control.update({}); await settle();
    assert.deepEqual([laneCard.field(s).value, laneCard.panel(s).hidden, s.resolves.length], ['why', true, 0]);
  });

  test(`a box that is gone for a moment records on: ${how}`, async t => {
    const page = await placedCard(t, 'lane'), { s, voice, settle } = page, clock = handClock(t, s.window);
    await speak(page, 'recording');
    for (let round = 0; round < 3; round += 1) {
      go(page); await settle();
      for (let at = 0; at < 20; at += 1) clock.pass(70);
      back(page); s.control.update({}); await settle();
      clock.pass(70); await settle();
    }
    assert.equal(voice.recording, true);
    assert.equal(laneCard.panel(s).hidden, false);
    setHidden(s.document, true); await settle(); voice.say('reason'); await settle();
    assert.equal(laneCard.field(s).value, 'why\nreason');
  });
}

// The card keeps its place while its lane is read again, so the recording goes on; a question that goes still ends it.
const laneReads = { 'is slow to read': page => page.reread(), 'cannot be read': page => { page.reread(); page.fail(); } };
for (const place of ['lane', 'spec page']) for (const [how, read] of Object.entries(laneReads)) {
  test(`${place}: a recording goes on while its lane ${how}`, async t => {
    const page = await placedCard(t, place), { s, voice, settle } = page, clock = handClock(t, s.window);
    await speak(page, 'recording');
    read(page); await settle();
    for (let at = 0; at < 60; at += 1) clock.pass(70);
    await settle();
    assert.deepEqual([voice.recording, laneCard.panel(s).hidden], [true, false]);
    page.arrive(); await settle(); setHidden(s.document, true); await settle(); voice.say('reason'); await settle();
    assert.equal(laneCard.field(s).value, 'why\nreason');
  });

  test(`${place}: a recording ends within two seconds when its question is answered elsewhere while its lane ${how}`, async t => {
    const page = await placedCard(t, place), { s, voice, settle } = page, clock = handClock(t, s.window);
    await speak(page, 'recording');
    read(page); await settle();
    s.control.update({ notifications: [placed('q-next', 'notice-next')] }); await settle(); clock.pass(1900); await settle();
    assert.deepEqual([voice.recording, voice.microphone.opened[0].open, voice.listeners()], [false, false, 0]);
  });
}

test('a question open in two places: both show its one recording, which runs on while one of them does', async t => {
  const page = await placedCard(t, 'lane'), { s, voice, settle } = page, clock = handClock(t, s.window);
  s.control.showQuestion('q-report'); await settle();
  await speak(page, 'recording');
  const card = selector => s.$(`#card .nq-reject ${selector}`);
  assert.deepEqual([card('.nq-voice-panel').hidden, laneCard.panel(s).hidden], [false, false]);
  page.leave(); await settle();
  clock.pass(70); clock.pass(1900); await settle();
  assert.equal(voice.recording, true);
  assert.equal(voice.microphone.opened.length, 1);
  setHidden(s.document, true); await settle(); voice.say('reason'); await settle(); setHidden(s.document, false);
  assert.equal(card('.nq-reject-text').value, 'why\nreason');
  card('.nq-mic').click(); await settle();
  card('.nq-reject-cancel').click(); await settle();
  assert.equal(voice.recording, false);
});

test("two questions: leaving one question leaves the other question's recording alone", async t => {
  const page = await placedCard(t, 'lane'), { s, voice, settle } = page;
  await speak(page, 'recording');
  s.$('#card .nq-back').click(); await settle();
  assert.equal(voice.recording, true);
  s.control.showQuestion('q-next'); s.$('#card .nq-report-reject').click(); s.$('#card .nq-reject .nq-mic').click(); await settle();
  assert.deepEqual([laneCard.panel(s).hidden, laneCard.field(s).value], [true, 'why']);
  assert.deepEqual(voice.microphone.opened.map(track => track.open), [false, true]);
});

for (const place of ['lane', 'spec page']) test(`${place}: opening the page that is already open leaves nothing`, async t => {
  const page = await placedCard(t, place), { s, voice, settle } = page, clock = handClock(t, s.window);
  await speak(page, 'recording');
  page.back(); await settle(); clock.pass(70); clock.pass(1900); await settle();
  assert.equal(voice.recording, true);
});

const questionGoes = {
  'its question is answered elsewhere': page => page.s.control.update({ notifications: [placed('q-next', 'notice-next')] }),
  "the thread's own list loses its question": page => page.lose?.(),
  'the lanes page itself is taken away': page => page.destroy?.(),
};
for (const place of PLACES) for (const [how, go] of Object.entries(questionGoes)) {
  if ((place === 'thread chat') === (how === 'the lanes page itself is taken away') || (how.startsWith('the thread') && place !== 'thread chat')) continue;
  test(`${place}: a recording ends within two seconds when ${how}`, async t => {
    const page = await placedCard(t, place), { s, voice, settle } = page, clock = handClock(t, s.window);
    await speak(page, 'recording');
    go(page); await settle(); clock.pass(1900); await settle();
    assert.deepEqual([voice.recording, voice.microphone.opened[0].open, voice.listeners()], [false, false, 0]);
  });
}

test("a comment being recorded goes on when the card behind the report is redrawn or left", async t => {
  const page = await placedCard(t, 'lane'), { s, voice, settle } = page, clock = handClock(t, s.window);
  s.$('#lane .nq-report-tile').click(); await flush();
  block(s, 'b2').querySelector('.slot-asset-report-comment-pin').click();
  s.type(commentBox.field(s), 'note');
  commentBox.mic(s).click(); await settle();
  page.redraw(); await settle();
  assert.equal(voice.recording, true);
  page.leave(); await settle(); clock.pass(70); clock.pass(1900); await settle();
  assert.equal(voice.recording, true); assert.equal(commentBox.hidden(s), true);
  commentBox.send(s).click(); await settle();
  voice.say('said'); await flush(40);
  assert.deepEqual(commentBox.sent(s), ['note\nsaid']);
});

// ---------------------------------------------------------------- any order of taps, saves, redraws and ways out
// Three boxes (a card in a place, the Questions card, the report's comment) and a message box in one long walk per
// seed. After every step at most one track is open and a visible box shows it, or none for less than two seconds.
// Every recording is given words that name the box it was started in; they may turn up nowhere else.
const walked = new Set();
for (const place of PLACES) for (const seed of [1, 2, 3]) test(`${place}: any order leaves one recording, and its words to its box (seed ${seed})`, async t => {
  let state = seed * 7919;
  const pick = list => { state = (state * 48271) % 2147483647; return list[Math.floor(state / 2147483647 * list.length)]; };
  let pending = [], saves = [];
  const page = await placedCard(t, place, ({ cc, state: held }) => {
    // Resolved ones: a card with open comments offers no reason box.
    held.comments.push(comment('previous', 'b2', 'Already posted', true));
    for (const name of ['assetCommentAdd', 'assetCommentEdit']) {
      const call = cc[name];
      cc[name] = async args => { const save = deferred(); saves.push(save); await save.promise; const reply = await call(args); held.comments.at(-1).resolved = true; return reply; };
    }
  });
  const { s, voice } = page, { media, opened, recorders } = voice.microphone, clock = handClock(t, s.window);
  let shownAt = Date.now();
  const seen = node => node?.isConnected && !node.closest('[hidden]');
  const panels = () => [...s.document.querySelectorAll('.nq-voice-panel')].filter(seen);
  const boxes = {
    place: { root: () => s.$('#lane .nq-reject'), open: () => s.$('#lane .nq-report-reject')?.click() },
    card: { root: () => s.$('#card .nq-reject'), open: () => s.$('#card .nq-report-reject')?.click() },
    comment: { root: () => s.report.host.querySelector('.slot-asset-report-panel'),
      async open() { s.$('#lane .nq-report-tile')?.click(); await flush(); block(s, 'b2')?.querySelector('.slot-asset-report-comment-pin').click(); } },
  };
  const micOf = box => box.root()?.querySelector('.nq-mic, .nq-report-mic');
  const nameOf = root => (root.closest('#lane, #card') ? root.closest('[data-question-id]').dataset.questionId
    : root.querySelector('textarea').placeholder === 'Edit comment…' ? 'edit' : 'comment');
  // Who speaks into each recorder, and whose words are waited for, in the order they were asked.
  const speakers = [], waiting = []; let speaker = '';
  async function tap(name, held = pick([null, deferred(), deferred()])) {
    const box = boxes[name];
    if (!micOf(box) || !seen(box.root())) await box.open();
    const mic = micOf(box);
    if (!mic || !seen(box.root())) return false;
    const before = opened.length, busy = panels().some(panel => box.root().contains(panel)) || s.document.hidden;
    if (!busy) speaker = nameOf(box.root());
    media.open = held;
    mic.click(); await flush();
    if (held && opened.length > before) pending.push(held);
    assert.equal(opened.length, before + (busy ? 0 : 1), `${name} records unless it does already`);
    return true;
  }
  const answer = (list, how) => () => { const held = pick(list()); if (!held) return false; list().splice(list().indexOf(held), 1); how(held); };
  const send = () => { const box = boxes.comment.root(); if (!box || !seen(box)) return false; box.querySelector('.slot-asset-report-comment-submit')?.click(); };
  const steps = {
    'tap place': () => tap('place'), 'tap card': () => tap('card'), 'tap comment': () => tap('comment'),
    grant: answer(() => pending, held => held.resolve()), refuse: answer(() => pending, held => held.reject(new Error('Permission denied'))),
    words: () => (voice.transcribing() ? voice.say(`<${waiting.shift()}>`) : false), 'no words': () => (voice.transcribing() ? (waiting.shift(), voice.lose()) : false),
    redraw: () => page.redraw(), 'pane closed': () => { s.report.close(); s.control.reportClosed(); },
    left: () => page.leave(), back: () => { page.back(); }, next: () => { page.next(); }, first: () => { page.first(); },
    reread: () => page.reread(), arrive: () => page.arrive(), fail: () => page.fail(),
    hide: () => setHidden(s.document, true), show: () => setHidden(s.document, false),
    send, 'edit older': () => { const edit = inReport(s, '.slot-asset-report-comment-card [aria-label="Edit"]'); if (!edit) return false; edit.click(); },
    saved: answer(() => saves, held => held.resolve()), 'not saved': answer(() => saves, held => held.reject(new Error('save failed'))),
    async handoff() { const owner = { stopForHandoff: async () => {} }; await claimCapture(owner); releaseCaptureOwner(owner); },
    // A message box that still waits for the microphone when the next step comes.
    'handoff begins'() { const owner = { stopForHandoff: async () => {} }; void claimCapture(owner).then(() => releaseCaptureOwner(owner)); },
    cancel: () => (panels()[0] ? panels()[0].querySelector('.next-voice-cancel').click() : false),
    'one second': () => clock.pass(1000), 'two seconds': () => clock.pass(1900),
  };
  // Taps and answers come more often, so that the other steps meet a recording.
  const often = [...Object.keys(steps), 'tap place', 'tap place', 'tap card', 'tap card', 'tap comment', 'tap comment', 'grant', 'grant', 'grant', 'show', 'show', 'show', 'back', 'first', 'arrive', 'words', 'saved'];
  const trail = [];
  for (let at = 0; at < 700; at += 1) {
    const phase = voice.recording ? 'recording' : clock.timers.size ? 'starting' : voice.transcribing() ? 'transcribing' : 'none';
    const unmet = Object.keys(steps).filter(step => !walked.has(`${phase}: ${step}`));
    const name = unmet.length && pick([true, false]) ? pick(unmet) : pick(often);
    if (await steps[name]() === false) continue;
    walked.add(`${phase}: ${name}`); trail.push(name);
    await flush();
    while (speakers.length < recorders.length) speakers.push(speaker);
    while (waiting.length < voice.transcribing()) waiting.push(speakers.at(-1));
    const live = opened.filter(track => track.open).length, shown = panels().length, now = Date.now(), story = `seed ${seed}, … ${trail.slice(-8).join(', ')}`;
    if (shown || !live) shownAt = now;
    assert.ok(live <= 1 && recorders.filter(recorder => recorder.state === 'recording').length <= 1, `${live} tracks: ${story}`);
    assert.ok(!live || shown || now - shownAt < 2000, `unseen: ${story}`);
    assert.ok(!live || !s.document.hidden, `recording in a hidden page: ${story}`);
    assert.ok(voice.listeners() <= 1 && clock.timers.size <= 1, `listeners: ${story}`);
    for (const box of Object.values(boxes)) {
      const field = box.root()?.querySelector('textarea'); if (!field) continue;
      for (const [, whose] of field.value.matchAll(/<(.*?)>/g)) assert.equal(whose, nameOf(box.root()), `words in another box: ${story}`);
    }
    for (const [call, args] of s.backend.log) if (/Add|Edit/.test(call)) for (const [, whose] of args.body.matchAll(/<(.*?)>/g)) assert.equal(whose, call === 'assetCommentAdd' ? 'comment' : 'edit', `sent as another comment: ${story}`);
  }
  // Everything is left and every late answer comes: nothing is held any more, and each box records.
  setHidden(s.document, false); s.report.close(); s.control.reportClosed(); page.leave(); s.control.leaveCard();
  for (const held of [...pending, ...saves]) held.resolve();
  while (voice.transcribing()) voice.say('');
  await flush(); clock.pass(1900); await flush();
  assert.deepEqual([opened.filter(track => track.open).length, voice.listeners(), clock.timers.size], [0, 0, 0]);
  page.arrive(); page.back(); page.first(); await flush();
  for (const name of Object.keys(boxes)) {
    assert.equal(await tap(name, null), true, name);
    assert.equal(voice.recording, true, name);
    steps.cancel(); await flush();
    assert.equal(opened.filter(track => track.open).length, 0);
  }
  assert.equal(s.resolves.length, 0);
});

test('the walks met every step while starting, recording and waiting for words', () => {
  const steps = new Set([...walked].map(entry => entry.split(': ')[1])), missing = [];
  for (const phase of ['starting', 'recording', 'transcribing']) for (const step of steps) if (!walked.has(`${phase}: ${step}`)) missing.push(`${phase}: ${step}`);
  assert.deepEqual(missing, []); assert.equal(steps.size, 27, [...steps].join());
});
