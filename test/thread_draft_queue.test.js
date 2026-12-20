'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createThreadDraftQueue } = require('../renderer/next/thread_draft_queue');
const tick = () => new Promise(resolve => setImmediate(resolve));

test('delayed A save survives A to B to A and close waits before outbox disposal', async () => {
  const data = new Map(); let unblock, started, disposed = false;
  const entered = new Promise(resolve => { started = resolve; });
  const old = { async saveDraft(id, text) { if (id === 'a') { started(); await new Promise(resolve => { unblock = resolve; }); }
    data.set(id, text); return 1; }, invalidate() { disposed = true; } };
  const read = { async readDraftSnapshot(id) { return { text: data.get(id) ?? null, version: data.has(id) ? 1 : 0 }; } };
  const one = createThreadDraftQueue({ namespace: 'draft-queue-test-1', outbox: old });
  const saveA = one.save('a', 'original A'); await entered;
  await one.save('b', 'original B');
  const close = one.close(); await tick(); assert.equal(disposed, false);
  const reopened = createThreadDraftQueue({ namespace: 'draft-queue-test-1', outbox: old });
  let loaded = false; const pendingA = reopened.load('a', read).then(value => { loaded = true; return value; });
  await tick(); assert.equal(loaded, false);
  unblock(); await saveA; await close;
  assert.deepEqual(await pendingA, { text: 'original A', version: 1, failed: false });
  assert.equal((await reopened.load('b', read)).text, 'original B'); assert.equal(disposed, true);
});

test('failed ordinary save retains the last edit in its namespace and never restores it elsewhere', async () => {
  let fail = true, text = null, version = 0;
  const outbox = { async saveDraft(_id, value) { if (fail) throw new Error('quota'); text = value; return ++version; }, invalidate() {} };
  const read = { async readDraftSnapshot() { return { text, version }; } };
  const first = createThreadDraftQueue({ namespace: 'draft-queue-test-2', outbox });
  await assert.rejects(first.save('a', 'private edit'), /quota/); await first.close();
  const reopened = createThreadDraftQueue({ namespace: 'draft-queue-test-2', outbox });
  assert.deepEqual(await reopened.load('a', read), { text: 'private edit', version: 0, failed: true });
  const other = createThreadDraftQueue({ namespace: 'draft-queue-test-3', outbox });
  assert.deepEqual(await other.load('a', read), { text: null, version: 0, failed: false });
  fail = false; await reopened.save('a', 'private edit');
  assert.deepEqual(await reopened.load('a', read), { text: 'private edit', version: 1, failed: false });
});

test('same-text edits are sequenced rather than collapsed by text', async () => {
  const saved = []; let release, started;
  const entered = new Promise(resolve => { started = resolve; });
  const outbox = { async saveDraft(_id, text) { if (!saved.length) { started(); await new Promise(resolve => { release = resolve; }); }
    saved.push(text); return saved.length; }, invalidate() {} };
  const queue = createThreadDraftQueue({ namespace: 'draft-queue-test-4', outbox });
  const first = queue.save('a', 'same'); await entered; const second = queue.save('a', 'same');
  release(); assert.equal(await first, 1); assert.equal(await second, 2); assert.deepEqual(saved, ['same', 'same']);
});

test('a newer save queued during restoration cannot be overwritten by a stale read', async () => {
  let text = 'old', version = 1, release, entered, reads = 0;
  const ready = new Promise(resolve => { entered = resolve; });
  const outbox = { async saveDraft(_id, value) { text = value; return ++version; }, invalidate() {} };
  const read = { async readDraftSnapshot() { const snapshot = { text, version };
    if (++reads === 1) { entered(); await new Promise(resolve => { release = resolve; }); } return snapshot; } };
  const queue = createThreadDraftQueue({ namespace: 'draft-queue-test-5', outbox });
  const loading = queue.load('a', read); await ready; await queue.save('a', 'new'); release();
  assert.deepEqual(await loading, { text: 'new', version: 2, failed: false });
});
