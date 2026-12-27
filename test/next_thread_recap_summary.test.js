'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const { mountThreadPanel } = require('../renderer/next/thread_panel');
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const { createQuestions } = require('../renderer/next/questions');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const recap = { revision: 'one', summary: 'Checks <passed>', owner: 'Lee', next: 'Send the notes',
  sources: wire.timeline.entries.slice(0, 2).reverse().map(({ subject_kind, subject_stream, subject_id, happened_at }) =>
    ({ subject_kind, subject_stream, subject_id, happened_at })) };
const rolling = { question_ids: [], recap };
const flush = async () => { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); };

async function open(t, initial) {
  const { window: env } = new JSDOM('<main></main>', { pretendToBeVisual: true, url: 'https://summary.invalid/' });
  installSharedChatView(env);
  const root = env.document.querySelector('main'), data = new Map(), models = [];
  const scope = { namespace: 'd'.repeat(64), connectionGeneration: '1' };
  let read = () => initial;
  const cc = {
    threadScopeGet: async () => scope,
    threadList: async () => wire.list,
    threadShow: async () => read(),
    threadTimeline: async () => wire.timeline,
    promptList: async () => ({ type: 'prompt.list.ok', questions: [] }),
  };
  const controller = createQuestions({ document: env.document, cc, notifications: [] });
  const panel = await mountThreadPanel(root, { cc, env, questionController: () => controller,
    boundary: createThreadShellBoundary({ readScope: cc.threadScopeGet }),
    onSummary: (_, model) => models.push(model),
    openStore: async () => ({ close() {}, transact: async fn => fn({
      get: async key => data.get(key), put: async (key, value) => data.set(key, structuredClone(value)),
    }) }),
  });
  t.after(async () => { await panel.destroy(); controller.dispose(); env.close(); });
  const select = async () => { root.querySelector('[aria-label="Open Existing"]').click(); await flush(); };
  await select();
  return { root, models, select, note: () => root.querySelector('.thread-recap'),
    async refresh(fn) { read = fn; await panel.refreshReview(); await flush(); } };
}

function originals(root) {
  const rows = [...root.querySelectorAll('.threads-history [data-transcript-key]')];
  const messages = rows.map(row => {
    assert.equal(row.closest('[hidden], [aria-hidden="true"]'), null);
    return row.textContent.replace(/\s+/g, ' ');
  });
  const q = messages.findIndex(text => text.includes('Please follow up') && text.includes('with both checks.'));
  assert.ok(q >= 0 && messages.findIndex(text => text.includes('Both checks passed.')) > q);
  return messages;
}

test('Web recap shows all three fields on first open and reopen while keeping every original', async t => {
  const p = await open(t, { ...wire.show, rolling });
  const before = originals(p.root);
  assert.ok(p.note(), 'missing summary on first open');
  for (const text of [recap.summary, recap.owner, recap.next]) assert.ok(p.note().textContent.includes(text));
  assert.equal(p.note().querySelector('button, a, passed'), null);
  p.root.querySelector('.threads-back').click();
  await flush();
  await p.select();
  assert.ok(p.note());
  assert.deepEqual(originals(p.root), before);
});

test('Web recap arrives, changes and withdraws on refresh without replacing a draft or folding messages', async t => {
  const p = await open(t, wire.show);
  const before = originals(p.root);
  const input = p.root.querySelector('[data-next-message]');
  input.value = 'unfinished';
  input.dispatchEvent(new input.ownerDocument.defaultView.Event('input', { bubbles: true }));
  assert.equal(p.note(), null);
  await p.refresh(() => ({ ...wire.show, rolling }));
  assert.ok(p.note(), 'missing summary after refresh');
  await p.refresh(() => ({ ...wire.show, rolling: { ...rolling, recap: { ...recap, revision: 'two', summary: 'New result' } } }));
  assert.match(p.note().textContent, /New result/);
  assert.deepEqual(originals(p.root), before);
  await p.refresh(() => wire.show);
  assert.equal(p.note(), null);
  assert.equal(p.root.querySelector('[data-next-message]').value, 'unfinished');
  assert.deepEqual(originals(p.root), before);
});

test('Web recap clears after failed refresh and an older success cannot restore it', async t => {
  const p = await open(t, { ...wire.show, rolling });
  assert.ok(p.note(), 'missing summary before failed refresh');
  let release;
  const late = p.refresh(() => new Promise(resolve => { release = resolve; }));
  await flush();
  assert.equal(typeof release, 'function');
  await p.refresh(() => { throw new Error('offline'); });
  assert.equal(p.note(), null);
  release({ ...wire.show, rolling });
  await late;
  assert.equal(p.note(), null);
  originals(p.root);
});

test('Web recap for a native Chat cannot follow an unverified replacement generation', async t => {
  const show = { ...wire.show, append_protocol: 'composite_v2', append_target: null, chat: wire.show.lead, rolling };
  const p = await open(t, show);
  assert.ok(p.models.at(-1)?.review?.recap, 'missing authorized native summary');
  p.models.length = 0;
  const replacement = { ...show.chat, generation: 'b'.repeat(32) };
  await p.refresh(() => ({ ...show, chat: replacement, lead: replacement,
    rolling: { ...rolling, recap: { ...recap, summary: 'Wrong generation' } } }));
  assert.ok(p.models.length);
  assert.ok(p.models.every(model => model.review?.recap?.summary !== 'Wrong generation'));
  assert.equal(p.models.at(-1).review?.recap, undefined);
});

test('Web recap stays absent for malformed, waiting and held shows', async t => {
  const p = await open(t, wire.show);
  for (const change of [{ rolling: { ...rolling, recap: { ...recap, sources: [] } } },
    { waiting: true }, { rolling: { ...rolling, hold: { revision: 'hold', until: null } } }]) {
    await p.refresh(() => ({ ...wire.show, rolling, ...change }));
    assert.equal(p.note(), null);
    originals(p.root);
  }
  assert.match(p.root.textContent, /On hold/);
});

test('Web recap keeps the same note mounted across an unchanged contextual refresh', async t => {
  const p = await open(t, { ...wire.show, rolling });
  const note = p.note();
  assert.ok(note, 'missing summary before unchanged refresh');
  const before = originals(p.root);
  await p.refresh(() => structuredClone({ ...wire.show, rolling }));
  assert.equal(p.note(), note, 'unchanged refresh replaced the recap node');
  assert.deepEqual(originals(p.root), before);
});
