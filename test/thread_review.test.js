'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createThreadRpc } = require('../server/thread_rpc');
const { readThreadList } = require('../renderer/next/threads_read_model');
const { readRolling, pendingDecisions, createReviewActions } = require('../renderer/next/thread_review');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const { proposal, row } = require('./fixtures/thread_review.cjs');

const threadId = wire.show.thread_id;
const type = 'thread_ledger.thread.review.answer';
const question = id => ({ id, title: 'Which?', notification: { notification_id: 'n-' + id }, state: { phase: 'open' } });

test('pending counts decisions once, omits held, blocked, dismissed and merged suggestions', () => {
  const rows = [row(threadId, { question_ids: ['a', 'b'], hold: { revision: 'h', until: null } }),
    row('other', { question_ids: ['c'], proposal: proposal('other') }),
    row('dismissed', { question_ids: [], proposal: { ...proposal('dismissed'), dismissed: true } }),
    row('ready', { question_ids: [], proposal: proposal('ready') }),
    { ...row('merged', { question_ids: [], proposal: proposal('merged') }), merged_into: threadId },
    row('held', { question_ids: [], hold: { revision: 'h', until: null }, proposal: proposal('held') })];
  const list = readThreadList({ ...wire.list, threads: rows });
  const snapshot = { list: [question('a'), question('b'), { ...question('c'), state: { phase: 'sent' } }] };
  const { needs, review } = pendingDecisions(list, snapshot);
  assert.deepEqual(needs.map(item => item.id), ['a', 'b']);
  assert.deepEqual(review.map(item => item.thread.id), ['ready']);
  assert.equal(list[0].rolling.hold.revision, 'h');
  assert.equal(list[2].rolling.proposal.dismissed, true);
  assert.equal(list[2].preview, rows[2].status_preview);
});

test('missing preview, stale identity, unbound choice and recommended picks cannot grant approval', () => {
  const read = p => readRolling(row(threadId, { question_ids: [], proposal: p }))?.proposal;
  const p = proposal(threadId, 'merge');
  assert.ok(read(p));
  assert.ok(!read({ ...p, preview: null }));
  assert.ok(!read({ ...p, preview: { ...p.preview, survivor_id: threadId } }));
  assert.ok(!read({ ...p, question: { ...p.question, current_thread_id: 'elsewhere' } }));
  const envelope = p.question.envelope;
  assert.ok(!read({ ...p, question: { ...p.question, envelope: { ...envelope, options: [] } } }));
  assert.ok(!read({ ...p, question: { ...p.question, envelope: { ...envelope, card: { ...envelope.card, recommended: 'approve' } } } }));
});

test('Web review RPC forwards only one scoped decision and never treats a refusal as a receipt', async () => {
  const sender = {}, ns = 'b'.repeat(64), calls = [];
  let current = true;
  const authority = { isCurrent: (who, scope) => current && who === sender && scope === ns };
  const rpc = createThreadRpc({ authority, client: { async sendCommand(payload, prefix, options) {
    calls.push({ payload, prefix, options });
    options.beforeSend();
    throw { type: type + '.error', thread_id: threadId, request_id: payload.request_id,
      error_code: 'thread_revision_conflict', error: 'Internal message' };
  } } });
  const request = { type, thread_id: threadId, revision: 'r', question_id: 'q', notification_id: 'n',
    request_id: 'send', selections: ['approve'], text: 'only after QA' };
  const reply = await rpc.reviewAnswer({ sender }, ns, request);
  assert.deepEqual(calls[0].payload, request);
  assert.equal(calls[0].prefix, type);
  assert.equal(calls[0].options.requestId, 'send');
  assert.equal(reply.error_code, 'thread_revision_conflict');
  assert.doesNotMatch(JSON.stringify(reply), /Internal message/);
  for (const invalid of [{ release_hold: true }, { selections: ['delete'] }, { selections: ['approve', 'keep_open'] },
    { type: 'other' }, { approve_all: true }, { text: 1 }]) {
    await assert.rejects(async () => rpc.reviewAnswer({ sender }, ns, { ...request, ...invalid }));
  }
  current = false;
  await assert.rejects(async () => rpc.reviewAnswer({ sender }, ns, request));
  assert.equal(calls.length, 1);
});

test('offline retries keep the request ID, scope and revision. Wrong receipts cannot approve a note', async () => {
  const sent = [], notices = [];
  let sequence = 0, outcome = 'closed', online = false, refreshes = 0;
  const p = proposal(threadId);
  const show = { ...wire.show, rolling: { question_ids: [], proposal: p } };
  const cc = {
    threadShow: async () => show,
    async threadReviewAnswer(namespace, request) {
      sent.push(request);
      if (!online) throw new Error('offline');
      return { request_id: request.request_id, thread_id: request.thread_id, type: type + '.ok', outcome };
    },
  };
  const attempts = new Map();
  const actions = () => createReviewActions({ cc, namespace: 'scope', attempts, checkScope: async () => {},
    nextId: () => String(++sequence), notice: (_id, message) => notices.push(message), refresh: () => { refreshes++; } });
  const submit = () => actions().send(threadId, p, { selections: ['approve'], custom_text: 'Only after QA' }, () => true);
  assert.equal(await submit(), false);
  online = true;
  assert.equal(await submit(), false);
  outcome = 'feedback';
  assert.equal(await submit(), true);
  assert.deepEqual(sent.map(item => item.request_id), ['1', '1', '1']);
  assert.equal(sent[0].text, 'Only after QA');
  assert.deepEqual(sent[0].selections, ['approve']);
  assert.match(notices.at(-1), /No action approved/);
  show.rolling.proposal = { ...p, revision: 'new' };
  assert.equal(await submit(), false);
  assert.equal(sent.length, 3);
  assert.match(notices.at(-1), /changed/);
  assert.equal(refreshes, 4);
});

const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { openReview } = require('./fixtures/thread_review.cjs');
async function flush() {
  for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve));
}
async function panel(t) {
  const dom = new JSDOM('<section></section>', { pretendToBeVisual: true, url: 'https://review.invalid/' });
  const env = dom.window;
  installSharedChatView(env);
  const doc = env.document, host = doc.querySelector('section');
  const state = await openReview(env, host);
  t.after(async () => { await state.close(); env.close(); });
  const get = selector => host.querySelector(selector);
  const click = async selector => {
    const node = get(selector);
    assert.ok(node, selector + ' in ' + host.textContent.slice(0, 300));
    node.click();
    await flush();
  };
  const typeNote = words => {
    const field = get('.next-question-own');
    field.value = words;
    field.dispatchEvent(new env.Event('input', { bubbles: true }));
  };
  return { state, host, get, click, typeNote };
}
const pending = '.threads-list-heading button';
const select = id => '.threads-pending-row[data-question-id="' + id + '"] .threads-pending-select';
const choice = value => '.next-question-option[data-option-value="' + value + '"]';

test('real question drafts follow chat and queue, with exactly one ordinary notification resolve', async t => {
  const { state, get, click, typeNote } = await panel(t);
  assert.match(get(pending).textContent, /All pending · 5/);
  assert.equal(get('.threads-needs-you').textContent, 'Needs you · 2');
  assert.equal(state.controller.getSnapshot().openCount, 2);
  await click(pending);
  await click(choice('pixel'));
  typeNote('Only over Wi-Fi');
  await click('[aria-label="Open Music composer in chat"]');
  assert.equal(get('.chat-inline-questions .next-question-own').value, 'Only over Wi-Fi');
  assert.equal(get(choice('pixel')).getAttribute('aria-checked'), 'true');
  await click('.chat-inline-questions .threads-review-link');
  await click('.next-question-send');
  assert.equal(state.answers.length, 1);
  assert.deepEqual(state.answers[0].payload, { selections: ['pixel'], custom_text: 'Only over Wi-Fi', submit: true });
  assert.equal(state.calls.length, 0);
  assert.equal(get('.threads-pending-head span').textContent, '4 decisions');
});

test('a finished thread allows only its live exact question on either surface', async t => {
  const { state, get, click } = await panel(t);
  await click(pending);
  await click(select('ask-finished'));
  assert.equal(get('.next-question-card').dataset.questionId, 'ask-finished');
  await click('[aria-label="Open Finished work in chat"]');
  assert.equal(get('.chat-inline-questions .next-question-card').dataset.questionId, 'ask-finished');
  await click(choice('iphone'));
  await click('.next-question-send');
  assert.equal(state.answers.length, 1);
  assert.equal(state.answers[0].id, 'notice-finished');
  assert.deepEqual(state.appends, []);
  assert.deepEqual(state.calls, []);
});

for (const refusal of ['moved', 'stale', 'denied', 'missing', 'reopened', 'merged']) {
  test('finished thread refuses ' + refusal + ' at Send and preserves draft', async t => {
    const { state, get, click, typeNote } = await panel(t);
    await click(pending);
    await click(select('ask-finished'));
    await click(choice('pixel'));
    typeNote('Keep this note');
    state.refusal = refusal;
    state.show = show => {
      if (refusal === 'missing') show.rolling.question_ids = [];
      if (refusal === 'reopened') show.state = 'open';
      if (refusal === 'merged') show.merged_into = 'other';
      return show;
    };
    await click('.next-question-send');
    assert.deepEqual(state.answers, []);
    assert.deepEqual(state.appends, []);
    assert.equal(get('.next-question-own').value, 'Keep this note');
  });
}

test('stale proposal is refused and the real card keeps both choice and note for explicit retry', async t => {
  const { state, get, click, typeNote } = await panel(t);
  await click(pending);
  await click(select('q-close'));
  assert.equal(get('.next-question-skip, .next-question-later'), null);
  assert.equal(get('.next-question-send').disabled, true);
  await click(choice('approve'));
  typeNote('Only after approval');
  assert.equal(state.calls.length, 0);
  state.changed = true;
  await click('.next-question-send');
  assert.match(get('.threads-review-notice').textContent, /changed/);
  assert.equal(get('.next-question-own').value, 'Only after approval');
  assert.equal(get(choice('approve')).getAttribute('aria-checked'), 'true');
  assert.deepEqual(state.calls[0].selections, ['approve']);
  assert.equal(state.calls[0].text, 'Only after approval');
  assert.deepEqual(state.answers, []);
  state.changed = false;
  await click('.next-question-send');
  assert.match(get('.threads-review-notice').textContent, /Feedback sent/);
  assert.equal(get(select('q-close')), null);
});

test('custom-only proposal is feedback and an ordinary open chat has no decision panel', async t => {
  const { state, get, click, typeNote } = await panel(t);
  await click('[data-thread-id="ordinary"]');
  assert.equal(get('.chat-inline-questions'), null);
  await click('.threads-back');
  await click('[data-thread-id="close"]');
  typeNote('Ask me again after QA');
  await click('.next-question-send');
  assert.equal(state.calls[0].text, 'Ask me again after QA');
  assert.ok(!Object.hasOwn(state.calls[0], 'selections'));
  assert.equal(state.threads.find(thread => thread.thread_id === 'close').state, 'open');
});

test('only explicit approval closes a show-first thread, and the queue removes exactly that decision', async t => {
  const { state, get, click } = await panel(t);
  await click(pending);
  await click(select('q-close'));
  await click(choice('approve'));
  assert.deepEqual(state.calls, []);
  await click('.next-question-send');
  assert.deepEqual(state.calls[0].selections, ['approve']);
  assert.equal(state.calls[0].thread_id, 'close');
  assert.equal(state.threads.find(thread => thread.thread_id === 'close').state, 'finished');
  assert.equal(state.threads.find(thread => thread.thread_id === 'ordinary').state, 'open');
  assert.equal(get('.threads-pending-head span').textContent, '4 decisions');
  assert.equal(get(select('q-close')), null);
  assert.equal(state.controller.getSnapshot().openCount, 2);
});

test('a merge with a changed destination refreshes instead of sending the displayed choice', async t => {
  const { state, get, click } = await panel(t);
  await click(pending);
  await click(select('q-merge'));
  assert.match(get('.threads-merge-preview').textContent, /Trail maps/);
  await click(choice('approve'));
  state.show = show => {
    show.rolling.proposal.preview.survivor_id = 'changed';
    return show;
  };
  await click('.next-question-send');
  assert.deepEqual(state.calls, []);
  assert.match(get('.threads-review-notice').textContent, /changed/);
});

test('finished chat rechecks the exact open question before delivery', async t => {
  const { state, host, get, click, typeNote } = await panel(t);
  await click('[data-thread-id="finished"]');
  assert.equal(get('.chat-inline-questions .next-question-card').dataset.questionId, 'ask-finished');
  await click(choice('pixel'));
  typeNote('Keep this note');
  state.refusal = 'moved';
  await click('.next-question-send');
  assert.deepEqual(state.answers, []);
  assert.deepEqual(state.appends, []);
  assert.deepEqual(state.calls, []);
  assert.equal(get('.chat-inline-questions .next-question-card'), null);
  assert.equal(get('.next-question-sent'), null);

  // The old chat loses the moved card. The shared Questions list still owns the unsent draft.
  const item = state.controller.getSnapshot().list.find(row => row.id === 'ask-finished');
  assert.ok(item, 'the moved question remains in Questions');
  assert.equal(item.state.phase, 'not_sent');
  assert.deepEqual(item.state.draft.values, ['pixel']);
  assert.equal(item.state.draft.text, 'Keep this note');
  const list = host.ownerDocument.createElement('div');
  host.ownerDocument.body.append(list);
  const unmount = state.controller.mountList(list);
  try {
    const row = list.querySelector('.next-question-list-item[data-question-id="ask-finished"]');
    const status = row?.querySelector('.next-question-not-sent');
    assert.ok(status?.isConnected, 'the moved question shows its send failure');
    assert.equal(status.textContent, 'Not sent');
    assert.equal(status.closest('[hidden]'), null);
    assert.equal(row.querySelector('.next-question-sent'), null);
    assert.equal(row.querySelector(choice('pixel')).getAttribute('aria-checked'), 'true');
    assert.equal(row.querySelector('.next-question-own').value, 'Keep this note');
  } finally {
    unmount();
    list.remove();
  }
});
