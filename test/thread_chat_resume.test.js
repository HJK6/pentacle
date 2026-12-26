'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createThreadChat, registeredSendGuard } = require('../renderer/next/thread_chat');
const { openThreadIndexedStore } = require('../renderer/next/thread_indexed_store');
const { fakeIndexedDB } = require('./helpers/thread_indexed_db');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

const threadId = wire.show.thread_id, namespace = 'd'.repeat(64);
const original = { stream_id: 'fixture:chat', generation: 'first' };
const resumed = { ...original, generation: 'second' };
const proof = { thread_id: threadId, ...resumed, previous_generation: original.generation };
function show(chat) {
  const reply = { ...wire.show, chat, lead: chat, lead_qualifies: true };
  delete reply.append_protocol;
  delete reply.append_target;
  return reply;
}

async function fixture(t) {
  const options = { indexedDB: fakeIndexedDB(), name: 'thread-chat-restart' };
  const writes = [];
  let current = show(original);
  async function open(connectionGeneration) {
    const store = await openThreadIndexedStore(options);
    t.after(() => store.close());
    const cc = {
      threadScopeGet: async () => ({ namespace, connectionGeneration }),
      threadShow: async () => current,
    };
    const session = createThreadChat({ namespace, store, cc });
    async function resolve(isCurrent = () => true) {
      const reply = await cc.threadShow(namespace, threadId, 'composite_v2');
      return (await session.resolve(threadId, reply, isCurrent)).chat;
    }
    function prepare(chat, text) {
      const verify = registeredSendGuard({ cc, namespace, threadId, streamId: chat.stream_id, generation: chat.generation });
      return async () => {
        await verify();
        writes.push([text, verify.registration.generation]);
      };
    }
    return { resolve, prepare, close: store.close };
  }
  const first = await open('1');
  const bound = await first.resolve();
  assert.deepEqual(bound, original);
  await first.prepare(bound, 'before restart')();
  const pending = first.prepare(bound, 'old retry');
  first.close();
  const second = await open('2');
  return { ...second, writes, pending, replace(reply) { current = reply; } };
}

test('a verified one-hop resume permits a new Web reply after restart and fences the old send', async t => {
  const f = await fixture(t);
  f.replace({ ...show(resumed), chat_resume: proof });
  const target = await f.resolve();
  assert.deepEqual(target, resumed, 'authorized resumed generation must replace the exact previous receipt');
  await assert.rejects(f.pending(), /agent changed/);
  await f.prepare(target, 'after restart')();
  assert.deepEqual(f.writes, [['before restart', 'first'], ['after restart', 'second']]);
  f.replace(show(resumed));
  assert.deepEqual(await f.resolve(), resumed);
  f.replace(show(original));
  assert.equal(await f.resolve(), null);
});

test('a changed generation without fresh matching continuity leaves the prior receipt intact', async t => {
  const f = await fixture(t);
  for (const chat_resume of [undefined, null, {}, [], { ...proof, extra: true },
    { ...proof, thread_id: 'other' }, { ...proof, stream_id: 'fixture:other' },
    { ...proof, previous_generation: 'skipped' }, { ...proof, generation: 'third' }]) {
    f.replace({ ...show(resumed), chat_resume });
    assert.equal(await f.resolve(), null);
  }
  for (const change of [{ lead_qualifies: false }, { lead: original }, { state: 'closed' },
    { canonical_thread_id: 'other', merged_into: 'other' }]) {
    f.replace({ ...show(resumed), chat_resume: proof, ...change });
    assert.equal(await f.resolve(), null);
  }
  const other = { ...resumed, stream_id: 'fixture:other' };
  f.replace({ ...show(other), chat_resume: { ...proof, ...other } });
  assert.equal(await f.resolve(), null);
  f.replace({ ...show(resumed), chat_resume: proof });
  assert.equal(await f.resolve(() => false), null);
  f.replace(show(original));
  assert.deepEqual(await f.resolve(), original);
});

test('losing the active selection during the receipt update aborts the transaction', async t => {
  const f = await fixture(t);
  f.replace({ ...show(resumed), chat_resume: proof });
  let checks = 0;
  await assert.rejects(f.resolve(() => ++checks === 1), /Thread binding changed/);
  f.replace(show(original));
  assert.deepEqual(await f.resolve(), original);
  assert.deepEqual(f.writes, [['before restart', 'first']]);
});

const live = { ...original, generation: 'third' };
const chain = { thread_id: threadId, ...live, previous_generation: resumed.generation,
  earlier_generations: [original.generation] };

test('a Web receipt survives two verified resumes without retargeting a pending send', async t => {
  const f = await fixture(t);
  f.replace({ ...show(live), chat_resume: chain });
  const target = await f.resolve();
  assert.deepEqual(target, live, 'the saved receipt must match the verified resume chain');
  await assert.rejects(f.pending(), /agent changed/);
  await f.prepare(target, 'after two resumes')();
  f.replace(show(live));
  assert.deepEqual(await f.resolve(), live);
  f.replace(show(resumed));
  assert.equal(await f.resolve(), null);
  assert.deepEqual(f.writes, [['before restart', 'first'], ['after two resumes', 'third']]);
});

test('a receipt inside the verified chain or at the previous generation can advance', async t => {
  const f = await fixture(t);
  f.replace({ ...show(live), chat_resume: { ...chain, earlier_generations: ['older', 'first', 'intermediate'] } });
  assert.deepEqual(await f.resolve(), live, 'the saved receipt must match the verified resume chain');
  const next = { ...live, generation: 'fourth' };
  f.replace({ ...show(next), chat_resume: { ...chain, generation: 'fourth', previous_generation: 'third',
    earlier_generations: ['older', 'first', 'intermediate', 'second'] } });
  assert.deepEqual(await f.resolve(), next);
});

test('invalid or unrelated resume chains cannot replace the saved Web registration', async t => {
  const f = await fixture(t);
  for (const earlier_generations of [null, undefined, 'first', [], {}, ['other'], ['first', ''],
    ['  ', 'first'], ['first', 1], ['first', null], [['first']], ['first', 'first'], ['first', 'second'],
    ['first', 'third'], ['older', 'older', 'first']]) {
    f.replace({ ...show(live), chat_resume: { ...chain, earlier_generations } });
    assert.equal(await f.resolve(), null);
  }
  for (const change of [{ stream_id: 'fixture:other' }, { thread_id: 'other' }, { generation: 'later' },
    { previous_generation: 'third' }, { previous_generation: ' ' }, { extra: true }]) {
    f.replace({ ...show(live), chat_resume: { ...chain, ...change } });
    assert.equal(await f.resolve(), null);
  }
  for (const change of [{ lead_qualifies: false }, { lead: original }, { state: 'closed' },
    { canonical_thread_id: 'other', merged_into: 'other' }]) {
    f.replace({ ...show(live), chat_resume: chain, ...change });
    assert.equal(await f.resolve(), null);
  }
  f.replace({ ...show(live), chat_resume: chain });
  assert.equal(await f.resolve(() => false), null);
  f.replace(show(original));
  assert.deepEqual(await f.resolve(), original);
});
